# CSB PDF Importer

Importer for the Incident Reference Database. It extracts raw page text and
embedded images from CSB incident-report PDFs into local structured files and can
upload the resulting documents, pages, incident boundaries, and gallery images to
Supabase.

## Setup

Create and activate a Python virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

Four English-language CSB PDF volumes are expected in `input/`. The importer discovers `.pdf` files dynamically and processes them in sorted filename order. The source PDFs are ignored by Git and should not be modified.

## Usage

Process one PDF:

```bash
python src/main.py input/vol1.pdf
```

Process every PDF in `input/`:

```bash
python src/main.py input/
```

If your shell does not provide `python`, use `python3` or activate the virtual environment first.

Run a Supabase upload dry-run for one PDF:

```bash
python src/main.py input/vol1.pdf --upload --dry-run
```

Upload one processed PDF to Supabase:

```bash
python src/main.py input/vol1.pdf --upload
```

Upload every discovered PDF to Supabase:

```bash
python src/main.py input/ --upload
```

During upload, numbered CSB incident/article headings are detected from the page
text. The importer creates one `incidents` row per article with inclusive physical
PDF page boundaries. Incident IDs are deterministic by document and article number,
so rerunning the importer updates the same rows instead of creating duplicates.

Supabase uploads require `.env` or environment variables for `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_PDF_BUCKET`, and `SUPABASE_IMAGE_BUCKET`. The service-role key is only used by this local importer.

## Generated Files

Each PDF gets its own directory under `output/`, based on the PDF filename:

```text
output/<pdf-stem>/document.json
output/<pdf-stem>/pages/page-001.json
output/<pdf-stem>/pages/page-002.json
output/<pdf-stem>/images/page-003-image-01.png
output/<pdf-stem>/raw_images/page-003-image-01.png
output/<pdf-stem>/figures/page-003-figure-01.png
```

`document.json` contains document-level metadata, including a deterministic `document_id`, source filename, title when available, page count, source, and source PDF SHA-256 hash.

Each page JSON contains:

- `document_id`
- `page_number`
- raw extracted `text`
- `images`
- `extraction_errors`

Each image record includes its `document_id`, `page_number`, page-local `image_index`, extracted filename, dimensions, format, xref, and SHA-256 hash.

`images/` is the original Phase 1 raw embedded-image output. `raw_images/` mirrors those same embedded images for the newer two-track layout:

- `raw_images/`: original embedded PDF image objects for debugging and future filtering analysis
- `figures/`: rendered page crops around visible figure regions and captions for the future user-facing gallery

Rendered figure records are also stored on each page JSON. Each figure includes:

- `document_id`
- `page_number`
- `figure_index`
- rendered figure filename
- PDF-page bounding box
- detected caption
- source image references where known
- rendered image dimensions
- SHA-256 hash

Raw image and rendered figure records also include gallery filtering metadata:

- `excluded`
- `exclusion_reason`
- `exclusion_reasons`
- `occurrence_count`
- `page_occurrence_ratio`
- `pixel_area`
- `aspect_ratio`
- placement diagnostics where available

Filtering is metadata-only. Extracted files are not deleted.

Gallery deduplication is also metadata-only. When a raw embedded image is covered by an included rendered figure crop on the same PDF page, the rendered figure is preferred and the raw image is marked with `covered_by_rendered_figure`. Duplicate rendered figures on the same page are checked with a conservative perceptual hash plus bounding-box overlap rule.

Batch and single-PDF runs also create:

```text
output/extraction-report.json
output/extraction-report.md
output/filter-report.md
output/gallery-preview.html
output/supabase-import-report.md
```

`gallery-preview.html` is a local QA gallery showing only records where `excluded = false`.

## Page Numbering

Page numbers are 1-based physical PDF page numbers. PDF physical page 1 is stored as `page_number = 1`. Printed page numbers shown inside the PDF are not used as canonical page numbers.

This keeps future viewer links straightforward:

```text
/viewer/{document_id}?page=34
```

## Structured Table Extraction

Each page is also checked for tables and, when found, stored as structured JSON rather than
flat text. Two extraction methods run per page:

- `pymupdf_vector`: PyMuPDF's native table detector, for tables drawn with real ruled lines or
  aligned text columns. None of the four current CSB volumes have this kind of table.
