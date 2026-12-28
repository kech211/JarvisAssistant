"""A chat simulator for the command line. No WhatsApp involved.

  python -m jarvis.sim --script chat.json            play a saved chat
  python -m jarvis.sim --interactive                 type lines: Santi: @Jarvis apa yang belum beres?
  python -m jarvis.sim --tasks                       print the task list

--model scripted          no real model: shows the plumbing only (default)
--model replay:<folder>   answers come from files in a folder (see ReplayClient)
--model anthropic         the real model; needs ANTHROPIC_API_KEY in the environment
                          (the Researcher then really searches the web).
                          When settings.json names a Gemini model for a role,
                          only the invented business in businesses/ may be
                          used, unless JARVIS_GEMINI_PAID_KEY=yes is set (see
                          "Other model providers" in DESIGN.md).

The business folders are read from --businesses, else from the default place
(see jarvis/locations.py): the environment variable JARVIS_BUSINESSES_DIR,
else <root>/private/businesses when it exists, else <root>/businesses.

A photo in a script can pretend to have been read, for a business with the
"photos" feature: {"from": "Rini", "type": "photo", "photo": {"kind":
"receipt", "text": "bukti transfer BCA, Rp250.000, ..."}}. The fake reader
(jarvis/photo_reader.py) turns that into the photo's description exactly
as the real reader's answer would be (one line, long numbers masked), and
a photo of kind "other" with no caption is stored without being decided,
as on WhatsApp. No picture and no model is involved.

The chat happens in the first group of the only business there is. With
several businesses, say which: --business <key> or --group <group id>.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from jarvis import locations
from jarvis.context import RegistryError
from jarvis.models import ReplayClient, ScriptedClient
from jarvis.money import rupiah
from jarvis.photo_reader import FakePhotoReader
from jarvis.pipeline import Jarvis
from jarvis.settings import load_settings
from jarvis.types import IncomingMessage, Result

ROOT = Path(__file__).resolve().parent.parent


def _offline_brain(role: str, system: str, user: str, schema: dict) -> dict:
    """Stands in for the model with --model scripted: the router says quiet,
    the specialist does nothing and says so."""
    if role == "router":
        return {"route": "quiet", "reason": "offline simulator"}
    return {"actions": [], "reply": {"kind": "answer", "text": "(simulator tanpa model: pesan diterima)"}}


def build(root: Path | str, db_path: Path | str, model: str, businesses_dir: Path | str | None = None) -> Jarvis:
    root = Path(root)
    businesses_dir = businesses_dir or locations.businesses_dir(root)
    searcher = None  # no web search unless the real model is used
    if model == "scripted":
        client: Any = ScriptedClient(_offline_brain)
    elif model.startswith("replay:"):
        client = ReplayClient(model.split(":", 1)[1])
    elif model == "anthropic":
        from jarvis.live_client import LiveClient, gemini_guard
        from jarvis.websearch import AnthropicWebSearcher
        # Raises GeminiRefused when a private business would go to Google without the owner's yes.
        sending = gemini_guard(load_settings(root).models.values(), businesses=businesses_dir)
        if sending:
            print(sending, flush=True)
        client = LiveClient(load_settings(root))  # Claude, or Gemini for roles whose model id says so
        searcher = AnthropicWebSearcher(load_settings(root))
    else:
        raise SystemExit(f"unknown --model {model!r}: use scripted, replay:<folder> or anthropic")
    return Jarvis(root=root, db_path=db_path, model=client, searcher=searcher,
                  businesses_dir=businesses_dir)


def default_group(j: Jarvis, business_key: str | None = None) -> str:
    """The first group of the named business, or of the only business."""
    businesses = j.registry.all()
    if business_key:
        chosen = [b for b in businesses if b.key == business_key]
        if not chosen:
            raise SystemExit(f"no business with the key {business_key!r} (there are: "
                             f"{', '.join(b.key for b in businesses) or 'none'})")
    elif len(businesses) == 1:
        chosen = businesses
    else:
        raise SystemExit("there are several businesses: say which with --business <key> or --group <group id> "
                         f"(keys: {', '.join(b.key for b in businesses) or 'none'})")
    if not chosen[0].groups:
        raise SystemExit(f"business {chosen[0].key!r} has no group")
    return chosen[0].groups[0][0]


def _business_of(j: Jarvis, group_id: str):
    found = j.registry.resolve(group_id, "")
    if found is None:
        raise SystemExit(f"no business has the group {group_id!r}")
    return found.business


def _mentions(business, text: str, mentions: list[str] = ()) -> bool:
    names = {n.lower() for n in business.jarvis_names}
    return any(m.lower() in names for m in mentions) or any("@" + n in text.lower() for n in names)


def make_message(j: Jarvis, group_id: str, entry: dict, now: datetime, message_id: str) -> IncomingMessage:
    """Turn one chat entry (the eval-case shape) into an IncomingMessage."""
    business = _business_of(j, group_id)
    sent_at = now
    if entry.get("time"):
        hour, minute = str(entry["time"]).replace(":", ".").split(".")[:2]
        sent_at = now.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
        if sent_at > now + timedelta(minutes=1):
            sent_at -= timedelta(days=1)  # "23.50" in a chat read at 00.10 was yesterday
    kind = entry.get("type", "text")
    text = entry.get("transcript") if kind == "voice" and entry.get("transcript") else entry.get("text", "")
    shows = entry.get("image_shows")
    reading = pretend_reading(business, entry, int(j.settings.caps["max_image_shows_chars"]))
    if reading is not None and not shows:
        shows = reading.text
    return IncomingMessage(
        group_id=group_id, sender_id=business.id_for_name(entry["from"]), sender_name=entry["from"],
        sent_at=sent_at, message_id=message_id, kind=kind, text=text or "",
        image_shows=shows, reply_to=entry.get("reply_to"),
        mentions_jarvis=_mentions(business, text or "", entry.get("mentions", [])),
        forwarded=bool(entry.get("forwarded", False)),
    )


def pretend_reading(business, entry: dict, max_chars: int):
    """What the fake photo reader makes of a script entry's "photo" (see the
    top of this file), or None: not a photo, nothing scripted, or a
    business without the "photos" feature, where photos are never read."""
    scripted = entry.get("photo")
    if entry.get("type") != "photo" or not isinstance(scripted, dict) or "photos" not in business.features:
        return None
    return FakePhotoReader([scripted], max_chars).read(None, b"", None)


def history_only(j: Jarvis, group_id: str, entry: dict) -> bool:
    """Would the WhatsApp connection store this entry without deciding it?
    Only said for a photo the fake reader read: one that is no proof of
    payment and has no caption. Everything else is played as before."""
    reading = pretend_reading(_business_of(j, group_id), entry, int(j.settings.caps["max_image_shows_chars"]))
    return reading is not None and reading.kind != "receipt" and not str(entry.get("text") or "").strip()


def messages_from_script(j: Jarvis, data: dict) -> list[IncomingMessage]:
    group_id = data.get("group") or default_group(j, data.get("business"))
    business = _business_of(j, group_id)
    now = datetime.fromisoformat(data["now"]) if data.get("now") else datetime.now(business.tz)
    if now.tzinfo is None:
        now = now.replace(tzinfo=business.tz)
    start = j.store.for_business(business.key).message_count(group_id)
    return [make_message(j, group_id, entry, now, entry.get("id") or f"s{start + n}")
            for n, entry in enumerate(data["chat"], start=1)]


def play(j: Jarvis, msg: IncomingMessage, store_only: bool = False) -> Result:
    """Handle one message and print what happened. `store_only`: keep it as
    history without deciding (a photo that is no proof of payment)."""
    local = msg.sent_at
    shown = f"({msg.kind}{': ' + msg.image_shows if msg.image_shows else ''})"
    print(f"[{local:%H.%M}] {msg.sender_name}: {msg.text or shown}")
    if store_only:
        result = j.store_only(msg)
        print("   -> stored as history only (a photo that is not a proof of payment)")
        return result
    result = j.handle(msg)
    how = f"handled by {result.route}" if result.status == "handled" else result.status
    print(f"   -> {how} · model calls: {result.model_calls} · tokens in/out: "
          f"{result.input_tokens}/{result.output_tokens}")
    for a in result.actions:
        if a.expense is not None:  # an expense action has no task
            e = a.expense
            print(f"      + {a.type} {e.id} \"{e.what}\" {rupiah(e.amount)} on {e.spent_on}"
                  f" paid_by={e.paid_by} status={e.status}"
                  + (f" owed_to={e.reimburse_to}" if e.reimburse_to else "")
                  + (" (paid back)" if e.reimbursed_at else ""))
            continue
        t = a.task
        items = ", ".join(f"{i['name']} {i.get('qty') or ''} {i.get('unit') or ''}".strip() for i in t.items)
        print(f"      + {a.type} {t.id} \"{t.name}\" owner={t.owner} due={t.deadline}"
              f"{' ' + t.deadline_time if t.deadline_time else ''} status={t.status}"
              f"{' items: ' + items if items else ''}")
    for r in result.rejected:
        print(f"      x rejected {r.get('type')}: {r.get('reason')}")
    if result.error:
        print(f"      ! {result.error}")
    if result.reply.reaction:
        print(f"      Jarvis reacts {result.reply.reaction}")
    if result.reply.text:
        print(f"      Jarvis ({result.reply.kind}): {result.reply.text}")
        _echo(j, msg, result.reply.text)
    return result


def _echo(j: Jarvis, trigger: IncomingMessage, text: str) -> None:
    """On WhatsApp, Jarvis's own message comes back as an incoming message.
    The simulator does the same, so later prompts show what Jarvis said."""
    business = _business_of(j, trigger.group_id)
    j.handle(IncomingMessage(group_id=trigger.group_id, sender_id=business.jarvis_ids[0],
                             sender_name=business.jarvis_names[0], sent_at=trigger.sent_at,
                             message_id=f"{trigger.message_id}-jarvis", text=text, reply_to=trigger.message_id))


def play_line(j: Jarvis, group_id: str, line: str) -> Result | None:
    """One typed line: `Name: text`."""
    name, sep, text = line.partition(":")
    if not sep or not name.strip() or not text.strip():
        print("   write it as  Name: message   (for example  Santi: @Jarvis apa yang belum beres?)")
        return None
    business = _business_of(j, group_id)
    count = j.store.for_business(business.key).message_count(group_id)
    entry = {"from": name.strip(), "text": text.strip()}
    return play(j, make_message(j, group_id, entry, datetime.now(business.tz), f"s{count + 1}"))


def print_tasks(j: Jarvis, group_id: str) -> None:
    business = _business_of(j, group_id)
    tasks = j.store.for_business(business.key).tasks()
    print(f"Tasks of {business.name} ({len(tasks)}):")
    for t in tasks:
        items = "; ".join(f"{i['name']} {i.get('qty') or ''} {i.get('unit') or ''}".strip() for i in t.items)
        print(f"  {t.id} [{t.status}] {t.name} · owner: {t.owner or '-'} · due: {t.deadline or '-'}"
              f"{' ' + t.deadline_time if t.deadline_time else ''}{' · ' + items if items else ''}"
              f"{' · notes: ' + ' / '.join(t.notes) if t.notes else ''}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jarvis.sim", description="Jarvis chat simulator")
    parser.add_argument("--script", help="JSON file: {\"now\": ..., \"group\": ..., \"chat\": [...]}")
    parser.add_argument("--interactive", action="store_true", help="type lines like  Santi: @Jarvis halo")
    parser.add_argument("--model", default="scripted", help="scripted | replay:<folder> | anthropic")
    parser.add_argument("--db", default=None, help="SQLite file (default data/jarvis.db)")
    parser.add_argument("--group", default=None, help="group id (default: the business's first group)")
    parser.add_argument("--business", default=None, help="business key; needed when there are several businesses")
    parser.add_argument("--tasks", action="store_true", help="print the task list")
    parser.add_argument("--root", default=str(ROOT), help="project folder (default: this repo)")
    parser.add_argument("--businesses", default=None,
                        help="folder with the business folders (default: see jarvis/locations.py)")
    args = parser.parse_args(argv)

    from jarvis.live_client import GeminiRefused

    root = Path(args.root)
    try:
        j = build(root, args.db or root / "data" / "jarvis.db", args.model, args.businesses)
    except RegistryError as problem:  # a wrong folder or a broken business.json: one clear line, no traceback
        raise SystemExit(f"Could not load the businesses: {problem}") from None
    except GeminiRefused as refused:
        print(refused, file=sys.stderr)
        return 2
    if not (args.script or args.interactive or args.tasks):
        parser.print_help()
        return 0
    data = json.loads(Path(args.script).read_text(encoding="utf-8")) if args.script else {}
    # Which group: the command line wins, then the script, then the business's first group.
    group_id = args.group or data.get("group") or default_group(j, args.business or data.get("business"))
    if args.script:
        data["group"] = group_id
        for msg, entry in zip(messages_from_script(j, data), data["chat"]):
            play(j, msg, store_only=history_only(j, group_id, entry))
    if args.interactive:
        print("Type  Name: message . Other commands: /tasks, /quit")
        for line in sys.stdin:
            line = line.strip()
            if line in ("/quit", "/exit"):
                break
            if line == "/tasks":
                print_tasks(j, group_id)
            elif line:
                play_line(j, group_id, line)
    if args.tasks:
        print_tasks(j, group_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
