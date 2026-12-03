from __future__ import annotations

import io
import json
from pathlib import Path

import pymupdf
import pytest

from pdf_er.batch import SpecError, apply_spec, run_spec
from pdf_er.cli import EXIT_INVALID, EXIT_NOT_FOUND, EXIT_OK, main


def _make_pdf(path: Path, pages: int = 3) -> Path:
    document = pymupdf.open()
    for number in range(1, pages + 1):
        page = document.new_page(width=300, height=200)
        page.insert_text((20, 40), f"Page {number} total 1,000.00", fontname="helv", fontsize=12)
    document.save(str(path))
    document.close()
    return path


def _make_signature(path: Path, width: int = 60, height: int = 20) -> Path:
    """A PNG whose only opaque pixels are a horizontal blue stroke."""

    samples = bytearray()
    for y in range(height):
        for _x in range(width):
            samples += bytes([0, 0, 200, 255 if abs(y - height // 2) < 3 else 0])
    pymupdf.Pixmap(pymupdf.csRGB, width, height, bytes(samples), True).save(str(path))
    return path


def _pages(path: Path) -> list[tuple[str, int, int]]:
    with pymupdf.open(str(path)) as document:
        return [
            (page.get_text().split("\n")[0], page.rotation, len(page.get_images()))
            for page in document
        ]


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict, dict]:
    code = main(list(argv))
    captured = capsys.readouterr()
    out = json.loads(captured.out) if captured.out.strip() else {}
    err = json.loads(captured.err) if captured.err.strip() else {}
    return code, out, err


def test_apply_runs_every_operation_in_order(tmp_path: Path) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    _make_signature(tmp_path / "sig.png")
    spec = {
        "operations": [
            {"op": "replace", "find": "1,000.00", "text": "1,500.00", "all": True},
            {"op": "add_text", "page": 1, "rect": [20, 60, 200, 80], "text": "Approved"},
            {"op": "image", "page": 2, "rect": [20, 60, 140, 100], "file": "sig.png"},
            {"op": "rotate_pages", "pages": [2], "angle": 90},
            {"op": "reorder_pages", "order": [3, 1, 2]},
            {"op": "delete_pages", "pages": [1]},
            {"op": "insert_blank_page", "after": 2},
        ],
        "watermark": "Edited copy",
    }
    out = tmp_path / "out.pdf"
    report = apply_spec(pdf, out, spec, base_dir=tmp_path)

    assert report["page_count"] == 3
    assert [op["op"] for op in report["operations"]] == [o["op"] for o in spec["operations"]]
    assert report["operations"][0]["count"] == 3
    assert _pages(out) == [
        ("Page 1 total 1,500.00", 0, 0),
        ("Page 2 total 1,500.00", 90, 1),
        ("", 0, 0),
    ]
    with pymupdf.open(str(out)) as document:
        text = [page.get_text() for page in document]
    assert "Approved" in text[0] and "1,000.00" not in "".join(text)
    # Watermark only on pages that were edited, wherever they ended up.
    assert ["Edited copy" in page_text for page_text in text] == [True, True, False]

    audit = json.loads(Path(report["audit_log"]).read_text(encoding="utf-8"))
    assert audit["original_file_name"] == "in.pdf"
    assert len(audit["operations"]) == 7
    # The input is untouched.
    assert _pages(pdf)[0] == ("Page 1 total 1,000.00", 0, 0)


def test_add_text_removes_nothing(tmp_path: Path) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf", pages=1)
    result = run_spec(
        pdf, {"operations": [{"op": "add_text", "page": 1, "rect": [10, 20, 290, 60],
                              "text": "Note"}]},
    )
    with pymupdf.open(stream=result.pdf_bytes, filetype="pdf") as document:
        text = document[0].get_text()
    assert "Page 1 total 1,000.00" in text and "Note" in text
    assert result.operations[0]["edit"]["mode"] == "add"


def test_signature_is_transparent_and_upright_on_rotated_page(tmp_path: Path) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf", pages=1)
    signature = _make_signature(tmp_path / "sig.png")
    result = run_spec(
        pdf,
        {"operations": [
            {"op": "rotate_pages", "angle": 90},
            {"op": "image", "page": 1, "rect": [20, 20, 140, 60], "file": str(signature)},
        ]},
    )
    assert result.operations[1]["rect"] == [20.0, 20.0, 140.0, 60.0]
    with pymupdf.open(stream=result.pdf_bytes, filetype="pdf") as document:
        page = document[0]
        assert page.rotation == 90
        pix = page.get_pixmap(clip=pymupdf.Rect(20, 20, 140, 60), alpha=False)
    # Rows outside the stroke stay white (transparent PNG); the stroke runs
    # left to right (upright), so the middle row is blue across its width.
    top = pix.pixel(pix.width // 2, 1)
    middle = [pix.pixel(x, pix.height // 2) for x in (5, pix.width // 2, pix.width - 5)]
    assert top == (255, 255, 255)
    assert all(pixel[2] > 150 and pixel[0] < 80 for pixel in middle)


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        ({"op": "nope"}, "unknown op"),
        ({"op": "add_text", "page": 9, "rect": [0, 0, 10, 10], "text": "x"}, "page"),
        ({"op": "add_text", "page": 1, "text": "x"}, "rect"),
        ({"op": "delete_pages", "pages": [1, 2, 3]}, "every page"),
        ({"op": "reorder_pages", "order": [1, 2]}, "exactly once"),
        ({"op": "rotate_pages", "angle": 45}, "angle"),
        ({"op": "image", "page": 1, "rect": [0, 0, 10, 10], "file": "x.svg"}, "image type"),
        ({"op": "replace", "find": "Page", "text": "P"}, "occurs 3 times"),
    ],
)
def test_bad_operations_name_their_index(tmp_path: Path, operation: dict, message: str) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    spec = {"operations": [{"op": "rotate_pages", "angle": 90}, operation]}
    with pytest.raises(SpecError, match=r"operations\[1\]") as info:
        run_spec(pdf, spec)
    assert message in str(info.value)


def test_cli_apply_from_stdin_and_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    out = tmp_path / "out.pdf"
    spec = [{"op": "replace", "find": "Page 2", "text": "Seite 2"},
            {"op": "delete_pages", "pages": [3]}]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(spec)))
    code, report, _ = _run(capsys, "apply", str(pdf), str(out), "--spec", "-")
    assert code == EXIT_OK and report["ok"] is True and report["page_count"] == 2
    assert report["edited_pages"] == [2]
    assert Path(report["audit_log"]).is_file()

    code, _, err = _run(capsys, "apply", str(pdf), str(out), "--spec", json.dumps(spec))
    assert code == EXIT_INVALID and err["error"]["type"] == "file_exists"

    missing = tmp_path / "missing.pdf"
    code, _, err = _run(
        capsys, "apply", str(pdf), str(missing), "--spec",
        '[{"op": "replace", "find": "nowhere", "text": "x"}]',
    )
    assert code == EXIT_NOT_FOUND and err["error"]["type"] == "not_found"
    assert not missing.exists()

    code, _, err = _run(capsys, "apply", str(pdf), str(missing), "--spec", '{"operations": []}')
    assert code == EXIT_INVALID and "no operations" in err["error"]["message"]


def test_cli_apply_dry_run_with_previews(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf")
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(
        {"operations": [{"op": "add_text", "page": 2, "rect": [20, 60, 200, 80], "text": "Hi"}]}
    ))
    out = tmp_path / "out.pdf"
    code, report, _ = _run(
        capsys, "apply", str(pdf), str(out), "--spec", str(spec_file), "--dry-run",
        "--preview-dir", str(tmp_path / "prev"),
    )
    assert code == EXIT_OK and report["dry_run"] is True
    assert not out.exists()
    assert [Path(p["edited"]).is_file() for p in report["previews"]] == [True]


def test_edit_add_mode_keeps_text_and_draws_no_box(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pdf = _make_pdf(tmp_path / "in.pdf", pages=1)
    out = tmp_path / "out.pdf"
    code, report, _ = _run(
        capsys, "edit", str(pdf), str(out), "--mode", "add", "--page", "1",
        "--rect", "10", "20", "290", "60", "--text", "Over",
    )
    assert code == EXIT_OK
    assert report["edits"][0]["background_color"] == "none"
    with pymupdf.open(str(out)) as document:
        text = document[0].get_text()
    assert "Page 1 total 1,000.00" in text and "Over" in text
