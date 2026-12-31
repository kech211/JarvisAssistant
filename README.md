# Jarvis

Jarvis is an AI project manager that sits in the WhatsApp staff groups of
several businesses. It writes down work that would otherwise be forgotten,
keeps each task's owner, date and items right as the chat moves on, and
answers when someone speaks to it.

This repository is the "brain". It runs against a simulator; nothing here
connects to WhatsApp or sends anything. Replies only land in an `outbox`
table. The full contract is in `DESIGN.md`.

## Set up

```
pip install -e ".[dev]"
```

Python 3.11 or newer. The only outside packages are `anthropic` and `pytest`.

## Run the tests

```
python -m pytest tests -q
```

The tests use a scripted stand-in for the model, so they need no key and no
network. They use invented businesses only (`businesses/example-toko/` and
`tests/fixtures/businesses/`) and their own settings file. The few tests
that look at private files skip when those are not there.

## Where the real business data lives

Nothing real is in this repository: every business, person and rule you see
here is invented. Real business folders hold private data, so they live in
the folder `private/`, which git ignores:

```
private/businesses/<key>/                         the real business folders
private/cases/<business>-understanding-cases.json  the real understanding test
private/denylist.txt                              real names, one per line
```

When `private/denylist.txt` is there, a test fails if any tracked file
contains one of its words. Run the tests before every push.

The simulator and the evals look for business folders in this order: the
folder named in the environment variable `JARVIS_BUSINESSES_DIR`, else
`private/businesses/` when it exists, else `businesses/` (the invented
example). `--businesses <folder>` overrides all of that. In code:
`Jarvis(root=..., businesses_dir=...)`. A folder that does not exist (a typo
in the variable, say) stops the run with "business folder not found" and the
path that was tried.

## Run the simulator

Play a saved chat (same message shape as the eval cases):

```
python -m jarvis.sim --script my-chat.json --db data/try.db --tasks
```

```json
{
  "now": "2027-01-05T12:55:00+07:00",
  "group": "sim:example-toko",
  "chat": [
    {"time": "12.54", "from": "Dimas", "type": "text", "text": "lem pipa 2 kaleng"},
    {"time": "12.55", "from": "Dimas", "type": "text", "text": "sekalian aku yg beli ntar"},
    {"time": "12.56", "from": "Santi", "type": "text", "text": "@Jarvis tugas yg masih jalan apa aja?"}
  ]
}
```

Or type messages yourself:

```
python -m jarvis.sim --interactive --model anthropic
Santi: @Jarvis tugas yg masih jalan apa aja?
/tasks
/quit
```

Options:

- `--model scripted` (default): no model at all, shows the plumbing only.
- `--model replay:<folder>`: answers are read from `<key>.reply.json` files in
  the folder. When one is missing, the prompt is written next to it as
  `<key>.prompt.json`, so any model (or a person) can answer it.
- `--model anthropic`: the real model. Needs the key, see below. Only with
  this option can Jarvis really search the web when asked to look something up.
- `--db path`: the SQLite file (default `data/jarvis.db`).
- `--group id`: which group the chat happens in. Left out, it is the first
  group of the only business. With several businesses, say which one:
  `--business <key>` or `--group <id>` (or `"group"` / `"business"` in the script).
- `--tasks`: print the task list.

A text containing `@Jarvis` counts as a mention.

## Where the API key goes

Only in the environment variable `ANTHROPIC_API_KEY`, set in the shell that
runs Jarvis:

```
export ANTHROPIC_API_KEY=...
```

Never put the key in a file in this folder, in `settings.json`, or in a chat.
The code never reads it from anywhere else and never writes it down.

A role can also run on a Google Gemini model: give it a model id starting
with `gemini-` in `settings.json` and set `GEMINI_API_KEY` the same way.
Check it first with `python -m jarvis.gemini_client --check`.

