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
    """`columns`: tab title -> how many columns its grid has. A tab named
    there behaves like the real thing as far as it is known: its width is
    told only when asked for, a read wider than the grid is REFUSED, and a
    drawing changes the width and the cells."""

    def __init__(self, tabs=None, values=None, columns=None):
        self.tabs = dict(tabs or {})  # title -> sheetId
        self.values = values or {}
        self.columns = dict(columns or {})
        self.calls = []
        self.unlisted = set()  # tabs that exist but that the tab list (wrongly) leaves out

    def _refuse_wider_than_the_grid(self, a1):
        tab, _, cells = a1.partition("!")
        tab = tab.strip("'").replace("''", "'")
        last = cells.split(":")[-1].rstrip("0123456789")
        if tab in self.columns and last and ord(last) - ord("A") + 1 > self.columns[tab]:
            raise SheetError(f"Google Sheets said 400: Range ({a1}) exceeds grid limits. "
                             f"Max columns: {self.columns[tab]}")

    def _draw(self, requests):
        titles = {i: t for t, i in self.tabs.items()}
        for r in requests:
            grid = r.get("updateSheetProperties", {}).get("properties", {})
            if titles.get(grid.get("sheetId")) in self.columns and "columnCount" in grid.get("gridProperties", {}):
                self.columns[titles[grid["sheetId"]]] = grid["gridProperties"]["columnCount"]
            cells = r.get("updateCells")
            if cells and titles.get(cells["range"].get("sheetId")) in self.columns:
                self.values[titles[cells["range"]["sheetId"]]] = [
                    [next(iter(v.get("userEnteredValue", {"": ""}).values())) for v in row["values"]]
                    for row in cells["rows"]]

    def __call__(self, method, url, body):
        self.calls.append((method, unquote(url), body))
        if method == "GET" and "/values/" in url:
            tab = unquote(url).split("/values/")[1].split("?")[0].split("!")[0].strip("'")
            self._refuse_wider_than_the_grid(unquote(url).split("/values/")[1].split("?")[0])
            return {"values": self.values[tab]} if tab in self.values else {}
        if method == "GET" and "values:batchGet" in url:
            for part in url.split("?")[1].split("&"):
                if part.startswith("ranges="):
                    self._refuse_wider_than_the_grid(unquote(part[len("ranges="):]))
            return {"valueRanges": [{"values": self.values[t]} if t in self.values else {} for t in self.tabs]}
        if method == "GET":
            told = "columnCount" in url  # like Google: only the fields that were asked for
            return {"sheets": [{"properties": {
                "sheetId": i, "title": t,
                **({"gridProperties": {"columnCount": self.columns[t]}} if told and t in self.columns else {})}}
                for t, i in self.tabs.items()]}
        if method == "POST" and "requests" in body and all("addSheet" in r for r in body["requests"]):
            replies = []
            for r in body["requests"]:
                title = r["addSheet"]["properties"]["title"]
                if title in self.tabs or title in self.unlisted:
                    raise SheetError(f'Google Sheets said 400: A sheet with the name "{title}" already exists.')
                self.tabs[title] = 100 + len(self.tabs)
                replies.append({"addSheet": {"properties": {"title": title, "sheetId": self.tabs[title]}}})
            return {"replies": replies}
        if method == "POST" and "requests" in body:
            self._draw(body["requests"])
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


def test_an_answer_without_tabs_is_a_problem_not_an_empty_sheet():
    """A spreadsheet always has a tab. Believing "none" would make every tab look missing."""
    for answer in ({}, {"sheets": []}):
        sheet = GoogleSheet("sheet-id", lambda method, url, body: answer)
        for call in (sheet.read, lambda: sheet.read_as_typed(["Pengetahuan"]), lambda: sheet.write([])):
            with pytest.raises(SheetError):
                call()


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
    google = PretendGoogle({"Sheet1": 0})
    GoogleSheet("https://docs.google.com/spreadsheets/d/abc123_-x/edit?usp=sharing", google).read()
    assert "/spreadsheets/abc123_-x?" in google.calls[0][1]


def _box_tab():
    from jarvis.page.box import template
    from jarvis.page.config import WORDS
    return template(WORDS["id"])


