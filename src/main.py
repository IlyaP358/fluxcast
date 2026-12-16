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
from cli import parse_args
from version import get_fluxcast_version


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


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
