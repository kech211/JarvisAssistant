"""The HTTP client, the WebSocket client and the listener, against a real
local server that pretends to be WAHA."""

import threading
import time

import pytest

from jarvis.whatsapp import ws
from jarvis.whatsapp.config import ConfigError, load_config, make_config
from jarvis.whatsapp.connection import Intake, listen
from jarvis.whatsapp.state import State
from jarvis.whatsapp.waha import MediaRefused, NotAllowed, Waha, WahaDown, WahaRefused, WahaUnknown
from tests.whatsapp.pretend_waha import GROUP, KEY, OTHER_GROUP, PretendWaha, frame, message_event

# The only requests the connection may ever make to a WAHA server.
SAFE = {("GET", "/api/sessions/Jarvis"), ("GET", "/api/server/version"), ("POST", "/api/sendText"), ("PUT", "/api/reaction"),
        ("POST", "/api/startTyping"), ("POST", "/api/stopTyping")}


@pytest.fixture
def server():
    s = PretendWaha()
    yield s
    s.close()


def client(server, **kw):
    return Waha(server.url, KEY, "Jarvis", [GROUP], **kw)


def test_every_call_the_client_can_make_is_on_the_safe_list(server):
    w = client(server)
    assert w.session_status() == "WORKING"
    server.answers["/api/server/version"] = (200, {"version": "2026.1.1", "engine": "NOWEB", "tier": "CORE"})
    assert w.server_version() == "2026.1.1 NOWEB CORE"
    w.typing(GROUP, True)
    w.typing(GROUP, False)
    w.send_text(GROUP, "siap", reply_to=f"false_{GROUP}_A1_x")
    w.react(GROUP, f"false_{GROUP}_A1_x", "📝")
    assert set(server.paths()) == SAFE
    assert server.requests[4][2] == {"session": "Jarvis", "chatId": GROUP, "text": "siap", "linkPreview": False,
                                     "reply_to": f"false_{GROUP}_A1_x"}
    assert server.requests[5][2] == {"session": "Jarvis", "messageId": f"false_{GROUP}_A1_x", "reaction": "📝"}


def test_the_client_has_no_way_to_touch_the_session_or_its_webhooks():
    public = {n for n in dir(Waha) if not n.startswith("_")}
    assert public == {"session_info", "session_status", "server_version", "store_settings", "group_participants",
                      "send_text", "react", "typing", "download_media"}


@pytest.mark.parametrize("config, found", [
    ({"noweb": {"store": {"enabled": True, "fullSync": False}}}, {"enabled": True, "full_sync": False}),
    ({"noweb": {"store": {"enabled": True, "fullSync": True}}}, {"enabled": True, "full_sync": True}),
    ({"noweb": {"store": {"enabled": False}}}, {"enabled": False, "full_sync": None}),
    ({"noweb": {"store": {}}}, {"enabled": None, "full_sync": None}),
    ({"noweb": {}}, {"enabled": None, "full_sync": None}),
    ({"webhooks": []}, {"enabled": None, "full_sync": None}),
    (None, {"enabled": None, "full_sync": None}),  # a session without a config
    ("odd", {"enabled": None, "full_sync": None}),
    ({"noweb": {"store": "odd"}}, {"enabled": None, "full_sync": None}),
    ({"noweb": {"store": {"enabled": "true", "fullSync": 1}}}, {"enabled": None, "full_sync": None}),  # not a yes or no
])
def test_the_message_store_settings_are_read_from_the_session_info_and_nothing_is_changed(server, config, found):
    server.session = {"name": "Jarvis", "status": "WORKING", "me": {"id": "6200000001@c.us"}}
    if config is not None:
        server.session["config"] = config
    w = client(server)
    assert w.store_settings() == found
    assert server.requests == [("GET", "/api/sessions/Jarvis", None)]  # one read; nothing was sent or set
    # Handed the session info someone already fetched, it asks WAHA nothing at all.
    assert w.store_settings(server.session) == found and len(server.requests) == 1


def test_a_send_to_an_unlisted_group_never_leaves_the_program(server):
    w = client(server)
    for call in (lambda: w.send_text(OTHER_GROUP, "x"), lambda: w.typing(OTHER_GROUP, True),
                 lambda: w.react(OTHER_GROUP, f"false_{OTHER_GROUP}_A1_x", "👍"),
                 lambda: w.react(GROUP, f"false_{OTHER_GROUP}_A1_x", "👍")):
        with pytest.raises(NotAllowed):
            call()
    assert server.requests == []


