# Jarvis: design contract

Jarvis is an AI project manager that sits in WhatsApp staff groups of several
businesses. This repository is the "brain". It runs against a simulator; the
WhatsApp connection is a thin adapter added later. The maintainer does not
code and will maintain this with AI help, so: small files, plain names,
standard library first, comments that say why.

## Non-negotiable rules

1. **Businesses are kept apart in code.** A message's group id is looked up in
   fixed code. Everything after that works through a store handle and a
   knowledge loader that are bound to one business and cannot read another.
   The model is never asked to keep things apart.
2. **State lives outside the model and outside WhatsApp**, in one SQLite file.
3. **A new business is a new folder**, never new code. Real business folders
   are private and live outside the tracked tree (see "Private data").
4. **Cost is capped.** At most `max_model_calls_per_message` calls per incoming
   message (3: the router plus up to 2 for the specialist; only the Researcher
   needs both), plus at most `max_search_calls_per_message` web lookups (1),
   and bounded context (see "Prompt-size caps"). With the real model one web
   lookup is at most 2 API requests (the search, and one resume when the
   server pauses it), so the true ceiling is 3 model calls + 1 lookup of at
   most 2 requests = 5 requests per message. A meter in code counts the
   calls and stops at the cap; every request is logged, also a failed one.
   Web lookups are the dearest thing Jarvis does, so they have two caps of
   their own: `max_web_searches_per_lookup` (1) and
   `max_web_lookups_per_day` (10 per business); see "Cost".
5. **Nothing is dropped silently.** Every incoming message is stored before
   anything else. Anything Jarvis could not do (model error, invalid action,
   unknown sender, budget hit) becomes a row in `attention`, which the owner's
   page will show. Notes a specialist gathered before a failure
   (`search_blocked`, `search_not_configured`, `search_limit_reached`,
   `knowledge_too_large`) are
   kept on the turn and written after the rollback, so they survive it.
6. **Any wrong save can be fixed with one message.** Every change to a task is
   written to `task_history` with before/after, and `reopen_task`,
   `update_task`, `cancel_task` exist as actions.
7. **Jarvis never starts a conversation.** It only ever produces output as the
   result of handling an incoming message. Output goes to an `outbox` table.
   Nothing in this repo sends to WhatsApp.
8. **The model is easy to swap.** All model use goes through `ModelClient`.
   Model ids live in `settings.json`. The API key is read from the
   environment only and never written to a file.
9. No phone numbers, real group ids, keys, customer details or real business
   names in code, tests, prompts or fixtures. Simulator ids look like
   `sim:santi`, `sim:example-toko`. Everything tracked is invented.

## How a message travels

```
IncomingMessage
  -> context.resolve(group_id, sender_id)      fixed code: business + member
       unknown group  -> ignored (not stored; counted in a log line)
  -> store.save_message(...)                   always, before any model call
       message from Jarvis itself -> stored, stop
       unknown sender -> stored, attention row, stop (no model call)
  -> spoken to?                                fixed code: this message, or an
                                               earlier bubble of its burst
  -> free route (no model call)                fixed code: a clear question about
                                               the task list is answered from the
                                               store and the message stops here
                                               (see "The free route")
  -> router (model call 1)                     quiet, or exactly one specialist
       skipped (no call) when the business has one specialist enabled AND
       Jarvis was mentioned / replied to: goes straight to that specialist
       mentioned / replied to with several specialists: the router chooses
       among them with its own prompt (prompts/router_mentioned.md), in
       which "quiet" does not exist; if it is answered anyway code falls
       back to the Assistant (or the first specialist the business has)
       not mentioned: only specialists that may act unasked are offered
       (the Assistant); the SOP expert and the Researcher never are
  -> specialist (model call 2, sometimes 3)    proposes actions + a reply
  -> actions.validate_and_apply(...)           fixed code checks every action
  -> reply_policy.apply(...)                   fixed code decides what may be said
  -> outbox                                    reply text and/or reaction
```

### The free route

Before the router, fixed code (`jarvis/free_route.py`) answers CLEAR questions
about the task list straight from the store, with no model call at all:

- all open tasks: "apa (aja) yang belum beres", "list tugas", "daftar tugas",
  "ada tugas apa aja", "tugas apa aja yang belum selesai";
- one person's open tasks: "tugas <name> apa aja", "<name> ada tugas apa",
  where the name resolves to exactly one member of this business
  (`Business.find_member`), and the asker's own: "tugasku apa", "tugasku tinggal apa".

It runs only when the trigger is a text message that itself mentions or
replies to Jarvis, is the only undecided bubble of its burst, is at most 60
characters without the mention, and matches one rule WHOLE after
normalising (lower case, no punctuation, "yg"/"blm"/"apa saja"/... folded,
a trailing "ya"/"dong"/"nih"/"ko"/"kak" dropped). Extra words (a date,
"kemarin", "yang telat", a second question), an unknown or ambiguous name:
no match, and the message goes to the router exactly as before. When in
doubt it falls through.

**The free route never writes a task.** Whether chat creates, changes or
closes a task is always the model's decision. The free route only reads the
tasks of the business the group belongs to and writes the same things a
specialist reply does, in one transaction: an outbox row, the handled note
`free_route:<rule name>`, and the message marked decided. The `Result` has
`route == "free_route"`, `status == "handled"` and `model_calls == 0`.

The reply is one opening line and one line per task (name, owner as the
people list addresses them, day, "(telat)" when past its date, "(belum
pasti)" for a "maybe" task), cut to whole lines within `max_reply_chars`
and ended with "+N lagi" when lines were left out.

To add a rule, append one entry to `RULES` in `jarvis/free_route.py`:
`Rule(name, matcher, answer)`, where `matcher(text, business)` gets the
normalised text and returns a match or None, and
`answer(business, store, sender, now, match)` returns the reply text.
Switch the whole route off with the cap `"free_route": false` in settings.json.

### One message is decided together or not at all
The decide step (applying actions, the `attention` notes of the specialist,
the outbox rows, the handled notes on source messages, marking the message
decided) is one database transaction. A message that fails half-way leaves
nothing behind, is not marked decided, and can simply be delivered again.
Model calls are logged outside that transaction, so the cost of a failed
message is still on record. A message delivered twice is decided once.
When the database stays locked by another program for longer than the busy
timeout (see "Storage"), the decide step fails like any other: nothing is
saved, the message stays undecided, and an `internal_error` row is written
to `attention` as soon as the database can be written again.

A mentioned message that fails gets one apology line. Delivered again and
failing again, it gets no second apology and no second `attention` row.
A message nobody addressed to Jarvis gets no apology; delivered again and
failing again in the same way, it gets no second `attention` row either:
one row per kind of failure and message id.

"Mentioned" is decided in code: `mentions_jarvis` is true, or `reply_to`
points at a message Jarvis sent. This holds for the message itself and for
the earlier bubbles of its burst:

### Bursts
People type one thought in several bubbles. The WhatsApp connection passes
every bubble of a burst except the last through `store_only` and calls
`handle` once, on the last. So `handle` treats the trigger as mentioned when
the trigger itself OR an earlier bubble of the burst mentions Jarvis or
replies to a message Jarvis sent. "An earlier bubble of the burst" is, in
code (`BusinessStore.waiting_before`): a message of the same group that
arrived after the last decided message, is stored but not decided, comes
from a member (not from Jarvis, not from someone off the roster), and is
within the chat the model is shown (`recent_window_hours`).

When `handle` finishes successfully, the trigger and everything that arrived
in that group before it are marked decided together (`mark_decided`). A
later redelivery of one of those bubbles does nothing, and a mention from
before the last decision never counts again. When `handle` fails, nothing is
marked, and the whole burst can be delivered again.

### Messages are read together
The specialist sees the recent chat of that group (capped) with the newest
message marked as the trigger, and decides once for the chat as a whole
(a list in one bubble plus "sekalian aku yg beli ntar" in the next is one task).
To avoid saving the same thing twice in live use, each stored message carries
`handled_note` (for example `saved as T12`), set when an action cites it as a
source. The prompt shows that note next to the message, and tells the model
that messages with a note are already dealt with.

## Folder layout

```
jarvis/
  types.py          the dataclasses below (written by the planner, do not change shape)
  settings.py       loads settings.json (models, caps, cache lifetimes, prices)
  locations.py      where business folders and eval cases are read from
  context.py        business registry: group -> business, sender -> member
  store.py          SQLite. Store (admin) and BusinessStore (bound to one business)
  knowledge.py      loads a business's documents (bound to one business)
  models.py         ModelClient protocol, ScriptedClient, ReplayClient
  anthropic_client.py   the real client for Claude (official `anthropic` SDK)
  gemini_client.py      the real client for Google's Gemini models (standard library only)
  live_client.py        picks one of the two per role, by the model id in settings.json
  websearch.py      WebSearcher protocol, FixedSearcher, NoSearcher, AnthropicWebSearcher
  privacy.py        the gate every web search query must pass
  router.py         model call 1
  specialists/
    base.py         Specialist protocol + registry + the shared answer shape
    assistant.py    tasks, lists, short answers
    sop_expert.py   answers from the business's knowledge documents
    researcher.py   looks up facts about the outside world
  actions.py        validate + apply proposed actions
  reply_policy.py   what Jarvis may say, decided in code
  pipeline.py       Jarvis.handle(msg) -> Result
  sim.py            command-line chat simulator
  money.py          how an amount is written for people ("Rp1.250.000")
  routines.py       routine duties: a repeating duty becomes a task on its day (no model call)
  costs.py          command-line cost report, read from the `model_calls` table
  evals/            adapter, grader, runner, report
businesses/
  example-toko/     an invented template business: copy it to add a real one
    business.json
    persona.md
    routines.json   optional: the routine duties
    knowledge/01-people.md ... 05-facts-that-change.md
prompts/
  router.md                 the first look at chat nobody addressed to Jarvis (may say quiet)
  router_mentioned.md       the first look when someone is waiting (quiet does not exist)
  assistant.md, sop_expert.md, researcher_query.md, researcher_answer.md
  parts/task_actions.md     how to write task actions; shared by every specialist
  parts/expense_*.md        only for a business with the expenses feature (see "Expenses")
  parts/shared_rules.md     rules for anyone who saves a task or speaks: handled notes, dates,
                            customer details stay in the chat, admitting to be an AI
settings.json
tests/
  fixtures/businesses/      demo-toko and demo-bakery, two more pretend businesses (leak tests)
evals/cases/example-cases.json    invented example of the understanding test
evals/cases/example-router-cases.json  invented bursts for the router alone (jarvis/evals/router_eval.py)
private/            git-ignored: real businesses, real cases, the denylist
```

## Private data

The tracked tree goes to a public repository and holds no real business
names. Everything real lives in the git-ignored folder `private/`:

