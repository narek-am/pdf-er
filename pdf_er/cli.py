"""Command-line interface for pdf-er, designed to be driven by scripts and AI agents.

Every command prints one JSON object to stdout on success and one JSON object to
stderr on failure, never prompts, and uses these exit codes:

    0  success
    1  unexpected error
    2  invalid arguments or input (bad page, rectangle, color, font, path, ...)
    3  nothing found (find/style/edit --replace matched no text)

Coordinates are PDF points in the page's visible orientation: origin at the
top-left corner of the page as displayed, rectangles as [x0, y0, x1, y1].
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, NoReturn, Sequence

import pymupdf

from pdf_er import __version__
from pdf_er.batch import OPERATIONS, SpecNotFound, apply_spec, load_spec, run_spec
from pdf_er.core import (
    AUDIT_NOTE,
    EDIT_MODES,
    FONT_CHOICES,
    AuditEntry,
    OverlayEdit,
    describe_document,
    dry_run_edits,
    edit_pdf,
    extract_page_text,
    load_edits_from_json,
    render_pdf_page,
    save_audit_log,
    search_text,
    text_style_at,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INVALID = 2
EXIT_NOT_FOUND = 3


class CliError(Exception):
    """An error with a specific exit code and a machine-readable type."""

    def __init__(self, message: str, *, code: int = EXIT_INVALID, kind: str = "invalid_input"):
        super().__init__(message)
        self.code = code
        self.kind = kind


class JsonArgumentParser(argparse.ArgumentParser):
    """argparse that reports usage errors as JSON on stderr (exit code 2)."""

    def error(self, message: str) -> NoReturn:
        _emit_error("usage_error", f"{message} (run '{self.prog} --help')")
        raise SystemExit(EXIT_INVALID)


def _emit(payload: dict[str, Any]) -> None:
    json.dump({"ok": True, **payload}, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def _emit_error(kind: str, message: str) -> None:
    json.dump(
        {"ok": False, "error": {"type": kind, "message": message}},
        sys.stderr,
        ensure_ascii=False,
        indent=2,
    )
    sys.stderr.write("\n")


# --- argument helpers --------------------------------------------------------


def _rect_arg(parser: argparse.ArgumentParser, *flags: str, **kwargs: Any) -> None:
    parser.add_argument(
        *flags, nargs=4, type=float, metavar=("X0", "Y0", "X1", "Y1"), **kwargs
    )


def _add_style_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group(
        "text style (defaults for every edit; JSON edits can override per edit)"
    )
    group.add_argument(
        "--font",
        choices=FONT_CHOICES,
        help=(
            "Font family. 'auto' copies font, size, color, weight and baseline from the "
            "text being replaced. Default: auto for --replace, sans-serif otherwise."
        ),
    )
    group.add_argument("--font-file", help="TTF/OTF/TTC font file to draw the text with.")
    group.add_argument("--font-size", type=float, help="Font size in points. Default: 12.")
    group.add_argument("--bold", action="store_true", help="Bold text (generic fonts).")
    group.add_argument("--italic", action="store_true", help="Italic text (generic fonts).")
    group.add_argument(
        "--align", choices=("left", "center", "right"), help="Text alignment. Default: left."
    )
    group.add_argument(
        "--text-color", help="Text color: name or #RRGGBB. Default: black (auto: original)."
    )
    group.add_argument(
        "--bg-color",
        help=(
            "Fill behind the new text: name, #RRGGBB or 'none'. "
            "Default: none for --replace and --mode add, white otherwise."
        ),
    )
    group.add_argument(
        "--mode",
        choices=EDIT_MODES,
        help=(
            "replace (default): delete the old text under the rectangle. "
            "overlay: only cover it (old text stays extractable). "
            "add: remove nothing, just draw the new text (no box by default)."
        ),
    )


def _style_defaults(args: argparse.Namespace, *, for_replace: bool) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "font": args.font or ("auto" if for_replace else "sans-serif"),
        "font_file": args.font_file,
        "font_size": args.font_size if args.font_size is not None else 12.0,
        "bold": args.bold,
        "italic": args.italic,
        "align": args.align or "left",
        "text_color": args.text_color or "black",
        "mode": args.mode or "replace",
    }
    # Left out unless given, so each edit's mode picks its own default
    # (white box for replace/overlay, none for add).
    if args.bg_color or for_replace:
        defaults["bg_color"] = args.bg_color or "none"
    return defaults


def _pages_arg(value: str) -> list[int]:
    """Parse '1', '1,3' or '2-4' into page numbers."""

    pages: list[int] = []
    try:
        for part in value.split(","):
            if "-" in part:
                start, end = (int(piece) for piece in part.split("-", 1))
                pages.extend(range(start, end + 1))
            else:
                pages.append(int(part))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid page list: {value!r}") from exc
    if not pages or min(pages) < 1:
        raise argparse.ArgumentTypeError("page numbers start at 1")
    return pages


# --- commands -------------------------------------------------------------------


def cmd_info(args: argparse.Namespace) -> int:
    _emit(describe_document(args.pdf))
    return EXIT_OK


def cmd_text(args: argparse.Namespace) -> int:
    info = describe_document(args.pdf)
    pages = args.pages or list(range(1, info["page_count"] + 1))
    _emit({"file": info["file"], "pages": [extract_page_text(args.pdf, page) for page in pages]})
    return EXIT_OK


def cmd_find(args: argparse.Namespace) -> int:
    matches = search_text(args.pdf, args.text, pages=args.pages, max_results=args.max)
    _emit({"query": args.text, "count": len(matches), "matches": matches})
    return EXIT_OK if matches else EXIT_NOT_FOUND


def cmd_style(args: argparse.Namespace) -> int:
    style = text_style_at(args.pdf, args.page, args.rect)
    _emit({"page": args.page, "rect": args.rect, "style": style})
    return EXIT_OK if style else EXIT_NOT_FOUND


def cmd_render(args: argparse.Namespace) -> int:
    output = Path(args.out) if args.out else Path(args.pdf).with_name(
        f"{Path(args.pdf).stem}_page{args.page}.png"
    )
    image = render_pdf_page(
        args.pdf, args.page, output, zoom=args.zoom, highlights=args.highlight or ()
    )
    _emit({"page": args.page, "image": str(image), "zoom": args.zoom})
    return EXIT_OK


def _collect_edits(args: argparse.Namespace) -> list[OverlayEdit]:
    rect_defaults = _style_defaults(args, for_replace=False)
    edits: list[OverlayEdit] = []

    if args.rect is not None or args.text is not None:
        if args.page is None or args.rect is None or args.text is None:
            raise CliError("A rectangle edit needs --page, --rect and --text together.")
        edits.append(
            OverlayEdit.from_mapping(
                {"page_number": args.page, "rect": args.rect, "text": args.text,
                 "old_text": args.old_text},
                defaults=rect_defaults,
            )
        )

    for old, new in args.replace or []:
        edits.extend(_replacement_edits(args, old, new))

    if args.edits_json:
        edits.extend(_edits_from_payload(json.loads(args.edits_json), rect_defaults))
    if args.edits_file == "-":
        edits.extend(_edits_from_payload(json.load(sys.stdin), rect_defaults))
    elif args.edits_file:
        edits.extend(load_edits_from_json(args.edits_file, defaults=rect_defaults))

    if not edits:
        raise CliError(
            "No edits given. Use --replace OLD NEW, --page/--rect/--text, --edits or "
            "--edits-file."
        )
    return edits


def _edits_from_payload(payload: Any, defaults: dict[str, Any]) -> list[OverlayEdit]:
    if isinstance(payload, dict):
        payload = payload.get("edits", [payload])
    if not isinstance(payload, list):
        raise CliError("Edits JSON must be an object, a list, or {\"edits\": [...]}.")
    return [OverlayEdit.from_mapping(item, defaults=defaults) for item in payload]


def _replacement_edits(args: argparse.Namespace, old: str, new: str) -> list[OverlayEdit]:
    pages = [args.page] if args.page is not None else args.pages
    matches = search_text(args.input, old, pages=pages)
    if not matches:
        where = f" on page(s) {pages}" if pages else ""
        raise CliError(f"Text not found{where}: {old!r}", code=EXIT_NOT_FOUND, kind="not_found")
    if len(matches) > 1 and not args.all:
        locations = ", ".join(f"page {m['page']} at {m['rect']}" for m in matches[:10])
        raise CliError(
            f"{old!r} occurs {len(matches)} times ({locations}). Pass --all to replace every "
            "occurrence, or narrow it down with --page or a --rect edit.",
            kind="ambiguous",
        )
    defaults = _style_defaults(args, for_replace=True)
    return [
        OverlayEdit.from_mapping(
            {"page_number": match["page"], "rect": match["rect"], "text": new, "old_text": old},
            defaults=defaults,
        )
        for match in matches
    ]


def cmd_edit(args: argparse.Namespace) -> int:
    edits = _collect_edits(args)

    if args.dry_run:
        audit, previews = dry_run_edits(
            args.input, edits, args.watermark, preview_dir=args.preview_dir
        )
        _emit(
            {
                "dry_run": True,
                "input": str(Path(args.input).resolve()),
                "edits": [_audit_record(entry) for entry in audit],
                "previews": [_preview_record(preview) for preview in previews],
            }
        )
        return EXIT_OK

    audit = edit_pdf(args.input, args.output, edits, args.watermark, overwrite=args.force)
    output = Path(args.output).expanduser().resolve()
    audit_path = None if args.no_audit else save_audit_log(output, args.input, audit)

    previews = []
    if args.preview_dir:
        preview_root = Path(args.preview_dir).expanduser().resolve()
        for page_number in sorted({edit.page_number for edit in edits}):
            image = preview_root / f"page_{page_number}_edited.png"
            render_pdf_page(output, page_number, image)
            previews.append({"page": page_number, "edited": str(image)})

    _emit(
        {
            "dry_run": False,
            "input": str(Path(args.input).resolve()),
            "output": str(output),
            "audit_log": str(audit_path) if audit_path else None,
            "edits": [_audit_record(entry) for entry in audit],
            "previews": previews,
            "note": AUDIT_NOTE,
        }
    )
    return EXIT_OK


def _read_spec(args: argparse.Namespace) -> dict[str, Any]:
    if args.spec == "-":
        spec = load_spec(json.load(sys.stdin))
        base_dir = Path.cwd()
    else:
        spec = load_spec(args.spec)
        is_inline = args.spec.lstrip().startswith(("{", "["))
        base_dir = Path.cwd() if is_inline else Path(args.spec).expanduser().resolve().parent
    if args.watermark:
        spec["watermark"] = args.watermark
    spec["_base_dir"] = base_dir
    return spec


def cmd_apply(args: argparse.Namespace) -> int:
    spec = _read_spec(args)
    base_dir = spec.pop("_base_dir")
    try:
        if args.dry_run:
            result = run_spec(args.input, spec, base_dir=base_dir)
            previews = _render_from_bytes(result.pdf_bytes, result.edited_pages, args.preview_dir)
            _emit(
                {
                    "dry_run": True,
                    "input": str(Path(args.input).resolve()),
                    "page_count": result.page_count,
                    "edited_pages": result.edited_pages,
                    "operations": result.operations,
                    "previews": previews,
                }
            )
            return EXIT_OK
        report = apply_spec(
            args.input, args.output, spec, overwrite=args.force,
            write_audit=not args.no_audit, base_dir=base_dir,
        )
    except SpecNotFound as exc:
        raise CliError(str(exc), code=EXIT_NOT_FOUND, kind="not_found") from exc
    if args.preview_dir:
        report["previews"] = _render_from_bytes(
            Path(report["output"]).read_bytes(), report["edited_pages"], args.preview_dir
        )
    _emit({"dry_run": False, "input": str(Path(args.input).resolve()), **report,
           "note": AUDIT_NOTE})
    return EXIT_OK


def _render_from_bytes(
    pdf_bytes: bytes, pages: Sequence[int], preview_dir: str | None
) -> list[dict[str, Any]]:
    if not preview_dir:
        return []
    root = Path(preview_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    previews = []
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
        for number in pages:
            image = root / f"page_{number}_edited.png"
            document.load_page(number - 1).get_pixmap(
                matrix=pymupdf.Matrix(2, 2), alpha=False
            ).save(str(image))
            previews.append({"page": number, "edited": str(image)})
    return previews


def _audit_record(entry: AuditEntry) -> dict[str, Any]:
    record = entry.to_dict()
    record["coordinates"] = list(record["coordinates"])
    for key in ("original_file_name", "output_file_name", "timestamp"):
        record.pop(key, None)
    return record


def _preview_record(preview: Any) -> dict[str, Any]:
    return {
        "page": preview.page_number,
        "original": str(preview.original_preview_path),
        "edited": str(preview.edited_preview_path),
    }


# --- parser ----------------------------------------------------------------------

EXAMPLES = """\
examples:
  pdf-er info invoice.pdf
  pdf-er find invoice.pdf "1,000.00"
  pdf-er edit invoice.pdf out.pdf --replace "1,000.00" "1,500.00"
  pdf-er edit invoice.pdf out.pdf --page 1 --rect 72 60 200 80 --text "Approved" --bold
  echo '[{"page_number":1,"rect":[72,60,200,80],"text":"Hi"}]' | \\
      pdf-er edit in.pdf out.pdf --edits-file -
  pdf-er apply in.pdf out.pdf --spec spec.json
  pdf-er render out.pdf --page 1 --out page1.png

