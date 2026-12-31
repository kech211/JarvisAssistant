"""Draws the page as one HTML file, to look at the layout without Google.

It shows the same grid a Google Sheet would get. Ticking boxes here does
nothing: it is a picture, not the page.
"""

from __future__ import annotations

from html import escape

from jarvis.money import rupiah
from jarvis.page.model import CHECKBOX, CHOICE, DATE, HEADER, MONEY, NOTE, SECTION, TAG_COL, TITLE, WARN, Tab

STYLE = """
body{font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#202124;background:#f1f3f4;margin:16px}
h2{font-size:13px;margin:22px 0 0;display:inline-block;background:#fff;border:1px solid #dadce0;border-bottom:0;
   padding:6px 14px;border-radius:6px 6px 0 0;color:#188038}
table{border-collapse:collapse;background:#fff;table-layout:fixed}
td{border:1px solid #e0e0e0;padding:4px 6px;height:20px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
td.title{font-size:18px;font-weight:bold;border-color:#fff;overflow:visible}
td.header{background:#e8eaed;font-weight:bold}
td.section{font-weight:bold;font-size:14px;background:#fef7e0;overflow:visible}
td.note{color:#5f6368;border-color:#fff;overflow:visible}
td.warn{color:#b3261e;overflow:visible}
td.edit{background:#e8f0fe}
td.checkbox{text-align:center}
td.money{text-align:right}
.pill{background:#e8eaed;border-radius:8px;padding:1px 8px}
"""


def _cell(cell, width: int) -> str:
    classes = [cell.kind] + (["edit"] if cell.editable else [])
    if cell.kind == CHECKBOX:
        inner = "☑" if cell.value else "☐"
    elif cell.kind == CHOICE and cell.editable:
        inner = f'<span class="pill">{escape(str(cell.value)) or "&nbsp;"} ▾</span>'
    elif cell.kind == MONEY and str(cell.value).isdigit():
        inner = rupiah(int(cell.value))
    else:
        inner = escape(str(cell.value))
    return f'<td class="{" ".join(classes)}" style="width:{width}px;max-width:{width}px">{inner}</td>'


def to_html(page: list[Tab], title: str = "Jarvis page preview") -> str:
    parts = [f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{escape(title)}</title>"
             f"<style>{STYLE}</style></head><body>"]
    for tab in page:
        parts.append(f"<h2>{escape(tab.name)}</h2><table>")
        for row in tab.rows:
            cells = [_cell(cell, tab.widths[col] if col < len(tab.widths) else 100)
                     for col, cell in enumerate(row) if col != TAG_COL]
            parts.append("<tr>" + "".join(cells) + "</tr>")
        parts.append("</table>")
    parts.append("</body></html>")
    return "".join(parts)
