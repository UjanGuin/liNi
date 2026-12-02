## Local Vision in Chats

- Attach images using drag and drop or the attachment button. liNi loads the selected model when you send the first image, and image inference runs locally.
- In Setup → Vision, select and download Qwen3.5 2B (1.95 GB) or GLM-4.6V-Flash (7.55 GB). GLM needs more memory and can be substantially slower on CPU. Each model uses its own verified vision projector.
- liNi prefers an available Vulkan GPU and falls back to CPU. Image replies count toward the configured chat history limit.
- Closing Chats releases Vision. Setup also has separate controls to unload Vision and Voice while keeping the downloaded files.

## Document attachments

- Read PDFs with page references and preserved table columns. OCR handles scanned PDF pages, with GPU acceleration where available.
- Attach text, Markdown, CSV, JSON and Word documents, and ask follow-up questions about saved attachments.
- Inspect Windows executables for version, architecture, SHA-256 and signature status.

Requires Windows 11 x64. Download the Windows installer below. Vision model downloads are optional and start from Setup.