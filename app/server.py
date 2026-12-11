"""HTTP API for lossless Ogg Opus millisecond clipping.

Run locally:

    python3 -m app.server --dir /path/to/recordings --port 8080

Inside Docker the recordings directory is provided via the
``RECORDINGS_DIR`` environment variable (default ``/data/recordings``).

The server uses only the Python standard library, is multi-threaded, and
never lets a bad recording kill the process: every request is handled in
its own thread with a catch-all error boundary.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Sequence
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .source import (
    BadPageError,
    ClipError,
    Recording,
    RecordingNotFound,
    build_clip_bytes,
)

DEFAULT_DIR_CANDIDATES = (
    os.environ.get("RECORDINGS_DIR", ""),
    "/data/recordings",
    "/data",
    "/recordings",
    "/workspace/recordings",
    os.path.join(os.getcwd(), "recordings"),
)

# Query/body parameter aliases accepted for the three core fields.
NAME_KEYS = ("name", "file", "filename", "recording", "id", "path", "src",
             "recording_name", "track")
START_KEYS = ("start", "start_ms", "startTime", "start_time", "from",
              "begin", "begin_ms", "offset_start")
END_KEYS = ("end", "end_ms", "endTime", "end_time", "to", "finish",
            "end_ms_pos", "stop")
DURATION_KEYS = ("duration", "duration_ms", "length", "dur")
TIMELINE_KEYS = ("timeline", "timebase", "coords")

CLIP_PATH_RE = re.compile(r"^/api/recordings/(?P<name>[^/]+)/clip/?$")
CLIP_PATH_RE2 = re.compile(r"^/recordings/(?P<name>[^/]+)/clip/?$")
CLIP_PATH_RE3 = re.compile(
    r"^/(?:api/)?clip/(?P<name>[^/]+)/(?P<start>\d+)/(?P<end>\d+)/?$"
)

API_INDEX = {
    "service": "ogg-opus-clip-api",
    "version": __version__,
    "description": (
        "Lossless (stream-copy) millisecond clipping of Ogg Opus "
        "recordings. Output is RFC 7845 compliant with decoder pre-roll "
        "and exact sample timing."
    ),
    "endpoints": {
        "health": "GET /healthz",
        "recordings": "GET /api/recordings",
        "clip": (
            "GET /api/clip?name=<recording>&start=<ms>&end=<ms>"
            "   (aliases: /clip, /api/cut, /cut; params start_ms/end_ms, "
            "file/recording; POST JSON also accepted)"
        ),
        "clip_path": "GET /api/recordings/<name>/clip?start=<ms>&end=<ms>",
    },
    "errors": {
        "400": "invalid parameters, non-Ogg file or missing OpusHead",
        "404": "recording not found",
        "422": "checksum-bad or truncated Ogg page inside the interval; "
               "JSON includes the page byte offset",
        "500": "unexpected server error (service keeps running)",
    },
}


def resolve_recordings_dir(explicit: str | None = None) -> str:
    if explicit:
        return os.path.abspath(explicit)
    for cand in DEFAULT_DIR_CANDIDATES:
        if cand and os.path.isdir(cand):
            return os.path.abspath(cand)
    # Fall back to the first configured candidate even if it does not exist
    # yet so the error message is stable.
    return os.path.abspath(
        os.environ.get("RECORDINGS_DIR") or "/data/recordings"
    )


class RecordingStore:
    """Read-only directory of recordings with safe name resolution."""

    def __init__(self, root: str):
        self.root = os.path.realpath(root)

    def list_names(self) -> list[str]:
        try:
            entries = sorted(os.listdir(self.root))
        except OSError:
            return []
        names = []
        for entry in entries:
            full = os.path.join(self.root, entry)
            if os.path.isfile(full):
                names.append(entry)
        return names

    def resolve(self, name: str) -> str:
        if not name or "\x00" in name:
            raise RecordingNotFound(f"unknown recording: {name!r}")
        name = unquote(name)
        # Reject absolute paths and Windows separators / traversal upfront.
        if name.startswith("/") or name.startswith("\\") or "\\" in name:
            raise RecordingNotFound(f"invalid recording name: {name!r}")
        parts = [p for p in name.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise RecordingNotFound(f"invalid recording name: {name!r}")
        rel = os.path.join(*parts) if parts else ""
        candidate = os.path.realpath(os.path.join(self.root, rel))
        if candidate != self.root and not candidate.startswith(
            self.root + os.sep
        ):
            raise RecordingNotFound(f"recording escapes volume: {name!r}")
        if not os.path.isfile(candidate):
            raise RecordingNotFound(f"recording not found: {name!r}")
        return candidate

    def list_info(self) -> list[dict]:
        result = []
        for name in self.list_names():
            path = os.path.join(self.root, name)
            item: dict = {"name": name, "size_bytes": os.path.getsize(path)}
            try:
                with Recording(path, name=name) as rec:
                    info = rec.probe()
                    item.update({
                        "codec": "opus",
                        "channels": info.channels,
                        "sample_rate": info.input_rate,
                        "pre_skip_samples": info.pre_skip,
                        "last_granule": info.last_granule,
                        "duration_ms_rfc": round(
                            max(0, info.last_granule - info.pre_skip)
                            / 48000.0 * 1000
                        ),
                    })
            except ClipError as exc:
                item.update({"codec": "unknown", "error": exc.code})
            except OSError as exc:
                item.update({"codec": "unknown", "error": str(exc)})
            result.append(item)
        return result


def parse_ms(value, field: str) -> int:
    if isinstance(value, bool):
        raise ClipError(f"invalid {field}: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    if value is None:
        raise ClipError(f"missing parameter {field}")
    text = str(value).strip()
    if text == "":
        raise ClipError(f"missing parameter {field}")
    try:
        # Accept "1234" and "1234.0".
        return int(float(text)) if "." in text or "e" in text.lower() else int(text)
    except ValueError as exc:
        raise ClipError(f"invalid millisecond value for {field}: {value!r}") from exc


class ClipHandler(BaseHTTPRequestHandler):
    server_version = "OggClipAPI/1.0"
    protocol_version = "HTTP/1.1"

    # Filled in by the server factory.
    store: RecordingStore

    # -- helpers ----------------------------------------------------------

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(
            "[%s] %s\n" % (self.log_date_time_string(), fmt % args)
        )

    def _send_json(self, status: int, payload: dict,
                   extra_headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, str(value))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error_obj(self, exc: Exception) -> None:
        if isinstance(exc, ClipError):
            status = exc.status
            payload = {
                "error": exc.code,
                "message": str(exc) or exc.code,
            }
            if exc.offset is not None:
                payload["offset"] = exc.offset
                payload["page_offset"] = exc.offset
        else:
            status = 500
            payload = {
                "error": "internal_error",
                "message": "unexpected server error",
            }
            traceback.print_exc()
        try:
            self._send_json(status, payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_params(self) -> dict:
        """Merge query string and request body (JSON or form) into dict."""
        parsed = urlparse(self.path)
        params: dict = {}
        for key, values in parse_qs(parsed.query, keep_blank_values=True).items():
            if values:
                params[key] = values[-1]
        if self.command in ("POST", "PUT", "PATCH"):
            length = int(self.headers.get("Content-Length") or 0)
            if length > 0:
                raw = self.rfile.read(min(length, 1 << 20))
                ctype = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    try:
                        obj = json.loads(raw.decode("utf-8"))
                        if isinstance(obj, dict):
                            for k, v in obj.items():
                                if v is not None:
                                    params[str(k)] = v
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        pass
                elif "application/x-www-form-urlencoded" in ctype or not ctype:
                    for key, values in parse_qs(
                        raw.decode("utf-8", "replace"),
                        keep_blank_values=True,
                    ).items():
                        if values:
                            params[key] = values[-1]
        return params

    @staticmethod
    def _pick(params: dict, keys: Sequence[str]) -> object | None:
        for key in keys:
            if key in params and params[key] is not None and params[key] != "":
                return params[key]
        return None

    # -- routing ----------------------------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods",
                         "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Requested-With")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        try:
            self._route()
        except Exception as exc:  # noqa: BLE001
            self._send_error_obj(exc)

    def do_GET(self) -> None:  # noqa: N802
        self._safe_route()

    def do_POST(self) -> None:  # noqa: N802
        self._safe_route()

    def _safe_route(self) -> None:
        try:
            self._route()
        except Exception as exc:  # noqa: BLE001
            self._send_error_obj(exc)

    def _route(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        # Normalize duplicate slashes lightly (but keep name paths intact).
        if path != "/" and "//" in path:
            path = re.sub(r"/+", "/", path)

        if path in ("/healthz", "/health", "/ready", "/api/health"):
            self._send_json(200, {
                "status": "ok",
                "service": "ogg-opus-clip-api",
                "version": __version__,
                "recordings_dir": self.store.root,
            })
            return

        # Convenience: a clip query on the bare root still works, e.g.
        # GET /?name=x.ogg&start=0&end=1000
        if path == "/":
            root_params = self._read_params()
            if self._pick(root_params, NAME_KEYS) and (
                self._pick(root_params, END_KEYS)
                or self._pick(root_params, DURATION_KEYS)
            ):
                self._handle_clip(root_params)
                return

        if path in ("/", "/api", "/api/", "/index", "/api/index"):
            if (self.headers.get("Accept") or "").lower().find("text/html") >= 0:
                self._send_html_index()
            else:
                self._send_json(200, API_INDEX)
            return

        if path in ("/api/recordings", "/recordings", "/api/files", "/files"):
            self._send_json(200, {
                "recordings": self.store.list_info(),
                "dir": self.store.root,
            })
            return

        m = CLIP_PATH_RE.match(path) or CLIP_PATH_RE2.match(path)
        if m:
            params = self._read_params()
            params.setdefault("name", m.group("name"))
            self._handle_clip(params)
            return

        m3 = CLIP_PATH_RE3.match(path)
        if m3:
            params = self._read_params()
            params.setdefault("name", m3.group("name"))
            params.setdefault("start", m3.group("start"))
            params.setdefault("end", m3.group("end"))
            self._handle_clip(params)
            return

        if path in ("/api/clip", "/clip", "/api/cut", "/cut",
                    "/api/clips", "/api/v1/clip"):
            params = self._read_params()
            self._handle_clip(params)
            return

        m_info = re.match(r"^/api/recordings/(?P<name>.+)/?$", path)
        if m_info:
            name = m_info.group("name")
            path_real = self.store.resolve(name)
            with Recording(path_real, name=name) as rec:
                info = rec.probe()
                self._send_json(200, {
                    "name": name,
                    "size_bytes": info.file_size,
                    "codec": "opus",
                    "channels": info.channels,
                    "sample_rate": info.input_rate,
                    "pre_skip_samples": info.pre_skip,
                    "last_granule": info.last_granule,
                    "read_bytes_for_probe": rec.bytes_read,
                    "clip_url": f"/api/clip?name={name}&start=0&end=",
                })
            return

        self._send_json(404, {
            "error": "not_found",
            "message": f"no route for {self.command} {path}",
            "endpoints": ["/healthz", "/api/recordings", "/api/clip"],
        })

    def _send_html_index(self) -> None:
        html = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>Ogg Opus 剪片 API</title></head><body>
<h1>Ogg Opus 毫秒剪片 API</h1>
<p>GET <code>/api/recordings</code> 列出录音。</p>
<form action="/api/clip" method="get">
<label>录音名 <input name="name" required></label><br>
<label>起点 ms <input name="start" type="number" min="0" required></label><br>
<label>终点 ms <input name="end" type="number" min="1" required></label><br>
<button type="submit">下载片段 (audio/ogg)</button>
</form>
<p>接口说明见 <a href="/api">/api</a>。</p>
</body></html>"""
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -- clip --------------------------------------------------------------

    def _handle_clip(self, params: dict) -> None:
        name = self._pick(params, NAME_KEYS)
        if name is None:
            raise ClipError(
                "missing recording name (use name/file/recording parameter)"
            )
        name = str(name)

        start_raw = self._pick(params, START_KEYS)
        end_raw = self._pick(params, END_KEYS)
        duration_raw = self._pick(params, DURATION_KEYS)

        start_ms = parse_ms(start_raw if start_raw is not None else 0, "start")
        if end_raw is not None:
            end_ms = parse_ms(end_raw, "end")
        elif duration_raw is not None:
            duration_ms = parse_ms(duration_raw, "duration")
            if duration_ms <= 0:
                raise ClipError("duration must be positive milliseconds")
            end_ms = start_ms + duration_ms
        else:
            raise ClipError("missing end milliseconds (end/end_ms)")

        timeline = str(self._pick(params, TIMELINE_KEYS) or "auto")

        path_real = self.store.resolve(name)
        with Recording(path_real, name=name) as rec:
            plan = rec.plan_clip(start_ms, end_ms, timeline=timeline)
            body = build_clip_bytes(plan)
            source_bytes = rec.bytes_read

        safe_name = re.sub(r"[^A-Za-z0-9._\-]", "_", name)
        download_name = f"{safe_name}.clip-{start_ms}-{end_ms}.ogg"
        self.send_response(200)
        self.send_header("Content-Type", "audio/ogg")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{download_name}"',
        )
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Clip-Start-Ms", str(start_ms))
        self.send_header("X-Clip-End-Ms", str(end_ms))
        self.send_header("X-Clip-Samples", str(plan.sample_count))
        self.send_header("X-Clip-Pre-Roll-Samples", str(plan.preroll_used))
        self.send_header("X-Clip-Timeline", plan.timeline)
        self.send_header("X-Clip-Page-Count", str(plan.output_page_count))
        self.send_header("X-Source-Bytes-Read", str(source_bytes))
        self.send_header("X-Source-Read-Limit", "4194304")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        sys.stderr.write(
            "[clip] %s [%s %sms->%sms] timeline=%s packets=%d "
            "clip_bytes=%d source_read=%d\n"
            % (name, self.command, start_ms, end_ms, plan.timeline,
               len(plan.selected), len(body), source_bytes)
        )


