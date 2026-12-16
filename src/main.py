"""
FluxCast entry point

Usage:
    python main.py [OPTIONS]

General Options:
    --protocol dlna|cast|wfd wfd = Miracast/Wi-Fi Display (default)
                             dlna = UPnP native screening fallback
                             cast = pychromecast (needs Chromecast built-in)
    --tray                   Launch system tray interface (no terminal needed)
    --doctor                 Print passive system capability diagnostics and exit
    --doctor-json            Print diagnostics as JSON and exit

Streaming & Encoding Options:
    --output-res WxH         Scale output (e.g. 1920x1080); default: native
    --fps N                  Frames per second (default: 30)
    --bitrate Xm             Video bitrate (default: 4M)

DLNA / Cast Options:
    --host HOST              LAN IP/address to bind and advertise in the stream URL (default: auto)
    --port PORT              HTTP server port (default: 8080)
    --discover-timeout N     Discovery timeout in seconds (default: 5)
    --transport progressive-ts|hls|live-ts
                             progressive-ts = low-latency Samsung mode (default)
                             hls = stable Samsung HLS fallback
                             live-ts = experimental MPEG-TS mode
    --capture-backend auto|wf-recorder|x11grab
                             Desktop capture backend for dlna/cast (default: auto)
    --device-name NAME       Pre-select DLNA/Cast device by friendly name
    --monitor NAME           Pre-select monitor by name for any protocol, e.g. eDP-1
    --tv-ip IP               Direct IP connection (cast protocol only)

Wi-Fi Display (Miracast) Options:
    --wfd-scan               Run active Wi-Fi Direct discovery and exit
    --wfd-peer PEER          Peer selector: index, MAC, or name
    --wfd-dry-run            Print D-Bus call without activating connection
    --wfd-test-pattern       Stream generated test video instead of the desktop
    --wfd-ffmpeg-stats       Show ffmpeg progress statistics for WFD streams
    --wfd-media-pipeline auto|ffmpeg|gst
                             RTP media sender (default: auto)
    --wfd-capture-backend auto|portal|wf-recorder|x11grab
                             Desktop capture backend for wfd (default: auto)
    --wfd-encoder x264|va    H.264 encoder for the portal backend (default: x264)
    --wfd-rate-control vbr|cbr|qvbr
                             Rate control for --wfd-encoder va (default: qvbr)
    --wfd-r2                 Try WFD R2 (wfd2_video_formats) for a better mode, e.g. 1080p60
    --wfd-latency-log PATH   Write latency/session events to JSONL log file
    --wfd-no-audio           Stream video only
    --wfd-aosp-pmt-pid       MPEG-TS tables as Android sinks expect them; for a sink
                             that connects but shows a black screen (uses ffmpeg)
    --wfd-dump-ts [PATH]     Dump the transmitted MPEG-TS and self-check it
    --wfd-audio-device DEV   Pulse/PipeWire monitor source for audio
    --wfd-rtsp-port PORT     RTSP port advertised in WFD IEs (default: 7236)
    --wfd-rtp-source-port P  Local RTP source port (default: 19002)
    --wfd-interface IFACE    Wi-Fi interface to use, e.g. wlan0
    --wfd-timeout N          Wi-Fi Direct scan timeout in seconds (default: 8)
    --wfd-go-intent 0-15     P2P group-owner intent; 0 lets the TV be the owner (default: 0)
    --wfd-monitor NAME       Deprecated alias for --monitor
"""

import argparse
import glob
import os
import signal
import socket
import time
import sys
import termios

