"""End-to-end API tests with self-contained synthetic Ogg Opus fixtures.

The fixtures use valid Ogg framing and TOC-declared Opus durations (the
planner works at packet/granule level and never decodes audio), so these
tests run with only the Python standard library.  Decode-level checks live
in tools/verify_clip.py and use the generated 2 h sample + ffmpeg.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.oggopus import HEADER_TYPE_BOS, HEADER_TYPE_EOS, OGG_MAGIC, build_page  # noqa: E402
from app.server import RecordingStore, build_server  # noqa: E402
from app.source import Recording  # noqa: E402


def opus_head(preskip: int = 312, channels: int = 1) -> bytes:
    head = bytearray(19)
    head[0:8] = b"OpusHead"
    head[8] = 1
    head[9] = channels
    import struct
    struct.pack_into("<H", head, 10, preskip)
    struct.pack_into("<I", head, 12, 48000)
    struct.pack_into("<H", head, 16, 0)
    head[18] = 0
    return bytes(head)


def opus_tags() -> bytes:
    vendor = b"test"
    return b"OpusTags" + len(vendor).to_bytes(4, "little") + vendor + \
        (0).to_bytes(4, "little")


def write_synthetic_recording(path: str, *, frames_20ms: int = 600,
                              frames_60ms: int = 100,
                              bad_page_index: int | None = None) -> list[int]:
    """Write a single-stream Ogg Opus file; return audio page offsets."""
    serial = 0xABCDEF01
    pages = [build_page(serial, 0, 0, HEADER_TYPE_BOS, [opus_head()])]
    pages.append(build_page(serial, 1, 0, 0, [opus_tags()]))
    offsets = []
    seq = 2
    granule = 0

    def add_packet(toc: int, duration: int, eos: bool = False):
        nonlocal seq, granule
        pkt = bytes([toc]) + bytes((i * 7) & 0xFF for i in range(40))
        granule += duration
        htype = HEADER_TYPE_EOS if eos else 0
        off_hint = sum(len(p) for p in pages)
        pages.append(build_page(serial, seq, granule, htype, [pkt]))
        offsets.append(off_hint)
        seq += 1

    for i in range(frames_20ms):
        add_packet(0xF8, 960)  # config31 code0 -> 20 ms
    for i in range(frames_60ms):
        add_packet(0x18, 2880, eos=(i == frames_60ms - 1))  # cfg3 -> 60 ms

    data = b"".join(pages)
    if bad_page_index is not None:
        off = offsets[bad_page_index]
        nseg = data[off + 26]
        payload_start = off + 27 + nseg
        data = data[:payload_start + 5] + bytes([data[payload_start + 5] ^ 0xFF]) \
            + data[payload_start + 6:]
    with open(path, "wb") as f:
        f.write(data)
    return offsets


class ApiTestBase(unittest.TestCase):
    server: ThreadingHTTPServer
    thread: threading.Thread
    root: str
    base: str

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="ogg-api-test-")
        write_synthetic_recording(os.path.join(cls.root, "sample.ogg"))
        offsets = write_synthetic_recording(
            os.path.join(cls.root, "bad.ogg"), bad_page_index=100
        )
        cls.bad_offset = offsets[100]
        with open(os.path.join(cls.root, "plain.ogg"), "wb") as f:
            f.write(b"not an ogg file at all\n" * 8)
        vorbis = b"\x01vorbis" + b"\x00" * 30
        with open(os.path.join(cls.root, "vorbis.ogg"), "wb") as f:
            f.write(build_page(0x111, 0, 0, HEADER_TYPE_BOS, [vorbis]))
        cls.store = RecordingStore(cls.root)
        cls.server = build_server(cls.store, "127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        shutil.rmtree(cls.root, ignore_errors=True)

    def get(self, path: str):
        req = urllib.request.Request(self.base + path)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def post_json(self, path: str, obj: dict):
        body = json.dumps(obj).encode()
        req = urllib.request.Request(
            self.base + path, data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()


class TestApi(ApiTestBase):
    def test_health(self):
        status, _, body = self.get("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

    def test_recordings_listing(self):
        status, _, body = self.get("/api/recordings")
        self.assertEqual(status, 200)
        names = {r["name"] for r in json.loads(body)["recordings"]}
        self.assertIn("sample.ogg", names)
        self.assertIn("bad.ogg", names)

    def test_clip_ok_headers_and_structure(self):
        status, headers, body = self.get(
            "/api/clip?name=sample.ogg&start=1000&end=2000")
        self.assertEqual(status, 200, body[:300])
        self.assertEqual(headers.get("Content-Type"), "audio/ogg")
        self.assertTrue(body.startswith(OGG_MAGIC))
        self.assertEqual(headers.get("X-Clip-Samples"), "48000")
        self.assertLess(int(headers.get("X-Source-Bytes-Read")), 4 * 1024 * 1024)
        # The output must itself be a parseable Ogg Opus stream with the
        # re-based pre-skip and an EOS page.
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as f:
            f.write(body)
            tmp = f.name
        try:
            with Recording(tmp, "clip.ogg") as rec:
                info = rec.probe()
                self.assertGreaterEqual(info.pre_skip, 3840 - 960)
                plan = rec.plan_clip(0, 1000)
                self.assertEqual(plan.sample_count, 48000)
        finally:
            os.unlink(tmp)

    def test_alias_params_and_post(self):
        status, _, body = self.post_json(
            "/clip", {"file": "sample.ogg", "start_ms": 500, "end_ms": 1500})
        self.assertEqual(status, 200, body[:300])
        self.assertTrue(body.startswith(OGG_MAGIC))
        status, headers, _ = self.get(
            "/cut?recording=sample.ogg&from=0&to=100")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Clip-Samples"), "4800")

    def test_bad_page_422_offset(self):
        # bad page index 100 sits in the 20ms phase (~2.08s of packets
        # after the 2 header pages); request a broad covering interval.
        status, _, body = self.get(
            "/api/clip?name=bad.ogg&start=1500&end=3000")
        self.assertEqual(status, 422, body[:300])
        payload = json.loads(body)
        self.assertEqual(payload["error"], "bad_page")
        self.assertEqual(payload["offset"], self.bad_offset)

    def test_non_ogg_and_missing_head_keep_server_alive(self):
        status, _, body = self.get("/api/clip?name=plain.ogg&start=0&end=1000")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "not_ogg")
        status, _, body = self.get("/api/clip?name=vorbis.ogg&start=0&end=1000")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "missing_opus_head")
        # Subsequent valid request works.
        status, _, body = self.get(
            "/api/clip?name=sample.ogg&start=0&end=500")
        self.assertEqual(status, 200, body[:200])
        self.assertTrue(body.startswith(OGG_MAGIC))

    def test_missing_and_invalid_params(self):
        status, _ , body = self.get("/api/clip?name=nope.ogg&start=0&end=100")
        self.assertEqual(status, 404)
        status, _, body = self.get(
            "/api/clip?name=sample.ogg&start=5000&end=1000")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "invalid_range")
        status, _, _ = self.get("/api/clip?name=sample.ogg")
        self.assertEqual(status, 400)

    def test_traversal_blocked(self):
        status, _, _ = self.get("/api/clip?name=../../../../etc/passwd&start=0&end=10")
        self.assertEqual(status, 404)

    def test_range_beyond_duration(self):
        # Synthetic fixture is 18 s (600x20ms + 100x60ms frames).
        status, _, body = self.get(
            "/api/clip?name=sample.ogg&start=0&end=99999999")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "invalid_range")
        # Service still serves valid cuts afterwards.
        status, _, body = self.get(
            "/api/clip?name=sample.ogg&start=0&end=100")
        self.assertEqual(status, 200, body[:200])

    def test_path_style_route(self):
        status, _, body = self.get(
            "/api/recordings/sample.ogg/clip?start=0&end=100")
        self.assertEqual(status, 200, body[:200])
        self.assertTrue(body.startswith(OGG_MAGIC))

    def test_root_with_clip_params(self):
        status, headers, body = self.get(
            "/?name=sample.ogg&start=0&end=100")
        self.assertEqual(status, 200, body[:200])
        self.assertTrue(body.startswith(OGG_MAGIC))
        self.assertEqual(headers.get("X-Clip-Samples"), "4800")

    def test_bare_root_is_index(self):
        status, _, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"endpoints", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