- `tesseract_ocr`: for tables embedded as a raster image (this is how the "Accidental Release
  Events" summary table on page 4 of every volume is stored in the source PDF -- it has no
  selectable text layer). This path requires the `tesseract-ocr` system package; if it is not
  installed, image-embedded tables are skipped with a single warning per document rather than
  failing the import.

Each detected table is stored per page, in source order, as:

```json
{
  "page_number": 24,
  "table_index": 0,
  "table_type": "generic",
  "extraction_method": "pymupdf_vector",
  "title": null,
  "headers": ["Parameter", "Value"],
  "rows": [["Pressure", "150 psig"], ["Temperature", "320F"]],
  "bbox": [72.1, 190.5, 540.3, 420.7],
  "parsed": null,
  "metadata": {}
}
```

`headers` is `null` when header detection is uncertain rather than guessing. Genuinely empty
cells are `null`, not `""` or `0`. A table is only kept if it passes a light plausibility check
(more than one column, more than one non-empty cell, not almost entirely empty) to avoid
mistaking an ordinary text layout for a table.

### Accidental Release Events

The one table type that recurs across all four volumes -- the "Accidental Release Events"
summary table (Number, Incident Date, Company, City, State, Fatality, Serious Injury,
Substantial Property Damage ($ Million), plus a Total row) -- gets first-class structured
parsing on top of the generic extraction. Recognition requires both a title match *and* a
column-structure match (never title alone), so an unrelated table is not misclassified.

The normalized result is stored in `parsed` alongside the untouched raw `headers`/`rows`:

```json
{
  "rows": [
    {
      "number": 1,
      "incident_date": "2020-04-10",
      "incident_date_raw": "2020-04-10",
      "company": "Valero Meraux Refinery",
      "city": "Meraux",
      "state": "Louisiana",
      "fatality": null,
      "serious_injury": 1,
      "substantial_property_damage_musd": 5.15,
      "raw_row": ["1", "2020-04-10", "Valero Meraux Refinery", "Meraux", "Louisiana", null, "1", "5.15"]
    }
  ],
  "summary": { "fatality": 5, "serious_injury": 17, "substantial_property_damage_musd": 697 },
  "calculated_totals": { "fatality": 5, "serious_injury": 17, "substantial_property_damage_musd": 697 },
  "rejected_rows": []
}
```

Rules applied:

- Blank fatality/injury/damage cells become `null`, never `0`.
- State values are preserved exactly as printed (full name or abbreviation depending on the
  volume) -- never silently normalized.
- The Total row is never treated as an incident; it becomes `summary`.
- A row is only rejected (into `rejected_rows`, with a reason) when it is a repeated header row
  or is missing *both* incident date and company. A legitimate incident with blank optional
  fields is always kept.
- After parsing, totals calculated from the kept rows are compared against the source Total
  row. A mismatch beyond a small decimal tolerance logs a warning and continues the import; it
  never fails it:

```text
WARNING accidental_release_events total mismatch: document=vol2.pdf page=4 field=fatality source_total=7 calculated_total=6
```

### Storage

Tables upload to a new `document_tables` Supabase table (see `sql/create_document_tables.sql`),
keyed by `(document_id, page_number, table_index)` like `document_images` rather than by a
`document_pages` foreign key, since page rows do not have a client-known id at insert time. A
failed table upsert (for example, before the SQL migration has been applied) is recorded as an
import failure and does not stop the rest of the document from importing.

## Current Limitations

### Importing the Accidental Release Events transcription

The manually verified table transcription in `project-notes/csb_accidental_release_events_vol1-4.json`
can be applied idempotently to existing incident rows (and creates missing rows when needed):

```bash
python3 src/import_accidental_release_events.py
```

The importer matches each volume to its existing document and each row to the ordered incident
article, then stores the structured event under `incidents.metadata.accidental_release_event`.
Apply `sql/add_incident_event_fields.sql` when the optional promoted numeric columns are available;
the Incident DB API remains compatible with the metadata representation.

- OCR is only used for page-level table images (see above); ordinary page text is not OCR'd
  because the CSB PDFs already contain an embedded text layer for prose content.
