# The WhatsApp connection

`jarvis/whatsapp/` connects the brain to WhatsApp through a WAHA server. It
is a thin adapter: it decides nothing about tasks.

```
WAHA --(WebSocket /ws, read only)--> listener --> wa_inbox
wa_inbox --(group paused ~6 s)--> store_only for earlier bubbles, Jarvis.handle on the last --> outbox
outbox --(typing pause, gaps, limits)--> WAHA sendText / reaction
```

## What it guarantees (each has a test in `tests/whatsapp/`)

| Rule | How |
|---|---|
| Only listed groups | A message is kept only when its group is in `listen_groups`. Everything else is dropped unread and unstored. Sends are checked again inside the WAHA client, which refuses any other group before a request is made. |
| The WAHA server is never changed | The client can do these things: read the session status, read the people of a listed group, fetch a picture WAHA received (a file under `/api/files/` of the configured server only), send a text, send a reaction, start and stop "typing". It has no code to start, stop, restart, log out or configure a session or webhook. Listening uses WAHA's WebSocket, so no webhook is added. |
| Reply only | Nothing is sent unless the brain wrote it to the outbox as the answer to a message. A reply older than 10 minutes is dropped, not sent late. |
| Natural pacing | Waits for a pause in the group, a random first delay, a "typing" time that fits the length, a random gap between sends. No fixed times. |
| Send limit | 20 an hour and 120 a day by default, replies and reactions together. |
| Listening never depends on sending | Tasks are saved before anything reaches the outbox. At the limit or with WhatsApp offline, the task is still saved. |
| Nothing lost silently | Every message is written to `wa_inbox` first and survives a restart. Everything not sent ends as `skipped_late`, `failed` or `unknown` in `outbox.status`, with an attention row (`reply_not_sent`, `send_failed`). Time spent not listening becomes a `connection_gap` attention row. |
| No doubles | A message WAHA delivers twice is handled once. A send that may have gone out (timeout, 5xx, crash mid-send) is never repeated. The only retry is when WAHA could not be reached at all, once. |

Known limits today: messages written while Jarvis was not listening are
reported as a gap but not fetched afterwards; voice notes without text, and
photos without text in a business that has not switched photo reading on,
are stored as history only (see "Photos" below); edits and deletions are
ignored.

## Settings

- Environment: `WAHA_URL`, `WAHA_API_KEY`, `ANTHROPIC_API_KEY`. On the server
  they live in `.env`, which git ignores. Keys go nowhere else.
- `local/whatsapp.json` (git-ignored; see `whatsapp.example.json`): `session`,
  `listen_groups`, `dry_run`, and `limits` to change any default from
  `jarvis/whatsapp/config.py`.
- `local/ids.json` (git-ignored): the real WhatsApp ids, see the README.

- Environment, optional: `JARVIS_DRY_RUN` (true/false, wins over the file),
  `JARVIS_SPEND_LIMIT_USD` (default 5), `JARVIS_SPEND_LIMITS_USD` (a limit
  per business, by business key: `alpha=3,beta=1.5`) and
  `JARVIS_SPEND_RECOUNT` (see `jarvis/whatsapp/budget.py`).