from capture import prompt_monitor, start_capture, stop_capture
import server
from server import (
    CorsHLSRequestHandler,
    HLSRequestHandler,
    StreamServer,
    device_client_ip,
    new_session_id,
    prepare_hls_dir,
)
from version import get_fluxcast_version


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def parse_args() -> argparse.Namespace:
    version = get_fluxcast_version()
    parser = argparse.ArgumentParser(
        description=f"FluxCast — stream your Linux desktop to a Smart TV (version: {version})"
    )

    # General Options
    general = parser.add_argument_group("General Options")

    general.add_argument("--version", action="version",
                         version=f"FluxCast {version}",
                         help="Show program's version number and exit")

    general.add_argument("--protocol", default="wfd",
                         choices=["dlna", "cast", "wfd", "lan", "softap"],
                         help="Connection protocol: wfd (Miracast/Wi-Fi Direct, default), "
                              "dlna (UPnP fallback), cast (Chromecast built-in), "
                              "lan (Miracast over LAN via mDNS/SSDP/BSDP — no P2P driver needed), "
                              "softap (Miracast via hostapd soft-AP — no P2P kernel support needed)")
    general.add_argument("--tray", action="store_true",
                         help="Launch system tray interface (no terminal needed)")
    general.add_argument("--doctor", action="store_true",
                         help="Print passive system capability diagnostics and exit")
    general.add_argument("--doctor-json", action="store_true", dest="doctor_json",
                         help="Print diagnostics as JSON and exit")

    # Streaming & Encoding Options
    stream_opts = parser.add_argument_group("Streaming & Encoding Options")
    stream_opts.add_argument("--output-res", default=None, dest="output_res",
                             help="Scale output to WxH, e.g. 1920x1080 (default: native)")
    stream_opts.add_argument("--fps", type=int, default=30,
                             help="Frames per second (default: 30)")
    stream_opts.add_argument("--bitrate", default=None,
                             help="Video bitrate (default: 4M)")

    # DLNA / Cast Options
    dlna_cast = parser.add_argument_group("DLNA / Cast Options")
    dlna_cast.add_argument("--host", default=None,
                           help="LAN IP/address to bind and advertise in the stream URL (default: auto)")
    dlna_cast.add_argument("--port", type=int, default=8080,
                           help="HTTP server port (default: 8080)")
    dlna_cast.add_argument("--discover-timeout", type=int, default=5,
                           dest="discover_timeout",
                           help="Discovery timeout in seconds (default: 5)")
    dlna_cast.add_argument("--transport", default=None,
                           choices=["progressive-ts", "hls", "live-ts"],
                           help="Stream transport (default: hls for cast, progressive-ts "
                                "for dlna); live-ts is experimental")
    dlna_cast.add_argument("--capture-backend", default="auto", dest="capture_backend",
                           choices=["auto", "wf-recorder", "x11grab"],
                           help="Desktop capture backend for dlna/cast: auto (default), wf-recorder, or x11grab")
    dlna_cast.add_argument("--tv-ip", default=None, dest="tv_ip",
                           help="TV IP address (only applicable for --protocol cast)")
    dlna_cast.add_argument("--device-name", default=None, dest="device_name",
                           help="Pre-select DLNA/Cast device by friendly name (skips interactive picker)")
    dlna_cast.add_argument("--monitor", default=None, dest="monitor_name",
                           help="Pre-select monitor by name for any protocol (wfd/dlna/cast), e.g. eDP-1 (skips picker)")

    # Wi-Fi Display (Miracast) Options
    wfd = parser.add_argument_group("Wi-Fi Display (Miracast) Options")
    wfd.add_argument("--wfd-scan", action="store_true", dest="wfd_scan",
                     help="Run active Wi-Fi Direct discovery and exit")
    wfd.add_argument("--wfd-peer", default=None, dest="wfd_peer",
                     help="WFD peer selector for --protocol wfd: index, MAC, or name")
    wfd.add_argument("--wfd-dry-run", action="store_true", dest="wfd_dry_run",
                     help="Print WFD connection D-Bus call without activating it")
    wfd.add_argument("--wfd-test-pattern", action="store_true", dest="wfd_test_pattern",
                     help="For --protocol wfd, stream generated test video instead of the desktop")
    wfd.add_argument("--wfd-ffmpeg-stats", action="store_true", dest="wfd_ffmpeg_stats",
                     help="For --protocol wfd, show ffmpeg progress statistics")
    wfd.add_argument("--wfd-media-pipeline", default="auto",
                     choices=["auto", "ffmpeg", "gst"],
                     dest="wfd_media_pipeline",
                     help="For --protocol wfd, RTP media sender: auto (gst for test-pattern, ffmpeg for desktop), ffmpeg, or gst")
    wfd.add_argument("--wfd-capture-backend", default="auto", dest="wfd_capture_backend",
                     choices=["auto", "portal", "wf-recorder", "x11grab", "gst-x11"],
                     help="Desktop capture backend for --protocol wfd: auto (default), portal, "
                          "wf-recorder, x11grab, or gst-x11 (X11 capture through the GStreamer "
                          "MPEG-TS pipeline, for sinks that black-screen on the ffmpeg path)")
    wfd.add_argument("--wfd-encoder", default="x264", dest="wfd_encoder",
                     choices=["x264", "va"],
                     help="For --protocol wfd, H.264 encoder used by the portal capture "
                          "backend: x264 (default, software) or va (GPU through VA-API "
                          "vah264enc; falls back to x264 when it is not available)")
    wfd.add_argument("--wfd-rate-control", default="qvbr", dest="wfd_rate_control",
                     choices=["vbr", "cbr", "qvbr"],
                     help="For --wfd-encoder va, vah264enc rate control: qvbr (default, "
                          "constant quality up to --bitrate; keeps keyframes small), vbr "
                          "(sends only what the picture needs, up to --bitrate) or cbr "
                          "(always sends the full --bitrate)")
    wfd.add_argument("--wfd-r2", action="store_true", dest="wfd_r2",
                     help="For --protocol wfd, also ask the sink for WFD R2 formats and "
                          "negotiate H.264 through wfd2_video_formats when that unlocks a "
                          "better mode (such as 1080p60 on LG C2); otherwise stay on R1. "
                          "Off by default")
    wfd.add_argument("--wfd-latency-log", nargs="?", const="/tmp/fluxcast-wfd-latency.jsonl",
                     default=None, dest="wfd_latency_log",
                     help="For --protocol wfd, JSONL file path for latency/session logging "
                          "(default: /tmp/fluxcast-wfd-latency.jsonl)")
    wfd.add_argument("--wfd-dump-ts", nargs="?", const="/tmp/fluxcast-wfd-stream.ts",
                     default=None, dest="wfd_dump_ts",
                     help="For --protocol wfd, write the transmitted MPEG-TS to this file and "
                          "print a self-check of its PID layout, SPS/PPS and IDR cadence "
                          "(default: /tmp/fluxcast-wfd-stream.ts). Debug only, the file grows "
                          "at the stream bitrate")
    wfd.add_argument("--wfd-aosp-pmt-pid", action="store_true", dest="wfd_aosp_pmt_pid",
                     help="For --protocol wfd, write the MPEG-TS tables the way Android "
                          "sinks expect them. Use it when the session connects but the "
                          "sink shows a black screen, seen on Android TV boxes and "
                          "projectors. Uses the ffmpeg sender")
    wfd.add_argument("--wfd-no-audio", action="store_true", dest="wfd_no_audio",
                     help="For --protocol wfd, stream video only")
    wfd.add_argument("--wfd-audio-device", default=None, dest="wfd_audio_device",
                     help="Pulse/PipeWire monitor source for --protocol wfd audio")
    wfd.add_argument("--wfd-rtsp-port", type=int, default=7236, dest="wfd_rtsp_port",
                     help="RTSP port advertised in WFD IEs (default: 7236)")
    wfd.add_argument("--wfd-no-firewall", action="store_true", dest="wfd_no_firewall",
                     help="Do not auto-open the WFD RTSP port via firewalld for the "
                          "session (use if you manage the firewall yourself)")
    wfd.add_argument("--wfd-rtp-source-port", type=int, default=19002, dest="wfd_rtp_source_port",
                     help="Local RTP source port for --protocol wfd (default: 19002)")
    wfd.add_argument("--wfd-interface", default=None, dest="wfd_interface",
                     help="Wi-Fi interface to use for --wfd-scan, e.g. wlan0")
    wfd.add_argument("--wfd-timeout", type=int, default=8, dest="wfd_timeout",
                     help="Wi-Fi Direct scan timeout in seconds (default: 8)")
    wfd.add_argument("--wfd-go-intent", type=int, default=0, dest="wfd_go_intent",
                     choices=range(0, 16), metavar="0-15",
                     help="P2P group-owner intent (0-15); 0 forces the TV to be "
                          "the group owner, which most Miracast TVs require to "
                          "start the session (default: 0)")
    wfd.add_argument("--wfd-p2p-channel", type=int, default=None, dest="wfd_p2p_channel",
                     choices=[1, 6, 11],
                     help="Force the P2P group onto this 2.4GHz channel instead of "
                          "letting the driver pick (only used by --wfd-p2p-backend "
                          "wpas). Some WFD sinks only support Wi-Fi Direct on "
                          "2.4GHz, and silently never associate if the group forms "
                          "on 5GHz - GO Negotiation completes fine, but the sink "
                          "never shows up at the 802.11 level. Default: unset "
                          "(driver picks the channel).")
    wfd.add_argument("--wfd-monitor", default=None, dest="monitor_name",
                     help="Deprecated alias for --monitor, kept for compatibility")
    wfd.add_argument("--wfd-p2p-backend", default="nm", dest="wfd_p2p_backend",
                     choices=["nm", "wpas"],
                     help="How to bring up the P2P link: 'nm' uses "
                          "NetworkManager (default); 'wpas' talks to "
                          "wpa_supplicant directly instead, which exposes "
                          "controls NetworkManager's own P2P API doesn't - "
                          "notably --wfd-p2p-channel below. Also useful for "
                          "debugging P2P/WPS negotiation issues, since it "
                          "logs each step of the raw exchange. Needs the "
                          "D-Bus policy in "
                          "meta/zz-dev.fluxcast.wpa-supplicant.conf, and "
                          "falls back to sudo where the bus denies a call.")
    wfd.add_argument("--wfd-uibc", action="store_true", dest="wfd_uibc",
                     help="Experimental: accept touch/mouse input back from the "
                          "sink (TV/tablet) and inject it locally via uinput. "
                          "Off by default; requires access to /dev/uinput")

    args = parser.parse_args()

    # --bitrate defaults to None only so an explicit value can be told apart
    # from the default (#80). None must not escape this function: the DLNA and
    # Cast path hands args.bitrate straight to start_capture, which calls
    # .upper() on it, so a None default would crash every non-WFD user.
    args.bitrate_explicit = args.bitrate is not None
    if args.bitrate is None:
        args.bitrate = "4M"
    return args


