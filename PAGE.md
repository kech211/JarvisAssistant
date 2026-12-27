# The owner's page ("captain's seat")

One Google Sheet, for the owner only. Its first tab answers one question:
what needs me today? It shows the tasks of every business, and the owner
can tick things off there. Code: `jarvis/page/`. Tests: `tests/page/`.

Nothing in `jarvis/page/` calls a model, and nothing in it sends a WhatsApp
message.

## What the page shows

| Tab | What is on it |
|---|---|
| Hari ini (Today) | Jarvis status (with "down since" when not connected), AI cost, last backup, a short summary per business, page problems of the last day, then open tasks that are late, due today, pushed today or silent, then routine duties ("🔁 Rutin"), then "maybe a task?" |
| Semua tugas (All tasks) | Every open task, routine duties last |
| Selesai (Done) | Tasks closed in the last 7 days, with a "reopen" box |
| Catatan Jarvis (Jarvis notes) | Everything Jarvis could not do in the last 14 days |

The blue cells are the owner's: **done**, **push today**, **PIC** (owner of
the task), **deadline**, **task or not** for a "maybe", and **reopen**.
Everything else is drawn by Jarvis and is redrawn if changed.

## Routine duties

A business can have a list of routine duties in `routines.json` in its
folder (see DESIGN.md). Every sync round the page asks
`jarvis.routines.ensure_routines` to make today's duties, for each business,
after the owner's edits are saved and before the page is drawn. So a duty is
on the page on its day even when nobody chats. This is fixed code. It calls
no model and sends nothing to WhatsApp. A problem with one business is
logged and does not stop the page or the other businesses.

A routine duty is an ordinary open task. The page only shows it in a
different place:

- On the first tab, open routine duties have their own section "🔁 Rutin",
  after late, due today, pushed and silent, and before "maybe a task?".
  They are left out of late, due today and silent, so daily duties never
  bury real tasks. The "Keterangan" column still says "hari ini" or
  "telat 2 hari".
- A routine duty the owner pushed shows under "pushed today" only, not
  twice.
- "Nothing urgent today" shows only when no section shows at all. A page
  with only routine duties does not say it.
- On "Semua tugas" routine duties come after the other open tasks.
- The rows are the same blue rows as any task. Done, push, PIC and deadline
  work the same way, with the same history. A closed duty is on "Selesai"
  and can be reopened.
- In the summary line a routine duty counts as "still open", but not as
  late or silent.

A duty that was still open when its next turn came is cancelled and noted
as "rutin terlewat" on "Catatan Jarvis". A `routines.json` that cannot be
read is noted as "daftar rutin tidak terbaca". A business without the file
gets the same page as before.

Words are in `jarvis/page/config.py` (`WORDS`), Indonesian by default. The
numbers (silent after 3 days and so on) are in `PageConfig` and can be set
in an optional `"page"` block of `settings.json`:

```json
{"page": {"language": "id", "silent_after_days": 3, "recent_done_days": 7}}
```

## The rules of the sync

1. **The task store is the truth.** The page is redrawn from the store every
   round. Nothing is ever read from the page except the owner's edits.
2. **An edit is a cell that differs from what Jarvis drew.** Every task row
   has a hidden first column with a small tag: which business and task the
   row is, what Jarvis drew in the blue cells, and what the store held at
   that moment (the "base"). A row only counts when its tag and its visible
   business and task agree, so a sorted, copied or half-pasted sheet can
   never put one task's edit on another task. Sorting harms nothing, but
   Jarvis draws the page in its own order again at the next round. A deleted
   or damaged row is simply drawn again. Tabs Jarvis did not make are left
   alone.
3. **Each edit is judged per task and per field:**
   - the store already holds what the owner wants: nothing happens;
   - the store still holds the base value: the edit is saved, through the
     same `change_task` the chat uses, with a history line by
     "`<owner> (page)`", so it can be undone like any other change;
   - the store has moved on (somebody changed the same thing in the chat
     meanwhile): **the store stays**, the cell goes back, and a line on the
     first tab tells the owner what happened. He can redo the edit.
4. **Changes to different fields never clash.** The owner pushes a task
   while the chat changes its deadline: both stay.
5. **An entry Jarvis cannot use is refused out loud**: an owner who is not a
   member of that business, a deadline that is not a date, two different
   answers for one task on two tabs. The store is not changed and the first
   tab says why.
6. **No edit is saved twice, and a change of mind is respected.** If the
   Sheet cannot be redrawn after an edit was saved, the old tick is still
   sitting there next round. Each history line remembers which drawing of
   the page the edit came from, so Jarvis knows the tick is already saved.
   If the owner unticks it, or types a second value, before the redraw, that
   is saved too.
