"""Streamlit companion UI for the PDF overlay editor."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

import pymupdf
import streamlit as st

from pdf_overlay_core import (
    AUDIT_NOTE,
    FONT_CHOICES,
    FONT_FILE_SUFFIXES,
    find_visible_text_rects,
    get_page_info,
    OverlayEdit,
    edit_pdf,
    render_pdf_page,
    render_preview_with_edits,
    save_audit_log,
    validate_edit_for_document,
)


PREVIEW_ZOOM = 2.0
# Kept small: in replace mode, text inside the padding is removed too.
LOCATED_RECT_PADDING_X = 2.0
LOCATED_RECT_PADDING_Y = 1.0


def _session_temp_dir() -> Path:
    if "temp_dir" not in st.session_state:
        st.session_state.temp_dir = tempfile.mkdtemp(prefix="pdf_overlay_editor_")
    return Path(st.session_state.temp_dir)


def _queue_rect_update(
    rect: tuple[float, float, float, float], *, level: str, message: str
) -> None:
    """Queue a coordinate update for the next Streamlit rerun."""

    st.session_state.pending_rect_update = (
        round(rect[0], 2),
        round(rect[1], 2),
        round(rect[2], 2),
        round(rect[3], 2),
    )
    st.session_state.locator_message = (level, message)


def _expand_rect_for_overlay(
    rect: tuple[float, float, float, float], page_width: float, page_height: float
) -> tuple[float, float, float, float]:
    """Slightly enlarge a located text rectangle to make replacement easier."""

    x1, y1, x2, y2 = rect
    expanded = (
        max(0.0, x1 - LOCATED_RECT_PADDING_X),
        max(0.0, y1 - LOCATED_RECT_PADDING_Y),
        min(page_width, x2 + LOCATED_RECT_PADDING_X),
        min(page_height, y2 + LOCATED_RECT_PADDING_Y),
    )
    return expanded


def _apply_pending_rect_update() -> None:
    """Apply queued coordinate updates before coordinate widgets are created."""

    pending_rect = st.session_state.pop("pending_rect_update", None)
    if pending_rect is None:
        return

    st.session_state.x1 = pending_rect[0]
    st.session_state.y1 = pending_rect[1]
    st.session_state.x2 = pending_rect[2]
    st.session_state.y2 = pending_rect[3]


def _save_uploaded_pdf(uploaded_file: st.runtime.uploaded_file_manager.UploadedFile) -> Path:
    file_bytes = uploaded_file.getvalue()
    file_hash = hashlib.sha256(file_bytes).hexdigest()

    if st.session_state.get("uploaded_hash") != file_hash:
        st.session_state.uploaded_hash = file_hash
        st.session_state.edits = []
        st.session_state.last_export = None
        st.session_state.page_number = 1
        st.session_state.x1 = 40.0
        st.session_state.y1 = 40.0
        st.session_state.x2 = 200.0
        st.session_state.y2 = 70.0
        st.session_state.replacement_text = ""
        st.session_state.old_visible_text = ""
        st.session_state.font_size = 9.0
        st.session_state.align = "left"
        st.session_state.bg_color = "white"
        st.session_state.text_color = "black"
        st.session_state.mode = "replace"
        st.session_state.font = "sans-serif"
        st.session_state.bold = False
        st.session_state.italic = False
        st.session_state.located_rects = []
        st.session_state.selected_match_index = 0
        st.session_state.pending_rect_update = None
        st.session_state.locator_message = None

    temp_dir = _session_temp_dir()
    pdf_path = temp_dir / f"{file_hash}_{uploaded_file.name}"
    pdf_path.write_bytes(file_bytes)
    return pdf_path


def _save_uploaded_font(uploaded_font: st.runtime.uploaded_file_manager.UploadedFile) -> Path:
    font_bytes = uploaded_font.getvalue()
    font_hash = hashlib.sha256(font_bytes).hexdigest()[:16]
    font_dir = _session_temp_dir() / "fonts"
    font_dir.mkdir(parents=True, exist_ok=True)
    font_path = font_dir / f"{font_hash}_{Path(uploaded_font.name).name}"
    if not font_path.exists():
        font_path.write_bytes(font_bytes)
    return font_path


def _edit_as_display_dict(edit: OverlayEdit) -> dict[str, object]:
    return {
        "page_number": edit.page_number,
        "rect": list(edit.rect),
        "text": edit.text,
        "font_size": edit.font_size,
        "align": edit.align,
        "bg_color": edit.bg_color,
        "text_color": edit.text_color,
        "old_text": edit.old_text,
        "mode": edit.mode,
        "font": edit.font,
        "font_file": Path(edit.font_file).name if edit.font_file else None,
        "bold": edit.bold,
        "italic": edit.italic,
    }


st.set_page_config(page_title="PDF Overlay Editor", layout="wide")
st.title("PDF Overlay Editor")
st.caption(
    "PDF correction, annotation and redaction. This app creates a new edited copy; "
    "in replace mode the old text under each rectangle is removed from the copy."
)

uploaded_file = st.file_uploader("Upload a PDF", type=["pdf"])

if uploaded_file is None:
    st.info("Upload a PDF to begin.")
    st.stop()

input_pdf_path = _save_uploaded_pdf(uploaded_file)
_apply_pending_rect_update()

with pymupdf.open(str(input_pdf_path)) as document:
    page_count = document.page_count

st.write(f"Original file: `{uploaded_file.name}`")
st.write(f"Pages: `{page_count}`")

watermark_enabled = st.checkbox("Add footer watermark", value=False)
watermark_text = None
if watermark_enabled:
    watermark_text = st.text_input("Watermark/footer text", value="Edited copy").strip()
    if not watermark_text:
        st.warning("Watermark text is empty. The watermark will be skipped.")
        watermark_text = None

selected_page = st.number_input(
    "Page number",
    min_value=1,
    max_value=page_count,
    value=st.session_state.get("page_number", 1),
    step=1,
    key="page_number",
)

preview_image_path = _session_temp_dir() / f"page_{selected_page}_current.png"
render_pdf_page(input_pdf_path, int(selected_page), preview_image_path, zoom=PREVIEW_ZOOM)
page_info = get_page_info(input_pdf_path, int(selected_page))
preview_width = int(round(page_info.width * PREVIEW_ZOOM))
preview_height = int(round(page_info.height * PREVIEW_ZOOM))

left_column, right_column = st.columns([1.25, 1])
with left_column:
    st.image(str(preview_image_path), caption=f"Page {selected_page} preview", use_container_width=True)
    st.caption(
        "Coordinates use the PDF page coordinate system in points. "
        f"Current page size: {page_info.width:.1f} x {page_info.height:.1f} points. "
        f"Rendered preview size: {preview_width} x {preview_height} pixels at zoom {PREVIEW_ZOOM}."
    )

with right_column:
    x1_col, y1_col = st.columns(2)
    with x1_col:
        x1 = st.number_input("x1", min_value=0.0, step=1.0, key="x1")
    with y1_col:
        y1 = st.number_input("y1", min_value=0.0, step=1.0, key="y1")

    x2_col, y2_col = st.columns(2)
    with x2_col:
        x2 = st.number_input("x2", min_value=0.0, step=1.0, key="x2")
    with y2_col:
        y2 = st.number_input("y2", min_value=0.0, step=1.0, key="y2")

    text = st.text_area("Replacement text", key="replacement_text")
    old_text = st.text_input("Old visible text (optional audit note)", key="old_visible_text")
    font_size = st.number_input("Font size", min_value=1.0, step=0.5, key="font_size")
    align = st.selectbox("Alignment", options=["left", "center", "right"], key="align")
    bg_color = st.text_input(
        "Background color",
        key="bg_color",
        help='Named color or #RRGGBB. In replace mode, "none" keeps whatever is behind the text.',
    )
    text_color = st.text_input("Text color", key="text_color")
    font = st.selectbox(
        "Font",
        options=list(FONT_CHOICES),
        key="font",
        help=(
            "auto copies the font, size, color and weight of the text under the rectangle "
            "(font size, text color, bold and italic above are then ignored)."
        ),
    )
    bold_col, italic_col = st.columns(2)
    with bold_col:
        bold = st.checkbox("Bold", key="bold")
    with italic_col:
        italic = st.checkbox("Italic", key="italic")
    uploaded_font = st.file_uploader(
        "Custom font file (optional)",
        type=[suffix.lstrip(".") for suffix in FONT_FILE_SUFFIXES],
        help="Characters the font lacks fall back to the Font choice above.",
    )
    font_file_path = _save_uploaded_font(uploaded_font) if uploaded_font else None
    mode = st.selectbox(
        "Mode",
        options=["replace", "overlay"],
        key="mode",
        help=(
            "replace: remove the old text under the rectangle, then draw the new text. "
            "overlay: only cover it (the old text can still be copied or extracted)."
        ),
    )

    st.caption(
        "If you know the old visible text, use the locator first. "
        "That is safer than guessing page coordinates manually. "
        "Located rectangles are expanded slightly, and export will auto-shrink text if needed."
    )

    locate_col, apply_match_col = st.columns(2)
    with locate_col:
        if st.button("Find old text on page", use_container_width=True):
            try:
                matches = find_visible_text_rects(input_pdf_path, int(selected_page), old_text)
                st.session_state.located_rects = matches
                st.session_state.selected_match_index = 0
                if not matches:
                    st.session_state.locator_message = (
                        "warning",
                        "No matching visible text was found on this page.",
                    )
                else:
                    expanded_rect = _expand_rect_for_overlay(
                        matches[0], page_info.width, page_info.height
                    )
                    _queue_rect_update(
                        expanded_rect,
                        level="success",
                        message=(
                            f"Found {len(matches)} match(es). "
                            "Rectangle fields were filled from match 1 with extra padding."
                        ),
                    )
                st.rerun()
            except Exception as exc:
                st.session_state.locator_message = ("error", str(exc))
                st.rerun()

    with apply_match_col:
        if st.session_state.get("located_rects"):
            match_labels = [
                (
                    f"Match {index + 1}: "
                    f"({rect[0]:.1f}, {rect[1]:.1f}) -> ({rect[2]:.1f}, {rect[3]:.1f})"
                )
                for index, rect in enumerate(st.session_state.located_rects)
            ]
            selected_label = st.selectbox(
                "Located matches",
                options=match_labels,
                index=st.session_state.get("selected_match_index", 0),
            )
            selected_index = match_labels.index(selected_label)
            st.session_state.selected_match_index = selected_index
            if st.button("Use selected match", use_container_width=True):
                match_rect = _expand_rect_for_overlay(
                    st.session_state.located_rects[selected_index],
                    page_info.width,
                    page_info.height,
                )
                _queue_rect_update(
                    match_rect,
                    level="success",
                    message=(
                        f"Rectangle fields updated from match {selected_index + 1} "
                        "with extra padding."
                    ),
                )
                st.rerun()

    locator_message = st.session_state.pop("locator_message", None)
    if locator_message is not None:
        message_level, message_text = locator_message
        if message_level == "success":
            st.success(message_text)
        elif message_level == "warning":
            st.warning(message_text)
        else:
            st.error(message_text)

    new_edit = OverlayEdit(
        page_number=int(selected_page),
        rect=(float(x1), float(y1), float(x2), float(y2)),
        text=text,
        font_size=float(font_size),
        align=align,
        bg_color=bg_color,
        text_color=text_color,
        old_text=old_text or None,
        mode=mode,
        font=font,
        font_file=str(font_file_path) if font_file_path else None,
        bold=bold,
        italic=italic,
    )

    add_col, clear_col = st.columns(2)
    with add_col:
        if st.button("Add edit", use_container_width=True):
            try:
                validate_edit_for_document(input_pdf_path, new_edit)
                st.session_state.edits.append(new_edit)
                st.success("Edit added.")
            except Exception as exc:
                st.error(str(exc))
    with clear_col:
        if st.button("Clear edits", use_container_width=True):
            st.session_state.edits = []
            st.session_state.last_export = None
            st.info("Pending edits cleared.")

if "edits" not in st.session_state:
    st.session_state.edits = []

st.subheader("Pending edits")
if st.session_state.edits:
    st.json([_edit_as_display_dict(edit) for edit in st.session_state.edits], expanded=False)
else:
    st.write("No edits added yet.")

preview_button_disabled = not st.session_state.edits
preview_col, export_col = st.columns(2)

with preview_col:
    if st.button("Test render preview", use_container_width=True, disabled=preview_button_disabled):
        try:
            preview_dir = _session_temp_dir() / "preview_images"
            preview_sets = render_preview_with_edits(
                input_path=input_pdf_path,
                edits=st.session_state.edits,
                preview_dir=preview_dir,
                watermark_text=watermark_text,
            )
            st.subheader("Preview results")
            for preview_set in preview_sets:
                original_col, edited_col = st.columns(2)
                with original_col:
                    st.image(
                        str(preview_set.original_preview_path),
                        caption=f"Page {preview_set.page_number} original",
                        use_container_width=True,
                    )
                with edited_col:
                    st.image(
                        str(preview_set.edited_preview_path),
                        caption=f"Page {preview_set.page_number} edited preview",
                        use_container_width=True,
                    )
        except Exception as exc:
            st.error(str(exc))

with export_col:
    if st.button("Export edited PDF", use_container_width=True, disabled=preview_button_disabled):
        try:
            export_dir = _session_temp_dir() / "exports"
            export_dir.mkdir(parents=True, exist_ok=True)
            output_pdf_path = export_dir / f"{input_pdf_path.stem}_edited.pdf"

            if output_pdf_path.exists():
                output_pdf_path.unlink()

            audit_entries = edit_pdf(
                input_path=input_pdf_path,
                output_path=output_pdf_path,
                edits=st.session_state.edits,
                watermark_text=watermark_text,
            )
            audit_path = save_audit_log(output_pdf_path, input_pdf_path, audit_entries)

            final_preview_dir = _session_temp_dir() / "final_preview_images"
            final_preview_dir.mkdir(parents=True, exist_ok=True)
            final_preview_paths: list[str] = []
            for page_number in sorted({edit.page_number for edit in st.session_state.edits}):
                final_preview_path = final_preview_dir / f"page_{page_number}_final.png"
                render_pdf_page(output_pdf_path, page_number, final_preview_path)
                final_preview_paths.append(str(final_preview_path))

            st.session_state.last_export = {
                "output_pdf_path": str(output_pdf_path),
                "audit_path": str(audit_path),
                "audit_entries": [entry.to_dict() for entry in audit_entries],
                "final_preview_paths": final_preview_paths,
            }
            st.success("Edited PDF exported.")
        except Exception as exc:
            st.error(str(exc))

last_export = st.session_state.get("last_export")
if last_export:
    st.subheader("Audit log")
    audit_payload = {
        "note": AUDIT_NOTE,
        "entries": last_export["audit_entries"],
    }
    st.json(audit_payload, expanded=False)

    for preview_path in last_export["final_preview_paths"]:
        st.image(preview_path, caption="Final exported page preview", use_container_width=True)

    output_pdf_path = Path(last_export["output_pdf_path"])
    audit_path = Path(last_export["audit_path"])
    st.download_button(
        "Download edited PDF",
        data=output_pdf_path.read_bytes(),
        file_name=output_pdf_path.name,
        mime="application/pdf",
        use_container_width=True,
    )
    st.download_button(
        "Download audit JSON",
        data=json.dumps(audit_payload, indent=2).encode("utf-8"),
        file_name=audit_path.name,
        mime="application/json",
        use_container_width=True,
    )