def test_errors_are_sorted_into_safe_to_retry_refused_and_unknown(server):
    w = client(server, timeout=0.3)
    server.answers["/api/sendText"] = (422, {"error": "bad"})
    with pytest.raises(WahaRefused):
        w.send_text(GROUP, "x")
    server.answers["/api/sendText"] = (500, {"error": "boom"})
    with pytest.raises(WahaUnknown):
        w.send_text(GROUP, "x")
    with pytest.raises(WahaDown):
        Waha("http://127.0.0.1:9", KEY, "Jarvis", [GROUP], timeout=0.3).send_text(GROUP, "x")


def test_error_texts_never_hold_the_key(server):
    server.answers["/api/sendText"] = (401, {})
    with pytest.raises(WahaRefused) as err:
        client(server).send_text(GROUP, "x")
    assert KEY not in str(err.value)
    with pytest.raises(ws.WsError) as err:
        ws.connect(f"ws://127.0.0.1:9/ws?x-api-key={KEY}", timeout=0.3)
    assert KEY not in str(err.value)
    assert KEY not in repr(make_config(waha_url=server.url, api_key=KEY, listen_groups=[GROUP]))


# --- WebSocket ---------------------------------------------------------------
def ws_url(server):
    return server.url.replace("http", "ws") + f"/ws?session=Jarvis&x-api-key={KEY}"


def test_websocket_reads_small_large_and_split_messages_and_a_close(server):
    sock = ws.connect(ws_url(server), timeout=2)
    server.events.put({"n": 1})
    server.events.put({"big": "x" * 70000})
    server.events.put(frame(0x1, b'{"a":', fin=False) + frame(0x9, b"hi") + frame(0x0, b'"b"}'))
    server.events.put(None)
    assert sock.recv() == '{"n": 1}'
    assert len(sock.recv()) > 70000
    assert sock.recv() == '{"a":"b"}'
    assert sock.recv() is None and sock.closed


def test_websocket_pings_when_idle_and_gives_up_on_a_dead_line(server):
    sock = ws.connect(ws_url(server), timeout=0.2, max_idle_timeouts=50)
    threading.Timer(0.7, lambda: server.events.put({"late": True})).start()
    assert sock.recv() == '{"late": true}' and server.pings >= 1
    sock.close()


def test_websocket_gives_up_on_a_line_that_stays_silent():
    import socket
    quiet = socket.socket()
    quiet.bind(("127.0.0.1", 0))
    quiet.listen(1)
    client_side = socket.create_connection(quiet.getsockname(), timeout=0.05)
    sock = ws.WebSocket(client_side, max_idle_timeouts=2)
    with pytest.raises(ws.WsError, match="silent"):
        sock.recv()
    quiet.close()


def test_the_key_is_in_the_address_because_waha_closes_a_header_only_socket(server):
    from jarvis.whatsapp.connection import open_events
    cfg = make_config(waha_url=server.url, api_key=KEY, session="Jarvis", listen_groups=[GROUP])
    header_only = ws.connect(server.url.replace("http", "ws") + "/ws?session=Jarvis", headers={"X-Api-Key": KEY}, timeout=2)
    assert header_only.recv() is None and header_only.close_note == "code 1008, Unauthorized"
    sock = open_events(cfg, ["message.any"], timeout=2)
    server.events.put({"n": 1})
    assert sock.recv() == '{"n": 1}' and KEY in server.ws_queries[-1]
    sock.close()


def test_a_socket_that_opens_and_closes_at_once_never_counts_as_listening(server, tmp_path, caplog):
    server.ws_close_at_once = True
    cfg = make_config(waha_url=server.url, api_key=KEY, session="Jarvis", listen_groups=[GROUP])
    state = State(tmp_path / "j.db")

    class Stop:  # stands in for the stop switch: remembers the pauses, stops after five tries
        pauses = []
        def is_set(self):
            return len(self.pauses) >= 5
        def wait(self, seconds):
            self.pauses.append(seconds)

    class Even:
        @staticmethod
        def uniform(a, b):
            return 1.0

    stop = Stop()
    listen(cfg, Intake(cfg, state), client(server), stop, rng=Even)
    assert stop.pauses == [2.0, 4.0, 8.0, 16.0, 32.0], "the pause grows; WAHA is not hammered"
    assert state.status()["listener"] == "disconnected" and "code 1008" in state.status()["last_error"]
    assert state.gaps() == [], "failed tries do not flood the owner with notes"
    assert "listening to WAHA" not in caplog.text.replace("not listening to WAHA", "")
    assert KEY not in caplog.text and KEY not in state.status()["last_error"]
    assert server.requests == [], "the session is not even asked while the line is unproven"


