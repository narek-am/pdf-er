# pdf-er

`pdf-er` is a command-line tool for inspecting PDFs and editing their text. It is built to be driven by scripts and AI agents: every command is non-interactive, prints JSON, and uses clear exit codes.

Edits always produce a **new PDF**; the input file is never modified. By default the old text under each edit is removed from the copy (not just covered) and the new text is drawn in its place, in any language or script, optionally matching the original font, size, color and position. An audit log is written next to every edited copy.

If you are an AI agent, read [AGENTS.md](AGENTS.md).

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install .            # or: pip install -e ".[test]" for development
pdf-er --help
```

`python -m pdf_er ...` works the same as `pdf-er ...`.

## Commands

| Command | What it does |
| --- | --- |
| `pdf-er info FILE` | Page count, metadata, each page's size and rotation |
| `pdf-er text FILE [--pages 1,3-4]` | Text lines with rectangles, fonts, sizes and colors |
| `pdf-er find FILE TEXT [--pages ...] [--max N]` | Every match with page, rectangle and style |
| `pdf-er style FILE --page N --rect X0 Y0 X1 Y1` | Style of the text under a rectangle |
| `pdf-er render FILE --page N [--out PNG] [--highlight X0 Y0 X1 Y1]...` | PNG of a page, with optional red outlines |
| `pdf-er edit IN OUT ...` | Write an edited copy (see below) |
| `pdf-er apply IN OUT --spec FILE` | Run many operations (text, images, page changes) from one JSON spec |

Run `pdf-er COMMAND --help` for every option.

### Editing

```bash
# Find text and replace it, matching the original font, size, color and baseline.
pdf-er edit invoice.pdf out.pdf --replace "1,000.00" "1,500.00"

# Several replacements, every occurrence, only on page 2.
pdf-er edit in.pdf out.pdf --replace "Draft" "Final" --replace "v1" "v2" --all --page 2

# Put text in an explicit rectangle.
pdf-er edit in.pdf out.pdf --page 1 --rect 72 700 300 720 --text "Approved" --font serif --bold

# Batch edits as JSON (inline, from a file, or from stdin with -).
pdf-er edit in.pdf out.pdf --edits-file edits.json
echo '[{"page_number": 1, "rect": [72, 60, 200, 80], "text": "Hi"}]' | pdf-er edit in.pdf out.pdf --edits-file -

# Add text on top without removing anything.
pdf-er edit in.pdf out.pdf --mode add --page 1 --rect 72 700 300 720 --text "Approved"

