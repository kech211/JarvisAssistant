"""The real page: one Google Sheet, reached with a robot account.

Setup (see PAGE.md): a Google "service account" gets its own email address
and a key file. The owner shares the Sheet with that address as an editor.
The key file is a secret: it lives outside the repository and only its
path is given to Jarvis, in the environment.

  JARVIS_SHEET_ID        the long id in the Sheet's web address
  JARVIS_SHEET_KEY_FILE  path of the service-account key file (JSON)

This file only translates: grid in, Google requests out. What to draw and
what an edit means is decided elsewhere, and tested with the stand-in.
"""

from __future__ import annotations

import os
from datetime import date
from typing import Any, Callable
from urllib.parse import quote

from jarvis.page.model import (CHECKBOX, CHOICE, COLUMNS, DATE, HEADER, NOTE, SECTION, TAG_COL, TITLE, WARN, Cell,
                               Tab, Value)
from jarvis.page.sheet import Grid, SheetError

API = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
DAY_ZERO = date(1899, 12, 30)  # Google Sheets counts dates as days since this one
SPARE_ROWS = 5

Transport = Callable[[str, str, dict | None], dict]  # (method, url, json body) -> json reply


def _color(red: float, green: float, blue: float) -> dict:
    return {"red": red, "green": green, "blue": blue}


LOOKS: dict[str, dict] = {
    TITLE: {"textFormat": {"bold": True, "fontSize": 14}},
    HEADER: {"textFormat": {"bold": True}, "backgroundColor": _color(0.91, 0.92, 0.93)},
    SECTION: {"textFormat": {"bold": True, "fontSize": 11}, "backgroundColor": _color(1.0, 0.97, 0.88)},
    NOTE: {"textFormat": {"foregroundColor": _color(0.37, 0.39, 0.41)}},
    WARN: {"textFormat": {"foregroundColor": _color(0.70, 0.15, 0.12)}},
}
EDITABLE = _color(0.91, 0.94, 1.0)


def env_transport() -> Transport:
    """A transport that signs in with the key file named in the environment."""
    key_file = os.environ.get("JARVIS_SHEET_KEY_FILE", "").strip()
    if not key_file:
        raise SheetError("JARVIS_SHEET_KEY_FILE is not set (path of the service-account key file)")
    try:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account
    except ImportError:
        raise SheetError('the Google sign-in package is missing: pip install -e ".[page]"') from None
    session = AuthorizedSession(service_account.Credentials.from_service_account_file(key_file, scopes=[SCOPE]))

    def call(method: str, url: str, body: dict | None) -> dict:
        try:
            reply = session.request(method, url, json=body, timeout=30)
        except Exception as problem:  # network down, sign-in refused, ...
            raise SheetError(f"Google Sheets could not be reached: {problem!r}") from None
        if reply.status_code >= 400:
            raise SheetError(f"Google Sheets said {reply.status_code}: {reply.text[:300]}")
        return reply.json() if reply.content else {}
    return call


def _a1(tab: str, row: int | None = None, col: int | None = None) -> str:
    """'Tab name'!C4 for one cell, 'Tab name'!A:I for the whole tab."""
    name = "'" + tab.replace("'", "''") + "'"
    if row is None or col is None:
        return f"{name}!A:{chr(ord('A') + COLUMNS - 1)}"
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
    def __init__(self, spreadsheet_id: str | None = None, transport: Transport | None = None):
        self._id = spreadsheet_id or os.environ.get("JARVIS_SHEET_ID", "").strip()
        if not self._id:
            raise SheetError("JARVIS_SHEET_ID is not set (the id in the Sheet's web address)")
        self._call = transport or env_transport()

    def _tabs(self) -> dict[str, int]:
        """Tab name -> Google's id of that tab."""
        reply = self._call("GET", f"{API}/{self._id}?fields=sheets.properties(sheetId,title)", None)
        return {s["properties"]["title"]: s["properties"]["sheetId"] for s in reply.get("sheets", [])}

    def read(self) -> Grid:
        names = list(self._tabs())
        if not names:
            return {}
        ranges = "&".join("ranges=" + quote(_a1(name), safe="") for name in names)
        # UNFORMATTED keeps ticks as true/false; FORMATTED_STRING gives dates
        # in the cell's own format, which Jarvis sets to yyyy-mm-dd.
        reply = self._call("GET", f"{API}/{self._id}/values:batchGet?{ranges}&majorDimension=ROWS"
                                  "&valueRenderOption=UNFORMATTED_VALUE&dateTimeRenderOption=FORMATTED_STRING", None)
        grid: Grid = {}
        for name, block in zip(names, reply.get("valueRanges", [])):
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
            sheet_id = tabs[tab.name]
            requests.append({"updateSheetProperties": {
                "properties": {"sheetId": sheet_id,
                               "gridProperties": {"rowCount": len(tab.rows) + SPARE_ROWS, "columnCount": COLUMNS}},
                "fields": "gridProperties.rowCount,gridProperties.columnCount"}})
            # No end row or column: the whole tab. Cells not listed are emptied,
            # so nothing from an older drawing is left behind.
            requests.append({"updateCells": {
                "range": {"sheetId": sheet_id},
                "rows": [{"values": [cell_data(cell, col) for col, cell in enumerate(row)]} for row in tab.rows],
                "fields": "userEnteredValue,userEnteredFormat,dataValidation"}})
            requests.append({"updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": TAG_COL, "endIndex": TAG_COL + 1},
                "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}})
            for col, width in enumerate(tab.widths):
                if col != TAG_COL:
                    requests.append({"updateDimensionProperties": {
                        "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": col, "endIndex": col + 1},
                        "properties": {"pixelSize": width}, "fields": "pixelSize"}})
        # One request: Google applies all of it or none of it.
        self._call("POST", f"{API}/{self._id}:batchUpdate", {"requests": requests})

    def touch(self, tab: str, row: int, col: int, value: str) -> None:
        cell = quote(_a1(tab, row, col), safe="")
        self._call("PUT", f"{API}/{self._id}/values/{cell}?valueInputOption=RAW", {"values": [[value]]})
