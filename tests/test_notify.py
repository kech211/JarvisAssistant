"""Mail for the owner: settings from the environment, a pretend mail server."""

import pytest

import jarvis.notify as notify
from jarvis.notify import MailError, Mailer

ENV = {"JARVIS_SMTP_HOST": "mail.example.test", "JARVIS_SMTP_USER": "robot@example.test",
       "JARVIS_SMTP_PASSWORD": "pw-TOP-SECRET-123", "JARVIS_ALERT_EMAIL_TO": "owner@example.test, second@example.test"}


class PretendServer:
    """Stands in for smtplib.SMTP: remembers what was asked of it."""

    def __init__(self, fail_at=None):
        self.calls, self.sent, self.fail_at = [], [], fail_at

    def __call__(self, host, port, timeout):
        self._step("connect", host, port, timeout)
        return self

    def _step(self, name, *args):
        self.calls.append((name, *args))
        if self.fail_at == name:
            raise OSError(f"broken at {name} with pw-TOP-SECRET-123 in the text")

    def login(self, user, password):
        self._step("login", user, password)

    def send_message(self, message, from_addr=None, to_addrs=None):
        self._step("send")
        self.sent.append((message, from_addr, to_addrs))

    def quit(self):
        self._step("quit")


def mailer(server=None, **env):
    lines = []
    return Mailer.from_env({**ENV, **env}, log=lines.append, connect=server or PretendServer()), lines


def test_settings_from_the_environment():
    made, lines = mailer()
    assert (made.host, made.port, made.user, made.sender) == (
        "mail.example.test", 587, "robot@example.test", "robot@example.test")
    assert made.to == ("owner@example.test", "second@example.test") and lines == []
    other, _ = mailer(JARVIS_SMTP_PORT="465", JARVIS_ALERT_EMAIL_FROM="jarvis@example.test")
    assert other.port == 465 and other.sender == "jarvis@example.test"


@pytest.mark.parametrize("missing", ["JARVIS_SMTP_HOST", "JARVIS_SMTP_USER", "JARVIS_SMTP_PASSWORD",
                                     "JARVIS_ALERT_EMAIL_TO"])
def test_a_missing_setting_switches_mail_off_and_says_so_once(missing):
    made, lines = mailer(**{missing: "  "})
    assert made is None and len(lines) == 1
    assert "off" in lines[0] and missing in lines[0] and "pw-TOP-SECRET" not in lines[0]


def test_nothing_set_at_all_is_off_and_a_bad_port_too():
    lines = []
    assert Mailer.from_env({}, log=lines.append) is None and len(lines) == 1
    made, lines = mailer(JARVIS_SMTP_PORT="five")
    assert made is None and "JARVIS_SMTP_PORT" in lines[0]


def test_send_logs_in_and_sends_one_plain_mail():
    server = PretendServer()
    made, _ = mailer(server)
    made.send("[Jarvis Lab] hello", "Line one.\nLine two.")
    assert [c[0] for c in server.calls] == ["connect", "login", "send", "quit"]
    assert server.calls[0] == ("connect", "mail.example.test", 587, 30)
    assert server.calls[1] == ("login", "robot@example.test", "pw-TOP-SECRET-123")
    message, sender, to = server.sent[0]
    assert sender == "robot@example.test" and to == ["owner@example.test", "second@example.test"]
    assert message["Subject"] == "[Jarvis Lab] hello" and message["To"] == "owner@example.test, second@example.test"
    assert message.get_content().strip() == "Line one.\nLine two." and not message.is_multipart()
    assert "pw-TOP-SECRET" not in message.as_string()


def test_a_file_can_be_attached_and_another_address_named(tmp_path):
    server = PretendServer()
    made, _ = mailer(server)
    path = tmp_path / "jarvis-20270105.bak"
    path.write_bytes(b"\x00\x01sealed bytes")
    made.send("backup", "The backup is attached.", attachment=path, to=["vault@example.test"])
    message, _, to = server.sent[0]
    assert to == ["vault@example.test"] and message["To"] == "vault@example.test"
    parts = list(message.iter_attachments())
    assert len(parts) == 1 and parts[0].get_filename() == "jarvis-20270105.bak"
    assert parts[0].get_payload(decode=True) == b"\x00\x01sealed bytes"


@pytest.mark.parametrize("step", ["connect", "login", "send"])
def test_a_failure_says_only_what_kind_and_never_the_password(step):
    made, _ = mailer(PretendServer(fail_at=step))
    with pytest.raises(MailError) as caught:
        made.send("subject", "body")
    assert "OSError" in str(caught.value) and "pw-TOP-SECRET" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__  # the server's own words stay out
    assert "pw-TOP-SECRET" not in repr(made)


def test_a_missing_attachment_is_a_mail_error(tmp_path):
    made, _ = mailer()
    with pytest.raises(MailError):
        made.send("subject", "body", attachment=tmp_path / "gone.bak")


def test_port_587_upgrades_the_line_and_port_465_starts_encrypted(monkeypatch):
    seen = []

    class Plain:
        def __init__(self, host, port, timeout=None):
            seen.append(("plain", host, port, timeout))

        def starttls(self, context=None):
            seen.append(("starttls", context is not None))

    class Encrypted:
        def __init__(self, host, port, timeout=None, context=None):
            seen.append(("ssl", host, port, timeout, context is not None))

    monkeypatch.setattr(notify.smtplib, "SMTP", Plain)
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", Encrypted)
    assert isinstance(notify.open_line("mail.example.test", 587, 30), Plain)
    assert isinstance(notify.open_line("mail.example.test", 465, 30), Encrypted)
    assert seen == [("plain", "mail.example.test", 587, 30), ("starttls", True),
                    ("ssl", "mail.example.test", 465, 30, True)]
