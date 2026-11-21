import os
import signal
import threading
import time

from diagnostics import print_report, run_diagnostics

from .config import WFDMediaConfig, WFDNotReady
from .constants import WFD_RTSP_PORT, WFD_UIBC_PORT
from .dump import report_ts_dump
from .env import _is_hyprland_session, _is_wayland_session
from .firewall import (
    _close_wfd_firewall_port, _open_wfd_firewall_port, _warn_if_ufw_may_block,
)
from .ie import WFDPeer
from .p2p.device import (
    _set_p2p_device_name, _set_p2p_go_intent, _set_p2p_oper_channel,
)
from .p2p.nm import (
    _connect_peer, _deactivate_connection, _disconnect_device,
    _nm_p2p_device_path, _nm_p2p_uses_iwd, _wait_for_nm_activation,
)
from .p2p.peers import _scan_and_select
from .p2p.usb_dedicated import needs_dedicated_wpa
from .privileged import prime_privileged
from .p2p.wpas import (
    connect_via_wpa_supplicant, enable_wifi_display, revive_p2p_search,
    release_wpa_supplicant_connection,
)
from .probe import _active_rtsp_probe
from .rtsp.rtsp_server import WFDRTSPServer


def _cleanup_step(label: str, action) -> None:
    """Run one teardown step without letting it skip the ones after it.

    Pressing Ctrl+C again while a session is being torn down used to abort the
    rest of the cleanup, which left the P2P connection up and the GO intent
    still lowered, so the next run needed a NetworkManager restart (#86).
    """
    try:
        action()
    except KeyboardInterrupt:
        print(f"[FluxCast WFD] Interrupted during {label}; finishing cleanup anyway.")
    except Exception as exc:
        print(f"[FluxCast WFD] Cleanup step '{label}' failed: {exc}")