Real chat and private documents may only go to Google when the owner has
agreed and the key is a paid-tier key (its Google Cloud project has billing
switched on). The simulator and the understanding test refuse to send
anything but the invented cases and the invented business to a Gemini model
until you say so with `export JARVIS_GEMINI_PAID_KEY=yes`. See "Other model
providers" in `DESIGN.md`.

Which model each role uses, and the cost caps, are in `settings.json`. The
caps also limit how much the model is shown: a very long message is shown
cut (marked `…[dipotong]`), long item and note lists are shortened, and when
the prompt is still too long the oldest chat lines are left out. What is
stored is never cut.

## What Jarvis can do

Three specialists, switched on per business in `business.json`:

- `assistant`: writes down and updates tasks and lists, answers questions
  about the task list. The only one that also acts when nobody mentions Jarvis.
- `sop_expert`: answers "how do we do this / is this allowed / who approves"
  from the business's `knowledge/` documents only. When the documents do not
  cover it, it says so and leaves a note for the owner ("Jarvis did not know").
- `researcher`: looks up facts about the outside world when asked to. The
  search query is checked in code first (`jarvis/privacy.py`): if it names
  the business, a member, a `private_terms` word, or a person or company
  from the tasks and the recent chat (in any disguise: glued, dotted,
  accented, look-alike letters), or holds a long number or a street
  address, or is longer than 12 words, nothing is sent.

Each incoming message costs at most 3 model calls and 1 web search
(`settings.json`). With the real model, the one web search is itself at most
2 API requests (the search, and one resume when the server pauses it), so
the true ceiling is 5 requests per message. Every request is counted and
logged, also when it fails.

Looking something up on the internet is the most expensive thing Jarvis
does, so `settings.json` has two more limits under `caps`:

- `max_web_lookups_per_day` (10): how many lookups one business gets per
  day, counted from midnight in its own timezone. After that Jarvis says
  honestly that today's lookups are used up and that it can check again
  tomorrow, and leaves one note for the owner. A lookup that fails counts
  too, and one the search service pauses and resumes counts as 2. `0`
  switches lookups off.
- `max_web_searches_per_lookup` (1, at most 3): how many times the search
  model may search the web for one lookup. More searches find more, and
  cost more.

## Add a business

A new business is a new folder, never new code.

1. Copy `businesses/example-toko/` (an invented template) to
   `private/businesses/<your-key>/`.
2. Edit `business.json`: `key`, `name`, the group, the members (name, role,
   how Jarvis addresses them, nicknames used in chat), `specialists`, and
   optionally `private_terms` (words that must never go into a web search).
   Add `"features": ["expenses"]` if Jarvis should also keep an expense book
   for this business (DESIGN.md, "Expenses"); without it nothing changes.
   With the expense book, `"pays_from_business": ["Name", ...]` names the
   members who pay out of the business's own money; everyone else is owed
   back what they pay (DESIGN.md, "Reimbursement").
   Use made-up ids like `sim:name` here.
3. Write `persona.md` (how Jarvis talks in this group) and the documents in
   `knowledge/` (any number of `.md` files; they are read in name order).
   Keep "people" in the file name of the document about the team
   (`01-people.md`): it is the only document the `assistant` is shown. The
   `sop_expert` is shown all of them.
   Add the real names to `private/denylist.txt`.
4. Real WhatsApp ids do not go in the repository. They go in
   `local/ids.json`, which git ignores:

   ```json
   {"<your-key>": {"groups": {"<group name>": ["<group id>"]},
                   "jarvis": ["<jarvis id>"],
                   "members": {"<member name>": ["<member id>"]}}}
   ```

Once `private/businesses/` exists, the simulator and the understanding test
use it instead of the invented example. To run the example again, say so
with the flag `--businesses businesses` (or set the variable
`JARVIS_BUSINESSES_DIR=businesses`); the understanding test also needs
`--cases evals/cases/example-cases.json`:

```
python -m jarvis.sim --businesses businesses --interactive
python -m jarvis.evals --businesses businesses --cases evals/cases/example-cases.json --model scripted-quiet
```

