"""A business WITHOUT the expenses feature must cost and behave exactly as
before the feature existed. This test proves the part that can be proven
byte for byte: every system prompt, user prompt and JSON schema the model
is sent for the example business (which has no features switched on).

The snapshot in tests/fixtures/snapshots/ was written from the commit just
before expenses were added (bffbae7). It must never be regenerated to make
this test pass: a difference here means the live business changed.
(If a prompt is changed ON PURPOSE for every business, regenerate it with
`python -m tests.test_no_feature_identity` and say so in the commit.)
"""

import json
import shutil
import sys
import tempfile
from pathlib import Path

from tests.conftest import REPO, ask, example_msg, make_example, new_task, reply, write_settings

SNAPSHOT = REPO / "tests" / "fixtures" / "snapshots" / "example_business_prompts.json"


def _calls(root: Path) -> list[dict]:
    """Every model call of a small scripted conversation in the example
    business: unmentioned chat with a receipt photo (router, Assistant),
    a question about a rule (router for someone waiting, SOP expert), a
    question about the outside world (router, Researcher's first step)."""
    seen: list[dict] = []

    def answer(role, system, user, schema):
        seen.append({"role": role, "system": system, "user": user, "schema": schema})
        said = [line for line in user.splitlines() if '"trigger": true' in line][-1]
        if role == "router":
            if "retur" in said:
                return {"route": "sop_expert", "reason": "rule"}
            if "kurs" in said:
                return {"route": "researcher", "reason": "outside"}
            return {"route": "assistant", "reason": "task"}
        if role == "assistant":
            return reply([new_task("Antar pesanan Bu Rahma", owner="Dimas")])
        if role == "sop_expert":
            return {**reply(kind="answer", text="belum tertulis"), "knowledge_gap": None}
        return {**reply(kind="answer", text="belum ketemu"), "query": None, "search_query": None, "search": None}

    j, _ = make_example(root, answer)
    bs = j.store.for_business("example-toko")
    bs.seed_task(name="Cek stok gudang", owner="Wulan", deadline="2027-01-06",
                 items=[{"name": "Lakban", "qty": 2, "unit": "rol"}], notes=["baru separuh"])
    bs.seed_task(name="Kirim nota", owner="Dimas", status="done")
    j.store_only(example_msg("beli lakban 3 rol 45rb", sender="sim:wulan", mid="m1"))
    j.store_only(example_msg("", sender="sim:wulan", mid="m2", minute=1, kind="photo",
                             image_shows="struk toko: lakban 3 rol, total Rp45.000, tunai"))
    j.handle(example_msg("dim besok antar pesanan bu rahma ya", mid="m3", minute=2))
    j.handle(ask("@Jarvis barang retur masih bisa ditukar ga?", mid="m4", minute=3))
    j.handle(ask("@Jarvis kurs dolar hari ini berapa?", mid="m5", minute=4))
    return seen


def build() -> list[dict]:
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        shutil.copytree(REPO / "prompts", root / "prompts")
        write_settings(root)
        return _calls(root)


def test_the_example_business_is_sent_exactly_what_it_was_sent_before_expenses():
    was = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    now = build()
    assert [c["role"] for c in now] == [c["role"] for c in was]
    for before, after in zip(was, now):
        for part in ("system", "user", "schema"):
            assert after[part] == before[part], f"the {part} of the {after['role']} call changed"
    # Byte for byte, key order included: the schema is sent as it is written.
    assert json.dumps(now, ensure_ascii=False) == json.dumps(was, ensure_ascii=False)


def test_the_snapshot_covers_every_kind_of_call():
    was = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    roles = {c["role"] for c in was}
    assert {"router", "assistant", "sop_expert"} <= roles and len(was) >= 5
    assert any("image_shows" in c["user"] for c in was)


if __name__ == "__main__":
    SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOT.write_text(json.dumps(build(), ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {SNAPSHOT}", file=sys.stderr)
