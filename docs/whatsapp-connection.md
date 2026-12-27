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
| The WAHA server is never changed | The client can do five things: read the session status, send a text, send a reaction, start and stop "typing". It has no code to start, stop, restart, log out or configure a session or webhook. Listening uses WAHA's WebSocket, so no webhook is added. |
| Reply only | Nothing is sent unless the brain wrote it to the outbox as the answer to a message. A reply older than 10 minutes is dropped, not sent late. |
| Natural pacing | Waits for a pause in the group, a random first delay, a "typing" time that fits the length, a random gap between sends. No fixed times. |
| Send limit | 20 an hour and 120 a day by default, replies and reactions together. |
| Listening never depends on sending | Tasks are saved before anything reaches the outbox. At the limit or with WhatsApp offline, the task is still saved. |
| Nothing lost silently | Every message is written to `wa_inbox` first and survives a restart. Everything not sent ends as `skipped_late`, `failed` or `unknown` in `outbox.status`, with an attention row (`reply_not_sent`, `send_failed`). Time spent not listening becomes a `connection_gap` attention row. |
| No doubles | A message WAHA delivers twice is handled once. A send that may have gone out (timeout, 5xx, crash mid-send) is never repeated. The only retry is when WAHA could not be reached at all, once. |

Known limits today: messages written while Jarvis was not listening are
reported as a gap but not fetched afterwards; photos and voice notes without
text are stored as history only; edits and deletions are ignored.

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
this way, and only by a sender who is nobody yet.

At each start Jarvis also asks WAHA who is in the group (read only). When
exactly one member has no name and exactly one name in `JARVIS_SETUP_NAMES`
has no id, that member gets that name without an introduction. Any other
count changes nothing, and the log says only the counts.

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

When the bundle differs from the one unpacked before, `local/businesses` is
replaced as a whole on the next start (`Private business folders updated.`).
The learned ids, `local/whatsapp.json` and the database are not touched. A
bundle that cannot be opened or unpacked changes nothing and shows as
`WAITING, not running: ...`.

At start and once a day the log also prints the model costs per role
(numbers only), the same table as `python -m jarvis.costs`.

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
- **A backup every 24 hours**, and one at start when the last good one is
  older than 20 hours (`jarvis/backup.py`): a consistent copy of the
  database plus `local/ids.json`, `local/whatsapp.json` and
  `local/learning.json`, sealed with a key and kept in a volume of its own
  (`jarvis_backups`), apart from the live database. The newest of each of
  the last 14 days and 8 weeks are kept. A backup that failed is tried again
  after an hour.
- **It never** sends a WhatsApp message, calls a model, or changes the
  Jarvis database. Its own notes are `alerts.json` and `backup.json` in the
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
| `JARVIS_BACKUP_EMAIL_TO` | Also mail each sealed backup file there, as a copy off the server. Files over 20 MB are not mailed (reported as a warning). Needs the mail settings. |

Keep a copy of the backup key somewhere off the server. Without the key no
backup can be opened, by anyone.

### Restore a backup, step by step

Nothing here touches the running Jarvis until step 4.

1. Find the backup. In the guard container:
   `python -m jarvis.backup list --dest /app/backups`. Or take the file
   from the backup mail.
2. Check it: `python -m jarvis.backup verify --file <the file>`. The key is
   read from `JARVIS_BACKUP_KEY` (or `JARVIS_BUNDLE_KEY`) in the
   environment, never typed into the command.
3. Unpack it into a new, empty folder:
   `python -m jarvis.backup restore --file <the file> --to /app/backups/restored`.
   This writes `restored/jarvis.db` and `restored/local/` (ids.json and the
   others). Look at it: `python -m jarvis.whatsapp status` with `--db`
   pointing there, or open it with any SQLite tool.
4. Stop the whole Jarvis project (all three programs), so nothing has the
   database open.
5. Swap the file: move the old `jarvis.db` aside under another name (do
   not delete it yet), delete `jarvis.db-wal` and `jarvis.db-shm` next to
   it if they exist, and move the restored `jarvis.db` into the data
   volume. Put the files of `restored/local/` back only if they were lost
   too.
6. Start the project. The page should say connected within about two
   minutes. Messages written between the backup and now are not in it.

### Rolling this change back

The guard, the alarm rows and the backups add files (`alerts.json`,
`backup.json`, the `jarvis_backups` volume) and change no table of the
database. To go back: redeploy commit `1dfef99` with the compose file of
that commit. The data stays compatible and the two extra files are simply
ignored. The `jarvis_backups` volume can stay; it is not used by the old
version.
