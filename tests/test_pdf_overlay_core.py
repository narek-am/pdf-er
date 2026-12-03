from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import pymupdf
import pytest

from pdf_overlay_core import (
    OverlayEdit,
    edit_pdf,
    find_visible_text_rects,
    render_preview_with_edits,
    save_audit_log,
)


def _create_sample_pdf(pdf_path: Path) -> None:
    document = pymupdf.open()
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


def _page_text(pdf_path: Path, page_index: int = 0) -> str:
    with pymupdf.open(str(pdf_path)) as document:
        return document[page_index].get_text()


def test_replace_mode_removes_old_text_from_copy(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    old_rect = find_visible_text_rects(input_pdf, 1, "US$ 1,000.00")[0]
    edit = OverlayEdit(page_number=1, rect=old_rect, text="US$ 1,500.00", font_size=12)
    assert edit.mode == "replace"

    edit_pdf(input_pdf, output_pdf, [edit])

    text = _page_text(output_pdf)
    assert "1,000.00" not in text
    assert "US$ 1,500.00" in text
    # Text outside the rectangle is untouched.
    assert "Original amount:" in text
    # The original file is unchanged.
    assert "US$ 1,000.00" in _page_text(input_pdf)


def test_overlay_mode_keeps_old_text_extractable(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    old_rect = find_visible_text_rects(input_pdf, 1, "US$ 1,000.00")[0]
    edit = OverlayEdit(
        page_number=1, rect=old_rect, text="US$ 1,500.00", font_size=12, mode="overlay"
    )
    audit = edit_pdf(input_pdf, output_pdf, [edit])

    assert "US$ 1,000.00" in _page_text(output_pdf)
    assert audit[0].mode == "overlay"


def test_replace_mode_keeps_images_under_rect(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"

    document = pymupdf.open()
    page = document.new_page()
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 4, 4), False)
    pixmap.set_rect(pixmap.irect, (200, 30, 30))
    page.insert_image(pymupdf.Rect(60, 50, 300, 90), pixmap=pixmap)
    page.insert_text((72, 72), "Draft label", fontsize=12)
    document.save(str(input_pdf))
    document.close()

    edit = OverlayEdit(page_number=1, rect=(70, 58, 160, 78), text="Final label", font_size=12)
    edit_pdf(input_pdf, output_pdf, [edit])

    with pymupdf.open(str(output_pdf)) as result:
        assert len(result[0].get_images()) == 1
        assert "Draft label" not in result[0].get_text()


@pytest.mark.parametrize(
    ("label", "text", "font_hint"),
    [
        # Avoids the "ու" ligature: it renders correctly, but MuPDF's bundled
        # Armenian font maps it back to the wrong character on text extraction.
        ("armenian", "Գին՝ 1,500 դրամ", "Armenian"),
        ("arabic", "مرحبا", "Arabic"),
        ("chinese", "金额：1,500 元", None),
        ("latin", "Grüße – €1,500", None),
    ],
)
def test_replacement_text_supports_many_scripts(
    tmp_path: Path, label: str, text: str, font_hint: str | None
) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / f"output_{label}.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(page_number=1, rect=(150, 55, 400, 85), text=text, font_size=12)
    edit_pdf(input_pdf, output_pdf, [edit])

    with pymupdf.open(str(output_pdf)) as result:
        page = result[0]
        extracted = unicodedata.normalize("NFKC", page.get_text())
        assert unicodedata.normalize("NFKC", text) in extracted
        if font_hint:
            font_names = " ".join(font[3] for font in page.get_fonts())
            assert font_hint in font_names


def test_multiline_replacement_text(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(
        page_number=1, rect=(72, 55, 400, 110), text="Line one\nLine two", font_size=12
    )
    edit_pdf(input_pdf, output_pdf, [edit])

    text = _page_text(output_pdf)
    assert "Line one" in text and "Line two" in text


def test_text_that_cannot_fit_raises(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(
        page_number=1, rect=(72, 60, 90, 66), text="Far too long for this box", font_size=12
    )
    with pytest.raises(ValueError, match="does not fit"):
        edit_pdf(input_pdf, output_pdf, [edit])


def test_unicode_watermark(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(page_number=1, rect=(150, 58, 280, 80), text="US$ 1,500.00", font_size=11)
    edit_pdf(input_pdf, output_pdf, [edit], watermark_text="Խմբագրված պատճեն")

    assert "Խմբագրված պատճեն" in _page_text(output_pdf)


def test_mode_from_mapping_and_validation(tmp_path: Path) -> None:
    payload = {"page_number": 1, "rect": [150, 58, 280, 80], "text": "x"}
    assert OverlayEdit.from_mapping(payload).mode == "replace"
    assert OverlayEdit.from_mapping(payload, default_mode="overlay").mode == "overlay"
    assert OverlayEdit.from_mapping({**payload, "mode": "Overlay"}).mode == "overlay"

    input_pdf = tmp_path / "input.pdf"
    _create_sample_pdf(input_pdf)
    bad = OverlayEdit.from_mapping({**payload, "mode": "erase"})
    with pytest.raises(ValueError, match="Mode"):
        edit_pdf(input_pdf, tmp_path / "output.pdf", [bad])
