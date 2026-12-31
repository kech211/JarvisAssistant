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
| Pengeluaran (Expenses) | Only when a business has the "expenses" feature: totals, then the expenses of this month and last month. See "The expenses tab" |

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
{"page": {"language": "id", "silent_after_days": 3, "recent_done_days": 7, "max_expense_rows": 300}}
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

## The expenses tab

A sixth tab, "Pengeluaran" ("Expenses" in English), shows the expense book
of every business that switched the "expenses" feature on (DESIGN.md,
"Expenses"). Code: `jarvis/page/expenses.py`.

**With no such business the page is exactly what it was before this tab
existed**: the same tabs, the same cells, the same requests to Google, one
for one. `tests/page/test_no_expense_identity.py` holds that against a
snapshot written from the commit before the tab
(`tests/fixtures/snapshots/page_without_expenses.json`).

Jarvis owns this tab: it is redrawn from the store like the four task
tabs, in the same single write. Top to bottom:

```
Pengeluaran
Diisi Jarvis dari chat. Centang "Batal" kalau sebuah catatan salah: ...

Demo Teknik Pendingin
            Hari ini                 Rp475.000    2 catatan
            Minggu ini               Rp571.000    3 catatan
            Bulan ini (Jan)          Rp916.000    5 catatan
            Bulan lalu (Des)         Rp1.600.000  3 catatan
            Bulan ini per kategori
            bahan                    Rp470.000    2 catatan
            upah                     Rp300.000    1 catatan
            Bulan ini per pembayar
            Rini                     Rp725.000    2 catatan
            Bayu                     Rp95.000     2 catatan
            Belum diganti
            Rini                     Rp1.975.000  3 catatan

Daftar bulan ini dan bulan lalu (yang lebih lama hanya kalau belum diganti)
Tanggal | Keterangan     | Jumlah    | Kategori | Dibayar oleh | Dibayar ke        | Cara     | Catatan | ID | Batal | Diganti ke | Sudah diganti | Bisnis
5 Jan   | Kabel 50 meter | Rp425.000 | bahan    | Rini         | Toko Listrik Maju | transfer |         | E2 | [ ]   | Rini       | [ ]           |
5 Jan   | Bensin motor   | Rp50.000  | transport| Bayu         | SPBU              | tunai    |         | E1 | [ ]   |            |               |
27 Des  | Sewa tangga    | Rp150.000 | alat     | Joko         |                   | transfer |         | E6 | [ ]   | Joko       | ✓ 27 Des      |
```

- One block per business with the feature: today, this week (Monday to
  Sunday), this month, last month, each with the total and the number of
  entries; then this month per category and per payer, largest first. An
  entry without a category counts under "lainnya", one without a payer
  under "(tidak dicatat)". The totals are text, so they read
  "Rp1.250.000" whatever the Sheet's region is.
- "Today" and the months are the business's own: a business in Makassar is
  in the new month an hour before one in Jakarta.
- "Belum diganti" (only when somebody is owed): one line per member who
  paid with their own money and was not paid back yet, with the sum and the
  number of entries, largest first. It counts the whole book, not this
  month only, and never a void entry (DESIGN.md, "Reimbursement").
