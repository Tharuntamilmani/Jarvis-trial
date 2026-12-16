"""Shared pytest fixtures for JARVIS tests."""

from __future__ import annotations

import gc
import logging
import os
import sys
from pathlib import Path

# Default Qt to the offscreen platform plugin during pytest runs on Windows so
# UI tests do not repeatedly flash real desktop windows and tray icons.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from jarvis.config import Settings
from jarvis.monitoring.logging import reset_logging


@pytest.fixture(autouse=True)
def _isolate_jarvis_logger():
    """Prevent setup_logging() in one test from breaking caplog in later tests."""
    yield
    reset_logging()
    logging.getLogger("jarvis").propagate = True


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    """Isolated settings: temp log dir, secrets under tmp."""
    return Settings(
        log_dir=tmp_path / "logs",
        _env_file=None,  # type: ignore[call-arg]
    )


@pytest.fixture(autouse=True)
def _cleanup_qt_widgets():
    """Close and flush top-level Qt widgets after any test that used QApplication."""
    yield
    qt_widgets = sys.modules.get("PySide6.QtWidgets")
    if qt_widgets is None:
        return
    app = qt_widgets.QApplication.instance()
    if app is None:
        return
    for widget in list(app.topLevelWidgets()):
        widget.close()
        widget.deleteLater()
    app.processEvents()
    gc.collect()
    app.processEvents()
