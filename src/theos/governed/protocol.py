"""The side of The Hands in the Phoenix executor protocol, versions 1 and 2.

Phoenix decides, asks the person, and records. This side checks that an order belongs to this
session and was not used before. A message that is not exactly right ends the session.

Version 1 only opens programs. Version 2 can also ask one window to close. Phoenix chooses the
version when it opens the session, and nothing changes it later.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import BinaryIO, NoReturn

PROTOCOL = "phoenix.governed-executor.v1"
CLOSING_PROTOCOL = "phoenix.governed-executor.v2"
MAX_MESSAGE_BYTES = 262_144
MAX_CATALOGUE = 16
MAX_ORDER_LIFETIME_MS = 60_000

# Each version signs with names of its own, so a message of one is never valid in the other.
_DOMAINS = {
    PROTOCOL: (
        b"phoenix.governed-executor.message.v1\0",
        b"phoenix.governed-executor.catalogue.v1\0",
    ),
    CLOSING_PROTOCOL: (
        b"phoenix.governed-executor.message.v2\0",
        b"phoenix.governed-executor.catalogue.v2\0",
    ),
}
_LAUNCH = "launch"
_CLOSE_WINDOW = "close_window"
_ACTIONS = ([_CLOSE_WINDOW], [_LAUNCH], [_CLOSE_WINDOW, _LAUNCH])
_KEY = re.compile(r"[0-9a-f]{64}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_SESSION = re.compile(r"[0-9a-f-]{36}\Z")
_APPLICATION = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
# One absolute path on a local drive. No other stream, device, or relative step.
_LOCAL_PATH = re.compile(r"[A-Za-z]:\\[^\x00-\x1f:*?\"<>|/]*\Z")
_MAX_WINDOW_NUMBER = 2**64 - 1
_MAX_SYSTEM_NUMBER = 2**32 - 1
_MAX_CREATION_TIME = 2**63 - 1


class SessionEndedError(Exception):
    """The other side sent something else. Its content is never repeated."""


class Refusal(StrEnum):
    """Closed list of reasons for having done nothing. The first one is for every order."""

    ORDER_REFUSED = "order_refused"
    # Nothing was created.
    FILE_CHANGED = "file_changed"
    FILE_UNAVAILABLE = "file_unavailable"
    START_FAILED = "start_failed"
    ELEVATED = "elevated"
    # No window was asked to close.
    WINDOW_CHANGED = "window_changed"
    WINDOW_PROTECTED = "window_protected"
    WINDOW_NOT_RESPONDING = "window_not_responding"
    QUESTION_OPEN = "question_open"
    WINDOWS_REFUSED = "windows_refused"


@dataclass(frozen=True, slots=True)
class Application:
    executable: str
    working_directory: str
    actions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WindowTarget:
    """The exact window that the person approved. With any other value it is another one."""

    number: int
    thread: int
    process: int
    creation_time: int
    class_sha256: str
    title_sha256: str


@dataclass(frozen=True, slots=True)
class Order:
    """To open a program, or to ask one window of it to close when there is a window.

    Without an application the order is refused.
    """

    number: int
    expires_at_ms: int
    application: Application | None
    sha256: str = ""
    window: WindowTarget | None = None

    def is_current(self) -> bool:
        return 0 < self.expires_at_ms - time.time() * 1_000 <= MAX_ORDER_LIFETIME_MS


@dataclass(frozen=True, slots=True)
class CreatedProcess:
    number: int
    creation_time: int


class Session:
    """The key, the closed catalogue, and the number of the next order."""

    def __init__(self, data: bytes) -> None:
        message = _object(_decode(data), {"type", "protocol", "session", "key", "catalogue"})
        if message["type"] != "open" or not isinstance(message["protocol"], str):
            raise SessionEndedError
        self.same_protocol = message["protocol"] in _DOMAINS
        self._protocol = message["protocol"] if self.same_protocol else PROTOCOL
        self._signature_domain, catalogue_domain = _DOMAINS[self._protocol]
        self._session = _text(message["session"], _SESSION)
        self._key = bytes.fromhex(_text(message["key"], _KEY))
        self._closes = self._protocol == CLOSING_PROTOCOL
        self._catalogue = _catalogue(message["catalogue"], says_actions=self._closes)
        self._catalogue_sha256 = hashlib.sha256(
            catalogue_domain + _canonical(message["catalogue"])
        ).hexdigest()
        self._next_number = 1

    def ready(self, *, governed: bool) -> bytes:
        return self._signed(
            {
                "type": "ready",
                "protocol": self._protocol,
                "session": self._session,
                "catalogue_sha256": self._catalogue_sha256,
                "governed": governed,
            }
        )

    def receive(self, data: bytes) -> Order | None:
        """Return the next order, or nothing when Phoenix ends the session."""

        envelope = _object(_decode(data), {"message", "signature"})
        message = envelope["message"]
        signature = _text(envelope["signature"], _SHA256)
        if not hmac.compare_digest(signature, self._signature(message)):
            raise SessionEndedError
        if not isinstance(message, dict) or message.get("session") != self._session:
            raise SessionEndedError
        if message.get("type") == "close":
            _object(message, {"type", "session"})
            return None
        return self._order(message)

    def _order(self, message: dict[str, object]) -> Order:
        closes = self._closes and message.get("action") == _CLOSE_WINDOW
        order = _object(
            message,
            {"type", "session", "number", "action", "application", "expires_at_ms"}
            | {"window" if closes else "sha256"},
        )
        number, expires_at_ms = order["number"], order["expires_at_ms"]
        sha256 = "" if closes else _text(order["sha256"], _SHA256)
        window = _window(order["window"]) if closes else None
        if order["type"] != "order" or type(number) is not int or type(expires_at_ms) is not int:
            raise SessionEndedError
        if not isinstance(order["application"], str) or not isinstance(order["action"], str):
            raise SessionEndedError
        application = None
        if number == self._next_number:
            self._next_number += 1
            application = self._catalogue.get(order["application"])
        if application is not None and order["action"] not in application.actions:
            application = None
        return Order(number, expires_at_ms, application, sha256, window)

    def created(self, number: int, process: CreatedProcess) -> bytes:
        identity = {"number": process.number, "creation_time": process.creation_time}
        return self._result(number, "created", process=identity)

    def not_created(self, number: int, reason: Refusal) -> bytes:
        return self._result(number, "not_created", reason=reason.value)

    def requested(self, number: int) -> bytes:
        """Windows accepted the close command. This does not say that the window closed."""

        return self._result(number, "requested")

    def not_requested(self, number: int, reason: Refusal) -> bytes:
        return self._result(number, "not_requested", reason=reason.value)

    def unknown(self, number: int) -> bytes:
        return self._result(number, "unknown")

    def _result(
        self,
        number: int,
        outcome: str,
        *,
        process: dict[str, int] | None = None,
        reason: str | None = None,
    ) -> bytes:
        return self._signed(
            {
                "type": "result",
                "session": self._session,
                "number": number,
                "outcome": outcome,
                "process": process,
                "reason": reason,
            }
        )

    def _signed(self, message: dict[str, object]) -> bytes:
        return _canonical({"message": message, "signature": self._signature(message)})

    def _signature(self, message: object) -> str:
        signed = self._signature_domain + _canonical(message)
        return hmac.new(self._key, signed, "sha256").hexdigest()


def read_message(stream: BinaryIO) -> bytes | None:
    """Return one whole message, or nothing when the other side left between two messages."""

    header = stream.read(4)
    if not header:
        return None
    size = int.from_bytes(header, "big")
    if len(header) != 4 or not 1 <= size <= MAX_MESSAGE_BYTES:
        raise SessionEndedError
    data = stream.read(size)
    if len(data) != size:
        raise SessionEndedError
    return data


def write_message(stream: BinaryIO, data: bytes) -> None:
    stream.write(len(data).to_bytes(4, "big") + data)
    stream.flush()


def _catalogue(value: object, *, says_actions: bool) -> dict[str, Application]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_CATALOGUE:
        raise SessionEndedError
    fields = {"application", "executable", "working_directory"}
    applications: dict[str, Application] = {}
    for item in value:
        entry = _object(item, fields | {"actions"} if says_actions else fields)
        name = _text(entry["application"], _APPLICATION)
        executable = _text(entry["executable"], _LOCAL_PATH)
        actions = entry["actions"] if says_actions else [_LAUNCH]
        if name in applications or not executable.lower().endswith(".exe"):
            raise SessionEndedError
        if actions not in _ACTIONS:
            raise SessionEndedError
        applications[name] = Application(
            executable, _text(entry["working_directory"], _LOCAL_PATH), tuple(actions)
        )
    return applications


def _window(value: object) -> WindowTarget:
    window = _object(
        value,
        {"number", "thread", "process", "creation_time", "class_sha256", "title_sha256"},
    )
    return WindowTarget(
        number=_positive(window["number"], _MAX_WINDOW_NUMBER),
        thread=_positive(window["thread"], _MAX_SYSTEM_NUMBER),
        process=_positive(window["process"], _MAX_SYSTEM_NUMBER),
        creation_time=_positive(window["creation_time"], _MAX_CREATION_TIME),
        class_sha256=_text(window["class_sha256"], _SHA256),
        title_sha256=_text(window["title_sha256"], _SHA256),
    )


def _positive(value: object, largest: int) -> int:
    if type(value) is not int or not 1 <= value <= largest:
        raise SessionEndedError
    return value


def _text(value: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.match(value) is None:
        raise SessionEndedError
    return value


def _object(value: object, fields: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() != fields:
        raise SessionEndedError
    return value


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _decode(data: bytes) -> object:
    try:
        return json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_float=_refuse,
            parse_constant=_refuse,
        )
    except (ValueError, RecursionError):
        raise SessionEndedError from None


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SessionEndedError
    return result


def _refuse(_value: str) -> NoReturn:
    raise SessionEndedError
