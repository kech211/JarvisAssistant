"""The real page: one Google Sheet, reached with a robot account.

Setup (see PAGE.md): a Google "service account" gets its own email address
and a key file. The owner shares the Sheet with that address as an editor.
The key file is a secret: it lives outside the repository and only its
path is given to Jarvis, in the environment.

  JARVIS_SHEET_ID        the Sheet's web address, or the long id inside it
  JARVIS_SHEET_KEY_FILE  path of the service-account key file (JSON), or
  JARVIS_SHEET_KEY_JSON  the contents of that file, where no file can be placed

This file only translates: grid in, Google requests out. What to draw and
what an edit means is decided elsewhere, and tested with the stand-in.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
from datetime import date
from typing import Any, Callable
from urllib.parse import quote

from jarvis.page.model import (CHECKBOX, CHOICE, COLUMNS, DATE, HEADER, MONEY, NOTE, SECTION, TAG_COL, TITLE, TYPED,
                               WARN, Cell, Tab, Value)
from jarvis.page.sheet import Grid, SheetError

API = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
DAY_ZERO = date(1899, 12, 30)  # Google Sheets counts dates as days since this one
SPARE_ROWS = 5
UNKNOWN_WIDTH = 26  # A:Z, the widest range `_a1` can name; stands for "the grid's width is not known"

Transport = Callable[[str, str, dict | None], dict]  # (method, url, json body) -> json reply


def _color(red: float, green: float, blue: float) -> dict:
    return {"red": red, "green": green, "blue": blue}


LOOKS: dict[str, dict] = {
    TITLE: {"textFormat": {"bold": True, "fontSize": 14}},
    HEADER: {"textFormat": {"bold": True}, "backgroundColor": _color(0.91, 0.92, 0.93)},
    SECTION: {"textFormat": {"bold": True, "fontSize": 11}, "backgroundColor": _color(1.0, 0.97, 0.88)},
    NOTE: {"textFormat": {"foregroundColor": _color(0.37, 0.39, 0.41)}},
    WARN: {"textFormat": {"foregroundColor": _color(0.70, 0.15, 0.12)}},
    # Plain text: "08123" stays "08123" instead of becoming the number 8123.
    TYPED: {"numberFormat": {"type": "TEXT"}, "wrapStrategy": "WRAP", "verticalAlignment": "TOP"},
}
EDITABLE = _color(0.91, 0.94, 1.0)


def key_from_env() -> dict | str:
    """The robot account's key: its contents from JARVIS_SHEET_KEY_JSON (for a
    server set up through environment variables only), else the path in
    JARVIS_SHEET_KEY_FILE. The contents may be pasted as they are in the
    downloaded file, or as one line of base64 (optionally gzipped first):
      gzip -c key.json | base64 | tr -d '[:space:]'
    """
    pasted = os.environ.get("JARVIS_SHEET_KEY_JSON", "").strip()
    if pasted:
        try:
            if pasted.startswith("{"):
                text = pasted
            else:
                packed = base64.b64decode(pasted, validate=True)
                # Gzipped first saves a third of the room, which matters where
                # all environment variables together have a size limit.
                text = (gzip.decompress(packed) if packed[:2] == b"\x1f\x8b" else packed).decode("utf-8")
            info = json.loads(text, strict=False)  # strict=False: line breaks inside the pasted key are fine
        except (ValueError, UnicodeDecodeError, OSError, EOFError):
            info = None
        if not isinstance(info, dict) or not {"client_email", "private_key"} <= set(info):
            # Never show any part of the value: it is a secret.
            raise SheetError("JARVIS_SHEET_KEY_JSON is not a service-account key file (paste the whole file)")
        return info
    key_file = os.environ.get("JARVIS_SHEET_KEY_FILE", "").strip()
    if not key_file:
        raise SheetError("neither JARVIS_SHEET_KEY_JSON (the key file's contents) nor JARVIS_SHEET_KEY_FILE "
                         "(its path) is set")
    return key_file


def sheet_id_from(text: str) -> str:
    """The Sheet's id, also when the whole web address was given."""
    text = text.strip()
    return text.split("/d/", 1)[1].split("/", 1)[0] if "/d/" in text else text


