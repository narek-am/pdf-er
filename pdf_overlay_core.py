"""Core utilities for safe visual PDF overlay edits.

This module applies visible overlays only. It does not modify the original PDF
text objects in place, and it always expects callers to save a new PDF copy.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

import fitz

Alignment = Literal["left", "center", "right"]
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

ALIGNMENT_MAP: dict[Alignment, int] = {
    "left": fitz.TEXT_ALIGN_LEFT,
    "center": fitz.TEXT_ALIGN_CENTER,
    "right": fitz.TEXT_ALIGN_RIGHT,
}

DEFAULT_FONT_NAME = "helv"
MIN_FONT_SIZE = 4.0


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

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "OverlayEdit":
        """Create an edit from a JSON-style mapping."""

        rect_value = payload.get("rect")
        if not isinstance(rect_value, Sequence) or len(rect_value) != 4:
            raise ValueError("Each edit must include a rect with exactly 4 numbers.")

        return cls(
            page_number=int(payload["page_number"]),
            rect=tuple(float(value) for value in rect_value),
            text=str(payload["text"]),
            font_size=float(payload.get("font_size", 12)),
            text_color=str(payload.get("text_color", "black")),
            bg_color=str(payload.get("bg_color", "white")),
            align=str(payload.get("align", "left")).lower(),  # type: ignore[arg-type]
            old_text=None
            if payload.get("old_text") in (None, "")
            else str(payload.get("old_text")),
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
    timestamp: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation."""

        return asdict(self)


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


def validate_output_path(input_path: str | Path, output_path: str | Path) -> Path:
    """Validate that the output is a distinct new PDF path."""

    input_pdf = validate_pdf_path(input_path, must_exist=True)
    output_pdf = validate_pdf_path(output_path, must_exist=False)

    if input_pdf == output_pdf:
        raise ValueError("Output PDF must be a new file. Refusing to overwrite the input PDF.")
    if output_pdf.exists():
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


def load_edits_from_json(edits_file: str | Path) -> list[OverlayEdit]:
    """Load a list of overlay edits from JSON."""

    json_path = Path(edits_file).expanduser().resolve()
    if not json_path.is_file():
        raise FileNotFoundError(f"Edits JSON file not found: {json_path}")

    with json_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)

    if not isinstance(payload, list):
        raise ValueError("Edits JSON must be a list of edit objects.")

    return [OverlayEdit.from_mapping(item) for item in payload]


def _validate_edit_fields(edit: OverlayEdit) -> None:
    if edit.page_number < 1:
        raise ValueError("Page numbers are 1-based and must be greater than zero.")
    if edit.font_size <= 0:
        raise ValueError("Font size must be greater than zero.")
    if edit.align not in ALIGNMENT_MAP:
        raise ValueError("Alignment must be one of: left, center, right.")
    if not edit.text.strip():
        raise ValueError("Replacement text must not be empty.")

    x1, y1, x2, y2 = edit.rect
    if x1 >= x2 or y1 >= y2:
        raise ValueError(
            "Rectangle coordinates are invalid. Expected x1 < x2 and y1 < y2."
        )

    parse_color(edit.bg_color)
    parse_color(edit.text_color)


def _validate_edit_for_page(page: fitz.Page, edit: OverlayEdit) -> fitz.Rect:
    """Validate an edit against a specific PDF page and return a normalized rect."""

    _validate_edit_fields(edit)

    rect = fitz.Rect(*edit.rect)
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
    return rect


def validate_edit_for_document(pdf_path: str | Path, edit: OverlayEdit) -> None:
    """Validate one edit against a document without changing it."""

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    with fitz.open(str(pdf_file)) as document:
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
    with fitz.open(str(pdf_file)) as document:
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
    with fitz.open(str(pdf_file)) as document:
        if page_number < 1 or page_number > document.page_count:
            raise ValueError(
                f"Page {page_number} is out of range for a document with "
                f"{document.page_count} pages."
            )
        page = document.load_page(page_number - 1)
        matches = page.search_for(text)

    rects = [
        (match.x0, match.y0, match.x1, match.y1)
        for match in matches[:max_results] if max_results is not None
    ]
    if max_results is None:
        rects = [(match.x0, match.y0, match.x1, match.y1) for match in matches]
    return rects


def render_pdf_page(
    pdf_path: str | Path, page_number: int, output_image_path: str | Path, zoom: float = 2.0
) -> Path:
    """Render a 1-based PDF page number to a PNG preview image."""

    if zoom <= 0:
        raise ValueError("Zoom must be greater than zero.")

    pdf_file = validate_pdf_path(pdf_path, must_exist=True)
    image_path = Path(output_image_path).expanduser().resolve()
    image_path.parent.mkdir(parents=True, exist_ok=True)

    with fitz.open(str(pdf_file)) as document:
        if page_number < 1 or page_number > document.page_count:
            raise ValueError(
                f"Page {page_number} is out of range for a document with "
                f"{document.page_count} pages."
            )
        page = document.load_page(page_number - 1)
        matrix = fitz.Matrix(zoom, zoom)
        pixmap = page.get_pixmap(matrix=matrix, alpha=False)
        pixmap.save(str(image_path))

    return image_path


