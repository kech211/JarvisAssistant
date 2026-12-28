"""Helpers for the WhatsApp connection tests. Everything runs against a
pretend WAHA and a scripted model; no test needs a network or a key."""

import json
import random

import pytest

from jarvis.models import ScriptedClient
from jarvis.pipeline import Jarvis
from jarvis.whatsapp.config import make_config
from jarvis.whatsapp.connection import Connection, Intake
from jarvis.whatsapp.state import State
from jarvis.whatsapp.waha import MediaRefused, NotAllowed
from tests.conftest import ALPHA, BETA
from tests.whatsapp.pretend_waha import GROUP, message_event

T0 = 1_800_000_000.0  # the pretend "now" every test starts at
BETA_GROUP = "400500600@g.us"


class Clock:
    def __init__(self, now=T0):
        self.now, self.slept = now, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class FakeWaha:
    """Stands in for jarvis.whatsapp.waha.Waha. `fail` holds exceptions to
    raise on the next sends, in order."""

    def __init__(self, allowed):
        self.allowed, self.calls, self.fail, self.status = set(allowed), [], [], "WORKING"
        self.media = {}  # address -> the bytes of a pretend picture, or an exception to raise
        self.downloads = []  # every address a picture was asked for

    def download_media(self, url, max_bytes):
        self.downloads.append(url)
        found = self.media.get(url, MediaRefused("no such file"))
        if isinstance(found, BaseException):
            raise found
        if len(found) > max_bytes:
            raise MediaRefused("the picture is larger than allowed")
        return found

    def session_status(self):
        return self.status

    def _send(self, call, group):
        if group not in self.allowed:
            raise NotAllowed("not allowed")
        if self.fail:
            error = self.fail.pop(0)
            if error is not None:
                raise error
        self.calls.append(call)

    def send_text(self, group_id, text, reply_to=None):
        self._send(("text", group_id, text, reply_to), group_id)

    def react(self, group_id, message_full_id, emoji):
        self._send(("reaction", group_id, emoji, message_full_id), group_id)

    def typing(self, group_id, on):
        self.calls.append(("typing", group_id, on))

    def sends(self):
        return [c for c in self.calls if c[0] != "typing"]


class Lab:
    """A Jarvis with businesses alpha and beta, wired to a fake WAHA."""

    def __init__(self, root, replies, dry_run=False, groups=(GROUP,), learn_names=(), **limits):
        (root / "local").mkdir(exist_ok=True)
        (root / "local" / "ids.json").write_text(json.dumps({
            "alpha": {"groups": {ALPHA["groups"][0]["name"]: [GROUP]}},
            "beta": {"groups": {BETA["groups"][0]["name"]: [BETA_GROUP]}}}))
        self.db = root / "data" / "jarvis.db"
        self.model = ScriptedClient(replies)
        self.jarvis = Jarvis(root=root, db_path=self.db, model=self.model)
        self.cfg = make_config(waha_url="http://waha.test", api_key="k", session="Jarvis", listen_groups=groups,
                               dry_run=dry_run, limits=limits)
        self.clock = Clock()
        self.waha = FakeWaha(groups)
        self.conn = Connection(self.jarvis, self.cfg, self.waha, self.db, now=self.clock, sleep=self.clock.sleep,
                               rng=random.Random(7), learn_names=learn_names)
        self.state = self.conn.state
        self.intake = Intake(self.cfg, State(self.db), self.clock, photo_groups=self.conn.photo_groups())
        self.intake.connected("WORKING")
        self.alpha = self.jarvis.store.for_business("alpha")

    def hear(self, mid="A1", text="halo", **more):
        more.setdefault("at", self.clock.now)
        return self.intake.on_event(message_event(mid=mid, text=text, **more))

    def run(self, seconds, step=1.0):
        """Let time pass, one round of work per step."""
        end = self.clock.now + seconds
        while self.clock.now < end:
            self.conn.tick()
            self.clock.now += step

    def outbox(self):
        return [(r["kind"], r["status"]) for r in self.alpha.outbox()]

    def attention(self):
        return [r["kind"] for r in self.alpha.attention()]


@pytest.fixture
def lab(root):
    return lambda replies=(), **kw: Lab(root, list(replies), **kw)
