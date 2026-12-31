"""Legacy tkinter desktop app (moved from pdf_to_markdown.py; install the [gui] extra).

tkinter is imported inside ``PDFToMarkdownApp.__init__`` so that importing this
module, or the doc2md core, never needs Tk.
"""
import json
import os
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from .. import __version__, _deps
from .._deps import (
    HAS_DOCX, HAS_MSG, HAS_PDFPLUMBER, HAS_RAG, HAS_TABULA, HAS_TESSERACT, HAS_TIKA,
    check_dependencies,
)
from ..config import (
    _DATA_DIR, cloud_allowed, load_config, load_usage, require_cloud, save_config, save_usage,
    setup_java_environment,
)
from ..export import publish_output
from ..index import MasterIndexGenerator
from ..providers import DEFAULT_PROMPT, ClientFactory, LocalClient, provider_models
from ..readers import DocumentConverter

HAS_DND = _deps.HAS_DND


class PDFToMarkdownApp:
    """Main application GUI with all features."""

    def __init__(self):
        global tk, filedialog, messagebox, ttk, scrolledtext, simpledialog, DND_FILES, HAS_DND
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk, scrolledtext, simpledialog
        if HAS_DND:
            try:
                from tkinterdnd2 import DND_FILES, TkinterDnD
            except ImportError:
                HAS_DND = False
        # Use TkinterDnD if available for drag & drop support
        if HAS_DND:
            self.root = TkinterDnD.Tk()
        else:
            self.root = tk.Tk()

        self.root.title(f"Document to Markdown Converter Pro v{__version__}")
        self.root.geometry("950x850")
        self.root.minsize(850, 750)

        self.converter = None
        self.ai_client = None
        self.config = load_config()
        setup_java_environment(self.config)
        self.usage = load_usage()
        self.is_converting = False
        self.is_paused = False
        self.cancel_requested = False
        self.last_output_folder = None
        self.latest_outputs = {}
        self.conversion_queue = queue.Queue()
        self.preview_content = ""

        # Handle window closing to ensure clean shutdown
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)

        self.setup_ui()
        self.update_usage_display()
        self.setup_drag_drop()

    def setup_drag_drop(self):
        """Setup drag and drop functionality."""
        if HAS_DND:
            self.file_tree.drop_target_register(DND_FILES)
            self.file_tree.dnd_bind('<<Drop>>', self.on_drop)

    def on_drop(self, event):
        """Handle dropped files."""
        files = self.root.tk.splitlist(event.data)
        for f in files:
            ext = Path(f).suffix.lower()
            if ext in ['.pdf', '.docx', '.txt', '.msg', '.eml', '.epub', '.mobi']:
                self.add_file_to_list(f)
        self.update_status()
        self.estimate_total_cost()

    def setup_ui(self):
        """Set up the user interface."""
        # Create notebook for tabs
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=5, pady=5)

        # Main conversion tab
        main_tab = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(main_tab, text="Convert")

        # Settings tab
        settings_tab = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(settings_tab, text="Settings")

        # Preview tab
        preview_tab = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(preview_tab, text="Preview")

        # RAG/Vector tab
        rag_tab = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(rag_tab, text="RAG/Vector")

        self.setup_main_tab(main_tab)
        self.setup_settings_tab(settings_tab)
        self.setup_preview_tab(preview_tab)
        if cloud_allowed():
            self.setup_rag_tab(rag_tab)
        else:
            self.notebook.hide(rag_tab)

    def setup_main_tab(self, parent):
        """Setup the main conversion tab."""
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)

        # Title
        title_frame = ttk.Frame(parent)
        title_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        # Title
        title_frame = ttk.Frame(parent)
        title_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        title_label = ttk.Label(title_frame, text="Document to Markdown Converter Pro",
                                font=("Helvetica", 16, "bold"))
        title_label.pack(side="left")

        if HAS_DND:
            dnd_label = ttk.Label(title_frame, text="(Drag & Drop Enabled)", foreground="green")
            dnd_label.pack(side="left", padx=10)

            dnd_label.pack(side="left", padx=10)

        # File list frame
        file_frame = ttk.LabelFrame(parent, text="Files to Convert (drag files here)", padding="10")
        file_frame.grid(row=1, column=0, sticky="nsew", pady=5)
        file_frame.columnconfigure(0, weight=1)
        file_frame.rowconfigure(0, weight=1)

        # Treeview for file list
        columns = ("filename", "pages", "status", "cost")
        self.file_tree = ttk.Treeview(file_frame, columns=columns, show="headings", height=8)
        # Treeview for file list
        columns = ("filename", "pages", "status", "cost", "tokens")
        self.file_tree = ttk.Treeview(file_frame, columns=columns, show="headings", height=8)
        self.file_tree.heading("filename", text="File")
        self.file_tree.heading("pages", text="Pages")
        self.file_tree.heading("status", text="Status")
        self.file_tree.heading("cost", text="Est. Cost")
        self.file_tree.heading("tokens", text="Est. Tokens")
        self.file_tree.column("filename", width=300)
        self.file_tree.column("pages", width=50)
        self.file_tree.column("status", width=90)
        self.file_tree.column("cost", width=70)
        self.file_tree.column("tokens", width=70)

        # Context menu
        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(label="Remove", command=self.remove_selected)
        self.context_menu.add_command(label="Move Up", command=self.move_up)
        self.context_menu.add_command(label="Move Down", command=self.move_down)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="Copy Text to Clipboard", command=self.copy_clipboard_selected)
        self.context_menu.add_command(label="Open PDF", command=self.open_selected_pdf)
        self.context_menu.add_command(label="Preview Output", command=self.preview_selected)

        self.file_tree.bind("<Button-3>", self.show_context_menu)

        tree_scroll = ttk.Scrollbar(file_frame, orient="vertical", command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=tree_scroll.set)

        self.file_tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll.grid(row=0, column=1, sticky="ns")

        # Button frame for file operations
        btn_frame = ttk.Frame(file_frame)
        btn_frame.grid(row=1, column=0, columnspan=2, pady=(10, 0))

        ttk.Button(btn_frame, text="Add Files...", command=self.add_files).pack(side="left", padx=3)
        ttk.Button(btn_frame, text="Add Folder...", command=self.add_folder).pack(side="left", padx=3)
        ttk.Button(btn_frame, text="Remove", command=self.remove_selected).pack(side="left", padx=3)
        ttk.Button(btn_frame, text="Clear All", command=self.clear_all).pack(side="left", padx=3)

        ttk.Separator(btn_frame, orient="vertical").pack(side="left", padx=10, fill="y")

        ttk.Button(btn_frame, text="Merge All", command=self.merge_all_pdfs).pack(side="left", padx=3)
        ttk.Button(btn_frame, text="Master Index", command=self.generate_master_index).pack(side="left", padx=3)

        # Quick options frame
        quick_frame = ttk.LabelFrame(parent, text="Quick Options", padding="10")
        quick_frame.grid(row=2, column=0, sticky="ew", pady=5)

        self.use_ai = tk.BooleanVar(value=False)
        ttk.Checkbutton(quick_frame, text="AI Enhancement", variable=self.use_ai,
                        command=self.on_option_change).pack(side="left", padx=10)

        self.use_ocr = tk.BooleanVar(value=self.config.get('use_ocr', False))
        ocr_state = "normal" if HAS_TESSERACT else "disabled"
        ocr_check = ttk.Checkbutton(quick_frame, text="OCR (scanned)", variable=self.use_ocr,
                                    command=self.on_option_change, state=ocr_state)
        ocr_check.pack(side="left", padx=10)

        self.use_tables = tk.BooleanVar(value=self.config.get('use_table_detection', True))
        table_state = "normal" if HAS_PDFPLUMBER else "disabled"
        ttk.Checkbutton(quick_frame, text="Table Detection", variable=self.use_tables,
                        state=table_state).pack(side="left", padx=10)

        self.use_vision = tk.BooleanVar(value=False)
        ttk.Checkbutton(quick_frame, text="Vision AI", variable=self.use_vision,
                        command=self.on_option_change).pack(side="left", padx=10)

        self.skip_existing = tk.BooleanVar(value=self.config.get('skip_existing', False))
        ttk.Checkbutton(quick_frame, text="Skip Existing", variable=self.skip_existing).pack(side="left", padx=10)

        # Output format selection
        ttk.Label(quick_frame, text="Format:").pack(side="left", padx=(20, 5))
        self.output_format = tk.StringVar(value=self.config.get('output_format', 'markdown'))
        format_combo = ttk.Combobox(quick_frame, textvariable=self.output_format,
                                    values=["markdown", "html", "docx", "txt"], width=10, state="readonly")
        format_combo.pack(side="left", padx=5)

        # Model selection frame
        model_frame = ttk.LabelFrame(parent, text="AI Settings", padding="10")
        model_frame.grid(row=3, column=0, sticky="ew", pady=5)
        model_frame.columnconfigure(1, weight=1)

        provider = self.config["active_provider"]
        ttk.Label(model_frame, text=f"{provider} model:").grid(row=0, column=0, sticky="w", padx=5)
        models = provider_models(provider, self.config)
        selected = self.config["default_model"]
        self.model_var = tk.StringVar(value=selected if selected in models else "")
        model_combo = ttk.Combobox(model_frame, textvariable=self.model_var, state="readonly",
                                   width=45, values=list(models))
        model_combo.grid(row=0, column=1, sticky="w", padx=5)
        model_combo.bind('<<ComboboxSelected>>', lambda e: self.estimate_total_cost())

        # Budget display
        ttk.Label(model_frame, text="Budget:").grid(row=0, column=2, sticky="w", padx=(20, 5))
        self.budget_label = ttk.Label(model_frame, text="$0.00 / $30.00")
        self.budget_label.grid(row=0, column=3, sticky="w")

        self.budget_progress = ttk.Progressbar(model_frame, length=150, mode='determinate')
        self.budget_progress.grid(row=0, column=4, padx=10)

        # Estimated cost
        ttk.Label(model_frame, text="Est. Total:").grid(row=1, column=0, sticky="w", padx=5, pady=(5, 0))
        self.est_cost_label = ttk.Label(model_frame, text="$0.0000", foreground="blue")
        self.est_cost_label.grid(row=1, column=1, sticky="w", padx=5, pady=(5, 0))

        # Output settings frame
        output_frame = ttk.LabelFrame(parent, text="Output Settings", padding="10")
        output_frame.grid(row=4, column=0, sticky="ew", pady=5)
        output_frame.columnconfigure(1, weight=1)

        self.output_same_dir = tk.BooleanVar(value=True)
        ttk.Radiobutton(output_frame, text="Same directory as PDF",
                        variable=self.output_same_dir, value=True,
                        command=self.toggle_output_dir).grid(row=0, column=0, sticky="w")
        
        self.wrap_xml = tk.BooleanVar(value=False)
        ttk.Checkbutton(output_frame, text="Wrap in XML Tags", variable=self.wrap_xml).grid(row=0, column=4, sticky="w", padx=10)

        ttk.Radiobutton(output_frame, text="Custom:",
                        variable=self.output_same_dir, value=False,
                        command=self.toggle_output_dir).grid(row=0, column=1, sticky="w")

        self.output_dir = tk.StringVar()
        self.output_dir_entry = ttk.Entry(output_frame, textvariable=self.output_dir, width=40, state="disabled")
        self.output_dir_entry.grid(row=0, column=2, sticky="ew", padx=5)

        self.browse_output_btn = ttk.Button(output_frame, text="Browse...",
                                            command=self.browse_output_dir, state="disabled")
        self.browse_output_btn.grid(row=0, column=3, padx=5)

        # Filename template
        ttk.Label(output_frame, text="Name Template:").grid(row=1, column=0, sticky="w", pady=(5, 0))
        self.name_template = tk.StringVar(value=self.config.get('output_template', '{name}'))
        template_entry = ttk.Entry(output_frame, textvariable=self.name_template, width=30)
        template_entry.grid(row=1, column=1, columnspan=2, sticky="w", padx=5, pady=(5, 0))
        ttk.Label(output_frame, text="({name}, {date}, {pages})", foreground="gray").grid(
            row=1, column=3, sticky="w", pady=(5, 0))

        # Progress frame
        progress_frame = ttk.Frame(parent)
        progress_frame.grid(row=5, column=0, sticky="ew", pady=10)
        progress_frame.columnconfigure(0, weight=1)

        ttk.Label(progress_frame, text="Progress:").grid(row=0, column=0, sticky="w")
        self.overall_progress_var = tk.DoubleVar()
        self.overall_progress_bar = ttk.Progressbar(progress_frame, variable=self.overall_progress_var,
                                                    maximum=100, mode='determinate')
        self.overall_progress_bar.grid(row=1, column=0, sticky="ew", pady=(2, 5))

        self.progress_label = ttk.Label(progress_frame, text="Ready")
        self.progress_label.grid(row=2, column=0)

        # Control buttons
        control_frame = ttk.Frame(parent)
        control_frame.grid(row=6, column=0, pady=10)

        self.convert_btn = ttk.Button(control_frame, text="Convert All",
                                      command=self.start_conversion)
        self.convert_btn.pack(side="left", padx=5)

        self.pause_btn = ttk.Button(control_frame, text="Pause", command=self.toggle_pause, state="disabled")
        self.pause_btn.pack(side="left", padx=5)

        self.cancel_btn = ttk.Button(control_frame, text="Cancel", command=self.cancel_conversion, state="disabled")
        self.cancel_btn.pack(side="left", padx=5)

        ttk.Separator(control_frame, orient="vertical").pack(side="left", padx=10, fill="y")

        self.open_folder_btn = ttk.Button(control_frame, text="Open Output Folder",
                                          command=self.open_output_folder, state="disabled")
        self.open_folder_btn.pack(side="left", padx=5)


        # Log frame
        log_frame = ttk.LabelFrame(parent, text="Log", padding="5")
        log_frame.grid(row=7, column=0, sticky="nsew", pady=5)
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        parent.rowconfigure(7, weight=1)

        self.log_text = scrolledtext.ScrolledText(log_frame, wrap=tk.WORD, height=18)
        self.log_text.grid(row=0, column=0, sticky="nsew")

        # Status bar
        self.status_var = tk.StringVar(value="Add files to convert")
        status_bar = ttk.Label(parent, textvariable=self.status_var, relief="sunken")
        status_bar.grid(row=8, column=0, sticky="ew", pady=(5, 0))

    def safe_update(self, callback):
        """Thread-safe method to update GUI from worker threads."""
        try:
            self.root.after(0, callback)
            self.root.after(1, lambda: self.root.update_idletasks())
        except RuntimeError:
            # If main loop is not running, skip the update
            pass

    def setup_settings_tab(self, parent):
        """Setup the settings tab."""
        parent.columnconfigure(0, weight=1)

        # API Settings
        api_frame = ttk.LabelFrame(parent, text="API Configuration", padding="15")
        api_frame.grid(row=0, column=0, sticky="ew", pady=5)
        api_frame.columnconfigure(1, weight=1)

        ttk.Label(api_frame, text="Configure the endpoint and model in the web app, then reopen this window.").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=5)
        ttk.Button(api_frame, text="Save budget", command=self.save_api_key).grid(row=0, column=2, padx=5)

        ttk.Label(api_frame, text="Monthly Budget ($):").grid(row=1, column=0, sticky="w", pady=5)
        self.budget_var = tk.StringVar(value=str(self.config.get('monthly_budget', 30.0)))
        budget_entry = ttk.Entry(api_frame, textvariable=self.budget_var, width=10)
        budget_entry.grid(row=1, column=1, sticky="w", padx=5)

        ttk.Button(api_frame, text="Reset Usage", command=self.reset_usage).grid(row=1, column=2, padx=5)

        # Custom Prompt
        prompt_frame = ttk.LabelFrame(parent, text="Custom AI Prompt", padding="15")
        prompt_frame.grid(row=1, column=0, sticky="nsew", pady=5)
        prompt_frame.columnconfigure(0, weight=1)
        prompt_frame.rowconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)

        self.custom_prompt_text = scrolledtext.ScrolledText(prompt_frame, wrap=tk.WORD, height=10)
        self.custom_prompt_text.grid(row=0, column=0, sticky="nsew")
        self.custom_prompt_text.insert("1.0", self.config.get('custom_prompt', '') or DEFAULT_PROMPT)

        prompt_btn_frame = ttk.Frame(prompt_frame)
        prompt_btn_frame.grid(row=1, column=0, pady=(10, 0))

        ttk.Button(prompt_btn_frame, text="Save Prompt", command=self.save_custom_prompt).pack(side="left", padx=5)
        ttk.Button(prompt_btn_frame, text="Reset to Default", command=self.reset_prompt).pack(side="left", padx=5)

        ttk.Label(prompt_frame, text="Use {text} as placeholder for PDF content",
                  foreground="gray").grid(row=2, column=0, pady=(5, 0))

        # Processing Settings
        proc_frame = ttk.LabelFrame(parent, text="Processing Settings", padding="15")
        proc_frame.grid(row=2, column=0, sticky="ew", pady=5)

        ttk.Label(proc_frame, text="Parallel Workers:").pack(side="left", padx=5)
        self.workers_var = tk.StringVar(value=str(self.config.get('parallel_workers', 2)))
        workers_spin = ttk.Spinbox(proc_frame, from_=1, to=8, width=5, textvariable=self.workers_var)
        workers_spin.pack(side="left", padx=5)

        self.include_metadata = tk.BooleanVar(value=self.config.get('include_metadata', True))
        ttk.Checkbutton(proc_frame, text="Include Metadata", variable=self.include_metadata).pack(side="left", padx=20)

        self.extract_images = tk.BooleanVar(value=True)
        ttk.Checkbutton(proc_frame, text="Extract Images", variable=self.extract_images).pack(side="left", padx=10)

        # Feature status
        status_frame = ttk.LabelFrame(parent, text="Feature Status", padding="15")
        status_frame.grid(row=3, column=0, sticky="ew", pady=5)

        features = [
            ("Drag & Drop", HAS_DND, "tkinterdnd2"),
            ("Table Detection", HAS_PDFPLUMBER, "pdfplumber"),
            ("OCR Support", HAS_TESSERACT, "pytesseract"),
            ("DOCX Export", HAS_DOCX, "python-docx"),
            ("DOCX/MSG Import", HAS_DOCX and HAS_MSG, "python-docx extract-msg"),
            ("Java", os.environ.get("JAVA_HOME") is not None, "JDK"),
            ("Tika (Better Text)", HAS_TIKA, "tika"),
            ("Tabula (Better Tables)", HAS_TABULA, "tabula-py")
        ]

        for i, (name, available, pkg) in enumerate(features):
            color = "green" if available else "red"
            status = "Available" if available else f"Install: pip install {pkg}"
            ttk.Label(status_frame, text=f"{name}:", font=("", 9, "bold")).grid(row=i, column=0, sticky="w", padx=5)
            ttk.Label(status_frame, text=status, foreground=color).grid(row=i, column=1, sticky="w", padx=5)

    def setup_preview_tab(self, parent):
        """Setup the preview tab."""
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)

        # Preview controls
        ctrl_frame = ttk.Frame(parent)
        ctrl_frame.grid(row=0, column=0, sticky="ew", pady=5)

        ttk.Button(ctrl_frame, text="Preview Selected File", command=self.preview_selected).pack(side="left", padx=5)
        ttk.Button(ctrl_frame, text="Refresh", command=self.refresh_preview).pack(side="left", padx=5)

        # Preview text
        self.preview_text = scrolledtext.ScrolledText(parent, wrap=tk.WORD, font=("Consolas", 10))
        self.preview_text.grid(row=1, column=0, sticky="nsew")

    def setup_rag_tab(self, parent):
        """Setup the RAG/Vector tab for vector database management and search."""
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(2, weight=1)  # Results area gets extra space

        # Initialize RAG components
        self.vector_store = None
        self.embedding_client = None
        self.hybrid_retriever = None

        # ============== Status Frame ==============
        status_frame = ttk.LabelFrame(parent, text="Vector Database Status", padding="10")
        status_frame.grid(row=0, column=0, sticky="ew", pady=5)
        status_frame.columnconfigure(1, weight=1)

        # Status labels
        self.rag_status_var = tk.StringVar(value="Not initialized")
        self.rag_docs_var = tk.StringVar(value="Documents: 0")
        self.rag_chunks_var = tk.StringVar(value="Chunks: 0")
        self.rag_size_var = tk.StringVar(value="Size: 0 MB")

        ttk.Label(status_frame, text="Status:").grid(row=0, column=0, sticky="w", padx=5)
        ttk.Label(status_frame, textvariable=self.rag_status_var).grid(row=0, column=1, sticky="w", padx=5)
        ttk.Label(status_frame, textvariable=self.rag_docs_var).grid(row=0, column=2, sticky="w", padx=15)
        ttk.Label(status_frame, textvariable=self.rag_chunks_var).grid(row=0, column=3, sticky="w", padx=15)
        ttk.Label(status_frame, textvariable=self.rag_size_var).grid(row=0, column=4, sticky="w", padx=15)

        # Initialize button
        ttk.Button(status_frame, text="Initialize RAG", command=self.initialize_rag).grid(row=0, column=5, padx=10)
        ttk.Button(status_frame, text="Refresh Stats", command=self.refresh_rag_stats).grid(row=0, column=6, padx=5)

        # ============== Document Management Frame ==============
        doc_frame = ttk.LabelFrame(parent, text="Document Management", padding="10")
        doc_frame.grid(row=1, column=0, sticky="ew", pady=5)
        doc_frame.columnconfigure(0, weight=1)

        # Document list
        doc_list_frame = ttk.Frame(doc_frame)
        doc_list_frame.grid(row=0, column=0, sticky="ew")
        doc_list_frame.columnconfigure(0, weight=1)

        # Treeview for documents
        columns = ("source_file", "doc_type", "chunks", "date")
        self.rag_doc_tree = ttk.Treeview(doc_list_frame, columns=columns, show="headings", height=5)
        self.rag_doc_tree.heading("source_file", text="Document")
        self.rag_doc_tree.heading("doc_type", text="Type")
        self.rag_doc_tree.heading("chunks", text="Chunks")
        self.rag_doc_tree.heading("date", text="Date Added")
        self.rag_doc_tree.column("source_file", width=300)
        self.rag_doc_tree.column("doc_type", width=100)
        self.rag_doc_tree.column("chunks", width=80)
        self.rag_doc_tree.column("date", width=150)
        self.rag_doc_tree.grid(row=0, column=0, sticky="ew")

        # Scrollbar for doc list
        doc_scroll = ttk.Scrollbar(doc_list_frame, orient="vertical", command=self.rag_doc_tree.yview)
        doc_scroll.grid(row=0, column=1, sticky="ns")
        self.rag_doc_tree.configure(yscrollcommand=doc_scroll.set)

        # Document action buttons
        doc_btn_frame = ttk.Frame(doc_frame)
        doc_btn_frame.grid(row=1, column=0, sticky="w", pady=5)

        ttk.Button(doc_btn_frame, text="Vectorize Folder", command=self.vectorize_folder).pack(side="left", padx=5)
        ttk.Button(doc_btn_frame, text="Delete Selected", command=self.delete_from_vector_db).pack(side="left", padx=5)
        ttk.Button(doc_btn_frame, text="Refresh List", command=self.refresh_rag_doc_list).pack(side="left", padx=5)

        # Doc type selector
        ttk.Label(doc_btn_frame, text="Doc Type:").pack(side="left", padx=(20, 5))
        self.rag_doc_type_var = tk.StringVar(value=self.config.get('rag_settings', {}).get('default_doc_type', 'default'))
        doc_type_combo = ttk.Combobox(doc_btn_frame, textvariable=self.rag_doc_type_var, width=12, state="readonly")
        doc_type_combo['values'] = ['default', 'statute', 'case_law', 'treatise', 'rule', 'contract', 'pleading']
        doc_type_combo.pack(side="left", padx=5)

        # ============== Search Frame ==============
        search_frame = ttk.LabelFrame(parent, text="Retrieval Search", padding="10")
        search_frame.grid(row=2, column=0, sticky="nsew", pady=5)
        search_frame.columnconfigure(0, weight=1)
        search_frame.rowconfigure(2, weight=1)

        # Query input
        query_frame = ttk.Frame(search_frame)
        query_frame.grid(row=0, column=0, sticky="ew", pady=5)
        query_frame.columnconfigure(1, weight=1)

        ttk.Label(query_frame, text="Query:").grid(row=0, column=0, sticky="w", padx=5)
        self.rag_query_var = tk.StringVar()
        query_entry = ttk.Entry(query_frame, textvariable=self.rag_query_var, width=60)
        query_entry.grid(row=0, column=1, sticky="ew", padx=5)
        query_entry.bind('<Return>', lambda e: self.search_vector_db())

        ttk.Button(query_frame, text="Search", command=self.search_vector_db).grid(row=0, column=2, padx=5)

        # Search options
        opt_frame = ttk.Frame(search_frame)
        opt_frame.grid(row=1, column=0, sticky="w", pady=5)

        ttk.Label(opt_frame, text="k:").pack(side="left", padx=5)
        self.rag_k_var = tk.StringVar(value=str(self.config.get('rag_settings', {}).get('retrieval_k', 10)))
        k_spin = ttk.Spinbox(opt_frame, from_=1, to=50, width=5, textvariable=self.rag_k_var)
        k_spin.pack(side="left", padx=5)

        self.rag_hybrid_var = tk.BooleanVar(value=self.config.get('rag_settings', {}).get('hybrid_search', True))
        ttk.Checkbutton(opt_frame, text="Hybrid Search (BM25 + Dense)", variable=self.rag_hybrid_var).pack(side="left", padx=15)

        # Results treeview
        results_frame = ttk.Frame(search_frame)
        results_frame.grid(row=2, column=0, sticky="nsew", pady=5)
        results_frame.columnconfigure(0, weight=1)
        results_frame.rowconfigure(0, weight=1)

        result_cols = ("score", "source", "section", "preview")
        self.rag_results_tree = ttk.Treeview(results_frame, columns=result_cols, show="headings", height=8)
        self.rag_results_tree.heading("score", text="Score")
        self.rag_results_tree.heading("source", text="Source")
        self.rag_results_tree.heading("section", text="Section")
        self.rag_results_tree.heading("preview", text="Preview")
        self.rag_results_tree.column("score", width=60)
        self.rag_results_tree.column("source", width=150)
        self.rag_results_tree.column("section", width=150)
        self.rag_results_tree.column("preview", width=400)
        self.rag_results_tree.grid(row=0, column=0, sticky="nsew")
        self.rag_results_tree.bind('<<TreeviewSelect>>', self.on_rag_result_select)

        result_scroll = ttk.Scrollbar(results_frame, orient="vertical", command=self.rag_results_tree.yview)
        result_scroll.grid(row=0, column=1, sticky="ns")
        self.rag_results_tree.configure(yscrollcommand=result_scroll.set)

        # Chunk preview
        ttk.Label(search_frame, text="Full Chunk:").grid(row=3, column=0, sticky="w", pady=(10, 0))
        self.rag_chunk_preview = scrolledtext.ScrolledText(search_frame, wrap=tk.WORD, height=8, font=("Consolas", 9))
        self.rag_chunk_preview.grid(row=4, column=0, sticky="ew", pady=5)

        # Store search results for preview
        self.rag_search_results = []

        # ============== Settings Frame ==============
        settings_frame = ttk.LabelFrame(parent, text="RAG Settings", padding="10")
        settings_frame.grid(row=3, column=0, sticky="ew", pady=5)

        self.rag_auto_vectorize_var = tk.BooleanVar(value=self.config.get('rag_settings', {}).get('auto_vectorize', False))
        ttk.Checkbutton(settings_frame, text="Auto-vectorize after conversion",
                       variable=self.rag_auto_vectorize_var, command=self.save_rag_settings).pack(side="left", padx=10)

        self.rag_enabled_var = tk.BooleanVar(value=self.config.get('rag_settings', {}).get('enabled', False))
        ttk.Checkbutton(settings_frame, text="RAG Enabled",
                       variable=self.rag_enabled_var, command=self.save_rag_settings).pack(side="left", padx=10)

        # Check if RAG is available
        if not HAS_RAG:
            self.rag_status_var.set("RAG module not available - install dependencies")

    def initialize_rag(self):
        """Initialize the RAG components (vector store, embedding client)."""
        if not HAS_RAG:
            messagebox.showerror("Error", "RAG module not available.\n\nInstall dependencies:\npip install chromadb openai rank-bm25")
            return

        require_cloud()
        api_key = self.config["api_keys"].get("openai", "")
        if not api_key:
            messagebox.showerror("Error", "Set an OpenAI key in web settings.")
            return

        try:
            self.rag_status_var.set("Initializing...")
            self.root.update()

            # Get vector DB path
            rag_settings = self.config.get('rag_settings', {})
            vector_db_path = rag_settings.get('vector_db_path', './vector_db')
            if not os.path.isabs(vector_db_path):
                vector_db_path = os.path.join(str(_DATA_DIR), vector_db_path)

            # Initialize components (uses ChromaDB if available, falls back to numpy-based store)
            from ..rag import get_vector_store, EmbeddingClient, HybridRetriever
            self.vector_store = get_vector_store(persist_dir=vector_db_path)
            self.embedding_client = EmbeddingClient(api_key=api_key, model=rag_settings.get('embedding_model', 'text-embedding-3-large'))
            self.hybrid_retriever = HybridRetriever(self.vector_store, self.embedding_client)

            self.rag_status_var.set("Ready")
            self.refresh_rag_stats()
            self.refresh_rag_doc_list()
            self.log("RAG system initialized successfully")

        except Exception as e:
            self.rag_status_var.set(f"Error: {str(e)[:50]}")
            messagebox.showerror("RAG Initialization Error", str(e))

    def refresh_rag_stats(self):
        """Refresh vector database statistics."""
        if not self.vector_store:
            return

        try:
            stats = self.vector_store.get_stats()
            self.rag_docs_var.set(f"Documents: {stats['total_documents']}")
            self.rag_chunks_var.set(f"Chunks: {stats['total_chunks']}")
            self.rag_size_var.set(f"Size: {stats['size_mb']:.1f} MB")
        except Exception as e:
            self.log(f"Error refreshing RAG stats: {e}")

    def refresh_rag_doc_list(self):
        """Refresh the document list in RAG tab."""
        if not self.vector_store:
            return

        # Clear existing
        for item in self.rag_doc_tree.get_children():
            self.rag_doc_tree.delete(item)

        try:
            docs = self.vector_store.list_documents()
            for doc in docs:
                self.rag_doc_tree.insert('', 'end', iid=doc['doc_id'], values=(
                    doc.get('source_file', 'Unknown'),
                    doc.get('doc_type', 'default'),
                    doc.get('chunk_count', 0),
                    doc.get('date', '')[:10] if doc.get('date') else ''
                ))
        except Exception as e:
            self.log(f"Error refreshing doc list: {e}")

    def vectorize_folder(self):
        """Vectorize all markdown files in a folder."""
        if not self.vector_store or not self.embedding_client:
            messagebox.showinfo("Info", "Please initialize RAG first (click 'Initialize RAG' button)")
            return

        folder = filedialog.askdirectory(title="Select folder with Markdown files")
        if not folder:
            return

        # Find all markdown files
        md_files = list(Path(folder).glob("*.md"))
        if not md_files:
            messagebox.showinfo("Info", "No markdown files found in folder")
            return

        doc_type = self.rag_doc_type_var.get()

        # Run vectorization in background
        def vectorize_all():
            from ..rag import vectorize_markdown_file
            total = len(md_files)
            success = 0
            for i, md_path in enumerate(md_files):
                try:
                    self.safe_update(lambda p=i, t=total: self.rag_status_var.set(f"Vectorizing {p+1}/{t}..."))
                    doc_id, chunks = vectorize_markdown_file(
                        str(md_path),
                        self.vector_store,
                        self.embedding_client,
                        doc_type=doc_type
                    )
                    if doc_id:
                        success += 1
                        self.safe_update(lambda: self.log(f"Vectorized: {md_path.name} ({chunks} chunks)"))
                except Exception as e:
                    self.safe_update(lambda msg=f"Error vectorizing {md_path.name}: {e}": self.log(msg))

            self.safe_update(lambda: self.rag_status_var.set("Ready"))
            self.safe_update(self.refresh_rag_stats)
            self.safe_update(self.refresh_rag_doc_list)
            self.safe_update(lambda: messagebox.showinfo("Complete", f"Vectorized {success}/{total} files"))

            # Refresh BM25 index for hybrid search
            if self.hybrid_retriever:
                self.hybrid_retriever.refresh_index()

        threading.Thread(target=vectorize_all, daemon=True).start()

    def delete_from_vector_db(self):
        """Delete selected documents from vector store."""
        if not self.vector_store:
            return

        selected = self.rag_doc_tree.selection()
        if not selected:
            messagebox.showinfo("Info", "Select documents to delete")
            return

        if not messagebox.askyesno("Confirm", f"Delete {len(selected)} document(s) from vector database?"):
            return

        for doc_id in selected:
            try:
                count = self.vector_store.delete_document(doc_id)
                self.log(f"Deleted document {doc_id} ({count} chunks)")
            except Exception as e:
                self.log(f"Error deleting {doc_id}: {e}")

        self.refresh_rag_stats()
        self.refresh_rag_doc_list()

        # Refresh BM25 index
        if self.hybrid_retriever:
            self.hybrid_retriever.refresh_index()

    def search_vector_db(self):
        """Execute a search query on the vector database."""
        if not self.hybrid_retriever:
            messagebox.showinfo("Info", "Please initialize RAG first")
            return

        query = self.rag_query_var.get().strip()
        if not query:
            return

        try:
            k = int(self.rag_k_var.get())
        except ValueError:
            k = 10

        use_hybrid = self.rag_hybrid_var.get()

        # Clear previous results
        for item in self.rag_results_tree.get_children():
            self.rag_results_tree.delete(item)
        self.rag_chunk_preview.delete('1.0', tk.END)

        try:
            self.rag_status_var.set("Searching...")
            self.root.update()

            results = self.hybrid_retriever.retrieve(query, k=k, use_hybrid=use_hybrid)
            self.rag_search_results = results

            for i, result in enumerate(results):
                # Parse section hierarchy from metadata
                section = ""
                if result.metadata.get('section_hierarchy'):
                    try:
                        hierarchy = json.loads(result.metadata['section_hierarchy']) if isinstance(result.metadata['section_hierarchy'], str) else result.metadata['section_hierarchy']
                        section = " > ".join(hierarchy[-2:]) if len(hierarchy) > 1 else (hierarchy[0] if hierarchy else "")
                    except:
                        section = ""

                # Truncate preview
                preview = result.chunk_text[:100].replace('\n', ' ') + "..."

                self.rag_results_tree.insert('', 'end', iid=str(i), values=(
                    f"{result.score:.3f}",
                    result.metadata.get('source_file', 'Unknown'),
                    section,
                    preview
                ))

            self.rag_status_var.set(f"Found {len(results)} results")
            self.log(f"Search '{query[:30]}...' returned {len(results)} results")

        except Exception as e:
            self.rag_status_var.set("Error")
            messagebox.showerror("Search Error", str(e))

    def on_rag_result_select(self, event):
        """Handle selection of a search result to show full chunk."""
        selected = self.rag_results_tree.selection()
        if not selected or not self.rag_search_results:
            return

        try:
            idx = int(selected[0])
            if 0 <= idx < len(self.rag_search_results):
                result = self.rag_search_results[idx]
                self.rag_chunk_preview.delete('1.0', tk.END)

                # Show metadata header
                meta_info = f"Source: {result.metadata.get('source_file', 'Unknown')}\n"
                meta_info += f"Score: {result.score:.4f} | Type: {result.metadata.get('doc_type', 'default')}\n"
                if result.metadata.get('page_range'):
                    meta_info += f"Pages: {result.metadata['page_range']}\n"
                meta_info += "-" * 50 + "\n\n"

                self.rag_chunk_preview.insert('1.0', meta_info + result.chunk_text)
        except Exception as e:
            pass

    def save_rag_settings(self):
        """Save RAG settings to config."""
        rag_settings = self.config.get('rag_settings', {})
        rag_settings['enabled'] = self.rag_enabled_var.get()
        rag_settings['auto_vectorize'] = self.rag_auto_vectorize_var.get()
        rag_settings['hybrid_search'] = self.rag_hybrid_var.get()
        rag_settings['default_doc_type'] = self.rag_doc_type_var.get()

        try:
            rag_settings['retrieval_k'] = int(self.rag_k_var.get())
        except ValueError:
            pass

        self.config['rag_settings'] = rag_settings
        save_config(self.config)

    def vectorize_document(self, md_path, metadata=None):
        """Vectorize a single converted markdown file (called after conversion)."""
        if not HAS_RAG or not self.vector_store or not self.embedding_client:
            return

        if not self.config.get('rag_settings', {}).get('auto_vectorize', False):
            return

        try:
            doc_type = self.config.get('rag_settings', {}).get('default_doc_type', 'default')
            from ..rag import vectorize_markdown_file
            doc_id, chunks = vectorize_markdown_file(
                str(md_path),
                self.vector_store,
                self.embedding_client,
                doc_type=doc_type,
                source_metadata=metadata
            )
            if doc_id:
                self.log(f"Auto-vectorized: {Path(md_path).name} ({chunks} chunks)")

                # Refresh index in background
                if self.hybrid_retriever:
                    threading.Thread(target=self.hybrid_retriever.refresh_index, daemon=True).start()

        except Exception as e:
            self.log(f"Auto-vectorization error: {e}")

    def show_context_menu(self, event):
        """Show context menu on right-click."""
        item = self.file_tree.identify_row(event.y)
        if item:
            self.file_tree.selection_set(item)
            self.context_menu.post(event.x_root, event.y_root)

    def move_up(self):
        """Move selected item up in the list."""
        selected = self.file_tree.selection()
        if not selected:
            return
        for item in selected:
            idx = self.file_tree.index(item)
            if idx > 0:
                self.file_tree.move(item, '', idx - 1)

    def move_down(self):
        """Move selected item down in the list."""
        selected = self.file_tree.selection()
        if not selected:
            return
        for item in reversed(selected):
            idx = self.file_tree.index(item)
            self.file_tree.move(item, '', idx + 1)

    def open_selected_pdf(self):
        """Open the selected PDF file."""
        selected = self.file_tree.selection()
        if selected:
            values = self.file_tree.item(selected[0])['values']
            if values:
                os.startfile(values[0])

    def preview_selected(self):
        """Preview the selected file's conversion."""
        selected = self.file_tree.selection()
        if not selected:
            messagebox.showinfo("No Selection", "Please select a file to preview.")
            return

        values = self.file_tree.item(selected[0])['values']
        if not values:
            return

        pdf_path = values[0]

        # Check if output already exists
        output_path = self.latest_outputs.get(pdf_path) or Path(self.get_output_path(pdf_path))
        if output_path.exists():
            with open(output_path, 'r', encoding='utf-8') as f:
                content = f.read()
            self.preview_text.delete("1.0", tk.END)
            self.preview_text.insert("1.0", content)
            self.notebook.select(2)  # Switch to preview tab
        else:
            messagebox.showinfo("Not Converted", "Convert the file first to see preview.")
            
    def copy_clipboard_selected(self):
        """Copy selected file conversion to clipboard."""
        selected = self.file_tree.selection()
        if not selected:
            return
            
        values = self.file_tree.item(selected[0])['values']
        pdf_path = values[0]
        output_path = self.latest_outputs.get(pdf_path) or Path(self.get_output_path(pdf_path))
        
        if output_path.exists():
            try:
                with open(output_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                self.root.clipboard_clear()
                self.root.clipboard_append(content)
                messagebox.showinfo("Copied", "Content copied to clipboard!")
            except Exception as e:
                messagebox.showerror("Error", f"Failed to copy: {e}")
        else:
            messagebox.showinfo("Info", "File not converted yet.")
            
    def generate_master_index(self):
        """Generate master index for the output folder in a background thread."""
        if not self.last_output_folder:
             # Try to guess based on first item
             items = self.file_tree.get_children()
             if items:
                 val = self.file_tree.item(items[0])['values']
                 path = Path(val[0])
                 if self.output_same_dir.get():
                     self.last_output_folder = str(path.parent / "Markdown Converted Files")
        
        if not self.last_output_folder or not Path(self.last_output_folder).exists():
            messagebox.showinfo("Index", "No output folder available to index. Convert files first.")
            return

        def run_index():
            try:
                self.safe_update(lambda: self.log(f"Generating Master Index for: {self.last_output_folder}..."))
                outfile = MasterIndexGenerator.generate_index(self.last_output_folder)
                self.safe_update(lambda: self.log(f"Master Index generated: {outfile}"))
                self.safe_update(lambda: messagebox.showinfo("Success", f"Master Index generated at:\n{outfile}"))
                self.safe_update(lambda: os.startfile(outfile))
            except Exception as e:
                self.safe_update(lambda e=e: self.log(f"Index generation failed: {e}"))
                self.safe_update(lambda e=e: messagebox.showerror("Error", f"Failed to generate index: {e}"))

        thread = threading.Thread(target=run_index)
        thread.daemon = True
        thread.start()

    def refresh_preview(self):
        """Refresh the preview."""
        self.preview_selected()

    def merge_all_pdfs(self):
        """Merge all PDFs into a single markdown file."""
        items = self.file_tree.get_children()
        if len(items) < 2:
            messagebox.showinfo("Merge", "Add at least 2 PDF files to merge.")
            return

        output_file = filedialog.asksaveasfilename(
            title="Save Merged Markdown As",
            defaultextension=".md",
            filetypes=[("Markdown files", "*.md")]
        )

        if not output_file:
            return

        self.log("Starting merge operation...")

        try:
            if self.converter is None:
                self.converter = DocumentConverter()

            merged_content = []

            for idx, item in enumerate(items):
                values = self.file_tree.item(item)['values']
                pdf_path = values[0]

                self.log(f"Processing: {Path(pdf_path).name}")

                if Path(pdf_path).resolve() == Path(output_file).resolve() or (
                        Path(output_file).exists() and Path(output_file).samefile(pdf_path)):
                    raise ValueError("Cannot merge over an input document")
                content, _, metrics = self.converter.convert_pdf_to_markdown(
                    pdf_path,
                    output_path=None,
                    extract_images=False,
                    detect_headers=True,
                    use_ai=False, _publish=False
                )
                if metrics.get("failed_pages"):
                    raise ValueError(f"Review failed pages in {Path(pdf_path).name}")

                merged_content.append(f"# {Path(pdf_path).stem}\n\n{content}")

            final_content = "\n\n---\n\n".join(merged_content)

            output_file = publish_output(pdf_path, output_file, final_content, unique=True)

            self.log(f"Merged {len(items)} files to: {output_file}")
            self.last_output_folder = str(Path(output_file).parent)
            self.open_folder_btn.config(state="normal")

            messagebox.showinfo("Success", f"Merged {len(items)} PDFs successfully!")

        except Exception as e:
            self.log(f"Merge error: {str(e)}")
            messagebox.showerror("Error", f"Merge failed: {str(e)}")

    def on_option_change(self):
        """Handle option changes to update cost estimate."""
        self.estimate_total_cost()

    def estimate_total_cost(self):
        """Estimate total cost for all files."""
        if not self.use_ai.get():
            self.est_cost_label.config(text="$0.0000 (Local)")
            return

        items = self.file_tree.get_children()
        if not items:
            self.est_cost_label.config(text="$0.0000")
            return

        try:
            if self.converter is None:
                self.converter = DocumentConverter()

            total_chars = 0
            for item in items:
                values = self.file_tree.item(item)['values']
                pdf_path = values[0]

                # Estimate chars from page count (rough: 2000 chars per page)
                try:
                    import pymupdf as fitz
                    doc = fitz.open(pdf_path)
                    pages = len(doc)
                    doc.close()
                    total_chars += pages * 2000
                except:
                    total_chars += 10000  # Default estimate

            model = self.get_selected_model()
            if self.ai_client is None:
                provider = self.config['active_provider']
                api_key = self.config.get('api_keys', {}).get(provider, '')
                if api_key or provider == "local":
                    self.ai_client = ClientFactory.get_client(provider, api_key, self.config["local_base_url"])

            if self.ai_client:
                est_cost = self.ai_client.estimate_cost(total_chars, model)
                self.est_cost_label.config(text=f"${est_cost:.4f}")

                # Update individual file estimates
                for item in items:
                    values = self.file_tree.item(item)['values']
                    try:
                        import pymupdf as fitz
                        doc = fitz.open(values[0])
                        pages = len(doc)
                        doc.close()
                        file_cost = self.ai_client.estimate_cost(pages * 2000, model)
                        self.file_tree.item(item, values=(values[0], pages, values[2], f"~${file_cost:.4f}", values[4]))
                    except:
                        pass
            else:
                self.est_cost_label.config(text="No API key")

        except Exception as e:
            self.est_cost_label.config(text="Error")

    def save_api_key(self):
        """Save API settings to config."""
        provider_name = self.config["active_provider"]
        try:
            self.config['monthly_budget'] = float(self.budget_var.get())
        except ValueError:
            pass
            
        save_config(self.config)
        self.ai_client = None  # Reset client
        
        self.log(f"Settings saved. Active Provider: {provider_name}")
        messagebox.showinfo("Saved", "Settings saved successfully!")

    def save_custom_prompt(self):
        """Save custom prompt to config."""
        prompt = self.custom_prompt_text.get("1.0", tk.END).strip()
        self.config['custom_prompt'] = prompt
        save_config(self.config)
        self.log("Custom prompt saved.")
        messagebox.showinfo("Saved", "Custom prompt saved!")

    def reset_prompt(self):
        """Reset prompt to default."""
        self.custom_prompt_text.delete("1.0", tk.END)
        self.custom_prompt_text.insert("1.0", DEFAULT_PROMPT)
        self.config['custom_prompt'] = ""
        save_config(self.config)

    def update_usage_display(self):
        """Update the budget/usage display."""
        self.usage = load_usage()
        budget = self.config.get('monthly_budget', 30.0)
        spent = self.usage.get('total_cost', 0)

        self.budget_label.config(text=f"${spent:.4f} / ${budget:.2f}")

        percentage = min((spent / budget) * 100, 100) if budget > 0 else 0
        self.budget_progress['value'] = percentage

        if percentage > 90:
            self.budget_label.config(foreground="red")
        elif percentage > 70:
            self.budget_label.config(foreground="orange")
        else:
            self.budget_label.config(foreground="green")

    def reset_usage(self):
        """Reset usage tracking."""
        if messagebox.askyesno("Reset Usage", "Reset monthly usage tracking to $0?"):
            self.usage = {
                "month": datetime.now().strftime("%Y-%m"),
                "total_cost": 0.0,
                "total_tokens": 0,
                "conversions": 0
            }
            save_usage(self.usage)
            self.update_usage_display()
            self.log("Usage tracking reset.")

    def track_usage(self, cost: float, tokens: int = 0):
        """Track usage for budget management.

        Args:
            cost: The cost incurred for this conversion
            tokens: The number of tokens used
        """
        # Ensure usage is current month
        current_month = datetime.now().strftime("%Y-%m")
        if self.usage.get("month") != current_month:
            self.usage = {
                "month": current_month,
                "total_cost": 0.0,
                "total_tokens": 0,
                "conversions": 0
            }

        # Update usage
        self.usage["total_cost"] = self.usage.get("total_cost", 0.0) + cost
        self.usage["total_tokens"] = self.usage.get("total_tokens", 0) + tokens
        self.usage["conversions"] = self.usage.get("conversions", 0) + 1

        # Save and update display
        save_usage(self.usage)
        self.update_usage_display()

        self.log(f"Usage tracked: ${cost:.4f} ({tokens} tokens) - Total: ${self.usage['total_cost']:.4f}")

    def get_selected_model(self):
        model = self.model_var.get()
        if model not in provider_models(self.config["active_provider"], self.config):
            raise ValueError("Choose a configured model")
        return model

    def add_files(self):
        """Add multiple files to the list."""
        filenames = filedialog.askopenfilenames(
            title="Select Files",
            filetypes=[
                ("All Supported", "*.pdf;*.docx;*.txt;*.msg;*.eml;*.epub;*.mobi"),
                ("PDF files", "*.pdf"),
                ("Word Documents", "*.docx"),
                ("Text Files", "*.txt"),
                ("Email Messages", "*.msg;*.eml"),
                ("Ebook Files", "*.epub;*.mobi"),
                ("All files", "*.*")
            ]
        )
        for filename in filenames:
            self.add_file_to_list(filename)
        self.update_status()
        self.estimate_total_cost()

    def add_folder(self):
        """Add all supported files from a folder."""
        folder = filedialog.askdirectory(title="Select Folder")
        if folder:
            folder_path = Path(folder)
            extensions = ['*.pdf', '*.docx', '*.txt', '*.msg', '*.eml', '*.epub', '*.mobi']
            files = []
            for ext in extensions:
                files.extend(list(folder_path.glob(ext)) + list(folder_path.glob(f"**/{ext}")))
            
            for file_path in files:
                self.add_file_to_list(str(file_path))
            self.update_status()
            self.estimate_total_cost()
            self.update_status()
            self.estimate_total_cost()
            if not files:
                messagebox.showinfo("No Files Found", "No supported files were found in the selected folder.")

    def add_file_to_list(self, filepath):
        """Add a single file to the list if not already present."""
        for item in self.file_tree.get_children():
            values = self.file_tree.item(item)['values']
            if values and values[0] == filepath:
                return

        # Get page count
        try:
            import pymupdf as fitz
            doc = fitz.open(filepath)
            pages = len(doc)
            doc.close()
        except:
            pages = "?"

        self.file_tree.insert("", "end", values=(filepath, pages, "Pending", "-", "-"))

    def get_output_path(self, input_path):
        """Get the output path for a given input file."""
        input_path = Path(input_path)

        # Apply naming template
        template = self.name_template.get() or "{name}"
        name = template.replace("{name}", input_path.stem)
        name = name.replace("{date}", datetime.now().strftime("%Y%m%d"))

        try:
            import pymupdf as fitz
            doc = fitz.open(str(input_path))
            pages = len(doc)
            doc.close()
            name = name.replace("{pages}", str(pages))
        except:
            name = name.replace("{pages}", "0")

        # Get extension based on format
        fmt = self.output_format.get()
        ext = {"markdown": ".md", "html": ".html", "docx": ".docx", "txt": ".txt"}.get(fmt, ".md")

        if self.output_same_dir.get():
             # Create "Markdown Converted Files" folder
            output_dir = input_path.parent / "Markdown Converted Files"
            output_dir.mkdir(parents=True, exist_ok=True)
            return str(output_dir / (name + ext))
        else:
            output_dir = self.output_dir.get()
            if output_dir:
                return str(Path(output_dir) / (name + ext))
            
            # Default fallback if custom dir not set
            output_dir = input_path.parent / "Markdown Converted Files"
            output_dir.mkdir(parents=True, exist_ok=True)
            return str(output_dir / (name + ext))

    def toggle_output_dir(self):
        """Toggle the output directory entry state."""
        if self.output_same_dir.get():
            self.output_dir_entry.config(state="disabled")
            self.browse_output_btn.config(state="disabled")
        else:
            self.output_dir_entry.config(state="normal")
            self.browse_output_btn.config(state="normal")

    def browse_output_dir(self):
        """Browse for output directory."""
        folder = filedialog.askdirectory(title="Select Output Directory")
        if folder:
            self.output_dir.set(folder)

    def open_output_folder(self):
        """Open the output folder in Windows Explorer."""
        if self.last_output_folder and Path(self.last_output_folder).exists():
            os.startfile(self.last_output_folder)
        else:
            messagebox.showinfo("No Output", "No output folder available. Convert some files first.")

    def remove_selected(self):
        """Remove selected items from the list."""
        selected = self.file_tree.selection()
        for item in selected:
            self.file_tree.delete(item)
        self.update_status()
        self.estimate_total_cost()

    def clear_all(self):
        """Clear all items from the list."""
        for item in self.file_tree.get_children():
            self.file_tree.delete(item)
        self.update_status()
        self.estimate_total_cost()

    def update_status(self):
        """Update the status bar."""
        count = len(self.file_tree.get_children())
        if count == 0:
            self.status_var.set("Add files to convert (or drag & drop)")
        else:
            mode_parts = []
            if self.use_ai.get():
                mode_parts.append("AI")
            if self.use_ocr.get():
                mode_parts.append("OCR")
            if self.use_vision.get():
                mode_parts.append("Vision")
            mode = "+".join(mode_parts) if mode_parts else "Local"
            self.status_var.set(f"{count} file(s) ready ({mode} mode)")

    def log(self, message):
        """Add a message to the log."""
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.insert(tk.END, f"[{timestamp}] {message}\n")
        self.log_text.see(tk.END)
        self.root.update_idletasks()

    def update_item_status(self, item, status, cost="-", tokens="-"):
        """Update the status of a tree item."""
        values = self.file_tree.item(item)['values']
        if values:
            self.file_tree.item(item, values=(values[0], values[1], status, cost, tokens))
        self.root.update_idletasks()

    def check_budget(self):
        """Check if budget allows for more conversions."""
        budget = self.config.get('monthly_budget', 30.0)
        spent = self.usage.get('total_cost', 0)
        return spent < budget

    def toggle_pause(self):
        """Toggle pause state."""
        self.is_paused = not self.is_paused
        self.pause_btn.config(text="Resume" if self.is_paused else "Pause")
        self.log("Paused" if self.is_paused else "Resumed")

    def cancel_conversion(self):
        """Cancel the conversion."""
        self.cancel_requested = True
        self.log("Cancellation requested...")

    def start_conversion(self):
        """Start the batch conversion process."""
        items = self.file_tree.get_children()
        if not items:
            messagebox.showerror("Error", "Please add files to convert.")
            return

        if self.is_converting:
            self.log("Already converting, ignoring click.")
            return

        if self.use_ai.get() and not self.check_budget():
            messagebox.showwarning("Budget Exceeded",
                "Monthly budget exceeded. Disable AI enhancement or reset usage.")
            return

        # Clear log and show immediate feedback
        self.log_text.delete(1.0, tk.END)
        self.log("="*60)
        self.log("STARTING BATCH CONVERSION")
        self.log("="*60)
        self.log(f"Files to convert: {len(items)}")

        self.is_converting = True
        self.is_paused = False
        self.cancel_requested = False
        self.convert_btn.config(state="disabled")
        self.pause_btn.config(state="normal")
        self.cancel_btn.config(state="normal")
        self.overall_progress_var.set(0)
        self.progress_label.config(text="Initializing...")
        self.root.update_idletasks()  # Force immediate GUI update

        for item in items:
            values = self.file_tree.item(item)['values']
            self.update_item_status(item, "Pending", values[3] if len(values) > 3 else "-", "-")

        self.log("Starting worker thread...")
        self.root.update_idletasks()  # Force update before thread starts

        thread = threading.Thread(target=self.run_batch_conversion)
        thread.daemon = True
        thread.start()

        self.log("Worker thread started - processing files...")
        self.root.update_idletasks()  # Force update after thread starts

    def run_batch_conversion(self):
        """Run the batch conversion."""
        try:
            self.safe_update(lambda: self.log("Starting batch conversion..."))
            
            if self.converter is None:
                self.converter = DocumentConverter()

            use_ai = self.use_ai.get() or self.use_vision.get()
            ai_client = ai_model = None
            if use_ai:
                provider = self.config["active_provider"]
                ai_model = self.get_selected_model()
                if self.use_vision.get() and not provider_models(provider, self.config)[ai_model]["vision"]:
                    raise ValueError("Choose a vision model")
                ai_client = ClientFactory.get_client(
                    provider, self.config["api_keys"].get(provider, ""), self.config["local_base_url"])
                self.safe_update(lambda: self.log(f"Using {provider} / {ai_model}"))

            items = self.file_tree.get_children()
            total_files = len(items)
            successful = 0
            failed = 0
            skipped = 0
            total_cost = 0

            custom_prompt = self.config.get('custom_prompt', '') or None
            vision_model = ai_model

            try:
                max_workers = int(self.workers_var.get())
            except ValueError:
                max_workers = 1
                
            self.safe_update(lambda: self.log(f"Starting batch conversion with {max_workers} workers..."))

            # We need to gather all data needed for processing BEFORE starting threads
            # because accessing Tkinter widgets (treeview items) from threads is unsafe.
            work_items = []
            for item in items:
                values = self.file_tree.item(item)['values']
                input_path = values[0]
                output_path = self.get_output_path(input_path)
                work_items.append({
                    'id': item,
                    'input_path': input_path,
                    'filename': Path(input_path).name,
                    'output_path': output_path,
                    'skip_existing': self.skip_existing.get() and Path(output_path).exists()
                })

            completed_count = 0
            
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {}
                
                for work_item in work_items:
                    if self.cancel_requested:
                        break
                        
                    # If file should be skipped, handle it in the main thread
                    if work_item['skip_existing']:
                        self.safe_update(lambda i=work_item['id']: self.update_item_status(i, "Skipped", "-", "-"))
                        skipped += 1
                        completed_count += 1
                        progress = (completed_count / total_files) * 100
                        self.safe_update(lambda p=progress: self.overall_progress_var.set(p))
                        continue

                    # Update last_output_folder for the first non-skipped item
                    if not self.last_output_folder:
                        self.last_output_folder = str(Path(work_item['output_path']).parent)

                    # Update status to converting for this item
                    self.safe_update(lambda i=work_item['id'], f=work_item['filename']: self.progress_label.config(text=f"Converting: {f}"))
                    self.safe_update(lambda i=work_item['id']: self.update_item_status(i, "Converting...", "-", "-"))

                    future = executor.submit(self.process_single_file, work_item, use_ai, ai_client, ai_model, vision_model, custom_prompt)
                    futures[future] = work_item

                for future in as_completed(futures):
                    if self.cancel_requested:
                        executor.shutdown(wait=False)
                        break
                        
                    work_item = futures[future]
                    try:
                        success, result_cost = future.result()
                        if success:
                            successful += 1
                            total_cost += result_cost
                        else:
                            failed += 1
                    except Exception as e:
                        failed += 1
                        self.safe_update(lambda e=e: self.log(f"Thread error: {e}"))
                    
                    completed_count += 1
                    progress = (completed_count / total_files) * 100
                    self.safe_update(lambda p=progress: self.overall_progress_var.set(p))
                    self.root.update_idletasks()

            self.safe_update(lambda s=successful, f=failed, sk=skipped, tc=total_cost:
                self.conversion_batch_complete(s, f, sk, tc))

        except Exception as e:
            self.safe_update(lambda err=str(e): self.log(f"Critical error: {err}"))
            total = len(self.file_tree.get_children())
            self.safe_update(lambda t=total: self.conversion_batch_complete(0, t, 0, 0))


    def process_single_file(self, work_item, use_ai, ai_client, ai_model, vision_model, custom_prompt):
        """Helper to process a single file in a worker thread."""
        item = work_item['id']
        input_path = work_item['input_path']
        filename = work_item['filename']
        output_path = work_item['output_path']
        
        # Check paused state (naive implementation for threads)
        while self.is_paused and not self.cancel_requested:
            import time
            time.sleep(0.5)

        if self.cancel_requested:
            return False, 0

        # Check budget
        if use_ai and not self.check_budget():
            self.safe_update(lambda: self.log(f"Budget limit reached for {filename}. AI enhancement skipped."))
            use_ai = False
            ai_client = None

        try:
             # Skip check was handled in main loop to update stats correctly, so we just proceed here
             
             self.safe_update(lambda: self.update_item_status(item, "Converting...", "-", "-"))
             
             def progress_cb(current, total, status=""):
                self.safe_update(lambda s=status, c=current, t=total: self.update_item_status(
                    item, 
                    f"{s}" if s else f"Page {c}/{t}",
                    "-", "-"
                ))

             # self.safe_update(lambda: self.log(f"Converting: {filename}")) # Too noisy for parallel

             md_content, out_path, cost_info = self.converter.convert_file(
                    input_path,
                    output_path=output_path, output_format=self.output_format.get(), unique_output=True,
                    extract_images=self.extract_images.get(),
                    detect_headers=True,
                    progress_callback=progress_cb,
                    use_ai=use_ai,
                    ai_client=ai_client,
                    ai_model=ai_model,
                    use_ocr=self.use_ocr.get(),
                    use_tables=self.use_tables.get(),
                    use_vision=use_ai and self.use_vision.get(),
                    vision_model=vision_model if self.use_vision.get() else None,
                    custom_prompt=custom_prompt,
                    include_metadata=self.include_metadata.get(),
                    wrap_xml=self.wrap_xml.get(),
                    check_cancel=lambda: self.cancel_requested,
                    use_tika=self.config.get("use_tika", False),
                    use_tabula=self.config.get("use_tabula", False)
                )
             self.latest_outputs[input_path] = out_path
             for warning in cost_info.get("warnings", []):
                 self.safe_update(lambda warning=warning: self.log(warning))
             if cost_info.get("failed_pages"):
                 raise ValueError(f"Partial output. Check pages {cost_info['failed_pages']}")

             # Auto-vectorize for RAG if enabled
             if (use_ai and not isinstance(ai_client, LocalClient) and cloud_allowed() and HAS_RAG and self.config["rag_settings"].get("enabled")
                     and self.config["rag_settings"].get("auto_vectorize", False)):
                 md_path = out_path if out_path else output_path
                 if md_path and os.path.exists(md_path):
                     self.vectorize_document(md_path, cost_info)

             cost = cost_info.get('cost', 0)
             
             # Track usage
             if use_ai and cost > 0:
                 self.safe_update(lambda: self.track_usage(cost, cost_info.get('input_tokens',0) + cost_info.get('output_tokens',0)))
             
             self.safe_update(lambda: self.update_item_status(item, "Done", f"${cost:.4f}", f"{cost_info.get('input_tokens',0)+cost_info.get('output_tokens',0)}"))
             self.safe_update(lambda: self.log(f"Converted: {filename} → {out_path.name}"))
             return True, cost

        except Exception as e:
            self.safe_update(lambda e=e: self.log(f"Error converting {filename}: {str(e)}"))
            self.safe_update(lambda: self.update_item_status(item, "Failed", "Error", "-"))
            return False, 0

    def conversion_batch_complete(self, successful, failed, skipped, total_cost):
        """Handle batch conversion completion."""
        self.is_converting = False
        self.convert_btn.config(state="normal")
        self.pause_btn.config(state="disabled", text="Pause")
        self.cancel_btn.config(state="disabled")
        self.progress_label.config(text="Conversion complete")
        self.overall_progress_var.set(100)  # Ensure progress bar shows 100%

        if self.last_output_folder and Path(self.last_output_folder).exists():
            self.open_folder_btn.config(state="normal")

        total = successful + failed + skipped
        self.log(f"\n{'='*60}")
        self.log(f"CONVERSION COMPLETE!")
        self.log(f"{'='*60}")
        self.log(f"Successful: {successful}/{total}")
        if skipped > 0:
            self.log(f"Skipped: {skipped} file(s)")
        if total_cost > 0:
            self.log(f"Total API Cost: ${total_cost:.4f}")
        if failed > 0:
            self.log(f"Failed: {failed} file(s)")
        self.log(f"{'='*60}")

        self.status_var.set(f"Done: {successful} converted, {failed} failed, {skipped} skipped")
        self.update_usage_display()
        self.root.update_idletasks()  # Force final GUI update

        # Show completion dialog
        if failed == 0 and not self.cancel_requested:
            messagebox.showinfo("Success",
                f"Conversion Complete!\n\n"
                f"Successfully converted {successful} file(s).\n"
                f"Output folder: {self.last_output_folder}")
        elif self.cancel_requested:
            messagebox.showinfo("Cancelled",
                f"Conversion cancelled.\n\n"
                f"{successful} file(s) completed before cancellation.")
        else:
            messagebox.showwarning("Conversion Complete",
                f"Converted {successful} of {total} files.\n{failed} file(s) failed.\n\nCheck the log for details.")

    def on_closing(self):
        """Handle application shutdown."""
        try:
            self.cancel_requested = True
            
            # Save config/usage before exit
            if hasattr(self, 'usage'):
                save_usage(self.usage)
                
            self.root.destroy()
            
            # Force kill any lingering threads/processes
            import os
            os._exit(0)
        except:
            sys.exit(0)

    def run(self):
        """Start the application."""
        self.root.mainloop()


def main():
    """Main entry point."""
    missing = [pkg for pkg in check_dependencies() if pkg != "Tesseract OCR executable"]

    if missing:
        print("Missing required packages:")
        for pkg in missing:
            print(f"  - {pkg}")
        print("\nInstall them with:")
        print(f"  pip install {' '.join(missing)}")

        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(
                "Missing Dependencies",
                f"Please install required packages:\n\npip install {' '.join(missing)}"
            )
            root.destroy()
        except:
            pass

        sys.exit(1)

    app = PDFToMarkdownApp()
    app.run()


if __name__ == "__main__":
    main()