- "Diganti ke" names the member who is owed the entry back; empty when
  nobody is. "Sudah diganti" is a blue tick box only on a row that is
  still owed. A row that was paid back shows the day instead ("✓ 28 Des",
  the business's own day): a tick box in a Sheet can always be clicked, so
  a set one that must not be changed is written as text. A row nobody is
  owed for has an empty cell there.
- The list holds this month and last month, plus older entries that are
  still owed (so they can be ticked), newest day first, and within a
  day the entry written last first. At most `max_expense_rows` rows (300,
  in the `"page"` block of settings.json); when more exist, a line says
  how many are not shown. The totals always count every entry.
- "Jumlah" is a real number with the format `"Rp"#,##0`, so the owner can
  sum or filter it. It shows as Rp1.250.000 when the Sheet's region is
  Indonesia (File, Settings), and as Rp1,250,000 with a US region.
- "Bisnis" is filled only when the page shows more than one business.
- Void expenses are not listed and not counted.
- The first tab gets one line under the summary of each such business:
  "Pengeluaran hari ini: Rp…, bulan ini: Rp…".
- The tab is 14 columns wide (the others are 9; it was 12 before the two
  reimbursement columns). `python -m jarvis.page` tells the Google Sheet
  reader so (`GoogleSheet(wide=...)`, from `EXPENSE_COLUMNS` in
  model.py), which changes the range read for this one tab only: `A:N`.
  No tab is read wider than its grid: with a wide tab, the request that
  lists the tabs also asks each tab's `gridProperties.columnCount`, and
  the range is the smaller of the two (a tab Google gives no width for is
  read as before; with no wide tab the request is unchanged). So the
  first round after the change reads the 12-column tab at `A:L`,
  finds it different from what it would draw, and redraws it 14 wide in
  the usual single write; the round after reads `A:N`. A tick the owner put on a 12-column row just
  before is still read: such a row's tag has no `"cols"` in its base, so
  its "Bisnis" cell is looked for where it stood then.

**The first blue cell: "Batal".** Ticking it voids the expense. It goes
through the same machinery as a task edit: the hidden tag (with
`"k":"expense"`; a task tag is written as before) names the business and
the expense and remembers the entry's `updated_at` at the time of drawing.

- The expense is void already: nothing happens.
- The expense is as it was drawn: it is voided through `change_expense`,
  action `void_expense`, by "`<owner> (page)`", source `page:<draw id>`.
- The expense was changed in the chat after the row was drawn (a corrected
  amount, say): it is **not** voided, the box is emptied, and the first tab
  says so (`page_conflict`). The owner can tick again.
- Something other than a tick in the cell is refused out loud
  (`page_rejected_edit`).
- A row whose expense no longer exists is reported (`page_rejected_edit`)
  only when its box was ticked; a row left alone needs no note.
- A row counts only when its tag and its "ID" cell agree (and its "Bisnis"
  cell, with more than one business), and only for a business with the
  feature.
- A void cannot be undone from the page: unticking does nothing. The chat
  cannot undo one either; the entry is written again.

**The second blue cell: "Sudah diganti".** Ticking it marks the expense
as paid back, through the same machinery (the tag names the cell with the
meaning `reimbursed`; only a row that is still owed has it).

- The expense is paid back already (the chat, or this page a round ago):
  nothing happens.
- The expense is as it was drawn: `reimbursed_at` becomes the time of that
  round, through `change_expense`, action `reimburse_expense`, by
  "`<owner> (page)`", source `page:<draw id>`. The row is redrawn with the
  day instead of the box, and the entry leaves "Belum diganti". It still
  counts as spent.
- The expense was changed in the chat after the row was drawn (another
  amount, another payer, "pakai uang toko"): it is **not** marked, the box
  is emptied, and the first tab says so (`page_conflict`). The owner can
  tick again.
- "Batal" and "Sudah diganti" ticked on one row: the expense is voided and
  nothing more (a void expense is owed to nobody).
- A change this page itself saved from the same drawing (the redraw after
  it failed) is not "changed in the chat": a second tick on that old row
  is judged as if the row were fresh.
- Something other than a tick is refused out loud (`page_rejected_edit`).
- It cannot be undone from the page: unticking does nothing. The chat can
  ("eh belum diganti ding").

When the feature is switched off again, the tab stays in the Sheet as it
was last drawn and is no longer read or redrawn; delete it by hand. If the
expense book cannot be read in some round, the task tabs are drawn without
it and the tab keeps its last drawing; the fault is logged with its
traceback and one note of kind `page_expenses_unreadable` is written for
each business with the feature, once per distinct fault. The notes tab
also has words for the notes the expense book itself writes:
`expense_same_ref`, `expense_payer_unknown`,
`expense_reimbursed_changed` and `expense_payback_dropped` (DESIGN.md,
"Expenses" and "Reimbursement").

To see it without Google: `python -m jarvis.page preview --demo --expenses`
(pretend expenses, the feature switched on for the picture only).

Not proven on a real Sheet yet: the number format of "Jumlah", the tick box
in the eleventh column, and making the tab in a Sheet that has only the
default "Sheet1". And since the two reimbursement columns: that Google returns
`gridProperties.columnCount` for the `fields` asked (the pretend Google in
the tests refuses a range wider than the grid, so the code does not lean
on Google being lenient), the redraw from 12 to 14 columns, and
the tick box in the thirteenth column turning into the text "✓ 28 Des"
(the write clears the cell's tick-box rule, as it does for every cell it
redraws).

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
- Adding or correcting an expense from the page (only "Batal" is editable).
- "Knowledge to approve" and repeating duties: the store has no place for
  them yet.
- An evening summary written by the model. Today's summary is counted from
  the task history, with no model call.
