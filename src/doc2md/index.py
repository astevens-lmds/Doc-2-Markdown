"""Master index of a folder of Markdown files (moved from pdf_to_markdown.py)."""
from pathlib import Path

from .export import publish_output

class MasterIndexGenerator:
    """Generates a master index for converted files."""
    
    @staticmethod
    def generate_index(folder_path, ai_client=None, model=None):
        folder = Path(folder_path)
        if not folder.exists():
            return "Folder not found."
            
        md_files = list(folder.glob("*.md"))
        if not md_files:
            return "No markdown files found."
            
        index_content = ["# Master Document Index\n"]
        total_tokens = 0
        
        # Sort files by name
        md_files.sort(key=lambda x: x.name)
        
        for md_file in md_files:
            if md_file.name == "master_index.md":
                continue
                
            try:
                with open(md_file, 'r', encoding='utf-8') as f:
                    content = f.read()
                    
                # Rough token count
                tokens = len(content) // 4
                total_tokens += tokens
                
                summary = ""
                # Use AI for summary if available and cost effective (first 2k chars)
                if ai_client and model and len(content) > 100:
                    try:
                        prompt = f"Summarize the following document in one concise sentence:\n\n{content[:2000]}"
                        # Call API (simplified, assuming we can reuse client)
                         # Note: This is a synchronous call which might block UI if not careful.
                         # ideally this runs in a thread. 
                        pass 
                    except:
                        pass
                
                index_content.append(f"## [{md_file.name}]({md_file.name})")
                index_content.append(f"**Tokens:** {tokens}")
                # index_content.append(f"**Summary:** {summary}\n")
                index_content.append("")
                
            except Exception as e:
                 index_content.append(f"- {md_file.name} (Error reading file)")

        index_content.insert(1, f"**Total Documents:** {len(md_files)}")
        index_content.insert(2, f"**Total Project Tokens:** {total_tokens}\n---\n")

        output_file = folder / "master_index.md"
        return publish_output(folder, output_file, "\n".join(index_content), unique=True)


