"""DOCX reader (moved from pdf_to_markdown.py)."""
from .._deps import get_docx

class DocxReader:
    def convert_docx_to_markdown(self, docx_path):
        """Convert DOCX to Markdown."""
        Document = get_docx()
        if not Document:
            raise ImportError("Install python-docx for Word documents")

        try:
            doc = Document(docx_path)
            content = []
            
            # Extract core properties if possible
            props = doc.core_properties
            meta = []
            if props.title: meta.append(f"title: {props.title}")
            if props.author: meta.append(f"author: {props.author}")
            if props.created: meta.append(f"date: {props.created}")
            
            if meta:
                content.append("---\n" + "\n".join(meta) + "\n---\n")

            from docx.table import Table

            def cell_text(cell):
                # Keep nested rows inside the parent cell instead of losing them.
                parts = []
                for block in cell.iter_inner_content():
                    if isinstance(block, Table):
                        parts.extend(" / ".join(cell_text(c) for c in row.cells) for row in block.rows)
                    else:
                        parts.append(block.text.strip().replace("|", r"\|"))
                return "<br>".join(part for part in parts if part)

            for para in doc.iter_inner_content():
                if isinstance(para, Table):
                    rows = [[""] * row.grid_cols_before + [cell_text(c) for c in row.cells]
                            + [""] * row.grid_cols_after for row in para.rows]
                    content.append(self.table_to_markdown(rows))
                    continue
                text = para.text.strip()
                if not text:
                    continue
                
                # Simple style mapping
                style_name = para.style.name.lower()
                if 'title' in style_name:
                    content.append(f"# {text}")
                elif 'heading 1' in style_name:
                    content.append(f"# {text}")
                elif 'heading 2' in style_name:
                    content.append(f"## {text}")
                elif 'heading 3' in style_name:
                    content.append(f"### {text}")
                elif 'list bullet' in style_name:
                    content.append(f"* {text}")
                elif 'list number' in style_name:
                    content.append(f"1. {text}")
                else:
                    content.append(text)

            return "\n\n".join(content), {'input_tokens': 0, 'output_tokens': 0}

        except Exception as e:
            raise Exception(f"DOCX conversion failed: {str(e)}")

