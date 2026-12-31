"""Outlook MSG and RFC 822 EML readers (moved from pdf_to_markdown.py)."""
from email import policy
from email.parser import BytesParser

from .._deps import get_extract_msg

class EmailReader:
    def convert_msg_to_markdown(self, msg_path):
        """Convert Outlook MSG to Markdown."""
        extract_msg = get_extract_msg()
        msg = None
        if not extract_msg:
            raise Exception("extract-msg not installed.")
            
        try:
            msg = extract_msg.Message(msg_path)
            content = []
            
            # Header
            content.append(f"# Subject: {msg.subject}")
            content.append(f"**From:** {msg.sender}")
            content.append(f"**To:** {msg.to}")
            if msg.date:
                content.append(f"**Date:** {msg.date}")
            content.append("\n---")
            
            # Body
            body = msg.body
            content.append(body)
            
            return "\n\n".join(content), {'input_tokens': 0, 'output_tokens': 0}
        except Exception as e:
            raise Exception(f"MSG conversion failed: {str(e)}")
        finally:
            if msg is not None:
                msg.close()

    def convert_eml_to_markdown(self, eml_path):
        """Convert EML to Markdown."""
        try:
            with open(eml_path, 'rb') as f:
                msg = BytesParser(policy=policy.default).parse(f)
            
            content = []
            content.append(f"# Subject: {msg['subject']}")
            content.append(f"**From:** {msg['from']}")
            content.append(f"**To:** {msg['to']}")
            if msg['date']:
                content.append(f"**Date:** {msg['date']}")
            content.append("\n---")
            
            body = msg.get_body(preferencelist=('plain', 'html'))
            if body:
                content.append(body.get_content())
                
            return "\n\n".join(content), {'input_tokens': 0, 'output_tokens': 0}
        except Exception as e:
            raise Exception(f"EML conversion failed: {str(e)}")