7. **Jarvis does not write over a page that is being edited.** Right before
   writing it looks once more; if anything moved, it starts the round again
   with the new edits (three tries, then it waits for the next round). A
   Google Sheet offers no lock from outside, so a tick made in the fraction
   of a second between that last look and the write can still be lost. The
   owner would see the tick vanish and tick again. Nothing in the store is
   harmed.
8. **Businesses stay apart.** Each row is handled through the store handle
   of the business named in its tag, and only that business's members are
   accepted as owners. A row cannot reach a task of another business.
9. **"Push today" is for today.** A push switched on before today is
   switched off at the first round after midnight (business time). Turn this
   off with `"push_lasts_until_midnight": false`.

Page problems are written to the store's `attention` list with the kinds
`page_conflict` and `page_rejected_edit`.

## The knowledge box

A fifth tab, "Pengetahuan" ("Knowledge" in English), is where the owner
types what Jarvis should know: one row = one thing (a price that changed,
today's stock, a new rule). The SOP expert sees the rows next to the
business's documents within about a minute. No commit and no restart.

| A: Topik | B: Yang perlu Jarvis tahu | C: Status (diisi Jarvis) | D: Bisnis |
|---|---|---|---|

- **The owner's text is the original.** Unlike the task tabs, this tab is
  never redrawn, cleared or written over. Jarvis makes it once, when it does
  not exist (title, three lines of how-to, the header row, one example row,
  empty rows up to 200), or fills it when it exists without a single filled
  cell. The call used for that cannot write over a filled tab. After that
  Jarvis only sets status cells in column C, all of a round in one request,
  and only where a cell does not already say the right thing.
- The tab is found under either language's name, so changing the page
  language never makes a second box.
- The cells of the tab Jarvis makes are plain text, and the tab is read as
  it is shown, so "08123" or "Rp50.000" arrive as typed. In a tab or in rows
  the owner made himself, a cell Google treats as a number arrives the way
  Google shows it ("8123"): format such cells as plain text.
- Before sending statuses Jarvis looks at the tab once more and sends none
  if anything moved. A row or column inserted in the second between that
  look and the request can still get a status in the wrong cell; the next
  round corrects the statuses.
- Requests to Google per round (every 30 seconds): 2 reads for the task
  tabs and 2 for the box when nothing changed; a round with edits and new
  statuses stays under about 17 reads and 3 writes. Google allows 60 of
  each per minute.
- Rows are the ones below the header row ("Topik" in column A, looked for in
  the first 10 rows, so the lines above it may be deleted). With no header
  row Jarvis reads nothing, writes nothing and keeps what it knew.
- Status says what happened to the row: "Terbaca ✓" (used), "Kosong: isi
  kolom B", "Terlalu panjang: maksimal 600 huruf", "Kotak penuh: belum
  terbaca", "Isi kolom Bisnis: ..." or "Contoh, tidak dipakai" (a topic that
  starts with "Contoh" or "Example" is never used).
- Column D is only needed with more than one business: the business key or
  name. A row goes to that business and to no other.
- Emptying or deleting a row makes Jarvis forget it at the next round.
- Sizes are the caps `max_box_row_chars` (600, topic and text of one row)
  and `max_box_chars` (4000, all used rows of one business) in
  `settings.json`. A row is used whole or not at all. The page program
  reads the caps when it starts.
- Anything in the box can be repeated to anyone in the group, so no private
  figures or secrets. Where a row and an older document disagree, Jarvis
  answers from the row and says that the document differs.
- Rows are stored in the `box_notes` table; only the SOP expert's prompt
  gets them (`{{box}}` in `prompts/sop_expert.md`, rules in
  `prompts/parts/box.md`). With an empty box that prompt is unchanged.

## Try it without Google

```
python -m jarvis.page preview --demo --businesses tests/fixtures/businesses --out page.html
```

Open `page.html` in a browser. It is a picture of the layout with pretend
tasks; ticking there does nothing.

## Connect a real Google Sheet