def test_a_quiet_line_that_holds_counts_as_listening(server, tmp_path, monkeypatch):
    cfg = make_config(waha_url=server.url, api_key=KEY, session="Jarvis", listen_groups=[GROUP])
    state, stop = State(tmp_path / "j.db"), threading.Event()
    real = ws.connect
    quick = lambda url, **kw: real(url, **{**kw, "timeout": 0.2})
    thread = threading.Thread(target=listen, args=(cfg, Intake(cfg, State(tmp_path / "j.db")), client(server), stop),
                              kwargs={"connect": quick}, daemon=True)
    thread.start()
    deadline = time.time() + 5
    while not server.ws_queries and time.time() < deadline:
        time.sleep(0.01)
    assert state.status().get("listener") != "connected", "an open socket alone proves nothing yet"
    while state.status().get("listener") != "connected" and time.time() < deadline:
        time.sleep(0.05)
    stop.set()
    assert state.status()["listener"] == "connected" and state.status()["session_status"] == "WORKING"


def test_websocket_refused_without_the_key(server):
    with pytest.raises(ws.WsError):
        ws.connect(server.url.replace("http", "ws") + "/ws?session=Jarvis", timeout=2)


# --- the listener, end to end ---------------------------------------------------
def test_the_listener_stores_listed_messages_reconnects_and_never_changes_waha(server, tmp_path):
    cfg = make_config(waha_url=server.url, api_key=KEY, session="Jarvis", listen_groups=[GROUP])
    state = State(tmp_path / "j.db")
    stop = threading.Event()

    class Quick:  # reconnect pauses shortened for the test
        @staticmethod
        def uniform(a, b):
            return 0.01

    thread = threading.Thread(target=listen, args=(cfg, Intake(cfg, State(tmp_path / "j.db")), client(server), stop),
                              kwargs={"rng": Quick}, daemon=True)
    thread.start()
    server.events.put(message_event("A1", "halo"))
    server.events.put(message_event("B1", "rahasia", group=OTHER_GROUP))
    server.events.put({"event": "session.status", "session": "Jarvis", "payload": {"status": "WORKING"}})
    server.events.put(None)  # WAHA drops the line...
    deadline = time.time() + 5
    while len(server.ws_queries) < 2 and time.time() < deadline:
        time.sleep(0.02)
    server.events.put(message_event("A2", "lagi"))  # ...and the listener is back
    while state.waiting_inbox() < 2 and time.time() < deadline:
        time.sleep(0.02)
    stop.set()
    assert state.waiting_inbox() == 2 and state.full_id(GROUP, "B1") is None
    assert len(state.gaps()) == 1, "the dropped line is written down, however short"
    assert state.status()["listener"] == "connected"
    assert "events=message.any" in server.ws_queries[0] and "session=Jarvis" in server.ws_queries[0]
    assert set(server.paths()) <= {("GET", "/api/sessions/Jarvis")}, "listening only ever reads"


# --- config ---------------------------------------------------------------------
def test_config_needs_the_key_from_the_environment_and_refuses_typos(tmp_path):
    (tmp_path / "local").mkdir()
    path = tmp_path / "local" / "whatsapp.json"
    with pytest.raises(ConfigError):
        load_config(tmp_path, env={})
    path.write_text('{"listen_groups": ["1@g.us"]}')
    env = {"WAHA_URL": "https://waha.example", "WAHA_API_KEY": "k"}
    cfg = load_config(tmp_path, env=env)
    assert cfg.dry_run is True, "sending is off until someone switches it on"
    for bad_env in ({}, {"WAHA_URL": "waha.example", "WAHA_API_KEY": "k"}, {"WAHA_URL": "https://waha.example"}):
        with pytest.raises(ConfigError):
            load_config(tmp_path, env=bad_env)
    for bad_file in ('{"listen_groups": []}', '{"listen_groups": ["1@g.us"], "api_key": "k"}',
                     '{"listen_groups": ["1@g.us"], "limits": {"max_sends_per_hours": 5}}',
                     '{"listen_groups": ["1@g.us"], "limits": {"min_gap_seconds": [9, 2]}}',
                     '{"listen_groups": ["1@g.us"], "dry_run": "no"}'):
        path.write_text(bad_file)
        with pytest.raises(ConfigError):
            load_config(tmp_path, env=env)