def env_transport() -> Transport:
    """A transport that signs in with the key named in the environment."""
    key = key_from_env()
    try:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account
    except ImportError:
        raise SheetError('the Google sign-in package is missing: pip install -e ".[page]"') from None
    try:
        made = service_account.Credentials
        signed_in = (made.from_service_account_info(key, scopes=[SCOPE]) if isinstance(key, dict)
                     else made.from_service_account_file(key, scopes=[SCOPE]))
    except Exception as problem:
        raise SheetError(f"the service-account key could not be used ({type(problem).__name__})") from None
    session = AuthorizedSession(signed_in)

    def call(method: str, url: str, body: dict | None) -> dict:
        try:
            reply = session.request(method, url, json=body, timeout=30)
        except Exception as problem:  # network down, sign-in refused, ...
            raise SheetError(f"Google Sheets could not be reached: {problem!r}") from None
        if reply.status_code >= 400:
            raise SheetError(f"Google Sheets said {reply.status_code}: {reply.text[:300]}")
        return reply.json() if reply.content else {}
    return call


def _a1(tab: str, row: int | None = None, col: int | None = None, whole: bool = False,
        columns: int = COLUMNS) -> str:
    """'Tab name'!C4 for one cell, 'Tab name'!A:I for the columns Jarvis
    uses (`columns` of them), 'Tab name' alone (`whole`) for every cell of the tab."""
    name = "'" + tab.replace("'", "''") + "'"
    if whole:
        return name
    if row is None or col is None:
        return f"{name}!A:{chr(ord('A') + columns - 1)}"
    return f"{name}!{chr(ord('A') + col)}{row + 1}"


def _plain(value: Any) -> Value:
    """A value as Google returns it -> text or a tick."""
    if isinstance(value, bool):
        return value
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def cell_data(cell: Cell, col: int) -> dict:
    """One cell in Google's words: value, look, and what may be typed there."""
    data: dict[str, Any] = {}
    look = dict(LOOKS.get(cell.kind, {}))
    if cell.editable:
        look["backgroundColor"] = EDITABLE
    if cell.kind == CHECKBOX:
        data["userEnteredValue"] = {"boolValue": bool(cell.value)}
        data["dataValidation"] = {"condition": {"type": "BOOLEAN"}}
    elif cell.kind == DATE:
        look["numberFormat"] = {"type": "DATE", "pattern": "yyyy-mm-dd"}
        look["horizontalAlignment"] = "LEFT"
        data["dataValidation"] = {"condition": {"type": "DATE_IS_VALID"}, "strict": False}
        if cell.value:
            try:
                data["userEnteredValue"] = {"numberValue": (date.fromisoformat(str(cell.value)) - DAY_ZERO).days}
            except ValueError:
                data["userEnteredValue"] = {"stringValue": str(cell.value)}
    elif cell.kind == MONEY:
        # A real number, so the owner can sum and filter. With the Sheet's
        # region set to Indonesia the pattern shows 1250000 as Rp1.250.000.
        look["numberFormat"] = {"type": "NUMBER", "pattern": '"Rp"#,##0'}
        if cell.value != "":
            try:
                data["userEnteredValue"] = {"numberValue": int(str(cell.value))}
            except ValueError:
                data["userEnteredValue"] = {"stringValue": str(cell.value)}
    else:
        if cell.value != "":
            data["userEnteredValue"] = {"stringValue": str(cell.value)}
        if cell.kind == CHOICE and cell.editable and cell.choices:  # Google refuses an empty list
            data["dataValidation"] = {
                "condition": {"type": "ONE_OF_LIST",
                              "values": [{"userEnteredValue": choice} for choice in cell.choices]},
                "showCustomUi": True, "strict": False}
    if col == TAG_COL:
        look["wrapStrategy"] = "CLIP"
    if look:
        data["userEnteredFormat"] = look
    return data


