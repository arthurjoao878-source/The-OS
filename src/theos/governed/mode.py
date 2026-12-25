"""The setting that leaves every effect of The Hands to Phoenix.

It is off until a person turns it on in the window. An absent setting means off. A setting that
exists but cannot be read means on. It is a door of the product, not a sandbox: the same Windows
user can still change this file by hand.
"""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path

# The same code as the denial-only boundary in ``phoenix_boundary``, which stays out of the runtime.
GOVERNED_REFUSAL_CODE = "PHOENIX_AUTHORITY_NOT_CONNECTED"
GOVERNED_REFUSAL_MESSAGE = (
    "Modo governado ligado: The Hands só age por ordem do Phoenix. Esta ação não foi feita."
)

_ON = b"on"
_OFF = b"off"
_MAX_SETTING_BYTES = 16


class GovernedMode(StrEnum):
    OFF = "off"
    ON = "on"
    UNREADABLE = "unreadable"

    @property
    def is_on(self) -> bool:
        return self is not GovernedMode.OFF


_STATES = {_ON: GovernedMode.ON, _OFF: GovernedMode.OFF}


def governed_mode_path() -> Path:
    """Return the one place of the setting, or fail when Windows does not say where it is."""

    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if not Path(local_app_data).is_absolute():
        raise OSError("the settings folder of this user is unknown")
    return Path(local_app_data) / "TheOS" / "settings" / "governed-mode.txt"


def governed_mode() -> GovernedMode:
    """Read the setting now. Nothing is remembered, so an open window obeys a change."""

    try:
        path = governed_mode_path()
        try:
            path.lstat()
        except FileNotFoundError:
            return GovernedMode.OFF
        with path.open("rb") as stream:
            content = stream.read(_MAX_SETTING_BYTES + 1)
    except OSError:
        return GovernedMode.UNREADABLE
    if len(content) > _MAX_SETTING_BYTES:
        return GovernedMode.UNREADABLE
    return _STATES.get(content.strip(), GovernedMode.UNREADABLE)


def set_governed_mode(enabled: bool) -> None:
    """Write the setting whole or not at all. Only the window may call this, for a person."""

    path = governed_mode_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f"{path.name}.{os.getpid()}.new")
    try:
        draft.write_bytes((_ON if enabled else _OFF) + b"\n")
        os.replace(draft, path)
    finally:
        draft.unlink(missing_ok=True)
