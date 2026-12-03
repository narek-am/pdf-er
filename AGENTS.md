# Using pdf-er as an AI agent

`pdf-er` edits text in PDFs. Every command is non-interactive, prints one JSON object, and returns a meaningful exit code. Install with `pip install .` in this repository, then call `pdf-er` (or `python -m pdf_er`).

## Rules

- Never edit in place. `pdf-er edit IN OUT` and `pdf-er apply IN OUT` always write a new file `OUT`; it refuses to overwrite `IN`, and refuses an existing `OUT` unless you pass `--force`.
- Parse stdout as JSON on exit code 0 (and 3). On any other exit code, parse stderr: `{"ok": false, "error": {"type", "message"}}`. The `message` says what to change.
- Coordinates are PDF points, origin top-left of the page **as displayed**, rectangles `[x0, y0, x1, y1]`. Take rectangles from `find` or `text` rather than guessing.
- Keep the `OUT.audit.json` file with the edited PDF. Do not pass `--no-audit` unless the user asks.
- Only make edits the user asked for. Do not alter documents to misrepresent facts (amounts, dates, names, signatures) to third parties.

## Exit codes

| Code | Meaning | What to do |
| --- | --- | --- |
| 0 | Success | Use the JSON on stdout |
| 1 | Unexpected error | Report the message to the user |
| 2 | Invalid input | Fix the arguments using `error.message` (types: `usage_error`, `invalid_input`, `invalid_json`, `file_not_found`, `file_exists`, `ambiguous`) |
| 3 | Nothing found | The text is not in the PDF (or not on that page). Check spelling with `text`, or the PDF may be scanned (no text layer) |

## Workflow

1. **Inspect.** `pdf-er info doc.pdf` gives page count, sizes and rotation. `has_text: false` on a page means it is a scanned image: there is no text to find or remove there.
2. **Locate.** `pdf-er find doc.pdf "old text"` returns each match with `page`, `rect` and `style` (font, size, color, bold, italic). Search is case-insensitive and matches within lines. For an overview, `pdf-er text doc.pdf --pages 1` lists every line with its rectangle and style.
3. **Check (optional).** `pdf-er edit doc.pdf out.pdf ... --dry-run --preview-dir prev/` reports exactly what would be done and renders before/after PNGs, without writing a PDF. Look at `text_scale`: below 1.0 means the new text was shrunk to fit.
4. **Edit.**
   - Replace text in place, matching the original style:
     `pdf-er edit doc.pdf out.pdf --replace "old" "new"`
     Add `--all` for every occurrence, or `--page N` / `--pages 1-3` to limit where it looks. Repeat `--replace` for several changes in one run.
   - Add or overwrite text in a rectangle:
     `pdf-er edit doc.pdf out.pdf --page 1 --rect X0 Y0 X1 Y1 --text "new" [--font serif --font-size 11 --bold --align right]`
   - Add text without removing anything (labels, notes, filling blanks):
     `pdf-er edit doc.pdf out.pdf --mode add --page 1 --rect X0 Y0 X1 Y1 --text "Approved"`
   - Many text edits at once: pipe JSON to `--edits-file -` (fields below).
   - Several kinds of change in one run (text, images and signatures, page deletes, reorders, rotations): use `pdf-er apply` with a spec (see "Batch specs").
5. **Verify.** `pdf-er find out.pdf "new"` should find the new text and `pdf-er find out.pdf "old"` should exit 3. `pdf-er render out.pdf --page N --out page.png` renders the page if you can view images.

Prefer one `apply` run over chaining files: it validates everything, writes nothing if any operation fails, and keeps one audit log.

## Batch specs (`pdf-er apply`)

```bash
pdf-er apply doc.pdf out.pdf --spec spec.json       # or --spec - (stdin), or inline JSON
pdf-er apply doc.pdf out.pdf --spec spec.json --dry-run --preview-dir prev/
```

```json
{
  "operations": [
    {"op": "replace", "find": "1,000.00", "text": "1,500.00"},
    {"op": "replace", "find": "Draft", "text": "Final", "all": true},
    {"op": "add_text", "page": 1, "rect": [72, 700, 300, 720], "text": "Approved", "bold": true},
    {"op": "image", "page": 1, "rect": [400, 690, 520, 740], "file": "signature.png"},
    {"op": "delete_pages", "pages": [4, 5]},
    {"op": "reorder_pages", "order": [2, 1, 3]},
    {"op": "rotate_pages", "pages": [3], "angle": 90}
  ],
  "defaults": {"font": "serif", "font_size": 11},
  "watermark": "Edited copy"
}
```