def test_group_members_are_read_for_listed_groups_only_and_errors_never_name_the_group():
    from tests.whatsapp.pretend_waha import GROUP, KEY, OTHER_GROUP, PretendWaha
    from jarvis.whatsapp.waha import NotAllowed, Waha, WahaError
    server = PretendWaha()
    try:
        path = f"/api/Jarvis/groups/{GROUP}/participants/v2"
        server.answers[path] = (200, [{"id": "1@lid", "role": "admin"}])
        waha = Waha(server.url, KEY, "Jarvis", [GROUP])
        assert waha.group_participants(GROUP) == [{"id": "1@lid", "role": "admin"}]
        assert ("GET", path) in server.paths()
        with pytest.raises(NotAllowed):
            waha.group_participants(OTHER_GROUP)
        server.answers[path] = (500, {"error": "boom"})
        with pytest.raises(WahaError) as err:
            waha.group_participants(GROUP)
        assert GROUP not in str(err.value)
    finally:
        server.close()
    with pytest.raises(WahaError) as err:  # WAHA is gone
        Waha(server.url, KEY, "Jarvis", [GROUP]).group_participants(GROUP)
    assert GROUP not in str(err.value)


def test_a_plain_http_address_with_a_name_and_a_port_works_for_listening_sending_and_members(server):
    """WAHA reached inside Docker is "http://waha:3000": no TLS, a host name, a port."""
    from jarvis.whatsapp.connection import open_events
    seen = {}

    def fake_connect(url, **more):
        seen["url"] = url
        return "socket"

    inside = make_config(waha_url="http://waha:3000", api_key=KEY, session="Jarvis", listen_groups=[GROUP])
    assert open_events(inside, ["message.any"], connect=fake_connect) == "socket"
    assert seen["url"].startswith("ws://waha:3000/ws?session=Jarvis&")

    url = server.url.replace("127.0.0.1", "localhost")  # a name and a port, as inside Docker
    cfg = make_config(waha_url=url + "/", api_key=KEY, session="Jarvis", listen_groups=[GROUP])
    sock = open_events(cfg, ["message.any"], timeout=2)
    server.events.put({"n": 1})
    assert sock.recv() == '{"n": 1}'
    sock.close()
    assert "Host: localhost:" in server.ws_heads[-1], "WAHA behind a port needs the port in the Host line"
    path = f"/api/Jarvis/groups/{GROUP}/participants/v2"
    server.answers[path] = (200, [{"id": "1@lid", "role": "admin"}])
    waha = Waha(cfg.waha_url, KEY, "Jarvis", [GROUP])
    waha.send_text(GROUP, "halo")
    assert waha.group_participants(GROUP) == [{"id": "1@lid", "role": "admin"}]
    assert ("POST", "/api/sendText") in server.paths() and ("GET", path) in server.paths()


def test_the_server_file_puts_jarvis_on_wahas_network_and_keeps_its_own():
    yaml = pytest.importorskip("yaml")
    from pathlib import Path
    compose = yaml.safe_load((Path(__file__).parents[2] / "deploy" / "docker-compose.hostinger.yml").read_text())
    jarvis, page = compose["services"]["jarvis"], compose["services"]["page"]
    assert set(jarvis["networks"]) == {"default", "waha"}, "default = the way out to Claude and GitHub"
    assert "networks" not in page, "the page never talks to WAHA"
    assert compose["networks"] == {"waha": {"external": True, "name": "${WAHA_NETWORK:-waha-ylww_default}"}}
    assert not any("ports" in s for s in compose["services"].values()), "nothing is published"


# --- fetching a picture (a read; only files of this WAHA server) -----------------
JPEG = b"\xff\xd8\xff\xe0" + b"pretend picture " * 20
FILE = "/api/files/Jarvis/3EB0AA.jpeg"


def test_a_picture_is_fetched_from_the_configured_server_whatever_host_waha_names(server):
    server.files[FILE] = JPEG
    w = client(server)
    # WAHA names itself "localhost:3000"; that host is not even listening here.
    assert w.download_media(f"http://localhost:3000{FILE}?download=1&x=a%20b", 5_000_000) == JPEG
    assert w.download_media(f"https://waha.internal.example{FILE}", 5_000_000) == JPEG
    assert w.download_media(FILE, 5_000_000) == JPEG  # an address without a host works the same
    assert server.paths() == [("GET", FILE)] * 3 and server.queries == ["download=1&x=a%20b", "", ""]
    assert server.keys == [KEY] * 3, "the key goes along, as a header"
    assert all(body is None for _, _, body in server.requests), "a read: nothing is sent"


