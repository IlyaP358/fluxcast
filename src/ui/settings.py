"""Tray settings window: edits ~/.config/fluxcast/config without a terminal.

A native GTK 3 window: rounded, system-themed widgets that follow the desktop
dark/light preference. Values are checked with the validators from tray_config,
so the window cannot write anything load_profile() would refuse.

The window runs in its own process (see show_settings) so it never shares a GLib
main loop with the tray's pystray icon, which owns the main thread.
"""

import configparser
import io
import os
import subprocess
import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from i18n import _l
from ui.tray_config import _MODE_OPTIONS, get_config_path


def _is_dark() -> bool:
    """Best guess at the desktop's dark/light preference."""
    # 1. Explicit GTK preference (gtk-3.0 / gtk-4.0 settings.ini).
    for path in ("~/.config/gtk-3.0/settings.ini", "~/.config/gtk-4.0/settings.ini"):
        cfg = configparser.ConfigParser(strict=False)
        try:
            if not cfg.read(os.path.expanduser(path)):
                continue
        except (configparser.Error, OSError, UnicodeDecodeError):
            continue
        prefer = cfg.get("Settings", "gtk-application-prefer-dark-theme", fallback="")
        if prefer.strip().lower() in ("1", "true", "yes"):
            return True
        theme = cfg.get("Settings", "gtk-theme-name", fallback="").strip().lower()
        if "dark" in theme:
            return True
    # 2. GNOME via gsettings (absent on many desktops; that is fine).
    for key in ("color-scheme", "gtk-theme"):
        try:
            out = subprocess.run(
                ("gsettings", "get", "org.gnome.desktop.interface", key),
                capture_output=True, text=True, timeout=2,
            ).stdout.lower()
        except (OSError, subprocess.SubprocessError):
            break
        if "dark" in out:
            return True
    # 3. Noctalia / other standalone desktops.
    try:
        import tomllib
        with open(os.path.expanduser("~/.config/noctalia/config.toml"), "rb") as fh:
            data = tomllib.load(fh)
        if str(data.get("theme", {}).get("mode", "")).lower() == "dark":
            return True
    except Exception:
        pass
    return True  # default to dark, matching the previous behaviour


_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ICON_PATH = os.path.join(_BASE, "assets", "flcast_logo_512x512.png")

_TABS = (
    (_l("Miracast (WFD)"), "wfd"),
    (_l("DLNA"), "dlna"),
    (_l("Chromecast"), "cast"),
)

_VIDEO = (
    ("output-res", "Resolution", "resolution",
     "Default capture resolution. The TV usually prefers 1280x720."),
    ("fps", "Frames per second", "number", "Higher is smoother but needs more bandwidth."),
    ("bitrate", "Bitrate (bps)", "number",
     "Target video bitrate. Leave blank for the encoder default."),
)

