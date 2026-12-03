from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import pymupdf
import pytest

import pdf_er.core as pdf_overlay_core
from pdf_er.core import (
    OverlayEdit,
    builtin_font_for,
    edit_pdf,
    find_installed_font,
    find_visible_text_rects,
    get_text_style,
    normalize_font_name,
    render_preview_with_edits,
    save_audit_log,
    to_page_space,
    to_visible_space,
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
        # Includes "ու" and "Ու", which fonts ligate and used to extract wrongly.
        ("armenian", "Ուղարկված գումար՝ 1,500", "Armenian"),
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
    assert OverlayEdit.from_mapping(payload, defaults={"mode": "overlay"}).mode == "overlay"
    assert OverlayEdit.from_mapping({**payload, "mode": "Overlay"}).mode == "overlay"

    input_pdf = tmp_path / "input.pdf"
    _create_sample_pdf(input_pdf)
    bad = OverlayEdit.from_mapping({**payload, "mode": "erase"})
    with pytest.raises(ValueError, match="Mode"):
        edit_pdf(input_pdf, tmp_path / "output.pdf", [bad])


# --- fonts -----------------------------------------------------------------


def _write_test_font(directory: Path) -> Path:
    """Write a real TrueType font that ships inside MuPDF (no system fonts needed)."""

    font_path = directory / "DroidSansFallback.ttf"
    font_path.write_bytes(pymupdf.Font(ordering=0).buffer)
    return font_path


def _fonts_used(pdf_path: Path) -> str:
    with pymupdf.open(str(pdf_path)) as document:
        return " | ".join(font[3] for font in document[0].get_fonts())


def _create_styled_pdf(
    pdf_path: Path, *, fontname: str = "tibo", fontbuffer: bytes | None = None,
    subset: bool = False,
) -> None:
    document = pymupdf.open()
    page = document.new_page()
    if fontbuffer is not None:
        page.insert_font(fontname="F1", fontbuffer=fontbuffer)
        fontname = "F1"
    page.insert_text(
        (72, 72), "Total due: 1,000.00 AMD", fontname=fontname, fontsize=14, color=(0.8, 0, 0)
    )
    if subset:
        document.subset_fonts()
    document.save(str(pdf_path))
    document.close()


def _char_origin(pdf_path: Path, char: str) -> tuple[float, float]:
    with pymupdf.open(str(pdf_path)) as document:
        for block in document[0].get_text("rawdict")["blocks"]:
            for line in block.get("lines", []):
                for span in line["spans"]:
                    for item in span["chars"]:
                        if item["c"] == char:
                            return item["origin"]
    raise AssertionError(f"{char!r} not found")


def test_custom_font_file(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)
    font_path = _write_test_font(tmp_path)

    edit = OverlayEdit(
        page_number=1, rect=(150, 55, 400, 85), text="US$ 1,500.00", font_size=12,
        font_file=str(font_path),
    )
    audit = edit_pdf(input_pdf, output_pdf, [edit])

    assert "Droid Sans Fallback" in _fonts_used(output_pdf)
    assert audit[0].font_used == "file:DroidSansFallback.ttf"
    assert "US$ 1,500.00" in _page_text(output_pdf)


def test_bad_font_file_is_rejected(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    _create_sample_pdf(input_pdf)
    fake_font = tmp_path / "fake.ttf"
    fake_font.write_bytes(b"not a font")

    edit = OverlayEdit(1, (150, 55, 400, 85), "x", 12, font_file=str(fake_font))
    with pytest.raises(ValueError, match="Could not load font"):
        edit_pdf(input_pdf, tmp_path / "output.pdf", [edit])


def test_bold_italic_generic_font(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(1, (150, 55, 400, 85), "Approved", 12, font="serif", bold=True, italic=True)
    edit_pdf(input_pdf, output_pdf, [edit])

    assert "Bold Italic" in _fonts_used(output_pdf)


def test_auto_font_matches_size_color_weight_and_position(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_styled_pdf(input_pdf)  # Times-Bold, 14pt, red

    rect = find_visible_text_rects(input_pdf, 1, "1,000.00")[0]
    with pymupdf.open(str(input_pdf)) as document:
        style = get_text_style(document[0], rect)
    assert style is not None
    assert (style.font_size, style.color, style.bold) == (14.0, "#cc0000", True)
    assert style.generic_family == "serif"

    edit = OverlayEdit(1, rect, "1,500.00", font_size=9, font="auto", bg_color="none")
    audit = edit_pdf(input_pdf, output_pdf, [edit])

    assert audit[0].font_size == 14.0
    assert audit[0].text_color == "#cc0000"
    assert "Bold" in _fonts_used(output_pdf)
    old_x, old_y = _char_origin(input_pdf, "1")
    new_x, new_y = _char_origin(output_pdf, "1")
    assert abs(new_x - old_x) < 0.5
    assert abs(new_y - old_y) < 0.25


def test_auto_font_reuses_embedded_font(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_styled_pdf(input_pdf, fontbuffer=pymupdf.Font(ordering=0).buffer)

    rect = find_visible_text_rects(input_pdf, 1, "1,000.00")[0]
    audit = edit_pdf(input_pdf, output_pdf, [OverlayEdit(1, rect, "1,500.00", 9, font="auto")])

    assert audit[0].font_used == "embedded:Droid Sans Fallback Regular"


def test_auto_font_uses_installed_font_for_subset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    # A subset has no "5", so the embedded copy cannot draw "1,500.00".
    _create_styled_pdf(input_pdf, fontbuffer=pymupdf.Font(ordering=0).buffer, subset=True)
    font_dir = tmp_path / "fonts"
    font_dir.mkdir()
    _write_test_font(font_dir)
    monkeypatch.setattr(pdf_overlay_core, "_default_font_dirs", lambda: [font_dir])

    rect = find_visible_text_rects(input_pdf, 1, "1,000.00")[0]
    audit = edit_pdf(input_pdf, output_pdf, [OverlayEdit(1, rect, "1,500.00", 9, font="auto")])

    assert audit[0].font_used.startswith("installed:DroidSansFallback.ttf")
    # Added fonts are subset, so the copy stays small.
    assert output_pdf.stat().st_size < 200_000


def test_auto_font_without_text_falls_back(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(1, (300, 300, 400, 330), "Note", 12, font="auto")
    audit = edit_pdf(input_pdf, output_pdf, [edit])

    assert "no text found" in audit[0].font_used
    assert "Note" in _page_text(output_pdf)


def test_find_installed_font(tmp_path: Path) -> None:
    _write_test_font(tmp_path)
    assert find_installed_font("ABCDEF+Droid Sans Fallback Regular", [tmp_path]) is not None
    assert find_installed_font("Arial-BoldMT", [tmp_path]) is None


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("Arial-BoldMT", "arialbold"),
        ("Arial Bold", "arialbold"),
        ("TimesNewRomanPSMT", "timesnewroman"),
        ("Times New Roman", "timesnewroman"),
        ("Times-Roman", "times"),
        ("TimesNewRomanPS-BoldItalicMT", "timesnewromanbolditalic"),
        ("ABCDEF+DejaVu Serif Bold", "dejavuserifbold"),
        ("DejaVuSerif-Bold", "dejavuserifbold"),
        ("Liberation Sans Regular", "liberationsans"),
        ("Helvetica-Oblique", "helveticaitalic"),
    ],
)
def test_normalize_font_name(name: str, key: str) -> None:
    assert normalize_font_name(name) == key


# --- removal details ---------------------------------------------------------


def test_text_after_the_edit_does_not_move(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_styled_pdf(input_pdf, fontname="helv")

    rect = find_visible_text_rects(input_pdf, 1, "1,000.00")[0]
    before = _char_origin(input_pdf, "A")
    edit_pdf(input_pdf, output_pdf, [OverlayEdit(1, rect, "1,500.00", 14)])

    after = _char_origin(output_pdf, "A")
    assert abs(after[0] - before[0]) < 0.5


def test_transparent_background(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)

    edit = OverlayEdit(1, (150, 58, 280, 80), "US$ 1,500.00", 11, bg_color="none")
    edit_pdf(input_pdf, output_pdf, [edit])
    with pymupdf.open(str(output_pdf)) as document:
        assert document[0].get_drawings() == []
    assert "1,000.00" not in _page_text(output_pdf)

    overlay = OverlayEdit(1, (150, 58, 280, 80), "x", 11, bg_color="none", mode="overlay")
    with pytest.raises(ValueError, match="Overlay mode needs a background"):
        edit_pdf(input_pdf, tmp_path / "output2.pdf", [overlay])


def test_font_fields_from_mapping() -> None:
    payload = {"page_number": 1, "rect": [1, 1, 50, 20], "text": "x"}
    edit = OverlayEdit.from_mapping(payload, defaults={"font": "auto", "bold": True})
    assert (edit.font, edit.bold, edit.italic, edit.font_file) == ("auto", True, False, None)
    edit = OverlayEdit.from_mapping({**payload, "font": "Serif", "italic": "true"})
    assert (edit.font, edit.italic) == ("serif", True)


# --- rotated and cropped pages ----------------------------------------------


def _create_rotated_pdf(
    pdf_path: Path, rotation: int, *, cropped: bool, width: float = 600, height: float = 600
) -> None:
    """A page with /Rotate whose text reads upright when displayed."""

    document = pymupdf.open()
    page = document.new_page(width=width, height=height)
    if cropped:
        page.set_cropbox(pymupdf.Rect(50, 50, 550, 500))
    page.set_rotation(rotation)
    # Build the content in unrotated space, rotated so it displays upright.
    target = to_page_space(page, pymupdf.Rect(40, 30, 300, 50))
    page.set_rotation(0)
    page.insert_htmlbox(
        target, "Total: 1,000.00 AMD", css="* {font-family: serif; font-size: 12px}",
        rotate=rotation,
    )
    page.set_rotation(rotation)
    document.save(str(pdf_path))
    document.close()


def _visible_char_origin(pdf_path: Path, char: str) -> tuple[float, float]:
    with pymupdf.open(str(pdf_path)) as document:
        page = document[0]
        for block in page.get_text("rawdict")["blocks"]:
            for line in block.get("lines", []):
                for span in line["spans"]:
                    for item in span["chars"]:
                        if item["c"] == char:
                            point = pymupdf.Point(item["origin"]) * page.rotation_matrix
                            return (point.x, point.y)
    raise AssertionError(f"{char!r} not found")


@pytest.mark.parametrize("cropped", [False, True])
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotated_and_cropped_pages(tmp_path: Path, rotation: int, cropped: bool) -> None:
    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_rotated_pdf(input_pdf, rotation, cropped=cropped)

    # Matches come back in visible coordinates: near where the text was placed.
    matches = find_visible_text_rects(input_pdf, 1, "1,000.00")
    assert len(matches) == 1
    x0, y0, x1, y1 = matches[0]
    assert 40 < x0 < x1 < 300 and 20 < y0 < y1 < 55

    edit = OverlayEdit(1, matches[0], "1,500.00", 12, font="auto", bg_color="none")
    edit_pdf(input_pdf, output_pdf, [edit], watermark_text="Edited copy")

    text = _page_text(output_pdf)
    assert "1,000.00" not in text
    assert "1,500.00" in text and "Edited copy" in text
    # New text is upright, on the original baseline, and neighbors did not move.
    old_one, new_one = _visible_char_origin(input_pdf, "1"), _visible_char_origin(output_pdf, "1")
    assert abs(new_one[0] - old_one[0]) < 0.5 and abs(new_one[1] - old_one[1]) < 0.25
    old_a, new_a = _visible_char_origin(input_pdf, "A"), _visible_char_origin(output_pdf, "A")
    assert abs(new_a[0] - old_a[0]) < 0.5 and abs(new_a[1] - old_a[1]) < 0.5
    with pymupdf.open(str(output_pdf)) as document:
        page = document[0]
        assert page.rotation == rotation
        for word in page.get_text("words"):
            visible = to_visible_space(page, word[:4])
            assert visible.width > visible.height  # reads left to right, not sideways
        footer = [w for w in page.get_text("words") if w[4] == "Edited"][0]
        assert to_visible_space(page, footer[:4]).y0 > page.rect.height - 50


def test_edit_rect_is_checked_against_visible_page_size(tmp_path: Path) -> None:
    input_pdf = tmp_path / "input.pdf"
    # A 400x600 portrait page rotated 90 degrees displays as 600 wide, 400 tall.
    _create_rotated_pdf(input_pdf, 90, cropped=False, width=400, height=600)
    edit_pdf(input_pdf, tmp_path / "ok.pdf", [OverlayEdit(1, (500, 100, 590, 130), "ok", 12)])
    with pytest.raises(ValueError, match="outside page"):
        edit_pdf(input_pdf, tmp_path / "bad.pdf", [OverlayEdit(1, (500, 100, 610, 130), "x", 12)])


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("Times-Roman", "tiro"),
        ("TimesNewRomanPS-BoldMT", "tibo"),
        ("Helvetica-Oblique", "heit"),
        ("Arial-BoldItalicMT", "hebi"),
        ("CourierNewPSMT", "cour"),
        ("Calibri", None),
    ],
)
def test_builtin_font_for(name: str, code: str | None) -> None:
    assert builtin_font_for(name) == code


def test_shared_glyphs_extract_as_typed(tmp_path: Path) -> None:
    """Fonts like Windows' Times New Roman draw "-" and soft hyphen (and space
    and no-break space) with one glyph; extraction must return what was typed."""

    from io import BytesIO

    from fontTools.ttLib import TTFont

    font = TTFont(BytesIO(pymupdf.Font(ordering=0).buffer))
    for table in font["cmap"].tables:
        if table.isUnicode():
            table.cmap[0x00AD] = table.cmap[0x002D]
            table.cmap[0x00A0] = table.cmap[0x0020]
    font_path = tmp_path / "shared.ttf"
    font.save(str(font_path))

    input_pdf = tmp_path / "input.pdf"
    output_pdf = tmp_path / "output.pdf"
    _create_sample_pdf(input_pdf)
    edit = OverlayEdit(
        1, (72, 200, 500, 230), "Anna-Maria Petrosyan", 12, font_file=str(font_path)
    )
    edit_pdf(input_pdf, output_pdf, [edit])

    assert "Anna-Maria Petrosyan" in _page_text(output_pdf)
