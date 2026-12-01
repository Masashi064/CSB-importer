import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sync_csb_investigations import BASE, Listing, index, parse_detail, parse_listing, sync


def listing(status, ids, next_page=False):
    path = f"/investigations/{status}-investigations/"
    pager = f'<link rel=next href="{path}?pg=2">' if next_page else ""
    items = "".join(f'<div class="item"><a tt="inv" tid="{i}" href="/case-{i}/">Case {i}</a></div>' for i in ids)
    return f'<html><head>{pager}</head><body><h1>{status} Investigations</h1><div id="CT_Main_0_pnlResults">{items}</div></body></html>'


def pages():
    return {
        f"{BASE}/investigations/current-investigations/": listing("current", [42, 18]),
        f"{BASE}/investigations/completed-investigations/": listing("completed", [50], True),
        f"{BASE}/investigations/completed-investigations/?pg=2": listing("completed", [42]),
    }


class InvestigationSyncTests(unittest.TestCase):
    def test_completed_on_later_page_wins(self):
        cases = index(pages().__getitem__)
        self.assertEqual({k: v.status for k, v in cases.items()}, {42: "completed", 18: "current", 50: "completed"})

    def test_incomplete_card_is_not_a_successful_empty_run(self):
        page = listing("completed", [7]).replace('tid="7"', '')
        with self.assertRaises(ValueError):
            parse_listing(page, BASE, "completed")

    def test_two_dates_full_description_and_report_urls(self):
        page = """<h1>Updated title</h1><div class="moduleBlock imageInfoBlock clearfix"><div>
        <div class="details">
        <p><strong>Accident:</strong>Updated title</p><p><strong>Location:</strong><span>Location:</span> City , TX</p>
        <p><strong>Accident Occurred On:</strong>01/02/2020 <span class="sep">|</span>
        <strong>Final Report Released On:</strong>03/04/2021</p><p><strong>Investigation Status:</strong></p>
        </div><p>Full description.</p><p>Second paragraph.</p></div></div>
        <a id="x_lnkFinalReport" href="/file.aspx?DocumentId=1">Final report</a>"""
        row = Listing(42, "completed", BASE + "/new-slug/", "Updated title", "digest")
        data = parse_detail(page, row)
        self.assertEqual(data["description"], "Full description. Second paragraph.")
        self.assertEqual((data["incident_date"], data["release_date"]), ("2020-01-02", "2021-03-04"))
        self.assertEqual(data["location"], "City, TX")
        self.assertIsNone(data["status_text"])
        self.assertEqual(data["reports"], [{"title": "Final report", "url": BASE + "/file.aspx?DocumentId=1"}])

    def test_no_write_on_failed_detail_and_other_items_continue(self):
        site, db = Mock(), Mock()
        site.fetch.side_effect = pages().__getitem__
        signatures = index(pages().__getitem__)
        db.completed_signatures.return_value = {50: signatures[50].signature}
        site.detail.side_effect = [ValueError("broken detail"), {"status": "current"}]
        db.write.return_value = "inserted"
        with self.assertLogs("csb", level="ERROR"):
            counts = sync(site, db, False, {})
        self.assertEqual(counts, {"failed": 1, "inserted": 1, "skipped": 1})
        self.assertEqual(db.write.call_count, 1)
        self.assertEqual(db.write.call_args.args[0], 18)

    def test_publication_in_completed_catalogue_uses_its_document_link(self):
        row = Listing(30, "completed", BASE + "/bulletin/", "Safety bulletin", "v1", "2010-03-04", "Listing excerpt")
        body = """<article itemtype="http://schema.org/NewsArticle"><h1>Safety bulletin</h1>
        <div itemprop="text"><a href="/assets/bulletin.pdf">Download bulletin</a></div></article>"""
        data = parse_detail(body, row)
        self.assertEqual(data["reports"][0]["url"], BASE + "/assets/bulletin.pdf")
        self.assertEqual(data["release_date"], "2010-03-04")
        self.assertIsNone(data["incident_date"])


if __name__ == "__main__":
    unittest.main()
