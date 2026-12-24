"""The Google Sheet translator, checked against a pretend Google.

These tests prove the requests have the intended shape. They cannot prove
Google accepts them: that needs one run against a real Sheet (PAGE.md).
"""

import json
from urllib.parse import unquote

import pytest

from jarvis.page.google_sheet import GoogleSheet, cell_data
from jarvis.page.model import CHECKBOX, CHOICE, DATE, Cell
from jarvis.page.sheet import SheetError
from jarvis.page.view import draw


class PretendGoogle:
    def __init__(self, tabs=None, values=None):
        self.tabs = dict(tabs or {})  # title -> sheetId
        self.values = values or {}
        self.calls = []

    def __call__(self, method, url, body):
        self.calls.append((method, unquote(url), body))
        if method == "GET" and "values:batchGet" in url:
            return {"valueRanges": [{"values": self.values[t]} if t in self.values else {} for t in self.tabs]}
        if method == "GET":
            return {"sheets": [{"properties": {"sheetId": i, "title": t}} for t, i in self.tabs.items()]}
        if method == "POST" and all("addSheet" in r for r in body["requests"]):
            replies = []
            for r in body["requests"]:
                title = r["addSheet"]["properties"]["title"]
                self.tabs[title] = 100 + len(self.tabs)
                replies.append({"addSheet": {"properties": {"title": title, "sheetId": self.tabs[title]}}})
            return {"replies": replies}
        return {}


def test_read_gives_text_and_ticks_padded_to_full_width():
    google = PretendGoogle({"Today": 1, "Owner's own": 2},
                           {"Today": [["{tag", "Alpha", True, 5.0, 2.5], [], ["", "x"]]})
    grid = GoogleSheet("sheet-id", google).read()
    assert grid["Today"][0] == ["{tag", "Alpha", True, "5", "2.5", "", "", "", ""]
    assert grid["Today"][1] == [""] * 9
    assert grid["Owner's own"] == []
    url = google.calls[1][1]
    assert "ranges='Today'!A:I" in url and "ranges='Owner''s own'!A:I" in url
    assert "valueRenderOption=UNFORMATTED_VALUE" in url and "dateTimeRenderOption=FORMATTED_STRING" in url


def test_read_of_an_empty_spreadsheet():
    assert GoogleSheet("sheet-id", PretendGoogle()).read() == {}


def test_write_adds_missing_tabs_then_sends_everything_in_one_request(world):
    world.task(world.alpha, "Kirim cat", owner="Adi", deadline="2027-01-05")
    page = draw(world.registry, world.store, world.now, world.config, draw_id="d")
    google = PretendGoogle({"Today": 1, "Sheet1": 0})
    GoogleSheet("sheet-id", google).write(page)
    posts = [body for method, _, body in google.calls if method == "POST"]
    assert len(posts) == 2
    assert [r["addSheet"]["properties"]["title"] for r in posts[0]["requests"]] == ["All tasks", "Done", "Jarvis notes"]
    updates = [r["updateCells"] for r in posts[1]["requests"] if "updateCells" in r]
    assert [u["range"] for u in updates] == [{"sheetId": 1}, {"sheetId": 102}, {"sheetId": 103}, {"sheetId": 104}]
    assert all(u["fields"] == "userEnteredValue,userEnteredFormat,dataValidation" for u in updates)
    assert len(updates[0]["rows"]) == len(page[0].rows)
    hidden = [r["updateDimensionProperties"] for r in posts[1]["requests"]
              if r.get("updateDimensionProperties", {}).get("properties", {}).get("hiddenByUser")]
    assert len(hidden) == 4 and all(h["range"]["startIndex"] == 0 for h in hidden)
    json.dumps(posts[1])  # everything sent must be plain JSON


def test_cells_in_google_words():
    tick = cell_data(Cell(True, CHECKBOX, editable=True), 7)
    assert tick["userEnteredValue"] == {"boolValue": True}
    assert tick["dataValidation"]["condition"]["type"] == "BOOLEAN"
    day = cell_data(Cell("2027-01-05", DATE, editable=True), 4)
    assert day["userEnteredValue"] == {"numberValue": 46392}  # Google's day number for 5 Jan 2027
    assert day["userEnteredFormat"]["numberFormat"] == {"type": "DATE", "pattern": "yyyy-mm-dd"}
    assert "userEnteredValue" not in cell_data(Cell("", DATE, editable=True), 4)
    pick = cell_data(Cell("Adi", CHOICE, ("Ana", "Adi"), editable=True), 3)
    assert [v["userEnteredValue"] for v in pick["dataValidation"]["condition"]["values"]] == ["Ana", "Adi"]
    assert pick["dataValidation"]["strict"] is False
    # A task name is always sent as text, so "=..." can never run as a formula.
    assert cell_data(Cell("=IMPORTXML(1)"), 2)["userEnteredValue"] == {"stringValue": "=IMPORTXML(1)"}
    assert cell_data(Cell(""), 2) == {}


