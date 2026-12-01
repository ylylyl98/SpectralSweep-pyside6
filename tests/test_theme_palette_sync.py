"""quick_style.py palette and Theme.qml hand-duplicate colours; keep them equal."""
import os
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

from ui.quick_style import apply_quick_style

THEME = os.path.join(os.path.dirname(__file__), "..", "ui", "qml", "Theme.qml")
# QPalette role -> Theme.qml token it mirrors (ColorGroup.Active unless noted).
PAIRS = {"Window": "canvas", "Base": "surface", "AlternateBase": "surfaceSecondary",
         "Text": "text", "WindowText": "text", "ButtonText": "text", "Button": "buttonSurface",
         "Shadow": "buttonBorder", "BrightText": "danger", "Mid": "inputBorder",
         "Midlight": "divider", "Light": "buttonHover", "Dark": "border",
         "Highlight": "accent", "HighlightedText": "accentForeground", "Link": "accent",
         "PlaceholderText": "textSecondary", "ToolTipBase": "surface", "ToolTipText": "text"}


@pytest.mark.parametrize("dark", [False, True])
def test_quick_palette_matches_theme_qml(dark):
    source = open(THEME, encoding="utf-8").read()
    tokens = {m[0]: (m[1], m[2]) for m in re.findall(
        r'property color (\w+): dark \? "(#\w+)" : "(#\w+)"', source)}
    app = QApplication.instance() or QApplication([])
    saved = app.palette(), app.styleSheet(), app.font()
    try:
        apply_quick_style(app, "dark" if dark else "light")
        palette = app.palette()
        got = {role: getattr(QPalette.ColorRole, role) for role in PAIRS}
        side = 0 if dark else 1
        mismatches = [f"{role}={palette.color(got[role]).name()} vs Theme.{token}={tokens[token][side]}"
                      for role, token in PAIRS.items()
                      if palette.color(got[role]).name() != tokens[token][side]]
        disabled = palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text).name()
        if disabled != tokens["textDisabled"][side]:
            mismatches.append(f"Disabled Text={disabled} vs Theme.textDisabled")
        from ui.quick_style import TONES
        mismatches += [f"TONES[{name}]={pair} vs Theme.{name}={tokens[name]}"
                       for name, pair in TONES.items() if tuple(pair) != tokens[name]]
        assert not mismatches, mismatches
        assert "@tone-" not in app.styleSheet()  # every placeholder was filled in
    finally:
        app.setPalette(saved[0])
        app.setStyleSheet(saved[1])
        app.setFont(saved[2])
