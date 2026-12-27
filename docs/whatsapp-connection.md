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

- Environment, optional: `JARVIS_DRY_RUN` (true/false, wins over the file)
  and `JARVIS_SPEND_LIMIT_USD` (default 5).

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

## A one-off model comparison on the server

`jarvis/whatsapp/compare.py` runs the understanding test once per model and
prints scores, cost and case ids to the log (never chat text). It is
switched on by settings, runs beside Jarvis, and one label runs once: a
restart neither runs nor spends again. The settings and the rule for real
cases are at the top of that file. Its spending is outside Jarvis's own
cap; `JARVIS_COMPARE_MAX_USD` is its limit, for each model.

`JARVIS_COMPARE_MODELS=window:8x3:W03+W08` runs another paid test instead:
the Assistant sees the listed cases with today's prompt and with only the
newest 8 already-read messages, 3 rounds (`jarvis/evals/window_test.py`). It
stands alone in that setting, uses Claude only, and its limit is at most $1.
A call starts only when its worst case still fits under the limit, so a run
can stop some cents before it. `JARVIS_COMPARE_PAUSE` is not used.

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