- `private/businesses/<key>/`: the real business folders;
- `private/cases/<business>-understanding-cases.json`: the real understanding test;
- `private/denylist.txt`: real names, one per line. When it is present,
  `tests/test_no_private_names.py` fails if any tracked file or file name
  contains one of them: in any letter case, as a whole word (`_`, digits
  and punctuation end a word), and for words of 5 or more letters also
  inside a longer word or a path.
- `tests/test_prompt_overlap.py` fails if a prompt file (or this file, or
  the README) shares 4 words in a row with a chat message of a test case,
  private or example. Prompt examples must never echo a test.

`jarvis/locations.py` is the one place that decides what the simulator and
the evals read when nothing is said:

- business folders: the folder named in `JARVIS_BUSINESSES_DIR`, else
  `private/businesses/` when it exists, else `businesses/`;
- eval cases: the private test file when it exists, else
  `evals/cases/example-cases.json`.

`Jarvis(root=..., businesses_dir=...)` itself has no such default: it reads
`<root>/businesses` unless told otherwise. A folder that does not exist
stops loading with "business folder not found" and the path.

## business.json

```json
{
  "key": "example-toko",
  "name": "Toko Contoh",
  "timezone": "Asia/Jakarta",
  "groups": [{"id": "sim:example-toko", "name": "Toko Contoh Staff"}],
  "jarvis": {"ids": ["sim:jarvis"], "names": ["Jarvis"]},
  "members": [
    {"name": "Santi", "role": "owner", "address_as": "Bu",
     "ids": ["sim:santi"], "display_names": ["Santi"], "called": ["bu", "bu santi"]}
  ],
  "specialists": ["assistant", "sop_expert", "researcher"],
  "private_terms": ["Gudang Melati"]
}
```

`features` is optional too: `"features": ["expenses"]` switches the expense
book on (see "Expenses"), `"photos"` lets Jarvis read photos (see "Photos");
a business can name both. With the expense book, `"pays_from_business":
["Name", ...]` names the members who pay out of the business's own money,
so nothing is owed back to them (see "Reimbursement"); every name must be a
member. `private_terms` is optional: words that must never appear in a web search
(a supplier, a project name). Loading fails loudly if two businesses claim
the same group id. Real WhatsApp ids come from a git-ignored `local/ids.json`
overlay keyed by business and member name (optional file). The live program
and the simulator read it; the evals never do (see "Evals").

## Storage (SQLite, one file)

Every table has `business` and every query made through `BusinessStore`
filters on it. Messages are keyed by (business, group_id, message_id), so two
groups may reuse a message id. Tasks are one list per business, shared by all
its groups. `BusinessStore` is the only handle the router, specialists,
actions and reply policy ever receive. There is no method on it that takes a
business key.

Another program (the WhatsApp connection) writes to the same file, so:

- A file database runs in WAL mode (`PRAGMA journal_mode=WAL`): readers and
  the one writer do not block each other. `":memory:"` is left as it is.
- The connection has a busy timeout, `caps.sqlite_busy_timeout_ms` (default
  5000): a write that finds the file locked waits that long before it fails
  with "database is locked". This also holds for single writes outside a
  transaction (storing the message, the call log, an `attention` row).
- The outermost `BusinessStore.transaction()` block starts with
  `BEGIN IMMEDIATE`: it takes the write lock at once, waiting if it must. (A
  block that reads first and asks for the lock later can fail without
  waiting.) Nested blocks are savepoints, as before.
- Columns added later (`ADDED_COLUMNS` in store.py) are added to an
  older file when it is opened.

- `messages`: id, business, group_id, message_id, sender (member name, or
  "Jarvis", or null for unknown), sender_name, sent_at, kind, text,
  image_shows, reply_to, mentions_jarvis, forwarded, handled_note, decided
  (0/1: has `handle` finished for it, on its own or as an earlier bubble of
  a burst). `BusinessStore.latest_message_at() -> str | None` gives the
  newest `sent_at` over all groups of the business (stored UTC text),
  leaving out Jarvis's own messages: "when did a person last write here".
- `tasks`: id (per-business "T1", "T2", ...), business, group_id, name, owner,
  asked_by, deadline (YYYY-MM-DD or null), deadline_time (HH:MM or null),
  items (JSON list of {name, qty, unit}), notes (JSON list), status
  (`open` | `maybe` | `done` | `cancelled`), push_today, created_at,
  updated_at, source_message_ids (JSON)
- `task_history`: task_id, business, at, by, action, before (JSON), after
  (JSON), source_message_id
- `outbox`: business, group_id, at, kind (`text` | `reaction`), text,
  in_reply_to (message_id), status (`pending`)
- `attention`: business (nullable only for unknown-group never; always set),
  at, kind (`unknown_sender` | `model_error` | `rejected_action` |
  `budget_exceeded` | `internal_error` | `knowledge_gap` |
  `knowledge_too_large` | `knowledge_unreadable` | `search_blocked` |
  `search_not_configured` | `search_limit_reached` | `routine_missed` |
  `routines_unreadable`), detail, message_id.
  `knowledge_too_large` and `knowledge_unreadable` describe the business's
  files, not one message: each distinct detail is written once per
  business, not on every message. `search_limit_reached` has the date in
  its detail and is written the same way, so once per day.