def _requests(google):
    return [r for _, _, body in google.calls if body for r in body.get("requests", [])]


def test_creating_the_box_tab_fills_only_the_tab_google_just_added():
    google = PretendGoogle(tabs={"Hari ini": 1, "Semua tugas": 2})
    assert GoogleSheet("sheet-1", google).create_tab(_box_tab()) is True
    requests = _requests(google)
    assert not any("hiddenByUser" in json.dumps(r) for r in requests)  # column A is the topic, not a tag
    ids = {r[kind]["range"]["sheetId"] for r in requests for kind in r if "range" in r[kind]}
    assert ids == {google.tabs["Pengetahuan"]} and not ids & {1, 2}
    widths = [r for r in requests if "pixelSize" in json.dumps(r)]
    assert [r["updateDimensionProperties"]["range"]["startIndex"] for r in widths] == [0, 1, 2, 3]
    cells = next(r for r in requests if "updateCells" in r)["updateCells"]["rows"]
    typed = cells[20]["values"]  # an empty row for the owner: plain text, so "08123" stays as typed
    assert [c["userEnteredFormat"]["numberFormat"]["type"] for c in (typed[0], typed[1], typed[3])] == ["TEXT"] * 3


def test_a_tab_that_exists_with_text_is_never_filled_whatever_the_tab_list_said():
    # The list says the tab is there, and it has text: hands off.
    google = PretendGoogle(tabs={"Pengetahuan": 2}, values={"Pengetahuan": [["", ""], ["", "", "", "", "", "", "", "", "", "x"]]})
    assert GoogleSheet("sheet-1", google).create_tab(_box_tab()) is False
    assert not [c for c in google.calls if c[0] != "GET"]
    assert "/values/'Pengetahuan'?" in google.calls[-1][1]  # every column was looked at, not only A:I
    # The list (wrongly) leaves the tab out: Google refuses to add it, and nothing else is sent.
    google = PretendGoogle(tabs={"Hari ini": 1})
    google.unlisted.add("Pengetahuan")
    assert GoogleSheet("sheet-1", google).create_tab(_box_tab()) is False
    assert not any("updateCells" in r for r in _requests(google))


def test_a_tab_without_one_filled_cell_is_filled():
    google = PretendGoogle(tabs={"Pengetahuan": 2}, values={"Pengetahuan": [["", ""], []]})
    assert GoogleSheet("sheet-1", google).create_tab(_box_tab()) is True
    assert not any("addSheet" in r for r in _requests(google))
    assert next(r for r in _requests(google) if "updateCells" in r)["updateCells"]["range"] == {"sheetId": 2}


def test_the_box_is_read_as_typed_and_the_task_tabs_as_before():
    google = PretendGoogle(tabs={"Hari ini": 1, "Pengetahuan": 2}, values={"Pengetahuan": [["Harga", "Rp50.000"], ["a"]]})
    sheet = GoogleSheet("sheet-1", google)
    assert sheet.read_as_typed(["Pengetahuan", "Knowledge"]) == {"Pengetahuan": [["Harga", "Rp50.000"], ["a"]]}
    gets = [url for _, url, _ in google.calls]
    assert len(gets) == 2 and "valueRenderOption=FORMATTED_VALUE" in gets[1] and "Hari ini" not in gets[1]
    sheet.read()
    assert "valueRenderOption=UNFORMATTED_VALUE" in google.calls[-1][1]


def test_statuses_of_a_round_go_in_one_request():
    google = PretendGoogle(tabs={"Pengetahuan": 2})
    sheet = GoogleSheet("sheet-1", google)
    sheet.touch_many("Pengetahuan", [(6, 2, "Terbaca ✓"), (9, 2, "")])
    assert len(google.calls) == 1
    method, url, body = google.calls[0]
    assert method == "POST" and url.endswith("/values:batchUpdate") and body == {"valueInputOption": "RAW", "data": [
        {"range": "'Pengetahuan'!C7", "values": [["Terbaca ✓"]]}, {"range": "'Pengetahuan'!C10", "values": [[""]]}]}
    sheet.touch_many("Pengetahuan", [])
    assert len(google.calls) == 1  # nothing to say: no request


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
