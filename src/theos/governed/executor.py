"""One session with Phoenix: shake hands, carry out one signed order at a time, and leave.

It has no policy, no approval, and no list of its own. It can only refuse an order or do it once.
"""

from __future__ import annotations

import sys
from typing import BinaryIO

from theos.governed.launch import LaunchRefusedError, LaunchUnknownError, launch_program
from theos.governed.mode import governed_mode, governed_mode_path
from theos.governed.protocol import (
    Order,
    Refusal,
    Session,
    SessionEndedError,
    read_message,
    write_message,
)

_INVALID_SESSION = 2


def main() -> int:
    try:
        return run(sys.stdin.buffer, sys.stdout.buffer)
    except (SessionEndedError, OSError):
        return _INVALID_SESSION


def run(source: BinaryIO, target: BinaryIO) -> int:
    governed_mode_path()  # Without a known place, "off" could be another user's answer.
    opening = read_message(source)
    if opening is None:
        return 0
    session = Session(opening)
    write_message(target, session.ready(governed=governed_mode().is_on))
    if not session.same_protocol:
        return _INVALID_SESSION
    while (data := read_message(source)) is not None:
        received = session.receive(data)
        if received is None:
            return 0
        write_message(target, _carry_out(session, *received))
    return 0


def _carry_out(session: Session, number: int, order: Order | None) -> bytes:
    if order is None:
        return session.not_created(number, Refusal.ORDER_REFUSED)
    try:
        process = launch_program(
            order.application.executable,
            order.application.working_directory,
            order.sha256,
            # Asked at the last moment, because checking a large file takes time.
            still_ordered=lambda: order.is_current() and governed_mode().is_on,
        )
    except LaunchRefusedError as refusal:
        return session.not_created(number, refusal.reason)
    except LaunchUnknownError:
        return session.unknown(number)
    return session.created(number, process)
