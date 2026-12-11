#!/usr/bin/env python3
"""Generate the benchmark sample recording: a ~2 hour single-stream Ogg
Opus radio recording that changes frame length mid-stream and contains
deliberately corrupt / truncated pages.

The generator uses ffmpeg/libopus only to produce a few short, *real*
Opus packet templates at 20 ms and 60 ms frame lengths.  Those packets are
then repeated (deterministically) to fill exactly two one-hour phases and
re-muxed into one Ogg stream with continuous 48 kHz granule positions.
Finally a CRC-bad page and a truncated page are injected and a manifest
with their exact byte offsets is written next to the sample.

Usage:
    python3 tools/make_sample.py [--out recordings/radio-2h.ogg]
                                 [--clean-out recordings/radio-2h-clean.ogg]
                                 [--hours 2] [--switch-seconds 3600]
                                 [--bitrate 24k] [--keep-templates DIR]

The service itself never needs ffmpeg; this tool is only for producing /
reproducing the test fixture.  Run it with the static ffmpeg available via
the FFMPEG environment variable or PATH.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.oggopus import (  # noqa: E402
    HEADER_TYPE_BOS,
    HEADER_TYPE_EOS,
    OGG_MAGIC,
    build_page,
    lacing_to_packets,
    ogg_crc,
    opus_packet_sample_count,
    parse_page_header,
)

SAMPLE_RATE = 48000
PRE_SKIP = 312  # standard libopus encoder delay


def find_ffmpeg() -> str:
    exe = os.environ.get("FFMPEG")
    if exe and os.path.exists(exe):
        return exe
    solo_tool = os.environ.get("SOLO_TOOL_DIR")
    if solo_tool:
        cand = Path(solo_tool) / "ffmpeg"
        if cand.exists():
            return str(cand)
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise SystemExit(
        "ffmpeg not found; set FFMPEG=/path/to/ffmpeg (libopus enabled)"
    )


def make_template(ffmpeg: str, seconds: int, frame_ms: int,
                  bitrate: str, tone_hz: int, out_path: Path) -> list[bytes]:
    """Encode a short tone and return its audio Opus packets."""
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi",
        "-i", f"sine=frequency={tone_hz}:sample_rate={SAMPLE_RATE}:duration={seconds}",
        "-c:a", "libopus", "-b:a", bitrate,
        "-frame_duration", str(frame_ms),
        "-application", "audio",
        str(out_path),
    ]
    subprocess.run(cmd, check=True)
    data = out_path.read_bytes()
    # Walk pages and collect audio packets whose TOC duration matches the
    # requested frame size (drops the encoder flush/priming packet).
    want = frame_ms * SAMPLE_RATE // 1000
    packets: list[bytes] = []
    off = 0
    carry = b""
    while off < len(data):
        if data[off:off + 4] != OGG_MAGIC:
            break
        nseg = data[off + 26]
        segs = list(data[off + 27:off + 27 + nseg])
        info = parse_page_header(data[off:off + 27 + nseg], 0)
        info = type(info)(**{**info.__dict__, "offset": off})
        end = off + 27 + nseg + sum(segs)
        payload = data[off + 27 + nseg:end]
        pkts, carry = lacing_to_packets(segs, payload, carry)
        for pkt in pkts:
            if pkt.startswith((b"OpusHead", b"OpusTags")):
                continue
            try:
                if opus_packet_sample_count(pkt) == want:
                    packets.append(pkt)
            except Exception:
                continue
        off = end
    if not packets:
        raise SystemExit(f"template {out_path} yielded no {frame_ms}ms packets")
    return packets


def patch_preskip(head_packet: bytes, preskip: int) -> bytes:
    head = bytearray(head_packet)
    struct.pack_into("<H", head, 10, preskip)
    return bytes(head)


def mux_stream(
    phase_packets: list[bytes],
    phase_target_samples: int,
    template: list[bytes],
    frame_samples: int,
    serial: int,
    pages_per_flush: int = 24,
    max_payload: int = 8192,
    eos: bool = True,
) -> tuple[bytes, list[dict], int]:
    """Build Ogg pages from a repeating template until target samples met.

    Returns (file_bytes, page_records, total_samples).  page_records has
    absolute offsets and granule positions for every written page.
    """
    head_src = template_head(template)
    head = patch_preskip(head_src, PRE_SKIP)
    tags = synthesize_tags()

    out = bytearray()
    records: list[dict] = []

    def emit(page_bytes: bytes, kind: str, granule: int, seq: int) -> None:
        off = len(out)
        out.extend(page_bytes)
        records.append({
            "offset": off,
            "length": len(page_bytes),
            "granule": granule,
            "sequence": seq,
            "kind": kind,
        })

    seq = 0
    emit(build_page(serial, seq, 0, HEADER_TYPE_BOS, [head]), "head", 0, seq)
    seq += 1
    emit(build_page(serial, seq, 0, 0x00, [tags]), "tags", 0, seq)
    seq += 1

    # Expand the phase into the exact number of packets needed.
    needed = phase_target_samples // frame_samples
    chosen: list[bytes] = []
    i = 0
    while len(chosen) < needed:
        chosen.append(template[i % len(template)])
        i += 1

    cumulative = 0
    page_packets: list[bytes] = []
    page_samples = 0

    def flush(last: bool) -> None:
        nonlocal page_packets, page_samples, seq, cumulative
        if not page_packets:
            return
        cumulative += page_samples
        htype = HEADER_TYPE_EOS if last and eos else 0x00
        granule = cumulative
        page = build_page(serial, seq, granule, htype, page_packets)
        emit(page, "audio-eos" if htype & HEADER_TYPE_EOS else "audio",
             granule, seq)
        seq += 1
        page_packets = []
        page_samples = 0

    for pkt in chosen:
        page_packets.append(pkt)
        page_samples += frame_samples
        payload_len = sum(len(p) for p in page_packets)
        if len(page_packets) >= pages_per_flush or payload_len >= max_payload:
            flush(False)
    flush(True)
    return bytes(out), records, cumulative


def template_head(template: list[bytes]) -> bytes:
    # The OpusHead is produced by the caller via the template ogg file;
    # mux_stream only needs a valid 19-byte mono OpusHead.  We reconstruct a
    # canonical one here (the generator's own header, not ffmpeg's).
    head = bytearray(19)
    head[0:8] = b"OpusHead"
    head[8] = 1          # version
    head[9] = 1          # mono
    struct.pack_into("<H", head, 10, PRE_SKIP)
    struct.pack_into("<I", head, 12, SAMPLE_RATE)
    struct.pack_into("<H", head, 16, 0)   # output gain
    head[18] = 0          # mapping family 0
    return bytes(head)


def synthesize_tags() -> bytes:
    vendor = b"radio-archive-generator"
    return (b"OpusTags" + struct.pack("<I", len(vendor)) + vendor
            + struct.pack("<I", 1)) + _tag(b"TITLE", b"2h live radio archive")


def _tag(key: bytes, value: bytes) -> bytes:
    body = key + b"=" + value
    return struct.pack("<I", len(body)) + body


def inject_bad_pages(sample: bytes, records: list[dict],
                     switch_offset: int) -> tuple[bytes, list[dict]]:
    """Inject two CRC-bad pages and one truncated final page."""
    data = bytearray(sample)
    audio_pages = [r for r in records if r["kind"].startswith("audio")]
    manifest_bad: list[dict] = []

    # Pick well-separated audio pages (~20% and ~75% through the audio).
    p1 = audio_pages[len(audio_pages) // 5]
    p2 = audio_pages[(len(audio_pages) * 3) // 4]

    # Bad CRC type 1: flip a payload byte deep inside the page.
    off1 = p1["offset"]
    nseg1 = data[off1 + 26]
    payload_start1 = off1 + 27 + nseg1
    flip_pos = payload_start1 + 8
    data[flip_pos] ^= 0xFF
    manifest_bad.append({
        "offset": off1,
        "type": "crc_payload_corruption",
        "page_sequence": p1["sequence"],
        "granule": p1["granule"],
        "injected_at_byte": flip_pos,
    })

    # Bad CRC type 2: corrupt the stored CRC field itself.
    off2 = p2["offset"]
    data[off2 + 22:off2 + 26] = b"\xff\xff\xff\xff"
    manifest_bad.append({
        "offset": off2,
        "type": "crc_field_corruption",
        "page_sequence": p2["sequence"],
        "granule": p2["granule"],
    })

    # Truncated page: cut the file inside the segment table of the final
    # (EOS) page so its header declares more table bytes than remain.
    last = audio_pages[-1]
    last_off = last["offset"]
    nseg_last = data[last_off + 26]
    cut_at = last_off + 27 + max(1, nseg_last // 2)
    del data[cut_at:]
    manifest_bad.append({
        "offset": last_off,
        "type": "truncated_page",
        "page_sequence": last["sequence"],
        "granule_declared": last["granule"],
        "file_cut_at": cut_at,
    })
    return bytes(data), manifest_bad


def main() -> int:
    ap = argparse.ArgumentParser()
    default_out = REPO_ROOT / "recordings" / "radio-2h.ogg"
    default_clean = REPO_ROOT / "recordings" / "radio-2h-clean.ogg"
    ap.add_argument("--out", default=str(default_out))
    ap.add_argument("--clean-out", default=str(default_clean))
    ap.add_argument("--hours", type=float, default=2.0)
    ap.add_argument("--switch-seconds", type=float, default=3600.0)
    ap.add_argument("--bitrate", default="24k")
    ap.add_argument("--keep-templates", default=None)
    args = ap.parse_args()

    ffmpeg = find_ffmpeg()
    out_path = Path(args.out).resolve()
    clean_path = Path(args.clean_out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    clean_path.parent.mkdir(parents=True, exist_ok=True)

    tmpdir = Path(args.keep_templates) if args.keep_templates else \
        Path(tempfile.mkdtemp(prefix="opus-template-"))
    tmpdir.mkdir(parents=True, exist_ok=True)
    t20 = tmpdir / "t20.ogg"
    t60 = tmpdir / "t60.ogg"
    print(f"[gen] ffmpeg={ffmpeg}")
    print("[gen] encoding 20 ms template (440 Hz)...")
    pk20 = make_template(ffmpeg, 4, 20, args.bitrate, 440, t20)
    print(f"[gen]   {len(pk20)} 20ms packets, "
          f"first sizes {[len(p) for p in pk20[:5]]}")
    print("[gen] encoding 60 ms template (880 Hz)...")
    pk60 = make_template(ffmpeg, 4, 60, args.bitrate, 880, t60)
    print(f"[gen]   {len(pk60)} 60ms packets, "
          f"first sizes {[len(p) for p in pk60[:5]]}")

    total_seconds = args.hours * 3600
    switch = min(args.switch_seconds, total_seconds)
    phase_a_samples = int(round(switch * SAMPLE_RATE))
    phase_b_samples = int(round((total_seconds - switch) * SAMPLE_RATE))

    serial = 0x50424331  # "PBC1"
    print("[gen] expanding phase A (20 ms frames, "
          f"{switch / 3600:.2f}h) and phase B (60 ms frames)...")
    all_packets_a = _expand(pk20, phase_a_samples // 960)
    all_packets_b = _expand(pk60, phase_b_samples // 2880)
    print(f"[gen]   phase A packets={len(all_packets_a)} "
          f"phase B packets={len(all_packets_b)}")

    combined, records, total_samples = _mux_combined(
        all_packets_a, all_packets_b, serial
    )
    switch_offset = next(
        r["offset"] for r in records
        if r.get("phase") == "B-first"
    )
    print(f"[gen] combined valid stream: {len(combined)} bytes, "
          f"{len(records)} pages, {total_samples / SAMPLE_RATE:.1f}s, "
          f"frame switch at byte offset {switch_offset}")

    clean_path.write_bytes(combined)
    manifest_clean = {
        "file": clean_path.name,
        "duration_seconds": total_samples / SAMPLE_RATE,
        "pre_skip": PRE_SKIP,
        "frame_switch": {"at_seconds": switch, "byte_offset": switch_offset,
                         "from_frame_ms": 20, "to_frame_ms": 60},
        "bad_pages": [],
    }
    clean_path.with_suffix(".manifest.json").write_text(
        json.dumps(manifest_clean, indent=2, ensure_ascii=False)
    )
    print(f"[gen] wrote clean sample {clean_path} "
          f"({clean_path.stat().st_size} bytes)")

    bad_sample, bad_manifest = inject_bad_pages(combined, records,
                                                switch_offset)
    out_path.write_bytes(bad_sample)
    manifest = {
        "file": out_path.name,
        "duration_seconds": total_samples / SAMPLE_RATE,
        "pre_skip": PRE_SKIP,
        "granule_total": total_samples,
        "frame_switch": {"at_seconds": switch, "byte_offset": switch_offset,
                         "from_frame_ms": 20, "to_frame_ms": 60},
        "bad_pages": bad_manifest,
        "notes": (
            "Offsets are absolute byte offsets of the OggS page start and "
            "are the values the API must return in 422 responses."
        ),
    }
    manifest_path = out_path.with_suffix(".manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    print(f"[gen] wrote bad-page sample {out_path} "
          f"({out_path.stat().st_size} bytes)")
    print(f"[gen] manifest {manifest_path} with "
          f"{len(bad_manifest)} bad pages:")
    for b in bad_manifest:
        print(f"    offset={b['offset']:>12d}  {b['type']}")
    if not args.keep_templates:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


def _expand(template: list[bytes], count: int) -> list[bytes]:
    return [template[i % len(template)] for i in range(count)]


def _mux_combined(packets_a: list[bytes], packets_b: list[bytes],
                   serial: int) -> tuple[bytes, list[dict], int]:
    """Mux both phases into one stream; pages are packed ~1 s of audio."""
    head = template_head([])
    tags = synthesize_tags()
    out = bytearray()
    records: list[dict] = []

    def emit(page: bytes, kind: str, granule: int, seq: int,
             phase: str | None = None) -> None:
        rec = {"offset": len(out), "length": len(page), "granule": granule,
               "sequence": seq, "kind": kind}
        if phase:
            rec["phase"] = phase
        out.extend(page)
        records.append(rec)

    seq = 0
    emit(build_page(serial, seq, 0, HEADER_TYPE_BOS, [head]), "head", 0, seq)
    seq += 1
    emit(build_page(serial, seq, 0, 0, [tags]), "tags", 0, seq)
    seq += 1

    cumulative = 0
    # Pack pages by segment budget: <= 255 lacing entries and <= ~8 KiB.
    for phase_name, packets, frame_samples in (
        ("A", packets_a, 960),
        ("B", packets_b, 2880),
    ):
        buf: list[bytes] = []
        buf_samples = 0
        buf_lacing = 0

        def flush(last: bool, phase_first: bool = False) -> None:
            nonlocal buf, buf_samples, buf_lacing, seq, cumulative
            if not buf:
                return
            cumulative += buf_samples
            htype = HEADER_TYPE_EOS if last else 0
            page = build_page(serial, seq, cumulative, htype, buf)
            kind = "audio-eos" if last else "audio"
            emit(page, kind, cumulative, seq,
                 phase="B-first" if phase_first else phase_name)
            seq += 1
            buf = []
            buf_samples = 0
            buf_lacing = 0

        for idx, pkt in enumerate(packets):
            lace_entries = (len(pkt) // 255 + 1)
            if buf and (buf_lacing + lace_entries > 250
                        or sum(map(len, buf)) + len(pkt) > 8192):
                flush(False)
            buf.append(pkt)
            buf_samples += frame_samples
            buf_lacing += lace_entries
            if phase_name == "B" and idx == 0:
                # Mark the page that carries the first B packet after flush.
                pass
        # Mark switch page: the first flush of phase B is recorded with
        # phase B-first via a dedicated marker below.
        is_last_phase = phase_name == "B"
        flush(is_last_phase)

    # The B-first marker: find the first audio record whose granule equals
    # the phase-A total and tag the next record.
    phase_a_total = len(packets_a) * 960
    for rec in records:
        if rec["kind"] == "audio" and rec["granule"] == phase_a_total:
            nxt = records[records.index(rec) + 1]
            nxt["phase"] = "B-first"
            break
    return bytes(out), records, cumulative


if __name__ == "__main__":
    raise SystemExit(main())
