"""DocumentConverter: dispatch, AI chunking and checkpoints (moved from pdf_to_markdown.py).

The per-format methods live in the sibling reader modules and are combined
here, so ``DocumentConverter`` keeps its v2 interface and behaviour.
"""
import json
from pathlib import Path

from .. import __version__
from ..export import publish_output
from ..providers import DEFAULT_PROMPT, DatalabClient, split_text, validated_text
from .docx import DocxReader
from .ebook import EbookReader
from .email import EmailReader
from .pdf import PdfReader
from .text import TextReader


class DocumentConverter(PdfReader, DocxReader, TextReader, EmailReader, EbookReader):
    """Handles the conversion of documents (PDF, DOCX, etc.) to Markdown."""

    def __init__(self):
        try:
            import pymupdf as fitz
            self.fitz = fitz
        except ImportError:
            raise ImportError("PyMuPDF is required. Install with: pip install PyMuPDF")

    def count_tokens(self, text, model="gpt-4o"):
        """Estimate locally. Loading a cold tokenizer can download its vocabulary."""
        return (len(text) + 3) // 4

    def convert_to_markdown(self, input_path, output_path=None, wrap_xml=False, **kwargs):
        """Dispatch conversion based on file extension and return ``(content, cost_info)``.

        Writes nothing. ``output_path`` only names the images folder when a PDF
        is converted with ``extract_images=True``.
        """
        path = Path(input_path)
        ext = path.suffix.lower()
        
        content = ""
        cost_info = {'cost': 0, 'input_tokens': 0, 'output_tokens': 0}
        
        if (kwargs.get("use_ai") or kwargs.get("use_vision")) and ext != ".pdf":
            if ext != ".epub" or kwargs.get("use_vision") or isinstance(kwargs.get("ai_client"), DatalabClient):
                raise ValueError("AI requires PDF or EPUB. Vision and DataLabs require PDF.")
        if ext == '.pdf':
            content, _, cost_info = self.convert_pdf_to_markdown(
                input_path, output_path=output_path, _publish=False, **kwargs)
        elif ext == '.docx':
            content, cost_info = self.convert_docx_to_markdown(input_path)
        elif ext == '.txt':
            content, cost_info = self.convert_txt_to_markdown(input_path)
        elif ext == '.msg':
            content, cost_info = self.convert_msg_to_markdown(input_path)
        elif ext == '.eml':
            content, cost_info = self.convert_eml_to_markdown(input_path)
        elif ext == '.epub':
            content, cost_info = self.convert_epub_to_markdown(input_path, **kwargs)
        elif ext == '.mobi':
            content, cost_info = self.convert_mobi_to_markdown(input_path)
        else:
            raise ValueError(f"Unsupported file format: {ext}")
            
        # Wrap in XML if requested
        if wrap_xml:
            filename = path.name
            content = f'<document name="{filename}">\n{content}\n</document>'
            
        if not cost_info.get("output_tokens"):
            cost_info["output_tokens"] = self.count_tokens(content)
            cost_info["estimated_tokens"] = True
        return content, cost_info

    def convert_file(self, input_path, output_path=None, wrap_xml=False, output_format="markdown",
                     *, unique_output=False, **kwargs):
        """Convert, then publish the result without replacing existing files."""
        path = Path(input_path)
        content, cost_info = self.convert_to_markdown(input_path, output_path, wrap_xml, **kwargs)
        final_path = Path(output_path) if output_path else path.with_suffix(".md")
        if not unique_output and cost_info.get("failed_pages") and final_path.exists():
            raise ValueError("Incomplete conversion. Existing output preserved.")
        final_path = publish_output(path, final_path, content, output_format, unique=unique_output)
        return content, final_path, cost_info

    def _run_ai_chunks(self, chunks, ai_client, ai_model, custom_prompt=None,
                        check_cancel=None, progress_callback=None,
                        total_pages=1, checkpoint_dir=None, post_process=None):
        """Run AI enhancement over chunks with optional file-based checkpointing.

        When checkpoint_dir is provided, after each successful chunk we persist
        a single checkpoint.json (state + joined partial output + input hash)
        via atomic rename. On a subsequent run with the same checkpoint_dir
        and matching input hash, completed chunks are skipped and enhancement
        resumes from the last checkpoint. The atomic write guarantees disk
        state always reflects a consistent chunk boundary even across crashes.
        """
        import hashlib
        import os as _os

        resume_from = 0
        enhanced_parts = []
        input_tokens = 0
        output_tokens = 0

        identity = [__version__, type(ai_client).__name__, str(getattr(ai_client, "base_url", "")),
                    ai_model, custom_prompt or DEFAULT_PROMPT, chunks]
        input_hash = hashlib.sha256(json.dumps(identity).encode()).hexdigest()

        checkpoint_file = None
        if checkpoint_dir:
            checkpoint_dir = Path(checkpoint_dir)
            checkpoint_dir.mkdir(parents=True, exist_ok=True)
            checkpoint_file = checkpoint_dir / 'checkpoint.json'
            if checkpoint_file.exists():
                try:
                    state = json.loads(
                        checkpoint_file.read_text(encoding='utf-8'))
                    parts = state.get("parts", [])
                    if (state.get("input_hash") == input_hash and
                            state.get("total_chunks") == len(chunks) and
                            isinstance(parts, list) and 0 < len(parts) <= len(chunks) and
                            state.get("chunk_index") == len(parts) and
                            all(isinstance(part, str) and part.strip() for part in parts)):
                        enhanced_parts = parts
                        resume_from = len(parts)
                        input_tokens = state.get("input_tokens", 0)
                        output_tokens = state.get("output_tokens", 0)
                except (json.JSONDecodeError, OSError, AttributeError):
                    resume_from = 0

        for i, chunk in enumerate(chunks):
            if i < resume_from:
                continue
            if check_cancel and check_cancel():
                raise Exception("Conversion cancelled")
            if progress_callback:
                # Report progress at chunk granularity so the bar actually
                # moves during AI enhancement. Without this, the bar pegs
                # at 100% on chunk 1 and never advances.
                progress_callback(i + 1, len(chunks),
                                  f"AI chunk {i+1}/{len(chunks)}...")

            result = ai_client.enhance_markdown(
                chunk, model=ai_model, custom_prompt=custom_prompt)
            content = validated_text(result.get("content"))
            if post_process:
                content = validated_text(post_process(content, chunk))
            enhanced_parts.append(content)
            input_tokens += result['input_tokens']
            output_tokens += result['output_tokens']

            if checkpoint_file:
                payload = json.dumps({
                    'input_hash': input_hash,
                    'chunk_index': i + 1,
                    'total_chunks': len(chunks),
                    'input_tokens': input_tokens,
                    'output_tokens': output_tokens,
                    'parts': enhanced_parts,
                })
                tmp = checkpoint_file.with_suffix('.json.tmp')
                tmp.write_text(payload, encoding='utf-8')
                _os.replace(tmp, checkpoint_file)

        return enhanced_parts, input_tokens, output_tokens

    def _split_text(self, text, max_chars=12000):
        return list(split_text(text, max_chars))


