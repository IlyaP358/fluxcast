import shutil
import subprocess
from typing import Optional

from capture.portal_capture import PortalCaptureSession, close_portal_capture
from ..config import WFDMediaConfig, WFDNotReady
from ..env import _is_hyprland_session, _is_wayland_session, _wfd_capture_backend_order
from ..gst import _gst_wfd_sender_available
from ..net import _interface_for_ip, _netdev_tx_bytes, _rtp_url
from ..outputs import monitor_fingerprint
from .portal import PortalMixin
from .testpattern import TestPatternMixin
from .wlroots import WlrootsMixin
from .x11 import X11Mixin




class WFDMediaPipeline(TestPatternMixin, PortalMixin, X11Mixin, WlrootsMixin):
    def __init__(
        self,
        config: WFDMediaConfig,
        tv_ip: str,
        local_ip: str,
        sink_rtp_port: int,
    ) -> None:
        self.config = config
        self.tv_ip = tv_ip
        self.local_ip = local_ip
        self.sink_rtp_port = sink_rtp_port
        self.processes: list[subprocess.Popen[bytes]] = []
        self.tx_interface: Optional[str] = None
        self.tx_baseline: Optional[int] = None
        self.portal_session: Optional[PortalCaptureSession] = None
        self._portal_gst_cmd: Optional[list[str]] = None
        self._portal_pw_fd: Optional[int] = None
        self._idr_write_fd: Optional[int] = None
        self._lpcm_muxer = None   # WFDLPCMMuxer instance for Microsoft adapter
        # True while restart_video() is swapping capture/encode processes.
        # RTSP keepalive/health probes skip hard-fail while this is set.
        self.restarting: bool = False
        # Single-flight gate for restart_video (SIGUSR1 + impairment + health).
        import threading as _threading

        self._restart_lock = _threading.Lock()
        self._restart_generation = 0
        # When set (e.g. "vaapi"), mid-session rebind stays on that pipe engine
        # instead of re-running dmabuf→vaapi→cpu fallback.
        self._restart_engine_lock: Optional[str] = None
        # Output geometry when desktop capture last (re)bound. A compositor
        # reload/reseat can leave senders alive while feeding black frames;
        # health probes compare live geometry to this fingerprint.
        self.capture_geometry_fp: Optional[str] = None

    def start(self) -> None:
        if self.processes:
            return

        self.tx_interface = _interface_for_ip(self.local_ip)
        self.tx_baseline = _netdev_tx_bytes(self.tx_interface)

        requested_pipeline = self.config.media_pipeline
        pipeline = requested_pipeline
        if pipeline == "auto":
            pipeline = "gst" if self.config.test_pattern and _gst_wfd_sender_available() else "ffmpeg"
        # mpegtsmux has no way to set the PSI version_number, so the AOSP
        # layout is only reachable through ffmpeg (#84).
        if self.config.aosp_pmt_pid and pipeline == "gst":
            if requested_pipeline == "auto":
                print("[FluxCast WFD Media] AOSP TS layout requested; using the ffmpeg sender "
                      "(mpegtsmux cannot set the PAT/PMT version).")
                pipeline = "ffmpeg"
            else:
                print("[FluxCast WFD Media] WARNING --wfd-media-pipeline gst cannot set the "
                      "PAT/PMT version to AOSP's 1; the sink may ignore the tables.")

        if pipeline == "gst":
            if not self.config.test_pattern:
                raise WFDNotReady("GStreamer WFD sender is currently implemented for --wfd-test-pattern only.")
            try:
                self._start_gst_test_pattern()
            except WFDNotReady:
                if requested_pipeline == "auto":
                    print("[FluxCast WFD Media] GStreamer sender failed to start; falling back to ffmpeg.")
                    self._start_test_pattern()
                else:
                    raise
        elif self.config.test_pattern:
            self._start_test_pattern()
        else:
            self._start_desktop()
        self.remember_capture_geometry()

    def capture_monitor_name(self) -> Optional[str]:
        mon = self.config.monitor
        if mon is None:
            return None
        name = getattr(mon, "name", None)
        return str(name) if name else None

    def remember_capture_geometry(self) -> None:
        """Snapshot output geometry for the captured monitor after bind."""
        name = self.capture_monitor_name()
        if not name:
            return
        self.capture_geometry_fp = monitor_fingerprint(name)

    def capture_geometry_drifted(self) -> bool:
        """True when the captured output moved/resized since bind."""
        if not self.capture_geometry_fp:
            return False
        name = self.capture_monitor_name()
        if not name:
            return False
        current = monitor_fingerprint(name)
        if current is None:
            # Probe failed or output missing — force rebind to recover.
            return True
        return current != self.capture_geometry_fp

    def tx_summary(self) -> str:
        current = _netdev_tx_bytes(self.tx_interface)
        if self.tx_baseline is None or current is None:
            return "tx=unknown"
        delta = max(0, current - self.tx_baseline)
        return f"tx+{delta // 1024} KiB on {self.tx_interface}"

    def stop(self) -> None:
        for proc in self.processes:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)
        self.processes.clear()
        if self._lpcm_muxer is not None:
            self._lpcm_muxer.stop()
            self._lpcm_muxer = None
        for attr in ("_lpcm_video_fd", "_lpcm_audio_fd"):
            fd = getattr(self, attr, None)
            if fd is not None:
                try:
                    import os as _os

                    _os.close(fd)
                except OSError:
                    pass
                setattr(self, attr, None)
        close_portal_capture(self.portal_session)
        self.portal_session = None
        idr_fd = getattr(self, "_idr_write_fd", None)
        if idr_fd is not None:
            try:
                import os as _os

                _os.close(idr_fd)
            except OSError:
                pass
            self._idr_write_fd = None

    def request_idr_frame(self) -> None:
        """Ask an encoder for an IDR when it registered a control fd.

        Wi-Fi Display wfd_idr_request is one I-frame in the open stream.
        The portal gst-launch path does not register a fd, so this is a
        no-op there and the next natural IDR is the recovery.
        """
        import os as _os

        fd = getattr(self, "_idr_write_fd", None)
        if fd is None:
            print(
                "[FluxCast WFD Media] IDR request has no encoder control",
                flush=True,
            )
            return
        try:
            _os.write(fd, b"k")
        except OSError as exc:
            print(f"[FluxCast WFD Media] IDR request write failed: {exc}", flush=True)
            return
        print("[FluxCast WFD Media] IDR requested on vah264enc", flush=True)

    def _kill_orphan_wf_recorders(self) -> None:
        """Best-effort: reap capture orphans left after a failed rebind."""
        import os as _os
        import signal as _signal
        import subprocess as _sp

        tracked = {proc.pid for proc in self.processes if proc.pid}
        mon = self.capture_monitor_name() or ""
        patterns = (
            ("wf-recorder", ("/dev/stdout", "-f /dev/stdout", mon)),
            ("ffmpeg", ("h264_vaapi", "libx264", "pipe:0")),
            ("pw-cat", ("miracast.monitor", "fluxcast-wfd-capture")),
        )
        for proc_name, needles in patterns:
            try:
                out = _sp.check_output(["pgrep", "-a", proc_name], text=True)
            except Exception:
                continue
            for line in out.splitlines():
                parts = line.split(None, 1)
                if not parts:
                    continue
                try:
                    pid = int(parts[0])
                except ValueError:
                    continue
                if pid in tracked or pid == _os.getpid():
                    continue
                cmd = parts[1] if len(parts) > 1 else ""
                if not any(n and n in cmd for n in needles):
                    continue
                try:
                    _os.kill(pid, _signal.SIGTERM)
                except ProcessLookupError:
                    continue
                try:
                    _os.waitpid(pid, _os.WNOHANG)
                except ChildProcessError:
                    pass

    def restart_video(self) -> None:
        """Restart capture/encode while leaving the RTSP session intact.

        Portal GStreamer path can respawn from the retained PipeWire fd.
        Desktop backends (wf-recorder/x11/…) tear down and re-launch the
        sender so output geometry changes (scale, extend reseat) do not
        leave a hollow RTSP session with dead capture PIDs.

        Concurrent callers (SIGUSR1, VIDEO_STALL, link-watch, buffer-pool)
        coalesce on a single-flight lock.
        """
        import os as _os_env
        import time as _time

        if not self._restart_lock.acquire(blocking=False):
            print(
                "[FluxCast WFD Media] Capture restart coalesced "
                "(already in flight)",
                flush=True,
            )
            return

        self.restarting = True
        self._restart_generation += 1
        gen = self._restart_generation
        # Hold encode.rate across the rebind and one GOP after it. wf-recorder
        # reopens the encoder in place when that file changes, which splices
        # a new rate into the middle of a GOP.
        self._hold_encode_rate(30.0)
        try:
            if self._portal_gst_cmd is not None and self._portal_pw_fd is not None:
                for proc in self.processes:
                    if proc.poll() is None:
                        proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1)
                self.processes.clear()
                new_proc = subprocess.Popen(
                    self._portal_gst_cmd,
                    stderr=None,
                    pass_fds=(self._portal_pw_fd,),
                )
                self.processes = [new_proc]
                print("[FluxCast WFD Media] Pipeline restarted for IDR request.")
                return

            # Desktop / hollow recovery: rebuild even when senders already exited
            # (pause-capture kills wf-recorder/ffmpeg from outside).
            for proc in self.processes:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1)
            self.processes.clear()
            if self._lpcm_muxer is not None:
                self._lpcm_muxer.stop()
                self._lpcm_muxer = None
            for attr in ("_lpcm_video_fd", "_lpcm_audio_fd"):
                fd = getattr(self, attr, None)
                if fd is not None:
                    try:
                        import os as _os

                        _os.close(fd)
                    except OSError:
                        pass
                    setattr(self, attr, None)
            self._kill_orphan_wf_recorders()
            # portal-lpcm keeps the ScreenCast session. Closing it and
            # calling Start again is what pops the share picker.
            if self.config.capture_backend != "portal-lpcm":
                close_portal_capture(self.portal_session)
                self.portal_session = None
                self._portal_gst_cmd = None
                self._portal_pw_fd = None
            # Allow the RTP source port to be rebound (LPCM muxer binds it).
            _time.sleep(0.75)
            # Reload encode knobs written by miracast-ctl before SIGUSR1.
            try:
                from ..hw_encode import apply_encode_env_file

                apply_encode_env_file()

                br = (_os_env.environ.get("FLUXCAST_WFD_BITRATE") or "").strip()
                if br:
                    self.config.bitrate = br
            except Exception as exc:
                print(f"[FluxCast WFD Media] encode.env reload skipped: {exc}")

            # Mid-session rebind engine lock:
            # - Default: if we were on DMA-BUF, lock to VAAPI *pipe* for the rest
            #   of this RTSP session (re-creating DMA after VIDEO_STALL left air
            #   TX flat / TV dark).
            # - FLUXCAST_WFD_DMABUF_STICKY=1 or pref=dmabuf: keep trying DMA
            #   across intentional SIGUSR1 encode.env rebinds — otherwise the
            #   first link-watch TX≈0 grace restart permanently abandons DMA.
            stay = (_os_env.environ.get("FLUXCAST_WFD_PIPE_STAY_VAAPI") or "1").strip().lower()
            stay_on = stay in ("1", "true", "yes", "on", "")
            sticky_env = (
                _os_env.environ.get("FLUXCAST_WFD_DMABUF_STICKY") or ""
            ).strip().lower() in ("1", "true", "yes", "on")
            try:
                from ..hw_encode import capture_encode_preference

                pref = capture_encode_preference()
            except Exception:
                pref = ""
            last_path = getattr(self, "_last_capture_path", None)
            # Prefer DMA whenever the RENDER ENGINE pref is dmabuf (QVBR or CQP).
            # Env STICKY=1 is optional reinforcement; pref alone must not fall
            # through to pipe on every SIGUSR1 or DMA never sticks.
            sticky = sticky_env or pref == "dmabuf"
            if sticky and (pref == "dmabuf" or last_path == "dmabuf"):
                # A failed DMA open used to fall through to the raw NV12
                # pipe in the same restart. That copy is what starved the
                # muxer. Retry DMA only; the next stall probes again.
                self._restart_engine_lock = "dmabuf"
                print(
                    "[FluxCast WFD Media] Mid-session rebind: DMA-BUF sticky "
                    f"(pref={pref or last_path}) — retrying DMA only",
                    flush=True,
                )
            elif pref == "dmabuf" or last_path == "dmabuf":
                self._restart_engine_lock = "vaapi"
                print(
                    "[FluxCast WFD Media] Mid-session rebind: leaving DMA-BUF "
                    "for GPU · VAAPI (pipe) after capture impairment",
                    flush=True,
                )
            elif stay_on and pref in ("vaapi", "pipe"):
                self._restart_engine_lock = "vaapi"
            elif stay_on and pref == "cpu":
                self._restart_engine_lock = "cpu"
            else:
                self._restart_engine_lock = None

            # Refresh P2P iface/IP before rebuilding the muxer — a stale
            # tx_interface / local_ip after GO flap makes RTP leave the wrong NIC.
            try:
                if self.local_ip:
                    self.tx_interface = _interface_for_ip(self.local_ip)
                    self.tx_baseline = _netdev_tx_bytes(self.tx_interface)
                    print(
                        f"[FluxCast WFD Media] RTP bind refresh: "
                        f"ip={self.local_ip} iface={self.tx_interface}",
                        flush=True,
                    )
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[FluxCast WFD Media] RTP bind refresh failed: {exc}",
                    flush=True,
                )

            self._start_desktop()
            self.remember_capture_geometry()
            print(
                f"[FluxCast WFD Media] Desktop capture pipeline restarted "
                f"(gen={gen}"
                + (
                    f", engine_lock={self._restart_engine_lock}"
                    if self._restart_engine_lock
                    else ""
                )
                + ")."
            )
        finally:
            self._restart_engine_lock = None
            self.restarting = False
            self._hold_encode_rate(self._encode_rate_gop_seconds())
            self._restart_lock.release()

    def _encode_rate_gop_seconds(self) -> float:
        fps = int(getattr(self.config, "fps", 60) or 60)
        gop = int(getattr(self.config, "gop", 60) or 60)
        if fps <= 0:
            fps = 60
        return max(1.0, gop / fps)

    def _hold_encode_rate(self, seconds: float) -> None:
        import time as _time
        from pathlib import Path

        path = Path.home() / ".local/state" / "omarchy-miracast" / "capture-rebind.until"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{int(_time.time() + seconds)}\n")
        except OSError as exc:
            print(f"[FluxCast WFD Media] encode-rate hold skipped: {exc}", flush=True)

    def _rtp_output(self) -> str:
        return _rtp_url(self.tv_ip, self.sink_rtp_port, self.config.source_port, self.local_ip)

    def _common_output_args(self) -> list[str]:
        """
        Low-latency RTP/MPEG-TS output args.
        """
        if self.config.dump_ts_path:
            # A second ffmpeg output would get its own encoder (mpeg2video), so
            # the dump would not be the stream we transmit. Only gst can tee it.
            print(
                "[FluxCast WFD TS] --wfd-dump-ts is not supported on the ffmpeg "
                "pipeline; re-run with --wfd-media-pipeline gst to capture it."
            )

        aosp_args: list[str] = []
        if self.config.aosp_pmt_pid:
            # AOSP's TSPacketizer stamps version_number=1 on PAT and PMT
            # (0xc3); ffmpeg and mpegtsmux both default to 0 (0xc1). A sink
            # that seeds its "last seen version" at 0 treats our tables as
            # already-parsed and never picks up the program (#84).
            # sdt_period only thins the SDT out, it cannot be removed.
            aosp_args = ["-tables_version", "1", "-sdt_period", "1000000"]

        return [
            "-muxdelay", "0",
            "-muxpreload", "0",
            "-flush_packets", "1",
            # WFD receivers (notably Samsung) are sensitive to MPEG-TS layout.
            # Keep PMT/video/audio PID values aligned with the working gst path!!!
            # PMT PID 0x1000, video PID 0x1011, audio PID 0x1100.
            "-mpegts_pmt_start_pid", "256" if self.config.aosp_pmt_pid else "4096",
            "-mpegts_start_pid", "4113",
            "-streamid", "0:4113",
            "-mpegts_flags", "resend_headers+pat_pmt_at_frames",
            "-pat_period", "0.1",
            "-pcr_period", "20",
            *aosp_args,
            "-f", "rtp_mpegts",
            self._rtp_output(),
        ]



    def _start_desktop(self) -> None:
        if not shutil.which("ffmpeg"):
            raise WFDNotReady("ffmpeg is required for WFD desktop streaming.")

        backends = _wfd_capture_backend_order(self.config)
        if self.config.aosp_pmt_pid and "gst-x11" in backends:
            print("[FluxCast WFD Media] WARNING the gst-x11 backend muxes with mpegtsmux, "
                  "which cannot set the PAT/PMT version to AOSP's 1.")
        errors: list[str] = []
        for idx, backend in enumerate(backends):
            try:
                if backend == "x11grab":
                    self._start_desktop_x11grab()
                elif backend == "gst-x11":
                    self._start_desktop_gst_x11()
                elif backend == "portal-lpcm":
                    self._start_desktop_portal_lpcm()
                elif backend == "portal":
                    # mpegtsmux cannot stamp the PSI version, so the AOSP
                    # layout needs ffmpeg to do the muxing (#84).
                    if self.config.aosp_pmt_pid:
                        self._start_desktop_portal_ffmpeg()
                    else:
                        self._start_desktop_portal()
                else:
                    self._start_desktop_wf_recorder()
                return
            except WFDNotReady as exc:
                errors.append(f"{backend}: {exc}")
                if idx < len(backends) - 1:
                    print(f"[FluxCast WFD Media] Backend {backend} failed, trying fallback...")
        detail = "; ".join(errors) if errors else "No usable capture backend"
        if self.config.capture_backend == "auto" and _is_wayland_session() and not _is_hyprland_session():
            detail += (
                "; KDE/GNOME Wayland desktop capture uses portal backend in this build. "
                "Install dbus-next + xdg-desktop-portal stack + gst-launch-1.0, "
                "then allow screen-share in the portal picker dialog."
            )
        raise WFDNotReady(detail)