def test_touch_changes_one_cell():
    google = PretendGoogle({"Hari ini": 1})
    GoogleSheet("sheet-id", google).touch("Hari ini", 3, 2, "5 Jan 10:01")
    method, url, body = google.calls[0]
    assert method == "PUT" and "/values/'Hari ini'!C4?valueInputOption=RAW" in url
    assert body == {"values": [["5 Jan 10:01"]]}


def test_missing_settings_are_said_plainly(monkeypatch):
    monkeypatch.delenv("JARVIS_SHEET_ID", raising=False)
    monkeypatch.delenv("JARVIS_SHEET_KEY_FILE", raising=False)
    with pytest.raises(SheetError, match="JARVIS_SHEET_ID"):
        GoogleSheet()
    monkeypatch.delenv("JARVIS_SHEET_KEY_JSON", raising=False)
    with pytest.raises(SheetError, match="JARVIS_SHEET_KEY_FILE"):
        GoogleSheet("sheet-id")


def test_the_key_can_be_pasted_into_the_environment(monkeypatch):
    import base64
    from jarvis.page.google_sheet import key_from_env
    pretend = {"client_email": "robot@example.iam.gserviceaccount.com", "private_key": "not-a-real-key"}
    pretty = json.dumps(pretend, indent=2)
    import gzip
    for pasted in (pretty, pretty.replace("\n", " "), base64.b64encode(pretty.encode()).decode(),
                   base64.b64encode(gzip.compress(pretty.encode())).decode()):
        monkeypatch.setenv("JARVIS_SHEET_KEY_JSON", pasted)
        assert key_from_env() == pretend
    monkeypatch.setenv("JARVIS_SHEET_KEY_JSON", '{"private_key": "half a file')
    with pytest.raises(SheetError) as refused:
        key_from_env()
    assert "half a file" not in str(refused.value)  # the secret is never echoed


def test_the_sheet_can_be_named_by_its_web_address():
    google = PretendGoogle()
    GoogleSheet("https://docs.google.com/spreadsheets/d/abc123_-x/edit?usp=sharing", google).read()
    assert "/spreadsheets/abc123_-x?" in google.calls[0][1]


def test_the_knowledge_box_tab_keeps_its_first_column_visible_and_other_tabs_are_not_in_the_request():
    from jarvis.page.box import template
    from jarvis.page.config import WORDS
    google = PretendGoogle(tabs={"Hari ini": 1, "Semua tugas": 2})
    GoogleSheet("sheet-1", google).write([template(WORDS["id"])])
    requests = [r for _, _, body in google.calls if body for r in body["requests"]]
    assert not any("hiddenByUser" in json.dumps(r) for r in requests)
    ids = {r[kind]["range"]["sheetId"] for r in requests for kind in r if "range" in r[kind]}
    assert len(ids) == 1 and not ids & {1, 2}  # only the new tab is written
    widths = [r for r in requests if "pixelSize" in json.dumps(r)]
    assert [r["updateDimensionProperties"]["range"]["startIndex"] for r in widths] == [0, 1, 2, 3]


def test_a_reply_that_leaves_tabs_out_is_a_problem_not_a_missing_tab():
    google = PretendGoogle(tabs={"Hari ini": 1, "Pengetahuan": 2})
    whole = google.__call__
    sheet = GoogleSheet("sheet-1", lambda m, u, b: {"valueRanges": whole(m, u, b)["valueRanges"][:1]}
                        if "values:batchGet" in u else whole(m, u, b))
    with pytest.raises(SheetError):
        sheet.read()


def test_touching_a_status_cell_of_the_box_names_that_one_cell():
    google = PretendGoogle(tabs={"Pengetahuan": 2})
    GoogleSheet("sheet-1", google).touch("Pengetahuan", 6, 2, "Terbaca ✓")
    method, url, body = google.calls[-1]
    assert method == "PUT" and "'Pengetahuan'!C7?" in url and body == {"values": [["Terbaca ✓"]]}
