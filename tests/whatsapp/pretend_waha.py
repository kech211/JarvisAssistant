"""A pretend WAHA for tests: a tiny local server that speaks WAHA's HTTP
calls and its /ws event stream, and remembers every request it got.
Nothing here ever touches a real WAHA or WhatsApp."""

import base64
import hashlib
import json
import queue
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
KEY = "test-key"
GROUP = "100200300@g.us"
OTHER_GROUP = "999888777@g.us"


def frame(opcode: int, data: bytes, fin: bool = True) -> bytes:
    head = bytes([(0x80 if fin else 0) | opcode])
    if len(data) < 126:
        head += bytes([len(data)])
    elif len(data) < 65536:
        head += bytes([126]) + struct.pack(">H", len(data))
    else:
        head += bytes([127]) + struct.pack(">Q", len(data))
    return head + data


class PretendWaha:
    def __init__(self):
        self.requests = []  # (method, path, body)
        self.answers = {}  # path -> (status, body) to answer instead of 200
        # path -> bytes of a pretend picture, or (status, bytes, {header: value}) for an odd answer.
        # A header "Content-Length" of None leaves that header out. A pretend header "X-Trickle" of
        # (bytes, seconds) is not sent: the file then leaves in pieces of that size with that pause between.
        self.files = {}
        self.queries = []  # the part after "?" of each request, in order ("" when none)
        self.keys = []  # the X-Api-Key header of each request for a file
        self.session = {"name": "Jarvis", "status": "WORKING", "me": {"id": "6200000001@c.us"}}
        self.events = queue.Queue()  # dicts (sent as JSON), bytes (sent raw) or None (close)
        self.ws_queries = []
        self.ws_heads = []  # the Host line of each socket request
        self.pings = 0
        self.ws_close_at_once = False  # True: accept every socket, then close it at once
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                path, _, query = self.path.partition("?")
                if self.headers.get("X-Api-Key") != KEY:
                    return self._send(401, {"error": "no key"})
                outer.requests.append((method, path, body))
                outer.queries.append(query)
                if method == "GET" and path in outer.files:
                    outer.keys.append(self.headers.get("X-Api-Key"))
                    return self._send_file(outer.files[path])
                if path in outer.answers:
                    return self._send(*outer.answers[path])
                if method == "GET" and path.startswith("/api/sessions/"):
                    return self._send(200, outer.session)
                self._send(200, {"ok": True})

            def _send(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_file(self, entry):
                status, raw, headers = entry if isinstance(entry, tuple) else (200, entry, {})
                headers = {"Content-Type": "image/jpeg", "Content-Length": str(len(raw)), **headers}
                trickle = headers.pop("X-Trickle", None)
                self.send_response(status)
                for name, value in headers.items():
                    if value is not None:
                        self.send_header(name, value)
                self.end_headers()
                if trickle is None:
                    self.wfile.write(raw)
                    return
                import time
                try:
                    for start in range(0, len(raw), trickle[0]):
                        self.wfile.write(raw[start:start + trickle[0]])
                        self.wfile.flush()
                        time.sleep(trickle[1])
                except OSError:
                    pass  # the client gave up: that is the point

            def do_GET(self):
                if self.path.startswith("/ws"):
                    return self._ws()
                self._answer("GET")

            def do_POST(self):
                self._answer("POST")

            def do_PUT(self):
                self._answer("PUT")

            def do_DELETE(self):
                self._answer("DELETE")

            def _ws(self):
                outer.ws_queries.append(self.path)
                outer.ws_heads.append(f"Host: {self.headers.get('Host')}")
                keyed = "x-api-key=" + KEY in self.path
                if not keyed and self.headers.get("X-Api-Key") != KEY:
                    return self._send(401, {"error": "no key"})
                accept = base64.b64encode(hashlib.sha1(
                    (self.headers["Sec-WebSocket-Key"] + GUID).encode()).digest()).decode()
                self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                                  f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
                self.wfile.flush()
                if not keyed or outer.ws_close_at_once:
                    # Like the real WAHA: with the key in a header alone the
                    # socket is accepted and then closed straight away.
                    self.wfile.write(frame(0x8, struct.pack(">H", 1008) + b"Unauthorized"))
                    return
                self.connection.settimeout(0.05)
                while True:
                    try:
                        head = self.connection.recv(2)
                        if not head:
                            return
                        if head[0] & 0x0F == 0x9:  # ping from the client (masked, empty)
                            self.connection.recv(4)
                            outer.pings += 1
                            self.wfile.write(frame(0xA, b""))
                    except TimeoutError:
                        pass
                    except OSError:
                        return
                    try:
                        item = outer.events.get_nowait()
                    except queue.Empty:
                        continue
                    if item is None:
                        self.wfile.write(frame(0x8, b""))
                        return
                    self.wfile.write(item if isinstance(item, bytes) else frame(0x1, json.dumps(item).encode()))
                    self.wfile.flush()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def paths(self):
        return [(m, p) for m, p, _ in self.requests]


def message_event(mid="A1", text="halo", sender="sim:ana", group=GROUP, at=1_800_000_000, session="Jarvis",
                  from_me=False, reply_to=None, event="message.any", **payload):
    """A WAHA message event in the documented shape."""
    data = {"id": f"{'true' if from_me else 'false'}_{group}_{mid}_{sender}", "timestamp": at, "from": group,
            "fromMe": from_me, "participant": sender, "body": text, "hasMedia": False,
            "replyTo": {"id": reply_to} if reply_to else None, "_data": {"notifyName": "Someone"}}
    data.update(payload)
    return {"event": event, "session": session, "me": {"id": "6200000001@c.us"}, "payload": data}