- No AI tagging or semantic enrichment is implemented.
- Image filtering is conservative and metadata-only. Logos, headers, decorative graphics, masks, fragments, and repeated images are still preserved on disk for inspection.
- Rendered figure extraction is a prototype based on image bounding boxes and captions beginning with `Figure` or `Fig.`.
- Vector-only figures are not intentionally detected yet unless they also have nearby embedded image placements.
- The Accidental Release Events OCR still has known, unfixed accuracy gaps against a manually
  transcribed ground truth of all four volumes' tables (verified 2026-09-01, ~72% of fields exact
  match after fixing the issues below). These are Tesseract read errors on the source table
  images themselves, not classification/parsing bugs, and were not worked around with guessing
  heuristics because there is no reliable signal to correct them from:
  - The decimal point in `substantial_property_damage_musd` is sometimes dropped for values with
    exactly one digit after the point (e.g. "9.8" is read as "98"), and there is no way to
    distinguish that from a genuine unadorned integer value (many rows are legitimately e.g.
    "380" or "930") without the actual decimal point.
  - The "Number" column's leading "1" is occasionally dropped or misread (e.g. "17" read as "7",
    "11" read as blank or as a stray letter), which can make two different rows appear to share a
    number. `parsed.rows` is in true table order regardless, but `number` itself should not be
    trusted as unique without cross-checking row order.
  - The first data row directly under the header banner occasionally OCRs much worse than the
    rest of the table (some cells produce no Tesseract candidate at any confidence level), most
    likely due to contrast/antialiasing at the header/body boundary. This can drop an entire
    incident row (Volume 3's row 1) rather than just one field.

## Scheduled CSB investigation sync

The website importer reads all pages of CSB's Current and Completed Investigations, including publications listed alongside accident investigations. It stores the detail text, incident and release dates, location, status, official source URL and report links. Final-report PDFs stay on CSB's site.

On the Pi, use Python 3.10+ and run the following from the repository. This command only needs the lightweight website dependencies.

```bash
python3 -m venv .venv-csb
.venv-csb/bin/pip install -r requirements-investigations.txt
.venv-csb/bin/python src/sync_csb_investigations.py --dry-run
```

For database writes, first run [the migration](sql/sync_csb_investigation.sql) once in the Supabase SQL Editor. Set `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` in the repository's existing `.env` or in the process environment, then run:

```bash
.venv-csb/bin/python src/sync_csb_investigations.py
```

A daily cron example for a checkout at `$HOME/dev/CSB-importer` (03:15, Pi local time):

```cron
15 3 * * * cd "$HOME/dev/CSB-importer" && flock -n "$HOME/dev/CSB-importer/.csb-sync.lock" .venv-csb/bin/python src/sync_csb_investigations.py >> "$HOME/csb-investigations.log" 2>&1
```

- Each CSB investigation ID maps to one `public.incidents` row. The latest website fields live in `csb_investigation` (JSON). A completed observation replaces the complete current snapshot, including fields and links removed by CSB. An older run or a re-listed current case cannot reverse completion.
- New cases also have a searchable one-page web document. Its source is the live CSB website. For PDF-backed incidents matched to the same investigation, the original PDF, page boundaries, loss figures and incident ID are preserved. Their website fields can be read from the same incident row.
- The importer checks existing records for an identical source URL or corroborating title/company, date and city. Uncertain matches are logged with candidate incident UUIDs and left pending. After checking the sources, rerun with `--resolve 1234=INCIDENT_UUID` to link an existing row, or `--resolve 1234=new` to confirm a distinct case. Records without comparable dates, names or URLs may require reconciliation.
- Each normal run refreshes current cases and new, promoted or visibly changed completed cases. Use `--refresh-completed` to pick up detail-only revisions to older completed cases. A failed detail fetch leaves the stored case intact, logs the source ID and gives a nonzero exit after the other cases finish. The next run retries pending work. Disappearing from a list never deletes a case.
- The write RPC runs with the caller's privileges and is executable by the service role. The existing Incident DB viewer needs the web-source change to open CSB HTML records at their original URL.

To inspect the result in Supabase:

```sql
select csb_investigation_id, title, csb_investigation->>'status' as status,
       csb_investigation->>'release_date' as released, csb_investigation->>'source_url' as source
from public.incidents
where csb_investigation_id is not null
order by csb_investigation_id desc;
```
