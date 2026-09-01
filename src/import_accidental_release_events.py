"""Import the manually verified Accidental Release Events JSON into incidents."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from incident_detector import detect_incidents
from supabase_importer import SupabaseClient, SupabaseImportError, deterministic_row_id, load_pages, load_supabase_config


VOLUME_RE = re.compile(r"(?:volume[_ -]?one|volume[_ -]?1|volume[_ -]?[2-4])", re.I)


def volume_number(filename: str) -> int | None:
    match = re.search(r"volume[_ -]?one", filename, re.I)
    if match:
        return 1
    match = re.search(r"volume[_ -]?(\d+)", filename, re.I)
    return int(match.group(1)) if match else None


def load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1 or not isinstance(data.get("volumes"), list):
        raise ValueError(f"Unsupported accidental-release JSON: {path}")
    return data


def build_rows(data: dict[str, Any], documents: list[dict[str, Any]], output_root: Path, client: SupabaseClient | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    docs_by_volume = {volume_number(str(d.get("filename", ""))): d for d in documents}
    rows: list[dict[str, Any]] = []
    stats = {"inserted_or_updated": 0, "created_incidents": 0, "matched_incidents": 0}
    for volume in data["volumes"]:
        number = int(volume["volume"])
        document = docs_by_volume.get(number)
        if not document:
            raise ValueError(f"No Supabase document found for volume {number}")
        document_id = document["id"]
        local_dirs = list(output_root.glob("*/document.json"))
        local_dir = next((p.parent for p in local_dirs if json.loads(p.read_text()).get("document_id") == document_id), None)
        detected = detect_incidents(load_pages(local_dir / "pages")) if local_dir else []
        existing = client.select("incidents", "id,document_id,title,start_page,end_page", {"document_id": document_id}, order="start_page.asc") if client else []
        for index, item in enumerate(volume["rows"]):
            title = str(item["company"])
            candidate = next((r for r in existing if r.get("title") == title and r["id"] not in {x.get("id") for x in rows}), None)
            if candidate is None and index < len(existing):
                candidate = existing[index]
            if candidate is None and index < len(detected):
                inc = detected[index]
                candidate = {"id": deterministic_row_id("incident", document_id, inc.article_number), "title": inc.title, "start_page": inc.start_page, "end_page": inc.end_page}
                stats["created_incidents"] += 1
            if candidate is None:
                raise ValueError(f"Cannot map volume {number} row {item['number']} ({title}) to an incident")
            stats["matched_incidents"] += 1
            event_metadata = {
                "number": item.get("number"), "incident_date": item.get("incident_date"),
                "company": item.get("company"), "city": item.get("city"), "state": item.get("state"),
                "fatality": item.get("fatality"), "serious_injury": item.get("serious_injury"),
                "substantial_property_damage_musd": item.get("substantial_property_damage_musd"),
            }
            rows.append({
                "id": candidate["id"], "document_id": document_id, "title": candidate.get("title") or title,
                "start_page": candidate["start_page"], "end_page": candidate["end_page"],
                "incident_date": item.get("incident_date"),
                "location": ", ".join(x for x in [item.get("city"), item.get("state")] if x),
                "fatality_count": item.get("fatality"), "serious_injury_count": item.get("serious_injury"),
                "property_damage_musd": item.get("substantial_property_damage_musd"),
                "source_table_number": item.get("number"), "source_table_page": 4,
                "metadata": {"source": "csb_accidental_release_events", "source_schema_version": data["schema_version"], "source_volume": number, "accidental_release_event": event_metadata},
            })
    return rows, stats


def import_events(path: Path, output_root: Path = Path("output"), dry_run: bool = False) -> dict[str, int]:
    data = load_json(path)
    if dry_run:
        documents = []
        for document_path in output_root.glob("*/document.json"):
            document = json.loads(document_path.read_text(encoding="utf-8"))
            documents.append({"id": document["document_id"], "filename": document["filename"]})
        rows, stats = build_rows(data, documents, output_root, None)
        stats["rows"] = len(rows)
        return stats
    config = load_supabase_config(require_credentials=not dry_run)
    if not config:
        return {"rows": sum(len(v["rows"]) for v in data["volumes"]), "inserted_or_updated": 0}
    client = SupabaseClient(config)
    documents = client.select("documents", "id,filename", {})
    rows, stats = build_rows(data, documents, output_root, client)
    if not dry_run:
        response = client.upsert("incidents", rows, ["id"])
        stats["inserted_or_updated"] = len(response)
    stats["rows"] = len(rows)
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("json_path", nargs="?", default="project-notes/csb_accidental_release_events_vol1-4.json")
    parser.add_argument("--output", default="output")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    print(import_events(Path(args.json_path), Path(args.output), args.dry_run))
