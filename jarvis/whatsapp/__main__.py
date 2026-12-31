"""Command line of the WhatsApp connection.

  python -m jarvis.whatsapp discover --business example-toko --group-name Staff
      Listen only. Finds the ids of the test group and its members and writes
      local/whatsapp.json and local/ids.json (with sending switched off).
  python -m jarvis.whatsapp run
      Start Jarvis: listen, decide, send (unless dry_run is true).
  python -m jarvis.whatsapp status
      One line: is Jarvis connected?
  python -m jarvis.whatsapp serve
      For a server with no terminal: unpack the private business folders
      (JARVIS_BUSINESS_BUNDLE, or the sealed file: JARVIS_BUNDLE_KEY and
      JARVIS_BUNDLE_FILE) when given, run `discover` when the local
      files are not there yet (settings from JARVIS_SETUP_* and
      WAHA_SESSION), then `run`.

WAHA_URL and WAHA_API_KEY come from the environment, like ANTHROPIC_API_KEY.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from jarvis.context import RegistryError
from jarvis.whatsapp import bundle, events, learn, ws
from jarvis.whatsapp.config import ConfigError, load_config, make_config
from jarvis.whatsapp.status import read_status
from jarvis.whatsapp.waha import Waha, WahaError

CODE = learn.CODE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.whatsapp")
    parser.add_argument("command", choices=["run", "status", "discover", "serve", "seal"])
    parser.add_argument("--root", default=".", help="folder with prompts/, settings.json and local/")
    parser.add_argument("--db", default="data/jarvis.db")
    parser.add_argument("--businesses", default=None, help="folder with the business folders")
    parser.add_argument("--business", default=None, help="discover: the business the test group stands in for")
    parser.add_argument("--group-name", default=None, help="discover: that business's group name in business.json")
    parser.add_argument("--session", default="default", help="discover: the WAHA session name")
    parser.add_argument("--minutes", type=float, default=5, help="discover: how long to listen")
    parser.add_argument("--names", default="", help="discover: stop as soon as these people were heard (a,b,c)")
    parser.add_argument("--force", action="store_true", help="discover: overwrite existing local files")
    parser.add_argument("--from", dest="source", default=None, help="seal: folder that holds the business folders")
    parser.add_argument("--out", default=bundle.SEALED_FILE, help="seal: where the sealed file goes")
    parser.add_argument("--key-file", default=None, help="seal: private file that keeps the key (made when missing)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        if args.command == "status":
            status = read_status(args.db)
            print(status["line"])
            print(json.dumps({k: v for k, v in status.items() if k != "line"}, indent=1))
            return 0 if status["ok"] else 1
        if args.command == "discover":
            return discover(args)
        if args.command == "serve":
            return serve(args)
        if args.command == "seal":
            return seal(args)
        return run(args)
    except (ConfigError, WahaError, ws.WsError, RegistryError) as err:
        print(f"Stopped: {err}", file=sys.stderr)
        return 2


def run(args: argparse.Namespace) -> int:
    from jarvis import locations, sim
    from jarvis.whatsapp.connection import Connection

    root = Path(args.root)
    cfg = load_config(root)
    spending_limits(os.environ)  # a wrongly typed limit stops the start here, before anything is connected
    check_model_key()
    waha = Waha(cfg.waha_url, cfg.api_key, cfg.session, cfg.listen_groups)
    late = [n.strip() for n in os.environ.get("JARVIS_SETUP_NAMES", "").split(",") if n.strip()]
    businesses = args.businesses or locations.businesses_dir(root)
    # Both before the people are read below. Phone numbers first: the business file knows these people,
    # elimination only guesses, so it gets to see who is still without an id after the numbers were used.
    by_code_words = learn.label_by_phone(root, businesses, cfg.listen_groups, waha)
    learn.label_unnamed(root, businesses, cfg.listen_groups, waha, late)
    jarvis = sim.build(root, args.db, "anthropic", businesses)
    budget = put_under_budget(jarvis, args.db, os.environ)
    own = "".join(f" Business {key}: ${budget.spent(key):.2f} of ${usd:.2f}."
                  for key, usd in sorted(budget.limits.items()))
    print(f"Jarvis is starting. Sending is {'OFF (dry run)' if cfg.dry_run else 'ON'}."
          f" Model spending so far ${budget.spent():.2f} of ${budget.limit:.2f}.{own}", flush=True)
    threading.Thread(target=_log_costs_daily, args=(root, args.db), daemon=True, name="cost-log").start()
    # Somebody with a phone number who was looked for and not found in the group may still write the code
    # words. Nobody is added because WAHA had trouble: the connection then looks again later by itself.
    learn_names = [*late, *sorted(by_code_words)]
    opened = learn.open_names(root, jarvis.registry.all(), learn_names)
    if opened:  # names only; somebody named in JARVIS_SETUP_NAMES who has an id already is not open
        print(f"These names may be claimed with the code words: {', '.join(opened)}.", flush=True)
    Connection(jarvis, cfg, waha, args.db, learn_names=learn_names).run_forever()
    return 0


def spending_limits(env: Any, known: Any = None) -> tuple[float, dict[str, float]]:
    """The overall cap (JARVIS_SPEND_LIMIT_USD, 5 dollars when not set) and
    the limits per business (JARVIS_SPEND_LIMITS_USD, none when not set)."""
    import math

    from jarvis.whatsapp.budget import parse_limits
    try:
        limit = float(env.get("JARVIS_SPEND_LIMIT_USD") or 5)
    except ValueError:
        limit = math.nan
    # "nan" and "inf" are numbers to Python, and a cap of either would never stop anything.
    if not math.isfinite(limit) or limit < 0:
        raise ConfigError("JARVIS_SPEND_LIMIT_USD must be a number of dollars, 0 or more (for example 5)")
    return limit, parse_limits(env.get("JARVIS_SPEND_LIMITS_USD"), known)


def put_under_budget(jarvis: Any, db: str, env: Any) -> Any:
    """Wrap Jarvis's model and web search in the spending limits and return
    the Budget. The running totals live in the data file `db`."""
    from jarvis.whatsapp.budget import Budget, BudgetedClient, BudgetedSearcher
    from jarvis.whatsapp.state import State

    keys = [business.key for business in jarvis.registry.all()]
    limit, limits = spending_limits(env, known=keys)
    budget = Budget(State(db), limit, settings=jarvis.settings, limits=limits, calls=jarvis.store.all_model_calls,
                    businesses=keys, recount=env.get("JARVIS_SPEND_RECOUNT"))
    jarvis.model = BudgetedClient(jarvis.model, budget, jarvis.settings.models)
    jarvis.searcher = BudgetedSearcher(jarvis.searcher, budget)
    return budget


def seal(args: argparse.Namespace) -> int:
    """Encrypt the private business folders into one file that may travel
    with the code. The key goes to a private file, never to the screen."""
    if not args.source or not args.key_file:
        raise ConfigError("seal needs --from <folder with the business folders> and --key-file <private file>")
    key_file, out = Path(args.key_file), Path(args.out)
    key = key_file.read_text().strip() if key_file.is_file() else None
    sealed, key = bundle.seal(Path(args.source), key)
    for path in (key_file, out):
        path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        handle.write(key + "\n")  # readable by its owner only
    out.write_bytes(sealed + b"\n")
    print(f"Sealed file written: {out} ({len(sealed):,} bytes). The key is in {key_file}: it goes into the"
          " server setting JARVIS_BUNDLE_KEY and nowhere else.")
    return 0


def cost_report(root: Path, db: str) -> str:
    """What the model calls have cost so far: the table per role, then the
    detail (per business, group, role and model, and what the calls led
    to). Numbers only: no message text, no names, no group or message ids."""
    from jarvis import costs
    from jarvis.settings import load_settings
    from jarvis.store import Store

    settings = load_settings(root)
    store = Store(db, busy_timeout_ms=int(settings.caps["sqlite_busy_timeout_ms"]))
    try:
        table = costs.report(costs.summarize(store, settings), "Jarvis model costs, all time")
        try:  # the detail is new and larger: a fault in it must not cost the table above
            detail = costs.detail_report(costs.detail(store, settings))
        except Exception as err:
            detail = f"The detailed cost report could not be made ({type(err).__name__})."
        return f"{table}\n\n{detail}"
    finally:
        store.close()


def _log_costs_daily(root: Path, db: str, wait: Callable[[float], Any] = time.sleep) -> None:
    while True:
        try:
            print(cost_report(root, db), flush=True)
        except Exception as err:  # the cost log must never stop Jarvis
            print(f"The cost summary could not be made ({type(err).__name__}).", flush=True)
        wait(24 * 3600)


def check_model_key() -> None:
    """Ask Anthropic for its model list: free, and it proves the key works."""
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        raise ConfigError("ANTHROPIC_API_KEY must be set in the environment")
    import anthropic
    try:
        anthropic.Anthropic(max_retries=0, timeout=30).models.list(limit=1)  # a hanging check must not block the start
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
        raise ConfigError("the Claude key was REFUSED: it is wrong, expired or switched off") from None
    except anthropic.APIError as err:
        print(f"Could not check the Claude key right now ({type(err).__name__}); going on.", flush=True)
    else:
        print("The Claude key works.", flush=True)


def serve(args: argparse.Namespace) -> int:
    """Start-up for a server without a terminal. When something is missing
    it says so once and waits, instead of stopping and being restarted in a
    loop: fix the setting and restart the project."""
    from jarvis.whatsapp.waha import WahaDown, WahaUnknown
    while True:
        try:
            return _serve(args)
        except (WahaDown, WahaUnknown, ws.WsError) as err:
            # WAHA is not up (yet), for example right after the server restarted: try again by itself.
            print(f"WAHA is not answering ({err}). Trying again in a minute.", flush=True)
            time.sleep(60)
        except (ConfigError, WahaError, RegistryError) as err:
            print(f"WAITING, not running: {err}\nFix this in the project's settings, then restart the project.", flush=True)
            while True:
                time.sleep(600)
                print(f"Still waiting: {err}", flush=True)


def _serve(args: argparse.Namespace) -> int:
    env, root = os.environ, Path(args.root)
    target = root / "local" / "businesses"
    done = bundle.install(root, env)
    if done in ("unpacked", "updated"):
        print(f"Private business folders {done}." + (" Ids, tasks and spending are kept." if done == "updated" else ""),
              flush=True)
    if target.exists() and not args.businesses:
        args.businesses = str(target)
    session = env.get("WAHA_SESSION") or args.session
    probe = Waha(env.get("WAHA_URL", "").rstrip("/"), env.get("WAHA_API_KEY", ""), session, [])
    if not env.get("WAHA_URL", "").startswith(("http://", "https://")) or not env.get("WAHA_API_KEY", "").strip():
        raise ConfigError("WAHA_URL and WAHA_API_KEY must be set")
    try:
        version = probe.server_version()
    except WahaError:
        version = "unknown"
    info = probe.session_info()
    print(f"WAHA version: {version}. Session '{session}' is {str(info.get('status') or 'UNKNOWN')}.", flush=True)
    print(message_store_line(probe, info), flush=True)
    if not (root / "local" / "whatsapp.json").exists():
        args.business = env.get("JARVIS_SETUP_BUSINESS") or args.business
        args.group_name = env.get("JARVIS_SETUP_GROUP_NAME") or args.group_name
        args.session, args.names = session, env.get("JARVIS_SETUP_NAMES") or args.names
        args.minutes = float(env.get("JARVIS_SETUP_MINUTES") or 720)
        discover(args)
    return run(args)


def message_store_line(waha: Waha, info: dict[str, Any]) -> str:
    """One line for the log: does WAHA keep messages, so that the ones
    missed during an outage could be read afterwards? Only these two
    settings are taken from WAHA's answer and nothing else of it is
    printed. Looking must never stop the start: any fault reads "unknown"."""
    words = {True: "true", False: "false", None: "not set"}
    try:
        found = waha.store_settings(info)
        enabled, full_sync = words[found["enabled"]], words[found["full_sync"]]
    except Exception:
        enabled = full_sync = "unknown"
    return (f"WAHA message store: enabled={enabled}, full sync={full_sync}"
            " (reading old messages after an outage needs both)")


def discover(args: argparse.Namespace) -> int:
    """Listen (and only listen) for messages that start with the code words,
    to learn the ids WAHA uses for the group and for each person."""
    from jarvis import locations
    from jarvis.context import Registry
    from jarvis.whatsapp.connection import open_events

    root = Path(args.root)
    local = root / "local"
    if not args.force and any((local / n).exists() for n in ("whatsapp.json", "ids.json")):
        raise ConfigError("local/whatsapp.json or local/ids.json already exists. Add --force to replace them.")
    registry = Registry.load(root, args.businesses or locations.businesses_dir(root))
    try:
        business = registry.get(args.business or "")
    except KeyError:
        raise ConfigError(f"--business must be one of {[b.key for b in registry.all()]}") from None
    group_names = [name for _, name in business.groups]
    if args.group_name not in group_names:
        raise ConfigError(f"--group-name must be one of {sorted(set(group_names))}")
    cfg = make_config(waha_url=os.environ.get("WAHA_URL", ""), api_key=os.environ.get("WAHA_API_KEY", ""),
                      session=args.session, listen_groups=["-"])
    me = Waha(cfg.waha_url, cfg.api_key, cfg.session, []).session_info()
    jarvis_ids = {v for v in ((me.get("me") or {}).get(k) for k in ("id", "lid", "jid")) if isinstance(v, str) and v}
    names = {m.name.lower(): m.name for m in business.members}
    wanted = {n.strip().lower() for n in args.names.split(",") if n.strip()}
    if wanted - set(names):
        raise ConfigError(f"--names has people this business does not know: {sorted(wanted - set(names))}")
    print(f"\nIn the test group, each person now writes:  {CODE} <name> @Jarvis   (tag Jarvis for real)")
    print(f"Names: {', '.join(names.values())}. Listening for {args.minutes:g} minutes"
          + (f", or until {len(wanted)} people were heard.\n" if wanted else "; Ctrl+C when everyone is done.\n"), flush=True)
    if args.force:
        learn.clear_progress(root)
    # What was heard before a restart is kept: those people need not write again.
    groups, more_ids, members = learn.load_progress(root, business.key, args.group_name)
    members = {name: ids for name, ids in members.items() if name in names.values()}
    jarvis_ids |= more_ids
    if members:
        print(f"  already heard: {', '.join(sorted(members))}", flush=True)
    sock = None
    end = time.time() + args.minutes * 60
    try:
        while time.time() < end and not (wanted and wanted <= {n.lower() for n in members}):
            try:
                if sock is None or sock.closed:
                    sock = open_events(cfg, ["message.any"], timeout=5, max_idle_timeouts=24)
                text = sock.recv()
            except ws.WsError as err:  # a dropped line is normal over hours: connect again
                print(f"  listening was interrupted ({err}); trying again", flush=True)
                if sock is not None:
                    sock.close()
                time.sleep(5)
                continue
            if text is None:
                continue
            try:
                event = json.loads(text)
                payload = event.get("payload") or {}
            except (ValueError, AttributeError):
                continue
            msg = events.parse_message(event, cfg.session, [payload.get("from"), payload.get("to")])
            if msg is None or msg.from_me or not msg.text.lower().strip().startswith(CODE):
                continue
            name = learn.claimed_name(msg.text, names)
            if name is None:
                print(f"  heard the code words, but no known name after them. Names: {', '.join(names.values())}", flush=True)
                continue
            groups.add(msg.group_id)
            members.setdefault(name, set()).add(msg.sender_id)
            known = {events.local_part(i) for i in jarvis_ids}
            tagged = set(msg.mentioned) | set(re.findall(r"(?<!\w)@(\d{5,})", msg.text))
            jarvis_ids |= {t if "@" in t else f"{t}@lid" for t in tagged if events.local_part(t) not in known}
            learn.save_progress(root, business.key, args.group_name, groups, jarvis_ids, members)
            print(f"  got {name}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        if sock is not None:
            sock.close()
    if len(groups) != 1 or not members:
        learn.clear_progress(root)  # never start the next try from notes that cannot be used
        raise ConfigError(f"expected the code words from exactly one group, heard {len(groups)}. Nothing was written.")
    learn.write_result(root, cfg.session, business.key, args.group_name, groups, jarvis_ids, members)
    print(f"\nWritten: local/whatsapp.json and local/ids.json ({len(members)} people, {len(jarvis_ids)} ids for Jarvis)."
          "\nSending is still OFF. Set \"dry_run\": false in local/whatsapp.json when you want Jarvis to answer.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
