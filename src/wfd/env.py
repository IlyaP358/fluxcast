import os
import re
import subprocess
from dataclasses import dataclass
from typing import Optional

from .config import WFDMediaConfig, WFDNotReady


@dataclass
class SinkInputApp:
    index: int
    display_name: str


def _list_sink_input_apps() -> list[SinkInputApp]:
    """Return running PulseAudio/PipeWire sink inputs with display names."""
    try:
        out = subprocess.check_output(
            ["pactl", "list", "sink-inputs"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return []

    apps: list[SinkInputApp] = []
    current_index: Optional[int] = None
    current_props: dict[str, str] = {}
    in_props = False

    for line in out.splitlines():
        m = re.match(r"^Sink Input #(\d+)", line)
        if m:
            if current_index is not None:
                apps.append(_sink_input_to_app(current_index, current_props))
            current_index = int(m.group(1))
            current_props = {}
            in_props = False
            continue
        if line.strip() == "Properties:":
            in_props = True
            continue
        if in_props:
            pm = re.match(r"\t\t([\w.]+)\s*=\s*\"(.*)\"", line)
            if pm:
                current_props[pm.group(1)] = pm.group(2)

    if current_index is not None:
        apps.append(_sink_input_to_app(current_index, current_props))

    return apps


def _sink_input_to_app(index: int, props: dict[str, str]) -> SinkInputApp:
    name = (
        props.get("application.name")
        or props.get("media.name")
        or props.get("device.description")
        or f"sink-input #{index}"
    )
    return SinkInputApp(index=index, display_name=name)


def _resolve_sink_input(selector: str, apps: list[SinkInputApp]) -> SinkInputApp:
    if selector.isdigit():
        idx = int(selector)
        for a in apps:
            if a.index == idx:
                return a
    lower = selector.lower()
    matches = [a for a in apps if lower in a.display_name.lower()]
    if len(matches) == 0:
        available = "\n  ".join(f"[{a.index}] {a.display_name}" for a in apps)
        raise WFDNotReady(
            f"No audio application matching '{selector}'. Running apps:\n  {available}"
        )
    if len(matches) > 1:
        names = "\n  ".join(f"[{a.index}] {a.display_name}" for a in matches)
        raise WFDNotReady(
            f"Multiple apps match '{selector}'. Use the sink-input index:\n  {names}"
        )
    return matches[0]


_NULL_SINK_NAME = "fluxcast_app_audio"


def _setup_app_audio_monitor(selector: str) -> tuple[str, int]:
    """Create a null sink, move a matching sink-input to it.

    Returns (monitor_source_name, pactl_module_id). Call _teardown_app_audio_monitor
    with module_id on session teardown to restore routing and free the sink.
    """
    apps = _list_sink_input_apps()
    if not apps:
        raise WFDNotReady(
            "No audio applications are currently playing. "
            "Start one or omit --wfd-audio-app to use the full desktop mix."
        )
    app = _resolve_sink_input(selector, apps)

    raw = subprocess.check_output(
        [
            "pactl", "load-module", "module-null-sink",
            f"sink_name={_NULL_SINK_NAME}",
            "sink_properties=device.description=FluxCastAppAudio",
        ],
        text=True,
        stderr=subprocess.DEVNULL,
    )
    module_id = int(raw.strip())

    try:
        subprocess.check_call(
            ["pactl", "move-sink-input", str(app.index), _NULL_SINK_NAME],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        subprocess.run(["pactl", "unload-module", str(module_id)],
                       capture_output=True, check=False)
        raise WFDNotReady(
            f"Could not move '{app.display_name}' to capture sink: {exc}"
        ) from exc

    print(f"[FluxCast WFD] App audio: '{app.display_name}' on {_NULL_SINK_NAME}.monitor")
    return f"{_NULL_SINK_NAME}.monitor", module_id


def _teardown_app_audio_monitor(module_id: int) -> None:
    subprocess.run(
        ["pactl", "unload-module", str(module_id)],
        capture_output=True,
        check=False,
    )


def _prompt_app_audio() -> tuple[Optional[str], Optional[int]]:
    """Interactive picker for per-app audio capture.

    Returns (monitor_name, module_id), or (None, None) if the user skips.
    """
    apps = _list_sink_input_apps()
    if not apps:
        print("[FluxCast WFD] No audio applications are playing; using default sink monitor.")
        return None, None

    print("\n[FluxCast WFD] Available audio sources:")
    print(f"  {'#':<4} App")
    print(f"  {'---':<4} ---")
    for i, a in enumerate(apps):
        print(f"  [{i}]  {a.display_name}  (sink-input #{a.index})")
    print()

    raw = input("Select app audio [Enter = full desktop mix]: ").strip()
    if not raw:
        return None, None

    if raw.isdigit() and int(raw) < len(apps):
        selector = str(apps[int(raw)].index)
    else:
        selector = raw
    return _setup_app_audio_monitor(selector)


def _detect_audio_monitor() -> str:
    try:
        sink = subprocess.check_output(
            ["pactl", "get-default-sink"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if sink:
            return sink + ".monitor"
    except Exception:
        pass

    try:
        out = subprocess.check_output(
            ["pactl", "list", "short", "sinks"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            if "RUNNING" in line:
                return line.split("\t")[1] + ".monitor"
    except Exception:
        pass
    return "default"

def _is_hyprland_session() -> bool:
    desktop = (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
    session = (os.environ.get("XDG_SESSION_DESKTOP") or "").lower()
    return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")) or "hyprland" in desktop or "hyprland" in session

def _is_wayland_session() -> bool:
    session_type = (os.environ.get("XDG_SESSION_TYPE") or "").lower()
    return bool(os.environ.get("WAYLAND_DISPLAY")) or session_type == "wayland"

def _is_x11_session() -> bool:
    session_type = (os.environ.get("XDG_SESSION_TYPE") or "").lower()
    return bool(os.environ.get("DISPLAY")) and (session_type == "x11" or not _is_wayland_session())

def _wfd_capture_backend_order(config: WFDMediaConfig) -> list[str]:
    if config.capture_backend != "auto":
        return [config.capture_backend]
    if _is_hyprland_session():
        return ["wf-recorder", "x11grab"]
    if _is_x11_session():
        return ["x11grab", "wf-recorder"]
    if _is_wayland_session():
        if _is_hyprland_session():
            return ["wf-recorder", "x11grab"]
        # Prefer portal capture on KDE/GNOME Wayland.
        return ["portal", "wf-recorder"]
    return ["x11grab", "wf-recorder"]
