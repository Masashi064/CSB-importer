from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


ARTICLE_HEADING_RE = re.compile(
    r"(?:^|\n)Incident Reports\s*\n"
    r"(?P<number>\d{1,3})\.\s*(?P<title>[^\n]+?)\s*\n"
    r"(?P<date>January|February|March|April|May|June|July|August|September|October|November|December)\s+"
    r"\d{1,2},\s+\d{4}(?:\s*\n|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DetectedIncident:
    article_number: int
    title: str
    start_page: int
    end_page: int


class IncidentDetectionError(RuntimeError):
    pass


def detect_incidents(pages: list[dict[str, Any]]) -> list[DetectedIncident]:
    """Detect numbered CSB articles and derive inclusive physical-page ranges."""
    if not pages:
        return []

    ordered_pages = sorted(pages, key=lambda page: int(page["page_number"]))
    page_numbers = [int(page["page_number"]) for page in ordered_pages]
    if len(page_numbers) != len(set(page_numbers)):
        raise IncidentDetectionError("Cannot detect incidents with duplicate page numbers")

    starts: list[tuple[int, str, int]] = []
    for page in ordered_pages:
        text = str(page.get("text") or "")
        match = ARTICLE_HEADING_RE.search(text)
        if not match:
            continue
        starts.append(
            (
                int(match.group("number")),
                clean_title(match.group("title")),
                int(page["page_number"]),
            )
        )

    if not starts:
        raise IncidentDetectionError("No numbered CSB incident/article headings were detected")

    article_numbers = [number for number, _, _ in starts]
    expected_numbers = list(range(1, len(starts) + 1))
    if article_numbers != expected_numbers:
        raise IncidentDetectionError(
            f"Article numbering is not contiguous: detected {article_numbers}, expected {expected_numbers}"
        )

    final_page = max(page_numbers)
    incidents = []
    for index, (article_number, title, start_page) in enumerate(starts):
        end_page = starts[index + 1][2] - 1 if index + 1 < len(starts) else final_page
        if end_page < start_page:
            raise IncidentDetectionError(
                f"Invalid page range for article {article_number}: {start_page}-{end_page}"
            )
        incidents.append(DetectedIncident(article_number, title, start_page, end_page))
    return incidents


def clean_title(value: str) -> str:
    return " ".join(value.split()).strip(" .")
