"""No-clobber atomic publishing and Markdown export (moved from pdf_to_markdown.py)."""
import os
import re
import shutil
import tempfile
from pathlib import Path

from ._deps import get_docx

def numbered_paths(target):
    yield target
    number = 2
    while True:
        yield target.with_name(f"{target.stem} ({number}){target.suffix}")
        number += 1


def new_images_directory(output_path):
    for folder in numbered_paths(output_path.with_name(output_path.stem + "_images")):
        try:
            folder.mkdir(parents=True)
            return folder
        except FileExistsError:
            continue


def publish_output(source, target, content, output_format="markdown", *, overwrite=False, unique=False):
    """Publish a complete file atomically, refusing collisions by default."""
    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve() or (target.exists() and source.samefile(target)):
        raise ValueError("Input and output refer to the same file")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Conversion produced no content")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        staged = Path(stage) / target.name
        if output_format == "markdown":
            staged.write_text(content, encoding="utf-8")
        else:
            export = {"html": ExportManager.to_html, "txt": ExportManager.to_txt,
                      "docx": ExportManager.to_docx}[output_format]
            if not export(content, str(staged)):
                raise ValueError("Export failed")
        if not staged.stat().st_size or (output_format != "docx" and
                                       not staged.read_text(encoding="utf-8").strip()):
            raise ValueError("Export produced an empty file")
        if overwrite:
            os.replace(staged, target)
            return target
        # A preflight existence check alone races concurrent writers.
        for candidate in numbered_paths(target):
            try:
                _create_exclusive(staged, candidate)
                return candidate
            except FileExistsError:
                if not unique:
                    raise


def _create_exclusive(staged, candidate):
    """Publish staged at candidate without ever replacing an existing file.

    Prefer a hard link (atomic). Filesystems such as exFAT, FAT32 and some SMB
    shares refuse links; there, copy into a file opened with O_EXCL instead.
    """
    try:
        os.link(staged, candidate)
        return
    except FileExistsError:
        raise
    except OSError:
        pass  # links unsupported here: fall back to an exclusive create
    with open(candidate, "xb") as out:
        try:
            with open(staged, "rb") as src:
                shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise


class ExportManager:
    """Handles exporting to different formats."""

    @staticmethod
    def to_html(markdown_content, output_path):
        """Convert markdown to HTML."""
        try:
            import markdown as md
            html = md.markdown(markdown_content, extensions=['tables', 'fenced_code'])

            # Wrap in basic HTML document
            full_html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Converted Document</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
               max-width: 800px; margin: 40px auto; padding: 0 20px; line-height: 1.6; }}
        table {{ border-collapse: collapse; width: 100%; margin: 20px 0; }}
        th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
        th {{ background-color: #f5f5f5; }}
        code {{ background-color: #f5f5f5; padding: 2px 6px; border-radius: 3px; }}
        pre {{ background-color: #f5f5f5; padding: 15px; border-radius: 5px; overflow-x: auto; }}
        img {{ max-width: 100%; height: auto; }}
    </style>
</head>
<body>
{html}
</body>
</html>"""

            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(full_html)
            return True
        except Exception as e:
            raise Exception(f"HTML export failed: {str(e)}")

    @staticmethod
    def to_docx(markdown_content, output_path):
        """Convert markdown to DOCX."""
        Document = get_docx()
        if not Document:
            raise Exception("python-docx is required for DOCX export. Install with: pip install python-docx")

        try:
            doc = Document()

            lines = markdown_content.split('\n')
            for line in lines:
                line = line.strip()
                if not line:
                    continue

                # Headers
                if line.startswith('### '):
                    doc.add_heading(line[4:], level=3)
                elif line.startswith('## '):
                    doc.add_heading(line[3:], level=2)
                elif line.startswith('# '):
                    doc.add_heading(line[2:], level=1)
                elif line.startswith('---'):
                    doc.add_paragraph('─' * 50)
                elif line.startswith('- ') or line.startswith('* '):
                    doc.add_paragraph(line[2:], style='List Bullet')
                elif re.match(r'^\d+\. ', line):
                    doc.add_paragraph(re.sub(r'^\d+\. ', '', line), style='List Number')
                else:
                    # Handle bold and italic
                    p = doc.add_paragraph()
                    # Simple approach - just add text
                    clean_text = re.sub(r'\*{1,3}([^*]+)\*{1,3}', r'\1', line)
                    p.add_run(clean_text)

            doc.save(output_path)
            return True
        except Exception as e:
            raise Exception(f"DOCX export failed: {str(e)}")

    @staticmethod
    def to_txt(markdown_content, output_path):
        """Convert markdown to plain text."""
        try:
            # Remove markdown formatting
            text = markdown_content
            text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)  # Headers
            text = re.sub(r'\*{1,3}([^*]+)\*{1,3}', r'\1', text)  # Bold/italic
            text = re.sub(r'`([^`]+)`', r'\1', text)  # Inline code
            text = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'[Image: \1]', text)  # Images
            text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)  # Links
            text = re.sub(r'^[-*]\s+', '  * ', text, flags=re.MULTILINE)  # Lists
            text = re.sub(r'^\|.*\|$', '', text, flags=re.MULTILINE)  # Tables

            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(text)
            return True
        except Exception as e:
            raise Exception(f"TXT export failed: {str(e)}")