class GoogleSheet:
    def __init__(self, spreadsheet_id: str | None = None, transport: Transport | None = None,
                 wide: dict[str, int] | None = None):
        """`wide`: tab name -> number of columns, for tabs wider than the
        usual nine (the expenses tab). Such a tab is read at that width;
        every other tab is read exactly as before."""
        self._wide = {name: columns for name, columns in (wide or {}).items() if columns > COLUMNS}
        self._id = sheet_id_from(spreadsheet_id or os.environ.get("JARVIS_SHEET_ID", ""))
        if not self._id:
            raise SheetError("JARVIS_SHEET_ID is not set (the id in the Sheet's web address)")
        self._call = transport or env_transport()

    def _tabs(self, widths: dict[str, int] | None = None) -> dict[str, int]:
        """Tab name -> Google's id of that tab. `widths`, when given, is
        filled with tab name -> number of columns of its grid, for the tabs
        Google says it for; asking for it is one more field in the request."""
        fields = "sheetId,title" if widths is None else "sheetId,title,gridProperties.columnCount"
        reply = self._call("GET", f"{API}/{self._id}?fields=sheets.properties({fields})", None)
        sheets = reply.get("sheets") if isinstance(reply, dict) else None
        if not sheets:
            # A spreadsheet always has a tab. "None" is a broken answer, and
            # believing it would make every tab look missing.
            raise SheetError("Google did not say which tabs the Sheet has")
        if widths is not None:
            for s in sheets:
                grid = s["properties"].get("gridProperties")
                count = grid.get("columnCount") if isinstance(grid, dict) else None
                if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                    widths[s["properties"]["title"]] = count
        return {s["properties"]["title"]: s["properties"]["sheetId"] for s in sheets}

    def read(self) -> Grid:
        # A range wider than a tab's grid may be refused, and the expenses tab drawn by an
        # earlier version is narrower than what is read now (only `write` widens it). So with
        # a wide tab the width of every grid is asked for too, and no tab is read past it.
        # With no wide tab nothing is asked for and every request is as it always was.
        widths: dict[str, int] | None = {} if self._wide else None
        names = list(self._tabs(widths))
        if not names:
            return {}
        ranges = "&".join("ranges=" + quote(_a1(name, columns=min(
            self._wide.get(name, COLUMNS), (widths or {}).get(name, UNKNOWN_WIDTH))), safe="") for name in names)
        # UNFORMATTED keeps ticks as true/false; FORMATTED_STRING gives dates
        # in the cell's own format, which Jarvis sets to yyyy-mm-dd.
        reply = self._call("GET", f"{API}/{self._id}/values:batchGet?{ranges}&majorDimension=ROWS"
                                  "&valueRenderOption=UNFORMATTED_VALUE&dateTimeRenderOption=FORMATTED_STRING", None)
        grid: Grid = {}
        blocks = reply.get("valueRanges", [])
        if len(blocks) != len(names):
            # A tab left out here would look like a tab that does not exist.
            raise SheetError(f"Google answered for {len(blocks)} of {len(names)} tabs")
        for name, block in zip(names, blocks):
            rows = [[_plain(v) for v in row] for row in block.get("values", [])]
            grid[name] = [row + [""] * (COLUMNS - len(row)) for row in rows]
        return grid

    def write(self, page: list[Tab]) -> None:
        tabs = self._tabs()
        missing = [tab.name for tab in page if tab.name not in tabs]
        if missing:
            reply = self._call("POST", f"{API}/{self._id}:batchUpdate", {"requests": [
                {"addSheet": {"properties": {"title": name}}} for name in missing]})
            for made in reply.get("replies", []):
                properties = made["addSheet"]["properties"]
                tabs[properties["title"]] = properties["sheetId"]
        requests: list[dict] = []
        for tab in page:
            requests += self._drawing(tab, tabs[tab.name])
        # One request: Google applies all of it or none of it.
        self._call("POST", f"{API}/{self._id}:batchUpdate", {"requests": requests})

    @staticmethod
    def _drawing(tab: Tab, sheet_id: int) -> list[dict]:
        """The requests that make the tab with this id show `tab`."""
        requests: list[dict] = [{"updateSheetProperties": {
            "properties": {"sheetId": sheet_id,
                           "gridProperties": {"rowCount": len(tab.rows) + SPARE_ROWS, "columnCount": tab.columns}},
            "fields": "gridProperties.rowCount,gridProperties.columnCount"}}]
        # No end row or column: the whole tab. Cells not listed are emptied,
        # so nothing from an older drawing is left behind.
        requests.append({"updateCells": {
            "range": {"sheetId": sheet_id},
            "rows": [{"values": [cell_data(cell, col if tab.tag_column else -1) for col, cell in enumerate(row)]}
                     for row in tab.rows],
            "fields": "userEnteredValue,userEnteredFormat,dataValidation"}})
        if tab.tag_column:
            requests.append({"updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": TAG_COL, "endIndex": TAG_COL + 1},
                "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}})
        for col, width in enumerate(tab.widths):
            if col != TAG_COL or not tab.tag_column:
                requests.append({"updateDimensionProperties": {
                    "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": col, "endIndex": col + 1},
                    "properties": {"pixelSize": width}, "fields": "pixelSize"}})
        return requests

    def read_as_typed(self, names: list[str]) -> Grid:
        """Those of the named tabs that exist, with every cell as the text
        the owner sees in it (a price stays "Rp50.000", not 50000)."""
        tabs = self._tabs()
        have = [name for name in names if name in tabs]
        grid: Grid = {}
        for name in have:
            reply = self._call("GET", f"{API}/{self._id}/values/{quote(_a1(name), safe='')}?majorDimension=ROWS"
                                      "&valueRenderOption=FORMATTED_VALUE", None)
            grid[name] = [["" if v is None else str(v) for v in row] for row in reply.get("values", [])]
        return grid

    def create_tab(self, tab: Tab) -> bool:
        """Make a tab that is not there yet and fill it. This can never write
        over anything: the tab is added first, and only the tab Google just
        added (by the id in its answer) is filled. When Google says a tab of
        that name exists, nothing is done and the answer is False. The one
        exception: a tab of that name with not a single filled cell (made
        earlier, when the filling failed) is filled now."""
        tabs = self._tabs()
        if tab.name in tabs:
            reply = self._call("GET", f"{API}/{self._id}/values/{quote(_a1(tab.name, whole=True), safe='')}"
                                      "?valueRenderOption=FORMATTED_VALUE", None)
            if any(v not in ("", None) for row in reply.get("values", []) for v in row):
                return False
            sheet_id = tabs[tab.name]
        else:
            try:
                reply = self._call("POST", f"{API}/{self._id}:batchUpdate", {"requests": [
                    {"addSheet": {"properties": {"title": tab.name}}}]})
            except SheetError as problem:
                if "already exists" in str(problem):
                    return False
                raise
            try:
                sheet_id = reply["replies"][0]["addSheet"]["properties"]["sheetId"]
            except (KeyError, IndexError, TypeError):
                raise SheetError("Google did not say which tab it added") from None
        self._call("POST", f"{API}/{self._id}:batchUpdate", {"requests": self._drawing(tab, sheet_id)})
        return True

    def touch_many(self, tab: str, cells: list[tuple[int, int, str]]) -> None:
        """Change these cells (row, column, value) of one tab in one request."""
        if cells:
            self._call("POST", f"{API}/{self._id}/values:batchUpdate", {"valueInputOption": "RAW", "data": [
                {"range": _a1(tab, row, col), "values": [[value]]} for row, col, value in cells]})

    def touch(self, tab: str, row: int, col: int, value: str) -> None:
        cell = quote(_a1(tab, row, col), safe="")
        self._call("PUT", f"{API}/{self._id}/values/{cell}?valueInputOption=RAW", {"values": [[value]]})
