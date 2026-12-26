"""One session with Phoenix: shake hands, carry out one signed order at a time, and leave.

It has no policy, no approval, and no list of its own. It can only refuse an order or do it once.
"""

from __future__ import annotations

import sys
from typing import BinaryIO

from theos.governed.close import close_window
from theos.governed.launch import LaunchRefusedError, LaunchUnknownError, launch_program
from theos.governed.mode import governed_mode, governed_mode_path
from theos.governed.protocol import (
    Order,
    Refusal,
    Session,
    SessionEndedError,
    WindowTarget,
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
        order = session.receive(data)
        if order is None:
            return 0
        if order.window is None:
            answer = _launch(session, order)
        else:
            answer = _close(session, order, order.window)
        write_message(target, answer)
    return 0


def _still_ordered(order: Order) -> bool:
    """Both actions ask this at the last moment, because what they check first takes time."""

    return order.is_current() and governed_mode().is_on


def _launch(session: Session, order: Order) -> bytes:
    if order.application is None:
        return session.not_created(order.number, Refusal.ORDER_REFUSED)
    try:
        process = launch_program(
            order.application.executable,
            order.application.working_directory,
            order.sha256,
            still_ordered=lambda: _still_ordered(order),
        )
    except LaunchRefusedError as refusal:
        return session.not_created(order.number, refusal.reason)
    except LaunchUnknownError:
        return session.unknown(order.number)
    return session.created(order.number, process)


def _close(session: Session, order: Order, window: WindowTarget) -> bytes:
    if order.application is None:
        return session.not_requested(order.number, Refusal.ORDER_REFUSED)
    refusal = close_window(
        order.application.executable, window, still_ordered=lambda: _still_ordered(order)
    )
    if refusal is not None:
        return session.not_requested(order.number, refusal)
    return session.requested(order.number)