Output is JSON. Exit codes: 0 ok, 1 unexpected error, 2 invalid input, 3 not found.
Coordinates: PDF points, origin top-left of the page as displayed, [x0, y0, x1, y1].
"""


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        prog="pdf-er",
        description=(
            "Inspect PDFs and edit their text. Edits always go to a new PDF copy: old "
            "text is removed (or covered) and new text drawn in its place, in any "
            "language, optionally matching the original font."
        ),
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"pdf-er {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    def sub(name: str, help_text: str) -> argparse.ArgumentParser:
        return commands.add_parser(
            name, help=help_text.split("\n")[0], description=help_text,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )

    info = sub("info", "Page count, metadata, and each page's size and rotation.")
    info.add_argument("pdf")
    info.set_defaults(func=cmd_info)

    text = sub("text", "Text lines with positions, fonts, sizes and colors.")
    text.add_argument("pdf")
    text.add_argument("--pages", type=_pages_arg, help="Pages like 1 or 1,3 or 2-4. Default: all.")
    text.set_defaults(func=cmd_text)

    find = sub("find", "Find text; print each match's page, rectangle and style.")
    find.add_argument("pdf")
    find.add_argument("text", help="Text to search for (case-insensitive).")
    find.add_argument("--pages", type=_pages_arg, help="Pages like 1 or 1,3 or 2-4. Default: all.")
    find.add_argument("--max", type=int, help="Stop after this many matches.")
    find.set_defaults(func=cmd_find)

    style = sub("style", "Font, size, color and weight of the text under a rectangle.")
    style.add_argument("pdf")
    style.add_argument("--page", type=int, required=True)
    _rect_arg(style, "--rect", required=True)
    style.set_defaults(func=cmd_style)

    render = sub("render", "Render a page to PNG, optionally outlining rectangles in red.")
    render.add_argument("pdf")
    render.add_argument("--page", type=int, default=1)
    render.add_argument("--out", help="PNG path. Default: <pdf stem>_page<N>.png next to the PDF.")
    render.add_argument("--zoom", type=float, default=2.0, help="Scale factor. Default: 2.")
    _rect_arg(render, "--highlight", action="append", help="Rectangle to outline. Repeatable.")
    render.set_defaults(func=cmd_render)

    edit = sub(
        "edit",
        "Write an edited copy of a PDF. The input file is never modified.\n\n"
        "Ways to give edits (they can be combined):\n"
        "  --replace OLD NEW         find OLD and put NEW in its place (font matched)\n"
        "  --page/--rect/--text      one edit at an explicit rectangle\n"
        "  --edits JSON              a JSON list of edit objects\n"
        "  --edits-file PATH|-       the same, from a file or stdin\n\n"
        "Edit object fields: page_number, rect [x0,y0,x1,y1], text, and optional\n"
        "font_size, font, font_file, bold, italic, align, text_color, bg_color,\n"
        "mode, old_text.",
    )
    edit.add_argument("input", help="Original PDF.")
    edit.add_argument("output", help="Path for the edited copy (must differ from the input).")
    targets = edit.add_argument_group("what to change")
    targets.add_argument(
        "--replace", nargs=2, action="append", metavar=("OLD", "NEW"),
        help="Replace visible text OLD with NEW. Repeatable. Fails if OLD is not found, "
        "or occurs more than once without --all.",
    )
    targets.add_argument("--all", action="store_true", help="--replace every occurrence.")
    targets.add_argument("--page", type=int, help="Page for --rect, or to limit --replace.")
    targets.add_argument("--pages", type=_pages_arg, help="Pages to search for --replace.")
    _rect_arg(targets, "--rect", help="Rectangle for a single explicit edit.")
    targets.add_argument("--text", help="New text for --rect. Use \\n for line breaks.")
    targets.add_argument("--old-text", help="Optional note of the old text, for the audit log.")
    targets.add_argument("--edits", dest="edits_json", metavar="JSON", help="Edits as JSON.")
    targets.add_argument("--edits-file", metavar="PATH", help="Edits JSON file, or - for stdin.")
    _add_style_options(edit)
    output = edit.add_argument_group("output")
    output.add_argument(
        "--watermark", nargs="?", const="Edited copy",
        help='Footer on edited pages. Default text when given alone: "Edited copy".',
    )
    output.add_argument("--force", action="store_true", help="Overwrite an existing output file.")
    output.add_argument("--dry-run", action="store_true", help="Check edits; write no PDF.")
    output.add_argument("--preview-dir", help="Also write PNG previews of edited pages here.")
    output.add_argument("--no-audit", action="store_true", help="Skip the .audit.json file.")
    edit.set_defaults(func=cmd_edit)

    apply = sub(
        "apply",
        "Run many operations from one JSON spec and write one edited copy and one audit\n"
        "log. Nothing is written unless every operation succeeds.\n\n"
        'Spec: {"operations": [...], "defaults": {...}, "watermark": "..."} or a bare list.\n'
        f"Operations (\"op\"): {', '.join(OPERATIONS)}.\n"
        "Operations run in order; page numbers refer to the document at that step.\n"
        "See AGENTS.md for every field.",
    )
    apply.add_argument("input", help="Original PDF.")
    apply.add_argument("output", help="Path for the edited copy (must differ from the input).")
    apply.add_argument(
        "--spec", required=True, metavar="PATH|-|JSON",
        help="Spec file, - for stdin, or inline JSON. Relative image paths resolve from the "
        "spec file's folder (current folder for stdin and inline JSON).",
    )
    apply.add_argument(
        "--watermark", nargs="?", const="Edited copy",
        help="Footer on edited pages (overrides the spec's watermark).",
    )
    apply.add_argument("--force", action="store_true", help="Overwrite an existing output file.")
    apply.add_argument("--dry-run", action="store_true", help="Run every operation; write no PDF.")
    apply.add_argument("--preview-dir", help="Write PNG previews of edited pages here.")
    apply.add_argument("--no-audit", action="store_true", help="Skip the .audit.json file.")
    apply.set_defaults(func=cmd_apply)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CliError as exc:
        _emit_error(exc.kind, str(exc))
        return exc.code
    except FileNotFoundError as exc:
        _emit_error("file_not_found", str(exc))
        return EXIT_INVALID
    except FileExistsError as exc:
        _emit_error("file_exists", f"{exc}. Pass --force to overwrite it.")
        return EXIT_INVALID
    except json.JSONDecodeError as exc:
        _emit_error("invalid_json", f"Could not parse edits JSON: {exc}")
        return EXIT_INVALID
    except (ValueError, KeyError, TypeError) as exc:
        message = f"Missing field {exc}" if isinstance(exc, KeyError) else str(exc)
        _emit_error("invalid_input", message)
        return EXIT_INVALID
    except (pymupdf.FileDataError, RuntimeError) as exc:
        _emit_error("pdf_error", str(exc))
        return EXIT_ERROR
    except BrokenPipeError:  # output piped into e.g. `head`
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001 - always answer in JSON
        _emit_error("unexpected_error", f"{type(exc).__name__}: {exc}")
        return EXIT_ERROR


def run() -> NoReturn:
    raise SystemExit(main())


if __name__ == "__main__":
    run()
