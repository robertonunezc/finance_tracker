"""Read bounded selectable-text PDFs and retain independent page text."""

import os
import re
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pypdf.generic import ContentStream

from bank_statement.dataclasses import SourceDocument, SourcePage
from .errors import UnsupportedPDFError

_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _multiply(left, right):
    a, b, c, d, e, f = map(float, left)
    g, h, i, j, k, l = map(float, right)
    return (a*g + b*i, a*h + b*j, c*g + d*i, c*h + d*j, e*g + f*i + k, e*h + f*j + l)


def _box(matrix):
    a, b, c, d, e, f = matrix
    xs = [e, a + e, c + e, a + c + e]
    ys = [f, b + f, d + f, b + d + f]
    return min(xs), min(ys), max(xs), max(ys)


def _resolve(value):
    return value.get_object() if hasattr(value, "get_object") else value


def _image_boxes(content, resources, reader, matrix=_IDENTITY, depth=0):
    if content is None:
        return
    if depth > 10:
        raise UnsupportedPDFError("The PDF contains deeply nested image content that cannot be verified.")
    resources = _resolve(resources) or {}
    objects = _resolve(resources.get("/XObject")) or {}
    stack = []
    for arguments, operator in ContentStream(content, reader).operations:
        if operator == b"q":
            stack.append(matrix)
        elif operator == b"Q":
            matrix = stack.pop() if stack else _IDENTITY
        elif operator == b"cm":
            matrix = _multiply(arguments, matrix)
        elif operator == b"INLINE IMAGE":
            yield _box(matrix)
        elif operator == b"Do" and arguments:
            target = _resolve(objects.get(arguments[0]))
            if target is None:
                continue
            if target.get("/Subtype") == "/Image":
                yield _box(matrix)
            elif target.get("/Subtype") == "/Form":
                form_matrix = _multiply(target.get("/Matrix", _IDENTITY), matrix)
                yield from _image_boxes(target, target.get("/Resources", resources), reader, form_matrix, depth + 1)


def _check_image_text_coverage(page, reader, number):
    """Reject large raster regions with no usable text layer, allowing logos.

    Placement matters: a high-resolution logo rendered small is harmless.
    Text in a page header/footer cannot stand in for a scanned table body.
    This is a conservative unsupported-input check, not OCR.
    """
    crop = tuple(map(float, page.cropbox))
    page_area = (crop[2] - crop[0]) * (crop[3] - crop[1])
    regions = []
    for box in _image_boxes(page.get_contents(), page.get("/Resources"), reader):
        x0, y0, x1, y1 = max(crop[0], box[0]), max(crop[1], box[1]), min(crop[2], box[2]), min(crop[3], box[3])
        if page_area > 0 and max(0, x1-x0) * max(0, y1-y0) >= page_area * 0.30:
            regions.append((x0, y0, x1, y1))
    if not regions:
        return
    fragments = []

    def text_fragment(text, cm, tm, font, size):
        position = _multiply(tm, cm)
        fragments.append((position[4], position[5], len(text.strip())))

    page.extract_text(visitor_text=text_fragment)
    for x0, y0, x1, y1 in regions:
        # Use a narrow physical margin: a short, valid statement may place all
        # readable transactions near the top of a full-page background image.
        inset = min(20.0, (y1-y0) * 0.05)
        readable = sum(length for x, y, length in fragments if x0 <= x <= x1 and y0 + inset <= y <= y1 - inset)
        if readable < 80:
            raise UnsupportedPDFError(f"Page {number} contains a large image without a readable text layer. Scanned transaction pages are not supported.")


def _compact_layout_text(text):
    """Keep source lines and column gaps without synthetic layout padding.

    Small font metrics can make pypdf fill ordinary column gaps with hundreds
    of spaces. Two spaces retain a column boundary without treating that
    generated padding as statement content or spending the API input budget.
    """
    return "\n".join(re.sub(r"[^\S\r\n]{2,}", "  ", line.strip()) for line in text.splitlines()).strip()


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
            _check_image_text_coverage(page, reader, number)
            text = _compact_layout_text(page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False) or "")
            if not text:
                raise UnsupportedPDFError(f"Page {number} has no readable text. Upload a selectable-text PDF without blank or scanned pages.")
            characters += len(text)
            if characters > max_characters:
                raise UnsupportedPDFError(
                    f"The PDF exceeds the extracted-text limit of {max_characters:,} characters "
                    f"({characters:,} extracted); no text was truncated. Use a shorter statement or increase the configured limit."
                )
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
