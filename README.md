# PDF Overlay Editor

This project provides a Python CLI and an optional Streamlit UI for legitimate PDF correction, annotation, redaction, and draft editing.

The tool:

- creates a new edited PDF copy (the original is never changed)
- removes the text under each selected rectangle from the copy (`replace` mode, the default), or only covers it (`overlay` mode)
- draws replacement text in any language or script: Latin, Armenian, Cyrillic, Greek, Arabic and Hebrew (right-to-left), Chinese/Japanese/Korean, and more
- wraps multi-line text and shrinks the font automatically when the text does not fit
- can add an optional `Edited copy` footer watermark
- writes an audit JSON next to the edited PDF

## Edit modes

| Mode | What happens under the rectangle | Old text extractable? |
| --- | --- | --- |
| `replace` (default) | Text is permanently removed from the copy; images and vector graphics are kept | No |
| `overlay` | Text is only covered by a filled box | **Yes**: it can still be copied, searched, or extracted |

Use `replace` for redaction. Set the mode with `--mode` on the CLI, a `"mode"` field per edit in JSON, or the Mode selector in the UI.

## Languages and fonts

Text is laid out with MuPDF's HTML engine, which shapes complex scripts, handles right-to-left text, and falls back per character to bundled Noto/Droid fonts that contain the needed glyphs. No extra font installation is needed.

Known limitation: the Armenian ligature `ու` renders correctly but extracts as the wrong character when text is copied from the output. Choosing a custom font file (planned) avoids this.

## Safety Notes

- Use this only for legitimate corrections, annotations, redactions, and draft documents.
- The original PDF is preserved unchanged.
- `overlay` mode does not remove anything. Do not use it for redaction.
- The CLI refuses to write the output PDF over the input PDF.
- The audit log records user-supplied `old_text` only if you provide it.

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## CLI Usage

Single-edit mode:

```bash
python pdf_overlay_editor.py input.pdf output.pdf \
  --page 1 \
  --rect 420 310 500 325 \
  --text "US$ 1,500.00" \
  --font-size 9 \
  --align right \
  --bg-color white \
  --text-color black \
  --preview
```

Repeatable grouped edits:

```bash
python pdf_overlay_editor.py input.pdf output.pdf \
  --edit 1 420 310 500 325 "US$ 1,500.00" 9 right white black \
  --edit 2 100 120 240 145 "Reviewed draft" 11 left yellow blue \
  --watermark "Edited copy" \
  --preview
```

Preview without exporting:

```bash
python pdf_overlay_editor.py input.pdf output.pdf \
  --page 1 \
  --rect 420 310 500 325 \
  --text "US$ 1,500.00" \
  --preview-only
```

JSON-driven batch edits:

```bash
python pdf_overlay_editor.py input.pdf output.pdf \
  --edits-file edits.json \
  --watermark \
  --preview
```

Example `edits.json`:

```json
[
  {
    "page_number": 1,
    "rect": [420, 310, 500, 325],
    "text": "US$ 1,500.00",
    "font_size": 9,
    "align": "right",
    "bg_color": "white",
    "text_color": "black",
    "old_text": "US$ 1,000.00",
    "mode": "replace"
  }
]
```

### CLI Outputs

- Edited PDF: `output.pdf`
- Audit log: `output.audit.json`
- Preview PNGs when `--preview` is enabled:
  - `page_<n>_original.png`
  - `page_<n>_edited.png`
  - `page_<n>_final.png`

## Streamlit UI

Run:

```bash
streamlit run streamlit_app.py
```

Features:

- upload a PDF
- choose a page and inspect a PNG preview
- manually enter page coordinates and styling
- optionally auto-locate a rectangle from the old visible text on the selected page
- add multiple pending edits
- test render previews before export
- export an edited PDF copy
- inspect the audit log before download

## Coordinate Notes

- Coordinates use the PDF page coordinate system in points.
- The origin is the top-left corner of the page in PyMuPDF.
- Rectangle format is `x1 y1 x2 y2`.

## Tests

Run:

```bash
pytest
```