# ── terminal helpers ──────────────────────────────────────────────────────────

def _save_term():
    try:
        if sys.stdin.isatty():
            return termios.tcgetattr(sys.stdin.fileno())
    except termios.error:
        pass
    return None


def _restore_term(saved) -> None:
    if saved is None:
        return
    try:
        if sys.stdin.isatty():
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved)
    except termios.error:
        pass


def _wait_for_hls_segments(required_segments: int = 2, timeout: float = 15.0) -> bool:
    # Read dynamically — prepare_hls_dir() reassigns server.HLS_DIR per session.
    hls_dir = server.HLS_DIR
    playlist = os.path.join(hls_dir, "stream.m3u8")
    start = time.monotonic()

    while time.monotonic() - start < timeout:
        segments = []
        for path in glob.glob(os.path.join(hls_dir, "stream*.ts")):
            try:
                if os.path.getsize(path) > 0:
                    segments.append(path)
            except OSError:
                pass
        if os.path.exists(playlist) and os.path.getsize(playlist) > 0:
            try:
                with open(playlist, "r", encoding="utf-8", errors="replace") as file:
                    playlist_text = file.read()
            except OSError:
                playlist_text = ""
            listed_segments = playlist_text.count(".ts")
            if listed_segments >= required_segments and len(segments) >= required_segments:
                waited = time.monotonic() - start
                print(f" ready! ({len(segments)} segments, {waited:.1f}s)")
                return True
        time.sleep(0.2)

    print(" [TIMEOUT]")
    return False


