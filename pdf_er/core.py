"""Core library for pdf-er: inspect PDFs and make visual text edits.

Edits are applied to a new PDF copy, never to the original file. In "replace"
mode (the default) the text under each rectangle is removed from the copy before
the new text is drawn; in "overlay" mode it is only covered.
"""

from __future__ import annotations

import functools
import html
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

import pymupdf

Alignment = Literal["left", "center", "right"]
EditMode = Literal["replace", "overlay", "add"]
ColorValue = tuple[float, float, float]

NAMED_COLORS: dict[str, ColorValue] = {
    "black": (0.0, 0.0, 0.0),
    "blue": (0.0, 0.0, 1.0),
    "gray": (0.5, 0.5, 0.5),
    "green": (0.0, 0.5, 0.0),
    "grey": (0.5, 0.5, 0.5),
    "orange": (1.0, 0.647, 0.0),
    "red": (1.0, 0.0, 0.0),
    "white": (1.0, 1.0, 1.0),
    "yellow": (1.0, 1.0, 0.0),
}

ALIGNMENTS: tuple[Alignment, ...] = ("left", "center", "right")
EDIT_MODES: tuple[EditMode, ...] = ("replace", "overlay", "add")

# Generic CSS families. MuPDF picks a matching base font and falls back per
# character to bundled Noto fonts, so Armenian, Arabic, CJK, etc. render.
GENERIC_FONT_FAMILIES: tuple[str, ...] = ("sans-serif", "serif", "monospace")
# "auto" copies font, size, color and weight from the text under the rectangle.
AUTO_FONT = "auto"
FONT_CHOICES: tuple[str, ...] = (*GENERIC_FONT_FAMILIES, AUTO_FONT)
DEFAULT_FONT_FAMILY = "sans-serif"
FONT_FILE_SUFFIXES = (".ttf", ".otf", ".ttc")
# Extra font folders for "auto" matching, separated by os.pathsep.
FONT_DIRS_ENV = "PDF_ER_FONT_DIRS"
MIN_FONT_SIZE = 4.0
LINE_HEIGHT = 1.15
HTML_BOX_INSET = 1.0

AUDIT_NOTE = (
    "This audit log describes edits to a new PDF copy. In 'replace' mode the text "
    "under each rectangle was removed from the copy; in 'overlay' mode it was only "
    "covered and may still be extractable; in 'add' mode nothing was removed. "
    "The original PDF is unchanged."
)


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


