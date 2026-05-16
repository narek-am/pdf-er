from __future__ import annotations

import json
from pathlib import Path

import fitz
import pytest

from pdf_overlay_core import (
    OverlayEdit,
    edit_pdf,
    find_visible_text_rects,
    render_preview_with_edits,
    save_audit_log,
)


def _create_sample_pdf(pdf_path: Path) -> None:
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "Original amount: US$ 1,000.00", fontsize=12)
    document.save(str(pdf_path))
    document.close()


def test_edit_pdf_creates_new_copy_and_audit(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(
        page_number=1,
        rect=(150, 58, 280, 80),
        text="US$ 1,500.00",
        font_size=11,
        align="left",
        bg_color="white",
        text_color="black",
        old_text="US$ 1,000.00",
    )

    audit_entries = edit_pdf(input_pdf, output_pdf, [edit], watermark_text="Edited copy")
    audit_path = save_audit_log(output_pdf, input_pdf, audit_entries)

    assert output_pdf.exists()
    assert audit_path.exists()
    assert input_pdf.read_bytes() != output_pdf.read_bytes()

    payload = json.loads(audit_path.read_text(encoding="utf-8"))
    assert payload["original_file_name"] == "input.pdf"
    assert payload["output_file_name"] == "output.pdf"
    assert payload["entries"][0]["new_text"] == "US$ 1,500.00"


def test_edit_pdf_rejects_same_input_and_output(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(
        page_number=1,
        rect=(150, 58, 280, 80),
        text="US$ 1,500.00",
        font_size=11,
        align="left",
    )

    with pytest.raises(ValueError):
        edit_pdf(input_pdf, input_pdf, [edit])


def test_render_preview_with_edits_creates_pngs(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    preview_dir = tmp_path / "previews"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(
        page_number=1,
        rect=(150, 58, 280, 80),
        text="US$ 1,500.00",
        font_size=11,
        align="left",
    )

    previews = render_preview_with_edits(input_pdf, [edit], preview_dir)
    assert len(previews) == 1
    assert previews[0].original_preview_path.exists()
    assert previews[0].edited_preview_path.exists()


def test_find_visible_text_rects_finds_existing_text(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    _create_sample_pdf(input_pdf)

    matches = find_visible_text_rects(input_pdf, 1, "US$ 1,000.00")
    assert len(matches) >= 1
    x1, y1, x2, y2 = matches[0]
    assert x1 < x2
    assert y1 < y2


def test_edit_pdf_auto_shrinks_text_when_rect_is_tight(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(
        page_number=1,
        rect=(150, 58, 235, 80),
        text="US$ 1,500.00",
        font_size=14,
        align="left",
        bg_color="white",
        text_color="black",
    )

    edit_pdf(input_pdf, output_pdf, [edit])
    assert output_pdf.exists()