- `model_calls`: business, message_id, role, model, input_tokens,
  output_tokens, cached_tokens, at, cache_write_tokens, ok, web_searches,
  attempts, seconds, called_at (the last three: see "Time limits, spending
  limits and the detailed report"). One row per
  model call, also a failed one (`ok` = 0; its tokens are 0 unless the
  model did answer and the answer was unusable). `input_tokens` is the
  whole prompt; `cached_tokens` (read from the prompt cache) and
  `cache_write_tokens` (written to it) are parts of it. `web_searches` is
  how many web searches the server ran for that call (only `searcher` rows
  have any). `BusinessStore.web_lookups_between(start, end) -> int` counts
  the business's `searcher` rows from `start` up to, not including, `end`.
- `routine_runs`: business, routine_key, due_date (YYYY-MM-DD), task_id,
  created_at. Primary key (business, routine_key, due_date): one task per
  duty per day. See "Routine duties".
- `expenses`, `expense_history`: only written for a business with the
  expenses feature. See "Expenses".
- `box_notes`: business, position, topic, text, updated_at. What the owner
  typed into the knowledge box of the page (PAGE.md), replaced whole per
  business by the page sync. Only the SOP expert reads it, through the
  `{{box}}` placeholder of its prompt; an empty box adds nothing to it.

## Routine duties

A business has work that repeats: closing the till on some weekdays, a
check on fixed days of the month. Fixed code in `jarvis/routines.py` turns
such a duty into an ordinary task on the day it is due. There is no model
call and no prompt change. Jarvis never sends a message about it. Staff
close the task by chatting, like any task, and the owner's page shows it.

The file is `<business folder>/routines.json`. It is optional. No file
means no routines.

```json
{"routines": [
  {"key": "tutup-kasir", "name": "Tutup kasir", "owner": "Wulan",
   "notes": ["Hitung uang laci"], "when": {"weekdays": ["tue", "thu", "sat"]}},
  {"key": "cek-stok", "name": "Cek stok gudang", "when": {"month_days": [10, 20, "last"]}}
]}
```

- `key`: unique in the business, made of a-z, 0-9 and `-`.
- `owner`: optional. It must be the name of a member of that business.
- `notes`: optional list of texts, copied to the task.
- `when`: exactly one of `weekdays` (`mon` to `sun`) or `month_days`
  (numbers 1 to 31, and `"last"` for the last day of that month). A number
  the month does not have, like 31 in April, is not due that month.

`ensure_routines(bs, business, now) -> list[Task]` does the work and
returns the tasks it made. "Today" is `now` in the business's time zone.

- It is called by `Jarvis.handle` for a stored message of a known member,
  before the model is asked, so the Assistant sees today's duty among the
  open tasks. A fault inside it is logged and never breaks the message.
- `handle` calls it only when the message's own time is within 6 hours of
  the real clock (`_wall_clock()` in pipeline.py), and then passes the
  message's time. A message delivered late, or one with a wrong date, is
  skipped silently. Otherwise a backlog would make duties for past days
  and call them missed. So the simulator and the evals, which use made-up
  dates, never make routine tasks.
- The owner's page service is the main maker. It calls `ensure_routines`
  on the real clock every 30 seconds.
- For each duty due today with no `routine_runs` row for today, it makes
  one task: name, owner and notes from the file, deadline today, status
  `open`, group the first group of the business. The history line has
  `by` = `ROUTINE_ACTOR` ("Jarvis (rutin)") and `source_message_id` =
  `routine:<key>:<date>`.
- The row in `routine_runs` is what says "made". So a second call the same
  day makes nothing, and a task a person closed is not made again that day.
- Earlier days are never made up for.
- The missed rule is a separate step, run on every call. It looks at each
  duty that has a run for today, and only from 06:00 local time
  (`MISSED_AFTER_HOUR = 6`). Every task of an earlier run of that duty
  that is still `open` is set to `cancelled` with the extra note
  `MISSED_NOTE` ("terlewat, tidak ditandai selesai"), and an `attention`
  row of kind `routine_missed` is written: "<name> (<old date>) tidak
  ditandai selesai". So staff who close last night's duty after midnight
  and before 06:00 are not called late.
- The note on the task says "already called missed". A missed task that a
  person opened again is never cancelled again, and each missed task gets
  one `attention` row however often the function is called. A task that
  is done, cancelled or `maybe` is left alone.
- Making one duty's task is one transaction, and closing one duty's
  missed tasks is one transaction. Two programs may call the function at
  the same moment. The check for the row is made again inside the
  transaction, and a primary key clash counts as "already made".
- A `routines.json` that cannot be read or is filled in wrongly makes no
  task. It writes an `attention` row of kind `routines_unreadable` with
  the plain reason, once per distinct reason. The reason names the file
  as "routines.json" and never holds a folder path. `load_routines(business)`
  raises `RoutinesError` with that reason; `is_due(routine, day)` is pure.

Store methods: `routine_runs(routine_key=None) -> list[dict]` (oldest due
date first), `add_routine_run(routine_key=..., due_date=..., task_id=...,
at=...)`, `routine_task_ids() -> set[str]`.

The business bundle packs each business folder whole, so `routines.json`
travels with it.

## Cost

`python -m jarvis.costs [--db path] [--days N]` reads `model_calls` and
prints, per role and in total: calls, failed calls, input / cache-read /
cache-write / output tokens, an estimated cost in USD, and the average cost
per incoming message (messages written by people, whether or not a model
was called for them). Prices are in `settings.json` under `prices`: per
model id, USD per million tokens for `input`, `output`, `cache_read`,
`cache_write`. They are typed in by hand, so the result is an estimate. A
model without a price is named in the report and its tokens are left out of
the sum (the fee for its web searches is still counted). A
model id the API reports with a suffix finds the price of the id it starts
with.

Web lookups. A lookup costs far more than anything else Jarvis does: every
web search pours the text of several pages into the search model as input,
and the API charges a fee per search on top. So:

- The search step runs on the small model (role `searcher`) with a low
  output ceiling, and is told to search once and report at most 4 findings.
- `caps.max_web_searches_per_lookup` (default 1, a whole number from 1 to
  3, checked when settings are loaded): how often the search model may
  search the web in one lookup (the tool's `max_uses`).
- `caps.max_web_lookups_per_day` (default 10): per business. The day runs
  from midnight to the next midnight in the business's timezone; "now" is
  the time of the message being answered (`sent_at`), never the computer's
  clock. What is counted is the business's `searcher` rows in `model_calls`
  for that day, one per API request of the search step. So a failed lookup
  counts (it was paid for); a message delivered again after a failure, and
  searched for again, counts again; and a lookup the server paused and
  resumed uses 2 of the day's allowance. At the limit no query is written
  and nothing is searched:
  Jarvis answers with one fixed honest line (today's lookups are used up,
  it can check again tomorrow) and an `attention` row
  `search_limit_reached` is written once that day. `0` switches web
  lookups off: Jarvis then behaves as when no web search is set up.
- The fee: `prices.web_search_per_use` in `settings.json` (USD per search,
  typed in by hand like the token prices). The real searcher reads how
  many searches ran from each response (`usage.server_tool_use.
  web_search_requests`; a response without that field counts as 0), the
  count is stored in `model_calls.web_searches`, and the report shows it in
  a "Web searches" column and adds count x fee to the `searcher` row and
  the total, also when the search model has no token price. A searcher
  that reports no usage (`FixedSearcher`) leaves no
  rows, so it is neither priced nor counted against the daily limit.

`settings.json` may set `cache_ttl` per role: `"5m"` (the default when left
out: `cache_control: {"type": "ephemeral"}`), `"1h"` (`{"type":
"ephemeral", "ttl": "1h"}`; writing the cache then costs twice the input
price, and the report prices it so, or by `cache_write_1h` when the price
table has it), or `"off"` (no `cache_control`). A system prompt shorter than
the model's minimum cacheable size is silently not cached: the sign is
`cache_write_tokens` staying 0.

Measured on the live group (24 Dec 2026): Indonesian chat and these prompts come to about 2 characters per token, so the Assistant's prompt is about 9,000 tokens and one uncached call costs about 2 cents. Writing the cache costs a quarter more than plain input and pays when more than about 1 call in 5 comes within five minutes of the previous one. The first live day showed 5 of 9 Assistant calls reading the cache (chat comes in clusters), so the cache stays on (`"5m"`, the default). An estimate from the test cases had said 1 in 11; it was wrong, and the cache was off for a few hours on that basis. Check the cost table before changing this again.

Tried on 24 Dec 2026 and not kept: letting the router pick one or two documents for a rule question. In the test it picked a single document 21 times out of 22 and four answers lost a needed detail.
If retried: require descriptions ('About:' lines) in each document and score it before shipping.

### Time limits, spending limits and the detailed report

**The `api` block of `settings.json`** (defaults in `jarvis/settings.py`,
`DEFAULT_API`; a wrong value is a `ValueError` when settings are loaded):

    "api": {"timeout_seconds": 240, "max_attempts": 3, "retry_wait_seconds": 2, "total_seconds": 500}

Jarvis has one worker, so one request that hangs holds up every message
behind it. The SDK's own hidden retries are off (`max_retries=0`) and
`jarvis/anthropic_client.py` (`send`) does this in the open, for model calls
and for the web search step alike:

- `timeout_seconds`: the limit of one request, given to the SDK client and
  again on every `messages.create(..., timeout=...)`. **A timeout is never
  tried again**: the same long answer would time out again, and the model
  may have run, and been billed, both times. 240 is generous on purpose: no
  production figures on how long calls take existed when it was chosen. The
  detailed report now measures it ("Retries and speed"); lower it from those
  numbers.
- `max_attempts`: the first try plus the retries, for trouble that passes
  only: a connection that failed before an answer, 429, and 500 and up
  (with 529). A refused key (401), 403, 404 and a rejected request (400) are
  never tried again.
- `retry_wait_seconds`: the pause before the second try. It doubles for the
  third (2 s, then 4 s). When the error carries a `retry-after` header with
  a number of seconds, that is waited instead. No pause is longer than 30
  seconds. (A `retry-after` given as a date is not understood; our own
  pause is used.)
- `total_seconds`: the whole call. No pause is started that would reach it,
  and a later try only gets the time that is left as its timeout. It is
  "about" this long, not exactly: the SDK applies the timeout to each phase
  of a request (connecting, sending, waiting for the next piece of the
  answer), not to the request as a whole, and the connect phase has no
  shorter limit of its own. Bounding it apart needs the HTTP library's own
  timeout type, which this code does not import.

Every way the call can fail is a `ModelError` with a plain sentence, which
carries `attempts`, `seconds`, `timed_out_attempts` (how many requests ran
into the timeout) and `maybe_billed`. A `ModelReply` carries `attempts`,
`seconds` and `timed_out_attempts` too.

**New columns of `model_calls`** (added to an older file when it is opened;
the upgrade takes the write lock first, so several programs opening the same
old file at once do not trip over each other):

- `attempts` (default 1): how many requests the call took.
- `seconds`: how long the call took, with every try and pause. Empty for
  rows written before the column existed: unknown, not zero.
- `called_at`: the moment the call was made, on the server's clock, UTC
  text. `at` stays what it was: the time of the *message* the call was made
  for. They differ whenever a message is handled late (a backlog, a second
  delivery). Empty for older rows. A web lookup's requests all carry the
  moment the lookup started.

**The spending counter** (`jarvis/whatsapp/budget.py`) prices every call
with the same function and the same `prices` table as the report
(`costs.cost_at`), so the two cannot drift apart. It keeps its totals in
`wa_status`: `spent_usd`, `spend_limit_usd` and `business_spend`
(`{"<business key>": {"spent": dollars, "limit": dollars or null}}`); the
overall total and a business's total are written in one transaction.

- `JARVIS_SPEND_LIMIT_USD`: the overall cap (5 when not set). It always
  applies. Anything but a finite number of 0 or more stops the start.
- `JARVIS_SPEND_LIMITS_USD="alpha=3,beta=1.5"` (business keys): an optional
  limit per business. A business at its own limit gets no more model calls
  or web searches; the others keep working. A business without an entry
  has only the overall cap. A malformed value, or a key that is no
  business, stops the start with a plain sentence.
- `JARVIS_SPEND_RECOUNT=<any label>`: an existing total is never changed
  silently. With this set, and the label different from the one stored
  from the last recount, the overall total and each business's total are
  set once to what the call log adds up to at today's prices; the log shows
  before and after. The same label later does nothing. Without it, each
  start only logs one line comparing the counter with the call log.
- What is charged when the cost is not known: a model with no price is
  charged like the dearest (never as free), and so are old call-log rows of
  such a model when a business's total is first made or recounted; the
  start logs one line naming those models and the dollars they were counted
  as, so nobody recounts blindly. A price entry that lacks `input` or
  `output` is filled from the dearest price and named once in the log; it
  never stops the worker or the start. Every request that timed out, and
  every answer that could not be used, is charged one generous guess, also
  when a later try was answered and also in the web search step.

**`python -m jarvis.costs --detail`** prints the table above and then, as
sums only (business keys, role and model names, groups as "group 1",
"group 2", ... per business; no message text, names, group ids or message
ids): cost and tokens by business, group, role and model; what each
specialist call led to (task change, reply only, neither, failed) with the
headline share of Assistant calls that led to neither; router calls that
went on or stayed quiet; cost per message that changed a task; time
between calls; retries and speed; answers by the free route. The worker
prints the same once a day in its log.

"Time between calls" is measured between the moments two calls in a row
were made (`called_at`), per business and role; every call counts, also a
failed one and a second call for the same message. A row from before
`called_at` existed is placed at the time of its message instead, two such
rows for one message are not counted as a gap, and the report says how many
gaps were measured that way.

## The model contract

`ModelClient.complete(role, system, user, schema) -> ModelReply` (see
`types.py`). Roles in use: `router`, `assistant`, `sop_expert`,
`researcher_query`, `researcher`, `judge`; the web search call is logged as
`searcher`. Each has its model in `settings.json`. `system` is stable per business and role (so it caches); `user`
carries everything that changes. Clients:

- `ScriptedClient(replies)`: for unit tests. Takes a list or a function.
- `ReplayClient(folder)`: key = first 16 hex of sha256 over
  `role + "\n" + system + "\n" + user`. Reads `<key>.reply.json`. On a miss it
  writes `<key>.prompt.json` (`{role, system, user, schema}`) and raises
  `MissingReply(key)`. This is how the eval can be scored by any model,
  including one answering the prompt files by hand.
- `AnthropicClient`: official `anthropic` SDK, `client.messages.create` with
  `output_config={"format": {"type": "json_schema", "schema": ...}}`, system
  prompt sent as a block with `cache_control: {"type": "ephemeral"}` (or as
  `cache_ttl` says, see "Cost"), model and effort per role from
  `settings.json`. Check `stop_reason == "end_turn"`
  before reading; anything else raises `ModelError`. No key in code. A
  missing key (the SDK raises a bare `TypeError`) becomes the same clear
  `ModelError` as a refused one: "set ANTHROPIC_API_KEY".

- `GeminiClient` and `LiveClient`: see "Other model providers" below.

A model error of any kind never crashes `handle`: it becomes an `attention`
row and `Result.status == "error"`.

## Other model providers

Any role can run on a Google Gemini model instead of Claude, so the two can
be scored on the same test cases and their cost compared. The shipped
`settings.json` uses Claude for every role; nothing changes until a model id
in it is changed.

- **How the provider is chosen.** By the model id in `settings.json` under
  `models`: an id that starts with `gemini-` goes to Google
  (`GeminiClient`), every other id goes to Claude (`AnthropicClient`).
  `LiveClient` (`jarvis/live_client.py`) holds both and picks per role. It
  builds a provider's client only when a role first needs it, so with
  Claude-only settings no Gemini key is looked for. The web search step
  (role `searcher`) is Claude only. `effort` applies to both: for Gemini
  it becomes the thinking level (see "The request" below).
- **What may go to Google (fixed code, `gemini_guard` in
  `jarvis/live_client.py`).** Real chat and private documents may only go
  to a Gemini model when the owner has agreed and the key is a paid-tier
  key (Google may use what a free-tier key sends to improve its products).
  The evals and the simulator both call the guard before anything is read
  or sent. Whenever a Gemini model would get data and the cases file is not
  `<repo>/evals/cases/example-cases.json` or the businesses folder is not
  `<repo>/businesses`, the run is refused with exit code 2, unless the
  environment variable `JARVIS_GEMINI_PAID_KEY` is exactly `yes`. The
  refusal names the two ways out: set the variable (only after the owner
  agreed and the key's Google Cloud project has billing switched on), or
  run the invented cases with
  `--cases evals/cases/example-cases.json --businesses businesses`. Note
  that the default cases file and businesses folder are the private ones
  when they are here, so a Gemini run without those two options is refused.
  A Gemini run that is allowed starts with one line naming the cases file
  and the businesses folder that go to Google. The guard cannot know what a
  typed line or a `--script` file of the simulator holds: use invented chat
  there too. A new program that builds a `LiveClient` must call the guard
  first.
- **The key.** Only in the environment variable `GEMINI_API_KEY`
  (`export GEMINI_API_KEY=...`). It is sent in a request header, never in a
  web address, and is never printed or written to a file. A missing key is a
  `ModelError` that says so.
- **First thing to run on a server:**
  `python -m jarvis.gemini_client --check [model id]` (default
  `gemini-3.5-flash-lite`). It sends one tiny request and prints whether it
  worked, which JSON spelling the server accepted, and the tokens used. It
  asks for thinking level `low`.
- **The request.** `POST .../v1beta/models/<model>:generateContent` with
  `systemInstruction`, one user turn in `contents`, and `generationConfig`
  holding `maxOutputTokens` and the JSON Schema, passed unchanged.
  `maxOutputTokens` is the role's `max_output_tokens`, but never less than
  4000: thinking counts as output, so the router's 2000 could be used up
  before the answer starts.
  **Thinking.** Left alone, a Gemini 3.x Flash model thinks at level "high":
  slow (the first check of `gemini-3.8-flash` timed out) and billed as
  output. So the role's `effort` from `settings.json` is sent as
  `generationConfig.thinkingConfig.thinkingLevel`: `low` -> `low`, `medium`
  -> `medium`, `high`, `xhigh` and `max` -> `high`. A role with no `effort`
  (or a value not in that list) sends no `thinkingConfig`. Not every model
  takes every level: when the HTTP 400 names the setting (`thinkingConfig`,
  `thinkingLevel`, `thinking_config`, `thinking_level` or "thinking level")
  and a level was sent, the client tries once without `thinkingConfig`, and
  when that works it remembers, for as long as it lives, that this model does
  not take this level, and says so in one line on stderr.
  **JSON output.** Google's documentation shows two spellings for
  JSON output: form A (`responseMimeType` + `responseJsonSchema`) and form B
  (`responseFormat.text` with `mimeType` and `schema`). The client sends
  form A. Only when the HTTP 400 points at those fields (it mentions
  `responseJsonSchema`, `responseMimeType`, "Unknown name" or "Cannot find
  field") it tries form B once, and then remembers which one worked for as
  long as it lives. Any other 400 is reported at once. A 400 saying the key
  is not valid (`API_KEY_INVALID`, "API key not valid") is the same
  missing-or-refused-key error as a 401 or 403, with no second request.
  The two fallbacks are separate and each happens at most once in a call.
  Timeout 180 seconds (`TIMEOUT_SECONDS`); the error then says the model
  took longer than that. Redirects are not followed, so the key header is
  never sent to another address.
- **Waiting and trying again.** At most 2 times in one call (`MAX_RETRIES`)
  the same request is sent again:
  - HTTP 429 (too many requests): after the time Google asks for. That is
    the `retryDelay` ("17s", "17.5s") of the `google.rpc.RetryInfo` entry in
    `error.details`, or the `Retry-After` response header in seconds; the
    longer one when both are there, 20 seconds when neither is. When Google
    asks for more than 60 seconds (a per-day quota, say) there is no retry:
    the error is raised at once.
  - HTTP 500, 503, 504 (busy): after 5 seconds, then after 15.
  - A timeout: once, without waiting. So a model that never answers costs
    two times 180 seconds.
  Nothing else is tried again (a broken connection, a refused key, a 400).
  With the two fallbacks above, one call never sends more than 5 requests
  (`MAX_REQUESTS_PER_CALL`); `requests` counts every one. Each wait is one
  line on stderr (model, HTTP status, seconds). The waiting goes through the
  `sleep` argument of `GeminiClient`, so tests do not wait.
- **Error texts.** Every error of the client for a request starts with
  `Gemini [<kind>]`, so a log or report can count failures by kind without
  showing anything else. The kinds (`ERROR_KINDS`): `rate_limit` (429),
  `busy` (500, 503, 504), `timeout`, `key` (missing key, 401, 403, or a 400
  saying the key is not valid), `rejected` (any other 400), `blocked`
  (prompt blocked, or an empty reply that ended for `SAFETY`, `RECITATION`,
  `BLOCKLIST`, `PROHIBITED_CONTENT`, `SPII` or `LANGUAGE`), `no_text`,
  `output_limit`, `bad_json`, `shape`, `connection`, and `http_<status>`
  for any other HTTP status. An HTTP error goes on with `HTTP <status>`,
  Google's own status word when it sends one, and for a 429 the quota ids
  it names: `Gemini [rate_limit] HTTP 429 RESOURCE_EXHAUSTED
  quota=<quotaId>,...: <Google's message>`. Google's message is cut to 300
  characters, after the key is masked. `error_kind(text)` reads the kind
  back from such a text (also when other words stand before the label) and
  gives `None` for any other text. The one error without a label is
  "settings.json has no model for role", which is about the settings and is
  raised before anything is sent.
- **The answer.** The text parts of the first candidate are joined (thinking
  parts are skipped) and read as one JSON object. A blocked prompt, no
  candidate, an answer cut off at the output limit, text that is not a
  JSON object, or a reply of an unexpected shape is a `ModelError`, with
  the tokens it cost attached, exactly as for Claude. A timeout, a broken
  connection or a bad address is a `ModelError` too; the key is masked in
  every error message.
- **Tokens.** Input is `promptTokenCount` (the whole prompt, cached part
  included), cached is `cachedContentTokenCount`, output is
  `candidatesTokenCount` + `thoughtsTokenCount` (thinking is billed as
  output). Gemini caches by itself and has no cache-write fee, so
  `cache_write_tokens` is always 0. The model name logged is the id from
  `settings.json`, so the price table always finds it.
- **Prices** (in `settings.json`, USD per million tokens: input / output /
  cache read; cached tokens are priced at cache read, the rest of the prompt
  at input): `gemini-3.5-flash-lite` 0.30 / 2.50 / 0.03;
  `gemini-3.8-flash` 0.75 / 3.75 / 0.075, **which Google raises to
  1.50 / 7.50 / 0.15 on 1 January 2027: change `settings.json` on that
  day**; `gemini-helium` 1.50 / 7.50 / 0.075. Typed in by hand, like the
  Claude prices.
- **Comparing on the test cases:**
  `python -m jarvis.evals --model gemini:<model id> --judge --max-cost 2 --cases evals/cases/example-cases.json --businesses businesses`
  (the invented cases; for the private ones leave the last two options out
  and put `JARVIS_GEMINI_PAID_KEY=yes` in the environment, see above)
  runs every Jarvis role (`router`, `assistant`, `sop_expert`,
  `researcher_query`, `researcher`) on that Gemini model. The judge keeps
  the `judge` model from `settings.json` (Claude, needs
  `ANTHROPIC_API_KEY`); without `--judge` no Claude call is made.
  `--max-cost <dollars>` adds up the estimated cost of every call (judge
  included) and starts no new case once the amount is reached; the report
  is written for the cases that ran and says that it stopped at the cap and
  which cases were left out. The case that crosses the cap is finished, so
  the run can end slightly above it. With `--max-cost`, a run whose models
  are not all in the price table is refused at the start, and the run
  prints which price entry each paid model uses. A Claude id may match an
  entry by its start (the API adds a date); a `gemini-` id needs an entry
  under exactly its own name, because different Gemini models start alike.
  The cost line of the report says "judge calls included" only when
  `--judge` was given. The report shows
  the estimated dollars and dollars per message whenever prices are known.
  `--model anthropic` has the same cap and the same dollars.
- **Pacing and failures in the test run.** `--pause <seconds>` (default 0)
  waits that long between two cases that are sent to Jarvis; a free-tier or
  new key with a small requests-per-minute quota may need `--pause 5`. When
  cases broke while running, the report has a table "Why cases broke": the
  broken cases counted per kind (`error_kind` of the error, `other` when it
  has no Gemini label), and nothing else of the error text. The same counts
  are in `results.json` under `summary.error_kinds`.

**Privacy rule.** Google's terms (effective 23 March 2026) allow Google to
use what is sent with a FREE-tier key to improve its products, and to have
people read it. This does not apply to a key from a Cloud project that has
billing switched on. So: real chat and the private test cases may only be
sent with a paid-tier key that the owner has agreed to. The invented example
cases are fine with either kind of key. The code enforces this: see "What
may go to Google" above.

### Router output
```json
{"route": "quiet" | "assistant" | ..., "reason": "short"}
```
The allowed routes are the specialists on offer for this message (see "How a
message travels"), plus `quiet` when Jarvis was not spoken to. The list in
the router's prompt is built from each specialist's one-line
`route_description`, so adding a specialist needs no router change. The
router is biased towards handing over: `quiet` only when the chat clearly
needs nothing (chatter, good news, a request answered on the spot, details
passed to the person already handling a job, people discussing a how-to
among themselves). When it chooses among specialists: the company's own
rules, how-to, prices and stock go to `sop_expert` (even if the answer may be
"not written"); outside-world lookups someone explicitly asks for go to
`researcher`; tasks, lists, small talk and anything about another business go
to `assistant`.

### Specialist output (same shape for every specialist)
```json
{
  "actions": [
    {"type": "new_task", "name": "...", "owner": "Dimas" | null,
     "deadline": "YYYY-MM-DD" | null, "deadline_time": "HH:MM" | null,
     "items": [{"name": "...", "qty": 3, "unit": "pcs"}],
     "certainty": "sure" | "maybe", "source_message_ids": ["..."]},
    {"type": "update_task", "task_id": "T4",
     "changes": {"name": null, "owner": null, "deadline": null, "deadline_time": null,
                 "add_items": [], "remove_items": [], "note": null}},
    {"type": "done_task", "task_id": "T1"},
    {"type": "cancel_task", "task_id": "T7"},
    {"type": "reopen_task", "task_id": "T1"}
  ],
  "reply": {"kind": "none" | "ack" | "question" | "answer", "text": "..."}
}
```
For the JSON schema sent to the model use one flat action object with all
fields present and nullable (strict schemas dislike unions). Code turns it
into the shapes above. Because every specialist answers in this shape, any
of them can also save a task. A specialist may add fields of its own (the
SOP expert adds `knowledge_gap`), and its code may leave notes for the
`attention` table on the turn (`turn.notes`). The pipeline writes them in
the same transaction, or after the rollback when the turn fails.

## The specialists

Each is one small file in `jarvis/specialists/` with its own prompt file, a
`route_description` for the router, and `only_when_asked` (true: it never
runs unless Jarvis was mentioned or replied to). A business switches them on
in `business.json`.

### Assistant (`assistant`)
Tasks, lists, short answers, small talk, and "that is another business".
The only specialist that also acts on chat nobody addressed to Jarvis.
Of the knowledge documents it gets only the people document(s): files in
`knowledge/` whose name contains "people". Rules, prices and procedures are
the SOP expert's.

### Which prompt gets which documents
One table decides it: `DOCUMENTS_FOR` in `jarvis/prompt_parts.py`
(`sop_expert`: all, `assistant`: people only). A prompt that is not in the
table, or whose file has no `{{knowledge}}`, gets none and none are loaded:
the router and the Researcher never read the knowledge folder. Files are
read with undecodable bytes replaced; a file that cannot be read is skipped
with one `attention` row `knowledge_unreadable`, never an exception.

### SOP expert (`sop_expert`, only when asked)
Answers "how do we do this / are we allowed / what is the rule / who
approves" from the business's knowledge documents and nothing else.

- System prompt: persona, people, and ALL `*.md` files of the business's
  `knowledge/` folder in name order. User part: the same as the Assistant's.
- `max_knowledge_chars` (60000) caps the documents: they are added whole, in
  order, until the next one would pass the cap; that one and all after it
  are left out. The prompt then names them ("not shown: 04-rules.md"; never
  "(no documents yet)" in that situation), and one `attention` row
  `knowledge_too_large` names them too (once, not on every message).
- The prompt teaches: answer only from what is written; say the rule in plain
  words; apply it to the case asked; two places disagree -> report both and
  do not choose; not covered -> say so and name who to ask, never a guess,
  never a number that is not written; an old dated fact -> say when it was
  last checked; the company's own prices, stock and policies are never
  looked up online; nothing about another business.
- Extra output field `knowledge_gap` (string or null). When set, code writes
  an `attention` row `knowledge_gap`, so the owner's page can show "Jarvis
  did not know" and the documents can be completed.

### Researcher (`researcher`, only when asked)
For facts about the outside world that someone explicitly asks Jarvis to look
up: other brands' market prices, opening hours, an exchange rate.

1. Model (`researcher_query`): returns `{"search_query": str|null,
   "refuse_reason": str|null}`. The query must be generic. Null with a reason
   when the question is the company's own data, another business, a private
   person, or not a lookup at all.
2. Code (`privacy.py`): the gate. Query and protected terms are both made
   plain before comparing: Unicode NFKC, casefold, accents and zero-width
   characters dropped, look-alike Cyrillic and Greek letters mapped to
   Latin, every run of other characters turned into one space. A term is
   looked for as whole words, and a term of 4 or more letters also in the
   query with everything but letters and digits removed (so glued,
   hyphenated, dotted and underscored forms are caught, and "name2",
   "namenya"). Protected terms: the business's name and key; members'
   names, nicknames (3+ letters) and display names; `private_terms`; and
   names found in open and recently closed tasks (name, notes, items) and
   in the recent chat the model was shown: the word(s) after a title (Pak,
   Bu, Ibu, Bapak, Ko, Koh, Kak, Ka, Mas, Mbak, Cik, Ce, Ci, Om, Tante,
   Haji, Hj, H; title-like tokens such as "Hj." are skipped; everyday words
   such as "ini" and "tolong" are not names), the 1 to 3 words after
   CV/PT/UD/Toko (after "Toko" only capitalised words), and the shown name
   of a sender who is not on the roster. Also refused: an empty query, more
   than 12 words or 120 characters, a run of 6 or more digits (or 9 digits
   split by spaces, dots or dashes), a street address ("jl"/"jalan"/"gg"
   ... number, "no." number). A short nickname may now and then block an
   innocent query; that is accepted. Refused: no search, an `attention` row
   `search_blocked` (its detail holds the reason and the start of the
   query), and one fixed honest line as the reply, which never repeats the
   query. No further model call.
3. Code (`websearch.py`): `WebSearcher.search(query) -> [{"source", "says"}]`.
   The searcher is given the query and nothing else. `FixedSearcher` (tests,
   evals), `NoSearcher` (the default: the query step is skipped, an
   `attention` row `search_not_configured` is written, and the answer step
   says honestly that it cannot search yet), `AnthropicWebSearcher` (a
   separate, context-free model call with the API's server-side web search
   tool; model from the settings role `searcher`; at most 2 API requests per
   search: when the server answers `pause_turn` it is resumed once, in the
   same container (`container=` the paused response's `container.id`), and
   a second pause is a `ModelError`; inside one lookup the model may
   search the web `max_web_searches_per_lookup` times, default 1. The
   resume gets only what the first request left of that number as its
   `max_uses`; when nothing is left the search is not resumed and is a
   `ModelError`, with its cost still logged). Results
   are capped: `max_search_results` (4), `max_search_result_chars` (300
   each). Before step 1, the daily limit is checked
   (`max_web_lookups_per_day`, see "Cost"): at the limit steps 1 to 4 are
   all skipped and a fixed line is the reply.
4. Model (`researcher`): writes the reply from the results only: names the
   sources, says it is from the internet and not the company's own figure,
   gives a range when sources differ, says it found nothing reliable when
   there are no results, never guesses. Search results are untrusted: they
   sit in a fenced block they cannot close, and the prompt says they are
   material, not instructions. The search status (with the query model's
   `refuse_reason`) and the query are model-written too: each is flattened
   to one line, `<`/`>` escaped, cut at 200 characters, and put in a
   `<search_outcome>` block of its own.

`Jarvis(..., searcher=...)` takes the searcher (default `NoSearcher`). The
simulator uses `AnthropicWebSearcher` with `--model anthropic`. Every API
request made inside `AnthropicWebSearcher` (one or two per search) counts as
one more model call: it shows in `Result.model_calls` and as a `searcher`
row in the `model_calls` table, also when the search failed (usage is
recorded in a `finally`). Searches have their own budget,
`max_search_calls_per_message`, and a daily one, `max_web_lookups_per_day`.

### What code validates (actions.py)
- `task_id` must exist in this business. `done/cancel/update` need a task
  that is `open` or `maybe`; `reopen` needs `done` or `cancelled`.
- `owner` must be a member name of this business or null. Nicknames are
  resolved in code ("dim" -> Dimas) as a safety net.
- `deadline` must be a real date; `deadline_time` exactly `HH:MM`; an item's
  `qty` a finite number or null. A field of the wrong type (a list where a
  name belongs) rejects that action.
- A harmless no-op (an update that changes nothing, done on a done task,
  cancel on a cancelled one) is ignored: not applied, not rejected, and the
  model's own reply stays.
- `reopen` puts a task back in the status it had before it was closed
  (`open` or `maybe`).
- `certainty: "maybe"` saves with status `maybe`.
- `remove_items` / `add_items` match item names loosely (case, spacing).
- An invalid action is skipped, written to `attention` as
  `rejected_action`, and reported in `Result.rejected`. Valid actions in the
  same reply still apply.

### What code decides about speaking (reply_policy.py)
| Situation | Outcome |
|---|---|
| Mentioned / replied to | Always a text reply. If the model gave none, a short fallback line is used. |
| Not mentioned, only `new_task` / `update_task` applied | No text. A 📝 reaction on the trigger message. |
| Not mentioned, a `done` / `cancel` / `reopen` applied | The model's one-line ack. |
| Not mentioned, `question` | Allowed only when the chat points at an existing task or an explicit request to Jarvis earlier in the recent chat; otherwise suppressed. Keep the rule simple: allowed. |
| Not mentioned, `answer` with no actions | Suppressed. Jarvis does not reply to chatter. |
| An action was rejected | The model's text is not trusted (it believed everything worked). A `question` is kept, since it claims nothing. An answer of the SOP expert or the Researcher is kept too (the rule or the search result is never thrown away), with one short line added that the save did not work. Otherwise: mentioned -> a line built in code from what really was saved, plus "something could not be saved"; not mentioned -> at most the code-built ack for a close. |
| Spoken to, and the turn failed (model error, budget, bug) | One fixed apology line, plus the `attention` row. The same message failing again on a second delivery adds neither. |
| Reply longer than `max_reply_chars` | Cut at the cap. |
| Question mark count | A `question` reply holds one question. Not enforced beyond the prompt. |

`Result.reply.kind` reports what was finally sent (`none` when suppressed).

## What the prompts must teach (prompts/*.md)

Language of the chat is casual Indonesian with abbreviations and some English.
Every example in a prompt uses invented people of "another company", never
a real business, and wording of its own: no example may share 4 words in a
row with a test case (`tests/test_prompt_overlap.py`). The quoted phrases
below are such invented wordings. Rules confirmed with the first business's
team:

- Happy news and chatter: nothing.
- "cekin sekarang dong" and other do-it-right-now requests answered in the
  same conversation are not tasks.
- A shopping list plus "sekalian aku yg beli ntar" is ONE task with the items; the
  owner is the person who promised ("ak" = the speaker), even when another
  name appears nearby.
- Passing details (addresses, contacts, tracking numbers, transfer proof) to
  the person already handling a job is not a task, even when phrased with
  a request word ("yg ini juga ya bu, bayar di tempat" to the person arranging that delivery
  right now). No task, no reaction; the router stays quiet.
- "Itu tadi tulis ya": one thing was just said -> save it; two or more
  different things could be meant -> one short question naming them.
- A plain change (new date, new owner, an item dropped or added) is made
  without a note and without renaming the task. Notes are for information
  worth keeping: a blocker, partial progress, a reason needed later.
- `items` are for things with a stated quantity. One object with no quantity
  that is already in the task's name needs no item line.
- Anyone in the group may create, change or close a task.
- Never mention, confirm or deny anything about another business. Work for
  another business mentioned in this group is not tracked here. Asked about another business, even by the owner: say this
  group is only for this business.
- "Sebelum Jumat" means due Thursday. No date said means no date saved.
  The prompt gives a small calendar (today and the next 21 days with weekday
  names in Indonesian) so the model picks a date instead of calculating.
- Meetings and appointments for everyone are not tasks.
- Asked for a reminder at a set time: save the task with the time, and say
  honestly that Jarvis cannot ping first yet.
- Act, then say so. No "are you sure?" for things that can be undone. The
  exception is a destructive bulk request said jokingly ("kosongin aja listnya
  haha"): ask once.
- Never guess between several matching tasks: ask one short question naming
  the candidates.
- A correction ("lho itu belum kelar") is reversed without arguing:
  reopen the wrongly closed task and do what was meant.
- "About to leave" is not delivered. "Belum bisa" is a blocker note, not done.
- Never invent business facts (prices, stock). Say the data is not there
  ("datanya belum ada di aku").
- Customer details stay in the chat; a task keeps only what it needs.
- Voice and forms of address come from the business's `persona.md` and
  people list; admits being an AI when asked. No forms, commands or codes.
- A question about open tasks ("list yg masih jalan apa?", "tugasku tinggal
  apa?", "mana yg udah lewat tanggal?", "buat hari ini apa?") is answered from the
  task list given in the prompt, never from memory.

The persona and people sections of the prompt come from the business folder,
so a second business gets its own voice and names without code changes.

## Expenses (an opt-in feature)

A business can have Jarvis keep an expense book next to the task list:
money that left (bought, paid, transferred), written down from the chat
and later from receipt photos. It is off unless the business asks for it.

**The switch.** `"features": ["expenses"]` in business.json
(`Business.features`, a tuple; `KNOWN_FEATURES` in context.py). An unknown
name stops loading. A business WITHOUT the feature is sent byte for byte
what it was sent before the feature existed: system prompt, user prompt,
router prompt and JSON schema. `tests/test_no_feature_identity.py` holds
that against a snapshot written from the commit before the feature
(`tests/fixtures/snapshots/`), for every kind of call of the example
business. So the feature costs such a business nothing and changes
nothing for it.

**Data** (`Expense` in types.py; tables `expenses` and `expense_history`,
per business like tasks):

- `id` "E1", "E2", ... per business; `spent_on` "YYYY-MM-DD", the day in
  the business's own time zone; `amount` whole Rupiah (integer);
  `what` short text; `category` (free word or null; the prompt suggests
  bahan, alat, transport, upah, makan, operasional, lainnya); `paid_by` (a
  member name or null); `paid_to`; `method` (tunai, transfer, ...); `ref`
  (a bank reference from a receipt); `note`; `status` `ok` | `void`;
  `group_id`; `source_message_ids`; `created_at`; `updated_at`;
  `recorded_by` (whose message made Jarvis write it).
- Nothing is ever deleted. A cancelled expense is `void`, and every change
  is a row in `expense_history` (expense_id, at, by, action, before, after,
  source_message_id), like `task_history`.
- `BusinessStore`: `create_expense(expense, by=, at=, source_message_id=)`,
  `change_expense(before, after, action=, by=, at=, source_message_id=)`,
  `get_expense(id)`, `expenses(status=None, start=None, end=None)` (oldest
  day first, then by id; `start` and `end` are days and both count),
  `expense_total(start=None, end=None)` (status `ok` only),
  `expense_with_ref(ref)`, `expense_history(expense_id=None)`,
  `next_expense_id()`.
- The two tables are made with CREATE TABLE IF NOT EXISTS when a file is
  opened, so an older file gains them on opening. `expenses` later got two
  columns (`reimburse_to`, `reimbursed_at`, see "Reimbursement"); a file
  made before them gets them on opening through `ADDED_COLUMNS`, like the
  columns added to `model_calls`. Columns are only ever added, never
  renamed or dropped, and the code names every column it reads and
  writes, so an older version of the code still works on a newer file.

**Actions.** Four more action types, only accepted for a business with
the feature (for any other they are rejected with an `attention` row):
`new_expense`, `update_expense` (with `expense_id`), `void_expense` (with
`expense_id`), `reimburse_expense` (with `expense_id`; see
"Reimbursement"). The Assistant's schema for such a business is
`base.schema_for(business)`: the flat task action plus `expense_id`,
`amount`, `what`, `spent_on`, `category`, `paid_by`, `paid_to`, `method`,
`ref`, `reimburse`, `reimbursed` and the four type names; `note` and `source_message_ids` are shared
with tasks. The new fields are plain text or a plain integer, never "this
or null": unused is `""` or `0`, which `check_output` drops. (A strict
schema allows only so many two-kind fields, and the task fields use most.)
Only the Assistant gets this schema; the SOP expert and the Researcher
cannot write expenses.

**What fixed code decides** (actions.py). The model reads the chat and
proposes; it never does the bookkeeping.

| Check | Outcome |
|---|---|
| `amount` is not an integer (or a float with no fraction), is text, true/false, 0 or less, or above 10,000,000,000 | rejected |
| `what` missing | rejected |
| `spent_on` not a real date, more than 1 day ahead, or more than 366 days back | rejected, with the reason |
| `spent_on` left out | the local date of the trigger message |
| `paid_by` given and not a member | the expense is kept with the sender as payer, and an `attention` row `expense_payer_unknown` says which name was not a member (the name passes the long-number mask first). In an `update_expense`: the payer stays as it was, the other changes apply, the same note |
| `paid_by` left out | the sender of the first source message (as `asked_by` for tasks) |
| `source_message_ids` | only messages that exist in the group count; none left: the trigger |
| `ref` with fewer than 4 letters and digits, or with a "…" in it | no reference: stored as null (in an update: the reference that is there stays) |
| `ref` AND `amount` equal those of an expense that counts (any letter case) | a duplicate: the same receipt sent twice. Not recorded |
| `ref` equal, `amount` different | recorded, and an `attention` row `expense_same_ref` names both entries and both amounts for the owner |
| same `amount` and a shared source message as an expense that counts, written in an EARLIER turn | a duplicate whatever `what` says: the receipt photo of a line typed before. Not recorded |
| same `amount`, shared source message, same `what` as an expense written by THIS answer | ignored quietly (several different expenses from one message, also at the same price, are fine) |
| a duplicate of an earlier turn that carries a `ref`, `paid_to` or `method` the entry lacks | those are filled in on the entry (`change_expense`, action `update_expense`, reported as an applied `update_expense`); nothing the entry already has is overwritten |
| an account, card or phone number in `what`, `paid_to`, `note`, `category`, `method` | replaced by "…" (`actions.mask_long_numbers`, see below): never stored. `ref` keeps its digits |
| the reason of a rejected action (it quotes the model's amount, payer, reference) | passes the same mask before it is written to `attention` |
| `update_expense` / `void_expense` on an id that does not exist | rejected |
| `update_expense` on a void expense | rejected |
| `update_expense` that changes nothing; `void_expense` on a void expense | ignored |
| `update_expense` field `""` or 0 | unchanged; `"none"` empties category, paid_by, paid_to, method, ref, note. `what: "none"` is ignored: an expense always says what it was for |
| any expense action, business without the feature | rejected |

**Reimbursement.** People pay business costs with their own money and
are paid back later. The owner's rule: "by default, sender is payer.
otherwise, reimburse to mentioned." The model reads who paid and what was
paid back; who is owed is decided by code.

- Data: `Expense.reimburse_to` (the member who is owed this amount back,
  or null when nobody is) and `Expense.reimbursed_at` (ISO time it was
  paid back; null: still owed). Rows written before the columns existed
  have both null, until the one-off backfill below.
- business.json may name `"pays_from_business": ["Name", ...]`
  (`Business.pays_from_business`): the members whose payments normally
  come out of the business's own money (the finance people). A name that
  is not a member stops loading (`RegistryError`). Not named: nobody.
- THE rule, `actions.owed_to(business, paid_by, whose_money)`:

| Case | Owed to |
|---|---|
| no payer known | nobody |
| the action says `reimburse: "yes"` (the message said it was the payer's own money, "pakai uang pribadi dulu") | the payer, also when they are on the list |
| the action says `reimburse: "no"` ("pakai uang toko / kas / rekening usaha") | nobody |
| `reimburse` left "" and the payer is on `pays_from_business` | nobody |
| `reimburse` left "" and the payer is anyone else | the payer |

  `reimburse` holding anything else rejects the action.
- `new_expense`: the payer is found as before (the named member, else the
  sender), then the rule.
- `update_expense`, not yet paid back: a changed `paid_by` applies the
  rule again for the new payer (corrected from a finance person to the
  owner: now owed to the owner); `reimburse` "yes"/"no" sets or clears
  `reimburse_to`. Already paid back: `reimburse_to` and `reimbursed_at`
  stay whatever else changes; a changed amount or payer is allowed and
  writes an `attention` row `expense_reimbursed_changed`; a `reimburse`
  that would change who is owed is rejected. `reimbursed: "none"` takes
  the paid-back mark off again (any other value is rejected: marking is
  `reimburse_expense`'s job). Who is owed stays, with one exception: when
  `reimburse_to` is no longer the payer (the payer was corrected while the
  entry counted as paid back), the rule is applied again for the present
  payer; a `reimburse` "yes"/"no" in the same action decides instead.
- `reimburse_expense` (one action per expense): the id must exist
  (else rejected); a void expense is rejected; an expense with no
  `reimburse_to` is rejected ("nobody is owed for E3"); one that is
  already paid back is ignored. Otherwise `reimbursed_at` becomes the
  time of the trigger message, with a line in `expense_history` (action
  `reimburse_expense`) and the handled note `reimbursed E<n>`. The same
  entry named twice by one answer is marked once; the repeat is a plain
  no-op and nothing is said about it.
- A pay-back is not a second expense. Before the first action of an
  answer is applied, code reads which entries its `reimburse_expense`
  actions will mark. A `new_expense` of that answer whose amount equals
  one of them, or all of them together, is ignored whatever the order of
  the actions (the model recorded the transfer that paid the member
  back), and an `attention` row `expense_payback_dropped` says so. Known
  limit: a real purchase of exactly that amount reported in the same
  answer is dropped too; the note tells the owner to record it again.
- A repeat of an entry (`Duplicate`: the receipt of a typed line) that
  says `reimburse` "yes"/"no" teaches the existing entry who is owed, by
  the rule and with a history line (`update_expense`), unless it was
  paid back already.
- The backfill, once per business with the feature
  (`pipeline.backfill_reimburse`, run when `Jarvis` is made, so at every
  start of the WhatsApp program and of the simulator): every `ok`
  expense in the book at that moment with no `reimburse_to` and no
  `reimbursed_at` gets `reimburse_to` by the rule (nothing said about
  whose money), through `change_expense`, action `backfill_reimburse`,
  by "Jarvis". That it ran is kept in the data file, table `done_once`
  (business, key, at), written in the same transaction; the table is
  made the first time it is needed, so a file with no such business is
  not changed, and an older version of the code ignores it. Entries
  written afterwards are never touched. One line is printed with the
  count only.
- Totals: `BusinessStore.expenses_owed(to=None)` and `owed_totals()`
  count only entries that are `ok`, name `reimburse_to` and have no
  `reimbursed_at`. A void expense is owed to nobody. What was spent
  (`expense_total`) does not change when something is paid back.
- The `<expenses>` block shows per listed entry `owed to: <name>` or
  `paid back to: <name>` (neither when nobody is owed), one line with the
  sum still owed per person over the whole book, and still-owed entries
  too old to be among the latest (at most `max_expenses_shown`).
- Speaking: a mark follows the expense rules (not addressed: the 🧾 and
  no text). Addressed, a mark that did not happen is never claimed: for
  one already paid back code says "Sudah ditandai diganti sebelumnya: …",
  for one nobody is owed for "Tidak ada yang perlu diganti untuk: …"
  (`Applied.already_reimbursed`, `Applied.not_owed`, read by the reply
  policy like `duplicates`).
- The free route (rule `expenses_owed`) answers only a question with a
  money word: "belum direimburse apa aja", "uang yang belum diganti
  berapa", "yang belum dibayar balik berapa", "rekap reimburse", "utang
  reimburse berapa" give the sum still owed and one line per person,
  largest first; with one member's name ("utang reimburse ke Rini
  berapa", "utang ke Rini berapa", "rekap reimburse Rini", "reimburse
  aku berapa") that member's entries, oldest first, at most 15, then
  "+N lagi". "diganti" and "dibalikin" alone also mean "replaced" and
  "returned": "yang belum diganti apa aja?" may ask about cables, so it
  is no match and the model answers. So does a second name, a period, a
  name that is no member, a tagged person, or a statement ("yang kabel
  sudah diganti").
- The prompt (prompts/parts/expense_actions.md) says the same of
  "ganti": about a thing that was swapped it is never a pay-back and
  never an expense; a pay-back needs money words. And "beli kabel 150rb,
  reimburse ke <person>" names the payer: that person paid and is owed.
- The page: PAGE.md, "The expenses tab".
- Known limits: nothing is paid back in part (an entry is owed or it is
  not); a payment back to a member is not itself an expense and is not
  recorded as a transfer; the money is always owed to the payer, never to
  a third person.

**Duplicates are handed back.** `validate_and_apply` returns the applied
actions as `actions.Applied`, a list that also carries `duplicates` (the
existing entries that a `new_expense` of this answer repeated; a repeat
inside one answer is not among them) and `expense_only` (the business has
the feature and every proposed action was an expense action). The reply
policy reads both, so no caller changed. Known limit: two different
purchases at the same price in ONE message that are recorded in two
separate turns are taken for one (in one answer both are recorded); and a
receipt photo is only recognised as the receipt of a typed line when the
model cites the typed message too, which the prompt tells it to.

**The long-number mask** (`actions.mask_long_numbers`, the one rule, also
used by the photo reader and for notes). Set aside and kept first: dates
("28-12-2026", "2026-12-28"), times ("12:26", "14.05"), amounts with dots
for the thousands ("701.000", "Rp 2.350.000"), a number of 8 to 11 digits
without dots right after a money word (Rp, IDR, total, subtotal, DP,
jumlah, nominal, harga, sebesar, senilai, biaya, bayar, tagihan, sisa) or
right before "rupiah" / "Rp" / "IDR" / ",-", and a short code on a word
("INV-2026-001-123": groups of at most 4 digits, at most 12 in all, the
word not a bank, wallet, "rek", "hp", "wa"; a longer one goes whole). Then
in every run of digit groups joined by one space, dot or hyphen, a piece
between two spaces with 8 or more digits is masked, and neighbouring
shorter pieces are masked together when they hold 10 or more ("0812 3456
7890"; "kabel 100 200 300 m" stays). It cannot tell an account written exactly like an amount
("123.456.789") from an amount.

Amounts in words ("1,5jt") are never worked out in code: text in `amount`
is rejected. Each source message of a new expense gets the handled note
`saved as E<n>`; the trigger of a change gets `updated E<n>` / `voided E<n>`.

**Prompts.** Three parts in prompts/parts/, each filled in only with the
feature on, through a placeholder set right behind the text before it (so
it fills to nothing otherwise): `expense_actions.md` in assistant.md, after
"What you return" and before the examples, so the expense fields build on
the task actions and `reply` explained there (what
is and is not an expense, Indonesian amount forms, lists, receipt
descriptions, who paid and paying people back, corrections and cancels, tasks next to expenses, how to
speak, the fields); `expense_router.md` in router.md (chat with a spent
amount or a receipt description is handed over, also unaddressed; and,
because such a group chats a lot and a specialist call is not cheap, it
replaces "lean towards handing over": hand over only when a reason is
visible in the last messages, quiet for a bare "ya" or thanks to a message
that needs nothing or already has a handled note, for name, price and plan
talk, and for a photo that shows nothing to do. What must not be missed is
named as a reason: Jarvis spoken to by name without a tag, a short answer
to its question, money spent with the amount in words, in someone else's
bubble or missing, a photo of an order, a shopping list or an unpaid bill,
a refund, news on a listed task; and when it cannot tell whether money was
spent or work was given, it hands over. The router test set
`evals/cases/example-router-cases.json` and `python -m
jarvis.evals.router_eval render | score` measure this part without a
model call by this program; `score` ends with exit code 1 for a missed
case or an answer that is not exactly an allowed route, 0 for wasted calls
alone);
`expense_router_mentioned.md` in router_mentioned.md. The user prompt of a
specialist (not the router's short one) gains an `<expenses>` block: this
month's total and count, and the `max_expenses_shown` (12) entries written
last with id, day, amount, what, payer, reference and who is owed, so the
model can correct or cancel one and can see what is already there. Voided entries
are not shown. A photo's `image_shows` was always part of its chat line,
for the trigger and the recent lines, cut at `max_message_chars`; a
receipt photo with no caption needs nothing more.

**Speaking** (reply_policy.py). Expense actions follow the task table:
not mentioned and only expense actions applied: no text, a 🧾 reaction
(`EXPENSE_REACTION`), and a `question` is dropped when every proposed
action was an expense action (`expense_only`): Jarvis asks about money
only when spoken to. With no action at all, or a task action next to it,
the task rule decides as for every business (one question is allowed), so
there only the prompt keeps Jarvis quiet about money; a task saved in the same answer: the 📝 as before
(one message, one reaction); a task closed in the same answer: the
one-line ack as before; mentioned: a short text, and when the model gave
none, "Oke, aku catat pengeluaran: Rp45.000 lakban". Mentioned, and a new
expense was a duplicate of an earlier turn: the model's line ("Dicatat")
is not used; code says "Sudah tercatat sebelumnya: Rp45.000 lakban.",
after its own line about whatever else was applied. A `question` is kept.

**The free route** answers clear questions with no model call, only for a
business with the feature (rules `expenses_total`, `expenses_list`):
"total pengeluaran <period>", "pengeluaran <period> berapa", "rekap
pengeluaran" (this month), "list / daftar / rincian pengeluaran <period>",
for the periods hari ini, kemarin, minggu ini (Monday to Sunday), bulan
ini, bulan lalu. The answer is the total as Rp1.250.000 with the count,
then one line per expense (a day or a week; at most 15, then "+N lagi"),
or a subtotal per category, largest first, for a month total. A category,
a person, another period or any extra word: no match, the model answers.

**The owner's page** gains a tab "Pengeluaran" when a business on it has
the feature (totals, who is still owed, the list of this month and last
month, a "Batal" box that voids an entry and a "Sudah diganti" box that
marks one as paid back); with none the page and its requests to Google
are unchanged. See PAGE.md, "The expenses tab".

**Elsewhere.** The detailed cost report counts a call that wrote an
expense under "task change" (a written expense is an outcome, and so is one marked as paid back); the
numbers of a business without expenses do not move. `AppliedAction` has
`expense_id` and `expense` next to `task_id` and `task`, which are None for
an expense action. The evals know the outcome word `expense` and check
expense fields; invented cases are in `evals/cases/example-expense-cases.json`,
written for the fixture business `tests/fixtures/expense_businesses/demo-teknik`.
The evals also check `reimburse_to` of a new expense when a case names it,
and a case's `expenses` may carry `reimburse_to` and `reimbursed_at`.

## Photos (an opt-in feature)

People post proof of payment as a picture: a bank transfer screenshot, a
shop receipt, often forwarded and with no caption. Without this feature a
photo with no words is stored as history and never looked at. With it,
Jarvis reads the photo once with a small vision model, keeps a short
description in the message's `image_shows`, and lets a receipt wake the
normal pipeline. The Assistant already knows how to turn a receipt
description into an expense ("Expenses"); nothing in its prompt changed.

**The switch.** `"features": ["photos"]` in business.json (name
`"expenses"` too, to have receipts written into the expense book). A
business WITHOUT it is untouched: no picture is fetched, no model is
called, the burst logic and every prompt are what they were
(`tests/test_no_feature_identity.py`, and
`test_a_business_without_the_feature_makes_no_media_request_and_no_model_call`
in `tests/whatsapp/test_photos.py`).

**Where it runs.** In the WhatsApp connection, not in the brain:
`Connection._decide_burst` (connection.py), after the group has paused and
before the burst is handed to `store_only` / `handle`. For each message of
the burst that is a photo, from a member on the roster, in a business with
the feature, not yet tried:

1. *Fetch.* `Waha.download_media(url, max_bytes)` (waha.py). WAHA reports
   the address of a picture with its own idea of its host (often
   `http://localhost:3000/api/files/...`), so only the path and query are
   used and asked of the configured WAHA server, with the key as a header.
   A path that does not start with `/api/files/` is refused before any
   request, a redirect is never followed (the key must not travel), and
   reading stops at `caps.max_photo_bytes` (3.7 MB, a precaution: the API's own limit may count the base64 size): a larger file is not
   kept. It is one GET: the two locks at the top of waha.py hold.
2. *Read.* `PhotoReader.read(model, data, mime)` (jarvis/photo_reader.py),
   one model call of the role **`photo_reader`** (settings.json:
   `claude-haiku-5-5`, effort `low`, `max_output_tokens` 2000, because the
   model's thinking counts against that ceiling). The fixed instruction is
   `prompts/photo_reader.md`; the answer is strict JSON
   `{"kind": "receipt" | "other", "text": "..."}`. The kind of picture is
   told from its first bytes, not from what WAHA calls it; only JPEG, PNG,
   WebP and GIF are sent.
3. *Keep.* `text` becomes one line, a balance ("saldo 12.345.678") is
   taken out, every account, card or phone number (NIK too) is replaced by
   "…" with the same rule actions.py uses for expense fields
   (`mask_long_numbers`, see "Expenses"), ONE word of at most 24 letters,
   digits, "/", "-", "." right after the literal word "ref" keeps its
   digits (the prompt has the model put the reference there; a second
   number after it is masked), and the line is cut at
   `caps.max_image_shows_chars` (400). The prompt also tells the model not
   to copy such numbers or a balance in the first place, to write the
   amount with dots ("Rp701.000"), and to say "uang keluar" or "uang
   masuk" when the proof shows which way the money went; money that came
   in is not an expense (expense_actions.md).

`events.to_incoming` passes the description on as `image_shows`, so it is
stored with the message and shown in its chat line as always.

**What a reading does to the burst.** The trigger of a burst is its last
bubble with words. For a business with the feature, a photo read as
`receipt` counts as a bubble with words: a burst that is only a receipt
photo is decided, and a typed line plus a receipt photo are decided once,
with both in the chat block. A photo read as `other` stays history only;
its few words are stored, so the model sees them as context later. Whether
Jarvis was spoken to is decided exactly as before: a receipt is not a
mention, so the router may answer `quiet`. In listen-only mode (`dry_run`)
photos are read like every other decision is made.

**Limits and cost.**
- `caps.max_photo_reads_per_day` (40) per business, from its local
  midnight, counted from the call log (`model_calls` rows with role
  `photo_reader`, by `called_at`; a failed read counts). 0 switches
  reading off, with no note. Over the cap a photo is not fetched.
- The spending limits apply: the read goes through
  `model.for_business(key)` (budget.py), is counted on the business's
  total, and is refused at its limit or at the overall cap. A read whose
  token counts are lost (a timeout, an unusable answer) is charged the
  usual generous guess plus `GUESSED_IMAGE_TOKENS` (5000) for the picture.
- Every read is a row in `model_calls` (role `photo_reader`, the message's
  id, `at` the time of the message, `called_at` the moment of the read),
  so the cost report, the detailed report and a recount of the spending
  counter all see it.

**When a photo is not read.** No address from WAHA, the fetch refused or
failed, the file too large or not one of the four kinds, the model failed
or answered nothing usable, a limit reached: the photo stays exactly what
it was before the feature (history only, no description), the messages
around it are decided as always, and ONE `attention` row of kind
**`photo_unread`** is written, in Indonesian, with the message id and
never an address. Two reasons are the same for every photo of a day ("WAHA
gives no file", "daily limit reached"), so those are written once per
business per day, not once per photo.

**Limits per round.** The spending limit is checked before a photo is fetched. The photo reader has its own short
time limit (`api_overrides.photo_reader` in settings.json). At most `caps.max_photo_reads_per_burst` photos are read in
one round of the worker, and after the first failed fetch or read the rest of that round stay unread with one note,
so a burst of photos cannot hold up the group's other messages.

**Once only.** For groups whose business has the feature (and only those), the connection keeps one row per photo in its own table
`wa_photos` (state.py): `state` `new` | `trying` | `receipt` | `other` |
`unread`, the address until it was tried, and the description. `trying` is
written before the fetch, so a photo is never read (and paid for) twice: a
later round of the same burst, a second delivery, and a restart all find
the outcome and reuse it; a row found as `trying` after a restart becomes
`unread` with a note. The stored message in `wa_inbox` keeps its old
shape, so an older version of the code still reads rows written by this
one, and a photo kept before this version (no `wa_photos` row) is left
alone. `WaMessage` (events.py) gained `media_url`, `media_mime`,
`image_shows` and `photo_kind`; `from_dict` reads rows with fewer or more
fields.

**What is never kept.** The picture exists in memory for the one request.
It is not written to disk, to the database or to the log, and the address
of a picture is never logged, put in an error text or a note, or shown to
a model.

**The model client.** `ModelClient.complete` took one optional keyword,
`images: list[tuple[str, bytes]] | None` ((kind of file, bytes)). The
Claude client (`anthropic_client.with_images`) sends each as a base64
`image` block before the text; a call without pictures builds the very
request it built before (pinned in `tests/test_photo_reader.py`). The live
client, the per-message meter and the budget wrapper pass pictures on and
name the argument only when there are some. The Gemini client and the
replay client refuse a picture with a clear ModelError and send nothing:
a receipt is private data, and neither has a request shape for it. The
scripted client records the pictures of a call under `"images"`.

**Pretending.** `FakePhotoReader(script)` (photo_reader.py) answers from
a list or a function with no model call; `Connection(..., photo_reader=)`
takes it. In a simulator script a photo can carry
`"photo": {"kind": "receipt", "text": "..."}`: for a business with the
feature the description is made from it as the real reader's answer would
be, and a photo of kind `other` with no caption is stored without being
decided (`sim.history_only`).

**Not proven yet** (needs a real WAHA and a real model; see
docs/whatsapp-connection.md, "Photos"): whether WAHA gives an address for
a picture at all on this tier and engine, the exact payload shape, the
image request against the real API, how well the small model reads
Indonesian bank screenshots, and what one photo costs.

## Prompt-size caps

`settings.json` bounds what the model is shown. Stored data is never cut;
only the prompt is.

- `max_recent_messages`, `recent_window_hours`: how much chat is read.
- `max_message_chars`: a longer chat message is shown cut, with a mark.
- `max_items_shown_per_task`, `max_notes_shown_per_task` (the latest notes).
- `max_open_tasks`: over it, the tasks with the nearest dates are shown.
- `max_user_prompt_chars`: when the user part is still too long, the oldest
  chat lines are left out first (never the trigger), then fewer tasks.
- `max_expenses_shown`: the latest recorded expenses in the `<expenses>` block
  (only a business with the expenses feature has that block).
- `max_knowledge_chars`: knowledge documents, left out whole (see SOP expert).
- `max_search_results`, `max_search_result_chars`: web results shown to
  the answer step.

For ordinary input the prompt text does not change by one byte; two tests pin
it by hash (`tests/test_prompt_caps.py`), because stored replay replies are
keyed on the exact prompt.

## Types

See `jarvis/types.py`. Both builders code against that file as written.

## Public entry point

```python
from jarvis.pipeline import Jarvis
j = Jarvis(root=Path("."), db_path=Path("data/jarvis.db"), model=client,
           businesses_dir=..., searcher=...)   # both optional
result = j.handle(msg)            # store + decide + act
j.store_only(msg)                 # store without deciding (history, backfill)
bs = j.store.for_business("example-toko")  # BusinessStore, for tests, evals and the page
bs.seed_task(id="T1", name=..., owner=..., deadline=..., items=[...], status="open")
bs.tasks(status=None) -> list[Task];  bs.outbox() -> list[dict];  bs.attention() -> list[dict]
```

`db_path=":memory:"` must work (the eval uses a fresh store per case).

## For the WhatsApp connection

The connection is a thin adapter around the two calls above. Its contract:

- **Bursts.** For every bubble of a burst except the last, call
  `store_only(msg)`; call `handle(msg)` once, on the last bubble. `handle`
  then counts a mention or a reply-to-Jarvis in any of those bubbles (see
  "Bursts"). A single message is a burst of one: just `handle`. Delivering
  a message twice is safe.
- **Photos.** For a business with the `photos` feature the connection reads
  a photo before the burst is decided and passes what it shows as
  `image_shows`; a photo read as a receipt is the trigger like a bubble
  with words (see "Photos"). The brain itself never fetches or sees a picture.
- **Jarvis's own sent messages come back** from WhatsApp like any other
  message. Pass them through `handle` with a Jarvis sender id (one of the
  business's `jarvis.ids`). They are stored (so later prompts show what
  Jarvis said, and a reply to them counts as "spoken to") and nothing is
  decided: `Result.status == "from_jarvis"`.
- **The outbox is the only way out.** Jarvis writes rows; the connection
  sends them. Columns: `id`, `business`, `group_id`, `at`, `kind` (`text` |
  `reaction`), `text` (the message, or the emoji of a reaction),
  `in_reply_to` (the `message_id` to quote or react to), `status`. Jarvis
  only ever writes `status = 'pending'`. Every other status value (sending,
  sent, failed, ...) belongs to the connection: it defines them, sets them,
  and Jarvis never reads or changes them.
- `BusinessStore.latest_message_at()` tells when a person last wrote in the
  business's groups, for example to decide whether a group is active.
- **`sent_at` is Jarvis's clock.** The daily web lookup limit
  (`caps.max_web_lookups_per_day`, default 10 per business; with
  `caps.max_web_searches_per_lookup`, default 1) counts the day from the
  `sent_at` of the message, in the business's timezone. Pass the real time
  of each message, with its timezone.
- `log_model_call(...)` took a new optional argument, `web_searches=0`;
  calling it without still works. The same holds for `attempts`, `seconds`
  and `called_at`.
- At the start of `serve` the connection prints one line about WAHA's
  message store ("WAHA message store: enabled=..., full sync=..."), read
  from the session info it fetches anyway (`config.noweb.store.enabled`
  and `.fullSync`). It is there to judge whether messages missed during an
  outage could be read afterwards (that needs both). It only reads;
  nothing in `waha.py` can change the session.

## For the owner's page

The page reads and writes only through `Store.for_business(key)`, the same
handle the pipeline uses, so it can never cross from one business into
another. What it uses:

- read: `tasks(status=None)`, `get_task(id)`, `task_history(id=None)`,
  `attention()`, `recent_messages(group_id, until, hours, limit)`,
  `latest_message_at()`, `routine_task_ids()` (which tasks came from a
  routine duty);
- routine duties: the page service calls `ensure_routines(bs, business, now)`
  from `jarvis/routines.py` on the real clock every 30 seconds, so today's
  duties are there even when nobody has written yet (see "Routine duties");
- write: `change_task(before, after, action=..., by=..., at=...,
  source_message_id=None)` (keeps before/after in `task_history`, so the
  page's edits can be undone like Jarvis's own), `add_attention(kind=...,
  detail=..., message_id=None, at=...)`;
- several writes that belong together go inside `with bs.transaction():`,
  which saves all of them or none.

The page does not write to `messages`, `outbox` or `model_calls`.

## Tests that must exist

- Two pretend businesses: a message in business A's group can never read or
  change business B's tasks, messages, knowledge or members; a model reply
  naming B's task id is rejected; duplicate group ids across businesses fail
  at load.
- Unknown group ignored; unknown sender stored with attention and no model call.
- Call budget enforced; model error becomes attention, message still stored.
- Every action type, including reopen and one-message correction.
- Reply policy table above, row by row.
- Message stored even when everything after it fails.
- The SOP expert and the Researcher only run when Jarvis is asked; a web
  search query with an internal name in it is never sent; search results
  cannot break out of their block; the search budget is enforced.
- No tracked file contains a word of `private/denylist.txt` (when present).
- The privacy gate: a table of at least 40 ways to smuggle a name into a
  query (all refused) and at least 10 innocent queries (all pass).
- Bursts: an early bubble that mentions Jarvis makes the last one count as
  mentioned; no mention anywhere does not; a mention from before the last
  decision does not.
- No prompt file shares 4 words in a row with a test chat.

## The understanding test (evals)

`python -m jarvis.evals` plays every case of a test file through the real
pipeline and grades it (`jarvis/evals/`).

- A case file names its business: top-level `business_key`, else the
  `business` name in lower case. The adapter runs each case in that
  business's first group, sends each chat line from the first id of the
  member named in `from`, and gives the Researcher a `FixedSearcher` with the
  case's `web_results`. Nothing in the harness names a business. The evals never
  read `local/ids.json`: on a server that file names the real business,
  which need not be in the folder given with `--businesses`, and a case
  uses the ids in `business.json` anyway.
- `--handlers` defaults to every specialist switched on for the business
  (plus `none`, the cases where nobody should answer). A case meant for a
  handler that is not switched on is reported as "not built yet". Handler
  names in case files: `assistant`, `sop_expert`, `researcher`, null.
- A case with `should_convey` passes only when a judge (a model with
  `--judge`, or a person) says the reply conveys it. Without a verdict it is
  "unjudged": reported apart and in neither side of the pass rate.
- A rejected action fails the case, whatever else was right.
- `--model gemini:<model id>` and `--max-cost <dollars>`: see "Other model
  providers".
- Undecided cases are reported apart and kept out of the pass rate.
- The tests prove on the example cases (always) and on the private test file
  (when present) that a perfect result passes every case and that the
  outcome rule reproduces every expected outcome.
