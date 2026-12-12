import glob
import os
import shutil
import subprocess
import time

from ..config import WFDNotReady
from ..wf_recorder import find_wf_recorder
from ..encoding import (
    _bitrate_to_kbits, _calculate_gop, _fit_inside, _kbits_to_bitrate_text, _letterbox_vf,
    _effective_kbits, _parse_resolution, _vbv_bufsize, _x264_threads,
)
from ..env import _detect_audio_monitor
from ..modes import _h264_level_for_mode
from ..net import _ffmpeg_sender_args


def _va_render_node() -> str | None:
    """First DRM render node we can open, for wf-recorder's VA-API encoder."""
    for node in sorted(glob.glob("/dev/dri/renderD*")):
        if os.access(node, os.R_OK | os.W_OK):
            return node
    return None


def _vaapi_level(level: str) -> str:
    """h264_vaapi takes "4" / "4.1" style level names; ours are "4.0" / "4.1"."""
    return level[:-2] if level.endswith(".0") else level


class WlrootsMixin:
    def _start_desktop_wf_recorder(self) -> None:
        if self.config.encoder == "va":
            device = _va_render_node()
            if device is None:
                print("[FluxCast WFD Media] No usable /dev/dri/renderD* node; falling back to x264.")
            else:
                try:
                    self._start_desktop_wf_recorder_impl(va_device=device)
                    return
                except WFDNotReady as exc:
                    print(f"[FluxCast WFD Media] VA-API capture failed ({exc}); falling back to x264.")
        self._start_desktop_wf_recorder_impl(va_device=None)

    def _start_desktop_wf_recorder_impl(self, va_device: str | None) -> None:
        wf_recorder = find_wf_recorder()
        if not wf_recorder:
            raise WFDNotReady("wf-recorder is required for WFD desktop streaming.")

        monitor = self.config.monitor
        if monitor is None:
            raise WFDNotReady("wf-recorder backend requires a selected monitor.")
        src_res = f"{monitor.width}x{monitor.height}"
        out_res = self.config.output_resolution or src_res
        audio_monitor = self.config.audio_device or _detect_audio_monitor()
        gop = _calculate_gop(self.config)
        parsed_out = _parse_resolution(out_res) or (monitor.width, monitor.height)
        requested_kbits = _bitrate_to_kbits(self.config.bitrate)
        effective_kbits = _effective_kbits(
            self.config, requested_kbits, parsed_out[0], parsed_out[1])
        effective_bitrate = _kbits_to_bitrate_text(effective_kbits)
        if effective_kbits > requested_kbits:
            print(
                "[FluxCast WFD Media] Raising bitrate for desktop clarity: "
                f"{self.config.bitrate} -> {effective_bitrate}"
            )

        if va_device:
            # wf-recorder encodes on the GPU: the compositor's dmabuf goes straight
            # to scale_vaapi/pad_vaapi and h264_vaapi, so the CPU only muxes and
            # encodes audio. Same letterboxing as _letterbox_vf, on VA surfaces.
            out_w, out_h = parsed_out
            fit_w, fit_h = _fit_inside(monitor.width, monitor.height, out_w, out_h)
            if (fit_w, fit_h) == (out_w, out_h):
                vf = f"scale_vaapi=w={out_w}:h={out_h}:format=nv12"
            else:
                # Pad while the surface is still RGB: pad_vaapi on NV12 leaves the
                # chroma of the bars at zero, which the TV shows as green.
                vf = (f"scale_vaapi=w={fit_w}:h={fit_h},"
                      f"pad_vaapi=w={out_w}:h={out_h}:"
                      f"x={(out_w - fit_w) // 2}:y={(out_h - fit_h) // 2}:color=black,"
                      "scale_vaapi=format=nv12")
            profile = "high" if self.config.h264_profile == "high" else "constrained_baseline"
            wf_cmd = [
                wf_recorder,
                "-y",
                "-D",
                "-r", str(self.config.fps),
                "-o", monitor.name,
                "-c", "h264_vaapi",
                "-d", va_device,
                "-F", vf,
                "-p", f"profile={profile}",
                "-p", f"level={_vaapi_level(_h264_level_for_mode(self.config))}",
                "-p", "rc_mode=CBR",
                "-p", f"b={effective_bitrate}",
                "-p", f"maxrate={effective_bitrate}",
                "-p", f"bufsize={_vbv_bufsize(effective_bitrate, self.config)}",
                "-p", f"g={gop}",
                "-p", "bf=0",
                "-p", "async_depth=1",
                "-p", "aud=1",
                "-m", "nut",
                "-f", "/dev/stdout",
            ]
        else:
            wf_cmd = [
                wf_recorder,
                "-y",
                "-D",
                "-r", str(self.config.fps),
                "-o", monitor.name,
                "-c", "rawvideo",
                "-m", "nut",
                "-p", "pix_fmt=yuv420p",
                "-f", "/dev/stdout",
            ]

        ffmpeg_cmd = [
            *_ffmpeg_sender_args(self.config.ffmpeg_stats),
            "-fflags", "+genpts",
            "-thread_queue_size", "1024",
            "-f", "nut",
            "-i", "pipe:0",
        ]

        if not self.config.no_audio:
            ffmpeg_cmd += [
                "-thread_queue_size", "1024",
                "-f", "pulse",
                "-i", audio_monitor,
                "-map", "0:v:0",
                "-map", "1:a:0",
            ]
        else:
            ffmpeg_cmd += ["-map", "0:v:0"]

        if va_device:
            # Already H.264 from the GPU. dump_extra repeats SPS/PPS on keyframes,
            # so a sink that joins late (or drops a packet) can still decode.
            ffmpeg_cmd += ["-c:v", "copy", "-bsf:v", "dump_extra=freq=keyframe"]
        elif out_res == src_res:
            ffmpeg_cmd += ["-vf", "format=yuv420p"]
        else:
            ffmpeg_cmd += ["-vf", _letterbox_vf(out_res)]

        if not va_device:
            ffmpeg_cmd += [
                "-c:v", "libx264",
                "-preset", "ultrafast" if parsed_out[1] > 1080 else "veryfast",
                "-tune", "zerolatency",
                "-threads", str(_x264_threads()),
                "-profile:v", self.config.h264_profile,
                "-level:v", _h264_level_for_mode(self.config),
                "-pix_fmt", "yuv420p",
                "-r", str(self.config.fps),
                "-g", str(gop),
                "-keyint_min", str(gop),
                "-sc_threshold", "0",
                "-bf", "0",
                "-b:v", effective_bitrate,
                "-maxrate", effective_bitrate,
                "-bufsize", _vbv_bufsize(effective_bitrate, self.config),
                "-x264-params", "repeat-headers=1:aud=1",
            ]

        if not self.config.no_audio:
            ffmpeg_cmd += [
                "-af", "aresample=async=1",
                "-c:a", "aac",
                "-profile:a", "aac_low",
                "-b:a", "128k",
                "-ac", "2",
                "-ar", "48000",
                "-streamid", "1:4352",
            ]

        ffmpeg_cmd += self._common_output_args()

        print(f"[FluxCast WFD Media] Capturing screen : {monitor.name} ({src_res})")
        if va_device:
            print(f"[FluxCast WFD Media] Video encoder   : h264_vaapi (VA-API on {va_device})")
        if not self.config.no_audio:
            print(f"[FluxCast WFD Media] Capturing audio  : {audio_monitor}")
        if out_res != src_res:
            print(f"[FluxCast WFD Media] Scaling output  : {out_res}")
        print(
            f"[FluxCast WFD Media] RTP target      : "
            f"{self.tv_ip}:{self.sink_rtp_port} from local port {self.config.source_port}"
        )

        wf_proc = subprocess.Popen(wf_cmd, stdout=subprocess.PIPE, stderr=None)
        if wf_proc.stdout is None:
            wf_proc.kill()
            raise WFDNotReady("wf-recorder did not expose stdout.")

        ffmpeg_proc = subprocess.Popen(ffmpeg_cmd, stdin=wf_proc.stdout, stderr=None)
        wf_proc.stdout.close()
        time.sleep(1.0)

        if wf_proc.poll() is not None:
            ffmpeg_proc.terminate()
            raise WFDNotReady("wf-recorder exited immediately during WFD streaming.")
        if ffmpeg_proc.poll() is not None:
            wf_proc.terminate()
            raise WFDNotReady("ffmpeg exited immediately during WFD streaming.")

        self.processes = [wf_proc, ffmpeg_proc]