# Check first: report what would happen and render previews, but write no PDF.
pdf-er edit in.pdf out.pdf --replace "Ann" "Anna" --dry-run --preview-dir previews/
```

Edit objects (JSON) take `page_number`, `rect` `[x0, y0, x1, y1]` and `text`, plus optional `font_size`, `font`, `font_file`, `bold`, `italic`, `align`, `text_color`, `bg_color`, `mode` and `old_text`. Command-line style flags act as defaults for every edit.

Other `edit` options: `--watermark [TEXT]` adds a footer to edited pages, `--force` overwrites an existing output (never the input), and `--no-audit` skips the audit file.

`--replace` fails with exit code 3 if the text is not found, and with exit code 2 if it occurs more than once and `--all` is not given. When the new text is longer, it runs into the free space to its right; it is shrunk only when it would otherwise overlap the next word (the output reports `text_scale`).

### Batch specs

`pdf-er apply IN OUT --spec spec.json` (or `--spec -` for stdin, or inline JSON) runs a list of operations on one copy and writes one PDF and one audit log. Nothing is written unless every operation succeeds, and errors name the failing operation.

```json
{
  "operations": [
    {"op": "replace", "find": "1,000.00", "text": "1,500.00"},
    {"op": "add_text", "page": 1, "rect": [72, 700, 300, 720], "text": "Approved"},
    {"op": "image", "page": 1, "rect": [400, 690, 520, 740], "file": "signature.png"},
    {"op": "delete_pages", "pages": [4]},
    {"op": "reorder_pages", "order": [2, 1, 3]},
    {"op": "rotate_pages", "pages": [3], "angle": 90},
    {"op": "insert_blank_page", "after": 3}
  ],
  "watermark": "Edited copy"
}
```

Operations: `replace`, `text`, `add_text`, `image` (PNG with transparency, JPEG and more; drawn upright on rotated pages), `delete_pages`, `reorder_pages`, `rotate_pages`, `insert_blank_page`. Page numbers refer to the document at each step. `--dry-run`, `--preview-dir`, `--force`, `--watermark` and `--no-audit` work as for `edit`. [AGENTS.md](AGENTS.md) lists every field.

### Output and exit codes

Success prints `{"ok": true, ...}` to stdout. Failure prints `{"ok": false, "error": {"type": ..., "message": ...}}` to stderr.

| Exit code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Unexpected error (damaged PDF, bug) |
| 2 | Invalid arguments or input: bad page, rectangle, color, font, path, JSON, ambiguous `--replace`, output exists |
| 3 | Nothing found: `find`, `style` or `--replace` matched no text |

### Coordinates

PDF points (1/72 inch), origin at the **top-left corner of the page as displayed**, rectangles as `[x0, y0, x1, y1]`. Rotated and cropped pages are handled: coordinates always match what `render` shows. Rectangles from `find` and `text` can be passed straight to an edit.

## Modes

| Mode | What happens under the rectangle | Old text extractable? |
| --- | --- | --- |
| `replace` (default) | Text is permanently removed from the copy; images and vector graphics are kept | No |
| `overlay` | Text is only covered by a filled box | **Yes**: it can still be copied, searched, or extracted |
| `add` | Nothing is removed; the new text is drawn on top (no box unless `bg_color` is set) | Yes (nothing is removed) |

Use `replace` for redaction.

## Languages and fonts

Text is laid out with MuPDF's HTML engine, which shapes complex scripts, handles right-to-left text, and falls back per character to bundled fonts that contain the needed glyphs (Armenian, Arabic, Hebrew, Cyrillic, Greek, CJK and more). No extra font installation is needed.

| Option | Values | What it does |
| --- | --- | --- |
| `--font` / `font` | `sans-serif`, `serif`, `monospace`, `auto` | Generic family, or `auto` (below). Default: `auto` for `--replace`, `sans-serif` otherwise |
| `--font-file` / `font_file` | path to `.ttf`, `.otf`, `.ttc` | Draw with this font; characters it lacks fall back to `font` |
| `--bold`, `--italic` / `bold`, `italic` | flags / `true`/`false` | Weight and slant for generic fonts |

**`auto`** reads the text under the rectangle and copies its size, color, weight and slant, and places the new text on the same baseline and starting point. For the typeface it tries, in order:

1. the font embedded in the PDF, if it is a full font that has every character needed (subset fonts usually are not);
2. an installed font with the same name, from the system font folders plus any folders in the `PDF_ER_FONT_DIRS` environment variable (separated like `PATH`);
3. a built-in metric-compatible font for the standard PDF fonts (Times, Helvetica, Courier, and Arial and Times New Roman);
4. the closest generic family.

The output and audit log record which font was used in `font_used`. Fonts added for new text are subset before saving.

## Backgrounds

`bg_color` accepts a named color, `#RRGGBB`, or `none`. With `none` (replace and add modes) no box is drawn: the old text is removed and whatever is behind it stays visible. This is the default for `--replace`.

## Python API

Everything the CLI does is available from `pdf_er.core`: `describe_document`, `extract_page_text`, `search_text`, `text_style_at`, `render_pdf_page`, `edit_pdf`, `dry_run_edits` and `OverlayEdit`. Batch specs are in `pdf_er.batch`: `load_spec`, `run_spec` (in memory) and `apply_spec` (writes the PDF and audit log).

## Safety notes

- Use this only for legitimate corrections, annotations, redactions, translations and drafts.
- The original PDF is never changed, and the output can never be the input file.
- `overlay` mode does not remove anything. Do not use it for redaction.
- `auto` font matching makes edits look like the original text. Keep the audit log with the edited copy, and use `--watermark` for anything you share.
- PyMuPDF 2.0 to 2.2 move the words that follow removed text, so the dependency is pinned to `PyMuPDF<2.0`, and `pdf-er` refuses to save if it detects text moving.

## Tests

```bash
pip install -e ".[test]"
pytest
ruff check .
```

GitHub Actions runs both on every push to `main` and on every pull request.
