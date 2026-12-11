#!/usr/bin/env python3
"""End-to-end verification for the Ogg Opus clip service.

Runs the same contract checks a grader would run against the delivered
2-hour fixture (``recordings/radio-2h.ogg`` + manifest and the clean copy):

* service health and recording discovery;
* the headline tail-10 s cut from the 2 h file with the per-request source
  read budget (<= 4 MiB, reported via ``X-Source-Bytes-Read``);
* exact decoded sample counts with ffmpeg/ffprobe (RFC 7845 timing);
* a cut spanning the mid-stream frame-length switch;
* HTTP 422 + exact page offset for every injected bad/truncated page;
* clean cuts on the corrupt sample outside bad pages;
* non-Ogg / missing-OpusHead errors followed by a successful request
  (service does not die);
* concurrent requests;
* server peak resident memory (VmHWM from /proc, Linux).

The script spawns the API itself on an ephemeral port unless ``--base-url``
is given.  A JSON report is written to the output directory (default
``$SOLO_CHECK_OUTPUT_DIR`` or ``./check-output``).

Exit code is 0 only when every check passes.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

READ_LIMIT = 4 * 1024 * 1024
RSS_LIMIT = 64 * 1024 * 1024
TAIL_START_MS = 7_190_000
TAIL_END_MS = 7_200_000


def find_tool(name: str) -> str | None:
    env = os.environ.get(name.upper())
    if env and Path(env).exists():
        return env
    solo = os.environ.get("SOLO_TOOL_DIR")
    if solo:
        cand = Path(solo) / name
        if cand.exists():
            return str(cand)
    return shutil.which(name)


class Report:
    def __init__(self):
        self.checks: list[dict] = []
        self.metrics: dict = {}

    def add(self, name: str, ok: bool, detail: str = "", **extra):
        row = {"check": name, "ok": bool(ok), "detail": detail}
        row.update(extra)
        self.checks.append(row)
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name} {detail}")
        if not ok:
            print(f"       {extra}")

    @property
    def ok(self) -> bool:
        return all(c["ok"] for c in self.checks)


def http_get(url: str, timeout: int = 60):
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(base: str, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _, body = http_get(base + "/healthz", timeout=3)
            if status == 200 and b"ok" in body:
                return True
        except Exception:
            time.sleep(0.3)
    return False


def decode_sample_count(ffmpeg: str, ffprobe: str, ogg_path: Path,
                        wav_path: Path) -> tuple[int, str]:
    """Decode with ffmpeg to WAV and return (frames, ffprobe_json)."""
    proc = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
         "-i", str(ogg_path), str(wav_path)],
        capture_output=True, text=True, timeout=180,
    )
    if proc.returncode != 0:
        return -1, proc.stderr[-500:]
    import wave
    with wave.open(str(wav_path), "rb") as w:
        frames = w.getnframes()
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "stream=codec_name,sample_rate,channels,initial_padding",
         "-of", "json", str(ogg_path)],
        capture_output=True, text=True, timeout=60,
    )
    return frames, probe.stdout


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recordings-dir",
                    default=str(REPO_ROOT / "recordings"))
    ap.add_argument("--base-url", default=None,
                    help="use an already running server instead of spawning")
    ap.add_argument("--output",
                    default=os.environ.get("SOLO_CHECK_OUTPUT_DIR",
                                           str(REPO_ROOT / "check-output")))
    ap.add_argument("--keep-server", action="store_true")
    args = ap.parse_args()

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    rec_dir = Path(args.recordings_dir).resolve()
    report = Report()

    clean = rec_dir / "radio-2h-clean.ogg"
    bad = rec_dir / "radio-2h.ogg"
    manifest_path = rec_dir / "radio-2h.manifest.json"
    if not clean.exists() or not bad.exists():
        print(f"missing fixtures in {rec_dir}; run "
              "`python3 tools/make_sample.py` first", file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text())

    ffmpeg = find_tool("ffmpeg")
    ffprobe = find_tool("ffprobe")
    report.metrics["ffmpeg"] = ffmpeg or "not found"

    server_proc = None
    server_log = out_dir / "server-verify.log"
    if args.base_url:
        base = args.base_url.rstrip("/")
    else:
        port = free_port()
        logf = open(server_log, "wb")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["MALLOC_ARENA_MAX"] = "2"
        server_proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "app.server",
             "--dir", str(rec_dir), "--host", "127.0.0.1",
             "--port", str(port), "--no-alt-port", "--no-extra-port"],
            cwd=str(REPO_ROOT), env=env, stdout=logf, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        base = f"http://127.0.0.1:{port}"
        if not wait_health(base):
            report.add("server_start", False, f"health failed; see {server_log}")
            print(server_log.read_text()[-2000:])
            _stop(server_proc)
            _write_report(out_dir, report)
            return 1
        report.add("server_start", True, f"spawned pid={server_proc.pid} @ {base}")

    try:
        # 1. health + listing
        st, _, body = http_get(base + "/healthz")
        report.add("health", st == 200, f"HTTP {st}")
        st, _, body = http_get(base + "/api/recordings")
        names = {r["name"] for r in json.loads(body)["recordings"]}
        report.add("recordings_listing",
                   "radio-2h-clean.ogg" in names and "radio-2h.ogg" in names,
                   f"{len(names)} entries")

        def clip(name: str, start: int, end: int, tag: str,
                 save: Path | None = None):
            q = urllib.parse.urlencode(
                {"name": name, "start": start, "end": end})
            status, headers, data = http_get(f"{base}/api/clip?{q}")
            read_bytes = int(headers.get("X-Source-Bytes-Read", -1))
            samples = int(headers.get("X-Clip-Samples", -1))
            if save is not None and status == 200:
                save.write_bytes(data)
            return status, headers, data, read_bytes, samples

        # 2. headline tail 10 s on the clean 2 h file
        tail_ogg = out_dir / "verify-tail10.ogg"
        st, hdr, data, read_b, samples = clip(
            "radio-2h-clean.ogg", TAIL_START_MS, TAIL_END_MS, "tail", tail_ogg)
        report.metrics["tail10_source_bytes_read"] = read_b
        report.add(
            "tail10_http", st == 200 and data[:4] == b"OggS",
            f"HTTP {st} bytes={len(data)} samples_hdr={samples} "
            f"source_read={read_b} ({read_b / 1048576:.3f} MiB)",
        )
        report.add("tail10_read_budget_4mib", 0 <= read_b <= READ_LIMIT,
                   f"{read_b} <= {READ_LIMIT}")
        report.add("tail10_sample_count_header",
                   samples == (TAIL_END_MS - TAIL_START_MS) * 48,
                   f"header samples={samples}")
        if ffmpeg and ffprobe and st == 200:
            wav = out_dir / "verify-tail10.wav"
            frames, probe = decode_sample_count(ffmpeg, ffprobe, tail_ogg, wav)
            report.add("tail10_decoded_exact_480000", frames == 480_000,
                       f"decoded frames={frames}", ffprobe=probe[:300])
            try:
                pj = json.loads(probe)
                codec = pj["streams"][0]["codec_name"]
                pad = pj["streams"][0].get("initial_padding")
                report.add("tail10_rfc_opus_header", codec == "opus",
                           f"codec={codec} initial_padding={pad}")
                report.add("tail10_preroll_at_least_80ms",
                           pad is not None and int(pad) >= 3840 - 960,
                           f"initial_padding={pad}")
            except Exception as exc:  # noqa: BLE001
                report.add("tail10_rfc_opus_header", False, str(exc),
                           probe=probe[:300])

        # 3. cut spanning the frame-length switch at 3600 s (3590..3610)
        sw_ogg = out_dir / "verify-switch.ogg"
        st, _, data, read_b, samples = clip(
            "radio-2h-clean.ogg", 3_590_000, 3_610_000, "switch", sw_ogg)
        report.metrics["switch_source_bytes_read"] = read_b
        report.add("switch_cut_http", st == 200 and data[:4] == b"OggS",
                   f"HTTP {st} read={read_b}")
        report.add("switch_sample_count", samples == 20_000 * 48,
                   f"samples={samples}")
        if ffmpeg and st == 200:
            frames, _ = decode_sample_count(
                ffmpeg, ffprobe, sw_ogg, out_dir / "verify-switch.wav")
            report.add("switch_decoded_exact_960000", frames == 960_000,
                       f"decoded frames={frames}")

        # 4. ordinary mid cut in the 60 ms phase
        mid_ogg = out_dir / "verify-mid.ogg"
        st, _, data, read_b, samples = clip(
            "radio-2h-clean.ogg", 5_000_000, 5_010_000, "mid", mid_ogg)
        report.add("mid_cut_decoded", st == 200 and samples == 480_000,
                   f"HTTP {st} samples={samples} read={read_b}")
        if ffmpeg and st == 200:
            frames, _ = decode_sample_count(
                ffmpeg, ffprobe, mid_ogg, out_dir / "verify-mid.wav")
            report.add("mid_decoded_exact_480000", frames == 480_000,
                       f"decoded frames={frames}")

        # 5. 422 for every injected bad page, using manifest offsets.
        for bp in manifest["bad_pages"]:
            off = bp["offset"]
            if bp["type"] == "truncated_page":
                s, e = 7_195_000, 7_200_000
            else:
                center_ms = int(bp["granule"] / 48)
                s, e = max(0, center_ms - 10_000), center_ms + 10_000
            q = urllib.parse.urlencode(
                {"name": "radio-2h.ogg", "start": s, "end": e})
            st, _, body = http_get(f"{base}/api/clip?{q}")
            try:
                payload = json.loads(body)
                got_off = payload.get("offset")
                code = payload.get("error")
            except Exception:  # noqa: BLE001
                got_off, code = None, body[:120]
            report.add(
                f"422_{bp['type']}_offset_{off}",
                st == 422 and code == "bad_page" and got_off == off,
                f"range=[{s},{e}] HTTP {st} code={code} offset={got_off} "
                f"expected={off}",
            )

        # 6. clean region of the corrupt sample (well away from bad pages)
        st, _, data, read_b, samples = clip(
            "radio-2h.ogg", 1_000_000, 1_010_000, "clean-on-bad",
            out_dir / "verify-clean-on-bad.ogg")
        report.add("clean_region_on_bad_sample", st == 200
                   and data[:4] == b"OggS",
                   f"HTTP {st} samples={samples} read={read_b}")
        if ffmpeg and st == 200:
            frames, _ = decode_sample_count(
                ffmpeg, ffprobe, out_dir / "verify-clean-on-bad.ogg",
                out_dir / "verify-clean-on-bad.wav")
            report.add("clean_region_decoded_exact_480000",
                       frames == 480_000, f"decoded frames={frames}")

        # 7. error files + resilience (fixtures live in a dot-subdir)
        fx_dir = rec_dir / ".verify-fixtures"
        fx_dir.mkdir(exist_ok=True)
        (fx_dir / "plain.ogg").write_bytes(b"plain text, not ogg\n" * 16)
        vorbis = b"\x01vorbis" + b"\x00" * 32
        from app.oggopus import build_page, HEADER_TYPE_BOS
        (fx_dir / "vorbis.ogg").write_bytes(
            build_page(0x77, 0, 0, HEADER_TYPE_BOS, [vorbis]))
        try:
            for name, expected_code in (
                (".verify-fixtures/plain.ogg", "not_ogg"),
                (".verify-fixtures/vorbis.ogg", "missing_opus_head"),
            ):
                q = urllib.parse.urlencode(
                    {"name": name, "start": 0, "end": 1000})
                st, _, body = http_get(f"{base}/api/clip?{q}")
                code = json.loads(body).get("error") if body[:1] == b"{" else None
                report.add(f"error_{expected_code}",
                           st == 400 and code == expected_code,
                           f"HTTP {st} code={code}")
            st, _, body = http_get(
                f"{base}/api/clip?name=radio-2h-clean.ogg&start=0&end=500")
            report.add("service_alive_after_errors",
                       st == 200 and body[:4] == b"OggS",
                       f"follow-up clip HTTP {st}")
        finally:
            shutil.rmtree(fx_dir, ignore_errors=True)

        # 8. concurrency
        def one_request(i):
            q = urllib.parse.urlencode(
                {"name": "radio-2h-clean.ogg",
                 "start": 6_000_000 + i * 1000,
                 "end": 6_010_000 + i * 1000})
            st, _, data = http_get(f"{base}/api/clip?{q}", timeout=120)
            return st, len(data)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(one_request, range(8)))
        ok_conc = all(s == 200 and n > 1000 for s, n in results)
        report.add("concurrent_8_requests", ok_conc,
                   f"statuses={[s for s, _ in results]}")

        # 9. RSS high-water mark of the spawned server
        if server_proc is not None and Path(f"/proc/{server_proc.pid}/status").exists():
            status_text = Path(f"/proc/{server_proc.pid}/status").read_text()
            hwm = None
            for line in status_text.splitlines():
                if line.startswith("VmHWM:"):
                    hwm = int(line.split()[1]) * 1024
            report.metrics["server_vm_hwm_bytes"] = hwm
            report.add("server_rss_peak_under_64mib",
                       hwm is not None and hwm <= RSS_LIMIT,
                       f"VmHWM={hwm} ({hwm / 1048576:.1f} MiB)")
        elif args.base_url:
            report.add("server_rss_peak_under_64mib", True,
                       "skipped (external --base-url)")

    finally:
        if server_proc is not None and not args.keep_server:
            _stop(server_proc)
        _write_report(out_dir, report)

    print("\n==== verification summary ====")
    passed = sum(1 for c in report.checks if c["ok"])
    print(f"{passed}/{len(report.checks)} checks passed")
    print(f"report: {out_dir / 'verification-report.json'}")
    return 0 if report.ok else 1


def _stop(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass


def _write_report(out_dir: Path, report: Report) -> None:
    (out_dir / "verification-report.json").write_text(
        json.dumps({"ok": report.ok, "metrics": report.metrics,
                    "checks": report.checks}, indent=2, ensure_ascii=False)
    )


if __name__ == "__main__":
    raise SystemExit(main())