- Environment, optional, for a second install or another display name:
  `JARVIS_BUNDLE_FILE` and `JARVIS_BUSINESS_NAMES` (see "The private
  business folders on a server" below).
- The guard's settings (mail, backups) are listed under "The guard" below.

`dry_run` is true unless set to false: Jarvis listens, decides and saves, and
sends nothing. Outbox rows end as `dry_run`.

## Commands

```
python -m jarvis.whatsapp discover --business <key> --group-name <name> --session <waha session>
python -m jarvis.whatsapp run
python -m jarvis.whatsapp status
```

`discover` only listens. Each person writes `halo lab <name> @Jarvis` in the
test group; it learns the group id, each person's id and Jarvis's own ids,
and writes the two local files with sending off.

While `discover` listens, each name is saved as it is heard
(`local/learning.json`), so a restart only needs the people still missing.
A person named in `JARVIS_SETUP_NAMES` who was away can write the same code
words later, while Jarvis runs: they are added to `local/ids.json` and
nobody else has to write again. Only a name without any id can be learned
this way (or one whose ids all came from the phone number, see below), and
only by a sender who is nobody yet. A name the person took with the code
words is never taken over. Each time a name is taken this way the owner's
page gets a note (attention kind `member_learned`, the name only), and the
log says `learned <name> from the code words (late); nobody else changed`.

At each start Jarvis also asks WAHA who is in the group (read only). When
exactly one member has no name and exactly one name in `JARVIS_SETUP_NAMES`
has no id, that member gets that name without an introduction. Any other
count changes nothing, and the log says only the counts.

### Members known by their phone number

A member in `business.json` may carry phone numbers, so that person never
has to introduce themselves:

```json
{"name": "Rina", "role": "staff", "phones": ["0812-0000-0001", "+62 812-0000-0002"]}
```

The numbers are private. They live only in the business file (on a server:
inside the sealed bundle) and are never shown in a prompt, a log line, an
error, the owner's page or the cost report. Any usual spelling works:
a leading `0` or a bare `8...` is read as Indonesian (`62...`); a number
with `+` or `00` keeps its own country code; `62 0812...` and
`+62 (0) 812...` lose the extra `0`. Spaces, dashes, dots, brackets,
slashes and the invisible marks a number carries when it is copied out of
WhatsApp are ignored. A number that still cannot be read stops the start
with `business.json: a phone number of <name> cannot be read as a phone
number ...`: the sentence names the member and never the number.

At every start, before the step above, Jarvis looks for each member who
has a phone number and no WhatsApp id in the member list of the groups it
listens to (read only; when nobody is waiting, WAHA is not asked). A member
is written to `local/ids.json` when the number shows on exactly one person
in the group (as the first part of an id, or bare under `pn`,
`phoneNumber` or `phone`) and that person is not Jarvis or somebody known
already. Stored are every id WAHA shows for that person plus the two plain
forms of the number, `<digits>@c.us` and `<digits>@s.whatsapp.net`: the
member list may show `628...:12@s.whatsapp.net` where a message says
`628...@c.us`, and ids are compared as whole texts. The log then says
`Rina is known now from the phone number in the business file.` and the
name is marked in `local/ids.json` under `"by_phone"`.

Three things keep such a member from ever staying unrecognised:

- a message from an unknown sender whose id is a phone number
  (`...@c.us`, `...@s.whatsapp.net`) that the business file gives to
  exactly one member is that member's: the id is added and the message is
  handled as theirs (`learned <name> from the phone number in the business
  file (late); nobody else changed`);
- a name whose ids ALL came from the phone number (the `"by_phone"` mark)
  can still be claimed with the code words by a sender who is nobody yet,
  whether or not it is in `JARVIS_SETUP_NAMES`. The id is added, the mark
  goes, and the page gets the `member_learned` note;
- a member who was looked for and not found may use the code words, see
  the next paragraph.

A member who was looked for in a member list that WAHA really gave, and
was not found there, is opened to the code words; the log says
`2 member(s) with a phone number were not found in the group's member list: each writes 'halo lab <name> @Jarvis' once.`
When the list could NOT be read (WAHA down, an odd answer) nobody is
opened: the log says `Nobody was matched by phone number (<error>). It is
tried again later; no name was opened to the code words because of this.`
and Jarvis asks again while it runs, at most every ten minutes, until
nobody waits. At start one line names everybody who may use the code
words: `These names may be claimed with the code words: <names>.` WAHA
does not show a phone number for every member of every group (it depends
on the WAHA engine and on WhatsApp's privacy settings), so the code words
stay the way that always works.

The first start of an install still needs `discover`: one person writes the
code words once, which is how the group's id and Jarvis's own ids are
learned. Put that one name in `JARVIS_SETUP_NAMES`; everybody else can come
from the phone numbers.

`serve` is for a server without a terminal (see
`deploy/docker-compose.hostinger.yml`): it unpacks the private business
folders (see below), runs `discover` when the
local files are missing, checks the Claude key, then runs. When a setting is
missing or refused it prints `WAITING, not running: ...` and waits instead
of restarting in a loop.

## The private business folders on a server

People, persona and knowledge documents never sit in the repository in
readable form. `jarvis/whatsapp/bundle.py` brings them to `local/businesses`
in one of two ways:

- `JARVIS_BUSINESS_BUNDLE`: a base64 tar archive in a setting, for small
  folders (panels cap the size of settings).
- a sealed file, `deploy/business-bundle.sealed`, that travels with the
  code and is opened with the setting `JARVIS_BUNDLE_KEY`. It is encrypted
  and signed (Fernet); without the key it cannot be read. Make it with
  `python -m jarvis.whatsapp seal --from <folder> --key-file <private file>`.
  The key goes into the server setting and nowhere else. Sealing again with
  the same key file keeps the key.

A second install for another business runs the same code as its own
project, with its own sealed file and key. Seal it to another file under
`deploy/` (`seal ... --out deploy/second-bundle.sealed --key-file <another
private file>`) and set `JARVIS_BUNDLE_FILE=deploy/second-bundle.sealed`
and that file's `JARVIS_BUNDLE_KEY` in the second project. Not set, the
file is `deploy/business-bundle.sealed` as before. The setting takes only a
path inside `deploy/` (no full path, no `..`). A file that is named but not
there, or named without a key, shows as `WAITING, not running: ...`;
Jarvis never starts with another bundle in its place.

The name of a business (on the owner's page, and the name Jarvis is told
in its prompts) can be changed without sealing again: `JARVIS_BUSINESS_NAMES`, pairs `key=name` separated
by `;`, for example `alpha=Toko Contoh & Kopi;beta=Other Name`. A name may
hold `&`, `+` and spaces. One pair of quotes around a name
(`alpha="Toko Contoh"`, as some panels keep them) is taken off. A key no
business has, a pair without a name, a name longer than 80 characters or
one with a tab or another control character stops the start with a plain
sentence. Not set, the names are the ones in
`business.json`. The programs that read the business folders get it:
`jarvis` and `page`.

When the bundle differs from the one unpacked before, `local/businesses` is
replaced as a whole on the next start (`Private business folders updated.`).
The learned ids, `local/whatsapp.json` and the database are not touched. A
bundle that cannot be opened or unpacked changes nothing and shows as
`WAITING, not running: ...`.

At start and once a day the log also prints the model costs per role
(numbers only), the same table as `python -m jarvis.costs`.

## Photos

For a business with `"features": ["photos"]` in its business.json, Jarvis
reads each photo a member posts, once, with a small vision model, and a
photo that is a proof of payment (a transfer screenshot, a shop receipt) is
decided like a typed line. The design is in DESIGN.md, "Photos". This part
is about WAHA.

**What WAHA must provide.** Two things, neither of which Jarvis can set
(the connection never configures WAHA):

1. In the `message.any` event of a photo, `payload.hasMedia` is `true` and
   `payload.media` is an object with `url` (where the file can be fetched)
   and `mimetype`, for example
   `{"url": "http://localhost:3000/api/files/<session>/<id>.jpeg", "mimetype": "image/jpeg"}`.
   Any other shape counts as "no address".
2. A `GET` of that address's path on the configured `WAHA_URL`, with the
   `X-Api-Key` header, answers with the file. The host WAHA puts in the
   address is ignored (it is often `localhost:3000`, WAHA's own view), and
   only paths under `/api/files/` are ever asked for. WAHA must therefore
   be set to download and keep the media of incoming messages long enough
   for Jarvis to fetch it: the group's pause (about 6 seconds) plus the
   time the worker needs, normally under a minute.

**How long WAHA keeps a file.** WAHA deletes downloaded media after a
while. The setting is `WHATSAPP_FILES_LIFETIME`, in seconds, in WAHA's own
environment; its default is believed to be 180 seconds (**from memory,
unverified**: look it up in WAHA's documentation for the version in use).
Jarvis cannot set it. A photo is fetched when its burst is decided, so it
arrives too late when the worker was busy for longer than that (a long
model call for another message, many photos at once) or when Jarvis was
not running while the photo was posted. What you then see: the log says
`a photo could not be fetched: WAHA answered 404 to GET media file (WAHA
no longer has the file)`, and the page shows, under "foto tidak terbaca",
"Foto tidak bisa diambil dari WAHA, jadi tidak dibaca. Kalau itu bukti
bayar, tulis jumlahnya di grup supaya tercatat". The other photos of the
same round are then not tried (their files are as old) and get one note
together: "Satu foto gagal diambil atau dibaca, jadi <n> foto lain yang
dikirim bersamaan tidak dicoba dan tidak dibaca. ...". If this happens
often, raise `WHATSAPP_FILES_LIFETIME` on the WAHA side.

**UNVERIFIED until the first live photo.** None of this has been seen
against the real server. Two things in particular are not known:

- whether the WAHA **Core** tier with the **NOWEB** engine downloads media
  and puts a `url` in the event at all. On some tiers and settings media
  download is off or limited, and then `payload.media` is missing or has
  no `url`;
- whether the payload has exactly the shape above. It is read from WAHA's
  documentation, not from a recorded event.

**What you will see if WAHA gives no address.** Nothing breaks and nothing
is lost: the photo is stored as history, as before the feature. On the
owner's page, under "foto tidak terbaca" (attention kind `photo_unread`),
one note per business per day says "WhatsApp (WAHA) tidak memberikan berkas
fotonya, jadi foto tidak bisa dibaca Jarvis (<date>) ...". No model call is
made and nothing is spent. If the address is there but the fetch fails, the
log says `a photo could not be fetched: WAHA answered 404 to GET media
file` (or 401, or "could not be reached"), never with the address, and the
page gets one `photo_unread` note for that photo. A photo that was read
shows up in the log as `a photo was read (receipt)` or `(other)`.

**To check on the first live photo:** post one transfer screenshot in the
group of a business with the feature and look for exactly one of: the
line `a photo was read (...)` in the log and a `photo_reader` row in the
cost report; or a `photo_unread` note on the page. At the start the log
names the businesses whose photos are read ("Photos are read for: ...").

**Limits.** All in settings.json:

- `caps.max_photo_reads_per_day` (40) reads per business per day.
- `caps.max_photo_bytes` (3,700,000) per picture. A picture is sent to the
  model as base64, which makes it a third larger, and the API's limit of
  5 MB per picture may be counted on the encoded size; 3.7 MB stays under
  it either way. This is a precaution: which size the API counts is
  **unverified**.
- `caps.max_photo_reads_per_burst` (5): how many photos are read in one
  round of the worker. The rest of that round stay history, with ONE note
  ("Terlalu banyak foto dikirim sekaligus: hanya 5 foto pertama yang
  dibaca, <n> foto lainnya tidak dibaca. ...").
- `api_overrides.photo_reader`: the photo reader's own time limits, 45
  seconds for the request, one try, 60 seconds in all (every other role
  keeps `api`: 240 seconds, three tries, 500 seconds). Jarvis has one
  worker, and a photo is read before its burst is decided.
- After the first photo of a round that could not be fetched or read, the
  other photos of that round are not tried and get one note together.
- The download of one picture has 30 seconds in all (`waha.py`), not only
  a timeout per read.
- The spending cap below applies to photo reads like to every other model
  call, and it is asked BEFORE the picture is fetched: at the limit nothing
  is fetched, no call is logged, and the page gets one note per business
  per day ("Batas biaya AI sudah tercapai, jadi foto tidak dibaca ...").

A photo is tried once, also across a restart. The picture is never written
to disk, to the data file or to the log. While a long read runs the
heartbeat is written before and after it, so the connection signal does
not say "not running" because of photos.

**What is kept about a photo.** The address WAHA gives for a picture is
kept (table `wa_photos`) only for groups whose business has the feature,
and only until the photo was looked at. For a business without the feature
nothing about a picture is written at all. An address that will never be
used is dropped as soon as the burst is looked at: a photo from somebody
off the roster, a video or a document, a sticker, Jarvis's own picture.
Addresses an earlier version kept for other groups are dropped at start.
A sticker is never read and never reported: it does not count as "WAHA
gives no file".

**Switching it off.** Take `"photos"` out of the business's `features` and
restart; or set `caps.max_photo_reads_per_day` to 0.

## Second install

A second install is the same code as its own compose project (its own
project name, its own data volume), for another business. Nothing is
shared with the first install except the WAHA server, and nothing of the
first install is changed.

**Before the first start.** Seal the business folder to a file of its own
under `deploy/` and commit that file (see "The private business folders on
a server"). Members who should never have to introduce themselves carry
`"phones"` in `business.json`.

**Settings of the new project** (besides `JARVIS_COMMIT`,
`ANTHROPIC_API_KEY`, `WAHA_URL`, `WAHA_API_KEY`, `WAHA_SESSION` and
`WAHA_NETWORK`, which are as for the first install):

| Setting | Value |
| --- | --- |
| `JARVIS_BUNDLE_FILE` | The sealed file of this install, a path under `deploy/`, for example `deploy/second-bundle.sealed`. |
| `JARVIS_BUNDLE_KEY` | The key of that file (from the key file `seal` wrote). Not the first install's key. |
| `JARVIS_SETUP_BUSINESS` | The `key` of the business in its `business.json`. First start only. |
| `JARVIS_SETUP_GROUP_NAME` | The name of its group as written in `business.json` (`groups[].name`). First start only. |
| `JARVIS_SETUP_NAMES` | The ONE person who will write the code words at the first start (more names, with commas, if more people will). `discover` ends as soon as all of them were heard. |
| `JARVIS_BUSINESS_NAMES` | Optional: `key=Display Name`, to show another name than the one in the bundle. |
| `JARVIS_SPEND_LIMIT_USD` | The cap on model spending of this install, in dollars (default 5). Each install counts its own. |
| `JARVIS_SHEET_ID` | The owner's page of this install: a Google Sheet of its own. Empty: the page program waits and does nothing. |
| `JARVIS_SHEET_KEY_JSON` | The contents of the robot account's key file. The Sheet must be shared with that account as editor. |
| `JARVIS_DRY_RUN` | `true` for the first days: Jarvis listens, decides and saves, and sends nothing. `false` when it may answer. |
| `JARVIS_PROJECT_LABEL` | A name for mail subjects that tells the installs apart, for example `Second`. |

**The first start, in order.**

1. Start the project. `jarvis` unpacks the bundle and, because
   `local/whatsapp.json` does not exist yet, runs `discover`: it listens
   (it cannot send) for up to 12 hours (`JARVIS_SETUP_MINUTES`, 720).
2. The person named in `JARVIS_SETUP_NAMES` writes, once, **in the new
   group and nowhere else**: `halo lab <name> @Jarvis`, tagging Jarvis for
   real. `discover` listens to EVERY group of the WAHA session, and the
   group it hears the words in becomes this install's group. Written in
   another group that Jarvis's number is in (the first install's group,
   for example), the words would make that group this install's group, or,
   heard in two groups, stop the start with `WAITING, not running:
   expected the code words from exactly one group, heard 2. Nothing was
   written.` Nobody else writes anything.
3. `discover` writes `local/whatsapp.json` and `local/ids.json` and `run`
   starts. Everybody with a phone number in the business file is looked up
   in the group's member list; who is not found is named in the log and
   writes the code words once, whenever they like.
4. Check the log against the lines below, and the page: a
   `member_learned` note appears for each person who used the code words
   after the start.

**The log of a healthy first start**, in this order (`...` stands for
values; lines with a time in front come from the logger):

```
Private business folders unpacked.
WAHA version: ... Session '...' is WORKING.
WAHA message store: enabled=..., full sync=... (reading old messages after an outage needs both)

In the test group, each person now writes:  halo lab <name> @Jarvis   (tag Jarvis for real)
Names: ..., ... Listening for 720 minutes, or until 1 people were heard.

  got <name>

Written: local/whatsapp.json and local/ids.json (1 people, ... ids for Jarvis).
Sending is still OFF. Set "dry_run": false in local/whatsapp.json when you want Jarvis to answer.
The Claude key works.
<name> is known now from the phone number in the business file.
... member(s) with a phone number were not found in the group's member list: each writes 'halo lab <name> @Jarvis' once.
Everybody named in JARVIS_SETUP_NAMES has a WhatsApp id: nobody is left to label.
<time> jarvis.whatsapp The spending counter says $0.00. The call log adds up to $0.00. (The log knows less about failed calls, so it is usually a little lower. Nothing was changed.)
Jarvis is starting. Sending is OFF (dry run). Model spending so far $0.00 of $5.00.
These names may be claimed with the code words: ...
Jarvis model costs, all time
No model calls are on record for this period.
Detail of the model costs
<time> jarvis.whatsapp Photos are read for: ... (at most 40 a day each).
<time> jarvis.whatsapp listening to WAHA
```

Notes on these lines:

- `<name> is known now from the phone number ...` comes once per member
  found; the `... member(s) ... were not found ...` line only when
  somebody was not found, and then `These names may be claimed with the
  code words: ...` names them (a person in `JARVIS_SETUP_NAMES` who has an
  id already is not in it); `Photos are read for: ...` only when the
  business has the `photos` feature. The line about `"dry_run"` in
  `local/whatsapp.json` is printed by `discover` always; on a server
  `JARVIS_DRY_RUN` decides.
- The cost report (the three lines from `Jarvis model costs, all time`,
  with empty lines between them in the real log) is printed by its own
  thread, so it can also come just after the two lines below it.
- `Nobody was matched by phone number (...)` instead of the phone lines
  means WAHA did not give the member list. Nothing is wrong yet: it is
  asked again every ten minutes, and nobody was opened to the code words
  because of it.
- `WAITING, not running: ...` at any point names the setting to fix; fix
  it and restart the project. `WAHA is not answering (...). Trying again
  in a minute.` repeats by itself until WAHA is up.
- Later, each person who uses the code words gives
  `<time> jarvis.whatsapp learned <name> from the code words (late); nobody else changed`,
  and a member recognised by their number while Jarvis runs gives
  `<time> jarvis.whatsapp learned <name> from the phone number in the business file (late); nobody else changed`.

**Before switching sending on** (`JARVIS_DRY_RUN=false`, then restart):
`python -m jarvis.whatsapp status` says `Jarvis is connected and reading,
but sending is switched off (dry run).`, the page shows the business under
its right name, and nobody who writes in the group shows up as
"pengirim tidak dikenal".

## The spending cap

`jarvis/whatsapp/budget.py` adds up the cost of every model call from its
token counts and keeps the total in the data file. At
`JARVIS_SPEND_LIMIT_USD` no further call is made: messages are still stored,
the owner's page gets a `model_error`, and the log says
`SPENDING LIMIT REACHED`. The total is not reset by a restart or a new
month; raise the limit to continue. Prices are in that file.

## The connection signal

```python
from jarvis.whatsapp.status import read_status
read_status("data/jarvis.db")
# {"ok": True, "state": "connected", "line": "Jarvis is connected.", "last_message_at": ..., ...}
```

While running, Jarvis also rewrites `connection.json` next to the data file
once a minute: `{"connected": true, "state": "...", "line": "...", "at": "<ISO time>"}`.
A file older than five minutes means Jarvis is not running.

States: `connected`, `listening_only` (dry run), `whatsapp_offline` (WAHA
reachable, number not linked), `no_connection` (WAHA not reachable),
`not_running` (no heartbeat for 2 minutes), `never_started`. The call only
reads, and works when Jarvis is not running. Also returned:
`waiting_to_decide`, `waiting_to_send`, `not_sent_last_24h`, `last_error`,
`spent_usd`, `spend_limit_usd`.

## Running on a server

See `deploy/`. One container, no published port, state in `data/`, private
files in `local/`. Phone numbers, group ids, server addresses and real
business material never go into this repository.

### Reaching WAHA on the same server

When WAHA runs as a Docker project on the same server, Jarvis joins that
project's network (`WAHA_NETWORK`, see `deploy/docker-compose.hostinger.yml`)
and talks to it directly: `WAHA_URL=http://waha:3000`, WAHA's service name
and container port. The listener then uses `ws://`, without TLS, which is
fine because the traffic never leaves the server. Nothing in between (a
reverse proxy, a certificate, a published port) can then cut Jarvis off, as
happened on 26 December 2026 when the server's proxy was replaced.

Two things to know. The network must exist when the Jarvis project starts,
or the project does not start at all. And when WAHA's project is taken down
and created again, restart the Jarvis project too, so it joins the new
network.

### What is lost while Jarvis is cut off

WAHA pushes each message once, to whoever listens at that moment. Messages
written while Jarvis could not listen are not sent again, and Jarvis does
not fetch them afterwards. It stores nothing of them, saves no task from
them and never answers them later. What it does: shortly after it listens
again it writes a note for the owner's page with the start and end of the
gap, one note per gap.

## The guard: alarms and backups

On 26 December 2026 Jarvis was cut off from WAHA for 24 hours and nobody
noticed. The guard is the answer: `jarvis/guard.py`, one small program of
its own next to "jarvis" and "page" (service `guard` in
`deploy/docker-compose.hostinger.yml`), so it still works when Jarvis has
stopped.

```
python -m jarvis.guard --db /app/data/jarvis.db --data /app/data --backups /app/backups --local /app/local
```

What it does:

- **Once a minute, one look** (`jarvis.health.read_health`): the connection
  state above, spending against its limits, the last backup, and messages
  that were received but have waited more than 10 minutes. Between looks it
  sleeps.
- **Mail to the owner** when something is wrong (`jarvis/notify.py`):

  | What | Mailed |
  |---|---|
  | Not running, WAHA not reachable, WhatsApp number offline (one incident, whichever of the three it is) | after it has lasted 10 minutes |
  | Messages waiting undecided for more than 10 minutes; data file unreadable | after 10 minutes |
  | Spending limit reached (overall or one business); backup failed; no good backup for 36 hours | at once |
  | Spending at 80% of a limit; the backup copy by email failed | at once, as a warning, one time |

  One mail per incident, one reminder every 24 hours while it lasts, and
  one "RECOVERED" mail with the duration when it is over (for an outage it
  says that messages written in that time were not read). A mail that
  cannot be sent is kept and tried again every minute. The subject starts
  with `[Jarvis <label>]`. Mails hold fixed sentences, times in WIB and
  numbers: no chat text, no names, no ids.

  A connection that keeps dropping does not cause a storm of mails, and is
  not missed either. An incident only counts as over after three good
  looks in a row (three minutes), so "down nine minutes, up one" for hours
  is one incident and one mail. And the same kind of alarm is mailed at
  most once in six hours: when it really ends and comes back sooner, the
  log says so and the next mail waits until the six hours are over.

  **The alarm by email only exists once the mail settings are in** (the
  four SMTP and alert settings below). Until then the guard still watches,
  but a problem is only a line in its log and a red row on the owner's
  page. When the settings go in while a problem is running, that alarm is
  mailed at the next round.
- **A backup every 24 hours**, and one at start when the last good one is
  older than 20 hours (`jarvis/backup.py`): a consistent copy of the
  database plus `local/ids.json`, `local/whatsapp.json` and
  `local/learning.json`, sealed with a key and kept in a volume of its own
  (`jarvis_backups`), apart from the live database. The newest of each of
  the last 14 days and 8 weeks are kept; one run deletes three old files at
  most. A backup that failed is tried again after an hour, and the guard's
  log says why it failed ("The backup did not work: ..."). A copy by email
  that failed is tried again in the next three rounds, then with the next
  backup.
- **Limits of the backup step.** It works file to file in small pieces and
  needs about 35 MB of memory whatever the size of the database (measured:
  31 MB for a 20 MB and for a 60 MB database; the old way needed 105 MB
  and 256 MB). Mailing the sealed file is the heavier part: about 140 MB
  for a 17 MB file. The guard's memory limit is 400 MB. A database larger
  than `JARVIS_BACKUP_MAX_DB_MB` (default 60), or a disk with less free
  room than twice the database, is refused before anything is copied: the
  guard reports "the backup failed" and goes on watching.
- **The order in a round** is: look and mail first, backup second. A
  backup that goes wrong can never keep an alarm from going out.
- **The clock.** A "last good backup" dated in the future is not believed
  and a backup is made at once; a next backup more than a day away is made
  at once. A clock that jumps cannot stop the backups or empty the folder.
- **Stopping.** Asked to stop (`docker stop`), the guard ends cleanly and a
  backup in the middle removes its readable scratch copy first. If it is
  killed outright, the next start removes what was left in its temp folder
  (`jarvis-backup-*`, `jarvis-verify-*`) and half-written `.*.part` files
  in the backups folder.
- **It never** sends a WhatsApp message, calls a model, or changes the
  Jarvis database (the look opens it read-only: no table is added, the
  journal mode stays as it is). Its own notes are `alerts.json` and `backup.json` in the
  data folder. The owner's page shows the same facts (PAGE.md, "The alarm
  rows").

The log stays quiet: one line at start, then a line only when something
changes (`PROBLEM: ...`, `RECOVERED: ...`, `Backup made ...`). Without the
mail settings the guard still watches and writes these lines; it says once
that mail is off.

Settings (environment; all optional, empty = that part is off):

| Setting | Meaning |
|---|---|
| `JARVIS_PROJECT_LABEL` | Name in mail subjects, to tell installs apart: `Live`, `Lab`. |
| `JARVIS_SMTP_HOST`, `JARVIS_SMTP_USER`, `JARVIS_SMTP_PASSWORD` | The mail account alerts are sent from. All three, plus the next one, switch mail on. |
| `JARVIS_ALERT_EMAIL_TO` | Who gets the alerts. Several addresses with commas. |
| `JARVIS_SMTP_PORT` | 587 (default, STARTTLS) or 465 (SSL). |
| `JARVIS_ALERT_EMAIL_FROM` | Sender shown. Default: the user. |
| `JARVIS_BACKUP_KEY` | Seals the backups. Empty: `JARVIS_BUNDLE_KEY` is used. With neither, no backup is made and the guard reports "the backup failed". |
| `JARVIS_BACKUP_EMAIL_TO` | Also mail each sealed backup file there, as a copy off the server. Files over 17 MB are not mailed (reported as a warning): mail makes a file a third larger and common mail hosts stop at 25 MB. Needs the mail settings. |
| `JARVIS_BACKUP_MAX_DB_MB` | The largest database a backup is made of, in MB. Default 60. A larger database is refused with a plain sentence in the log and "the backup failed" as the alarm. Raise it together with the guard's `mem_limit` if the copy by email is on. |

Keep a copy of the backup key somewhere off the server. Without the key no
backup can be opened, by anyone.

### Restore a backup, step by step

**This needs someone with terminal access to the server**: the hosting
panel's browser terminal, or SSH. The panel's buttons alone cannot do it,
because the files live in Docker volumes that only a container can reach.

**These steps have NOT been tried on the real server.** They were written
from the compose file and tried only against stand-in folders on a
development machine. Read each command before running it. Nothing touches
the live database before step 6.

All commands are typed in the server's terminal. Each one starts a small
throw-away container (`docker run --rm ... python:3.13-slim`) that sees the
volumes as `/d` (data), `/b` (backups, read-only) and `/l` (local), fetches
the Jarvis code, runs one command and is gone.

1. **Set the names once** (they last for this terminal window):

   ```
   P=<project name>                # the Jarvis project's name in the panel
   REPO=<owner>/<repository>       # as JARVIS_REPO; COMMIT as JARVIS_COMMIT (the full hash that is deployed)
   COMMIT=<full commit hash>
   docker volume ls | grep "${P}_jarvis"     # must list ${P}_jarvis_data, ${P}_jarvis_backups, ${P}_jarvis_local
   read -rs -p "Backup key: " JARVIS_BACKUP_KEY; export JARVIS_BACKUP_KEY; echo
   helper() { docker run --rm -e JARVIS_BACKUP_KEY -v "${P}_jarvis_data:/d" -v "${B:-${P}_jarvis_backups}:/b:ro" -v "${P}_jarvis_local:/l" python:3.13-slim sh -c "pip install -q --no-cache-dir --root-user-action=ignore cryptography && mkdir /src && python -c \"import io,tarfile,urllib.request as u; tarfile.open(fileobj=io.BytesIO(u.urlopen('https://codeload.github.com/$REPO/tar.gz/$COMMIT',timeout=60).read()),mode='r:gz').extractall('/src',filter='data')\" && cd /src/* && $1"; }
   ```

   The key is pasted at the prompt (`JARVIS_BACKUP_KEY`, or the value of
   `JARVIS_BUNDLE_KEY` if no backup key of its own was set). It is not
   shown, not written to the shell's history and never part of a command.

   To restore a file from the backup mail instead of the backups volume:
   upload it into an empty folder on the server and set `B=/that/folder`
   before the next steps.

2. **Find the backup** and note its name:

   ```
   helper 'python -m jarvis.backup list --dest /b'
   F=jarvis-YYYYMMDD-HHMMSSZ.tar.gz.enc      # the one to restore
   ```

3. **Check it.** This opens the file with the key and prints how many rows
   each table holds. Nothing is written to a volume.

   ```
   helper "python -m jarvis.backup verify --file /b/$F"
   ```

4. **Stop the whole Jarvis project** (all three programs), so nothing has
   the database open. In the panel, or:

   ```
   docker compose -p "$P" stop
   docker compose -p "$P" ps          # no container may be listed as running
   ```

5. **Restore into a scratch folder** inside the data volume, next to the
   live database but not over it, and look at what arrived:

   ```
   helper "python -m jarvis.backup restore --file /b/$F --to /d/restore-scratch"
   helper 'ls -l /d /d/restore-scratch /d/restore-scratch/local'
   ```

   The command says "the database passed its check". The scratch folder
   holds `jarvis.db` and `local/` (ids.json and the others that were backed
   up). It sits in the data volume on purpose: that volume already holds
   the readable database, so no readable copy appears anywhere new, and
   the next step is a plain rename.

6. **Move the old database aside**, together with its `-wal` and `-shm`
   files (left next to the new database, SQLite would apply them to it):

   ```
   helper 'cd /d && for s in "" -wal -shm; do if [ -e jarvis.db$s ]; then mv jarvis.db$s jarvis.db.before-restore$s; fi; done; ls -l /d'
   ```

   No `jarvis.db`, `jarvis.db-wal` or `jarvis.db-shm` may be listed now.

7. **Move the restored database in.** Only if the files in `local/` were
   lost too, run the second line as well:

   ```
   helper 'mv /d/restore-scratch/jarvis.db /d/jarvis.db && ls -l /d'
   helper 'cp /d/restore-scratch/local/* /l/ && ls -l /l'
   ```

8. **Start the project and read the log:**

   ```
   docker compose -p "$P" start
   docker compose -p "$P" logs --tail 40
   ```

   Jarvis should say it is listening, and the owner's page should say
   connected within about two minutes. Messages written between the backup
   and now are not in the database.

9. **Clean up.** The scratch copy now; the old database once the restored
   one has proven itself (a day or two); the key from this terminal:

   ```
   helper 'rm -rf /d/restore-scratch && ls -l /d'
   helper 'rm -f /d/jarvis.db.before-restore /d/jarvis.db.before-restore-wal /d/jarvis.db.before-restore-shm'
   unset JARVIS_BACKUP_KEY
   ```

To go back to the old database instead: stop the project, move the
restored `jarvis.db` away, rename the three `jarvis.db.before-restore*`
files back to `jarvis.db`, `jarvis.db-wal` and `jarvis.db-shm`, and start.

`restore` refuses a folder that already holds a database. With `--force`
it replaces it, but still refuses when that database shows a sign of life
from the last five minutes ("Jarvis seems to be running on the database");
`--force --even-if-running` overrides that. The steps above need neither.

### Rolling this change back

Redeploy commit `1dfef99` with the compose file of that commit. That is a
full rollback.

What the new code leaves behind, and why it does no harm:

- The database: the new code adds three columns to the table
  `model_calls` (`attempts`, `seconds`, `called_at`). The old code does
  not know them and keeps working with them there. No table is removed or
  changed otherwise, so no data has to be converted back.
- The guard's two notes in the data folder (`alerts.json`, `backup.json`)
  and the `jarvis_backups` volume with the sealed backups are simply left
  unused by the old version. They can stay; the backups stay restorable
  with the new code and the key.
- The old compose file has no `guard` service: after the redeploy there is
  no alarm and no backup again.
