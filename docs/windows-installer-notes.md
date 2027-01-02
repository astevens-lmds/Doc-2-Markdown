# Windows 11 installer notes

Install application files separately from user data. **Do not pre-create doc2md's private folders**, including the per-user data tree under %LOCALAPPDATA%\Doc-2-Markdown, .doc2md-mcp, page-slots, docling-slots, jobs, logs and checkpoints. The same rule applies to DOC2MD_DATA_DIR overrides. Leave these paths absent and let the first run as the intended user create them on local NTFS.

An installer, Explorer or an elevated script can leave inherited permissions or the wrong owner. The private-folder checks refuse these. Never grant Users or Everyone access to get past the check. For an existing installation, preserve all data. Close doc2md, rename the affected folder, and start again as that user. Have IT review any data to be migrated. Do not recursively reset ACLs or remove backups.

Verify first launch as a standard user, then test CLI conversion, MCP startup and checkpoint resume with synthetic files. See the [firm PC checklist](windows-firm-pc-checklist.md).
