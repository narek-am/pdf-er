from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pymupdf
import pytest

from pdf_er.cli import EXIT_INVALID, EXIT_NOT_FOUND, EXIT_OK, main


def _make_pdf(path: Path, lines: list[str] | None = None) -> Path:
    document = pymupdf.open()
    page = document.new_page()
    for index, line in enumerate(lines or ["Total: 1,000.00 AMD", "Signed by Ann"]):
        page.insert_text((72, 72 + index * 24), line, fontname="tiro", fontsize=12)
    document.save(str(path))
    document.close()
    return path


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict, dict]:
    code = main(list(argv))
    captured = capsys.readouterr()
    out = json.loads(captured.out) if captured.out.strip() else {}
    err = json.loads(captured.err) if captured.err.strip() else {}
    return code, out, err


def _text(path: Path) -> str:
    with pymupdf.open(str(path)) as document:
        return document[0].get_text()


def test_info(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    code, out, _ = _run(capsys, "info", str(pdf))
    assert code == EXIT_OK and out["ok"] is True
    assert out["page_count"] == 1
    assert out["pages"][0] == {
        "page": 1, "width": 595.0, "height": 842.0, "rotation": 0,
        "has_text": True, "image_count": 0,
    }


def test_text_lists_lines_with_style(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    code, out, _ = _run(capsys, "text", str(pdf))
    assert code == EXIT_OK
    lines = out["pages"][0]["lines"]
    assert [line["text"] for line in lines] == ["Total: 1,000.00 AMD", "Signed by Ann"]
    span = lines[0]["spans"][0]
    assert span["font"] == "Times-Roman" and span["size"] == 12.0 and span["color"] == "#000000"
    assert len(span["rect"]) == 4


def test_find_and_not_found(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    code, out, _ = _run(capsys, "find", str(pdf), "1,000.00")
    assert code == EXIT_OK and out["count"] == 1
    match = out["matches"][0]
    assert match["page"] == 1 and match["style"]["font"] == "Times-Roman"

    code, out, _ = _run(capsys, "find", str(pdf), "nothing here")
    assert code == EXIT_NOT_FOUND and out["count"] == 0


def test_style_at_rect(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    code, out, _ = _run(capsys, "style", str(pdf), "--page", "1", "--rect", "70", "60", "200", "76")
    assert code == EXIT_OK and out["style"]["size"] == 12.0
    code, out, _ = _run(
        capsys, "style", str(pdf), "--page", "1", "--rect", "300", "300", "400", "320"
    )
    assert code == EXIT_NOT_FOUND and out["style"] is None


def test_render_with_highlight(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    png = tmp_path / "page.png"
    code, out, _ = _run(
        capsys, "render", str(pdf), "--out", str(png), "--highlight", "70", "60", "200", "76"
    )
    assert code == EXIT_OK and Path(out["image"]) == png.resolve()
    assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert _text(pdf).startswith("Total")  # the PDF itself is untouched


def test_replace_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    out_pdf = tmp_path / "out.pdf"
    code, out, _ = _run(capsys, "edit", str(pdf), str(out_pdf), "--replace", "1,000.00", "1,500.00")
    assert code == EXIT_OK
    assert out["output"] == str(out_pdf.resolve())
    assert Path(out["audit_log"]).exists()
    edit = out["edits"][0]
    assert edit["old_visible_text"] == "1,000.00" and edit["new_text"] == "1,500.00"
    assert edit["font_size"] == 12.0 and edit["text_scale"] == 1.0
    # Times-Roman is matched by MuPDF's built-in metric-compatible font (or an installed one).
    assert edit["font_used"].startswith(("builtin:", "installed:"))
    text = _text(out_pdf)
    assert "1,500.00" in text and "1,000.00" not in text and "AMD" in text


def test_longer_replacement_uses_free_space(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf", ["Signed by Ann"])
    out_pdf = tmp_path / "out.pdf"
    code, out, _ = _run(
        capsys, "edit", str(pdf), str(out_pdf), "--replace", "Ann", "Anna-Maria Petrosyan"
    )
    assert code == EXIT_OK
    assert out["edits"][0]["text_scale"] == 1.0  # not shrunk: nothing to its right
    assert "Anna-Maria Petrosyan" in _text(out_pdf)


def test_replace_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf", ["Fee 10", "Tax 10"])
    out_pdf = tmp_path / "out.pdf"

    code, _, err = _run(capsys, "edit", str(pdf), str(out_pdf), "--replace", "999", "1")
    assert code == EXIT_NOT_FOUND and err["error"]["type"] == "not_found"

    code, _, err = _run(capsys, "edit", str(pdf), str(out_pdf), "--replace", "10", "20")
    assert code == EXIT_INVALID and err["error"]["type"] == "ambiguous"
    assert not out_pdf.exists()

    code, out, _ = _run(capsys, "edit", str(pdf), str(out_pdf), "--replace", "10", "20", "--all")
    assert code == EXIT_OK and len(out["edits"]) == 2


def test_output_exists_and_force(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    out_pdf = tmp_path / "out.pdf"
    args = ["edit", str(pdf), str(out_pdf), "--replace", "Ann", "Bob"]
    assert _run(capsys, *args)[0] == EXIT_OK

    code, _, err = _run(capsys, *args)
    assert code == EXIT_INVALID and err["error"]["type"] == "file_exists"
    assert _run(capsys, *args, "--force")[0] == EXIT_OK

    code, _, err = _run(capsys, "edit", str(pdf), str(pdf), "--replace", "Ann", "Bob", "--force")
    assert code == EXIT_INVALID and "overwrite the input" in err["error"]["message"]


def test_rect_edit_and_style_flags(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    out_pdf = tmp_path / "out.pdf"
    code, out, _ = _run(
        capsys, "edit", str(pdf), str(out_pdf), "--page", "1", "--rect", "72", "300", "300", "330",
        "--text", "Approved", "--font", "serif", "--bold", "--text-color", "#008000",
        "--watermark",
    )
    assert code == EXIT_OK
    assert out["edits"][0]["text_color"] == "#008000"
    assert "Approved" in _text(out_pdf) and "Edited copy" in _text(out_pdf)

    code, _, err = _run(capsys, "edit", str(pdf), str(tmp_path / "x.pdf"), "--page", "1",
                        "--text", "no rect")
    assert code == EXIT_INVALID and "--rect" in err["error"]["message"]


def test_edits_from_json_and_stdin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    edits = [{"page_number": 1, "rect": [72, 300, 300, 330], "text": "From JSON"}]

    code, _, _ = _run(
        capsys, "edit", str(pdf), str(tmp_path / "a.pdf"), "--edits", json.dumps(edits)
    )
    assert code == EXIT_OK and "From JSON" in _text(tmp_path / "a.pdf")

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"edits": edits})))
    code, _, _ = _run(capsys, "edit", str(pdf), str(tmp_path / "b.pdf"), "--edits-file", "-")
    assert code == EXIT_OK and "From JSON" in _text(tmp_path / "b.pdf")

    code, _, err = _run(capsys, "edit", str(pdf), str(tmp_path / "c.pdf"), "--edits", "[oops")
    assert code == EXIT_INVALID and err["error"]["type"] == "invalid_json"

    bad = [{"page_number": 9, "rect": [1, 1, 50, 20], "text": "x"}]
    code, _, err = _run(
        capsys, "edit", str(pdf), str(tmp_path / "d.pdf"), "--edits", json.dumps(bad)
    )
    assert code == EXIT_INVALID and "out of range" in err["error"]["message"]


def test_dry_run_writes_no_pdf(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    out_pdf = tmp_path / "out.pdf"
    code, out, _ = _run(
        capsys, "edit", str(pdf), str(out_pdf), "--replace", "1,000.00", "1,500.00",
        "--dry-run", "--preview-dir", str(tmp_path / "prev"),
    )
    assert code == EXIT_OK and out["dry_run"] is True
    assert not out_pdf.exists()
    assert Path(out["previews"][0]["edited"]).exists()


def test_usage_errors_are_json(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["edit"])
    assert exc.value.code == EXIT_INVALID
    err = json.loads(capsys.readouterr().err)
    assert err["ok"] is False and err["error"]["type"] == "usage_error"


def test_missing_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = _run(capsys, "info", str(tmp_path / "nope.pdf"))
    assert code == EXIT_INVALID and err["error"]["type"] == "file_not_found"


def test_installed_entry_point_runs(tmp_path: Path) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    result = subprocess.run(
        [sys.executable, "-m", "pdf_er", "find", str(pdf), "Ann"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == EXIT_OK, result.stderr
    assert json.loads(result.stdout)["count"] == 1


def test_refuses_hard_link_to_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    link = tmp_path / "link.pdf"
    link.hardlink_to(pdf)
    before = pdf.read_bytes()

    code, _, err = _run(capsys, "edit", str(pdf), str(link), "--replace", "Ann", "Bob", "--force")
    assert code == EXIT_INVALID and "same file as the input" in err["error"]["message"]
    assert pdf.read_bytes() == before


def test_partial_word_replacement_does_not_overlap_rest_of_word(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf", ["ABCDEF"])
    out_pdf = tmp_path / "out.pdf"
    code, out, _ = _run(capsys, "edit", str(pdf), str(out_pdf), "--replace", "ABC", "XXXXXXXX")
    assert code == EXIT_OK
    assert out["edits"][0]["text_scale"] < 1.0  # shrunk to stay clear of the kept "DEF"
    with pymupdf.open(str(out_pdf)) as document:
        words = {word[4]: word for word in document[0].get_text("words")}
    assert words["XXXXXXXX"][2] <= words["DEF"][0] + 0.5


def test_edits_file_accepts_edits_object(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    edits_file = tmp_path / "edits.json"
    edits_file.write_text(
        json.dumps({"edits": [{"page_number": 1, "rect": [72, 300, 300, 330], "text": "Obj"}]})
    )
    code, _, _ = _run(
        capsys, "edit", str(pdf), str(tmp_path / "o.pdf"), "--edits-file", str(edits_file)
    )
    assert code == EXIT_OK and "Obj" in _text(tmp_path / "o.pdf")