_GROUPS = {
    "wfd": [
        ("Video", _VIDEO),
        ("Audio", (
            ("wfd-no-audio", "Mute (no audio)", "bool",
             "Send video only; saves a little bandwidth."),
            ("wfd-audio-device", "Audio device", "text",
             "PulseAudio/PipeWire monitor name or device index. Blank uses the default."),
        )),
        ("Encoding", (
            ("wfd-encoder", "Encoder", "choice", "x264 (software) or va (hardware)."),
            ("wfd-rate-control", "Rate control", "choice", "VBR, CBR, or QVBR."),
            ("wfd-media-pipeline", "Media pipeline", "choice", "auto, ffmpeg, or gst."),
            ("wfd-capture-backend", "Capture backend", "choice",
             "auto, portal, wf-recorder, x11grab, or gst-x11."),
        )),
        ("Network", (
            ("wfd-interface", "Interface", "text", "Wi-Fi interface. Blank auto-detects."),
            ("wfd-rtsp-port", "RTSP port", "number", "Blank uses 7236."),
            ("wfd-rtp-source-port", "RTP source port", "number",
             "Blank lets the encoder pick."),
            ("wfd-go-intent", "GO intent (0-15)", "number",
             "Wi-Fi Direct group owner intent."),
            ("wfd-timeout", "Timeout (s)", "number", "Scan/connect timeout in seconds."),
        )),
        ("Advanced", (
            ("wfd-test-pattern", "Test pattern", "bool",
             "Send a test pattern instead of the screen."),
            ("wfd-aosp-pmt-pid", "AOSP PMT PID", "bool",
             "Use the AOSP PMT PID."),
            ("wfd-no-firewall", "Disable firewall", "bool",
             "Do not manage the firewall rules."),
            ("wfd-uibc", "UIBC", "bool", "Enable UIBC."),
            ("wfd-r2", "R2", "bool", "Enable Wi-Fi Direct R2."),
            ("wfd-latency-log", "Latency log", "text", "Latency log path. Blank disables."),
        )),
    ],
    "dlna": [
        ("Video", _VIDEO),
        ("Renderer", (
            ("host", "Host", "text", "Renderer host. Blank auto-discovers."),
            ("port", "Port", "number", "Blank uses 8910."),
            ("discover-timeout", "Discover timeout (s)", "number",
             "How long to look for a renderer."),
            ("transport", "Transport", "choice", "progressive-ts, hls, or live-ts."),
            ("capture-backend", "Capture backend", "choice", "auto, wf-recorder, or x11grab."),
        )),
    ],
}
_GROUPS["cast"] = _GROUPS["dlna"]

_UNSET = "default"


def _read_section(mode):
    cfg = configparser.ConfigParser()
    try:
        cfg.read(get_config_path())
    except (configparser.Error, OSError, UnicodeDecodeError):
        return {}
    if not cfg.has_section(mode):
        return {}
    return dict(cfg.items(mode))


def _apply_to_text(text, mode, values):
    cfg = configparser.ConfigParser()
    try:
        cfg.read_string(text)
    except configparser.Error:
        cfg = configparser.ConfigParser()
    if not cfg.has_section(mode):
        cfg.add_section(mode)
    for key, value in values.items():
        cfg.set(mode, key, value)
    buf = io.StringIO()
    cfg.write(buf)
    return buf.getvalue()


def _write_section(mode, values):
    path = get_config_path()
    text = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    new_text = _apply_to_text(text, mode, values)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(new_text)
    os.replace(tmp, path)


