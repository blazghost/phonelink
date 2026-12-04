#!/usr/bin/env python3
"""phonelink toasts -- Phone Link-style popups for phone notifications.

A small resident GTK app. It listens for KDE Connect's notificationPosted /
notificationUpdated / notificationRemoved signals and draws each phone
notification as a toast in the corner of the screen: the app, the sender's
avatar and name, the message, and -- when the phone would let you answer from
its own notification shade -- a reply box right in the toast.

The card is sized and themed like Omarchy's own notifications (width, padding,
corner rounding, the active-border gradient, the countdown bar, Do Not
Disturb), so it belongs on the desktop; the layout is Phone Link's. KDE
Connect's plain popup for the same notification is switched off by
`phonelink toasts on`, so each message pops once. Calls get a toast too -- a
ringing one with Silence and Decline, a missed one with Text back -- and
KDE Connect's own call popups are switched off with the rest. Pairing
requests, pings and low battery keep KDE Connect's normal popups.

gtk4-layer-shell has to be loaded before GTK, so run this through
`phonelink toastd`, which sets LD_PRELOAD.

    phonelink-toastd.py             resident (what the systemd user service runs)
    phonelink-toastd.py --demo      sample toasts, to check the look
    phonelink-toastd.py --show ID   draw one existing phone notification now
"""

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402
from gi.repository import Gtk4LayerShell as LayerShell  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from phonelink import apps, calls, kdeconnect as kde, theme, widgets  # noqa: E402
from phonelink import helper, history  # noqa: E402
from phonelink.helper import HELPER  # noqa: E402

APP_ID = "org.omarchy.phonelink.toasts"
PLUGIN_IFACE = kde.NOTIF_PLUGIN_IFACE
DEVICES = kde.DEVICES + "/"
STATE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
MAX_TOASTS = 3
# The health toast's key, in the same namespace as a notification's object path
# so one dictionary of live toasts covers both.
HEALTH_KEY = "phonelink:health"
HEALTH_EVERY = 60   # seconds between checks while KDE Connect is answering
HEALTH_RETRY = 15   # ... and while it is not, so the toast clears soon after
TELEPHONY_IFACE = "org.kde.kdeconnect.device.telephony"
# KDE Connect says when a call rings and when it is answered, but not when the
# caller gives up; a ringing toast that hears nothing more goes after this.
RING_MAX_S = 60
PHONELINK = str(HERE.parent / "phonelink")
VERTICAL = Gtk.Orientation.VERTICAL
# Omarchy's normal-urgency lifetime; the countdown pauses while you hover or type.
DURATION_MS = int(os.environ.get("PHONELINK_TOAST_MS", "8000"))


# ----------------------------------------------------------------- the look

def run_json(*cmd):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=2).stdout
        return json.loads(out)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}