Jarvis reaches the Sheet with a robot account (Google calls it a "service
account"). It can only open Sheets that were shared with it.

1. The owner makes a new, empty Google Sheet in his own Google account.
2. In Google Cloud Console (any Google account): make a project, switch on
   the **Google Sheets API**, make a **service account**, and download a
   **JSON key** for it. The service account has an email address ending in
   `iam.gserviceaccount.com`.
3. Share the Sheet with that email address as **Editor**. Share it with
   nobody else: the page is for the owner only.
4. On the machine that runs Jarvis, put the key file outside the repository
   (the `local/` folder is ignored by git) and set:

   ```
   export JARVIS_SHEET_ID=<the long id in the Sheet's web address>
   export JARVIS_SHEET_KEY_FILE=/path/to/local/sheet-key.json
   pip install -e ".[page]"
   python -m jarvis.page check          # can Jarvis open it?
   python -m jarvis.page sync --once    # draw the page once
   python -m jarvis.page sync --every 30 --db data/jarvis.db
   ```

Set the Sheet's language and region to Indonesia (File, Settings), so a
typed "31/1" is read as 31 January and not as a month and day swapped.

On a server that is set up through environment variables only (no terminal,
no files), paste the whole contents of the key file into
`JARVIS_SHEET_KEY_JSON` instead of naming a file. `JARVIS_SHEET_ID` may be
the Sheet's whole web address.

With the settings missing, `sync --every` prints one line and waits, so a
server that restarts stopped programs does not spin.

Before real tasks go in: in the Sheet's Share box set "General access" to
**Restricted**, with only the owner and the service account as editors.

**The key file is a secret.** Never paste it into a chat, never commit it.
Anyone holding it can read and change the Sheet. If it leaks, delete the key
in Google Cloud Console and make a new one.

Proven on a real Sheet so far (23 Dec 2026): signing in, drawing all four
tabs, and the "page checked" time moving each round. Not yet proven there:
an edit made in the Sheet reaching the task store.

## Connection status

The first tab says whether Jarvis is connected to WhatsApp. The page reads
that from a small file the WhatsApp side keeps fresh, named with
`--connection-file`:

```json
{"connected": true, "at": "2027-01-05T10:00:00+07:00"}
```

The WhatsApp connection writes this file itself, as `connection.json` next
to the task store (`data/connection.json` for `--db data/jarvis.db`). Extra
keys in it are ignored.

For two minutes after a restart the page says "just started" instead of
"not connected". With `"state": "listening_only"` it says connected, reading
only. The sync writes one log line when it first works and again after any
trouble has passed, so a quiet log means all is well.

No file: "not connected yet". A file older than five minutes counts as not
connected, so a crashed connection never looks healthy.

## The alarm rows

Right under "Halaman dicek" the first tab has rows that are hard to miss
when something is wrong. They come from one read-only look,
`jarvis.health.read_health` (the same look the guard mails from, see
`docs/whatsapp-connection.md`), taken at most once a minute.

| Row | Normal | In the red warning style |
|---|---|---|
| Jarvis | 🟢 terhubung | "🔴 TIDAK terhubung ke WhatsApp. Terputus sejak 26-12 14:21, sudah 3 jam. Pesan selama itu tidak terbaca" |
| Biaya AI | "~$1.00 dari $4.00" (rounded, see below) | from 80% of the limit, to the cent: "$3.40 dari $4.00 (85%)"; at the limit: "(BATAS TERCAPAI)" |
| (one row per business that has a limit of its own) | "Alpha: ~$0.40 dari $2.00" | the same, per business |
| Cadangan | "terakhir berhasil 5 Jan 03:00" | "BELUM ADA", "TERLAMBAT: ..." (older than 36 hours), "GAGAL: ...", or "(salinan lewat email gagal)" |

- "Halaman dicek" stays the fourth row; the new rows come after it, so the
  one-cell heartbeat (`HEARTBEAT_ROW`, `HEARTBEAT_COL`) is where it was.
- "Since when" shows only while the status line itself says not connected
  (not while connected, and not in the two minutes after a restart).
- The duration moves in big steps (under an hour: ten-minute steps; then
  whole hours; from two days: whole days), so a long outage rewrites the
  Sheet about once an hour and not every round.
- Spending moves in big steps too while all is well: the nearest 10
  cents, or the nearest 5% of the limit when that is the bigger step
  ($4.00 limit: 20-cent steps), marked with "~". Every model call moves
  the real figure by a cent or so; shown to the cent, the row would
  rewrite the Sheet all day. From the 80% warning on it is exact.
- The rows hold times and numbers only. Nothing from a chat.
- When a look fails (the data file is busy for a moment), the last good
  look stays on the page for up to five minutes, so the rows do not vanish
  and come back. After that, or when a row cannot be drawn, the page is
  drawn exactly as before these rows existed. The rows can never stop the
  page.
- The look opens the data file read-only. It never changes it.
- The words are in `WORDS` (`down_since`, `spending`, `backup` and the keys
  next to them), in both languages.

## Not built yet

- Adding a task from the page (tasks come from the chat).
- "Knowledge to approve" and repeating duties: the store has no place for
  them yet.
- An evening summary written by the model. Today's summary is counted from
  the task history, with no model call.