- Operations run **in order** on one copy. Page numbers always mean the document **at that step**: after `delete_pages` or `reorder_pages`, later operations use the new numbering. Put text and image operations first if you want to use the original numbers.
- If any operation fails, nothing is written. The error message starts with `operations[i] (op)` so you know which one to fix. A `replace` that finds nothing exits 3 (`not_found`); everything else exits 2.
- The JSON report lists one record per operation (`index`, `op`, and what it did: rectangles, `font_used`, `text_scale`, new page count), plus `edited_pages` in final numbering.
- `--watermark` overrides the spec's `watermark`. The footer goes on every page an operation drew on.
- Relative image paths resolve from the spec file's folder (the current folder for stdin or inline JSON).

| `op` | Fields | Notes |
| --- | --- | --- |
| `replace` | `find`, `text`; optional `all`, `page` or `pages`, `optional`, `mode`, style fields | Like `edit --replace`: font `auto` and no background unless given. Fails if `find` is missing (unless `"optional": true`) or occurs more than once without `all` |
| `text` | `page`, `rect`, `text`; optional `mode`, `old_text`, style fields | Rectangle edit, same as an edit object below (`mode` defaults to `replace`) |
| `add_text` | `page`, `rect`, `text`; optional style fields | Draws text on top; removes nothing; no background unless `bg_color` is set |
| `image` | `page`, `rect`, `file`; optional `keep_aspect` (default `true`) | PNG (transparency kept, good for signatures), JPEG, GIF, BMP, TIFF, WebP. Fitted inside `rect` and drawn upright on rotated pages. The report gives the rectangle actually used |
| `delete_pages` | `pages` (number or list) | Cannot delete every page |
| `reorder_pages` | `order`: every page number exactly once | `[3, 1, 2]` moves page 3 to the front |
| `rotate_pages` | `angle` (90, 180, 270, negative for counterclockwise); optional `pages` (default: all) | Adds to the current rotation. Later rectangles use the rotated view |
| `insert_blank_page` | optional `after` (0 = at the start; default: at the end), `width`, `height` | Size defaults to the neighboring page |

Style fields are the ones from the edit table below: `font`, `font_file`, `font_size`, `bold`, `italic`, `align`, `text_color`, `bg_color`. `defaults` sets them (and `mode`) for every text operation; a field on an operation wins.

## Edit JSON

A list of objects, or `{"edits": [...]}`:

```json
[
  {
    "page_number": 1,
    "rect": [150.3, 59.8, 213.6, 75.1],
    "text": "1,500.00",
    "font": "auto",
    "bg_color": "none"
  },
  {
    "page_number": 2,
    "rect": [72, 700, 320, 740],
    "text": "Reviewed\nOK",
    "font": "serif",
    "font_size": 11,
    "bold": true,
    "align": "left",
    "text_color": "#1a3399",
    "bg_color": "white"
  }
]
```

| Field | Default | Notes |
| --- | --- | --- |
| `page_number`, `rect`, `text` | required | `text` may contain `\n` for line breaks |
| `font` | `sans-serif` | `sans-serif`, `serif`, `monospace`, or `auto` (copy the style of the text under `rect`) |
| `font_file` | none | Path to a TTF/OTF/TTC; overrides `font` for the characters it has |
| `font_size` | 12 | Ignored with `auto` when text is found |
| `bold`, `italic` | false | Ignored with `auto` when text is found |
| `align` | `left` | `left`, `center`, `right` |
| `text_color` | `black` | Name or `#RRGGBB`; ignored with `auto` when text is found |
| `bg_color` | `white` (`none` in add mode) | Name, `#RRGGBB`, or `none` (no box; not allowed in overlay mode) |
| `mode` | `replace` | `replace` deletes the old text under `rect`; `overlay` only covers it; `add` removes nothing and just draws the new text |
| `old_text` | none | Note for the audit log |

Command-line style flags (`--font`, `--bg-color`, ...) set the defaults for every edit in the JSON.

## Tips

- `--replace` is the simplest way to change text and keeps the original look. Prefer it over hand-made rectangles.
- Everything inside an edit's `rect` is removed in replace mode, so keep rectangles tight around the text you mean to replace.
- If `--replace` reports `ambiguous`, the message lists every match's page and rectangle: pick one and use `--page` or a `--rect` edit with that rectangle.
- Any language works in `text` (for example Armenian, Arabic, Chinese). The output's `font_used` shows which font drew it.
- Errors never leave a partial output file.
- For a signature, use a PNG with a transparent background so the page shows through around the strokes, and keep `keep_aspect` on so it is not stretched.
