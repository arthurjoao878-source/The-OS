"""The side of The Hands in the Phoenix executor protocol, version 1.

Phoenix decides, asks the person, and records. This side checks that an order belongs to this
session and was not used before. A message that is not exactly right ends the session.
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
MAX_MESSAGE_BYTES = 262_144
MAX_CATALOGUE = 16
MAX_ORDER_LIFETIME_MS = 60_000

_SIGNATURE_DOMAIN = b"phoenix.governed-executor.message.v1\0"
_CATALOGUE_DOMAIN = b"phoenix.governed-executor.catalogue.v1\0"
_KEY = re.compile(r"[0-9a-f]{64}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_SESSION = re.compile(r"[0-9a-f-]{36}\Z")
_APPLICATION = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
# One absolute path on a local drive. No other stream, device, or relative step.
_LOCAL_PATH = re.compile(r"[A-Za-z]:\\[^\x00-\x1f:*?\"<>|/]*\Z")


class SessionEndedError(Exception):
    """The other side sent something else. Its content is never repeated."""


class Refusal(StrEnum):
    """Closed list of reasons for having created nothing."""

    ORDER_REFUSED = "order_refused"
    FILE_CHANGED = "file_changed"
    FILE_UNAVAILABLE = "file_unavailable"
    START_FAILED = "start_failed"
    ELEVATED = "elevated"


@dataclass(frozen=True, slots=True)
class Application:
    executable: str
    working_directory: str


@dataclass(frozen=True, slots=True)
class Order:
    number: int
    application: Application
    sha256: str
    expires_at_ms: int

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
        self.same_protocol = message["protocol"] == PROTOCOL
        self._session = _text(message["session"], _SESSION)
        self._key = bytes.fromhex(_text(message["key"], _KEY))
        self._catalogue = _catalogue(message["catalogue"])
        self._catalogue_sha256 = hashlib.sha256(
            _CATALOGUE_DOMAIN + _canonical(message["catalogue"])
        ).hexdigest()
        self._next_number = 1

    def ready(self, *, governed: bool) -> bytes:
        return self._signed(
            {
                "type": "ready",
                "protocol": PROTOCOL,
                "session": self._session,
                "catalogue_sha256": self._catalogue_sha256,
                "governed": governed,
            }
        )

    def receive(self, data: bytes) -> tuple[int, Order | None] | None:
        """Return the next order, its number alone when it is refused, or nothing to close."""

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

    def _order(self, message: object) -> tuple[int, Order | None]:
        order = _object(
            message,
            {"type", "session", "number", "action", "application", "sha256", "expires_at_ms"},
        )
        number, expires_at_ms = order["number"], order["expires_at_ms"]
        sha256 = _text(order["sha256"], _SHA256)
        if order["type"] != "order" or type(number) is not int or type(expires_at_ms) is not int:
            raise SessionEndedError
        if not isinstance(order["application"], str) or not isinstance(order["action"], str):
            raise SessionEndedError
        if number != self._next_number:
            return number, None
        self._next_number += 1
        application = self._catalogue.get(order["application"])
        if order["action"] != "launch" or application is None:
            return number, None
        return number, Order(number, application, sha256, expires_at_ms)

    def created(self, number: int, process: CreatedProcess) -> bytes:
        identity = {"number": process.number, "creation_time": process.creation_time}
        return self._result(number, "created", process=identity)

    def not_created(self, number: int, reason: Refusal) -> bytes:
        return self._result(number, "not_created", reason=reason.value)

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
        return hmac.new(self._key, _SIGNATURE_DOMAIN + _canonical(message), "sha256").hexdigest()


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


def _catalogue(value: object) -> dict[str, Application]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_CATALOGUE:
        raise SessionEndedError
    applications: dict[str, Application] = {}
    for item in value:
        entry = _object(item, {"application", "executable", "working_directory"})
        name = _text(entry["application"], _APPLICATION)
        executable = _text(entry["executable"], _LOCAL_PATH)
        if name in applications or not executable.lower().endswith(".exe"):
            raise SessionEndedError
        applications[name] = Application(
            executable, _text(entry["working_directory"], _LOCAL_PATH)
        )
    return applications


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
