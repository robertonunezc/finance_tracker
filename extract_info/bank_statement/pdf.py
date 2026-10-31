"""Read bounded selectable-text PDFs and retain independent page text."""

import os
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from bank_statement.dataclasses import SourceDocument, SourcePage
from .errors import UnsupportedPDFError


def read_pdf_source(pdf_path, *, max_file_bytes=None, max_pages=None, max_characters=None):
    max_file_bytes = max_file_bytes if max_file_bytes is not None else int(os.getenv("BANK_STATEMENT_MAX_FILE_BYTES", 20 * 1024 * 1024))
    max_pages = max_pages if max_pages is not None else int(os.getenv("BANK_STATEMENT_MAX_PAGES", 50))
    max_characters = max_characters if max_characters is not None else int(os.getenv("BANK_STATEMENT_MAX_CHARACTERS", 150000))
    path = Path(pdf_path)
    try:
        if path.stat().st_size > max_file_bytes:
            raise UnsupportedPDFError("The PDF exceeds the configured file-size limit.")
        with path.open("rb") as handle:
            if b"%PDF-" not in handle.read(1024):
                raise UnsupportedPDFError("Upload a valid PDF document.")
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise UnsupportedPDFError("Upload an unlocked PDF; password-protected files are not supported.")
        if not 0 < len(reader.pages) <= max_pages:
            raise UnsupportedPDFError("The PDF exceeds the page limit or contains no pages.")
        pages = []
        characters = 0
        for number, page in enumerate(reader.pages, 1):
            text = (page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False) or "").strip()
            if not text:
                raise UnsupportedPDFError(f"Page {number} has no readable text. Upload a selectable-text PDF without blank or scanned pages.")
            characters += len(text)
            if characters > max_characters:
                raise UnsupportedPDFError("The PDF exceeds the extracted-text limit; no text was truncated.")
            pages.append(SourcePage(number, text))
        return SourceDocument(tuple(pages))
    except UnsupportedPDFError:
        raise
    except (OSError, PdfReadError, ValueError, KeyError, TypeError) as exc:
        raise UnsupportedPDFError("The PDF could not be read. Upload an unlocked selectable-text PDF.") from exc


def numbered_pages(pages):
    return "\n\n".join(
        f"[PAGE {page.number}]\n" + "\n".join(f"{index}: {line}" for index, line in enumerate(page.text.splitlines(), 1))
        for page in pages
    )
