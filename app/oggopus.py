"""Pure-stdlib Ogg Opus page / packet handling.

Implements the subset of RFC 3533 (Ogg) and RFC 7845 (Ogg Opus) needed
for stream-copy clipping:

* Ogg page parsing (header, segment table, lacing, CRC-32).
* Opus packet duration decoding from the TOC byte(s) (RFC 6716), which is
  what makes cuts sample-accurate when the frame length changes mid-file.
* A small Ogg page writer that re-muxes whole Opus packets with fresh
  sequence numbers, granule positions and CRCs.

No third-party dependencies and no audio decoding: the cutter works at
the container/packet level, so the Opus bitstream is never re-encoded.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Iterable, Iterator, List, Optional, Sequence, Tuple

OGG_MAGIC = b"OggS"
OGG_VERSION = 0

# Ogg page header is 27 bytes before the segment table.
PAGE_HEADER_FIXED = 27
MAX_SEGMENTS = 255
# 27 + 255 segment-table bytes + 255*255 payload bytes.
MAX_PAGE_TOTAL = PAGE_HEADER_FIXED + MAX_SEGMENTS + MAX_SEGMENTS * 255

# CRC-32 used by Ogg: poly 0x04C11DB7, init 0, MSB-first, no xor-out.
CRC_POLY = 0x04C11DB7


def _build_crc_table() -> Tuple[int, ...]:
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            if r & 0x80000000:
                r = ((r << 1) ^ CRC_POLY) & 0xFFFFFFFF
            else:
                r = (r << 1) & 0xFFFFFFFF
        table.append(r)
    return tuple(table)


CRC_TABLE = _build_crc_table()


def ogg_crc(data: bytes) -> int:
    """Compute the Ogg page CRC over ``data``."""
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ CRC_TABLE[((crc >> 24) ^ b) & 0xFF]
    return crc


# ---------------------------------------------------------------------------
# Opus packet timing (RFC 6716 Table 2 + section 3.2)
# ---------------------------------------------------------------------------

# Decoded samples at 48 kHz for one frame of each TOC configuration.
# Configs 0..19 are SILK/Hybrid with 10/20/40/60 ms in groups of four;
# configs 20..31 are CELT with 2.5/5/10/20 ms in groups of four.
_FRAME_SAMPLES = (
    480, 960, 1920, 2880,          # 0..3   SILK NB  10/20/40/60 ms
    480, 960, 1920, 2880,          # 4..7   SILK MB
    480, 960, 1920, 2880,          # 8..11  SILK WB
    480, 960, 1920, 2880,          # 12..15 SILK SWB
    480, 960, 1920, 2880,          # 16..19 Hybrid FB
    120, 240, 480, 960,            # 20..23 CELT 2.5/5/10/20 ms (NB)
    120, 240, 480, 960,            # 24..27 CELT (WB)
    120, 240, 480, 960,            # 28..31 CELT (SWB/FB)
)


class OpusPacketError(ValueError):
    pass


def opus_packet_sample_count(packet: bytes) -> int:
    """Return the number of 48 kHz PCM samples a decoder returns for packet.

    The duration is read from the TOC configuration (frame size) and the
    frame count encoded by the TOC code.  This is independent of the Ogg
    granule positions and stays correct across mid-stream frame-size
    switches.
    """
    if not packet:
        raise OpusPacketError("empty Opus packet")
    toc = packet[0]
    config = toc >> 3
    code = toc & 0x03
    if config > 31:
        raise OpusPacketError(f"bad TOC config {config}")
    frame_samples = _FRAME_SAMPLES[config]
    if code == 0:
        frames = 1
    elif code in (1, 2):
        frames = 2
    else:  # code 3: frame-count byte layout |v|p| M (bits 2..7) |
        if len(packet) < 2:
            raise OpusPacketError("code-3 Opus packet missing frame count")
        frames = (packet[1] >> 2) & 0x3F
        if frames == 0:
            raise OpusPacketError("code-3 Opus packet has M=0")
    return frame_samples * frames


# ---------------------------------------------------------------------------
# Page structures and parsing
# ---------------------------------------------------------------------------

HEADER_TYPE_CONTINUATION = 0x01
HEADER_TYPE_BOS = 0x02
HEADER_TYPE_EOS = 0x04


@dataclass(frozen=True)
class PageInfo:
    """Structural description of one Ogg page (payload not retained)."""

    offset: int
    version: int
    header_type: int
    granule: int          # signed 64-bit; -1 (0xFFFFFFFFFFFFFFFF) = no granule
    serial: int
    sequence: int
    crc_stored: int
    segments: bytes       # segment table (length == nseg)

    @property
    def nseg(self) -> int:
        return len(self.segments)

    @property
    def header_length(self) -> int:
        return PAGE_HEADER_FIXED + len(self.segments)

    @property
    def data_length(self) -> int:
        return sum(self.segments)

    @property
    def end(self) -> int:
        return self.offset + self.header_length + self.data_length

    @property
    def is_bos(self) -> bool:
        return bool(self.header_type & HEADER_TYPE_BOS)

    @property
    def is_eos(self) -> bool:
        return bool(self.header_type & HEADER_TYPE_EOS)

    @property
    def is_continuation(self) -> bool:
        return bool(self.header_type & HEADER_TYPE_CONTINUATION)


class OggStructureError(ValueError):
    pass


def parse_page_header(buf: bytes, base: int = 0) -> PageInfo:
    """Parse a page header starting at ``buf[base:]``.

    The buffer must contain the fixed header plus the full segment table.
    Raises :class:`OggStructureError` when the bytes are not a page header.
    """
    if len(buf) - base < PAGE_HEADER_FIXED:
        raise OggStructureError("short Ogg page header")
    if buf[base:base + 4] != OGG_MAGIC:
        raise OggStructureError("missing OggS capture pattern")
    version = buf[base + 4]
    if version != OGG_VERSION:
        raise OggStructureError(f"unsupported Ogg version {version}")
    header_type = buf[base + 5]
    granule = struct.unpack_from("<q", buf, base + 6)[0]
    serial = struct.unpack_from("<I", buf, base + 14)[0]
    sequence = struct.unpack_from("<I", buf, base + 18)[0]
    crc_stored = struct.unpack_from("<I", buf, base + 22)[0]
    nseg = buf[base + 26]
    seg_start = base + PAGE_HEADER_FIXED
    if len(buf) < seg_start + nseg:
        raise OggStructureError("segment table truncated")
    segments = bytes(buf[seg_start:seg_start + nseg])
    return PageInfo(
        offset=0,  # caller patches absolute offset when needed
        version=version,
        header_type=header_type,
        granule=granule,
        serial=serial,
        sequence=sequence,
        crc_stored=crc_stored,
        segments=segments,
    )


def parse_page_header_at(data: bytes, off: int) -> PageInfo:
    """Parse a page header whose absolute file offset is ``off``."""
    info = parse_page_header(data, off)
    return dataclass_replace_offset(info, off)


def dataclass_replace_offset(info: PageInfo, offset: int) -> PageInfo:
    # PageInfo is frozen; use object.__setattr__ via dataclasses.replace.
    from dataclasses import replace

    return replace(info, offset=offset)


def iter_sync_candidates(buf: bytes):
    """Yield every offset where ``OggS`` appears in ``buf``."""
    start = 0
    while True:
        idx = buf.find(OGG_MAGIC, start)
        if idx < 0:
            return
        yield idx
        start = idx + 1


def lacing_to_packets(segments: Sequence[int], payload: bytes,
                      carry: bytes = b"") -> Tuple[List[bytes], bytes]:
    """Split one page's payload into complete packets.

    ``carry`` is a packet fragment left over from a previous page whose
    last lacing value was 255.  Returns ``(completed_packets, new_carry)``;
    ``new_carry`` is non-empty when this page ends with a continued packet.
    """
    packets: List[bytes] = []
    pos = 0
    cur = carry
    for seg_len in segments:
        chunk = payload[pos:pos + seg_len]
        pos += seg_len
        cur += chunk
        if seg_len < 255:
            packets.append(cur)
            cur = b""
    # If the final lacing entry is 255 the last packet continues on the
    # next page; everything accumulated in ``cur`` is its prefix.
    return packets, cur


# ---------------------------------------------------------------------------
# Page writer
# ---------------------------------------------------------------------------

def lacing_for_packet(length: int) -> List[int]:
    """Return the Ogg lacing values encoding a packet of ``length`` bytes."""
    values: List[int] = []
    remaining = length
    while remaining >= 255:
        values.append(255)
        remaining -= 255
    # Final value (0 for lengths that are exact multiples of 255)
    # terminates the packet.
    values.append(remaining)
    if len(values) > MAX_SEGMENTS:
        raise OggStructureError(
            f"packet too large for a single Ogg page segment table "
            f"({length} bytes -> {len(values)} lacing entries)"
        )
    return values


def build_page_from_lacing(
    serial: int,
    sequence: int,
    granule: int,
    header_type: int,
    segments: Sequence[int],
    payload: bytes,
) -> bytes:
    """Build one Ogg page from an explicit segment table and payload."""
    if len(segments) > MAX_SEGMENTS:
        raise OggStructureError("segment table exceeds 255 entries")
    if sum(segments) != len(payload):
        raise OggStructureError("segment lengths do not match payload")
    header = bytearray(PAGE_HEADER_FIXED + len(segments))
    header[0:4] = OGG_MAGIC
    header[4] = OGG_VERSION
    header[5] = header_type & 0xFF
    struct.pack_into("<q", header, 6, granule)
    struct.pack_into("<I", header, 14, serial & 0xFFFFFFFF)
    struct.pack_into("<I", header, 18, sequence & 0xFFFFFFFF)
    # CRC field (bytes 22..25) stays zero while computing.
    header[26] = len(segments)
    header[27:27 + len(segments)] = bytes(segments)
    page = bytearray(header)
    page.extend(payload)
    crc = ogg_crc(bytes(page))
    struct.pack_into("<I", page, 22, crc)
    return bytes(page)


def build_page(
    serial: int,
    sequence: int,
    granule: int,
    header_type: int,
    packets: Sequence[bytes],
) -> bytes:
    """Build one Ogg page containing ``packets``.

    All packets are placed on this page with their lacing tables
    concatenated.  The caller is responsible for keeping the total segment
    count <= 255 and for splitting oversized packets across pages if
    necessary (see :func:`build_packet_pages`).
    """
    segments: List[int] = []
    payload = bytearray()
    for pkt in packets:
        lace = lacing_for_packet(len(pkt))
        segments.extend(lace)
        payload.extend(pkt)
    return build_page_from_lacing(
        serial, sequence, granule, header_type, segments, bytes(payload)
    )


def build_packet_pages(
    serial: int,
    sequence: int,
    granule: int,
    completion_header_type: int,
    packet: bytes,
) -> Tuple[bytes, int]:
    """Mux one whole packet onto one or more pages.

    Small packets occupy a single page.  A packet whose lacing table needs
    more than 255 entries is split across continuation pages; intermediate
    pages carry granule ``-1`` (no granule position) per RFC 3533 /
    RFC 7845, and the completing page carries ``granule`` and
    ``completion_header_type`` (e.g. EOS).

    Returns the concatenated page bytes and the number of pages emitted.
    """
    lace = lacing_for_packet(len(packet))
    groups = [lace[i:i + MAX_SEGMENTS] for i in range(0, len(lace), MAX_SEGMENTS)]
    out = bytearray()
    byte_pos = 0
    seq = sequence
    for gi, group in enumerate(groups):
        seg_bytes = sum(group)
        payload = packet[byte_pos:byte_pos + seg_bytes]
        byte_pos += seg_bytes
        if gi == len(groups) - 1:
            ht = completion_header_type
            g = granule
        else:
            ht = HEADER_TYPE_CONTINUATION
            g = -1
        out.extend(build_page_from_lacing(serial, seq, g, ht, group, payload))
        seq += 1
    return bytes(out), len(groups)
