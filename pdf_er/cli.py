"""CLI for safe visual PDF overlay edits."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from pdf_overlay_core import (
    FONT_CHOICES,
    OverlayEdit,
    edit_pdf,
    load_edits_from_json,
    render_pdf_page,
    render_preview_with_edits,
    save_audit_log,
)


def _build_parser() -> argparse.ArgumentParser:
    description = (
        "Create a new PDF copy with visual overlay edits.\n"
        "By default the text under each rectangle is removed from the copy and\n"
        "replacement text is drawn in its place. Any language or script is\n"
        "supported. The original PDF is never modified."
    )
    parser = argparse.ArgumentParser(
        description=description,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("input_pdf", help="Path to the original input PDF.")
    parser.add_argument("output_pdf", help="Path for the new edited PDF copy.")

    parser.add_argument("--page", type=int, help="1-based page number for a single edit.")
    parser.add_argument(
        "--rect",
        nargs=4,
        type=float,
        metavar=("X1", "Y1", "X2", "Y2"),
        help="Rectangle coordinates in PDF points for a single edit.",
    )
    parser.add_argument("--text", help="Replacement text for a single edit.")
    parser.add_argument(
        "--font-size",
        type=float,
        default=9.0,
        help="Font size for the single edit. Default: 9.",
    )
    parser.add_argument(
        "--align",
        choices=("left", "center", "right"),
        default="left",
        help="Text alignment for the single edit. Default: left.",
    )
    parser.add_argument(
        "--text-color",
        default="black",
        help="Text color for the single edit. Named colors and #RRGGBB supported.",
    )
    parser.add_argument(
        "--bg-color",
        default="white",
        help="Background color for the single edit. Named colors and #RRGGBB supported.",
    )
    parser.add_argument(
        "--mode",
        choices=("replace", "overlay"),
        default="replace",
        help=(
            "replace (default): remove the text under each rectangle from the copy,\n"
            "then draw the new text. overlay: only cover it; the old text stays\n"
            "extractable. Applies to every edit that does not set its own mode."
        ),
    )
    parser.add_argument(
        "--font",
        choices=FONT_CHOICES,
        default="sans-serif",
        help=(
            "Font family. 'auto' copies the font, size, color and weight of the\n"
            "text under the rectangle (reusing the PDF's embedded font when it has\n"
            "every needed character). Applies to every edit that does not set its own."
        ),
    )
    parser.add_argument(
        "--font-file",
        help=(
            "Path to a .ttf/.otf/.ttc font to draw the text with. Characters it lacks\n"
            "fall back to --font. Applies to every edit that does not set its own."
        ),
    )
    parser.add_argument("--bold", action="store_true", help="Draw replacement text in bold.")
    parser.add_argument("--italic", action="store_true", help="Draw replacement text in italic.")
    parser.add_argument(
        "--old-text",
        help="Optional visible text note for the audit log. This is user-provided metadata.",
    )

    parser.add_argument(
        "--edit",
        action="append",
        nargs="+",
        metavar="FIELD",
        help=(
            "Repeatable grouped edit.\n"
            "Order: PAGE X1 Y1 X2 Y2 TEXT FONT_SIZE ALIGN BG_COLOR TEXT_COLOR [OLD_TEXT]\n"
            'Example: --edit 1 420 310 500 325 "US$ 1,500.00" 9 right white black'
        ),
    )
    parser.add_argument(
        "--edits-file",
        help="Optional JSON file containing a list of edit objects.",
    )
    parser.add_argument(
        "--watermark",
        nargs="?",
        const="Edited copy",
        help='Optional footer text for edited pages. Default when present: "Edited copy".',
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Render original and edited preview PNGs before export, then render final previews after export.",
    )
    parser.add_argument(
        "--preview-only",
        action="store_true",
        help="Render preview PNGs and skip final PDF export.",
    )
    parser.add_argument(
        "--preview-dir",
        help="Optional directory for preview images. Default: <output_stem>_previews",
    )
    return parser


def _parse_grouped_edit(tokens: Sequence[str]) -> OverlayEdit:
    if len(tokens) not in (10, 11):
        raise ValueError(
            "--edit expects 10 or 11 values: PAGE X1 Y1 X2 Y2 TEXT FONT_SIZE "
            "ALIGN BG_COLOR TEXT_COLOR [OLD_TEXT]"
        )

    page_number = int(tokens[0])
    rect = tuple(float(value) for value in tokens[1:5])
    text = tokens[5]
    font_size = float(tokens[6])
    align = tokens[7].lower()
    bg_color = tokens[8]
    text_color = tokens[9]
    old_text = tokens[10] if len(tokens) == 11 else None

    return OverlayEdit(
        page_number=page_number,
        rect=rect,  # type: ignore[arg-type]
        text=text,
        font_size=font_size,
        align=align,  # type: ignore[arg-type]
        bg_color=bg_color,
        text_color=text_color,
        old_text=old_text,
    )


def _style_defaults(args: argparse.Namespace) -> dict[str, object]:
    """Edit fields set by flags that also apply to --edit and --edits-file edits."""

    return {
        "mode": args.mode,
        "font": args.font,
        "font_file": args.font_file,
        "bold": args.bold,
        "italic": args.italic,
    }


def _collect_edits(args: argparse.Namespace, parser: argparse.ArgumentParser) -> list[OverlayEdit]:
    edits: list[OverlayEdit] = []

    single_edit_fields = [args.page is not None, args.rect is not None, args.text is not None]
    if any(single_edit_fields):
        if not all(single_edit_fields):
            parser.error("Single-edit mode requires --page, --rect, and --text together.")
        edits.append(
            OverlayEdit(
                page_number=args.page,
                rect=tuple(args.rect),
                text=args.text,
                font_size=args.font_size,
                align=args.align,
                bg_color=args.bg_color,
                text_color=args.text_color,
                old_text=args.old_text,
                **_style_defaults(args),
            )
        )

    if args.edit:
        for grouped_tokens in args.edit:
            edit = _parse_grouped_edit(grouped_tokens)
            for field, value in _style_defaults(args).items():
                setattr(edit, field, value)
            edits.append(edit)

    if args.edits_file:
        # JSON edits may set their own mode and font fields; flags are the defaults.
        edits.extend(load_edits_from_json(args.edits_file, defaults=_style_defaults(args)))

    if not edits:
        parser.error("Provide at least one edit using single-edit flags, --edit, or --edits-file.")

    return edits


def _default_preview_dir(output_pdf: str) -> Path:
    output_path = Path(output_pdf).expanduser().resolve()
    return output_path.with_name(f"{output_path.stem}_previews")


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()

    if args.preview_only and not args.preview:
        args.preview = True

    try:
        edits = _collect_edits(args, parser)
        preview_dir = (
            Path(args.preview_dir).expanduser().resolve()
            if args.preview_dir
            else _default_preview_dir(args.output_pdf)
        )

        if args.preview:
            preview_sets = render_preview_with_edits(
                input_path=args.input_pdf,
                edits=edits,
                preview_dir=preview_dir,
                watermark_text=args.watermark,
            )
            print("Preview images written:")
            for preview in preview_sets:
                print(f"  Page {preview.page_number} original: {preview.original_preview_path}")
                print(f"  Page {preview.page_number} edited:   {preview.edited_preview_path}")

        if args.preview_only:
            print("Preview-only mode enabled. No PDF was exported.")
            return 0

        audit_entries = edit_pdf(
            input_path=args.input_pdf,
            output_path=args.output_pdf,
            edits=edits,
            watermark_text=args.watermark,
        )
        audit_path = save_audit_log(args.output_pdf, args.input_pdf, audit_entries)

        print(f"Edited PDF saved to: {Path(args.output_pdf).expanduser().resolve()}")
        print(f"Audit log saved to:  {audit_path}")

        if args.preview:
            final_preview_dir = preview_dir
            for page_number in sorted({edit.page_number for edit in edits}):
                final_preview_path = final_preview_dir / f"page_{page_number}_final.png"
                render_pdf_page(args.output_pdf, page_number, final_preview_path)
                print(f"  Page {page_number} final:    {final_preview_path}")

        return 0
    except Exception as exc:  # pragma: no cover - CLI boundary
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
