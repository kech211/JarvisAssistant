"""Mail to the owner: the one way Jarvis raises an alarm outside WhatsApp.

Used by the guard (`jarvis/guard.py`) for outage alerts and, when asked,
for mailing the sealed backup file to a second place. Nothing here can send
a WhatsApp message.

Settings, all from the environment:
  JARVIS_SMTP_HOST, JARVIS_SMTP_USER, JARVIS_SMTP_PASSWORD   the mail account Jarvis sends from
  JARVIS_SMTP_PORT          587 (default; the line is encrypted with STARTTLS) or 465 (encrypted from the start)
  JARVIS_ALERT_EMAIL_TO     who gets the alerts; several addresses with commas
  JARVIS_ALERT_EMAIL_FROM   the sender shown (default: the user)
When one of the first four is missing, mail is off: `Mailer.from_env`
returns None and says so once.

The password is only ever handed to the mail server. A failure is reported
by its kind alone (`MailError`), because a mail server's own error text can
repeat what was sent to it.
"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

TIMEOUT_SECONDS = 30
NEEDED = ("JARVIS_SMTP_HOST", "JARVIS_SMTP_USER", "JARVIS_SMTP_PASSWORD", "JARVIS_ALERT_EMAIL_TO")


class MailError(Exception):
    """A mail was not sent. The text is safe to log."""


def addresses(text: str | None) -> tuple[str, ...]:
    """"a@x, b@y" -> ("a@x", "b@y")."""
    return tuple(part.strip() for part in (text or "").split(",") if part.strip())


def open_line(host: str, port: int, timeout: float) -> Any:
    """An encrypted line to the mail server. Port 465 is encrypted from the
    first byte; any other port starts plain and is upgraded before anything
    else is said, so the password never travels in the clear."""
    context = ssl.create_default_context()
    if port == 465:
        return smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    line = smtplib.SMTP(host, port, timeout=timeout)
    line.starttls(context=context)
    return line


class Mailer:
    def __init__(self, host: str, port: int, user: str, password: str, to: Iterable[str], sender: str | None = None,
                 connect: Callable[[str, int, float], Any] = open_line, timeout: float = TIMEOUT_SECONDS):
        self.host, self.port, self.user, self.to = host, port, user, tuple(to)
        self.sender = sender or user
        self._password, self._connect, self._timeout = password, connect, timeout

    def __repr__(self) -> str:  # never the password
        return f"Mailer({self.host}:{self.port}, {len(self.to)} address(es))"

    @classmethod
    def from_env(cls, env: Mapping[str, str], log: Callable[[str], None] = print,
                 connect: Callable[[str, int, float], Any] = open_line) -> "Mailer | None":
        """The mailer the settings describe, or None (mail is off; one log line says why)."""
        get = lambda name: (env.get(name) or "").strip()
        missing = [name for name in NEEDED if not get(name)]
        if missing:
            log(f"Email alerts are off: {', '.join(missing)} not set. Problems are still written to this log.")
            return None
        try:
            port = int(get("JARVIS_SMTP_PORT") or 587)
        except ValueError:
            log("Email alerts are off: JARVIS_SMTP_PORT is not a number.")
            return None
        return cls(get("JARVIS_SMTP_HOST"), port, get("JARVIS_SMTP_USER"), get("JARVIS_SMTP_PASSWORD"),
                   addresses(get("JARVIS_ALERT_EMAIL_TO")), get("JARVIS_ALERT_EMAIL_FROM") or None, connect)

    def send(self, subject: str, body: str, attachment: Path | None = None,
             to: Iterable[str] | None = None) -> None:
        """One plain-text mail, with one file attached when given. Raises
        MailError when it did not go out; nothing is retried here."""
        to = list(self.to if to is None else to)
        message = EmailMessage()
        message["Subject"], message["From"], message["To"] = subject, self.sender, ", ".join(to)
        message.set_content(body)
        try:
            if attachment is not None:
                message.add_attachment(Path(attachment).read_bytes(), maintype="application",
                                       subtype="octet-stream", filename=Path(attachment).name)
            line = self._connect(self.host, self.port, self._timeout)
            try:
                line.login(self.user, self._password)
                line.send_message(message, from_addr=self.sender, to_addrs=to)
            finally:
                try:
                    line.quit()
                except Exception:  # the mail is out (or not) already; a rude goodbye changes nothing
                    pass
        except Exception as problem:
            # `from None`: the server's own words stay out of every log and traceback.
            raise MailError(f"the mail could not be sent ({type(problem).__name__})") from None
