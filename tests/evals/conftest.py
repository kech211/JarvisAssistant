"""Shared helpers for the eval tests. No real pipeline, no model."""

from __future__ import annotations

from pathlib import Path

import pytest

from jarvis.types import AppliedAction, Reply, Result, Task

REPO = Path(__file__).resolve().parents[2]
EXAMPLE_CASES = REPO / "evals" / "cases" / "example-cases.json"  # tracked, invented
EXTRA_CASES = Path(__file__).resolve().parent / "fixtures" / "grader-cases.json"  # invented, one per grading feature


def _load(path):
    from jarvis.evals import runner
    return runner.load_cases(path)


@pytest.fixture(scope="session")
def example_cases():
    return _load(EXAMPLE_CASES)


@pytest.fixture(scope="session")
def all_cases(example_cases):
    """The example cases plus the extra invented ones the grader tests need."""
    return example_cases + _load(EXTRA_CASES)


@pytest.fixture(scope="session")
def private_cases():
    from jarvis import locations
    path = locations.private_cases_file(REPO)  # the real test; not in a public copy
    if path is None:
        pytest.skip("the private case file is not in this copy")
    return _load(path)


@pytest.fixture(scope="session")
def case_by_id(all_cases):
    return {c["id"]: c for c in all_cases}


@pytest.fixture(scope="session")
def toko():
    """The invented example business the tracked cases are written for."""
    from jarvis.context import Registry
    return Registry.load(REPO, REPO / "businesses").get("example-toko")


def make_task(id="T9", name="x", owner=None, deadline=None, deadline_time=None, items=None, notes=None, status="open"):
    return Task(id=id, name=name, owner=owner, asked_by=None, deadline=deadline, deadline_time=deadline_time,
                items=list(items or []), notes=list(notes or []), status=status)


def perfect_result(case, reply_text=None) -> Result:
    """Build the Result a flawless Jarvis would give for this case."""
    exp = case["expected"]
    open_tasks = {t["id"]: t for t in case["open_tasks"]}
    actions = []
    for n, a in enumerate(exp["actions"], start=1):
        if a["type"] == "new_task":
            t = a["task"]
            task = make_task(id=f"T9{n}", name=t["name"], owner=t["owner"], deadline=t["deadline"],
                             deadline_time=t.get("deadline_time"), items=[dict(i) for i in t["items"]],
                             status="open" if t["certainty"] == "sure" else "maybe")
            actions.append(AppliedAction(type="new_task", task_id=task.id, task=task))
            continue
        before = open_tasks[a["task_id"]]
        task = make_task(id=before["id"], name=before["name"], owner=before["owner"], deadline=before["deadline"],
                         items=[dict(i) for i in before["items"]], status=before["status"])
        changes = a.get("changes") or {}
        if a["type"] == "update_task":
            if "owner" in changes:
                task.owner = changes["owner"]
            if "deadline" in changes:
                task.deadline = changes["deadline"]
            if "note" in changes:
                task.notes.append(changes["note"])
            for item in changes.get("add_items", []):
                task.items.append(dict(item))
            for name in changes.get("remove_items", []):
                task.items = [i for i in task.items if i["name"].lower() != name.lower()]
        task.status = {"done_task": "done", "cancel_task": "cancelled", "reopen_task": "open"}.get(a["type"], task.status)
        actions.append(AppliedAction(type=a["type"], task_id=task.id, task=task, changes=dict(changes)))
    reply = exp["reply"]
    text = reply_text
    if text is None:
        text = "" if reply["kind"] == "none" else "oke: " + ", ".join(reply.get("must_include", []))
    return Result(
        status="handled" if exp["handler"] else "quiet",
        business=case.get("business_key"),
        route=exp["handler"] or "quiet",
        actions=actions,
        reply=Reply(kind=reply["kind"], text=text),
        model_calls=2 if exp["handler"] else 1,
        input_tokens=1000,
        output_tokens=50,
    )


class FakeBusinessStore:
    def __init__(self):
        self.seeded = []

    def seed_task(self, **kwargs):
        self.seeded.append(kwargs)

    def mark_decided(self, group_id, message_id):
        self.decided_through = message_id


class FakeStore:
    def __init__(self):
        self.asked_for = []
        self.business_store = FakeBusinessStore()

    def for_business(self, key):
        self.asked_for.append(key)
        return self.business_store


class FakeJarvis:
    """Stands in for the pipeline: records what it is given, answers with `answer(msg)`."""

    def __init__(self, model=None, answer=None):
        from jarvis.context import Registry
        self.registry = Registry.load(REPO, REPO / "businesses")  # the adapter looks the business up here
        self.model = model
        self.store = FakeStore()
        self.stored = []
        self.handled = []
        self.answer = answer

    def store_only(self, msg):
        self.stored.append(msg)

    def handle(self, msg):
        self.handled.append(msg)
        if self.answer is None:
            return Result(status="quiet", route="quiet")
        return self.answer(self, msg)


@pytest.fixture
def helpers():
    class H:
        pass

    H.make_task = staticmethod(make_task)
    H.perfect_result = staticmethod(perfect_result)
    H.FakeJarvis = FakeJarvis
    return H
