"""The tracked template business and its example cases belong together and
stay usable: a maintainer copies both to start a real business."""

import json

from jarvis.context import Registry
from jarvis.knowledge import Knowledge
from jarvis.specialists import base
from tests.conftest import EXAMPLE, REPO

CASES = REPO / "evals" / "cases" / "example-cases.json"


def toko():
    (only,) = Registry.load(REPO, EXAMPLE).all()  # the tracked tree holds exactly one business
    return only


def test_the_template_has_every_specialist_and_five_documents():
    b = toko()
    assert b.key == "example-toko" and list(b.specialists) == ["assistant", "sop_expert", "researcher"]
    assert all(base.get(name) is not None for name in b.specialists)
    assert [name for name, _ in Knowledge(b).documents()] == [
        "01-people.md", "02-products-and-words.md", "03-how-work-runs.md", "04-rules.md", "05-facts-that-change.md"]
    assert Knowledge(b).persona() and b.private_terms == ("Gudang Melati",)


def test_names_become_sender_ids():
    b = toko()
    assert b.id_for_name("Dimas") == "sim:dimas" and b.id_for_name("mbak wulan") == "sim:wulan"
    assert b.id_for_name("jarvis") == "sim:jarvis" and b.id_for_name("Pak Tamu") == "sim:unknown-pak-tamu"


def test_the_example_cases_fit_the_template_business():
    data = json.loads(CASES.read_text(encoding="utf-8"))
    b = toko()
    assert data["business_key"] == b.key
    people = {m.name for m in b.members} | {"Jarvis"}
    handlers = [c["expected"]["handler"] for c in data["cases"]]
    assert len(data["cases"]) == 15 and len({c["id"] for c in data["cases"]}) == 15
    assert {h for h in handlers if h} == set(b.specialists) and handlers.count(None) == 2
    assert (handlers.count("sop_expert"), handlers.count("researcher")) == (4, 2)
    for case in data["cases"]:
        assert {line["from"] for line in case["chat"]} <= people, case["id"]
        owners = [t.get("owner") for t in case["open_tasks"]] + [
            a["task"]["owner"] for a in case["expected"]["actions"] if a["type"] == "new_task"]
        assert {o for o in owners if o} <= people, case["id"]
        if case["expected"]["handler"] == "researcher":
            assert "web_results" in case, case["id"]


def test_each_specialist_has_a_one_line_route_description():
    for name in ("assistant", "sop_expert", "researcher"):
        line = base.get(name).route_description
        assert line and "\n" not in line and len(line) < 400
    assert [base.get(n).only_when_asked for n in ("assistant", "sop_expert", "researcher")] == [False, True, True]
