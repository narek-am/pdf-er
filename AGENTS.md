# Using pdf-er as an AI agent

`pdf-er` edits text in PDFs. Every command is non-interactive, prints one JSON object, and returns a meaningful exit code. Install with `pip install .` in this repository, then call `pdf-er` (or `python -m pdf_er`).

## Rules

- Never edit in place. `pdf-er edit IN OUT` always writes a new file `OUT`; it refuses to overwrite `IN`, and refuses an existing `OUT` unless you pass `--force`.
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
   - Many edits at once: pipe JSON to `--edits-file -` (fields below).
5. **Verify.** `pdf-er find out.pdf "new"` should find the new text and `pdf-er find out.pdf "old"` should exit 3. `pdf-er render out.pdf --page N --out page.png` renders the page if you can view images.

To chain edits, edit the previous output into a new file (`a.pdf -> b.pdf -> c.pdf`), or pass all edits in one run.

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
| `bg_color` | `white` | Name, `#RRGGBB`, or `none` (no box; replace mode only) |
| `mode` | `replace` | `replace` deletes the old text under `rect`; `overlay` only covers it |
| `old_text` | none | Note for the audit log |

Command-line style flags (`--font`, `--bg-color`, ...) set the defaults for every edit in the JSON.

## Tips

- `--replace` is the simplest way to change text and keeps the original look. Prefer it over hand-made rectangles.
- Everything inside an edit's `rect` is removed in replace mode, so keep rectangles tight around the text you mean to replace.
- If `--replace` reports `ambiguous`, the message lists every match's page and rectangle: pick one and use `--page` or a `--rect` edit with that rectangle.
- Any language works in `text` (for example Armenian, Arabic, Chinese). The output's `font_used` shows which font drew it.
- Errors never leave a partial output file.
