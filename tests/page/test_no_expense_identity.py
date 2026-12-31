"""A page WITHOUT any business that has the expenses feature must be exactly
the page it was before the "Pengeluaran" tab existed: the same tabs, the
same cells, and the same requests to Google, one for one.

The snapshot in tests/fixtures/snapshots/ was written from the commit just
before the tab was added (203c4df). It must never be regenerated to make
this test pass: a difference here means the live business's Sheet changed.
(If the page is changed ON PURPOSE for every business, regenerate it with
`python -m tests.page.test_no_expense_identity` and say so in the commit.)
"""

import json
import shutil
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from urllib.parse import unquote

from jarvis.context import Registry
from jarvis.page import demo
from jarvis.page.config import PageConfig
from jarvis.page.google_sheet import GoogleSheet
from jarvis.page.sync import box_round, sync_once
from jarvis.page.view import draw
from jarvis.store import Store
from tests.conftest import FIXTURES, NOW, REPO, write_settings

SNAPSHOT = REPO / "tests" / "fixtures" / "snapshots" / "page_without_expenses.json"


class RecordingGoogle:
    """A pretend Google that writes down every request and answers from `values`."""

    def __init__(self, tabs, values=None):
        self.tabs, self.values, self.calls = dict(tabs), values or {}, []

    def __call__(self, method, url, body):
        self.calls.append({"method": method, "url": unquote(url), "body": body})
        if method == "GET" and "/values/" in url:
            tab = unquote(url).split("/values/")[1].split("?")[0].split("!")[0].strip("'")
            return {"values": self.values[tab]} if tab in self.values else {}
        if method == "GET" and "values:batchGet" in url:
            return {"valueRanges": [{"values": self.values[t]} if t in self.values else {} for t in self.tabs]}
        if method == "GET":
            return {"sheets": [{"properties": {"sheetId": i, "title": t}} for t, i in self.tabs.items()]}
        if method == "POST" and "requests" in body and all("addSheet" in r for r in body["requests"]):
            replies = []
            for r in body["requests"]:
                title = r["addSheet"]["properties"]["title"]
                self.tabs[title] = 100 + len(self.tabs)
                replies.append({"addSheet": {"properties": {"title": title, "sheetId": self.tabs[title]}}})
            return {"replies": replies}
        return {}


def _everything(root: Path) -> dict:
    """The drawn page, and every request of two rounds: the first against a
    new Sheet (all tabs are made and drawn, the knowledge box is made), the
    second against a Sheet that already shows the page (reads only, and the
    "page checked" cell)."""
    registry = Registry.load(root, FIXTURES)  # demo-toko and demo-bakery: no features switched on
    store = Store(":memory:")
    demo.seed(registry, store, NOW)
    config = PageConfig()
    page = draw(registry, store, NOW, config, draw_id="d0")
    drawn = [{"name": tab.name, "widths": list(tab.widths), "tag_column": tab.tag_column,
              "rows": [[[c.value, c.kind, list(c.choices), c.editable] for c in row] for row in tab.rows]}
             for tab in page]

    new_sheet = RecordingGoogle({"Sheet1": 0})
    sheet = GoogleSheet("sheet-id", new_sheet)
    first = sync_once(registry, store, sheet, NOW, config, new_id=lambda: "d1")
    box_round(registry, store, sheet, NOW, config, log=lambda line: None)

    later = NOW + timedelta(minutes=1)
    shown = draw(registry, store, NOW, config, draw_id="d1")
    drawn_sheet = RecordingGoogle({tab.name: n + 1 for n, tab in enumerate(shown)},
                                  {tab.name: tab.values() for tab in shown})
    second = sync_once(registry, store, GoogleSheet("sheet-id", drawn_sheet), later, config, new_id=lambda: "d2")
    return {"page": drawn,
            "first_round": {"wrote": first.wrote, "error": first.error, "calls": new_sheet.calls},
            "second_round": {"wrote": second.wrote, "error": second.error, "calls": drawn_sheet.calls}}


def _plain(found: dict) -> dict:
    return json.loads(json.dumps(found, ensure_ascii=False))


def test_a_page_without_the_feature_is_what_it_was_before_the_expenses_tab(root):
    was = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    now = _plain(_everything(root))
    assert [tab["name"] for tab in now["page"]] == [tab["name"] for tab in was["page"]]
    for old, new in zip(was["page"], now["page"]):
        assert new == old, f'tab "{old["name"]}" changed for a page without the feature'
    for round_name in ("first_round", "second_round"):
        old, new = was[round_name], now[round_name]
        assert len(new["calls"]) == len(old["calls"]), f"{round_name}: a different number of requests to Google"
        for index, (a, b) in enumerate(zip(old["calls"], new["calls"])):
            assert b == a, f"{round_name}: request {index} to Google changed"
        assert new == old
    # The snapshot is not empty-handed: the page was written, then left alone.
    assert was["first_round"]["wrote"] is True and was["second_round"]["wrote"] is False
    assert len(was["first_round"]["calls"]) >= 6 and len(was["second_round"]["calls"]) >= 2


if __name__ == "__main__":  # regenerate the snapshot (see the note at the top)
    folder = Path(tempfile.mkdtemp())
    shutil.copytree(REPO / "prompts", folder / "prompts")
    write_settings(folder)
    SNAPSHOT.write_text(json.dumps(_plain(_everything(folder)), ensure_ascii=False, separators=(",", ":")) + "\n",
                        encoding="utf-8")
    print(f"wrote {SNAPSHOT}", file=sys.stderr)