@dataclass(slots=True)
class OverlayEdit:
    """A single visual overlay edit applied to one page."""

    page_number: int
    rect: tuple[float, float, float, float]
    text: str
    font_size: float
    text_color: str = "black"
    bg_color: str = "white"
    align: Alignment = "left"
    old_text: str | None = None
    mode: EditMode = "replace"
    font: str = DEFAULT_FONT_FAMILY
    font_file: str | None = None
    bold: bool = False
    italic: bool = False

    @classmethod
    def from_mapping(
        cls,
        payload: Mapping[str, Any],
        *,
        defaults: Mapping[str, Any] | None = None,
    ) -> "OverlayEdit":
        """Create an edit from a JSON-style mapping.

        ``defaults`` fills in fields the payload leaves out (used by the CLI so
        flags like ``--mode`` or ``--font`` apply to JSON edits too).
        """

        payload = {**(defaults or {}), **payload}
        rect_value = payload.get("rect")
        if not isinstance(rect_value, Sequence) or len(rect_value) != 4:
            raise ValueError("Each edit must include a rect with exactly 4 numbers.")

        return cls(
            page_number=int(payload["page_number"]),
            rect=tuple(float(value) for value in rect_value),
            text=str(payload["text"]),
            font_size=float(payload.get("font_size", 12)),
            text_color=str(payload.get("text_color", "black")),
            # Added text goes on top of the page as is, unless a box is asked for.
            bg_color=str(
                payload.get(
                    "bg_color",
                    "none" if str(payload.get("mode", "")).lower() == "add" else "white",
                )
            ),
            align=str(payload.get("align", "left")).lower(),  # type: ignore[arg-type]
            old_text=None
            if payload.get("old_text") in (None, "")
            else str(payload.get("old_text")),
            mode=str(payload.get("mode", "replace")).lower(),  # type: ignore[arg-type]
            font=str(payload.get("font") or DEFAULT_FONT_FAMILY).lower(),
            font_file=None
            if payload.get("font_file") in (None, "")
            else str(payload.get("font_file")),
            bold=_as_bool(payload.get("bold", False)),
            italic=_as_bool(payload.get("italic", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation."""

        return asdict(self)


@dataclass(slots=True)
class AuditEntry:
    """Audit metadata for one applied overlay edit."""

    original_file_name: str
    output_file_name: str
    page_number: int
    coordinates: tuple[float, float, float, float]
    old_visible_text: str | None
    new_text: str
    font_size: float
    text_color: str
    background_color: str
    align: Alignment
    mode: EditMode
    font_used: str
    timestamp: str
    # Below 1.0 when the text was shrunk to fit the rectangle.
    text_scale: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation."""

        return asdict(self)


@dataclass(slots=True)
class TextStyle:
    """Style of existing text on a page, as read from its first overlapping span."""

    font_name: str
    font_size: float
    color: str
    bold: bool
    italic: bool
    generic_family: str
    font_xref: int | None = None
    baseline_y: float | None = None
    text_x: float | None = None  # where the first character under the rectangle starts
    ascender: float = 1.0
    descender: float = -0.25


@dataclass(slots=True)
class ResolvedStyle:
    """The style actually used to draw one edit's text."""

    css_family: str
    font_size: float
    text_color: str
    bold: bool
    italic: bool
    description: str
    font_faces: list[tuple[str, bytes, str]]  # (css family, font bytes, file name)
    # Where to lay the text out, when it differs from the edit rectangle.
    text_rect: pymupdf.Rect | None = None
    # Baseline (y) the first line of text should sit on, when matching original text.
    target_baseline: float | None = None
    # Set after drawing: how much the text was shrunk to fit (1.0 = not at all).
    scale: float = 1.0


@dataclass(slots=True)
class PagePreviewSet:
    """Preview image paths for a page before and after edits."""

    page_number: int
    original_preview_path: Path
    edited_preview_path: Path
    final_preview_path: Path | None = None


@dataclass(slots=True)
class PageInfo:
    """Basic page metadata useful for UI guidance."""

    page_number: int
    width: float
    height: float


def validate_pdf_path(pdf_path: str | Path, *, must_exist: bool = True) -> Path:
    """Validate that a path points to a PDF file."""

    path = Path(pdf_path).expanduser().resolve()
    if path.suffix.lower() != ".pdf":
        raise ValueError(f"Expected a .pdf file path, got: {path}")
    if must_exist and not path.is_file():
        raise FileNotFoundError(f"PDF file not found: {path}")
    return path


def validate_output_path(
    input_path: str | Path, output_path: str | Path, *, overwrite: bool = False
) -> Path:
    """Validate that the output is a PDF path distinct from the input.

    An existing output file is an error unless ``overwrite`` is true. The input
    file can never be overwritten.
    """

    input_pdf = validate_pdf_path(input_path, must_exist=True)
    output_pdf = validate_pdf_path(output_path, must_exist=False)

    if input_pdf == output_pdf:
        raise ValueError("Output PDF must be a new file. Refusing to overwrite the input PDF.")
    if output_pdf.exists():
        # A hard link (or other alias) to the input would be truncated too.
        if output_pdf.samefile(input_pdf):
            raise ValueError(
                "Output PDF is the same file as the input (a link to it). "
                "Refusing to overwrite the input PDF."
            )
        if not overwrite:
            raise FileExistsError(f"Output PDF already exists: {output_pdf}")
    if not output_pdf.parent.exists():
        raise FileNotFoundError(f"Output directory does not exist: {output_pdf.parent}")
    return output_pdf


def parse_color(color: str) -> ColorValue:
    """Parse a named color or #RRGGBB string into a PyMuPDF RGB tuple."""

    normalized = color.strip().lower()
    if normalized in NAMED_COLORS:
        return NAMED_COLORS[normalized]

    if normalized.startswith("#") and len(normalized) == 7:
        try:
            red = int(normalized[1:3], 16) / 255.0
            green = int(normalized[3:5], 16) / 255.0
            blue = int(normalized[5:7], 16) / 255.0
        except ValueError as exc:
            raise ValueError(f"Invalid hex color value: {color}") from exc
        return (red, green, blue)

    raise ValueError(
        f"Unsupported color '{color}'. Use a simple named color or a #RRGGBB value."
    )


NO_FILL_COLORS = ("none", "transparent")


def parse_fill_color(color: str) -> ColorValue | None:
    """Like parse_color, but "none"/"transparent" mean no fill (returns None)."""

    if color.strip().lower() in NO_FILL_COLORS:
        return None
    return parse_color(color)


def load_edits_from_json(
    edits_file: str | Path, *, defaults: Mapping[str, Any] | None = None
) -> list[OverlayEdit]:
    """Load a list of overlay edits from JSON."""

    json_path = Path(edits_file).expanduser().resolve()
    if not json_path.is_file():
        raise FileNotFoundError(f"Edits JSON file not found: {json_path}")

    with json_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)

    if isinstance(payload, dict):
        # Also accept {"edits": [...]} or a single edit object.
        payload = payload.get("edits", [payload])
    if not isinstance(payload, list):
        raise ValueError('Edits JSON must be a list of edit objects or {"edits": [...]}.')

    return [OverlayEdit.from_mapping(item, defaults=defaults) for item in payload]


def _validate_edit_fields(edit: OverlayEdit) -> None:
    if edit.page_number < 1:
        raise ValueError("Page numbers are 1-based and must be greater than zero.")
    if edit.font_size <= 0:
        raise ValueError("Font size must be greater than zero.")
    if edit.align not in ALIGNMENTS:
        raise ValueError("Alignment must be one of: left, center, right.")
    if edit.mode not in EDIT_MODES:
        raise ValueError("Mode must be one of: replace, overlay.")
    if edit.font not in FONT_CHOICES:
        raise ValueError(f"Font must be one of: {', '.join(FONT_CHOICES)}.")
    if edit.font_file is not None:
        _load_font_file(edit.font_file)
    if not edit.text.strip():
        raise ValueError("Replacement text must not be empty.")

    x1, y1, x2, y2 = edit.rect
    if x1 >= x2 or y1 >= y2:
        raise ValueError(
            "Rectangle coordinates are invalid. Expected x1 < x2 and y1 < y2."
        )

    fill = parse_fill_color(edit.bg_color)
    parse_color(edit.text_color)
    if fill is None and edit.mode == "overlay":
        raise ValueError(
            "Overlay mode needs a background color to cover the old text; "
            "use replace mode for a transparent background."
        )


def to_page_space(page: pymupdf.Page, rect: pymupdf.Rect | Sequence[float]) -> pymupdf.Rect:
    """Convert a rectangle from visible coordinates to the page's own coordinates.

    Edit rectangles use the page as it is displayed (and rendered in previews):
    origin at the top-left corner, after the page's /Rotate is applied. PDF
    content, annotations and redactions live in unrotated page space.
    """

    result = pymupdf.Rect(rect)
    if page.rotation:
        result = result * page.derotation_matrix
        result.normalize()
    return result


def to_visible_space(page: pymupdf.Page, rect: pymupdf.Rect | Sequence[float]) -> pymupdf.Rect:
    """Inverse of :func:`to_page_space`."""

    result = pymupdf.Rect(rect)
    if page.rotation:
        result = result * page.rotation_matrix
        result.normalize()
    return result


def _validate_edit_for_page(page: pymupdf.Page, edit: OverlayEdit) -> pymupdf.Rect:
    """Validate an edit against a page and return its rect in page space.

    ``edit.rect`` is in visible coordinates (see :func:`to_page_space`).
    """

    _validate_edit_fields(edit)

    rect = pymupdf.Rect(*edit.rect)
    page_rect = page.rect
    if (
        rect.x0 < page_rect.x0
        or rect.y0 < page_rect.y0
        or rect.x1 > page_rect.x1
        or rect.y1 > page_rect.y1
    ):
        raise ValueError(
            f"Rectangle {tuple(edit.rect)} is outside page {edit.page_number} bounds "
            f"{(page_rect.x0, page_rect.y0, page_rect.x1, page_rect.y1)}."
        )
    return to_page_space(page, rect)


def validate_edit_for_document(pdf_path: str | Path, edit: OverlayEdit) -> None:
    """Validate one edit against a document without changing it."""

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    with pymupdf.open(str(pdf_file)) as document:
        if edit.page_number > document.page_count:
            raise ValueError(
                f"Page {edit.page_number} is out of range for a document with "
                f"{document.page_count} pages."
            )
        page = document.load_page(edit.page_number - 1)
        _validate_edit_for_page(page, edit)


def get_page_info(pdf_path: str | Path, page_number: int) -> PageInfo:
    """Return the PDF page size in points for a 1-based page number."""

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    with pymupdf.open(str(pdf_file)) as document:
        if page_number < 1 or page_number > document.page_count:
            raise ValueError(
                f"Page {page_number} is out of range for a document with "
                f"{document.page_count} pages."
            )
        page = document.load_page(page_number - 1)
        return PageInfo(
            page_number=page_number,
            width=page.rect.width,
            height=page.rect.height,
        )


def find_visible_text_rects(
    pdf_path: str | Path,
    page_number: int,
    text: str,
    *,
    max_results: int | None = 10,
) -> list[tuple[float, float, float, float]]:
    """Search visible text on a page and return matching rectangles."""

    if not text.strip():
        raise ValueError("Visible text search requires a non-empty text value.")

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    with pymupdf.open(str(pdf_file)) as document:
        if page_number < 1 or page_number > document.page_count:
            raise ValueError(
                f"Page {page_number} is out of range for a document with "
                f"{document.page_count} pages."
            )
        page = document.load_page(page_number - 1)
        # Report matches in visible coordinates, like edit rectangles.
        matches = [to_visible_space(page, match) for match in page.search_for(text)]

    return [(match.x0, match.y0, match.x1, match.y1) for match in matches[:max_results]]


def _rect_list(rect: pymupdf.Rect) -> list[float]:
    return [round(rect.x0, 2), round(rect.y0, 2), round(rect.x1, 2), round(rect.y1, 2)]


def _check_page_number(document: pymupdf.Document, page_number: int) -> None:
    if page_number < 1 or page_number > document.page_count:
        raise ValueError(
            f"Page {page_number} is out of range for a document with "
            f"{document.page_count} pages."
        )


def describe_document(pdf_path: str | Path) -> dict[str, Any]:
    """Page count, metadata and per-page size/rotation, as JSON-ready data."""

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    with pymupdf.open(str(pdf_file)) as document:
        metadata = {key: value for key, value in (document.metadata or {}).items() if value}
        pages = [
            {
                "page": page.number + 1,
                "width": round(page.rect.width, 2),
                "height": round(page.rect.height, 2),
                "rotation": page.rotation,
                "has_text": bool(page.get_text("text").strip()),
                "image_count": len(page.get_images()),
            }
            for page in document
        ]
        return {
            "file": str(pdf_file),
            "page_count": document.page_count,
            "encrypted": document.is_encrypted,
            "metadata": metadata,
            "pages": pages,
        }


def _span_record(page: pymupdf.Page, span: Mapping[str, Any]) -> dict[str, Any]:
    flags = int(span["flags"])
    name = _strip_subset_prefix(span["font"])
    return {
        "text": span["text"],
        "rect": _rect_list(to_visible_space(page, span["bbox"])),
        "font": name,
        "size": round(float(span["size"]), 2),
        "color": _color_int_to_hex(int(span["color"])),
        "bold": bool(flags & 16) or "bold" in name.lower(),
        "italic": bool(flags & 2) or any(k in name.lower() for k in ("italic", "oblique")),
    }


def extract_page_text(pdf_path: str | Path, page_number: int) -> dict[str, Any]:
    """Text lines on a page with their positions and styles (visible coordinates)."""

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    with pymupdf.open(str(pdf_file)) as document:
        _check_page_number(document, page_number)
        page = document.load_page(page_number - 1)
        lines = []
        for block in page.get_text("dict", sort=True)["blocks"]:
            for line in block.get("lines", []):
                spans = [_span_record(page, span) for span in line["spans"] if span["text"].strip()]
                if not spans:
                    continue
                lines.append(
                    {
                        "text": "".join(span["text"] for span in line["spans"]).strip(),
                        "rect": _rect_list(to_visible_space(page, line["bbox"])),
                        "spans": spans,
                    }
                )
        return {
            "page": page_number,
            "width": round(page.rect.width, 2),
            "height": round(page.rect.height, 2),
            "rotation": page.rotation,
            "lines": lines,
        }


def _style_record(style: TextStyle | None) -> dict[str, Any] | None:
    if style is None:
        return None
    return {
        "font": style.font_name,
        "size": style.font_size,
        "color": style.color,
        "bold": style.bold,
        "italic": style.italic,
        "generic_family": style.generic_family,
    }


def search_document(
    document: pymupdf.Document,
    text: str,
    *,
    pages: Sequence[int] | None = None,
    max_results: int | None = None,
) -> list[dict[str, Any]]:
    """Like :func:`search_text`, on an open document."""

    if not text.strip():
        raise ValueError("Search text must not be empty.")
    results: list[dict[str, Any]] = []
    page_numbers = list(pages) if pages else range(1, document.page_count + 1)
    for page_number in page_numbers:
        _check_page_number(document, page_number)
        page = document.load_page(page_number - 1)
        for match in page.search_for(text):
            results.append(
                {
                    "page": page_number,
                    "rect": _rect_list(to_visible_space(page, match)),
                    "style": _style_record(get_text_style(page, match)),
                }
            )
            if max_results is not None and len(results) >= max_results:
                return results
    return results


def search_text(
    pdf_path: str | Path,
    text: str,
    *,
    pages: Sequence[int] | None = None,
    max_results: int | None = None,
) -> list[dict[str, Any]]:
    """Find text and return each match's page, rectangle and style.

    Rectangles are in visible coordinates and can be passed straight to an edit.
    """

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    with pymupdf.open(str(pdf_file)) as document:
        return search_document(document, text, pages=pages, max_results=max_results)


def text_style_at(
    pdf_path: str | Path, page_number: int, rect: Sequence[float]
) -> dict[str, Any] | None:
    """Style of the text under a visible-coordinate rectangle, or None."""

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    with pymupdf.open(str(pdf_file)) as document:
        _check_page_number(document, page_number)
        page = document.load_page(page_number - 1)
        return _style_record(get_text_style(page, to_page_space(page, rect)))


def render_pdf_page(
    pdf_path: str | Path,
    page_number: int,
    output_image_path: str | Path,
    zoom: float = 2.0,
    *,
    highlights: Sequence[Sequence[float]] = (),
) -> Path:
    """Render a 1-based PDF page number to a PNG preview image.

    ``highlights`` are visible-coordinate rectangles outlined in red, which
    helps check a rectangle before editing. The PDF file is not changed.
    """

    if zoom <= 0:
        raise ValueError("Zoom must be greater than zero.")

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    image_path = Path(output_image_path).expanduser().resolve()
    image_path.parent.mkdir(parents=True, exist_ok=True)

    with pymupdf.open(str(pdf_file)) as document:
        if page_number < 1 or page_number > document.page_count:
            raise ValueError(
                f"Page {page_number} is out of range for a document with "
                f"{document.page_count} pages."
            )
        page = document.load_page(page_number - 1)
        for highlight in highlights:
            # Drawn on the in-memory copy only; the document is never saved.
            page.draw_rect(to_page_space(page, highlight), color=(1, 0, 0), width=1.5)
        matrix = pymupdf.Matrix(zoom, zoom)
        pixmap = page.get_pixmap(matrix=matrix, alpha=False)
        pixmap.save(str(image_path))

    return image_path


def _css_color(color: str) -> str:
    red, green, blue = parse_color(color)
    return "#{:02x}{:02x}{:02x}".format(
        round(red * 255), round(green * 255), round(blue * 255)
    )


# Glyph pairs that fonts ligate into a glyph with no Unicode code point of its
# own, so extraction returns the wrong character. An empty inline element
# between them splits the shaping run without changing how the text looks.
_LIGATURE_BREAKS: tuple[tuple[str, str], ...] = (
    ("\u0578", "\u0582"),  # Armenian "ու"
    ("\u0548", "\u0582"),  # Armenian "Ու"
)


def _text_to_html(text: str) -> str:
    """Escape user text, keep explicit line breaks, and avoid lossy ligatures."""

    lines = []
    for line in text.split("\n"):
        escaped = html.escape(line)
        for first, second in _LIGATURE_BREAKS:
            escaped = escaped.replace(first + second, f"{first}<span></span>{second}")
        lines.append(escaped)
    return "<br>".join(lines)


def _load_font_file(font_file: str | Path) -> tuple[Path, pymupdf.Font]:
    path = Path(font_file).expanduser().resolve()
    if path.suffix.lower() not in FONT_FILE_SUFFIXES:
        raise ValueError(f"Font file must be one of {', '.join(FONT_FILE_SUFFIXES)}: {path}")
    if not path.is_file():
        raise FileNotFoundError(f"Font file not found: {path}")
    try:
        font = pymupdf.Font(fontfile=str(path))
    except Exception as exc:  # MuPDF raises a generic error for bad fonts
        raise ValueError(f"Could not load font file {path}: {exc}") from exc
    return path, font


def _color_int_to_hex(color: int) -> str:
    return "#{:06x}".format(color & 0xFFFFFF)


def _strip_subset_prefix(font_name: str) -> str:
    # Embedded subsets are named like "ABCDEF+Arial-BoldMT".
    if len(font_name) > 7 and font_name[6] == "+" and font_name[:6].isupper():
        return font_name[7:]
    return font_name


def _generic_family_for(font_name: str, flags: int) -> str:
    lowered = font_name.lower()
    if flags & 8 or any(key in lowered for key in ("courier", "mono", "consol")):
        return "monospace"
    if flags & 4 or any(key in lowered for key in ("times", "serif", "georgia", "garamond")):
        if "sans" not in lowered:
            return "serif"
    return "sans-serif"


def get_text_style(page: pymupdf.Page, rect: pymupdf.Rect | Sequence[float]) -> TextStyle | None:
    """Return the style of the text span that overlaps ``rect`` the most."""

    target = pymupdf.Rect(rect)
    best: tuple[float, dict[str, Any]] | None = None
    for block in page.get_text("dict", clip=target)["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                if not span["text"].strip():
                    continue
                overlap = abs(pymupdf.Rect(span["bbox"]) & target)
                if best is None or overlap > best[0]:
                    best = (overlap, span)
    if best is None:
        return None

    span = best[1]
    name = _strip_subset_prefix(span["font"])
    flags = int(span["flags"])
    xref = None
    for font_xref, _ext, _type, basefont, *_rest in page.get_fonts():
        full_name = _strip_subset_prefix(basefont)
        # MuPDF truncates long span font names, so a prefix match is enough.
        if full_name == name or (len(name) >= 8 and full_name.startswith(name)):
            xref, name = font_xref, full_name
            break

    # Positions are reported in visible coordinates, like edit rectangles.
    visible_origin = pymupdf.Point(span["origin"])
    if page.rotation:
        visible_origin = visible_origin * page.rotation_matrix
    return TextStyle(
        font_name=name,
        font_size=round(float(span["size"]), 2),
        color=_color_int_to_hex(int(span["color"])),
        bold=bool(flags & 16) or "bold" in name.lower(),
        italic=bool(flags & 2) or any(k in name.lower() for k in ("italic", "oblique")),
        generic_family=_generic_family_for(name, flags),
        font_xref=xref,
        baseline_y=visible_origin.y,
        text_x=visible_origin.x,
        ascender=float(span.get("ascender", 1.0)),
        descender=float(span.get("descender", -0.25)),
    )


def _font_covers(font: pymupdf.Font, text: str) -> bool:
    return all(font.has_glyph(ord(char)) for char in text if not char.isspace())


def _embedded_font_face(
    document: pymupdf.Document, xref: int | None, text: str
) -> tuple[bytes, str] | None:
    """Extract an embedded font if it can draw every character of ``text``."""

    if not xref:
        return None
    try:
        _name, ext, _type, buffer = document.extract_font(xref)
    except Exception:  # noqa: BLE001 - unsupported or damaged font object
        return None
    if not buffer or ext not in ("ttf", "otf", "cff", "pfa", "pfb"):
        return None
    try:
        font = pymupdf.Font(fontbuffer=buffer)
    except Exception:  # noqa: BLE001
        return None
    # Embedded fonts are usually subsets; mixing in fallback glyphs looks wrong.
    if not _font_covers(font, text):
        return None
    return buffer, f"embedded_{xref}.{ext}"


_FONT_STYLE_WORDS = {"regular": "", "roman": "", "book": "", "normal": "", "oblique": "italic"}


def normalize_font_name(name: str) -> str:
    """Reduce a font name to a key comparable across PDFs and font files.

    "Arial-BoldMT", "Arial Bold" and "ArialBold" all become "arialbold";
    "TimesNewRomanPSMT" becomes "timesnewroman", "Times-Roman" becomes "times".
    """

    name = _strip_subset_prefix(name).strip()
    if "-" in name:
        # PostScript style: "Family-Style", e.g. "Arial-BoldItalicMT".
        family, _, style = name.partition("-")
        style = re.sub(r"(PSMT|MT|PS)$", "", style)
        style_words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", style)
    else:
        # Full name style: "Family Style", e.g. "Liberation Sans Bold Italic".
        words = name.split()
        family, style_words = words[0] if words else "", words[1:]
    family = re.sub(r"(PSMT|MT|PS)$", "", family)
    key = family + "".join(
        # "Roman" is only a style word after a hyphen ("Times-Roman"), never
        # inside a family name ("Times New Roman").
        _FONT_STYLE_WORDS.get(word.lower(), word.lower())
        if "-" in name or word.lower() != "roman"
        else word.lower()
        for word in style_words
    )
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _default_font_dirs() -> list[Path]:
    dirs = [Path(entry) for entry in os.environ.get(FONT_DIRS_ENV, "").split(os.pathsep) if entry]
    home = Path.home()
    if sys.platform == "darwin":
        dirs += [home / "Library/Fonts", Path("/Library/Fonts"), Path("/System/Library/Fonts")]
    elif sys.platform.startswith("win"):
        windir = Path(os.environ.get("WINDIR", "C:/Windows"))
        dirs += [windir / "Fonts", home / "AppData/Local/Microsoft/Windows/Fonts"]
    else:
        dirs += [home / ".fonts", home / ".local/share/fonts", Path("/usr/share/fonts"),
                 Path("/usr/local/share/fonts")]
    return dirs


@functools.lru_cache(maxsize=8)
def _font_index(font_dirs: tuple[Path, ...]) -> dict[str, Path]:
    """Map normalized font names to font files found under ``font_dirs``."""

    index: dict[str, Path] = {}
    for directory in font_dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*")):
            if path.suffix.lower() not in FONT_FILE_SUFFIXES or not path.is_file():
                continue
            index.setdefault(normalize_font_name(path.stem), path)
            try:
                index.setdefault(normalize_font_name(pymupdf.Font(fontfile=str(path)).name), path)
            except Exception:  # noqa: BLE001 - skip unreadable font files
                continue
    return index


def find_installed_font(
    font_name: str, font_dirs: Sequence[str | Path] | None = None
) -> Path | None:
    """Find an installed font file whose name matches a PDF font name."""

    if font_dirs is None:
        font_dirs = _default_font_dirs()
    dirs = tuple(Path(directory) for directory in font_dirs)
    return _font_index(dirs).get(normalize_font_name(font_name))


# MuPDF ships metric-compatible versions of the 14 standard PDF fonts. Arial and
# Times New Roman have the same widths as Helvetica and Times.
_BUILTIN_FAMILIES = {
    "times": "ti", "timesnewroman": "ti",
    "helvetica": "he", "arial": "he",
    "courier": "co", "couriernew": "co",
}
_BUILTIN_STYLES = {"": {"ti": "tiro", "he": "helv", "co": "cour"}, "bold": "bo", "italic": "it",
                   "bolditalic": "bi"}


def builtin_font_for(font_name: str) -> str | None:
    """MuPDF built-in font code (e.g. "tibo") matching a standard PDF font name."""

    key = normalize_font_name(font_name)
    for suffix in ("bolditalic", "bold", "italic", ""):
        if suffix and not key.endswith(suffix):
            continue
        family = _BUILTIN_FAMILIES.get(key[: len(key) - len(suffix)] if suffix else key)
        if family is None:
            continue
        if suffix == "":
            return _BUILTIN_STYLES[""][family]  # type: ignore[index]
        return family + _BUILTIN_STYLES[suffix]  # type: ignore[operator]
    return None


def resolve_style(page: pymupdf.Page, rect: pymupdf.Rect, edit: OverlayEdit) -> ResolvedStyle:
    """Work out the font and style to draw an edit with.

    Must be called before the old content is removed, since "auto" reads it.
    """

    family = edit.font if edit.font in GENERIC_FONT_FAMILIES else DEFAULT_FONT_FAMILY
    font_size, text_color = edit.font_size, edit.text_color
    bold, italic = edit.bold, edit.italic
    faces: list[tuple[str, bytes, str]] = []
    description = family
    style: TextStyle | None = None

    if edit.font == AUTO_FONT:
        style = get_text_style(page, rect)
        if style is None:
            description = f"{family} (auto: no text found under the rectangle)"
        else:
            font_size, text_color = style.font_size, style.color
            bold, italic = style.bold, style.italic
            family = style.generic_family
            embedded = _embedded_font_face(page.parent, style.font_xref, edit.text)
            installed = None if embedded else find_installed_font(style.font_name)
            builtin = None if embedded or installed else builtin_font_for(style.font_name)
            if embedded is not None:
                faces.append(("matched", embedded[0], embedded[1]))
                description = f"embedded:{style.font_name}"
            elif installed is not None:
                file_name = f"matched{installed.suffix.lower()}"
                faces.append(("matched", installed.read_bytes(), file_name))
                description = f"installed:{installed.name} (for {style.font_name})"
            elif builtin is not None:
                builtin_font = pymupdf.Font(builtin)
                faces.append(("matched", builtin_font.buffer, "matched.cff"))
                description = f"builtin:{builtin_font.name} (for {style.font_name})"
            else:
                description = f"{family} (closest to {style.font_name})"
            if faces:
                # The matched face already carries its weight and slant.
                bold = italic = False

    if edit.font_file is not None:
        path, _font = _load_font_file(edit.font_file)
        faces.insert(0, ("custom", path.read_bytes(), f"custom{path.suffix.lower()}"))
        description = f"file:{path.name}"

    css_family = ", ".join([*(name for name, _data, _file in faces), family])
    return ResolvedStyle(
        css_family=css_family,
        font_size=font_size,
        text_color=text_color,
        bold=bold,
        italic=italic,
        description=description,
        font_faces=faces,
        text_rect=_baseline_text_rect(page, rect, style, font_size, edit.align),
        target_baseline=style.baseline_y if style else None,
    )


def _baseline_text_rect(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    style: TextStyle | None,
    font_size: float,
    align: Alignment = "left",
) -> pymupdf.Rect | None:
    """Box to lay text out in so its first baseline matches the original text.

    HTML layout centers the glyphs (ascender to descender) inside each line box,
    so the box top is the baseline minus the ascender minus half the leading.
    The box is allowed to grow downward so the text keeps its original size.
    """

    if style is None or style.baseline_y is None:
        return None
    # Work in visible coordinates, where the text runs left to right.
    rect = to_visible_space(page, rect)
    glyph_height = (style.ascender - style.descender) * font_size
    half_leading = (LINE_HEIGHT * font_size - glyph_height) / 2
    top = style.baseline_y - style.ascender * font_size - half_leading
    bottom = max(rect.y1, top + LINE_HEIGHT * font_size + 1)
    # MuPDF's HTML layout insets text by 1pt; undo it so the text starts
    # exactly where the original did.
    inset = HTML_BOX_INSET
    left = rect.x0
    if align == "left" and style.text_x is not None and rect.x0 <= style.text_x < rect.x1:
        # Start where the old text started, even if the rectangle has padding.
        left = style.text_x
    right = rect.x1
    if align == "left":
        # Let longer text run on into the free space to the right instead of
        # shrinking, up to the next word on the line or the page margin.
        right = max(rect.x1, _free_space_right(page, rect))
    # The 1pt inset is only undone on the right when there is free space there;
    # otherwise the text could touch the next character.
    right_edge = right + inset if right > rect.x1 else rect.x1
    box = pymupdf.Rect(left - inset, top, right_edge, bottom) & page.rect
    return None if box.is_empty else to_page_space(page, box)


def _free_space_right(page: pymupdf.Page, visible_rect: pymupdf.Rect, gap: float = 1.0) -> float:
    """Visible x where the next text to the right of ``visible_rect`` starts."""

    limit = page.rect.x1 - 36.0  # keep a page margin
    # Look at characters, not words: replacing "ABC" in "ABCDEF" keeps "DEF",
    # which starts right at the rectangle's edge inside the same word.
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                for char in span["chars"]:
                    if not char["c"].strip():
                        continue
                    box = to_visible_space(page, char["bbox"])
                    overlap = min(box.y1, visible_rect.y1) - max(box.y0, visible_rect.y0)
                    same_line = overlap > 0.5 * min(box.height, visible_rect.height)
                    if same_line and (box.x0 + box.x1) / 2 >= visible_rect.x1:
                        limit = min(limit, box.x0 - gap)
    return limit


def _insert_text(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    text: str,
    *,
    style: ResolvedStyle,
    align: Alignment,
    min_font_size: float = MIN_FONT_SIZE,
) -> float:
    """Draw Unicode text into a rectangle, shrinking it if needed to fit.

    Returns the scale applied to the text (1.0 when it fit as is).

    Uses MuPDF's HTML layout, which shapes complex scripts (Arabic, Indic, ...),
    handles bidirectional text, wraps lines, and falls back per character to
    fonts that contain the needed glyphs.
    """

    archive = None
    font_face_css = ""
    if style.font_faces:
        archive = pymupdf.Archive()
        for name, data, file_name in style.font_faces:
            archive.add((data, file_name))
            font_face_css += f"@font-face {{ font-family: {name}; src: url({file_name}); }} "

    css = (
        font_face_css
        + "* {"
        f" font-family: {style.css_family};"
        f" font-size: {style.font_size}px;"
        f" font-weight: {'bold' if style.bold else 'normal'};"
        f" font-style: {'italic' if style.italic else 'normal'};"
        f" line-height: {LINE_HEIGHT};"
        f" color: {_css_color(style.text_color)};"
        f" text-align: {align};"
        " margin: 0; padding: 0;"
        " }"
    )
    content = _text_to_html(text)
    scale_low = min(1.0, min_font_size / style.font_size)

    if style.target_baseline is not None:
        # The fallback font's metrics decide where the baseline lands, so lay
        # the text out on a scratch page first and shift the box to match.
        # Baselines are compared in visible coordinates so rotated pages work too.
        unrotated = to_page_space(page, page.rect)
        with pymupdf.open() as scratch:
            scratch_page = scratch.new_page(width=unrotated.width, height=unrotated.height)
            scratch_page.set_rotation(page.rotation)
            _insert_htmlbox_upright(
                scratch_page, rect, content, css=css, archive=archive, scale_low=scale_low
            )
            first_baseline = _first_baseline(scratch_page)
        if first_baseline is not None:
            shift = style.target_baseline - first_baseline
            visible = to_visible_space(page, rect)
            shifted = pymupdf.Rect(visible.x0, visible.y0 + shift, visible.x1, visible.y1 + shift)
            if page.rect.contains(shifted):
                rect = to_page_space(page, shifted)

    fonts_before = {font[0] for font in page.get_fonts()}
    spare_height, scale = _insert_htmlbox_upright(
        page, rect, content, css=css, archive=archive, scale_low=scale_low
    )
    for font in page.get_fonts():
        if font[0] not in fonts_before:
            _prefer_text_code_points(page.parent, font[0], text)
    if spare_height < 0:
        raise ValueError(
            "Replacement text does not fit inside the selected area, even after "
            "automatic font reduction. Use a larger rectangle or shorter replacement text."
        )
    return float(scale)


_BFCHAR_LINE = re.compile(r"<([0-9a-fA-F]{4})>\s*<([0-9a-fA-F]{4,8})>")


def _utf16_hex(code_point: int) -> str:
    return "".join(f"{unit:04x}" for unit in _utf16_units(code_point))


def _utf16_units(code_point: int) -> list[int]:
    if code_point < 0x10000:
        return [code_point]
    code_point -= 0x10000
    return [0xD800 + (code_point >> 10), 0xDC00 + (code_point & 0x3FF)]


def _prefer_text_code_points(document: pymupdf.Document, font_xref: int, text: str) -> None:
    """Make copied/extracted text match what was typed.

    Many fonts draw several characters with one glyph (Times New Roman uses
    the same glyph for "-" and soft hyphen, and for space and no-break space).
    MuPDF's ToUnicode map then picks one of them, so "Anna-Maria" could
    extract as "Anna\u00adMaria". Point each glyph used by ``text`` back to
    the character that was actually typed.
    """

    try:
        to_unicode = document.xref_get_key(font_xref, "ToUnicode")
        if to_unicode[0] != "xref":
            return
        unicode_xref = int(to_unicode[1].split()[0])
        _name, _ext, _type, buffer = document.extract_font(font_xref)
        if not buffer:
            return
        font = pymupdf.Font(fontbuffer=buffer)
    except Exception:  # noqa: BLE001 - leave fonts we cannot inspect alone
        return

    preferred: dict[int, int] = {}
    for char in set(text):
        glyph = font.has_glyph(ord(char))
        if glyph:
            preferred[glyph] = ord(char)
    if not preferred:
        return

    changed = False

    def fix(match: re.Match[str]) -> str:
        nonlocal changed
        glyph = int(match.group(1), 16)
        wanted = preferred.get(glyph)
        if wanted is None:
            return match.group(0)
        replacement = f"<{match.group(1)}> <{_utf16_hex(wanted)}>"
        if replacement.lower() != match.group(0).lower():
            changed = True
            return replacement
        return match.group(0)

    stream = document.xref_stream(unicode_xref).decode("latin-1")
    # Only rewrite single-glyph entries (bfchar); bfrange lines look similar.
    updated = re.sub(
        r"beginbfchar(.*?)endbfchar",
        lambda block: "beginbfchar" + _BFCHAR_LINE.sub(fix, block.group(1)) + "endbfchar",
        stream,
        flags=re.DOTALL,
    )
    if changed:
        document.update_stream(unicode_xref, updated.encode("latin-1"))


def _insert_htmlbox_upright(
    page: pymupdf.Page, rect: pymupdf.Rect, content: str, **kwargs: Any
) -> tuple[float, float]:
    """insert_htmlbox that reads upright on rotated pages.

    The text is rotated by the page's /Rotate so it displays upright. PyMuPDF
    misplaces rotated HTML boxes on pages that are both rotated and cropped,
    so /Rotate is cleared during the insert (page space does not depend on it)
    and restored afterwards.
    """

    rotation = page.rotation
    if rotation:
        page.set_rotation(0)
    try:
        return page.insert_htmlbox(rect, content, rotate=rotation, overlay=True, **kwargs)
    finally:
        if rotation:
            page.set_rotation(rotation)


def _first_baseline(page: pymupdf.Page) -> float | None:
    """Visible y of the first character's baseline on ``page``."""

    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                if span["chars"]:
                    origin = pymupdf.Point(span["chars"][0]["origin"])
                    if page.rotation:
                        origin = origin * page.rotation_matrix
                    return float(origin.y)
    return None


def remove_content_in_rect(
    page: pymupdf.Page, rect: pymupdf.Rect, fill_color: str = "none"
) -> None:
    """Permanently remove text under ``rect`` and fill the area.

    Images and vector graphics are left untouched, so backgrounds, lines and
    logos that merely overlap the area survive. Only text is deleted.
    """

    outside = [
        word for word in page.get_text("words") if not pymupdf.Rect(word[:4]).intersects(rect)
    ]
    page.add_redact_annot(rect, fill=parse_fill_color(fill_color) or False)
    page.apply_redactions(
        images=pymupdf.PDF_REDACT_IMAGE_NONE,
        graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
    )
    _check_text_did_not_move(page, outside)


def _check_text_did_not_move(page: pymupdf.Page, words_before: list[tuple]) -> None:
    """Fail loudly if removing text moved other text on the page.

    PyMuPDF 2.0-2.2 (MuPDF 1.28.5+) miscalculates the gap left by removed
    glyphs, so words after the rectangle on the same line slide left. That
    would silently corrupt the document, so refuse instead.
    """

    remaining: dict[str, list[tuple[float, float]]] = {}
    for word in page.get_text("words"):
        remaining.setdefault(word[4], []).append((word[0], word[1]))
    for word in words_before:
        positions = remaining.get(word[4], [])
        if not any(abs(x - word[0]) < 0.5 and abs(y - word[1]) < 0.5 for x, y in positions):
            raise RuntimeError(
                f"Removing text moved the word {word[4]!r} elsewhere on the page. "
                f"This is a known problem in PyMuPDF {pymupdf.VersionBind}; "
                'install a version below 2.0 (pip install "PyMuPDF<2.0").'
            )


def apply_overlay_edit(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    edit: OverlayEdit,
) -> ResolvedStyle:
    """Remove (replace), cover (overlay) or keep (add) the area, then draw the text."""

    fill_color = parse_fill_color(edit.bg_color)
    style = resolve_style(page, rect, edit)

    if edit.mode == "replace":
        remove_content_in_rect(page, rect, edit.bg_color)

    if fill_color is not None:
        # Solid background so the area looks clean even over images or graphics.
        # With "none" the removed text simply disappears and whatever is behind
        # it (colored backgrounds, lines, neighboring glyphs) stays visible.
        page.draw_rect(rect, color=fill_color, fill=fill_color, width=0, overlay=True)

    style.scale = _insert_text(
        page, style.text_rect or rect, edit.text, style=style, align=edit.align
    )
    return style


def _apply_watermark(page: pymupdf.Page, watermark_text: str) -> None:
    """Add a subtle footer to indicate the document is an edited copy."""

    footer_height = 24
    footer_rect = to_page_space(
        page,
        pymupdf.Rect(
            page.rect.x0 + 24,
            page.rect.y1 - footer_height - 12,
            page.rect.x1 - 24,
            page.rect.y1 - 12,
        ),
    )
    style = ResolvedStyle(
        css_family=DEFAULT_FONT_FAMILY,
        font_size=10,
        text_color="#666666",
        bold=False,
        italic=False,
        description=DEFAULT_FONT_FAMILY,
        font_faces=[],
    )
    _insert_text(page, footer_rect, watermark_text, style=style, align="right")


def _build_audit_entries(
    input_path: Path,
    output_path: Path,
    edits: Sequence[OverlayEdit],
    styles: Sequence[ResolvedStyle | None] | None = None,
    timestamp: str | None = None,
) -> list[AuditEntry]:
    entry_time = timestamp or datetime.now(timezone.utc).isoformat()
    resolved = list(styles) if styles is not None else [None] * len(edits)
    return [
        AuditEntry(
            original_file_name=input_path.name,
            output_file_name=output_path.name,
            page_number=edit.page_number,
            coordinates=edit.rect,
            old_visible_text=edit.old_text,
            new_text=edit.text,
            font_size=style.font_size if style else edit.font_size,
            text_color=style.text_color if style else edit.text_color,
            background_color=edit.bg_color,
            align=edit.align,
            mode=edit.mode,
            font_used=style.description if style else edit.font,
            timestamp=entry_time,
            text_scale=round(style.scale, 3) if style else 1.0,
        )
        for edit, style in zip(edits, resolved)
    ]


def _apply_edits_to_document(
    document: pymupdf.Document,
    edits: Sequence[OverlayEdit],
    watermark_text: str | None = None,
) -> list[ResolvedStyle]:
    edited_pages: set[int] = set()
    styles: list[ResolvedStyle] = []

    for edit in edits:
        if edit.page_number > document.page_count:
            raise ValueError(
                f"Page {edit.page_number} is out of range for a document with "
                f"{document.page_count} pages."
            )

        page = document.load_page(edit.page_number - 1)
        rect = _validate_edit_for_page(page, edit)
        styles.append(apply_overlay_edit(page, rect, edit))
        edited_pages.add(edit.page_number)

    if watermark_text:
        for page_number in sorted(edited_pages):
            page = document.load_page(page_number - 1)
            _apply_watermark(page, watermark_text)

    return styles


def edit_pdf(
    input_path: str | Path,
    output_path: str | Path,
    edits: Sequence[OverlayEdit],
    watermark_text: str | None = None,
    *,
    overwrite: bool = False,
) -> list[AuditEntry]:
    """Apply edits to a PDF and save a new edited copy."""

    if not edits:
        raise ValueError("At least one edit is required.")

    input_pdf = validate_pdf_path(input_path, must_exist=True)
    output_pdf = validate_output_path(input_pdf, output_path, overwrite=overwrite)

    with pymupdf.open(str(input_pdf)) as document:
        styles = _apply_edits_to_document(document, edits, watermark_text=watermark_text)
        try:
            # Fonts added for the new text are embedded whole (several MB for
            # CJK); keep only the glyphs actually used.
            document.subset_fonts()
        except Exception:  # noqa: BLE001 - a bigger file is better than no file
            pass
        # Write to memory first so a failure never leaves a half-written file.
        data = document.tobytes(garbage=4, deflate=True)
    output_pdf.write_bytes(data)

    return _build_audit_entries(input_pdf, output_pdf, edits, styles)


def save_audit_log(
    output_path: str | Path,
    input_path: str | Path,
    edits: Sequence[OverlayEdit | AuditEntry],
) -> Path:
    """Write an audit JSON next to the edited PDF."""

    output_pdf = validate_pdf_path(output_path, must_exist=True)
    input_pdf = validate_pdf_path(input_path, must_exist=True)
    audit_path = output_pdf.with_name(f"{output_pdf.stem}.audit.json")

    if edits and isinstance(edits[0], AuditEntry):
        entries = [entry.to_dict() for entry in edits if isinstance(entry, AuditEntry)]
    else:
        overlay_edits = [entry for entry in edits if isinstance(entry, OverlayEdit)]
        entries = [
            entry.to_dict()
            for entry in _build_audit_entries(input_pdf, output_pdf, overlay_edits)
        ]

    payload = {
        "note": AUDIT_NOTE,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "original_file_name": input_pdf.name,
        "output_file_name": output_pdf.name,
        "entries": entries,
    }

    with audit_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)

    return audit_path


def dry_run_edits(
    input_path: str | Path,
    edits: Sequence[OverlayEdit],
    watermark_text: str | None = None,
    *,
    preview_dir: str | Path | None = None,
    zoom: float = 2.0,
) -> tuple[list[AuditEntry], list[PagePreviewSet]]:
    """Apply edits in memory only: return what would be written, and previews.

    Nothing is saved except preview PNGs, and only when ``preview_dir`` is given.
    """

    if not edits:
        raise ValueError("At least one edit is required.")

    input_pdf = validate_pdf_path(input_path, must_exist=True)
    with pymupdf.open(str(input_pdf)) as document:
        styles = _apply_edits_to_document(document, edits, watermark_text=watermark_text)
        audit = _build_audit_entries(input_pdf, Path("(dry run)"), edits, styles)

        previews: list[PagePreviewSet] = []
        if preview_dir is not None:
            preview_root = Path(preview_dir).expanduser().resolve()
            preview_root.mkdir(parents=True, exist_ok=True)
            for page_number in sorted({edit.page_number for edit in edits}):
                original_preview = preview_root / f"page_{page_number}_original.png"
                edited_preview = preview_root / f"page_{page_number}_edited.png"
                render_pdf_page(input_pdf, page_number, original_preview, zoom=zoom)
                page = document.load_page(page_number - 1)
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                pixmap.save(str(edited_preview))
                previews.append(PagePreviewSet(page_number, original_preview, edited_preview))
    return audit, previews


def render_preview_with_edits(
    input_path: str | Path,
    edits: Sequence[OverlayEdit],
    preview_dir: str | Path,
    watermark_text: str | None = None,
    zoom: float = 2.0,
) -> list[PagePreviewSet]:
    """Render original and edited preview images for the edited pages."""

    if not edits:
        raise ValueError("At least one edit is required to render previews.")

    input_pdf = validate_pdf_path(input_path, must_exist=True)
    preview_root = Path(preview_dir).expanduser().resolve()
    preview_root.mkdir(parents=True, exist_ok=True)

    with pymupdf.open(str(input_pdf)) as original_document:
        preview_pages = sorted({edit.page_number for edit in edits})
        for page_number in preview_pages:
            if page_number < 1 or page_number > original_document.page_count:
                raise ValueError(
                    f"Page {page_number} is out of range for a document with "
                    f"{original_document.page_count} pages."
                )

        edited_bytes = original_document.tobytes(garbage=4, deflate=True)

    with pymupdf.open("pdf", edited_bytes) as edited_document:
        _apply_edits_to_document(edited_document, edits, watermark_text=watermark_text)

        previews: list[PagePreviewSet] = []
        for page_number in sorted({edit.page_number for edit in edits}):
            original_preview = preview_root / f"page_{page_number}_original.png"
            edited_preview = preview_root / f"page_{page_number}_edited.png"

            render_pdf_page(input_pdf, page_number, original_preview, zoom=zoom)

            page = edited_document.load_page(page_number - 1)
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            pixmap.save(str(edited_preview))

            previews.append(
                PagePreviewSet(
                    page_number=page_number,
                    original_preview_path=original_preview,
                    edited_preview_path=edited_preview,
                )
            )

    return previews