def build_server(store: RecordingStore, host: str, port: int) -> ThreadingHTTPServer:
    handler = type(
        "BoundClipHandler",
        (ClipHandler,),
        {"store": store},
    )
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def serve(host: str, ports: list[int], root: str) -> None:
    store = RecordingStore(root)
    servers = []
    threads = []
    seen = set()
    for port in ports:
        if port in seen:
            continue
        seen.add(port)
        try:
            httpd = build_server(store, host, port)
        except OSError as exc:
            sys.stderr.write(f"[server] cannot bind {host}:{port}: {exc}\n")
            continue
        servers.append(httpd)
        t = threading.Thread(
            target=httpd.serve_forever,
            name=f"ogg-clip-{port}",
            daemon=True,
        )
        t.start()
        threads.append(t)
        sys.stderr.write(
            f"[server] Ogg Opus clip API listening on http://{host}:{port} "
            f"(recordings={store.root})\n"
        )
    if not servers:
        raise RuntimeError("failed to bind any listening port")
    try:
        while True:
            threading.Event().wait(3600)
    except KeyboardInterrupt:
        for httpd in servers:
            httpd.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ogg Opus clipping API")
    parser.add_argument("--dir", default=os.environ.get("RECORDINGS_DIR"),
                        help="recordings directory (read-only volume)")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT", "8080")))
    parser.add_argument("--alt-port", type=int,
                        default=int(os.environ.get("ALT_PORT", "8000")))
    parser.add_argument("--no-alt-port", action="store_true")
    parser.add_argument("--extra-port", type=int,
                        default=int(os.environ.get("EXTRA_PORT", "5000")))
    parser.add_argument("--no-extra-port", action="store_true")
    args = parser.parse_args(argv)

    root = resolve_recordings_dir(args.dir)
    ports = [args.port]
    if not args.no_alt_port and args.alt_port != args.port:
        ports.append(args.alt_port)
    if not args.no_extra_port and args.extra_port not in ports:
        ports.append(args.extra_port)
    serve(args.host, ports, root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