@pytest.mark.parametrize("address", [
    "http://localhost:3000/api/sendText", "http://localhost:3000/api/sessions/Jarvis/stop",
    "http://localhost:3000/api/files", "http://localhost:3000/api/files/", "/api/files/../sessions/Jarvis",
    "http://localhost:3000/api/files/a/%2e%2e/%2e%2e/sessions/Jarvis", "http://evil.example/files/x.jpg",
    "http://localhost:3000/API/files/x.jpg", "file:///etc/passwd", "/api/files/a b.jpg", "/api/files/a\\..\\b",
    "", "x", None, 5, "http://[bad/api/files/x.jpg",
])
def test_an_address_that_is_not_a_file_of_this_waha_is_refused_before_any_request(server, address):
    with pytest.raises(MediaRefused) as caught:
        client(server).download_media(address, 5_000_000)
    assert server.requests == []
    assert isinstance(caught.value, WahaRefused) and str(address or "none") not in str(caught.value)


def test_a_picture_over_the_size_cap_is_not_kept(server):
    server.files[FILE] = JPEG
    w = client(server)
    assert w.download_media(FILE, len(JPEG)) == JPEG  # exactly the cap is fine
    with pytest.raises(MediaRefused, match="larger"):
        w.download_media(FILE, len(JPEG) - 1)  # refused on what WAHA says the size is
    server.files[FILE] = (200, JPEG, {"Content-Length": None})  # WAHA does not say the size: reading stops at the cap
    with pytest.raises(MediaRefused, match="larger"):
        w.download_media(FILE, 100)
    assert w.download_media(FILE, len(JPEG)) == JPEG
    server.files[FILE] = b""
    with pytest.raises(MediaRefused, match="empty"):
        w.download_media(FILE, 100)


def test_errors_of_a_download_are_the_usual_kinds_and_never_hold_the_address(server):
    secret = f"http://localhost:3000{FILE}?token=VERY-SECRET"
    w = client(server)
    for status, kind in ((404, WahaRefused), (401, WahaRefused), (403, WahaRefused), (500, WahaUnknown),
                         (503, WahaUnknown)):
        server.files[FILE] = (status, b"{}", {})
        with pytest.raises(kind) as caught:
            w.download_media(secret, 1000)
        assert not isinstance(caught.value, MediaRefused)
        for part in ("VERY-SECRET", "3EB0AA", "localhost", "/api/files", KEY):
            assert part not in str(caught.value)
    with pytest.raises(WahaDown) as caught:
        Waha("http://127.0.0.1:9", KEY, "Jarvis", [GROUP], timeout=2).download_media(secret, 1000)
    assert "VERY-SECRET" not in str(caught.value) and "3EB0AA" not in str(caught.value)


def test_a_redirect_is_never_followed_so_the_key_cannot_travel_to_another_server(server):
    other = PretendWaha()
    try:
        other.files[FILE] = JPEG
        server.files[FILE] = (302, b"", {"Location": other.url + FILE})
        with pytest.raises(WahaRefused, match="302"):
            client(server).download_media(FILE, 1000)
        assert other.requests == []
    finally:
        other.close()


def test_a_download_that_trickles_is_given_up_after_the_total_time_not_per_read(server):
    """The socket timeout only limits one read: a server that keeps sending
    a little could hold the worker for minutes. The whole download has a deadline."""
    import time
    server.files[FILE] = (200, b"\xff\xd8\xff" + b"x" * 400, {"X-Trickle": (20, 0.1)})  # about two seconds in all
    w = Waha(server.url, KEY, "Jarvis", [GROUP], timeout=5, media_seconds=0.4)
    started = time.monotonic()
    with pytest.raises(WahaUnknown) as caught:
        w.download_media(f"http://localhost:3000{FILE}?token=VERY-SECRET", 5_000_000)
    assert time.monotonic() - started < 1.5, "given up at the deadline, long before the file ended"
    assert not isinstance(caught.value, MediaRefused) and "longer than" in str(caught.value)
    assert "VERY-SECRET" not in str(caught.value) and "3EB0AA" not in str(caught.value)
    # Within the deadline a file that comes in pieces is read whole, and the size cap still holds.
    server.files[FILE] = (200, JPEG, {"X-Trickle": (50, 0.01)})
    assert Waha(server.url, KEY, "Jarvis", [GROUP], timeout=5).download_media(FILE, 5_000_000) == JPEG
    server.files[FILE] = (200, JPEG, {"X-Trickle": (50, 0.01), "Content-Length": None})
    with pytest.raises(MediaRefused, match="larger"):
        Waha(server.url, KEY, "Jarvis", [GROUP], timeout=5).download_media(FILE, 100)


def test_the_download_deadline_is_thirty_seconds_unless_said_otherwise():
    assert Waha("http://waha.test", KEY, "Jarvis", [GROUP])._media_seconds == 30
