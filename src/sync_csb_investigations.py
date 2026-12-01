"""Synchronize the CSB investigation catalogue into Incident Reference Database."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import parse_qs, urljoin, urlsplit
from uuid import UUID

from dotenv import load_dotenv
from lxml import html
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE = "https://www.csb.gov"
ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger("csb")
TIMEOUT = (10, 45)


def words(s):
    return " ".join(s.split())


def label(node):
    return words(node.text_content())


def csb_url(base, href):
    url = urljoin(base, href)
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() not in {"csb.gov", "www.csb.gov"}:
        raise ValueError(f"Unexpected CSB URL {url}")
    return parsed._replace(scheme="https", netloc="www.csb.gov", fragment="").geturl()


@dataclass(frozen=True)
class Listing:
    tid: int
    status: str
    url: str
    title: str
    signature: str
    release_date: str | None = None
    excerpt: str | None = None


def parse_listing(body, url, status):
    doc = html.fromstring(body)
    if [label(h).lower() for h in doc.xpath("//h1")] != [f"{status} investigations"]:
        raise ValueError(f"Unexpected {status} listing at {url}")
    panels = doc.xpath('//*[@id="CT_Main_0_pnlResults"]')
    if len(panels) != 1:
        raise ValueError(f"Missing investigation results at {url}")
    cards = panels[0].xpath('.//div[contains(concat(" ",normalize-space(@class)," ")," item ")]')
    if not cards and not re.search(r'\bno (?:investigations|records|results) (?:were )?found\b', label(panels[0]), re.I):
        raise ValueError(f"Unrecognized empty listing at {url}")
    rows = []
    for card in cards:
        links = card.xpath('.//a[@tt="inv" and @tid and @href]')
        if len(links) != 1 or not label(links[0]):
            raise ValueError(f"Incomplete investigation card at {url}")
        link = links[0]
        target = csb_url(url, link.get("href"))
        digest = hashlib.sha256((target + "\n" + label(card)).encode()).hexdigest()
        posted = card.xpath('.//span[contains(@id,"lblPostDate")]')
        date_match = re.search(r"(?:Released On:)\s*(\d{1,2}/\d{1,2}/\d{4})", label(posted[0]), re.I) if posted else None
        released = datetime.strptime(date_match[1], "%m/%d/%Y").date().isoformat() if date_match else None
        excerpt = card.xpath('.//span[contains(@id,"lblDesc")]')
        rows.append(Listing(int(link.get("tid")), status, target, label(link), digest,
                            released, label(excerpt[0]) if excerpt else None))
    next_links = doc.xpath('//head/link[@rel="next"]/@href') or doc.xpath(
        '//div[@class="paging"]//a[starts-with(normalize-space(.),"next")]/@href'
    )
    next_url = csb_url(url, next_links[0]) if next_links else None
    if next_url:
        current, following = urlsplit(url), urlsplit(next_url)
        current_page = int(parse_qs(current.query).get("pg", ["1"])[0])
        next_page = int(parse_qs(following.query).get("pg", ["0"])[0])
        if following.path != current.path or next_page != current_page + 1:
            raise ValueError(f"Unexpected next page {next_url} from {url}")
    return rows, next_url


def index(fetch):
    cases = {}
    for status in ("current", "completed"):
        url = f"{BASE}/investigations/{status}-investigations/"
        seen = set()
        while url:
            rows, next_url = parse_listing(fetch(url), url, status)
            if rows and all(row.tid in seen for row in rows):
                raise ValueError(f"Repeated results at {url}")
            for row in rows:
                seen.add(row.tid)
                cases[row.tid] = row  # Completed list is authoritative, including duplicates.
            url = next_url
        LOG.info("%s listing: %s investigations", status, len(seen))
    return cases


def parse_detail(body, row):
    doc = html.fromstring(body)
    blocks = doc.xpath('//div[contains(concat(" ",@class," ")," imageInfoBlock ")]//div[@class="details"]')
    titles = doc.xpath('//h1')
    if len(titles) != 1 or label(titles[0]).casefold() != row.title.casefold():
        raise ValueError("Investigation detail title does not match the listing")
    # Several catalogue items are safety publications. CSB links one to a news
    # article containing the bulletin download instead of the normal detail view.
    article = doc.xpath('//article[contains(@itemtype,"NewsArticle")]//*[@itemprop="text"]')
    if not blocks and len(article) == 1:
        links = article[0].xpath('.//a[@href]')
        if not links or not label(article[0]):
            raise ValueError("Incomplete linked CSB publication")
        return {
            "status": row.status, "source_url": row.url, "title": row.title,
            "incident_date": None, "release_date": row.release_date, "location": None,
            "accident_type": None, "status_text": None, "description": label(article[0]),
            "listing_excerpt": row.excerpt,
            "reports": [{"title": label(a), "url": csb_url(row.url, a.get("href"))} for a in links],
            "listing_signature": row.signature,
        }
    if len(blocks) != 1:
        raise ValueError("Missing CSB investigation detail block")
    details = blocks[0]
    fields = {}
    for p in details.xpath('./p'):
        for strong in p.xpath('./strong'):
            key = label(strong).rstrip(":").lower()
            parts = [strong.tail or ""]
            for sibling in strong.itersiblings():
                if sibling.tag == "strong" or sibling.get("class") == "sep":
                    break
                if isinstance(sibling.tag, str):
                    parts.append(sibling.text_content())
                parts.append(sibling.tail or "")
            fields[key] = words(" ".join(parts)).strip(" |")
    if not fields.get("accident") or "investigation status" not in fields:
        raise ValueError("Unrecognized accident detail layout")
    def date_field(*names):
        value = next((fields.get(n) for n in names if fields.get(n)), None)
        return datetime.strptime(value, "%m/%d/%Y").date().isoformat() if value else None

    location = re.sub(r"^Location:\s*", "", fields.get("location", ""), flags=re.I)
    location = re.sub(r"\s*,\s*", ", ", location).strip(", ") or None
    description = words(" ".join(details.xpath('following-sibling::node()[self::text()] | following-sibling::*[not(self::script)]//text()[not(ancestor::script)]')))
    # Some investigations publish a study or a safety bulletin. Keep the source's link labels.
    reports = {}
    for link in doc.xpath('//a[@href and (contains(@id,"lnkFinalReport") or contains(@id,"lnkDocument"))]'):
        href = urljoin(row.url, link.get("href"))
        if urlsplit(href).scheme in {"https", "http"} and label(link):
            reports[href] = label(link)
    return {
        "status": row.status, "source_url": row.url, "title": label(titles[0]),
        "incident_date": date_field("accident occurred on", "incident occurred on"),
        "release_date": date_field("final report released on", "study released on", "report released on") or row.release_date,
        "location": location, "accident_type": fields.get("accident type") or None,
        "status_text": fields.get("investigation status") or None,
        "description": description, "reports": [{"url": k, "title": v} for k, v in reports.items()],
        "listing_signature": row.signature,
    }


class Site:
    def __init__(self, delay):
        self.delay = delay
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "IncidentReferenceDB-CSB-Sync/1.0"
        retry = Retry(total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods={"GET"}, raise_on_status=False)
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def fetch(self, url):
        time.sleep(self.delay)
        response = self.session.get(url, timeout=TIMEOUT)
        response.raise_for_status()
        csb_url(url, response.url)
        return response.content

    def detail(self, row):
        try:
            body = self.fetch(row.url)
        except requests.HTTPError as exc:
            if exc.response.status_code < 500:
                raise
            # Both views are published by CSB. Some older detail URLs redirect
            # to its error page while the official print view still serves the case.
            body = self.fetch(row.url + ("&" if "?" in row.url else "?") + "print=y")
        return parse_detail(body, row)


class Database:
    def __init__(self):
        load_dotenv(ROOT / ".env")
        key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
        self.base = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1"
        self.session = requests.Session()
        self.session.headers["apikey"] = key
        if not key.startswith("sb_secret_"):
            self.session.headers["Authorization"] = "Bearer " + key

    def completed_signatures(self):
        known, last_id = {}, 0
        while True:
            response = self.session.get(self.base + "/incidents", params={
                "select": "csb_investigation_id,signature:csb_investigation->>listing_signature",
                "csb_investigation->>status": "eq.completed", "csb_investigation_id": f"gt.{last_id}",
                "order": "csb_investigation_id.asc", "limit": 500,
            }, timeout=TIMEOUT)
            response.raise_for_status()
            rows = response.json()
            if not rows:
                return known
            known.update((r["csb_investigation_id"], r["signature"]) for r in rows)
            last_id = rows[-1]["csb_investigation_id"]

    def write(self, tid, snapshot, seen_at, resolution):
        response = self.session.post(self.base + "/rpc/sync_csb_investigation", json={
            "p_tid": tid, "p_snapshot": snapshot, "p_seen_at": seen_at,
            "p_link": resolution if resolution != "new" else None, "p_allow_new": resolution == "new",
        }, timeout=TIMEOUT)
        if not response.ok:
            raise RuntimeError(f"Supabase HTTP {response.status_code} {response.text[:650]}")
        return response.json()


def sync(site, db, refresh, resolutions):
    seen_at = datetime.now(timezone.utc).isoformat()
    known = db.completed_signatures() if db else {}
    cases = index(site.fetch)
    if missing := resolutions.keys() - cases.keys():
        raise ValueError(f"Resolution ID(s) absent from CSB lists: {sorted(missing)}")
    counts = Counter()
    for tid, row in cases.items():
        if tid in known and tid not in resolutions and (row.status == "current" or (not refresh and known[tid] == row.signature)):
            counts["skipped"] += 1
            continue
        try:
            snapshot = site.detail(row)
            result = db.write(tid, snapshot, seen_at, resolutions.get(tid)) if db else "parsed"
            counts[result] += 1
            LOG.info("%s %s #%d %s", result, row.status, tid, row.title)
        except (requests.RequestException, ValueError, RuntimeError) as exc:
            counts["failed"] += 1
            LOG.error("Failed #%d %s (%s): %s", tid, row.title, row.url, exc)
    LOG.info("Summary: %s", dict(counts))
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Parse the entire CSB catalogue, without DB credentials or writes")
    parser.add_argument("--refresh-completed", action="store_true", help="Re-read completed details even when the listing is unchanged")
    parser.add_argument("--delay", default=1.0, type=float, help="Seconds between CSB requests (default 1)")
    parser.add_argument("--resolve", metavar="TID=UUID|TID=new", action="append", default=[],
                        help="Resolve an ambiguous legacy incident after review")
    args = parser.parse_args()
    if args.delay < 0:
        parser.error("--delay must be nonnegative")
    try:
        resolutions = {}
        for value in args.resolve:
            key, target = value.split("=", 1)
            resolutions[int(key)] = "new" if target == "new" else str(UUID(target))
    except ValueError:
        parser.error("--resolve expects CSB numeric ID=incident UUID or ID=new")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        counts = sync(Site(args.delay), None if args.dry_run else Database(), args.refresh_completed, resolutions)
        return int(bool(counts["failed"]))
    except (requests.RequestException, KeyError, ValueError, RuntimeError) as exc:
        LOG.error("Sync stopped: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