def apply_overlay_edit(
    page: fitz.Page,
    rect: fitz.Rect,
    text: str,
    font_size: float,
    align: Alignment,
    bg_color: str,
    text_color: str,
) -> None:
    """Cover the target area and place replacement text on top."""

    fill_color = parse_color(bg_color)
    glyph_color = parse_color(text_color)
    font = fitz.Font(DEFAULT_FONT_NAME)
    fitted_font_size = font_size

    # Auto-shrink single-line text so typical replacements still work when a
    # located rectangle is a little tighter than the replacement content.
    while fitted_font_size > MIN_FONT_SIZE:
        text_width = font.text_length(text, fontsize=fitted_font_size)
        estimated_line_height = fitted_font_size * 1.35
        if text_width <= rect.width and estimated_line_height <= rect.height:
            break
        fitted_font_size = round(fitted_font_size - 0.5, 2)

    # Draw a solid background to visually cover existing content in the target area.
    page.draw_rect(rect, color=fill_color, fill=fill_color, width=0, overlay=True)

    remaining = page.insert_textbox(
        rect,
        text,
        fontsize=fitted_font_size,
        color=glyph_color,
        align=ALIGNMENT_MAP[align],
        fontname=DEFAULT_FONT_NAME,
        overlay=True,
    )
    if remaining < 0:
        raise ValueError(
            "Replacement text still does not fit inside the selected area, even after "
            "automatic font reduction. Use a larger rectangle or shorter replacement text."
        )


def _apply_watermark(page: fitz.Page, watermark_text: str) -> None:
    """Add a subtle footer to indicate the document is an edited copy."""

    footer_height = 24
    footer_rect = fitz.Rect(
        page.rect.x0 + 24,
        page.rect.y1 - footer_height - 12,
        page.rect.x1 - 24,
        page.rect.y1 - 12,
    )
    page.insert_textbox(
        footer_rect,
        watermark_text,
        fontsize=10,
        color=(0.4, 0.4, 0.4),
        align=fitz.TEXT_ALIGN_RIGHT,
        fontname="helv",
        overlay=True,
    )


def _build_audit_entries(
    input_path: Path,
    output_path: Path,
    edits: Sequence[OverlayEdit],
    timestamp: str | None = None,
) -> list[AuditEntry]:
    entry_time = timestamp or datetime.now(timezone.utc).isoformat()
    return [
        AuditEntry(
            original_file_name=input_path.name,
            output_file_name=output_path.name,
            page_number=edit.page_number,
            coordinates=edit.rect,
            old_visible_text=edit.old_text,
            new_text=edit.text,
            font_size=edit.font_size,
            text_color=edit.text_color,
            background_color=edit.bg_color,
            align=edit.align,
            timestamp=entry_time,
        )
        for edit in edits
    ]


def _apply_edits_to_document(
    document: fitz.Document,
    edits: Sequence[OverlayEdit],
    watermark_text: str | None = None,
) -> set[int]:
    edited_pages: set[int] = set()

    for edit in edits:
        if edit.page_number > document.page_count:
            raise ValueError(
                f"Page {edit.page_number} is out of range for a document with "
                f"{document.page_count} pages."
            )

        page = document.load_page(edit.page_number - 1)
        rect = _validate_edit_for_page(page, edit)
        apply_overlay_edit(
            page=page,
            rect=rect,
            text=edit.text,
            font_size=edit.font_size,
            align=edit.align,
            bg_color=edit.bg_color,
            text_color=edit.text_color,
        )
        edited_pages.add(edit.page_number)

    if watermark_text:
        for page_number in sorted(edited_pages):
            page = document.load_page(page_number - 1)
            _apply_watermark(page, watermark_text)

    return edited_pages


def edit_pdf(
    input_path: str | Path,
    output_path: str | Path,
    edits: Sequence[OverlayEdit],
    watermark_text: str | None = None,
) -> list[AuditEntry]:
    """Apply edits to a PDF and save a new edited copy."""

    if not edits:
        raise ValueError("At least one edit is required.")

    input_pdf = validate_pdf_path(input_path, must_exist=True)
    output_pdf = validate_output_path(input_pdf, output_path)

    with fitz.open(str(input_pdf)) as document:
        _apply_edits_to_document(document, edits, watermark_text=watermark_text)
        document.save(str(output_pdf), garbage=4, deflate=True)

    return _build_audit_entries(input_pdf, output_pdf, edits)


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
        "note": (
            "This audit log describes visual overlay edits only. "
            "It does not imply structural source-text modification in the original PDF."
        ),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "original_file_name": input_pdf.name,
        "output_file_name": output_pdf.name,
        "entries": entries,
    }

    with audit_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)

    return audit_path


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

    with fitz.open(str(input_pdf)) as original_document:
        preview_pages = sorted({edit.page_number for edit in edits})
        for page_number in preview_pages:
            if page_number < 1 or page_number > original_document.page_count:
                raise ValueError(
                    f"Page {page_number} is out of range for a document with "
                    f"{original_document.page_count} pages."
                )

        edited_bytes = original_document.tobytes(garbage=4, deflate=True)

    with fitz.open("pdf", edited_bytes) as edited_document:
        _apply_edits_to_document(edited_document, edits, watermark_text=watermark_text)

        previews: list[PagePreviewSet] = []
        for page_number in sorted({edit.page_number for edit in edits}):
            original_preview = preview_root / f"page_{page_number}_original.png"
            edited_preview = preview_root / f"page_{page_number}_edited.png"

            render_pdf_page(input_pdf, page_number, original_preview, zoom=zoom)

            page = edited_document.load_page(page_number - 1)
            pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            pixmap.save(str(edited_preview))

            previews.append(
                PagePreviewSet(
                    page_number=page_number,
                    original_preview_path=original_preview,
                    edited_preview_path=edited_preview,
                )
            )

    return previews
