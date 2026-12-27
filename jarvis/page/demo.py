"""Pretend tasks, to look at the page before any real chat exists.

Everything here is invented. The tasks are spread over whatever businesses
the registry holds, using their own member names.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta

from jarvis.context import Registry
from jarvis.store import Store
from jarvis.types import Task

# (name, deadline in days from today or None, days since last touched, status, pushed)
PRETEND = [
    ("Kirim sampel ke kontraktor", -2, 2, "open", False),
    ("Tagih pelunasan proyek kafe", -1, 1, "open", False),
    ("Belanja perlengkapan toko", 0, 0, "open", False),
    ("Kirim penawaran ke arsitek", 0, 1, "open", False),
    ("Foto display baru untuk katalog", 3, 0, "open", True),
    ("Cek stok warna abu", None, 5, "open", False),
    ("Update daftar harga", 6, 1, "open", False),
    ("Servis AC toko?", None, 0, "maybe", False),
    ("Antar barang ke proyek perumahan", -1, 1, "done", False),
]


def seed(registry: Registry, store: Store, now: datetime) -> None:
    businesses = registry.all()
    for index, (name, due, age, status, pushed) in enumerate(PRETEND):
        business = businesses[index % len(businesses)]  # deal the tasks out in turn
        bs = store.for_business(business.key)
        people = [m.name for m in business.members] or [None]
        touched = (now - timedelta(days=age)).isoformat(timespec="seconds")
        deadline = None if due is None else (now + timedelta(days=due)).astimezone(business.tz).date().isoformat()
        task = Task(id="", name=name, owner=people[index % len(people)], asked_by=None, deadline=deadline,
                    deadline_time=None, items=[], notes=[], status="maybe" if status == "maybe" else "open")
        bs.create_task(task, by="demo", at=touched, source_message_id=None)
        if pushed:
            task = _change(bs, task, "update_task", now.isoformat(timespec="seconds"), push_today=True)
        if status == "done":
            _change(bs, task, "done_task", touched, status="done")


def _change(bs, task: Task, action: str, at: str, **fields) -> Task:
    after = copy.deepcopy(task)
    for name, value in fields.items():
        setattr(after, name, value)
    return bs.change_task(task, after, action=action, by="demo", at=at, source_message_id=None)