def read_toml(path):
    try:
        return tomllib.loads(Path(path).read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def active_border(fallback):
    """Hyprland's active border as (css angle, [colours]) -- Omarchy's toasts use it."""
    opt = run_json("hyprctl", "getoption", "general:col.active_border", "-j")
    text = str(opt.get("gradient") or opt.get("custom") or opt.get("str") or "")
    colours = []
    for token in text.split():
        token = token.lower()
        if m := re.fullmatch(r"rgba\(([0-9a-f]{6})[0-9a-f]{2}\)", token):
            colours.append("#" + m.group(1))
        elif m := re.fullmatch(r"(?:0x)?[0-9a-f]{2}([0-9a-f]{6})", token):
            colours.append("#" + m.group(1))  # hyprctl prints AARRGGBB
    angle = next((float(t[:-3]) for t in text.split() if t.endswith("deg")), 0.0)
    # Hyprland's 0deg runs left to right; CSS's 90deg does.
    return round(90 - angle) % 360, colours or [fallback]


def bar_clearance():
    """Height of a top bar, so a top-right toast clears it the way Omarchy's do."""
    for monitor in run_json("hyprctl", "layers", "-j").values():
        for level in monitor.get("levels", {}).values():
            for layer in level:
                if (layer.get("namespace") == "omarchy-bar" and layer.get("y") == 0
                        and layer.get("w", 0) > layer.get("h", 0)):
                    return int(layer["h"])
    return 0


def hex_rgba(hexc, alpha):
    r, g, b = (int(hexc[i:i + 2], 16) for i in (1, 3, 5))
    return f"rgba({r}, {g}, {b}, {alpha})"


def darker(hexc, factor):
    """Roughly Qt.darker(), which Omarchy uses for toast body text."""
    r, g, b = (round(int(hexc[i:i + 2], 16) / factor) for i in (1, 3, 5))
    return f"#{r:02x}{g:02x}{b:02x}"


def text_label(text, css, **kw):
    """A label that fills the width it is given instead of asking for more.

    A wrapping or ellipsizing label reports its unwrapped length as its natural
    width, and a toast window sizes itself to its content, so one long message
    would stretch the card past Omarchy's width. max_width_chars=1 drops the
    request to nothing; hexpand then hands it the card's width to wrap within.
    """
    return widgets.label(text, css, max_width_chars=1, hexpand=True, **kw)


class Look:
    """Omarchy's notification card, measured from the live theme and Hyprland."""

    def __init__(self):
        self.pal = theme.load_palette()
        current = STATE / "omarchy/current/theme"
        notif = read_toml(current / "shell.notifications.toml").get("notifications", {})
        font = {**read_toml(current / "shell.toml").get("font", {}),
                **read_toml(Path.home() / ".config/omarchy/shell.toml").get("font", {})}
        base = font.get("base-size")
        base = base if isinstance(base, (int, float)) and base > 0 else 12

        def space(px):  # Omarchy's Style.space(): pixel tokens scale with the font
            return max(1, round(px * base / 12))

        self.width = space(380)
        self.pad_h, self.pad_v = space(12), space(10)
        self.icon, self.spacing = space(40), space(8)
        self.title_px, self.body_px, self.caption_px = (round(base * k) for k in (1.167, 1.0, 0.833))

        rounding = run_json("hyprctl", "getoption", "decoration:rounding", "-j").get("int")
        self.radius = rounding if isinstance(rounding, int) and rounding >= 0 else 10
        gaps = str(run_json("hyprctl", "getoption", "general:gaps_out", "-j").get("css", "")).split()
        self.margin = round(int(gaps[0]) / 2) if gaps and gaps[0].isdigit() else 7  # Style.gapsOut

        def colour(key, default):
            return notif.get(key) if theme.is_hex(notif.get(key)) else default

        self.bg = colour("background", self.pal["dark_background"])
        self.bg_alpha = float(notif.get("background-alpha", 0.97))
        self.text = colour("text", self.pal["foreground"])
        self.countdown = colour("countdown", self.pal["accent"])
        self.border_w = int(notif.get("border-width", 2))
        border = notif.get("border", "hyprland.active-border")
        if theme.is_hex(border):
            self.border_angle, self.border_colours = 90, [border]
        else:
            self.border_angle, self.border_colours = active_border(self.pal["accent"])

        # Bottom-right by default, where Phone Link puts them -- and clear of
        # Omarchy's own toasts, which stack top-right and would overlap.
        self.top = os.environ.get("PHONELINK_TOAST_POSITION", "bottom-right") == "top-right"
        self.first_offset = (bar_clearance() + self.margin) if self.top else self.margin

    def css(self):
        p = self.pal
        on_accent = theme.ink_on(p, p["accent"])
        stops = self.border_colours * (2 if len(self.border_colours) == 1 else 1)
        inner = max(0, self.radius - self.border_w)
        return f"""
window.phonelink-toast {{ background: transparent; }}
.toast-frame {{ background-image: linear-gradient({self.border_angle}deg, {", ".join(stops)});
                border-radius: {self.radius}px; padding: {self.border_w}px; }}
.toast {{ background-color: {hex_rgba(self.bg, self.bg_alpha)}; border-radius: {inner}px;
          font-family: "Adwaita Sans", sans-serif; }}
.toast .content {{ padding: {self.pad_v}px {self.pad_h}px; }}
.toast .app-glyph {{ font-family: "JetBrainsMono Nerd Font", monospace;
                     font-size: {self.caption_px}px; color: {self.countdown}; }}
.toast .app     {{ font-size: {self.caption_px}px; color: {p['muted']}; }}
.toast .state-glyph {{ font-family: "JetBrainsMono Nerd Font", monospace;
                       font-size: {round(self.icon * 0.66)}px; color: {p['orange']}; }}
.toast .name    {{ font-size: {self.title_px}px; font-weight: 700; color: {self.text}; }}
.toast .message {{ font-size: {self.body_px}px; color: {darker(self.text, 1.15)}; }}
.toast .close   {{ min-width: 24px; min-height: 24px; padding: 0; border-radius: 999px;
                   background: transparent; color: {p['muted']}; }}
.toast .close:hover {{ background: alpha({self.text}, 0.08); color: {self.text}; }}
.toast .content button.flat {{ font-size: {self.caption_px}px; font-weight: 600; color: {p['accent']};
                               min-height: 24px; padding: 0 8px; border-radius: 999px; }}
.toast entry {{ border-radius: 999px; min-height: 34px; padding: 0 14px; font-size: {self.body_px}px;
                background: {p['lighter_background']}; color: {self.text};
                box-shadow: none; outline: none; }}
.toast entry:focus-within {{ box-shadow: inset 0 0 0 1px alpha({p['accent']}, 0.65); }}
.toast .send {{ border-radius: 999px; min-width: 34px; min-height: 34px; padding: 0;
                background: {p['accent']}; color: {on_accent}; }}
.toast .send:disabled {{ background: {p['lighter_background']}; color: {p['muted']}; }}
.toast .sent  {{ font-size: {self.body_px}px; font-weight: 600; color: {p['accent']}; }}
.toast .error {{ font-size: {self.caption_px}px; color: {p['red']}; }}
.toast progressbar trough   {{ min-height: 2px; background: transparent; border: none; box-shadow: none; }}
.toast progressbar progress {{ min-height: 2px; background: {self.countdown}; border: none; border-radius: 0; }}
"""


# -------------------------------------------------------------- notifications

# One reader for a notification, shared with the helper and the reply window:
# when the phone starts carrying a new field, it is added in one place.
read_note = kde.read_note


def find_note(nid):
    for device in kde.children(kde.DEVICES):
        if note := read_note(f"{DEVICES}{device}/notifications/{nid}"):
            return note
    return None


def dnd_on():
    """Omarchy's Do Not Disturb: ask the shell, fall back to its state file."""
    try:
        out = subprocess.run(["omarchy-shell", "notifications", "isDnd"],
                             capture_output=True, text=True, timeout=1).stdout.strip()
        if out in ("on", "off"):
            return out == "on"
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        return bool(json.loads((STATE / "omarchy/notifications.json").read_text()).get("dnd"))
    except (OSError, ValueError):
        return False


# Fictional on purpose: this ships in a public repository.
DEMO_THREAD = ("<b>Amos Burton</b><br/>Reactor's back online<br/>"
               "<b>Alex Kamal</b><br/>Burn in five. Everyone strapped in?<br/>"
               "<b>Naomi Nagata</b><br/>Still seeing a fault on the rail, checking every range")


def health_note(state, on_restart):
    """The card that says KDE Connect is not answering, and offers the fix."""
    gone = state == kde.GONE
    return {
        "path": HEALTH_KEY,
        "app": "phonelink",
        "package": "",
        "title": "KDE Connect isn't running" if gone else "KDE Connect isn't answering",
        "text": ("Phone notifications, replies and Messages stay quiet until it starts."
                 if gone else
                 "It is still on the bus but not responding. Toasts, replies and "
                 "Messages stay quiet until it is restarted."),
        "ticker": "",
        "thread": [],
        "icon": "",
        "repliable": False,
        "silent": False,
        "sticky": True,
        "glyph": "\U000f0026",  # Material Design "alert", as in Omarchy's own shell
        "action": ("Start KDE Connect" if gone else "Restart KDE Connect", on_restart),
    }


def demo_notes():
    def note(i, app, package, title, text, repliable):
        return {"path": f"demo:{i}", "app": app, "package": package, "title": title,
                "text": text, "ticker": "", "thread": kde.parse_thread(text), "icon": "",
                "repliable": repliable, "silent": False}
    return [note(1, "Signal", "org.thoughtcrime.securesms", "Rocinante crew", DEMO_THREAD, True),
            note(2, "Instagram", "com.instagram.android", "bobbie.draper", "liked your reel", False),
            note(3, "Messenger", "com.facebook.orca", "Chrisjen Avasarala",
                 "Call me when you land. We need to talk.", True),
            # The health card, so its look can be checked without hanging the
            # daemon. Its button does nothing here.
            health_note(kde.HUNG, lambda toast: None),
            dict(calls.call_note("demo", "ringing", "+15550100", "Camina Drummer"),
                 path="demo:call")]


# ---------------------------------------------------------------------- toast

class Toast:

    def __init__(self, daemon, note):
        self.daemon, self.note, self.key = daemon, note, note["path"]
        self.remaining, self.hovered, self.busy, self.closed = 1.0, False, False, False
        # A sticky toast stays until what it reports is over -- a phone
        # notification is news, a broken KDE Connect is a state.
        self.sticky = bool(note.get("sticky"))
        self.entry = self.send_btn = self.error = None
        look = daemon.look

        self.win = win = Gtk.Window(application=daemon.app, decorated=False, resizable=False)
        win.add_css_class("phonelink-toast")
        LayerShell.init_for_window(win)
        LayerShell.set_namespace(win, "phonelink-toast")
        LayerShell.set_layer(win, LayerShell.Layer.OVERLAY)
        self.edge = LayerShell.Edge.TOP if look.top else LayerShell.Edge.BOTTOM
        LayerShell.set_anchor(win, self.edge, True)
        LayerShell.set_anchor(win, LayerShell.Edge.RIGHT, True)
        LayerShell.set_margin(win, LayerShell.Edge.RIGHT, look.margin)
        # Never take the keyboard on arrival -- a toast must not swallow what
        # you are typing elsewhere. Hyprland focuses an ON_DEMAND overlay the
        # moment it maps, so start at NONE and only offer the keyboard while
        # the pointer is over the toast (see on_hover), for the reply box.
        LayerShell.set_keyboard_mode(win, LayerShell.KeyboardMode.NONE)

        self.content = Gtk.Box(orientation=VERTICAL, spacing=look.pad_v // 2)
        self.content.add_css_class("content")
        self.bar = Gtk.ProgressBar(fraction=1.0)
        # Exactly Omarchy's card width: every label in it asks for no width of
        # its own (see text_label), so width_request is what sizes the window.
        # Clipped to its rounding so the countdown bar can't paint the corners.
        card = Gtk.Box(orientation=VERTICAL, width_request=look.width,
                       overflow=Gtk.Overflow.HIDDEN)
        card.add_css_class("toast")
        card.append(self.content)
        card.append(self.bar)
        self.frame = Gtk.Box()
        self.frame.add_css_class("toast-frame")
        self.frame.append(card)
        win.set_child(self.frame)

        hover = Gtk.EventControllerMotion()
        hover.connect("enter", lambda *_: self.on_hover(True))
        hover.connect("leave", lambda *_: self.on_hover(False))
        self.frame.add_controller(hover)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed",
                     lambda _c, kv, *_: kv == Gdk.KEY_Escape and (self.close(True) or True))
        win.add_controller(keys)

        self.build()
        GLib.timeout_add(50, self.tick)

    # -- content

    def preview(self):
        thread = self.note.get("thread") or []
        if thread:
            last = thread[-1]
            who = (last.get("sender") or "").split()
            return f"{who[0]}: {last['body']}" if who else last["body"]
        return kde.plain(self.note.get("text") or self.note.get("ticker"))

    def build(self):
        typed = self.entry.get_text() if self.entry else ""
        had_focus = bool(self.entry and self.entry.has_focus())
        widgets.clear(self.content)
        note, look = self.note, self.daemon.look

        header = Gtk.Box(spacing=6)
        header.append(widgets.label("󰄜", "app-glyph"))
        header.append(text_label(note["app"] or "Phone", "app", ellipsize=Pango.EllipsizeMode.END))
        if note.get("package"):
            # Photos, videos and the rest of the thread never travel in a
            # notification; this opens the app that has them.
            opener = Gtk.Button(label=apps.open_label(note["package"], note["app"]),
                                focus_on_click=False, valign=Gtk.Align.CENTER)
            opener.add_css_class("flat")
            opener.connect("clicked", lambda *_: (apps.open_in_app(note["package"], note["app"]), self.close()))
            header.append(opener)
        actions = list(note.get("actions") or ())
        if note.get("action"):
            actions.insert(0, note["action"])
        for label, on_click in actions:
            button = Gtk.Button(label=label, focus_on_click=False, valign=Gtk.Align.CENTER,
                                sensitive=not note.get("working"))
            button.add_css_class("flat")
            button.connect("clicked", lambda _b, f=on_click: f(self))
            header.append(button)
        close = Gtk.Button(icon_name="window-close-symbolic", focus_on_click=False,
                           tooltip_text="Dismiss", valign=Gtk.Align.CENTER)
        close.add_css_class("close")
        close.connect("clicked", lambda *_: self.close(True))
        header.append(close)
        self.content.append(header)

        main = Gtk.Box(spacing=look.pad_h)
        if glyph := note.get("glyph"):
            # This card is about phonelink, not a person: initials taken off a
            # sentence ("KA" for "KDE Connect isn't answering") read as nonsense.
            av = Gtk.Label(label=glyph, width_request=look.icon, height_request=look.icon)
            av.add_css_class("state-glyph")
        else:
            av = widgets.avatar(note["title"] or note["app"], look.icon, note.get("icon"))
        av.set_valign(Gtk.Align.START)
        main.append(av)
        text = Gtk.Box(orientation=VERTICAL, spacing=2, hexpand=True)
        text.append(text_label(note["title"] or note["app"] or "Phone", "name",
                               ellipsize=Pango.EllipsizeMode.END))
        if message := self.preview():
            text.append(text_label(message, "message", wrap=True,
                                   wrap_mode=Pango.WrapMode.WORD_CHAR,
                                   lines=3, ellipsize=Pango.EllipsizeMode.END))
        main.append(text)
        self.content.append(main)

        # Left-click the toast for the full conversation; right-click dismisses,
        # as on Omarchy's own toasts. Only the header and message react, so the
        # reply box and buttons keep their own clicks.
        for area in (header, main):
            click = Gtk.GestureClick(button=0)
            click.connect("released", self.on_click)
            area.add_controller(click)

        if note.get("repliable"):
            self.entry = Gtk.Entry(hexpand=True, placeholder_text="Reply", text=typed)
            self.entry.connect("activate", self.send)
            self.entry.connect("changed", lambda *_: self.sync_send())
            self.send_btn = Gtk.Button(icon_name=widgets.send_icon(), valign=Gtk.Align.CENTER,
                                       tooltip_text="Send", focus_on_click=False)
            self.send_btn.add_css_class("send")
            self.send_btn.connect("clicked", self.send)
            row = Gtk.Box(spacing=8, margin_start=look.icon + look.pad_h, margin_top=4)
            row.append(self.entry)
            row.append(self.send_btn)
            self.content.append(row)
            self.error = text_label("", "error", margin_start=look.icon + look.pad_h,
                                    visible=False, wrap=True)
            self.content.append(self.error)
            self.sync_send()
            if had_focus:
                self.entry.grab_focus_without_selecting()
        else:
            self.entry = self.send_btn = self.error = None

    def on_hover(self, inside):
        self.hovered = inside
        # Leaving mid-reply keeps the keyboard; leaving anything else hands it back.
        keep = inside or bool(self.entry and self.entry.has_focus())
        LayerShell.set_keyboard_mode(self.win, LayerShell.KeyboardMode.ON_DEMAND if keep
                                     else LayerShell.KeyboardMode.NONE)

    def update(self, note):
        self.note = note
        self.sticky = bool(note.get("sticky"))
        self.remaining = 1.0  # new text deserves a full look, as Omarchy does
        self.build()
        self.daemon.restack()

    def height(self):
        look = self.daemon.look
        return self.frame.measure(VERTICAL, look.width + 2 * look.border_w)[1]

    # -- lifetime

    def paused(self):
        typing = bool(self.entry and (self.entry.has_focus() or self.entry.get_text().strip()))
        return self.hovered or self.busy or typing

    def tick(self):
        if self.closed:
            return False
        if self.sticky:
            self.bar.set_fraction(1.0)
            return True
        if not self.paused():
            self.remaining -= 50 / DURATION_MS
            if self.remaining <= 0:
                self.close()
                return False
        self.bar.set_fraction(max(0.0, self.remaining))
        return True

    def on_click(self, gesture, _n, _x, _y):
        button = gesture.get_current_button()
        if button == Gdk.BUTTON_PRIMARY and self.note.get("repliable"):
            # The full conversation. A notification you can't answer has
            # nothing to open -- the phone's own app can't be launched from
            # here -- so for those a left-click just dismisses, like a right.
            self.daemon.open_full(self.note)
        if button in (Gdk.BUTTON_PRIMARY, Gdk.BUTTON_SECONDARY):
            self.close(True)

    def close(self, clear_on_phone=False):
        """Take the toast away. `clear_on_phone` when you dealt with it here.

        A toast that simply ran out of time leaves the phone alone -- you may
        never have looked at it. Answering it, or waving it away, is you
        having dealt with it, and then the phone should not still be holding
        it for you. PHONELINK_KEEP_ON_PHONE=1 turns that off.
        """
        if self.closed:
            return
        self.closed = True
        if (clear_on_phone and not helper.keep_on_phone() and not self.note.get("sticky")
                and self.key.startswith("/")):  # a phone notification, not a call or a card
            helper.dismiss(self.note["path"])
        self.win.destroy()
        self.daemon.forget(self)

    # -- replying

    def sync_send(self):
        if self.send_btn:
            self.send_btn.set_sensitive(not self.busy and bool(self.entry.get_text().strip()))

    def send(self, *_):
        text = self.entry.get_text().strip()
        if not text or self.busy:
            return
        self.busy = True
        self.entry.set_editable(False)  # read-only, not insensitive: keeps focus
        self.sync_send()
        self.error.set_visible(False)
        self.daemon.send_reply(self.note, text, self.on_sent)

    def on_sent(self, ok, err):
        if self.closed:
            return
        if not ok:
            self.busy = False
            self.entry.set_editable(True)
            self.sync_send()
            self.error.set_label(kde.friendly_error(err))
            self.error.set_visible(True)
            self.entry.grab_focus_without_selecting()
            self.daemon.restack()
            return
        row = self.entry.get_parent()
        self.content.remove(row)
        self.content.remove(self.error)
        self.entry = self.send_btn = self.error = None
        self.content.append(widgets.label("✓ Sent", "sent", margin_start=self.daemon.look.icon
                                     + self.daemon.look.pad_h))
        self.daemon.restack()
        GLib.timeout_add(1200, lambda: self.close(True) or False)


# --------------------------------------------------------------------- daemon

class Daemon:

    def __init__(self, app, mode):
        self.app, self.mode, self.toasts = app, mode, []  # newest first
        self.health_dismissed = False
        self.look = Look()
        Adw.StyleManager.get_default().set_color_scheme(
            Adw.ColorScheme.FORCE_LIGHT if self.look.pal.get("mode") == "light"
            else Adw.ColorScheme.FORCE_DARK)
        css = Gtk.CssProvider()
        css.load_from_string(theme.build_css(self.look.pal) + self.look.css())
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def start(self, arg):
        self.app.hold()
        if self.mode == "resident":
            # Only kdeconnectd's own signals. Everything they carry is read back
            # from kdeconnectd anyway, so another program on the session bus could
            # at most re-show a real notification -- but it could do that at will,
            # and nothing else on the bus has business driving these toasts.
            # PHONELINK_TOAST_ANY_SENDER=1 lifts the check, for tests that emit
            # the signals themselves rather than waiting for a message to arrive.
            loose = os.environ.get("PHONELINK_TOAST_ANY_SENDER", "") not in ("", "0")
            sender = None if loose else kde.SERVICE
            kde.BUS.signal_subscribe(sender, PLUGIN_IFACE, None, None, None,
                                    Gio.DBusSignalFlags.NONE, self.on_signal)
            # Updates need a hook of their own. KDE Connect re-shows an existing
            # notification's popup on every non-silent update -- a second
            # message in the same chat -- but announces it on no plugin signal:
            # notificationUpdated is declared and never emitted. The object's
            # own `ready` fires on each (re)show, so that is the one to follow.
            kde.BUS.signal_subscribe(sender, kde.NOTIF_IFACE, "ready", None, None,
                                    Gio.DBusSignalFlags.NONE, self.on_ready)
            kde.BUS.signal_subscribe(sender, TELEPHONY_IFACE, "callReceived", None, None,
                                    Gio.DBusSignalFlags.NONE, self.on_call)
            print("phonelink toasts: listening for phone notifications", flush=True)
            # kdeconnectd has hung outright: on the bus, answering nothing, with
            # toasts, replies and Messages all quiet and no sign why. Watch for
            # it and say so, with the one button that fixes it.
            GLib.timeout_add_seconds(5, self.check_health)
        elif self.mode == "demo":
            for i, note in enumerate(demo_notes()):
                note = self.wire(note) if "buttons" in note else note
                GLib.timeout_add(350 * i + 1, lambda n=note: self.show(n) or False)
        else:
            note = find_note(arg)
            if not note:
                print(f"no phone notification with id {arg!r}", file=sys.stderr)
                self.app.release()
                return
            self.show(note)

    # -- is KDE Connect still there?

    def check_health(self):
        kde.health(self.on_health)
        return False  # each answer schedules the next check itself

    def on_health(self, state):
        if state == kde.OK:
            self.health_dismissed = False
            if toast := self.find(HEALTH_KEY):
                toast.close()
        elif not self.health_dismissed:
            self.show(health_note(state, self.restart_kde))
        GLib.timeout_add_seconds(HEALTH_EVERY if state == kde.OK else HEALTH_RETRY,
                                 self.check_health)
        return False

    def restart_kde(self, toast):
        """`phonelink kde restart`, with the toast reporting as it goes."""
        note = dict(toast.note, title="Restarting KDE Connect", working=True,
                    text="The phone reconnects by itself.")
        toast.update(note)
        try:
            proc = Gio.Subprocess.new([str(HERE.parent / "phonelink"), "kde", "restart"],
                                      Gio.SubprocessFlags.STDOUT_SILENCE
                                      | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as exc:
            toast.update(dict(note, title="Could not restart KDE Connect",
                              text=exc.message, working=False))
            return

        def finished(p, result):
            try:
                _, _, err = p.communicate_utf8_finish(result)
            except GLib.Error as exc:
                err, ok = exc.message, False
            else:
                ok = p.get_successful()
            if not ok:
                toast.update(dict(note, title="Could not restart KDE Connect",
                                  text=(err or "").strip() or "See `phonelink kde restart`.",
                                  working=False))
                return
            # It takes a moment to come back up, and the toast closes itself
            # when the next check finds it answering.
            toast.update(dict(note, title="Restarting KDE Connect",
                              text="Waiting for it to come back...", working=True))
            GLib.timeout_add_seconds(4, self.check_health)
        proc.communicate_utf8_async(None, None, finished)

    def find(self, key):
        return next((t for t in self.toasts if t.key == key), None)

    def on_signal(self, _conn, _sender, path, _iface, member, params):
        if not (path.startswith(DEVICES) and path.endswith("/notifications")):
            return
        if member == "allNotificationsRemoved":
            for toast in list(self.toasts):
                if toast.key.startswith(path + "/"):
                    toast.close()
            return
        if member not in ("notificationPosted", "notificationUpdated", "notificationRemoved"):
            return
        objpath = f"{path}/{params.unpack()[0]}"
        if member == "notificationRemoved":
            for toast in list(self.toasts):
                if toast.key == objpath:
                    toast.close()  # read or dismissed on the phone: gone here too
            return
        self.refresh(objpath)

    def on_call(self, _conn, _sender, path, _iface, _member, params):
        if not (path.startswith(DEVICES) and path.endswith("/telephony")):
            return
        event, number, name = params.unpack()
        device = path.split("/")[-2]
        note = calls.call_note(device, event, number, name)
        if note is None:
            if toast := self.find(f"call:{device}"):
                toast.close()  # picked up, here or on the phone
            return
        if dnd_on():
            return
        self.show(self.wire(note))
        if note["sticky"]:
            GLib.timeout_add_seconds(RING_MAX_S, lambda: self.stop_ringing(note["path"]))

    def stop_ringing(self, key):
        if (toast := self.find(key)) and toast.note.get("sticky"):
            toast.close()
        return False

    def wire(self, note):
        """A call note's buttons, as callbacks that run phonelink."""
        def runner(args):
            return lambda toast: self.run_phonelink(toast, args)
        return dict(note, actions=[(label, runner(args)) for label, args in note["buttons"]])

    def run_phonelink(self, toast, args):
        """`phonelink <args>` without waiting; the toast closes, or says why not."""
        if self.mode == "demo":
            toast.close()
            return
        try:
            proc = Gio.Subprocess.new([PHONELINK, *args], Gio.SubprocessFlags.STDOUT_SILENCE
                                      | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as exc:
            toast.update(dict(toast.note, text=exc.message))
            return

        def finished(p, result):
            try:
                _, _, err = p.communicate_utf8_finish(result)
            except GLib.Error as exc:
                err = exc.message
            if p.get_successful():
                toast.close()
                return
            lines = [ln for ln in (err or "").splitlines() if ln.startswith("error:")]
            toast.update(dict(toast.note, text=(lines or ["That didn't work"])[0]
                              .removeprefix("error: ")))
        proc.communicate_utf8_async(None, None, finished)

    def on_ready(self, _conn, _sender, path, _iface, _member, _params):
        if path.startswith(DEVICES) and "/notifications/" in path:
            self.refresh(path)

    def refresh(self, objpath):
        """Pop, or update in place, exactly when KDE Connect would have popped.

        A brand-new notification can arrive as both notificationPosted and a
        `ready`; the second finds its toast already up and just refreshes it.
        """
        note = read_note(objpath)
        if not note:
            return
        try:
            history.record(note)  # Do Not Disturb included: that is when it is wanted
        except OSError as exc:
            print(f"phonelink toasts: could not keep history: {exc}", file=sys.stderr, flush=True)
        if shown := next((t for t in self.toasts if t.key == objpath), None):
            shown.update(note)
        elif not note["silent"] and not dnd_on():
            # KDE Connect never pops a silent notification either; honouring the
            # flag keeps a reconnect from replaying the whole shade as toasts.
            self.show(note)

    def show(self, note):
        if shown := next((t for t in self.toasts if t.key == note["path"]), None):
            shown.update(note)
            return
        while len(self.toasts) >= MAX_TOASTS:
            self.toasts[-1].close()
        toast = Toast(self, note)
        self.toasts.insert(0, toast)
        self.restack()
        toast.win.present()

    def restack(self):
        offset = self.look.first_offset
        for toast in self.toasts:  # newest nearest the corner
            LayerShell.set_margin(toast.win, toast.edge, offset)
            offset += toast.height() + self.look.spacing

    def forget(self, toast):
        if toast.key == HEALTH_KEY and not toast.note.get("working"):
            # Dismissed on purpose: say no more until it is answering again.
            self.health_dismissed = True
        if toast in self.toasts:
            self.toasts.remove(toast)
        self.restack()
        if self.mode != "resident" and not self.toasts:
            self.app.release()

    def send_reply(self, note, text, done):
        if self.mode == "demo":
            GLib.timeout_add(400, lambda: done("FAIL" not in text,
                                               "reply failed: No such object path") or False)
            return
        try:
            proc = Gio.Subprocess.new([HELPER, "send", note["path"], text],
                                      Gio.SubprocessFlags.STDOUT_SILENCE
                                      | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as exc:
            done(False, exc.message)
            return

        def finished(p, result):
            try:
                _, _, err = p.communicate_utf8_finish(result)
            except GLib.Error as exc:
                done(False, exc.message)
                return
            done(p.get_successful(), err)
        proc.communicate_utf8_async(None, None, finished)

    def open_full(self, note):
        """The full reply window, opened on this conversation."""
        if self.mode == "demo":
            return
        env = dict(os.environ, PHONELINK_FOCUS=note["path"])
        subprocess.Popen([str(HERE.parent / "phonelink"), "reply", "--gui"], env=env,
                         start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main(argv):
    mode, arg = "resident", None
    if argv[1:2] == ["--demo"]:
        mode = "demo"
    elif argv[1:2] == ["--show"] and len(argv) > 2:
        mode, arg = "show", argv[2]
    elif len(argv) > 1:
        sys.exit("usage: phonelink-toastd.py [--demo | --show ID]")
    if not LayerShell.is_supported():
        sys.exit("gtk4-layer-shell is not active: run through `phonelink toastd`, which "
                 "preloads it, on a compositor with wlr-layer-shell (Hyprland has it)")
    # Loaded now; keep it out of everything the toasts launch (Signal crashed on it).
    preload = apps.without_layer_shell(os.environ.get("LD_PRELOAD"))
    if preload:
        os.environ["LD_PRELOAD"] = preload
    else:
        os.environ.pop("LD_PRELOAD", None)

    # The resident daemon is single-instance; a preview or --show must still run
    # alongside it, so those opt out of uniqueness.
    flags = (Gio.ApplicationFlags.DEFAULT_FLAGS if mode == "resident"
             else Gio.ApplicationFlags.NON_UNIQUE)
    app = Adw.Application(application_id=APP_ID, flags=flags)
    state = {}

    def activate(application):
        if "daemon" in state:
            return  # a second start of the resident daemon: already listening
        state["daemon"] = Daemon(application, mode)
        state["daemon"].start(arg)

    app.connect("activate", activate)
    return app.run([argv[0]])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
