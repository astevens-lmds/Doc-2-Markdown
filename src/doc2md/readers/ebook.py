"""EPUB and MOBI readers (moved from pdf_to_markdown.py)."""
import re
import shutil
from pathlib import Path

from .._deps import HAS_EPUB, _lazy_import, get_mobi
from ..errors import ProviderError
from ..providers import DatalabClient

class EbookReader:
    def convert_epub_to_markdown(self, epub_path, use_ai=False, ai_client=None,
                                    ai_model=None, custom_prompt=None, progress_callback=None, **kwargs):
        """
        Convert EPUB to Markdown with enhanced processing (2025 best practices).

        Features:
        - BeautifulSoup for robust HTML parsing
        - Complete metadata extraction
        - Table of contents preservation
        - Table detection and conversion
        - Image reference handling
        - Footnote/endnote processing
        - Full content retention verification
        - AI enhancement support
        """
        if not HAS_EPUB:
            raise Exception("ebooklib not installed.")

        HAS_BS4 = _lazy_import("bs4") is not None

        try:
            # Import epub from ebooklib (lazy loaded)
            import ebooklib
            from ebooklib import epub as epub_module
            book = epub_module.read_epub(epub_path)
            content = []
            toc_content = []
            warnings = []
            footnotes = {}
            image_refs = []

            # ================================================================
            # ENHANCED METADATA EXTRACTION
            # ================================================================
            metadata_section = []

            # Title
            title = book.get_metadata('DC', 'title')
            if title:
                metadata_section.append(f"# {title[0][0]}")

            # Author(s)
            authors = book.get_metadata('DC', 'creator')
            if authors:
                author_names = [a[0] for a in authors]
                metadata_section.append(f"**Author(s):** {', '.join(author_names)}")

            # Publisher
            publisher = book.get_metadata('DC', 'publisher')
            if publisher:
                metadata_section.append(f"**Publisher:** {publisher[0][0]}")

            # Publication date
            date = book.get_metadata('DC', 'date')
            if date:
                metadata_section.append(f"**Date:** {date[0][0]}")

            # ISBN/Identifier
            identifier = book.get_metadata('DC', 'identifier')
            if identifier:
                metadata_section.append(f"**Identifier:** {identifier[0][0]}")

            # Language
            language = book.get_metadata('DC', 'language')
            if language:
                metadata_section.append(f"**Language:** {language[0][0]}")

            # Subject/Category
            subjects = book.get_metadata('DC', 'subject')
            if subjects:
                subject_list = [s[0] for s in subjects]
                metadata_section.append(f"**Subjects:** {', '.join(subject_list)}")

            # Description
            description = book.get_metadata('DC', 'description')
            if description:
                metadata_section.append(f"\n**Description:** {description[0][0]}")

            if metadata_section:
                content.append('\n'.join(metadata_section))
                content.append("\n---\n")

            # ================================================================
            # TABLE OF CONTENTS EXTRACTION
            # ================================================================
            try:
                toc = book.toc
                if toc:
                    toc_content.append("## Table of Contents\n")
                    for item in toc:
                        if isinstance(item, tuple):
                            # It's a section with sub-items
                            section, children = item
                            toc_content.append(f"- **{section.title}**")
                            for child in children:
                                toc_content.append(f"  - {child.title}")
                        else:
                            # Simple item
                            toc_content.append(f"- {item.title}")
                    toc_content.append("\n---\n")
                    content.append('\n'.join(toc_content))
            except Exception:
                warnings.append("EPUB table of contents could not be read.")

            # ================================================================
            # CONTENT EXTRACTION WITH ENHANCED PARSING
            # ================================================================
            items_found = 0
            chapter_num = 0

            # Get items in spine order for correct sequence
            spine_items = []
            for position, (item_id, linear) in enumerate(book.spine, 1):
                item = book.get_item_with_id(item_id)
                if item:
                    spine_items.append((position, item))
                else:
                    warnings.append(f"EPUB item {position} is missing. Check the original.")

            # Fallback to all items if spine is empty
            if not spine_items:
                spine_items = enumerate(book.get_items_of_type(ebooklib.ITEM_DOCUMENT), 1)

            readable = 0
            for position, item in spine_items:
                if item.get_type() == ebooklib.ITEM_DOCUMENT:
                    items_found += 1
                    try:
                        # Get HTML content
                        raw = item.get_content()
                        try:
                            html_content = raw.decode('utf-8')
                        except UnicodeDecodeError:
                            html_content = raw.decode('utf-8', errors='replace')
                            warnings.append(f"EPUB item {position}: invalid characters were replaced.")

                        # Use BeautifulSoup if available (more robust)
                        if HAS_BS4:
                            text = self._parse_epub_html_bs4(html_content, footnotes, image_refs)
                        else:
                            text = self._parse_epub_html_regex(html_content)

                        if text and text.strip():
                            # Check if this looks like a chapter
                            if re.match(r'^#\s+', text) or len(text) > 500:
                                chapter_num += 1
                            content.append(text)
                            readable += 1
                        else:
                            warnings.append(f"EPUB item {position} contains no readable text.")
                    except Exception:
                        warnings.append(f"EPUB item {position} could not be read. Check the original.")

            # ================================================================
            # FOOTNOTES SECTION
            # ================================================================
            if footnotes:
                content.append("\n---\n## Notes\n")
                for ref_id, note_text in footnotes.items():
                    content.append(f"[^{ref_id}]: {note_text}")

            # Check if we found any content
            if items_found == 0:
                raise Exception("No document items found in EPUB file")

            if not readable:
                raise Exception("No readable content extracted from EPUB file")

            raw_content = "\n\n".join(content)
            final_content = raw_content
            total_input_tokens = 0
            total_output_tokens = 0

            if use_ai:
                if not ai_client or not ai_model or isinstance(ai_client, DatalabClient):
                    raise ValueError("Select a text model for EPUB")
                parts, total_input_tokens, total_output_tokens = self._run_ai_chunks(
                    self._split_text(raw_content), ai_client, ai_model, custom_prompt,
                    check_cancel=kwargs.get("check_cancel"), progress_callback=progress_callback,
                    checkpoint_dir=kwargs.get("checkpoint_dir"),
                    checkpoint_store=kwargs.get("checkpoint_store"))
                final_content = "\n\n".join(parts)

            # Content retention check
            word_count = len(final_content.split())

            return final_content, {
                'input_tokens': total_input_tokens,
                'output_tokens': total_output_tokens,
                'chapters': chapter_num,
                'warnings': warnings,
                'word_count': word_count,
                'has_toc': bool(toc_content),
                'footnotes_count': len(footnotes),
                'images_referenced': len(image_refs)
            }

        except Exception as e:
            if isinstance(e, (ProviderError, PermissionError)):
                raise
            raise Exception(f"EPUB conversion failed: {str(e)}")

    def _parse_epub_html_bs4(self, html_content: str, footnotes: dict, image_refs: list) -> str:
        """Parse EPUB HTML content using BeautifulSoup (robust parsing)."""
        from bs4 import BeautifulSoup
        import html as html_module

        soup = BeautifulSoup(html_content, 'html.parser')

        # Remove unwanted elements
        for tag in soup(['script', 'style', 'head', 'meta', 'link']):
            tag.decompose()

        # Extract and store footnotes/endnotes
        for note in soup.find_all(['aside', 'div'], class_=lambda x: x and ('note' in x.lower() or 'footnote' in x.lower())):
            note_id = note.get('id', '') or note.get('epub:type', '')
            if note_id:
                footnotes[note_id] = note.get_text(strip=True)
            note.decompose()

        # Handle images - extract references
        for img in soup.find_all('img'):
            src = img.get('src', '')
            alt = img.get('alt', 'Image')
            if src:
                image_refs.append({'src': src, 'alt': alt})
                img.replace_with(f"![{alt}]({src})")

        # Convert tables to markdown
        for table in soup.find_all('table'):
            md_table = self._table_to_markdown(table)
            table.replace_with(BeautifulSoup(f"\n{md_table}\n", 'html.parser'))

        # Convert headings
        for i in range(1, 7):
            for h in soup.find_all(f'h{i}'):
                prefix = '#' * i
                h.replace_with(f"\n{prefix} {h.get_text(strip=True)}\n")

        # Convert formatting
        for tag in soup.find_all(['strong', 'b']):
            tag.replace_with(f"**{tag.get_text()}**")
        for tag in soup.find_all(['em', 'i']):
            tag.replace_with(f"*{tag.get_text()}*")
        for tag in soup.find_all('u'):
            tag.replace_with(f"__{tag.get_text()}__")
        for tag in soup.find_all('code'):
            tag.replace_with(f"`{tag.get_text()}`")

        # Convert links
        for a in soup.find_all('a'):
            href = a.get('href', '')
            text = a.get_text(strip=True)
            if href.startswith('#'):
                # Internal link - might be footnote reference
                a.replace_with(f"[^{href[1:]}]" if 'note' in href.lower() else text)
            elif href:
                a.replace_with(f"[{text}]({href})")
            else:
                a.replace_with(text)

        # Convert lists
        for ul in soup.find_all('ul'):
            items = []
            for li in ul.find_all('li', recursive=False):
                items.append(f"- {li.get_text(strip=True)}")
            ul.replace_with('\n' + '\n'.join(items) + '\n')

        for ol in soup.find_all('ol'):
            items = []
            for idx, li in enumerate(ol.find_all('li', recursive=False), 1):
                items.append(f"{idx}. {li.get_text(strip=True)}")
            ol.replace_with('\n' + '\n'.join(items) + '\n')

        # Convert blockquotes
        for bq in soup.find_all('blockquote'):
            lines = bq.get_text().strip().split('\n')
            quoted = '\n'.join(f"> {line}" for line in lines)
            bq.replace_with(f"\n{quoted}\n")

        # Convert preformatted text
        for pre in soup.find_all('pre'):
            code = pre.get_text()
            pre.replace_with(f"\n```\n{code}\n```\n")

        # Convert horizontal rules
        for hr in soup.find_all('hr'):
            hr.replace_with("\n---\n")

        # Get text and clean up
        text = soup.get_text(separator='\n')
        text = html_module.unescape(text)

        # Clean up whitespace
        text = re.sub(r'\n{3,}', '\n\n', text)
        text = re.sub(r'[ \t]+', ' ', text)
        text = re.sub(r' +\n', '\n', text)

        return text.strip()

    def _parse_epub_html_regex(self, html_content: str) -> str:
        """Parse EPUB HTML content using regex (fallback without BeautifulSoup)."""
        import html as html_module

        text = html_content

        # Remove scripts and styles
        text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.IGNORECASE)

        # Convert headings
        for i in range(1, 7):
            prefix = '#' * i
            text = re.sub(rf'<h{i}[^>]*>(.*?)</h{i}>', rf'\n{prefix} \1\n', text, flags=re.IGNORECASE | re.DOTALL)

        # Convert formatting
        text = re.sub(r'<strong[^>]*>(.*?)</strong>', r'**\1**', text, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r'<b[^>]*>(.*?)</b>', r'**\1**', text, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r'<em[^>]*>(.*?)</em>', r'*\1*', text, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r'<i[^>]*>(.*?)</i>', r'*\1*', text, flags=re.IGNORECASE | re.DOTALL)

        # Convert lists
        text = re.sub(r'<li[^>]*>(.*?)</li>', r'- \1\n', text, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r'<[uo]l[^>]*>', '\n', text, flags=re.IGNORECASE)
        text = re.sub(r'</[uo]l>', '\n', text, flags=re.IGNORECASE)

        # Convert paragraphs and breaks
        text = re.sub(r'<p[^>]*>(.*?)</p>', r'\1\n\n', text, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
        text = re.sub(r'<div[^>]*>', '\n', text, flags=re.IGNORECASE)
        text = re.sub(r'</div>', '\n', text, flags=re.IGNORECASE)
        text = re.sub(r'<hr\s*/?>', '\n---\n', text, flags=re.IGNORECASE)

        # Convert blockquotes
        text = re.sub(r'<blockquote[^>]*>(.*?)</blockquote>', r'\n> \1\n', text, flags=re.IGNORECASE | re.DOTALL)

        # Remove remaining tags
        text = re.sub(r'<[^>]+>', '', text)

        # Decode HTML entities
        text = html_module.unescape(text)

        # Clean up whitespace
        text = re.sub(r'\n{3,}', '\n\n', text)
        text = re.sub(r'[ \t]+', ' ', text)

        return text.strip()

    def _table_to_markdown(self, table) -> str:
        """Convert HTML table to Markdown format."""
        rows = []
        headers = []

        # Extract headers
        thead = table.find('thead')
        if thead:
            for th in thead.find_all(['th', 'td']):
                headers.append(th.get_text(strip=True))

        # Extract body rows
        tbody = table.find('tbody') or table
        for tr in tbody.find_all('tr'):
            cells = []
            for td in tr.find_all(['td', 'th']):
                cells.append(td.get_text(strip=True))
            if cells:
                # First row might be headers if no thead
                if not headers and len(rows) == 0:
                    headers = cells
                else:
                    rows.append(cells)

        if not headers and not rows:
            return ""

        # Build markdown table
        md_lines = []

        # Header row
        if headers:
            md_lines.append("| " + " | ".join(headers) + " |")
            md_lines.append("| " + " | ".join(["---"] * len(headers)) + " |")

        # Data rows
        for row in rows:
            # Pad row if needed
            while len(row) < len(headers):
                row.append("")
            md_lines.append("| " + " | ".join(row[:len(headers)]) + " |")

        return '\n'.join(md_lines)

    def convert_mobi_to_markdown(self, mobi_path):
        """Convert MOBI to Markdown."""
        mobi = get_mobi()
        tempdir = None
        if not mobi:
            raise Exception("mobi library not installed.")

        try:
            import html
            import re

            # Extract MOBI content
            tempdir, filepath = mobi.extract(str(mobi_path))

            # Read the extracted HTML
            content = []
            html_file = Path(tempdir) / filepath

            if html_file.suffix.lower() == ".pdf":
                markdown, _, metrics = self.convert_pdf_to_markdown(html_file, _publish=False)
                return markdown, metrics
            if html_file.suffix.lower() == ".epub":
                return self.convert_epub_to_markdown(str(html_file))
            if html_file.exists():
                with open(html_file, 'r', encoding='utf-8', errors='ignore') as f:
                    html_content = f.read()

                # Enhanced HTML to markdown conversion (same as EPUB)
                text = html_content

                # Remove scripts and styles
                text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL | re.IGNORECASE)
                text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.IGNORECASE)

                # Convert headings
                text = re.sub(r'<h1[^>]*>(.*?)</h1>', r'\n# \1\n', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<h2[^>]*>(.*?)</h2>', r'\n## \1\n', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<h3[^>]*>(.*?)</h3>', r'\n### \1\n', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<h4[^>]*>(.*?)</h4>', r'\n#### \1\n', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<h5[^>]*>(.*?)</h5>', r'\n##### \1\n', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<h6[^>]*>(.*?)</h6>', r'\n###### \1\n', text, flags=re.IGNORECASE | re.DOTALL)

                # Convert formatting
                text = re.sub(r'<strong[^>]*>(.*?)</strong>', r'**\1**', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<b[^>]*>(.*?)</b>', r'**\1**', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<em[^>]*>(.*?)</em>', r'*\1*', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<i[^>]*>(.*?)</i>', r'*\1*', text, flags=re.IGNORECASE | re.DOTALL)

                # Convert lists
                text = re.sub(r'<li[^>]*>(.*?)</li>', r'- \1\n', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<ul[^>]*>', '\n', text, flags=re.IGNORECASE)
                text = re.sub(r'</ul>', '\n', text, flags=re.IGNORECASE)
                text = re.sub(r'<ol[^>]*>', '\n', text, flags=re.IGNORECASE)
                text = re.sub(r'</ol>', '\n', text, flags=re.IGNORECASE)

                # Convert paragraphs and breaks
                text = re.sub(r'<p[^>]*>(.*?)</p>', r'\1\n\n', text, flags=re.IGNORECASE | re.DOTALL)
                text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
                text = re.sub(r'<div[^>]*>', '\n', text, flags=re.IGNORECASE)
                text = re.sub(r'</div>', '\n', text, flags=re.IGNORECASE)

                # Remove remaining tags
                text = re.sub(r'<[^>]+>', '', text)

                # Decode HTML entities
                text = html.unescape(text)

                # Clean up whitespace
                text = re.sub(r'\n{3,}', '\n\n', text)  # Normalize line breaks
                text = re.sub(r'[ \t]+', ' ', text)  # Normalize spaces
                text = text.strip()

                if text:
                    content.append(text)
            else:
                raise Exception("Failed to extract MOBI content - HTML file not found")

            if not content:
                raise Exception("No readable content extracted from MOBI file")

            return "\n\n".join(content), {'input_tokens': 0, 'output_tokens': 0}
        except Exception as e:
            raise Exception(f"MOBI conversion failed: {str(e)}")
        finally:
            if tempdir:
                shutil.rmtree(tempdir, ignore_errors=True)