class _Section:
    """One mode's fields, built as a vertical GTK box."""

    def __init__(self, parent, mode):
        self.mode = mode
        self.readers = {}
        self.labels = {}
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.box.set_margin_start(18)
        self.box.set_margin_end(18)
        self.box.set_margin_top(10)
        self.box.set_margin_bottom(10)
        self._build()

    def _heading(self, text):
        label = Gtk.Label()
        label.set_xalign(0.0)
        label.set_markup("<b>" + GLib.markup_escape_text(text) + "</b>")
        label.set_margin_top(12)
        self.box.pack_start(label, False, False, 0)
        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        sep.set_margin_top(4)
        sep.set_margin_bottom(6)
        self.box.pack_start(sep, False, False, 0)

    def _hint(self, text):
        if not text:
            return
        lab = Gtk.Label(label=text)
        lab.set_xalign(0.0)
        lab.set_line_wrap(True)
        lab.set_max_width_chars(64)
        lab.get_style_context().add_class("dim-label")
        lab.set_margin_start(2)
        lab.set_margin_bottom(6)
        self.box.pack_start(lab, False, False, 0)

    def _field(self, label_text):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        lab = Gtk.Label(label=label_text)
        lab.set_xalign(0.0)
        lab.set_hexpand(True)
        lab.set_halign(Gtk.Align.START)
        row.pack_start(lab, True, True, 0)
        holder = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.pack_start(holder, False, False, 0)
        self.box.pack_start(row, False, False, 3)
        return holder

    def _resolution(self, label, value, hint):
        holder = self._field(label)
        wv = Gtk.Entry()
        wv.set_width_chars(6)
        wv.set_max_width_chars(6)
        wv.set_alignment(0.5)
        hv = Gtk.Entry()
        hv.set_width_chars(6)
        hv.set_max_width_chars(6)
        hv.set_alignment(0.5)
        if value and "x" in value.lower():
            left, _, right = value.lower().partition("x")
            wv.set_text(left.strip())
            hv.set_text(right.strip())
        holder.pack_start(wv, False, False, 0)
        xlab = Gtk.Label(label="\u00d7")
        holder.pack_start(xlab, False, False, 4)
        holder.pack_start(hv, False, False, 0)
        self._hint(hint)

        def read():
            w = wv.get_text().strip()
            h = hv.get_text().strip()
            return f"{w}x{h}" if (w or h) else None

        return read

    def _number(self, label, value, hint):
        holder = self._field(label)
        entry = Gtk.Entry()
        entry.set_width_chars(8)
        entry.set_max_width_chars(8)
        entry.set_alignment(0.5)
        if value:
            entry.set_text(value)
        holder.pack_start(entry, False, False, 0)
        self._hint(hint)
        return lambda: entry.get_text().strip() or None

    def _text(self, label, value, hint):
        holder = self._field(label)
        entry = Gtk.Entry()
        entry.set_width_chars(30)
        entry.set_max_width_chars(40)
        if value:
            entry.set_text(value)
        holder.pack_start(entry, False, False, 0)
        self._hint(hint)
        return lambda: entry.get_text().strip() or None

    def _choice(self, label, value, hint, choices):
        holder = self._field(label)
        combo = Gtk.ComboBoxText()
        options = [_UNSET] + list(choices)
        for option in options:
            combo.append_text(option)
        active = value if value in choices else _UNSET
        combo.set_active(options.index(active))
        holder.pack_start(combo, False, False, 0)
        self._hint(hint)
        return lambda: None if combo.get_active_text() == _UNSET else combo.get_active_text()

    def _bool(self, label, value, hint):
        check = Gtk.CheckButton(label=label)
        check.set_active(str(value).strip().lower() in ("1", "yes", "true", "on"))
        check.set_halign(Gtk.Align.START)
        self.box.pack_start(check, False, False, 2)
        self._hint(hint)
        return lambda: "true" if check.get_active() else None

    def _build(self):
        options = _MODE_OPTIONS[self.mode]
        current = _read_section(self.mode)
        for title, fields in _GROUPS[self.mode]:
            self._heading(_l(title))
            for key, label, kind, hint in fields:
                value = current.get(key, "")
                label = _l(label)
                self.labels[key] = label
                hint = _l(hint) if hint else ""
                if kind == "resolution":
                    self.readers[key] = self._resolution(label, value, hint)
                elif kind == "number":
                    self.readers[key] = self._number(label, value, hint)
                elif kind == "bool":
                    self.readers[key] = self._bool(label, value, hint)
                elif kind == "choice":
                    choices = getattr(options[key].validate, "choices", ())
                    self.readers[key] = self._choice(label, value, hint, choices)
                else:
                    self.readers[key] = self._text(label, value, hint)

    def collect(self):
        raw = {key: reader() for key, reader in self.readers.items()}
        values = {}
        problems = []
        options = _MODE_OPTIONS[self.mode]
        for key, value in raw.items():
            if value is None:
                continue
            option = options.get(key)
            if option is None:
                continue
            try:
                values[key] = option.validate(value)
            except ValueError as exc:
                problems.append(f"{self.labels.get(key, key)}: {exc}")
        return values, problems


def _message(parent, msg_type, title, detail):
    dialog = Gtk.MessageDialog(
        transient_for=parent,
        modal=True,
        message_type=msg_type,
        buttons=Gtk.ButtonsType.OK,
        text=title,
    )
    dialog.format_secondary_text(detail)
    dialog.run()
    dialog.destroy()


