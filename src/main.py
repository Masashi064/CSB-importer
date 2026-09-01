from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pdf_extractor import build_extraction_report, discover_pdfs, extract_pdf
from supabase_importer import SupabaseImportError, import_documents_to_supabase


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Extract CSB PDF text and images into structured local files.")
    parser.add_argument("input_path", help="A PDF file or a directory containing PDF files.")
    parser.add_argument("--output", default="output", help="Output directory. Defaults to output/.")
    parser.add_argument("--upload", action="store_true", help="Upload processed output to Supabase after extraction.")
    parser.add_argument("--dry-run", action="store_true", help="Show Supabase upload actions without changing Supabase.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_path = Path(args.input_path)
    output_root = Path(args.output)

    try:
        pdfs = discover_pdfs(input_path)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(f"PDFs discovered: {len(pdfs)}")
    for pdf in pdfs:
        print(f"  {pdf}")

    if not pdfs:
        print("No PDF files found.")
        return 0

    results = []
    result_pdf_paths = []
    failures = []
    total_pages = 0
    total_images = 0
    total_figures = 0
    total_tables_detected = 0
    total_table_failures = 0

    batch_mode = input_path.is_dir()
    for pdf_path in pdfs:
        try:
            result = extract_pdf(pdf_path, output_root)
            results.append(result)
            result_pdf_paths.append(pdf_path)
            total_pages += result.pages_processed
            total_images += result.images_extracted
            total_figures += result.figures_extracted
            total_tables_detected += result.tables_detected
            total_table_failures += result.table_extraction_failures
        except Exception as exc:
            failures.append({"filename": str(pdf_path), "error": str(exc)})
            print(f"Failed {pdf_path}: {exc}", file=sys.stderr)
            if not batch_mode:
                return 1

    total_tables_stored = total_tables_detected
    if results and args.upload:
        try:
            import_results = import_documents_to_supabase(
                results,
                result_pdf_paths,
                output_root,
                dry_run=args.dry_run,
            )
            total_tables_stored = sum(result.tables_upserted for result in import_results)
            upload_failures = [result for result in import_results if result.failures]
            if upload_failures:
                failures.extend(
                    {"filename": result.filename, "error": "; ".join(result.failures)}
                    for result in upload_failures
                )
        except SupabaseImportError as exc:
            print(f"Upload failed: {exc}", file=sys.stderr)
            return 1
    elif results:
        build_extraction_report(results, output_root)

    print("")
    print("Summary")
    print(f"  PDFs discovered: {len(pdfs)}")
    print(f"  PDFs successfully processed: {len(results)}")
    print(f"  PDFs failed: {len(failures)}")
    print(f"  Total pages processed: {total_pages}")
    print(f"  Total raw images extracted: {total_images}")
    print(f"  Total rendered figures extracted: {total_figures}")
    print(f"  Tables detected: {total_tables_detected}")
    print(f"  Tables stored: {total_tables_stored}")
    print(f"  Table extraction failures: {total_table_failures}")
    if args.upload:
        print(f"  Supabase mode: {'dry run' if args.dry_run else 'real upload'}")

    if failures:
        print("Failures:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure['filename']}: {failure['error']}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
