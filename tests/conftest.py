from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def governed_mode_setting(tmp_path_factory: pytest.TempPathFactory, monkeypatch) -> Path:
    """Keep every test away from the real setting of the person who runs the tests."""

    path = tmp_path_factory.mktemp("settings") / "governed-mode.txt"
    monkeypatch.setattr("theos.governed.mode.governed_mode_path", lambda: path)
    return path