def start_experimental_backend(args) -> None:
    # Health watcher unparks the Extend head as soon as the GO is up and
    # SIGUSR1s FluxCast. The real handler is only installed after P2P/DHCP;
    # default SIGUSR1 terminates the process (DHCP wait never finishes).
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
    print("[FluxCast WFD] Requesting administrator access (sudo)...")
    prime_privileged()
    dedicated_p2p = bool(
        args.wfd_interface and needs_dedicated_wpa(args.wfd_interface)
    )
    if dedicated_p2p:
        print(
            "[FluxCast WFD] Dedicated P2P: skipping doctor/NM scan "
            "(find on this iface races GO Negotiation)"
        )
    else:
        report = run_diagnostics(skip_firewall=getattr(args, "wfd_no_firewall", False))
        print_report(report)
        print()

        if not report.wfd_candidate:
            raise WFDNotReady(
                "Miracast/WFD is not ready on this machine yet. "
                "Fix the warn/fail rows above, then run --wfd-scan."
            )

    monitor = None
    if not getattr(args, "wfd_test_pattern", False) and not getattr(args, "wfd_dry_run", False):
        selected_backend = getattr(args, "wfd_capture_backend", "auto")
        portal_mode = selected_backend == "portal" or (
            selected_backend == "auto" and _is_wayland_session() and not _is_hyprland_session()
        )
        if portal_mode:
            print(
                "[FluxCast WFD] Portal backend: monitor selection will be done "
                "in the desktop portal dialog."
            )
        else:
            wfd_monitor_name = getattr(args, "monitor_name", None)
            if wfd_monitor_name:
                from capture import gather_monitors
                all_monitors = gather_monitors()
                monitor = next((m for m in all_monitors if m.name == wfd_monitor_name), None)
                if monitor is None:
                    available = ", ".join(m.name for m in all_monitors) or "none"
                    raise WFDNotReady(
                        f"Monitor '{wfd_monitor_name}' not found. Available: {available}"
                    )
            else:
                from capture import prompt_monitor
                monitor = prompt_monitor()

    using_iwd = False
    if dedicated_p2p:
        # Primary STA uses NetworkManager P2P. A secondary radio must not:
        # NM scan/activate on that iface races remain-on-channel / Action TX
        # with the dedicated wpa. Peer MAC or name is required.
        selector = getattr(args, "wfd_peer", None)
        if not selector:
            raise WFDNotReady(
                "Dedicated Wi-Fi Direct requires --wfd-peer (MAC or name); "
                "NetworkManager scan is not used on this iface."
            )
        addr = selector.lower() if ":" in selector else selector
        peer = WFDPeer(address=addr, name=str(selector), source="dedicated-p2p")
        device_path = ""
        print(
            f"[FluxCast WFD] iface {args.wfd_interface}: skipping NetworkManager "
            f"P2P scan; dedicated wpa will find {addr}"
        )
    else:
        backend_probe_path = _nm_p2p_device_path(args.wfd_interface)
        if not backend_probe_path:
            raise WFDNotReady(
                "NetworkManager did not expose a Wi-Fi P2P device before scanning."
            )

        using_iwd = _nm_p2p_uses_iwd(backend_probe_path)

        if using_iwd:
            print(
                "[FluxCast WFD] NetworkManager is using IWD; "
                "P2P device naming and GO intent stay under "
                "NetworkManager/IWD control."
            )
        else:
            _set_p2p_device_name(args.wfd_interface)
            # After a group ends, this adapter cannot leave its channel
            # (nl80211 "Network is down") until P2P is toggled.
            revive_p2p_search(args.wfd_interface)
            # A Miracast sink answers a P2P probe that carries the WFD IE.
            # wifi_display stayed 0 until connect, which is after this scan,
            # so the stick never appeared in the peer list.
            enable_wifi_display(args.wfd_interface, WFD_RTSP_PORT)

        peer = _scan_and_select(
            args.wfd_interface,
            getattr(args, "wfd_peer", None),
            args.wfd_timeout,
        )

        # Refresh the device after scanning. The scan may retry for tens of
        # seconds, so the path used for the actual connection should be fresh.
        device_path = _nm_p2p_device_path(args.wfd_interface)
        if not device_path:
            raise WFDNotReady(
                "NetworkManager P2P device disappeared before connection."
            )

        using_iwd = _nm_p2p_uses_iwd(device_path)

    if getattr(args, "wfd_dry_run", False):
        if dedicated_p2p:
            print(
                f"[FluxCast WFD] dry-run dedicated P2P to {peer.address} "
                f"on {args.wfd_interface} (no NM activate)"
            )
            return
        _connect_peer(
            device_path,
            peer,
            rtsp_port=getattr(args, "wfd_rtsp_port", WFD_RTSP_PORT),
            dry_run=True,
        )
        return

    no_audio = getattr(args, "wfd_no_audio", False)
    if getattr(args, "wfd_test_pattern", False):
        if no_audio:
            print("[FluxCast WFD] Test pattern smoke mode is video-only (--wfd-no-audio).")
        else:
            print("[FluxCast WFD] Test pattern smoke mode includes AAC audio.")

    media_config = WFDMediaConfig(
        monitor=monitor,
        fps=args.fps,
        bitrate=args.bitrate,
        output_resolution=args.output_res,
        audio_device=getattr(args, "wfd_audio_device", None),
        no_audio=no_audio,
        test_pattern=getattr(args, "wfd_test_pattern", False),
        ffmpeg_stats=getattr(args, "wfd_ffmpeg_stats", False),
        source_port=getattr(args, "wfd_rtp_source_port", 19002),
        media_pipeline=getattr(args, "wfd_media_pipeline", "auto"),
        latency_log_path=getattr(args, "wfd_latency_log", None),
        capture_backend=getattr(args, "wfd_capture_backend", "auto"),
        peer_name=peer.name,
        peer_address=peer.address,
        uibc=getattr(args, "wfd_uibc", False),
        aosp_pmt_pid=getattr(args, "wfd_aosp_pmt_pid", False),
        dump_ts_path=getattr(args, "wfd_dump_ts", None),
    )
    if media_config.dump_ts_path:
        print(f"[FluxCast WFD] Dumping transmitted MPEG-TS to: {media_config.dump_ts_path}")
    if media_config.latency_log_path:
        print(f"[FluxCast WFD] Latency log file: {media_config.latency_log_path}")

    rtsp_port = getattr(args, "wfd_rtsp_port", WFD_RTSP_PORT)
    rtsp = WFDRTSPServer(
        media_config=media_config,
        port=rtsp_port,
    )
    firewall_opened = False
    uibc_firewall_opened = False
    active_path = ""
    previous_go_intent = None
    p2p_backend = getattr(args, "wfd_p2p_backend", "nm")
    wpas_data_iface = None
    try:
        # Clear stale P2P device state from previous runs before new activation.
        try:
            if device_path:
                _disconnect_device(device_path)
        except Exception:
            pass
        if not getattr(args, "wfd_no_firewall", False):
            # Open 7236 before GO/DHCP. The sink SYNs RTSP immediately after
            # DHCPACK; opening the firewall afterwards drops that first try.
            firewall_opened = _open_wfd_firewall_port(rtsp_port)
        rtsp.start()
        if dedicated_p2p:
            p2p_backend = "wpas"
        if p2p_backend == "wpas":
            # Bypasses NetworkManager's AddAndActivateConnection2 entirely -
            # see wpas.py's module docstring for why. connect_via_wpa_supplicant
            # handles GO-intent lowering internally, so it isn't done here.
            # A secondary radio that would share NM's wpa with the STA
            # needs a dedicated wpa_supplicant or groups form on the wrong phy.
            from .p2p.usb_dedicated import connect_usb_dedicated
            if dedicated_p2p:
                # Default go_intent=0 (prefer sink as GO); connect path may
                # fall back to 15. Do not force host-as-GO from session.
                go_5ghz = bool(getattr(args, "wfd_go_5ghz", False))
                env_5 = os.environ.get("FLUXCAST_WFD_GO_5GHZ", "").lower()
                if env_5 in ("1", "true", "yes", "on"):
                    go_5ghz = True
                wpas_data_iface = connect_usb_dedicated(
                    args.wfd_interface,
                    peer.address,
                    go_intent=getattr(args, "wfd_go_intent", 0),
                    rtsp_port=rtsp_port,
                    go_5ghz=go_5ghz,
                )
            else:
                wpas_data_iface = connect_via_wpa_supplicant(
                    args.wfd_interface, peer.address,
                    go_intent=getattr(args, "wfd_go_intent", 0),
                    rtsp_port=rtsp_port,
                    p2p_channel=getattr(args, "wfd_p2p_channel", None),
                )
        else:
            # Lower our GO intent before negotiation so the TV becomes the group
            # owner; most Miracast sinks only start the RTSP session in that role.
            if not using_iwd:
                previous_go_intent = _set_p2p_go_intent(
                    args.wfd_interface, getattr(args, "wfd_go_intent", 0)
                )
                p2p_channel = getattr(args, "wfd_p2p_channel", None)
                if p2p_channel is not None:
                    # NM wifi-p2p has no channel property; set OperChannel on wpa
                    # before AddAndActivateConnection2 (only applies if we are GO).
                    _set_p2p_oper_channel(args.wfd_interface, p2p_channel)
            active_path = _connect_peer(
                device_path,
                peer,
                rtsp_port=rtsp_port,
            )

            _wait_for_nm_activation(active_path)

        if not getattr(args, "wfd_no_firewall", False):
            uibc_enabled = getattr(args, "wfd_uibc", False)
            if uibc_enabled:
                uibc_firewall_opened = _open_wfd_firewall_port(WFD_UIBC_PORT)
            ufw_ports = [(rtsp_port, "RTSP")]
            if uibc_enabled:
                ufw_ports.append((WFD_UIBC_PORT, "UIBC"))
            _warn_if_ufw_may_block(ufw_ports)

        # Source-initiated RTSP (connect to sink:7236) is for TVs that
        # listen as RTSP servers. LG webOS is sink-only: it SYNs us.
        # Skip the probe on dedicated GO so we do not spend the sink's
        # ~10s post-assoc window on a connect() that always times out.
        if not dedicated_p2p:
            probe_thread = threading.Thread(
                target=_active_rtsp_probe,
                args=(rtsp, peer, media_config),
                daemon=True,
            )
            probe_thread.start()
        else:
            print(
                "[FluxCast WFD] Dedicated GO: waiting for sink-initiated RTSP "
                "(no source probe to TV:7236)"
            )
            from .p2p.usb_dedicated import watch_dedicated_rtsp_join
            threading.Thread(
                target=watch_dedicated_rtsp_join,
                kwargs={
                    "phy_iface": args.wfd_interface,
                    "peer_mac": peer.address,
                    "rtsp": rtsp,
                },
                daemon=True,
                name="wfd-rtsp-join",
            ).start()

        # SIGUSR1 = rebind desktop capture without tearing down RTSP/P2P.
        # Omarchy monitor-scale / miracast-ctl ensure-capture use this when
        # Hyprland geometry changes mid-session (eDP scale, extend reseat).
        restart_capture = threading.Event()

        def _request_capture_restart(signum, frame):  # noqa: ARG001
            print("[FluxCast WFD] SIGUSR1: capture restart requested")
            restart_capture.set()

        signal.signal(signal.SIGUSR1, _request_capture_restart)

        print("[FluxCast WFD] Waiting for TV RTSP/WFD session. Press Ctrl+C to stop.")
        print("[FluxCast WFD] Tip: kill -USR1 <pid> rebinds capture without dropping RTSP.")
        while True:
            if (
                dedicated_p2p
                and getattr(rtsp, "join_abandoned", None) is not None
                and rtsp.join_abandoned.is_set()
                and not rtsp.has_connected_client
            ):
                raise WFDNotReady(
                    "sink did not start RTSP after DHCP (STA left the GO)"
                )
            if restart_capture.is_set():
                restart_capture.clear()
                if getattr(rtsp, "any_media_restarting", lambda: False)():
                    print(
                        "[FluxCast WFD] SIGUSR1 coalesced "
                        "(capture restart already in flight)"
                    )
                    time.sleep(0.25)
                    continue
                try:
                    n = rtsp.restart_active_media()
                    print(f"[FluxCast WFD] Capture restart finished ({n} pipeline(s)).")
                except Exception as exc:
                    print(f"[FluxCast WFD] Capture restart failed: {exc}")
            time.sleep(0.25)
    except KeyboardInterrupt:
        print("\n[FluxCast WFD] Stopping WFD session...")
    finally:
        _cleanup_step("media shutdown", rtsp.stop_all_media)
        _cleanup_step("TS dump report",
                      lambda: report_ts_dump(media_config.dump_ts_path))
        _cleanup_step("RTSP server shutdown", rtsp.stop)
        if firewall_opened:
            _cleanup_step("firewall close", lambda: _close_wfd_firewall_port(rtsp_port))
        if uibc_firewall_opened:
            _cleanup_step("UIBC firewall close", lambda: _close_wfd_firewall_port(WFD_UIBC_PORT))
        if active_path:
            _cleanup_step("connection deactivate",
                          lambda: _deactivate_connection(active_path))
        if dedicated_p2p:
            from .p2p.usb_dedicated import release_usb_dedicated

            # Always restore even if connect_usb_dedicated raised before
            # returning a group iface (unmanage already happened).
            _cleanup_step(
                "dedicated P2P release",
                lambda: release_usb_dedicated(args.wfd_interface),
            )
        elif wpas_data_iface:
            _cleanup_step(
                "wpa_supplicant connection release",
                lambda: release_wpa_supplicant_connection(
                    args.wfd_interface, wpas_data_iface
                ),
            )
        if device_path:
            _cleanup_step("P2P device disconnect", lambda: _disconnect_device(device_path))
        if previous_go_intent is not None:
            _cleanup_step(
                "GO intent restore",
                lambda: _set_p2p_go_intent(
                    args.wfd_interface, previous_go_intent, restoring=True
                ),
            )
