import argparse

from version import get_fluxcast_version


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
