"""The audio codec a sink is offered, from what it advertised in M3."""

import unittest

from src.wfd.audio import (
    advertised_lpcm_only,
    drops_to_video_only,
    sink_audio_format,
    uses_lpcm,
)
from src.wfd.constants import WFD_AUDIO_AAC, WFD_AUDIO_LPCM_48K

LG_CAPS = "LPCM 00000002 00"
AAC_CAPS = "AAC 00000001 00"
BOTH_CAPS = "AAC 00000001 00,LPCM 00000002 00"


class AudioRoutingTest(unittest.TestCase):
    def test_sink_text_carries_a_second_lpcm_entry(self):
        self.assertTrue(advertised_lpcm_only(LG_CAPS))
        self.assertFalse(advertised_lpcm_only(AAC_CAPS))
        self.assertFalse(advertised_lpcm_only(BOTH_CAPS))
        self.assertFalse(advertised_lpcm_only(""))

    def test_lpcm_only_sinks_use_lpcm_whatever_their_name(self):
        for peer in ("LGE WebOS TV", "EZCast", "MiraScreen"):
            self.assertTrue(uses_lpcm(LG_CAPS, peer), peer)
            self.assertEqual(sink_audio_format(LG_CAPS, peer, False), WFD_AUDIO_LPCM_48K)

    def test_microsoft_adapters_keep_lpcm(self):
        self.assertTrue(uses_lpcm(AAC_CAPS, "Microsoft Wireless Display Adapter"))
        self.assertEqual(
            sink_audio_format(AAC_CAPS, "Microsoft Wireless Display Adapter", False),
            WFD_AUDIO_LPCM_48K,
        )

    def test_aac_sinks_keep_aac(self):
        self.assertFalse(uses_lpcm(AAC_CAPS, "Samsung TV"))
        self.assertEqual(sink_audio_format(AAC_CAPS, "Samsung TV", False), WFD_AUDIO_AAC)

    def test_other_codecs_and_no_audio_still_fall_back_to_video_only(self):
        self.assertTrue(drops_to_video_only("AC3 00000004 00", False))
        self.assertFalse(drops_to_video_only(LG_CAPS, False))
        self.assertFalse(drops_to_video_only("", False))
        self.assertFalse(drops_to_video_only("AC3 00000004 00", True))
        self.assertEqual(sink_audio_format("AC3 00000004 00", "X", True), "none")


if __name__ == "__main__":
    unittest.main()
