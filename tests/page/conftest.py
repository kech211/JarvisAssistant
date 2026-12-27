"""Helpers for the page tests: two pretend businesses (alpha, beta), a
stand-in sheet and a clock."""

import copy
from datetime import timedelta

import pytest

from jarvis.context import Registry
from jarvis.page.config import PageConfig
from jarvis.page.sheet import FakeSheet
from jarvis.page.sync import sync_once
from jarvis.store import Store
from tests.conftest import NOW


def stamp(moment):
    return moment.isoformat(timespec="seconds")


class World:
    """Everything a page test needs, with short helpers."""

    def __init__(self, root):
        self.registry = Registry.load(root)
        self.store = Store(":memory:")
        self.sheet = FakeSheet()
        self.now = NOW  # Tuesday 2027-01-05 10:00 WIB
        self.config = PageConfig(language="en")
        self.alpha = self.store.for_business("alpha")
        self.beta = self.store.for_business("beta")
        self._draws = 0

    def _draw_id(self):
        self._draws += 1
        return f"d{self._draws}"

    def sync(self, minutes=1):
        """One sync round, a minute after the last."""
        self.now += timedelta(minutes=minutes)
        return sync_once(self.registry, self.store, self.sheet, self.now, self.config, new_id=self._draw_id)

    def task(self, bs, name="Kirim barang", days_old=0, **more):
        at = stamp(self.now - timedelta(days=days_old))
        return bs.seed_task(name=name, created_at=at, updated_at=at, **more)

    def chat_change(self, bs, task_id, action="update_task", by="Adi", **changes):
        """A change made from the chat side, straight into the store."""
        before = bs.get_task(task_id)
        after = copy.deepcopy(before)
        for key, value in changes.items():
            setattr(after, key, value)
        self.now += timedelta(seconds=5)
        bs.change_task(before, after, action=action, by=by, at=stamp(self.now), source_message_id="m-chat")

    def tab_text(self, tab):
        return "\n".join(" | ".join(str(v) for v in row[1:]) for row in self.sheet.grid[tab])


@pytest.fixture
def world(root):
    return World(root)