Two businesses can never share a group id: loading stops with an error.
Each business only ever sees its own tasks, chat and documents; that is
enforced in code (`jarvis/context.py`, `jarvis/store.py`), not by the model.

## What it costs

```
python -m jarvis.costs                 # everything in data/jarvis.db
python -m jarvis.costs --days 7        # the last 7 days
python -m jarvis.costs --db other.db   # another database file
```

Prints, per role and in total, how many model calls were made, how many
tokens they used (input, cache read, cache write, output), an estimated cost
in USD, and the average cost per incoming message. Failed calls are counted
too. Web searches have a fee each on top of their tokens
(`web_search_per_use` in the `prices` table, in dollars); the report counts
them in their own column and includes the fee.

The estimate uses the `prices` table in `settings.json` (USD per million
tokens, per model). **Check current prices**: the numbers in that file were
typed in by hand and are not kept up to date, so compare them with the
provider's price list before trusting the result. A model that has no price
in the table is named in the report and its tokens are left out of the sum.

Optional, in `settings.json`: `"cache_ttl": {"assistant": "1h"}` keeps a
role's fixed instructions cached for an hour instead of 5 minutes (`"5m"`,
the default). Worth it when messages usually come 5 to 60 minutes apart;
writing the cache then costs about double. `"off"` switches caching off for
that role. Very short instructions are not cached at all, whatever is set
here; the "Cache write" column then stays 0.

## When another program uses the database

The WhatsApp connection writes to the same database file. Jarvis waits up to
5 seconds for it (`sqlite_busy_timeout_ms` in `settings.json`) instead of
failing. If the wait runs out, nothing is half-saved: the message stays
undecided, a note is left for the owner, and delivering the message again
works. Everything under `data/` stays on this machine (it is not put in git).

## Where things are

- `jarvis/pipeline.py`: the one entry point, `Jarvis.handle(message)`.
- `jarvis/costs.py`: the cost report.
- `jarvis/actions.py`: checks every change the model proposes.
- `jarvis/reply_policy.py`: decides in code what Jarvis may say.
- `jarvis/specialists/`: one small file per specialist.
- `prompts/`: what the model is taught, as plain text files.
- `businesses/example-toko/`: the invented template business.
- `jarvis/evals/`, `evals/cases/example-cases.json`: the understanding test.

## Run the understanding test

```
python -m jarvis.evals --model scripted-quiet
python -m jarvis.evals --cases evals/cases/example-cases.json --businesses businesses --model scripted-quiet
python -m jarvis.evals --model anthropic --judge
python -m jarvis.evals --model gemini:gemini-3.5-flash-lite --judge --max-cost 2 --cases evals/cases/example-cases.json --businesses businesses
JARVIS_GEMINI_PAID_KEY=yes python -m jarvis.evals --model gemini:gemini-3.5-flash-lite --judge --max-cost 2
```

The last two lines score a Gemini model and stop once about 2 dollars are
spent; the report shows the estimated cost. The first of them sends only the
invented cases to Google. The second sends the private cases and business
folders: it is refused (exit code 2) without `JARVIS_GEMINI_PAID_KEY=yes`,
and that may only be set once the owner has agreed and the key's Google
Cloud project has billing switched on. A Gemini run starts with one line
naming the cases file and the businesses folder that go to Google. A
free-tier or new key allows only a few requests a minute and may need
`--pause 5` added (five seconds between cases); when cases break, the report
counts why under "Why cases broke". See "Other model providers" in
`DESIGN.md`.

Without `--cases` it runs the private test file when there is one, else the
invented example cases. `scripted-quiet` is a baseline that always stays
quiet: it shows that the harness runs, not how good Jarvis is. A copy of the
example file is the starting point for the test of a real business; its
top-level `business_key` names the business folder the cases run in (it may
be left out when exactly one business folder is loaded). A chat line whose
`from` is nobody on the roster makes that case an error, so a typo in a name
cannot quietly change what a case tests. Each run writes its report to a new
folder under `evals/runs/`.
