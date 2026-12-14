"""Decide a sink's audio codec from what it advertised in M3.

A sink that advertises LPCM and no AAC plays LPCM only: the WFD spec allows that,
and LG WebOS and EZCast/MiraScreen screens do it. The muxer already speaks the
LPCM wire format, so the decision here is only which codec to negotiate.
"""

from .constants import WFD_AUDIO_AAC, WFD_AUDIO_LPCM_48K

NO_AUDIO = "none"


def advertised_lpcm_only(audio_codecs: str) -> bool:
    """True when the sink advertised LPCM without AAC."""
    caps = audio_codecs.upper()
    return bool(caps.strip()) and "AAC" not in caps and "LPCM" in caps


def uses_lpcm(audio_codecs: str, peer_name: str) -> bool:
    """Microsoft adapters always take LPCM; other sinks take it when LPCM-only."""
    return "microsoft" in peer_name.lower() or advertised_lpcm_only(audio_codecs)


def sink_audio_format(audio_codecs: str, peer_name: str, no_audio: bool) -> str:
    """The wfd_audio_codecs value to answer with."""
    if no_audio:
        return NO_AUDIO
    return WFD_AUDIO_LPCM_48K if uses_lpcm(audio_codecs, peer_name) else WFD_AUDIO_AAC


def drops_to_video_only(audio_codecs: str, no_audio: bool) -> bool:
    """True when the sink advertised neither AAC nor LPCM, so no audio can be sent."""
    caps = audio_codecs.upper()
    return bool(caps.strip()) and not no_audio and "AAC" not in caps and "LPCM" not in caps
