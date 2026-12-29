import json
import importlib.util
import ipaddress
import grp
import os
import platform
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from typing import Optional

# Admin groups that may receive the FluxCast wpa_supplicant Properties.Set grant.
# wheel: Arch/Fedora; sudo: Debian/Ubuntu. Desktop users who can already elevate
# are typically in one of these.
WPA_DBUS_ADMIN_GROUPS = ("wheel", "sudo")


STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
STATUS_SKIP = "skip"

_GST_BASE_PACKAGES = ("gstreamer1.0-plugins-base (Arch: gst-plugins-base; "
                      "Fedora: gstreamer1-plugins-base)")
_GST_GOOD_PACKAGES = ("gstreamer1.0-plugins-good (Arch: gst-plugins-good; "
                      "Fedora: gstreamer1-plugins-good)")
_GST_BAD_PACKAGES = ("gstreamer1.0-plugins-bad (Arch: gst-plugins-bad; "
                     "Fedora: gstreamer1-plugins-bad-free)")

# Elements the portal GStreamer backend links. wfd/media/portal.py imports these
# rather than keeping its own copy: --doctor vouched for two of them while the
# backend enforced twelve, so a user could install exactly what the report named
# and still not start a session (#129). wfd imports diagnostics and never the
# reverse, so the shared copy lives on this side.
PORTAL_GST_VIDEO_ELEMENTS = (
    "pipewiresrc", "videoconvert", "videoscale", "videorate", "imagefreeze",
    "x264enc", "mpegtsmux", "rtpmp2tpay", "udpsink",
)
PORTAL_GST_AUDIO_ELEMENTS = (
    "pulsesrc", "audioconvert", "audioresample", "aacparse",
)
# Tried in this order by _gst_pick_aac_encoder, which needs exactly one of them.
PORTAL_GST_AAC_ENCODERS = ("fdkaacenc", "avenc_aac", "voaacenc", "faac")

# Total wall-clock budget for all gst-inspect-1.0 calls in one check run.
# Without a cap, a host where gst-inspect-1.0 hangs on every element blocks
# for per-call-timeout × element-count seconds (~80 s worst case).
_GST_CHECK_BUDGET = 20.0

# What to install when an element is absent. Read off the apt indexes'
# Gstreamer-Elements fields on Ubuntu 26.04 with GStreamer 1.28, because the
# grouping is not guessable: fdkaacenc has a package of its own rather than
# sitting in -plugins-bad, and faac is not packaged for Debian/Ubuntu at all.
_GST_ELEMENT_PACKAGES = {
    "pipewiresrc": "gstreamer1.0-pipewire (Arch: gst-plugin-pipewire; "
                   "Fedora: pipewire-gstreamer)",
    "videoconvert": _GST_BASE_PACKAGES,
    "videoscale": _GST_BASE_PACKAGES,
    "videorate": _GST_BASE_PACKAGES,
    "audioconvert": _GST_BASE_PACKAGES,
    "audioresample": _GST_BASE_PACKAGES,
    "imagefreeze": _GST_GOOD_PACKAGES,
    "rtpmp2tpay": _GST_GOOD_PACKAGES,
    "udpsink": _GST_GOOD_PACKAGES,
    "pulsesrc": _GST_GOOD_PACKAGES,
    "aacparse": _GST_GOOD_PACKAGES,
    "mpegtsmux": _GST_BAD_PACKAGES,
    "voaacenc": _GST_BAD_PACKAGES,
    "x264enc": "gstreamer1.0-plugins-ugly (Arch: gst-plugins-ugly; "
               "Fedora: gstreamer1-plugins-ugly, RPM Fusion)",
    "avenc_aac": "gstreamer1.0-libav (Arch: gst-libav; "
                 "Fedora: gstreamer1-libav, RPM Fusion)",
    "fdkaacenc": "gstreamer1.0-fdkaac (enable multiverse first on Ubuntu; "
                 "Debian: contrib; Arch: gst-plugins-bad; "
                 "Fedora: gstreamer1-plugins-bad-free)",
    "faac": "not packaged for Debian/Ubuntu (Arch: gst-plugins-bad)",
}


# RTSP port advertised in the WFD IEs; must reach the receiver for streaming.
WFD_RTSP_PORT = 7236

# Wi-Fi Direct (P2P) groups come up on one of these subnets. The first is the
# usual one when the sink is Group Owner, and what the wpas backend assigns when
# we are. The second is NetworkManager's subnet for a shared connection, which
# is where the nm backend lands as Group Owner.
# An existing LAN/VPN/docker interface that overlaps either breaks the P2P
# session in a way that is hard to diagnose, so --doctor surfaces the clash.
WFD_P2P_SUBNET = "192.168.49.0/24"
WFD_NM_SHARED_SUBNET = "10.42.0.0/24"

# What a session needs from ufw besides the listening ports (#245): RTCP and
# other return traffic from the sink on either subnet, and the sink's DHCP
# broadcast, which has no source address yet so the subnet rules miss it.
UFW_P2P_RULES = (
    f"sudo ufw allow in from {WFD_P2P_SUBNET} comment 'Miracast P2P client'",
    f"sudo ufw allow in from {WFD_NM_SHARED_SUBNET} comment 'Miracast P2P GO'",
    "sudo ufw allow in proto udp from 0.0.0.0 port 68 "
    "to 255.255.255.255 port 67 comment 'Miracast P2P DHCP'",
)

# Prefix of the `iw P2P` warning raised for stale Wi-Fi Direct group
# interfaces. run_diagnostics matches on it so such a row still counts as proof
# the kernel exposes Wi-Fi Direct (see _p2p_row_is_evidence).
_LEFTOVER_GROUP_MSG = "stale Wi-Fi Direct"


@dataclass
class Check:
    name: str
    status: str
    message: str
    detail: str = ""


@dataclass
class DiagnosticReport:
    checks: list[Check]
    wfd_candidate: bool
    summary: str

    def to_dict(self) -> dict:
        return {
            "checks": [asdict(check) for check in self.checks],
            "wfd_candidate": self.wfd_candidate,
            "summary": self.summary,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False)


