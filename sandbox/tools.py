"""Custom tools given to the deep agent inside the sandbox."""
from pathlib import Path

import pymupdf4llm
from langchain_core.tools import tool

WORKSPACE = Path("/workspace")


@tool
def extract_pdf_markdown(path: str = "/input.pdf") -> str:
    """Extract raw Markdown from a PDF in the workspace.

    Writes the raw extraction to /raw.md and returns a short summary.
    Read /raw.md with read_file (use offset/limit for long files) to see the content.

    Args:
        path: Workspace path of the PDF, e.g. "/input.pdf".
    """
    pdf = (WORKSPACE / path.lstrip("/")).resolve()
    if WORKSPACE not in pdf.parents:
        return "Error: path must be inside the workspace."
    if not pdf.is_file():
        return f"Error: {path} not found."
    md = pymupdf4llm.to_markdown(str(pdf))
    (WORKSPACE / "raw.md").write_text(md, encoding="utf-8")
    lines = md.count("\n") + 1
    return f"Extracted {len(md)} characters ({lines} lines) to /raw.md."
