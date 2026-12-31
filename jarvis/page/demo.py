"""Pretend tasks, to look at the page before any real chat exists.

Everything here is invented. The tasks are spread over whatever businesses
the registry holds, using their own member names.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta

from jarvis.context import Registry
from jarvis.store import Store
from jarvis.types import Expense, Task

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

# Pretend expenses, shown only when asked for (`preview --demo --expenses`):
# (what, whole Rupiah, days before today, category, paid to, method)
PRETEND_EXPENSES = [
    ("Bensin motor operasional", 50000, 0, "transport", "SPBU", "tunai"),
    ("Kabel 50 meter", 425000, 0, "bahan", "Toko Listrik Maju", "transfer"),
    ("Makan siang tim", 96000, 1, "makan", "Warung Bu Sari", "tunai"),
    ("Isolasi dan lakban", 45000, 2, "bahan", "Toko Listrik Maju", "tunai"),
    ("Upah tukang harian", 300000, 4, "upah", None, "tunai"),
    ("Sewa tangga", 150000, 9, "alat", None, "transfer"),
    ("Token listrik kantor", 200000, 16, "operasional", None, "transfer"),
    ("Servis mobil operasional", 1250000, 33, "transport", "Bengkel Jaya", "transfer"),
    ("Kertas dan tinta printer", 185000, 40, None, None, None),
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


def seed_expenses(registry: Registry, store: Store, now: datetime) -> None:
    """Invented expenses for every business that has the "expenses" feature."""
    businesses = [b for b in registry.all() if "expenses" in b.features]
    for index, (what, amount, age, category, paid_to, method) in enumerate(PRETEND_EXPENSES):
        if not businesses:
            return
        business = businesses[index % len(businesses)]  # dealt out in turn, like the tasks
        people = [m.name for m in business.members] or [None]
        moment = now - timedelta(days=age)
        payer = people[index % len(people)]
        # For the picture: two in three were paid with someone's own money, and half of those were paid back.
        owed = payer if index % 3 else None
        store.for_business(business.key).create_expense(
            Expense(id="", spent_on=moment.astimezone(business.tz).date().isoformat(), amount=amount, what=what,
                    category=category, paid_by=payer, paid_to=paid_to, method=method, reimburse_to=owed,
                    reimbursed_at=moment.isoformat(timespec="seconds") if owed and index % 3 == 2 else None),
            by="demo", at=moment.isoformat(timespec="seconds"), source_message_id=None)


def _change(bs, task: Task, action: str, at: str, **fields) -> Task:
    after = copy.deepcopy(task)
    for name, value in fields.items():
        setattr(after, name, value)
    return bs.change_task(task, after, action=action, by="demo", at=at, source_message_id=None)