def _run():
    settings = Gtk.Settings.get_default()
    if settings is not None:
        try:
            settings.set_property("gtk-theme-name", "adw-gtk3-dark" if _is_dark() else "adw-gtk3")
        except Exception:
            pass

    win = Gtk.Window()
    win.set_title(_l("FluxCast Settings"))
    win.set_default_size(640, 820)
    try:
        if os.path.exists(_ICON_PATH):
            win.set_icon_from_file(_ICON_PATH)
    except Exception:
        pass

    vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    win.add(vbox)

    notebook = Gtk.Notebook()
    notebook.set_margin_top(4)
    notebook.set_margin_start(4)
    notebook.set_margin_end(4)
    vbox.pack_start(notebook, True, True, 0)

    modes = [mode for _title, mode in _TABS]
    pages = {}
    current_idx = [0]

    def on_switch(_nb, _page, page_num):
        current_idx[0] = page_num

    notebook.connect("switch-page", on_switch)

    for title, mode in _TABS:
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        section = _Section(scroll, mode)
        scroll.add(section.box)
        notebook.append_page(scroll, Gtk.Label(label=_l(title)))
        pages[mode] = section

    vbox.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)

    footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    footer.set_margin_start(14)
    footer.set_margin_end(14)
    footer.set_margin_top(8)
    footer.set_margin_bottom(10)
    vbox.pack_start(footer, False, False, 0)

    def _save_all():
        problems = []
        collected = {}
        for mode in modes:
            values, probs = pages[mode].collect()
            if probs:
                problems.extend(probs)
            collected[mode] = values
        return collected, problems

    def _persist(collected):
        for mode, values in collected.items():
            if values:
                _write_section(mode, values)

    def apply_settings(_btn=None):
        collected, problems = _save_all()
        if problems:
            _message(win, Gtk.MessageType.ERROR, _l("Invalid value"), "\n".join(problems))
            return
        try:
            _persist(collected)
        except OSError as exc:
            _message(win, Gtk.MessageType.ERROR, _l("Could not save"), str(exc))
            return
        _message(win, Gtk.MessageType.INFO, _l("Settings"),
                 _l("Saved. The new values apply to the next cast."))

    def close_settings(_btn=None):
        collected, problems = _save_all()
        if problems:
            _message(win, Gtk.MessageType.ERROR, _l("Invalid value"), "\n".join(problems))
            return
        try:
            _persist(collected)
        except OSError as exc:
            _message(win, Gtk.MessageType.ERROR, _l("Could not save"), str(exc))
            return
        win.destroy()

    spacer = Gtk.Box()
    spacer.set_hexpand(True)
    footer.pack_start(spacer, True, True, 0)

    close_btn = Gtk.Button(label=_l("Close"))
    close_btn.connect("clicked", close_settings)
    footer.pack_start(close_btn, False, False, 0)

    apply_btn = Gtk.Button(label=_l("Apply"))
    apply_btn.get_style_context().add_class("suggested-action")
    apply_btn.connect("clicked", apply_settings)
    footer.pack_start(apply_btn, False, False, 0)

    win.connect("destroy", lambda *_: Gtk.main_quit())
    win.show_all()
    Gtk.main()


_settings_proc = None


def show_settings() -> None:
    """Open the settings window in its own process (its own GLib main loop)."""
    global _settings_proc
    if _settings_proc is not None and _settings_proc.poll() is None:
        return
    env = os.environ.copy()
    site_packages = [p for p in sys.path if p.endswith("site-packages")]
    if site_packages:
        extra = env.get("PYTHONPATH")
        env["PYTHONPATH"] = ":".join(site_packages + ([extra] if extra else []))
    _settings_proc = subprocess.Popen(
        [sys.executable, "-m", "ui.settings"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )


if __name__ == "__main__":
    _run()