def _run(args: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


# iw and wpa_cli install to /usr/sbin, which is not on a normal user's PATH on
# Debian and Ubuntu (on Arch it is a symlink to /usr/bin). Look there too.
IW_PATHS = ["/usr/sbin/iw", "/sbin/iw"]
WPA_CLI_PATHS = ["/usr/sbin/wpa_cli", "/sbin/wpa_cli"]


def _find_binary(binary: str, extra_paths: Optional[list[str]] = None) -> Optional[str]:
    path = shutil.which(binary)
    if path:
        return path
    for candidate in extra_paths or []:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _command_check(
    binary: str,
    purpose: str,
    required: bool = False,
    extra_paths: Optional[list[str]] = None,
) -> Check:
    path = _find_binary(binary, extra_paths=extra_paths)
    if path:
        return Check(binary, STATUS_OK, purpose, path)

    status = STATUS_FAIL if required else STATUS_WARN
    return Check(binary, status, purpose, "not found in PATH")


def _wf_recorder_check() -> Check:
    # Deferred: wfd/__init__.py imports diagnostics; a top-level import cycles.
    from wfd.wf_recorder import find_wf_recorder

    path = shutil.which("wf-recorder")
    if not path:
        return Check(
            "wf-recorder", STATUS_WARN, "Wayland/wlroots screen capture",
            "not found in PATH; install wf-recorder",
        )
    if find_wf_recorder():
        return Check("wf-recorder", STATUS_OK, "Wayland/wlroots screen capture", path)
    return Check(
        "wf-recorder", STATUS_WARN,
        "wf-recorder was found but could not be executed",
        "the AppImage wrapper needs the system wf-recorder package; install wf-recorder",
    )


# Stands in for "any one of PORTAL_GST_AAC_ENCODERS" in the missing list.
_AAC_ENCODER_LABEL = "an AAC encoder"


def _gst_element_present(gst_inspect: str, element: str,
                          timeout: float = 5.0) -> Optional[bool]:
    """Whether gst-inspect-1.0 can see the element. None means it could not say."""
    try:
        result = _run([gst_inspect, element], timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.returncode == 0


def _gst_install_hint(elements: list[str]) -> str:
    """Name what to install, grouped so one package is named once."""
    by_package: dict[str, list[str]] = {}
    for element in elements:
        if element == _AAC_ENCODER_LABEL:
            package = (f"any of {', '.join(PORTAL_GST_AAC_ENCODERS)} - "
                       f"{_GST_ELEMENT_PACKAGES['avenc_aac']} is the most widely available")
        else:
            package = _GST_ELEMENT_PACKAGES.get(element, "unknown package")
        by_package.setdefault(package, []).append(element)
    return "; ".join(f"{', '.join(names)}: install {package}"
                     for package, names in by_package.items())


def _portal_gst_elements_check(no_audio: bool = False) -> Check:
    """Check every element the portal backend enforces, not a hand-picked pair.

    The backend preflight reads the same tuples from this module, so the report
    and the runtime requirement cannot drift apart again (#129). The AAC encoder
    counts as one requirement satisfied by any of several elements, which is how
    _gst_pick_aac_encoder resolves it.
    """
    name = "portal gst elements"
    required = list(PORTAL_GST_VIDEO_ELEMENTS)
    if not no_audio:
        required += list(PORTAL_GST_AUDIO_ELEMENTS)
    total = len(required) + (0 if no_audio else 1)

    gst_inspect = shutil.which("gst-inspect-1.0")
    if not gst_inspect:
        return Check(
            name, STATUS_WARN,
            f"none of the {total} elements the portal backend needs could be verified",
            "gst-inspect-1.0 not found; install gstreamer1.0-tools "
            "(Arch: gstreamer; Fedora: gstreamer1-plugins-base-tools)",
        )

    missing: list[str] = []
    unverified: list[str] = []
    budget_deadline = time.monotonic() + _GST_CHECK_BUDGET
    for element in required:
        remaining = budget_deadline - time.monotonic()
        if remaining <= 0:
            unverified.append(element)
            continue
        present = _gst_element_present(gst_inspect, element, timeout=min(5.0, remaining))
        if present is None:
            unverified.append(element)
        elif not present:
            missing.append(element)

    chosen_encoder = ""
    if not no_audio:
        for encoder in PORTAL_GST_AAC_ENCODERS:
            remaining = budget_deadline - time.monotonic()
            if remaining <= 0:
                unverified.append(_AAC_ENCODER_LABEL)
                break
            if _gst_element_present(gst_inspect, encoder, timeout=min(5.0, remaining)):
                chosen_encoder = encoder
                break
        else:
            missing.append(_AAC_ENCODER_LABEL)

    if missing:
        detail = _gst_install_hint(missing)
        if unverified:
            detail += f"; could not verify {', '.join(unverified)}"
        return Check(
            name, STATUS_WARN,
            f"portal backend is missing {len(missing)} of {total}: "
            + ", ".join(missing),
            detail,
        )

    if unverified:
        return Check(
            name, STATUS_WARN,
            f"could not verify {len(unverified)} of {total}: "
            + ", ".join(unverified),
            "gst-inspect-1.0 did not answer; the portal backend may still fail to start",
        )

    detail = f"{total} of {total} present"
    if chosen_encoder:
        detail += f"; AAC encoder: {chosen_encoder}"
    return Check(name, STATUS_OK, "Wayland portal GStreamer pipeline", detail)



def _first_matching_command(commands: list[str]) -> Optional[str]:
    for command in commands:
        if shutil.which(command):
            return command
    return None


def _module_present(module: str) -> bool:
    """Whether the module can be imported.

    find_spec raises ValueError for a name already in sys.modules without a
    __spec__, which a stub left by something else produces.
    """
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _python_module_check(module: str, purpose: str, required: bool = False) -> Check:
    if _module_present(module):
        return Check(module, STATUS_OK, purpose, "python module is installed")
    status = STATUS_FAIL if required else STATUS_WARN
    return Check(
        module,
        status,
        purpose,
        "python module is missing; install with pip",
    )


def _optional_protocol_check(module: str, package: str, purpose: str) -> Check:
    if _module_present(module):
        return Check(module, STATUS_OK, purpose, "python module is installed")
    return Check(
        module,
        STATUS_SKIP,
        purpose,
        f"not installed; install {package} if you use this protocol",
    )


def _ffmpeg_encoders() -> Check:
    ffmpeg = _first_matching_command(["ffmpeg", "/usr/sbin/ffmpeg"])
    if not ffmpeg:
        return Check("ffmpeg encoders", STATUS_FAIL, "ffmpeg is required", "not found")

    try:
        result = _run([ffmpeg, "-hide_banner", "-encoders"], timeout=5.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check("ffmpeg encoders", STATUS_FAIL, "could not query ffmpeg encoders", str(exc))

    encoders = result.stdout + result.stderr
    h264_candidates = [
        "libx264",
        "h264_vaapi",
        "h264_nvenc",
        "h264_qsv",
        "h264_v4l2m2m",
    ]
    found_h264 = [name for name in h264_candidates if name in encoders]
    found_aac = " aac " in encoders or "\naac " in encoders or "libfdk_aac" in encoders

    if found_h264 and found_aac:
        return Check(
            "ffmpeg encoders",
            STATUS_OK,
            "H.264 and AAC encoders are available",
            f"h264={', '.join(found_h264)}; aac=yes",
        )
    if found_h264:
        return Check(
            "ffmpeg encoders",
            STATUS_WARN,
            "H.264 encoder is available, AAC encoder was not detected",
            f"h264={', '.join(found_h264)}; aac=no",
        )
    return Check(
        "ffmpeg encoders",
        STATUS_FAIL,
        "no usable H.264 encoder detected",
        "need libx264 or a hardware H.264 encoder",
    )


_PORTAL_BACKENDS = [
    "xdg-desktop-portal-hyprland",
    "xdg-desktop-portal-kde",
    "xdg-desktop-portal-gnome",
    "xdg-desktop-portal-wlr",
    "xdg-desktop-portal-lxqt",
    "xdg-desktop-portal-cosmic",
]


def _portal_process_check() -> Check:
    """Check whether xdg-desktop-portal and a backend are actually running."""

    def _pgrep(name: str) -> bool:
        try:
            r = subprocess.run(
                ["pgrep", "-f", name],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            return r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    running_backend = next((b for b in _PORTAL_BACKENDS if _pgrep(b)), None)
    if running_backend:
        return Check(
            "xdg-desktop-portal",
            STATUS_OK,
            "Wayland portal stack is running",
            running_backend,
        )

    if _pgrep("xdg-desktop-portal"):
        return Check(
            "xdg-desktop-portal",
            STATUS_WARN,
            "portal daemon running but no backend process detected",
            "is a portal backend installed and enabled?",
        )

    return Check(
        "xdg-desktop-portal",
        STATUS_WARN,
        "portal daemon not running",
        "not needed for wf-recorder (Hyprland/Sway); required for GNOME/KDE capture",
    )


def _display_capture_check() -> Check:
    # Deferred: wfd/__init__.py imports diagnostics; a top-level import cycles.
    from wfd.wf_recorder import find_wf_recorder

    wayland = os.environ.get("WAYLAND_DISPLAY")
    x11 = os.environ.get("DISPLAY")
    wf_recorder = find_wf_recorder()
    xrandr = shutil.which("xrandr")
    portal = _find_binary(
        "xdg-desktop-portal",
        extra_paths=["/usr/libexec/xdg-desktop-portal", "/usr/lib/xdg-desktop-portal"],
    )
    portal_kde = _find_binary(
        "xdg-desktop-portal-kde",
        extra_paths=["/usr/libexec/xdg-desktop-portal-kde", "/usr/lib/xdg-desktop-portal-kde"],
    )
    portal_gnome = _find_binary(
        "xdg-desktop-portal-gnome",
        extra_paths=["/usr/libexec/xdg-desktop-portal-gnome", "/usr/lib/xdg-desktop-portal-gnome"],
    )
    portal_wlr = _find_binary(
        "xdg-desktop-portal-wlr",
        extra_paths=["/usr/libexec/xdg-desktop-portal-wlr", "/usr/lib/xdg-desktop-portal-wlr"],
    )
    portal_hyprland = _find_binary(
        "xdg-desktop-portal-hyprland",
        extra_paths=["/usr/libexec/xdg-desktop-portal-hyprland", "/usr/lib/xdg-desktop-portal-hyprland"],
    )

    if wayland and wf_recorder:
        return Check(
            "screen capture",
            STATUS_OK,
            "Wayland capture path is available",
            f"WAYLAND_DISPLAY={wayland}; wf-recorder={wf_recorder}",
        )
    if wayland and portal and (portal_kde or portal_gnome or portal_wlr or portal_hyprland):
        backend = portal_kde or portal_gnome or portal_wlr or portal_hyprland
        return Check(
            "screen capture",
            STATUS_OK,
            "Wayland portal stack is available",
            f"WAYLAND_DISPLAY={wayland}; portal={portal}; backend={backend}",
        )
    if x11 and xrandr:
        return Check(
            "screen capture",
            STATUS_OK,
            "X11 capture path is available",
            f"DISPLAY={x11}; xrandr={xrandr}",
        )
    if wayland:
        detail = "Install wf-recorder or xdg-desktop-portal + desktop-specific backend."
        if not portal:
            detail = "xdg-desktop-portal not found; install portal stack for KDE/GNOME capture."
        return Check(
            "screen capture",
            STATUS_WARN,
            "Wayland detected, but capture backend is incomplete",
            detail,
        )
    if x11:
        return Check(
            "screen capture",
            STATUS_WARN,
            "X11 detected, but xrandr is missing",
            "monitor detection may fail",
        )
    return Check(
        "screen capture",
        STATUS_WARN,
        "no active WAYLAND_DISPLAY or DISPLAY detected",
        "run from the graphical desktop session",
    )


def _audio_check() -> Check:
    pactl = shutil.which("pactl")
    if not pactl:
        return Check("audio capture", STATUS_WARN, "pactl was not found", "audio monitor auto-detect may fail")

    try:
        result = _run([pactl, "get-default-sink"], timeout=2.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check("audio capture", STATUS_WARN, "could not query default audio sink", str(exc))

    sink = result.stdout.strip()
    if result.returncode == 0 and sink:
        return Check("audio capture", STATUS_OK, "default audio monitor can be derived", sink + ".monitor")
    return Check("audio capture", STATUS_WARN, "default audio sink was not reported", result.stderr.strip())


def _nmcli_check() -> Check:
    if not shutil.which("nmcli"):
        return Check("NetworkManager", STATUS_WARN, "nmcli was not found", "Miracast P2P usually needs NetworkManager")

    try:
        version = _run(["nmcli", "--version"], timeout=2.0)
        devices = _run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device"], timeout=3.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check("NetworkManager", STATUS_WARN, "could not query NetworkManager", str(exc))

    output = devices.stdout.strip()
    has_wifi = any(":wifi:" in line for line in output.splitlines())
    has_p2p = any("p2p" in line.lower() for line in output.splitlines())
    detail = "; ".join(part for part in [version.stdout.strip(), output] if part)
    if has_wifi and has_p2p:
        return Check("NetworkManager", STATUS_OK, "Wi-Fi and P2P devices are visible", detail)
    if has_wifi:
        return Check("NetworkManager", STATUS_WARN, "Wi-Fi is visible, but no P2P device was listed", detail)
    return Check("NetworkManager", STATUS_WARN, "no Wi-Fi device was listed by NetworkManager", detail)


def _iw_phy_p2p_facts() -> tuple[Optional[bool], Optional[bool]]:
    """
    Gets P2P capability and STA/P2P concurrency via `iw phy` (no root).
    Returns (bool/None, bool/None); both are None if parsing fails.
    """
    iw = _find_binary("iw", IW_PATHS)
    if not iw:
        return (None, None)
    try:
        result = _run([iw, "phy"], timeout=4.0)
    except (OSError, subprocess.TimeoutExpired):
        return (None, None)
    if result.returncode != 0:
        return (None, None)
    text = result.stdout

    p2p_capable = bool(re.search(r"P2P-(client|GO|device)", text))

    # Concurrent if a single entry allows both a managed and a P2P interface.
    concurrent = any(
        "managed" in chunk and re.search(r"P2P-(client|GO|device)", chunk)
        for chunk in _iw_combination_entries(text)
    )
    return (p2p_capable, concurrent)


def _iw_combination_entries(text: str) -> list[str]:
    """Raw entries of the first "valid interface combinations:" block in text.

    Captures the lines indented deeper than the header, until the section ends.
    Each combination is a '*'-led entry that may wrap onto continuation lines;
    the text before the first '*' (normally empty) is returned too, so callers
    must tolerate an entry with no limits in it.
    """
    combo_lines: list[str] = []
    capturing = False
    header_indent = 0
    for line in text.splitlines():
        if "valid interface combinations:" in line:
            capturing = True
            header_indent = len(line) - len(line.lstrip())
            continue
        if capturing:
            if not line.strip():
                continue
            if (len(line) - len(line.lstrip())) <= header_indent:
                break
            combo_lines.append(line)
    return "\n".join(combo_lines).split("*")


def _iw_p2p_group_interfaces(output: str) -> list[tuple[str, str]]:
    """(name, kind) of every P2P group netdev in `iw dev` output.

    The adapter's own control interface shows up as `type P2P-device` once the
    driver supports P2P, and is expected whenever hardware is ready. A
    `P2P-client` or `P2P-GO` netdev only exists while a Wi-Fi Direct group is
    up, so one present while --doctor runs (before a session starts) is left
    over from an earlier interrupted session (#166). Every such interface is
    returned with its kind so the advice can name each one and describe it by
    the role it played (group owner vs. client).
    """
    groups: list[tuple[str, str]] = []
    current: Optional[str] = None
    for line in output.splitlines():
        interface = re.match(r"\s*Interface\s+(\S+)", line)
        if interface:
            current = interface.group(1)
            continue
        kind = re.match(r"\s*type\s+(P2P-client|P2P-GO)\b", line)
        if current and kind:
            groups.append((current, kind.group(1)))
    return groups


def _iw_p2p_check() -> Check:
    iw = _find_binary("iw", IW_PATHS)
    if not iw:
        return Check("iw P2P", STATUS_WARN, "iw was not found", "cannot inspect kernel Wi-Fi interfaces")

    try:
        result = _run([iw, "dev"], timeout=3.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check("iw P2P", STATUS_WARN, "could not query iw dev", str(exc))

    output = result.stdout.strip()
    if result.returncode != 0:
        return Check("iw P2P", STATUS_WARN, "iw dev failed", result.stderr.strip())

    # Any leftover group interface means the adapter is still (or looks)
    # attached to a group from a previous session; report it before the
    # P2P-device check below, which would otherwise call the whole row ok.
    # --doctor cannot tell a live session's group netdev from a stale one, so
    # the advice gates the removal on no cast running rather than guessing.
    leftover = _iw_p2p_group_interfaces(output)
    if leftover:
        names = [name for name, _ in leftover]
        kinds = {kind for _, kind in leftover}
        # #127's leftovers are all group owners; describe the netdevs by the
        # role they played so the advice stays accurate for a stale group owner
        # or a stale client alike.
        if kinds == {"P2P-GO"}:
            role = "group-owner"
        elif kinds == {"P2P-client"}:
            role = "client"
        else:
            role = "group-owner/client"
        plural = len(names) > 1
        listing = ", ".join(names)
        # print_report flattens newlines to " | ", so the advice has to be one
        # line; the interface names already appear in the message, so they are
        # not repeated here. One removal command per interface, semicolon-
        # joined: removing only the first leaves the rest behind and the next
        # --doctor reports them again. The raw dump below keeps its own lines
        # and renders the same way the ok branch always has.
        removals = "; ".join(f"sudo iw dev {name} del" for name in names)
        return Check(
            "iw P2P", STATUS_WARN,
            f"{_LEFTOVER_GROUP_MSG} {role} interface{'s' if plural else ''} "
            f"left over from a previous session: {listing}",
            f"{'These are stale' if plural else 'This is a stale'} {role} "
            f"interface{'s' if plural else ''} left over from a previous "
            f"session, which keeps the adapter attached to a Wi-Fi Direct group "
            f"that no longer exists. If no cast is running right now, remove "
            f"{'them' if plural else 'it'} before starting a new session: "
            f"{removals}\n\nRaw `iw dev` output:\n{output}",
        )

    if re.search(r"\btype\s+P2P-device\b", output):
        return Check("iw P2P", STATUS_OK, "kernel exposes a P2P-device interface", output)
    if "Interface" in output:
        # No P2P-device instance: explain why and what to do, using the adapter's
        # advertised capability instead of a bare "no P2P-device shown".
        p2p_capable, concurrent = _iw_phy_p2p_facts()
        if p2p_capable is False:
            return Check(
                "iw P2P", STATUS_WARN,
                "this Wi-Fi adapter's driver does not support Wi-Fi Direct (P2P)",
                "WFD needs a P2P-capable adapter (most internal Wi-Fi, or a P2P-capable "
                "USB dongle).",
            )
        if concurrent is False:
            return Check(
                "iw P2P", STATUS_WARN,
                "this adapter can't run a Wi-Fi connection and Wi-Fi Direct at the same time",
                "disconnect Wi-Fi before starting WFD (keep Ethernet for internet), or use an "
                "adapter whose driver supports concurrent STA + P2P.",
            )
        return Check("iw P2P", STATUS_WARN, "Wi-Fi interfaces exist, but no P2P-device was shown", output)
    return Check("iw P2P", STATUS_WARN, "no Wi-Fi interfaces were shown", output)


# Interface types cfg80211 leaves out of combination accounting (iw lists them
# as "software interface modes"), so they never use up a slot.
_IW_UNCOUNTED_IFTYPES = frozenset({"monitor", "AP/VLAN"})
# The interface a Wi-Fi Direct session adds: P2P-client when the TV ends up as
# group owner (FluxCast asks for that with GO intent 0), P2P-GO otherwise.
_P2P_GROUP_IFTYPES = ("P2P-client", "P2P-GO")
_P2P_SLOT_CHECK = "P2P group slot"

# One "valid interface combinations" entry: ([(interface types, max)], total).
_IwCombination = tuple[list[tuple[tuple[str, ...], int]], int]


def _iw_phy_combinations(text: str) -> dict[str, list[_IwCombination]]:
    """Valid interface combinations of every wiphy in `iw phy` output.

    Keyed by phy index ("0" for "Wiphy phy0") so it lines up with the "phy#0"
    headers of `iw dev`. A wiphy that lists no combinations maps to [].
    """
    combinations: dict[str, list[_IwCombination]] = {}
    sections = re.split(r"^Wiphy\s+phy(\d+)\b.*$", text, flags=re.M)
    for index, body in zip(sections[1::2], sections[2::2]):
        parsed: list[_IwCombination] = []
        for entry in _iw_combination_entries(body):
            limits = [
                (tuple(t.strip() for t in types.split(",") if t.strip()), int(maximum))
                for types, maximum in re.findall(r"#\{([^}]*)\}\s*<=\s*(\d+)", entry)
            ]
            total = re.search(r"total\s*<=\s*(\d+)", entry)
            if limits and total:
                parsed.append((limits, int(total.group(1))))
        combinations[index] = parsed
    return combinations


def _iw_dev_interfaces(output: str) -> dict[str, list[tuple[str, str]]]:
    """(name, type) of every interface in `iw dev` output, keyed by phy index.

    A wdev without a netdev (iw prints "Unnamed/non-netdev interface", e.g. a
    P2P-device) gets the name "".
    """
    phys: dict[str, list[tuple[str, str]]] = {}
    phy: Optional[str] = None
    name: Optional[str] = None
    for line in output.splitlines():
        header = re.match(r"phy#(\d+)", line)
        if header:
            phy, name = header.group(1), None
            phys.setdefault(phy, [])
            continue
        interface = re.match(r"\s*Interface\s+(\S+)", line)
        if interface:
            name = interface.group(1)
            continue
        if re.match(r"\s*Unnamed/non-netdev interface", line):
            name = ""
            continue
        kind = re.match(r"\s*type\s+(.+?)\s*$", line)
        if kind and phy is not None and name is not None:
            phys[phy].append((name, kind.group(1)))
            name = None
    return phys


def _netdev_is_up(name: str) -> bool:
    """Whether a netdev is administratively up (IFF_UP).

    cfg80211 counts only running interfaces against the combinations, so a
    configured-but-down hotspot interface does not block anything. A wdev with
    no netdev, or one whose flags cannot be read, is assumed to be up.
    """
    if not name or "/" in name:
        return True
    try:
        with open(f"/sys/class/net/{name}/flags", encoding="ascii") as flags:
            return bool(int(flags.read().strip(), 16) & 0x1)
    except (OSError, ValueError):
        return True


def _combination_admits(combination: _IwCombination, iftypes: list[str]) -> bool:
    """Whether one combination allows this multiset of interface types at once.

    Mirrors cfg80211_iter_combinations: every type must appear in some limit,
    each limit caps the interfaces of the types it names, and total caps them
    all. #channels is not checked: the channel a Wi-Fi Direct group lands on is
    not known until the group forms.
    """
    limits, total = combination
    if len(iftypes) > total:
        return False
    if any(not any(iftype in types for types, _ in limits) for iftype in iftypes):
        return False
    return all(
        sum(1 for iftype in iftypes if iftype in types) <= maximum
        for types, maximum in limits
    )


def _format_combination(combination: _IwCombination) -> str:
    limits, total = combination
    parts = [f"#{{ {', '.join(types)} }} <= {maximum}" for types, maximum in limits]
    return ", ".join(parts + [f"total <= {total}"])


def _p2p_slot_check() -> Check:
    """Warn when the adapter has no room left for a Wi-Fi Direct group.

    A session adds a P2P-client or P2P-GO interface next to the ones already up.
    Many adapters share a single slot between AP and P2P (rtw89 lists
    `#{ AP, P2P-client, P2P-GO } <= 1`), so a running hotspot leaves none.
    NetworkManager then sits in the config state without starting GO
    negotiation, and the session times out with nothing pointing at the
    hotspot, while every other row of the report is ok.

    Adapters that cannot run a Wi-Fi connection and Wi-Fi Direct together at
    all are the `iw P2P` row's concern; this row only reports a slot taken by
    something that could be stopped.
    """
    iw = _find_binary("iw", IW_PATHS)
    if not iw:
        return Check(_P2P_SLOT_CHECK, STATUS_SKIP, "iw was not found",
                     "cannot inspect Wi-Fi interface limits")
    try:
        phy_result = _run([iw, "phy"], timeout=4.0)
        dev_result = _run([iw, "dev"], timeout=3.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check(_P2P_SLOT_CHECK, STATUS_SKIP, "could not query iw", str(exc))
    if phy_result.returncode != 0 or dev_result.returncode != 0:
        failed = phy_result if phy_result.returncode != 0 else dev_result
        return Check(_P2P_SLOT_CHECK, STATUS_SKIP, "iw failed", failed.stderr.strip())

    interfaces = _iw_dev_interfaces(dev_result.stdout)
    blocked: list[tuple[list[tuple[str, str]], list[_IwCombination]]] = []
    for phy, combinations in _iw_phy_combinations(phy_result.stdout).items():
        p2p_combinations = [
            combination for combination in combinations
            if any(group in types for types, _ in combination[0] for group in _P2P_GROUP_IFTYPES)
        ]
        if not p2p_combinations:
            continue

        def fits(iftypes: list[str]) -> bool:
            return any(
                _combination_admits(combination, iftypes + [group])
                for combination in p2p_combinations
                for group in _P2P_GROUP_IFTYPES
            )

        # Types the driver leaves out of every combination (a P2P-device on
        # some drivers) are handled outside them; counting them would make
        # every combination fail.
        listed = {iftype for combination in combinations for types, _ in combination[0] for iftype in types}
        up = [
            (name, kind) for name, kind in interfaces.get(phy, [])
            if kind not in _IW_UNCOUNTED_IFTYPES and kind in listed and _netdev_is_up(name)
        ]
        kinds = [kind for _, kind in up]
        if fits(kinds):
            return Check(_P2P_SLOT_CHECK, STATUS_OK,
                         "the Wi-Fi adapter has room for a Wi-Fi Direct group",
                         f"phy{phy}: " + "; ".join(_format_combination(c) for c in p2p_combinations))
        # The Wi-Fi connection is not something to give up for casting, and an
        # adapter that cannot add a group even next to that alone is reported
        # by the `iw P2P` row; only report a slot taken by something else.
        if not fits(["managed"] if "managed" in kinds else []):
            continue
        uplink = next((entry for entry in up if entry[1] == "managed"), None)
        others = [entry for entry in up if entry is not uplink and entry[1] != "P2P-device"]
        blocked.append((others or up, p2p_combinations))

    if not blocked:
        return Check(_P2P_SLOT_CHECK, STATUS_SKIP,
                     "no Wi-Fi adapter lists a P2P interface combination to check")

    culprits = [entry for entries, _ in blocked for entry in entries]
    listing = ", ".join(f"{name or 'unnamed'} ({kind})" for name, kind in culprits)
    limits = "; ".join(_format_combination(c) for _, combinations in blocked for c in combinations)
    hotspots = [name or "unnamed" for name, kind in culprits if kind == "AP"]
    if hotspots:
        advice = (
            f"A Wi-Fi hotspot is running on {', '.join(hotspots)}. Stop it while "
            "casting (NetworkManager hotspot: nmcli connection down <hotspot>; "
            "hostapd: stop its service), then start the cast again."
        )
    else:
        advice = "Bring these interfaces down while casting, then start the cast again."
    return Check(
        _P2P_SLOT_CHECK, STATUS_WARN,
        f"no free Wi-Fi slot for a Wi-Fi Direct group: in use by {listing}",
        f"The adapter allows only: {limits}. Without a free slot, NetworkManager "
        f"never starts Wi-Fi Direct negotiation and the cast times out. {advice}",
    )


def _subnet_conflict_check() -> Check:
    """Warn when an existing interface overlaps a Wi-Fi Direct P2P subnet.

    Wi-Fi Direct groups come up on WFD_P2P_SUBNET or WFD_NM_SHARED_SUBNET. If a
    LAN, VPN, or docker interface already occupies either range, the P2P session
    fails in a way that is hard to diagnose, so surface the overlap here. This
    is a read-only check; it never changes any interface.
    """
    name = "P2P subnet"
    if not shutil.which("ip"):
        return Check(name, STATUS_SKIP, "ip was not found", "cannot inspect interface addresses")

    try:
        result = _run(["ip", "-j", "addr"], timeout=3.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check(name, STATUS_WARN, "could not query interface addresses", str(exc))

    if result.returncode != 0:
        return Check(name, STATUS_WARN, "ip addr query failed", (result.stderr or "").strip())

    try:
        interfaces = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        return Check(name, STATUS_WARN, "could not parse ip addr output", str(exc))

    subnets = (WFD_P2P_SUBNET, WFD_NM_SHARED_SUBNET)
    conflicts = []
    clashing = set()
    for iface in interfaces:
        dev = iface.get("ifname", "?")
        # Wi-Fi Direct interfaces are expected to live on these subnets; a clash is
        # only meaningful when some *other* interface already occupies the range.
        if "p2p" in dev.lower():
            continue
        for addr in iface.get("addr_info", []):
            if addr.get("family") != "inet":
                continue
            local, prefixlen = addr.get("local"), addr.get("prefixlen")
            if local is None or prefixlen is None:
                continue
            try:
                net = ipaddress.ip_network(f"{local}/{prefixlen}", strict=False)
            except ValueError:
                continue
            overlaps = {s for s in subnets if net.overlaps(ipaddress.ip_network(s))}
            if overlaps:
                conflicts.append(f"{dev}={local}/{prefixlen}")
                clashing |= overlaps

    if conflicts:
        taken = " and ".join(s for s in subnets if s in clashing)
        return Check(
            name,
            STATUS_WARN,
            f"an existing interface overlaps the Wi-Fi Direct subnet {taken}",
            "; ".join(conflicts)
            + f"; move it off {taken} (LAN/VPN/docker) to avoid a P2P clash",
        )
    return Check(
        name,
        STATUS_OK,
        f"no interface overlaps the Wi-Fi Direct subnets {' or '.join(subnets)}",
        "",
    )


def _user_admin_groups() -> list[str]:
    """Return which of WPA_DBUS_ADMIN_GROUPS the current user belongs to."""
    gids = set(os.getgroups())
    gids.add(os.getgid())
    names: set[str] = set()
    for gid in gids:
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            continue
    return [name for name in WPA_DBUS_ADMIN_GROUPS if name in names]


def _wpa_dbus_set_check() -> Check:
    """Probe whether Properties.Set on wpa_supplicant is permitted for this user.

    FluxCast's system.d policy grants Properties.Set only to wheel/sudo so
    unprivileged accounts cannot write supplicant properties. A Set on a
    non-existent property is authoritative: AccessDenied means the bus policy
    blocks the call; InvalidArgs / No such property means the grant is live.
    """
    name = "wpa D-Bus Set"
    if not shutil.which("gdbus"):
        return Check(name, STATUS_WARN, "gdbus was not found", "cannot probe wpa_supplicant D-Bus policy")

    args = [
        "gdbus", "call", "--system",
        "--dest", "fi.w1.wpa_supplicant1",
        "--object-path", "/fi/w1/wpa_supplicant1",
        "--method", "org.freedesktop.DBus.Properties.Set",
        "fi.w1.wpa_supplicant1",
        "FluxCastDoctorProbe",
        "<'probe'>",
    ]
    try:
        result = _run(args, timeout=3.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check(name, STATUS_WARN, "could not probe wpa_supplicant D-Bus policy", str(exc))

    text = (result.stdout + result.stderr).strip()
    if "AccessDenied" in text:
        membership = _user_admin_groups()
        if membership:
            detail = (
                "Properties.Set is blocked despite admin group membership; "
                "install meta/zz-dev.fluxcast.wpa-supplicant.conf and reload dbus"
            )
        else:
            detail = (
                f"add your user to {' or '.join(WPA_DBUS_ADMIN_GROUPS)} "
                "(or re-login after usermod), then install the FluxCast D-Bus policy"
            )
        return Check(
            name,
            STATUS_WARN,
            "Properties.Set on wpa_supplicant is denied",
            detail,
        )
    if "No such property" in text or "InvalidArgs" in text:
        return Check(name, STATUS_OK, "Properties.Set on wpa_supplicant is permitted", text)
    if result.returncode != 0:
        return Check(name, STATUS_WARN, "wpa_supplicant D-Bus probe failed", text)
    return Check(name, STATUS_OK, "Properties.Set on wpa_supplicant is permitted", text)


def _supplicant_capability_check() -> Check:
    if not shutil.which("gdbus"):
        return Check("wpa_supplicant P2P", STATUS_WARN, "gdbus was not found", "cannot query system D-Bus")

    args = [
        "gdbus", "call", "--system",
        "--dest", "fi.w1.wpa_supplicant1",
        "--object-path", "/fi/w1/wpa_supplicant1",
        "--method", "org.freedesktop.DBus.Properties.Get",
        "fi.w1.wpa_supplicant1",
        "Capabilities",
    ]
    try:
        result = _run(args, timeout=3.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check("wpa_supplicant P2P", STATUS_WARN, "could not query supplicant capabilities", str(exc))

    text = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        return Check("wpa_supplicant P2P", STATUS_WARN, "supplicant capability query failed", text)
    if "p2p" in text:
        return Check("wpa_supplicant P2P", STATUS_OK, "wpa_supplicant reports P2P support", text)
    return Check("wpa_supplicant P2P", STATUS_FAIL, "wpa_supplicant does not report P2P support", text)


def _supplicant_wfd_check() -> Check:
    if not shutil.which("gdbus"):
        return Check("wpa_supplicant WFD", STATUS_WARN, "gdbus was not found", "cannot query WFDIE support")

    args = [
        "gdbus", "call", "--system",
        "--dest", "fi.w1.wpa_supplicant1",
        "--object-path", "/fi/w1/wpa_supplicant1",
        "--method", "org.freedesktop.DBus.Properties.Get",
        "fi.w1.wpa_supplicant1",
        "WFDIEs",
    ]
    try:
        result = _run(args, timeout=3.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check("wpa_supplicant WFD", STATUS_WARN, "could not query WFDIEs", str(exc))

    text = (result.stdout + result.stderr).strip()
    if result.returncode == 0:
        return Check("wpa_supplicant WFD", STATUS_OK, "wpa_supplicant accepts Wi-Fi Display IEs", text)
    return Check(
        "wpa_supplicant WFD",
        STATUS_WARN,
        "WFDIE query failed; supplicant may lack CONFIG_WIFI_DISPLAY",
        text,
    )


def _ufw_enabled() -> Optional[bool]:
    """Whether ufw is switched on, without needing root. None if unreadable.

    `ufw status` refuses to run as a normal user, so read the ENABLED line
    from ufw.conf, which ships world-readable. Not `systemctl is-active ufw`:
    the unit can be active while ufw itself is disabled.
    """
    try:
        with open("/etc/ufw/ufw.conf") as conf:
            match = re.search(r"^\s*ENABLED\s*=\s*(\w+)", conf.read(),
                              re.MULTILINE | re.IGNORECASE)
    except OSError:
        return None
    return match.group(1).lower() == "yes" if match else None


def _ufw_allow_hint() -> str:
    rules = (f"sudo ufw allow {WFD_RTSP_PORT}/tcp", *UFW_P2P_RULES)
    return "allow WFD traffic with:\n" + "\n".join(f"    {rule}" for rule in rules)


def _ufw_check() -> Optional[Check]:
    if not shutil.which("ufw"):
        return None

    try:
        result = _run(["ufw", "status"], timeout=3.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check("firewall (ufw)", STATUS_WARN, "could not query ufw status", str(exc))

    output = (result.stdout + result.stderr).strip()
    # ufw prints the root error and still exits 0, so match the text rather
    # than trusting the return code.
    if re.search(r"need to be root|permission denied", output, re.IGNORECASE):
        # Returning None here is what let #98 happen: --doctor is normally run
        # unprivileged, so the one line that would have named port 7236 left
        # the report entirely and the session just hung with no explanation.
        enabled = _ufw_enabled()
        if enabled is False:
            return Check("firewall (ufw)", STATUS_OK,
                         "ufw is installed but disabled; port not blocked",
                         "read from /etc/ufw/ufw.conf; ufw status needs root")
        detail = (f"{_ufw_allow_hint()}\n"
                  "  or check the current rules with: sudo ufw status")
        if enabled is None:
            return Check("firewall (ufw)", STATUS_WARN,
                         f"could not verify whether ufw allows port {WFD_RTSP_PORT}",
                         detail)
        return Check("firewall (ufw)", STATUS_WARN,
                     f"ufw is enabled; port {WFD_RTSP_PORT} needs root to verify",
                     detail)
    if result.returncode != 0:
        return Check("firewall (ufw)", STATUS_WARN, "ufw status query failed", output)

    if re.search(r"Status:\s*inactive", output, re.IGNORECASE):
        return Check("firewall (ufw)", STATUS_OK, "ufw is inactive; port not blocked", output)

    # Only treat the port as open when an explicit ALLOW rule covers its TCP
    # entry; a bare port match would also accept DENY/REJECT or udp-only rules.
    if re.search(rf"\b{WFD_RTSP_PORT}/tcp\b[^\n]*\bALLOW\b", output, re.IGNORECASE):
        return Check(
            "firewall (ufw)",
            STATUS_OK,
            f"ufw is active and allows port {WFD_RTSP_PORT}",
            output,
        )
    return Check(
        "firewall (ufw)",
        STATUS_WARN,
        f"ufw is active but port {WFD_RTSP_PORT} is not allowed",
        _ufw_allow_hint(),
    )


def _firewalld_active() -> Optional[bool]:
    """True/False when systemd reports firewalld active/inactive, None when it
    could not be asked (no systemctl, no systemd, timeout).

    `firewall-cmd --state` goes through Polkit too; asking systemd does not.
    """
    if not shutil.which("firewall-cmd"):
        return False
    try:
        result = _run(["systemctl", "is-active", "firewalld"], timeout=3.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    state = result.stdout.strip()
    if result.returncode == 0 and state == "active":
        return True
    if state in ("inactive", "failed"):
        return False
    return None  # e.g. "System has not been booted with systemd" on stderr


def _firewalld_check() -> Optional[Check]:
    if not shutil.which("firewall-cmd"):
        return None

    active = _firewalld_active()
    if active is None:
        # Without systemd's answer we do not know; firewalld may well be up and
        # blocking, so this must not read as a definitive "not running".
        return Check(
            "firewall (firewalld)",
            STATUS_WARN,
            "could not verify whether firewalld is running (systemctl gave no answer)",
        )
    if not active:
        return Check(
            "firewall (firewalld)",
            STATUS_OK,
            "firewalld is not running; port not blocked",
        )

    # This runs at every session start, so keep the short probe budget: a
    # Polkit-gated query just becomes "could not verify" rather than a dialog
    # the startup waits on. The session path in wfd/firewall.py, where the
    # port actually matters, waits for the prompt.
    try:
        query = _run(["firewall-cmd", f"--query-port={WFD_RTSP_PORT}/tcp"], timeout=3.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check(
            "firewall (firewalld)",
            STATUS_WARN,
            f"could not verify whether firewalld allows port {WFD_RTSP_PORT}/tcp",
            str(exc),
        )

    # `--query-port` prints `yes`/`no` (exit 0/1) for a real answer; anything
    # else — empty output, an auth error — means we could not check the port.
    # A non-zero exit is not proof the port is closed, so an auth failure must
    # never become a definitive OK-or-closed. Report "couldn't verify" instead.
    query_out = query.stdout.strip()
    if query_out == "yes":
        return Check(
            "firewall (firewalld)",
            STATUS_OK,
            f"firewalld is running and allows port {WFD_RTSP_PORT}",
            (query.stdout + query.stderr).strip(),
        )
    if query_out == "no":
        return Check(
            "firewall (firewalld)",
            STATUS_WARN,
            f"firewalld is running but port {WFD_RTSP_PORT}/tcp is closed",
            f"open it with: sudo firewall-cmd --add-port={WFD_RTSP_PORT}/tcp --permanent && sudo firewall-cmd --reload",
        )
    return Check(
        "firewall (firewalld)",
        STATUS_WARN,
        f"could not verify whether firewalld allows port {WFD_RTSP_PORT}/tcp",
        (query.stdout + query.stderr).strip(),
    )


def _firewall_check() -> Check:
    """Warn when a host firewall is active but the WFD RTSP port is closed.

    A host may run more than one front-end (e.g. ufw inactive while firewalld
    is active and blocking), so every available probe is consulted and the
    worst-case result is reported rather than the first one found.
    """
    severity = {STATUS_OK: 0, STATUS_WARN: 1, STATUS_FAIL: 2}
    results = [check for probe in (_ufw_check, _firewalld_check) if (check := probe()) is not None]
    if results:
        return max(results, key=lambda c: severity.get(c.status, 0))
    return Check(
        "firewall",
        STATUS_SKIP,
        "no supported firewall front-end detected",
        f"checked ufw and firewall-cmd; open port {WFD_RTSP_PORT}/tcp manually if a firewall blocks it",
    )


def _python_check() -> Check:
    return Check(
        "python",
        STATUS_OK,
        "runtime",
        f"{platform.python_version()} on {platform.system()} {platform.release()}",
    )


def _p2p_row_is_evidence(check: Check) -> bool:
    """Whether the `iw P2P` row proves the kernel exposes Wi-Fi Direct.

    An ok row obviously does. A warn raised for stale group interfaces does
    too: P2P-client/P2P-GO netdevs only exist on a P2P-capable kernel, so a
    leftover one still shows Wi-Fi Direct is supported (#166). Other warnings
    (iw missing, no P2P-device shown, unsupported driver) are not evidence, and
    leaving them out keeps the backend refusal behaviour unchanged.
    """
    return check.status == STATUS_OK or check.message.startswith(_LEFTOVER_GROUP_MSG)


def run_diagnostics(skip_firewall: bool = False) -> DiagnosticReport:
    firewall_check = (
        Check("firewall", STATUS_SKIP, "disabled by --wfd-no-firewall")
        if skip_firewall
        else _firewall_check()
    )
    checks = [
        _python_check(),
        _command_check("ffmpeg", "video/audio transcoding", required=True),
        _wf_recorder_check(),
        _portal_process_check(),
        _command_check("pactl", "PulseAudio/PipeWire-Pulse audio monitor detection"),
        _command_check("xrandr", "X11 monitor detection fallback"),
        _command_check("nmcli", "NetworkManager Wi-Fi Direct control"),
        _command_check(
            "dnsmasq",
            "NetworkManager P2P DHCP server",
            extra_paths=["/usr/sbin/dnsmasq"],
        ),
        _command_check("iw", "kernel Wi-Fi interface inspection", extra_paths=IW_PATHS),
        _command_check("wpa_cli", "active Wi-Fi Direct scan/control", extra_paths=WPA_CLI_PATHS),
        _command_check("gdbus", "passive wpa_supplicant D-Bus capability checks"),
        _command_check("gst-launch-1.0", "WFD GStreamer pipeline"),
        _command_check("gst-inspect-1.0", "WFD GStreamer codec inspection"),
        _portal_gst_elements_check(),
        _python_module_check("dbus_next", "WFD portal capture control plane for KDE/GNOME Wayland"),
        _optional_protocol_check("pychromecast", "pychromecast", "Chromecast/Cast protocol"),
        _optional_protocol_check("upnpclient", "upnpclient", "DLNA/UPnP protocol"),
        _ffmpeg_encoders(),
        _display_capture_check(),
        _audio_check(),
        _nmcli_check(),
        _subnet_conflict_check(),
        _iw_p2p_check(),
        _p2p_slot_check(),
        _supplicant_capability_check(),
        _supplicant_wfd_check(),
        _wpa_dbus_set_check(),
        firewall_check,
    ]

    by_name = {check.name: check for check in checks}
    network_hw_ok = (
        by_name.get("NetworkManager", Check("", STATUS_SKIP, "")).status == STATUS_OK
        or _p2p_row_is_evidence(by_name.get("iw P2P", Check("", STATUS_SKIP, "")))
    )
    media_ok = (
        by_name.get("ffmpeg encoders", Check("", STATUS_SKIP, "")).status == STATUS_OK
        and by_name.get("screen capture", Check("", STATUS_SKIP, "")).status == STATUS_OK
    )
    dnsmasq_ok = by_name.get("dnsmasq", Check("", STATUS_WARN, "")).status == STATUS_OK
    wfd_candidate = network_hw_ok and media_ok and dnsmasq_ok

    # A taken slot does not clear wfd_candidate: it is usually a hotspot that
    # can be stopped, and refusing to start over a heuristic would be worse
    # than a timeout. It must not hide behind an all-clear summary either.
    slot_blocked = by_name.get(_P2P_SLOT_CHECK, Check("", STATUS_SKIP, "")).status == STATUS_WARN
    if wfd_candidate and slot_blocked:
        summary = (
            "Miracast/WFD looks possible via NetworkManager, but the Wi-Fi "
            f"adapter has no free slot for a Wi-Fi Direct group right now; see "
            f"the '{_P2P_SLOT_CHECK}' row."
        )
    elif wfd_candidate:
        summary = (
            "Miracast/WFD looks possible via NetworkManager; raw supplicant "
            "access is optional for this backend."
        )
    elif network_hw_ok:
        summary = "Wi-Fi Direct hardware is visible, but media/capture readiness is incomplete."
    else:
        summary = "Miracast/WFD is not confirmed yet; check warn/fail rows above."
    return DiagnosticReport(checks=checks, wfd_candidate=wfd_candidate, summary=summary)


def print_report(report: DiagnosticReport) -> None:
    print("[FluxCast Doctor] System capability report")
    print(f"[FluxCast Doctor] {report.summary}")
    print()
    print(f"  {'Status':<6} {'Check':<22} Details")
    print(f"  {'-' * 6} {'-' * 22} {'-' * 42}")
    for check in report.checks:
        detail = check.detail.replace("\n", " | ")
        message = check.message
        if detail:
            message = f"{message} ({detail})"
        print(f"  {check.status:<6} {check.name:<22} {message}")
