"""Apply a list of operations to a PDF in one pass, with one audit log.

A spec is a JSON object (or a bare list of operations)::

    {
      "operations": [
        {"op": "replace", "find": "1,000.00", "text": "1,500.00"},
        {"op": "add_text", "page": 1, "rect": [72, 700, 300, 720], "text": "Approved"},
        {"op": "image", "page": 1, "rect": [400, 700, 520, 760], "file": "signature.png"},
        {"op": "delete_pages", "pages": [3]}
      ],
      "watermark": "Edited copy"
    }

Operations run in order on one in-memory copy. Page numbers always refer to
the document as it is at that step, so after deleting or reordering pages,
later operations use the new numbering. Nothing is written unless every
operation succeeds.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pymupdf

from pdf_er.core import (
    AUDIT_NOTE,
    EDIT_MODES,
    OverlayEdit,
    _apply_watermark,
    _check_page_number,
    _rect_list,
    _validate_edit_for_page,
    apply_overlay_edit,
    search_document,
    to_page_space,
    to_visible_space,
    validate_output_path,
    validate_pdf_path,
)

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".jxr")

# Text style fields an operation may carry (see OverlayEdit).
STYLE_FIELDS = (
    "font", "font_file", "font_size", "bold", "italic", "align", "text_color", "bg_color",
)


class SpecError(ValueError):
    """A problem with one operation in a spec; the message names the operation."""


class SpecNotFound(SpecError):
    """A ``replace`` operation found no text to replace."""


@dataclass
class BatchResult:
    """What a batch did: one record per operation, plus the final page count."""

    operations: list[dict[str, Any]] = field(default_factory=list)
    page_count: int = 0
    edited_pages: list[int] = field(default_factory=list)
    pdf_bytes: bytes = b""


# --- spec parsing -------------------------------------------------------------------


def load_spec(source: str | Path | Mapping[str, Any] | Sequence[Any]) -> dict[str, Any]:
    """Load a spec from a path, a JSON string, or an already-parsed object."""

    if isinstance(source, (str, Path)) and not str(source).lstrip().startswith(("{", "[")):
        path = Path(source).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Spec file not found: {path}")
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    elif isinstance(source, str):
        payload = json.loads(source)
    else:
        payload = source

    if isinstance(payload, list):
        payload = {"operations": payload}
    if not isinstance(payload, Mapping) or not isinstance(payload.get("operations"), list):
        raise SpecError('A spec must be a list of operations or {"operations": [...]}.')
    if not payload["operations"]:
        raise SpecError("The spec has no operations.")
    return dict(payload)


def _require(op: Mapping[str, Any], name: str) -> Any:
    if name not in op or op[name] in (None, ""):
        raise SpecError(f"missing required field {name!r}")
    return op[name]


def _page_list(value: Any, name: str = "pages") -> list[int]:
    if isinstance(value, int):
        return [value]
    if not isinstance(value, list) or not all(isinstance(item, int) for item in value):
        raise SpecError(f"{name!r} must be a page number or a list of page numbers")
    return list(value)


def _style(op: Mapping[str, Any], defaults: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(defaults)
    merged.update({key: op[key] for key in STYLE_FIELDS if key in op})
    return merged


# --- operations -----------------------------------------------------------------------


@dataclass
class _Context:
    document: pymupdf.Document
    defaults: Mapping[str, Any]
    base_dir: Path
    edited_page_xrefs: list[int] = field(default_factory=list)

    def page(self, number: Any) -> pymupdf.Page:
        if not isinstance(number, int):
            raise SpecError("'page' must be a page number")
        _check_page_number(self.document, number)
        return self.document.load_page(number - 1)

    def mark_edited(self, page: pymupdf.Page) -> None:
        if page.xref not in self.edited_page_xrefs:
            self.edited_page_xrefs.append(page.xref)


def _text_edit(ctx: _Context, edit: OverlayEdit) -> dict[str, Any]:
    page = ctx.page(edit.page_number)
    rect = _validate_edit_for_page(page, edit)
    style = apply_overlay_edit(page, rect, edit)
    ctx.mark_edited(page)
    return {
        "page": edit.page_number,
        "rect": [round(value, 2) for value in edit.rect],
        "text": edit.text,
        "old_text": edit.old_text,
        "mode": edit.mode,
        "font_used": style.description,
        "font_size": style.font_size,
        "text_color": style.text_color,
        "text_scale": round(style.scale, 3),
    }


def _op_text(ctx: _Context, op: Mapping[str, Any], *, mode: str | None = None) -> dict[str, Any]:
    payload = {
        **_style(op, ctx.defaults),
        "page_number": _require(op, "page"),
        "rect": _require(op, "rect"),
        "text": _require(op, "text"),
        "old_text": op.get("old_text"),
        "mode": mode or op.get("mode") or ctx.defaults.get("mode", "replace"),
    }
    if payload["mode"] == "add" and "bg_color" not in op:
        payload["bg_color"] = "none"
    if payload["mode"] not in EDIT_MODES:
        raise SpecError(f"'mode' must be one of {', '.join(EDIT_MODES)}")
    return {"edit": _text_edit(ctx, OverlayEdit.from_mapping(payload))}


def _op_replace(ctx: _Context, op: Mapping[str, Any]) -> dict[str, Any]:
    find = str(_require(op, "find"))
    new_text = str(_require(op, "text"))
    pages = _page_list(op["pages"]) if "pages" in op else (
        _page_list(op["page"], "page") if "page" in op else None
    )
    matches = search_document(ctx.document, find, pages=pages)
    if not matches:
        if op.get("optional"):
            return {"find": find, "count": 0, "edits": []}
        where = f" on page(s) {pages}" if pages else ""
        raise SpecNotFound(f"text not found{where}: {find!r}")
    if len(matches) > 1 and not op.get("all"):
        locations = ", ".join(f"page {m['page']} at {m['rect']}" for m in matches[:10])
        raise SpecError(
            f"{find!r} occurs {len(matches)} times ({locations}); set \"all\": true or "
            "limit it with \"pages\""
        )
    defaults = {"font": "auto", "bg_color": "none", **ctx.defaults}
    style = _style(op, defaults)
    edits = [
        _text_edit(
            ctx,
            OverlayEdit.from_mapping(
                {**style, "page_number": match["page"], "rect": match["rect"],
                 "text": new_text, "old_text": find, "mode": op.get("mode", "replace")}
            ),
        )
        for match in matches
    ]
    return {"find": find, "count": len(edits), "edits": edits}


def _op_image(ctx: _Context, op: Mapping[str, Any]) -> dict[str, Any]:
    page = ctx.page(_require(op, "page"))
    rect_value = _require(op, "rect")
    if not isinstance(rect_value, list) or len(rect_value) != 4:
        raise SpecError("'rect' must be [x0, y0, x1, y1]")
    visible = pymupdf.Rect(rect_value)
    if visible.is_empty or not page.rect.contains(visible):
        raise SpecError(f"'rect' {rect_value} is empty or outside the page {_rect_list(page.rect)}")
    path = Path(str(_require(op, "file"))).expanduser()
    if not path.is_absolute():
        path = ctx.base_dir / path
    if path.suffix.lower() not in IMAGE_SUFFIXES:
        raise SpecError(f"unsupported image type {path.suffix!r}; use one of {IMAGE_SUFFIXES}")
    if not path.is_file():
        raise FileNotFoundError(f"Image file not found: {path}")
    keep_aspect = bool(op.get("keep_aspect", True))
    xref = page.insert_image(
        to_page_space(page, visible),
        filename=str(path),
        keep_proportion=keep_aspect,
        rotate=page.rotation,  # upright on rotated pages
        overlay=True,
    )
    placed = [_rect_list(to_visible_space(page, r)) for r in page.get_image_rects(xref)]
    ctx.mark_edited(page)
    return {"page": op["page"], "file": str(path), "rect": placed[-1] if placed else rect_value}


def _op_delete_pages(ctx: _Context, op: Mapping[str, Any]) -> dict[str, Any]:
    pages = sorted(set(_page_list(_require(op, "pages"))))
    for number in pages:
        _check_page_number(ctx.document, number)
    if len(pages) >= ctx.document.page_count:
        raise SpecError("cannot delete every page")
    ctx.document.delete_pages([number - 1 for number in pages])
    return {"deleted": pages, "page_count": ctx.document.page_count}


def _op_reorder_pages(ctx: _Context, op: Mapping[str, Any]) -> dict[str, Any]:
    order = _page_list(_require(op, "order"), "order")
    count = ctx.document.page_count
    if sorted(order) != list(range(1, count + 1)):
        raise SpecError(
            f"'order' must list every page 1..{count} exactly once (use delete_pages to drop "
            "pages)"
        )
    ctx.document.select([number - 1 for number in order])
    return {"order": order}


def _op_rotate_pages(ctx: _Context, op: Mapping[str, Any]) -> dict[str, Any]:
    angle = _require(op, "angle")
    if angle not in (90, 180, 270, -90, -180, -270):
        raise SpecError("'angle' must be 90, 180 or 270 (negative turns counterclockwise)")
    pages = (
        _page_list(op["pages"]) if "pages" in op else list(range(1, ctx.document.page_count + 1))
    )
    rotations = {}
    for number in pages:
        page = ctx.page(number)
        page.set_rotation((page.rotation + angle) % 360)
        rotations[number] = page.rotation
    return {"rotation": rotations}


def _op_insert_blank_page(ctx: _Context, op: Mapping[str, Any]) -> dict[str, Any]:
    after = int(op.get("after", ctx.document.page_count))
    if after < 0 or after > ctx.document.page_count:
        raise SpecError(f"'after' must be between 0 and {ctx.document.page_count}")
    reference = ctx.document.load_page(min(max(after, 1), ctx.document.page_count) - 1)
    width = float(op.get("width", reference.rect.width))
    height = float(op.get("height", reference.rect.height))
    ctx.document.new_page(pno=after, width=width, height=height)
    return {"page": after + 1, "page_count": ctx.document.page_count}


OPERATIONS: dict[str, Callable[[_Context, Mapping[str, Any]], dict[str, Any]]] = {
    "replace": _op_replace,
    "text": _op_text,
    "add_text": lambda ctx, op: _op_text(ctx, op, mode="add"),
    "image": _op_image,
    "delete_pages": _op_delete_pages,
    "reorder_pages": _op_reorder_pages,
    "rotate_pages": _op_rotate_pages,
    "insert_blank_page": _op_insert_blank_page,
}


# --- running ---------------------------------------------------------------------------


def run_spec(
    input_path: str | Path,
    spec: Mapping[str, Any],
    *,
    base_dir: str | Path | None = None,
) -> BatchResult:
    """Run every operation on an in-memory copy and return the result bytes."""

    input_pdf = validate_pdf_path(input_path, must_exist=True)
    defaults = dict(spec.get("defaults") or {})
    unknown = set(defaults) - set(STYLE_FIELDS) - {"mode"}
    if unknown:
        raise SpecError(f"unknown field(s) in 'defaults': {sorted(unknown)}")

    result = BatchResult()
    with pymupdf.open(str(input_pdf)) as document:
        ctx = _Context(
            document=document,
            defaults=defaults,
            base_dir=Path(base_dir).resolve() if base_dir else Path.cwd(),
        )
        for index, op in enumerate(spec["operations"]):
            if not isinstance(op, Mapping):
                raise SpecError(f"operations[{index}]: each operation must be an object")
            name = op.get("op")
            handler = OPERATIONS.get(str(name))
            if handler is None:
                raise SpecError(
                    f"operations[{index}]: unknown op {name!r}; "
                    f"use one of {', '.join(OPERATIONS)}"
                )
            try:
                record = handler(ctx, op)
            except SpecError as exc:
                raise type(exc)(f"operations[{index}] ({name}): {exc}") from None
            except (ValueError, KeyError, TypeError) as exc:
                raise SpecError(f"operations[{index}] ({name}): {exc}") from exc
            result.operations.append({"index": index, "op": name, **record})

        watermark = spec.get("watermark")
        for page in document:
            if page.xref in ctx.edited_page_xrefs:
                result.edited_pages.append(page.number + 1)
                if watermark:
                    _apply_watermark(page, str(watermark))

        try:
            document.subset_fonts()
        except Exception:  # noqa: BLE001 - a bigger file is better than no file
            pass
        result.page_count = document.page_count
        result.pdf_bytes = document.tobytes(garbage=4, deflate=True)
    return result


def apply_spec(
    input_path: str | Path,
    output_path: str | Path,
    spec: Mapping[str, Any],
    *,
    overwrite: bool = False,
    write_audit: bool = True,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run a spec and write the output PDF and one audit log for all operations."""

    input_pdf = validate_pdf_path(input_path, must_exist=True)
    output_pdf = validate_output_path(input_pdf, output_path, overwrite=overwrite)
    result = run_spec(input_pdf, spec, base_dir=base_dir)
    output_pdf.write_bytes(result.pdf_bytes)

    audit_path = None
    if write_audit:
        audit_path = output_pdf.with_name(f"{output_pdf.stem}.audit.json")
        audit_path.write_text(
            json.dumps(
                {
                    "note": AUDIT_NOTE,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "original_file_name": input_pdf.name,
                    "output_file_name": output_pdf.name,
                    "watermark": spec.get("watermark"),
                    "operations": result.operations,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    return {
        "output": str(output_pdf),
        "audit_log": str(audit_path) if audit_path else None,
        "page_count": result.page_count,
        "edited_pages": result.edited_pages,
        "operations": result.operations,
    }
