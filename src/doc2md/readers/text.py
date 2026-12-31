"""Plain-text reader (moved from pdf_to_markdown.py)."""

class TextReader:
    def convert_txt_to_markdown(self, txt_path):
        """Convert TXT to Markdown."""
        try:
            with open(txt_path, 'r', encoding='utf-8', errors='ignore') as f:
                text = f.read()
            return text, {'input_tokens': 0, 'output_tokens': 0}
        except Exception as e:
            raise Exception(f"TXT conversion failed: {str(e)}")

