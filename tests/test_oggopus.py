"""Unit tests for the pure-Python Ogg/Opus core."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.oggopus import (  # noqa: E402
    HEADER_TYPE_BOS,
    HEADER_TYPE_EOS,
    OGG_MAGIC,
    build_page,
    lacing_for_packet,
    lacing_to_packets,
    ogg_crc,
    opus_packet_sample_count,
    parse_page_header,
)


class TestOpusTiming(unittest.TestCase):
    def test_single_frame_durations(self):
        # code 0, one frame; configs map to RFC 6716 frame sizes at 48k.
        self.assertEqual(opus_packet_sample_count(bytes([0x00])), 480)    # 10ms
        self.assertEqual(opus_packet_sample_count(bytes([0x08])), 960)    # cfg1 20ms
        self.assertEqual(opus_packet_sample_count(bytes([0x18])), 2880)  # cfg3 60ms
        self.assertEqual(opus_packet_sample_count(bytes([0xF8])), 960)     # cfg31 20ms CELT
        self.assertEqual(opus_packet_sample_count(bytes([0xE0])), 120)    # cfg28 2.5ms

    def test_multi_frame_codes(self):
        toc20 = 0xF8  # config31, code0
        self.assertEqual(opus_packet_sample_count(bytes([toc20]) + b"x"), 960)
        self.assertEqual(opus_packet_sample_count(bytes([0xF9])), 1920)  # code1 -> 2 frames
        self.assertEqual(opus_packet_sample_count(bytes([0xFA])), 1920)  # code2 -> 2 frames
        # code3: byte1 = |v|p| M(6 bits) | ; M=4 -> (4<<2)=0x10
        # TOC config31 (20ms) + code3 -> 0xF8|0x03 = 0xFB
        self.assertEqual(opus_packet_sample_count(bytes([0xFB, 0x10])), 4 * 960)
        # M=48 max for 2.5 ms config 28 (toc=0xE0|3=0xE3); count byte M<<2.
        self.assertEqual(
            opus_packet_sample_count(bytes([0xE3, 48 << 2])),
            48 * 120,
        )

    def test_frame_switch_changes_sample_count(self):
        # A stream switching 20 ms -> 60 ms frames must count differently.
        p20 = bytes([0xF8]) + b"\x00" * 30
        p60 = bytes([0x18]) + b"\x00" * 30
        self.assertEqual(opus_packet_sample_count(p20), 960)
        self.assertEqual(opus_packet_sample_count(p60), 2880)


class TestLacing(unittest.TestCase):
    def test_lacing_lengths(self):
        self.assertEqual(lacing_for_packet(0), [0])
        self.assertEqual(lacing_for_packet(19), [19])
        self.assertEqual(lacing_for_packet(300), [255, 45])
        self.assertEqual(lacing_for_packet(255), [255, 0])
        self.assertEqual(lacing_for_packet(510), [255, 255, 0])
        # A packet of exactly 255*255 bytes needs 255 full segments plus a
        # zero terminator (256 lacing entries), which cannot share one page.
        with self.assertRaises(Exception):
            lacing_for_packet(65025)

    def test_roundtrip_packets(self):
        packets = [b"OpusHead" + bytes(range(11)), b"x" * 300, b"", b"y" * 255]
        segs = []
        payload = bytearray()
        for p in packets:
            lace = lacing_for_packet(len(p))
            segs.extend(lace)
            payload.extend(p)
        out, carry = lacing_to_packets(segs, bytes(payload))
        self.assertEqual(out, packets)
        self.assertEqual(carry, b"")


class TestPageWriter(unittest.TestCase):
    def test_build_and_parse_page_crc(self):
        page = build_page(0x12345678, 7, 12345, HEADER_TYPE_BOS,
                          [b"OpusHead" + b"\x01\x01" + b"\x00" * 12])
        self.assertEqual(page[:4], OGG_MAGIC)
        self.assertEqual(page[4], 0)
        info = parse_page_header(page, 0)
        self.assertEqual(info.offset, 0)
        self.assertEqual(info.serial, 0x12345678)
        self.assertEqual(info.sequence, 7)
        self.assertEqual(info.granule, 12345)
        self.assertTrue(info.is_bos)
        # CRC field must validate.
        zeroed = page[:22] + b"\x00\x00\x00\x00" + page[26:]
        self.assertEqual(ogg_crc(zeroed), info.crc_stored)

    def test_eos_granule_signed(self):
        page = build_page(1, 2, -1, HEADER_TYPE_EOS, [b"\x00"])
        info = parse_page_header(page, 0)
        self.assertEqual(info.granule, -1)
        self.assertTrue(info.is_eos)

    def test_multi_packet_page(self):
        pkts = [bytes([0xF8]) + b"\xaa" * 100 for _ in range(10)]
        page = build_page(9, 0, 9600, 0, pkts)
        info = parse_page_header(page, 0)
        payload = page[info.header_length:info.end]
        out, carry = lacing_to_packets(info.segments, payload)
        self.assertEqual(out, pkts)
        self.assertEqual(carry, b"")


if __name__ == "__main__":
    unittest.main(verbosity=2)
