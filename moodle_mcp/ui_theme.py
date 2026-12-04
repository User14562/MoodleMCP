"""UI theme layer: ttkbootstrap with a plain-tkinter fallback.

ttkbootstrap themes the ttk widgets (and tk.Text) with modern Bootstrap-style
themes and ships a light/dark theme pair.  When it is not installed (e.g. a
source checkout without ``pip install -r requirements.txt``) the module falls
back to plain tkinter/ttk widgets and a static light palette, so the app still
runs — just less pretty.

Semantic colors are always taken from the active theme (``style.colors``) as
hex values, because ttkbootstrap 2.x does not resolve color *names* in a
Label's ``foreground`` option.  :class:`Palette` re-reads them whenever the
theme changes.
"""

from __future__ import annotations

import sys
import tkinter as tk
from tkinter import ttk

try:
    import ttkbootstrap as ttkb
    HAS_TTKBOOTSTRAP = True
except ImportError:  # pragma: no cover - depends on the environment
    ttkb = None
    HAS_TTKBOOTSTRAP = False

# Modern 2.0 theme pair (the legacy names like flatly/darkly are deprecated).
LIGHT_THEME = "pydata-light"
DARK_THEME = "pydata-dark"

THEME_PREFS = ("system", "light", "dark")

# Widget classes: ttkbootstrap variants when available, plain tk/ttk otherwise.
if HAS_TTKBOOTSTRAP:
    Button = ttkb.Button
    Label = ttkb.Label
    Frame = ttkb.Frame
    Entry = ttkb.Entry
    Checkbutton = ttkb.Checkbutton
    Combobox = ttkb.Combobox
    LabelFrame = ttkb.LabelFrame
    Separator = ttkb.Separator
    ScrolledText = ttkb.ScrolledText
else:
    Button = tk.Button
    Label = tk.Label
    Frame = tk.Frame
    Entry = tk.Entry
    Checkbutton = tk.Checkbutton
    Combobox = ttk.Combobox
    LabelFrame = ttk.LabelFrame
    Separator = ttk.Separator
    ScrolledText = None  # caller builds tk.Text + scrollbar instead


def pad(value):
    """``padding`` kwarg for ttkbootstrap widgets; empty dict for plain tk."""
    return {"padding": value} if HAS_TTKBOOTSTRAP else {}


def bs(bootstyle: str):
    """``bootstyle`` kwarg for ttkbootstrap widgets; empty dict for plain tk."""
    return {"bootstyle": bootstyle} if HAS_TTKBOOTSTRAP else {}


class CollapsibleCard(Frame):
    """A card whose header row toggles (collapse/expand) the body."""

    def __init__(self, master, text: str = "", **kwargs):
        super().__init__(master, **kwargs)
        self._collapsed = False
        self.header = Frame(self, **pad(0))
        self.header.pack(fill="x")
        self.toggle_btn = Button(
            self.header, text="▾", width=2, command=self.toggle)
        self.toggle_btn.pack(side="left", padx=(0, 6))
        self.title_label = Label(
            self.header, text=text, font=("TkDefaultFont", 10, "bold"))
        self.title_label.pack(side="left")
        self.body = Frame(self, **pad(0))
        self.body.pack(fill="both", expand=True, pady=(6, 0))

    def toggle(self):
        self.set_collapsed(not self._collapsed)

    def set_collapsed(self, collapsed: bool):
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        if collapsed:
            self.body.pack_forget()
            self.toggle_btn.config(text="▸")
        else:
            self.body.pack(fill="both", expand=True, pady=(6, 0),
                           after=self.header)
            self.toggle_btn.config(text="▾")


def detect_system_dark() -> bool:
    """Best-effort detection of the OS dark mode (default: light)."""
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return value == 0
        elif sys.platform == "darwin":
            import subprocess
            out = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                capture_output=True, text=True, timeout=5,
            )
            return out.stdout.strip().lower() == "dark"
    except Exception:
        pass
    return False


def resolve_mode(theme_pref: str) -> str:
    """Map a ``theme`` setting value to ``"light"`` or ``"dark"``."""
    if theme_pref == "dark":
        return "dark"
    if theme_pref == "light":
        return "light"
    return "dark" if detect_system_dark() else "light"


def create_root(theme_pref: str = "system"):
    """Create the main window and apply the theme.

    Returns ``(root, style)`` where ``style`` is the ttkbootstrap ``Style``
    instance, or ``None`` in fallback mode.
    """
    mode = resolve_mode(theme_pref)
    theme = DARK_THEME if mode == "dark" else LIGHT_THEME
    if HAS_TTKBOOTSTRAP:
        root = ttkb.Window(
            title="Moodle MCP Server",
            theme=theme,
            light_theme=LIGHT_THEME,
            dark_theme=DARK_THEME,
            size=(620, 760),
            minsize=(520, 680),
            high_dpi=True,
        )
        return root, root.style
    root = tk.Tk()
    root.title("Moodle MCP Server")
    root.geometry("620x760")
    root.minsize(520, 680)
    return root, None


def _blend(fg_hex: str, bg_hex: str, t: float) -> str:
    """Blend two ``#rrggbb`` colors; ``t=1`` -> fg, ``t=0`` -> bg."""
    f = int(fg_hex.lstrip("#"), 16)
    b = int(bg_hex.lstrip("#"), 16)
    channels = []
    for shift in (16, 8, 0):
        fc = (f >> shift) & 255
        bc = (b >> shift) & 255
        channels.append(round(fc * t + bc * (1 - t)))
    return "#{:02x}{:02x}{:02x}".format(*channels)


class Palette:
    """Semantic color names resolved from the active theme.

    ``accent``/``ok``/``warn``/``err``/``muted``/``fg``/``bg`` are hex strings.
    Call :meth:`refresh` after a theme change (or pass the style's
    ``on_theme_change`` callback) to re-read them.
    """

    _FALLBACK = {
        "accent": "#0366d6",
        "ok": "#1a7f3b",
        "warn": "#b25e09",
        "err": "#c62828",
        "muted": "#666666",
        "fg": "#000000",
        "bg": "#ffffff",
    }

    def __init__(self, style=None):
        self.style = style
        self.refresh()

    def refresh(self, *_args):
        if self.style is not None and HAS_TTKBOOTSTRAP:
            c = self.style.colors
            self.accent = c.primary
            self.ok = c.success
            self.warn = c.warning
            self.err = c.danger
            # "muted" as a gray blended from fg/bg (the theme's `secondary`
            # is a saturated accent color, not suited for hint text)
            self.muted = _blend(c.fg, c.bg, 0.55)
            self.fg = c.fg
            self.bg = c.bg
        else:
            for key, value in self._FALLBACK.items():
                setattr(self, key, value)

    def get(self, kind: str) -> str:
        return getattr(self, kind, self._FALLBACK["muted"])


def apply_theme(style, theme_pref: str) -> str:
    """Apply a ``theme`` setting to a live style; returns the active mode."""
    if style is None:
        return resolve_mode(theme_pref)
    mode = resolve_mode(theme_pref)
    style.theme_mode = mode
    return mode