# ── main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    args = parse_args()

    print(f"[FluxCast] Version: {get_fluxcast_version()}")

    if args.transport is None:
        args.transport = "hls" if args.protocol == "cast" else "progressive-ts"

    if args.tray:
        from ui import run_tray
        run_tray()
        return

    if args.doctor or args.doctor_json:
        from diagnostics import print_report, run_diagnostics
        report = run_diagnostics(skip_firewall=getattr(args, "wfd_no_firewall", False))
        if args.doctor_json:
            print(report.to_json())
        else:
            print_report(report)
        return

    if args.wfd_scan:
        from wfd import WFDNotReady, active_scan, print_scan
        try:
            peers = active_scan(interface=args.wfd_interface, timeout=args.wfd_timeout)
        except WFDNotReady as exc:
            print(f"[FluxCast WFD] ERROR: {exc}")
            sys.exit(1)
        print_scan(peers)
        return

    if args.protocol == "wfd":
        from wfd import WFDNotReady, start_experimental_backend
        # The tray stops casts with SIGTERM; take the same cleanup path as
        # Ctrl+C so the RTSP session is torn down and the P2P group released.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            start_experimental_backend(args)
        except WFDNotReady as exc:
            print(f"[FluxCast WFD] ERROR: {exc}")
            sys.exit(1)
        return

    if args.protocol == "lan":
        from wfd import WFDNotReady
        from drivers.wfd_lan import run_lan_session
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            run_lan_session(args)
        except WFDNotReady as exc:
            print(f"[FluxCast LAN] ERROR: {exc}")
            sys.exit(1)
        return

    if args.protocol == "softap":
        from wfd import WFDNotReady
        from drivers.wfd_softap import run_softap_session
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            run_softap_session(args)
        except WFDNotReady as exc:
            print(f"[FluxCast SoftAP] ERROR: {exc}")
            sys.exit(1)
        return

    host = args.host or get_local_ip()
    session_id = new_session_id()
    prepare_hls_dir(session_id)
    if args.transport == "live-ts":
        stream_name = "live.ts"
    elif args.transport == "progressive-ts":
        stream_name = "progressive.ts"
    else:
        stream_name = "stream.m3u8"
    stream_path = f"{session_id}/{stream_name}"
    stream_url = f"http://{host}:{args.port}/{stream_path}"

    _tty_state = _save_term() # save before ffmpeg corrupts it

    ffmpeg_procs = None
    stream_server = None
    tv = None

    def shutdown(signum=None, frame=None):
        print("\n[FluxCast] Stopping…")
        if tv is not None:
            try:
                if args.protocol == "dlna":
                    from dlna import stop_cast
                    stop_cast(tv)
                else:
                    import cast as cast_backend
                    cast_backend.stop_cast(tv)
            except Exception:
                pass
        if stream_server:
            stream_server.stop()
        stop_capture(ffmpeg_procs)
        _restore_term(_tty_state)
        print("[FluxCast] Stopped. Goodbye!")
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    protocol_label = "Chromecast" if args.protocol == "cast" else "UPnP/DLNA"
    print("=" * 55)
    print(f"  FluxCast - Desktop → Smart TV via {protocol_label}")
    print("=" * 55)

    if args.monitor_name:
        from capture import gather_monitors
        all_mons = gather_monitors()
        monitor = next((m for m in all_mons if m.name == args.monitor_name), None)
        if monitor is None:
            available = ", ".join(m.name for m in all_mons) or "none"
            print(f"[FluxCast] ERROR: Monitor '{args.monitor_name}' not found. Available: {available}")
            shutdown()
    else:
        monitor = prompt_monitor()

    ffmpeg_procs = start_capture(
        monitor=monitor,
        fps=args.fps,
        bitrate=args.bitrate,
        output_resolution=args.output_res,
        backend=args.capture_backend,
    )
    print("[FluxCast] Screen capture started.")

    # HTTP server serves the HLS playlist and MPEG-TS segments from the
    # per-session directory under /tmp/fluxcast. Bind only to the advertised
    # LAN address; session prefix + client ACL are enforced in the handler.
    # Cast uses a CORS-enabled handler (Chromecast needs it for HLS); dlna keeps
    # the plain handler so its responses stay byte-identical to before.
    handler_class = CorsHLSRequestHandler if args.protocol == "cast" else HLSRequestHandler
    stream_server = StreamServer(
        host=host,
        port=args.port,
        handler_class=handler_class,
        session_id=session_id,
    )
    try:
        stream_server.start()
    except OSError as exc:
        print(
            f"[FluxCast] ERROR: Could not bind HTTP server to {host}:{args.port}: {exc}"
        )
        shutdown()
    print(f"[FluxCast] HTTP server: {stream_url}")
    print(f"[FluxCast] Session: {session_id}")
    print(f"[FluxCast] Transport: {args.transport}")

    print("[FluxCast] Waiting for HLS source to start…", end="", flush=True)
    if not _wait_for_hls_segments(required_segments=2, timeout=30.0):
        print("[FluxCast] ERROR: ffmpeg produced no playable HLS segments.")
        shutdown()
    print("[FluxCast] HLS source is producing segments ✓")

    if args.protocol == "dlna":
        from dlna import discover_devices, prompt_device, start_cast
        devices = discover_devices(timeout=args.discover_timeout)
        tv = prompt_device(devices, args.device_name)
        stream_server.allow_client(device_client_ip(tv, "dlna"))

        before_requests = stream_server.request_count
        started = start_cast(
            tv,
            stream_url,
            is_active=lambda: stream_server.request_count > before_requests,
        )
        if not started:
            shutdown()

    else:  # cast protocol
        from cast import discover_devices, connect_by_ip, prompt_device, start_cast
        if args.tv_ip:
            tv = connect_by_ip(args.tv_ip)
            stream_server.allow_client(device_client_ip(tv, "cast"))
            start_cast(tv, stream_url)
        else:
            devices = discover_devices(timeout=args.discover_timeout)
            tv = prompt_device(devices, args.device_name)
            print(f"[FluxCast] Found: {tv.cast_info.friendly_name}")
            stream_server.allow_client(device_client_ip(tv, "cast"))
            start_cast(tv, stream_url)

    print("[FluxCast] Casting started. Press Ctrl+C to stop.")
    if args.protocol == "dlna":
        from dlna import watch_playback
        watch_playback(tv)
        shutdown()
    signal.pause()


if __name__ == "__main__":
    main()
