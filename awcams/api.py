"""A small READ-ONLY HTTP API over the event store, for a home dashboard to use.

    GET /health                 {"ok": true}; with the token also "cameras" and "events"
    GET /cameras                every camera with its record/events consent flags
    GET /events?camera=&since=&limit=   newest first
    GET /events/<id>            one event
    GET /events/<id>/clip       the segment the event points into, with single byte
                                ranges (206) so a player can seek to clip_offset_s
    GET /events/<id>/clip?remux=mp4[&start=s]
                                the same footage remuxed (codec copy, no re-encode) to
                                fragmented MP4 from ``start`` (default: the event's
                                offset) -- what a browser <video> can play; mkv is not

Nothing here can turn a camera on: consent changes are a CLI act by a named guardian
(``awcams enable``), never a request a page can forge.

Every route but a bare ``/health`` needs ``Authorization: Bearer <AWCAMS_API_TOKEN>``,
on every bind, loopback included: on a host-network box "loopback" is every process
on the machine, and any service there that can be made to fetch a URL. The server
refuses to start without a token. It also answers only requests whose ``Host`` is the
bind address, localhost, or one the operator lists (``AWCAMS_API_ALLOWED_HOSTS``), so a
DNS-rebound page cannot read it through a browser either.
"""
from __future__ import annotations

import hmac
import json
import math
import os
import re
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .store import Store

_CLIP_TYPES = {".mkv": "video/x-matroska", ".mp4": "video/mp4", ".ts": "video/mp2t"}


_RANGE = re.compile(r"bytes=(\d*)-(\d*)")


def _host_only(value: str) -> str:
    """``Host`` header -> bare lowercase host (``[::1]:8794`` -> ``::1``)."""
    v = (value or "").strip().lower()
    if v.startswith("["):
        return v[1:].split("]", 1)[0]
    return v.rsplit(":", 1)[0] if v.count(":") == 1 else v


def byte_range(header: str, size: int):
    """``(start, end)`` inclusive for ONE ``bytes=`` range, ``None`` to serve the whole
    file (no header, or a form we do not do -- ignoring Range is always allowed), or
    ``"unsatisfiable"``."""
    m = _RANGE.fullmatch((header or "").strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if not m.group(1):  # bytes=-N: the last N bytes
        n = int(m.group(2))
        return (max(0, size - n), size - 1) if n and size else "unsatisfiable"
    start = int(m.group(1))
    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    if start >= size or end < start:
        return "unsatisfiable"
    return start, end


def make_server(store: Store, clips_root, host: str = "127.0.0.1", port: int = 8794,
                token: str = "", allowed_hosts=()) -> ThreadingHTTPServer:
    if not token:
        raise ValueError("refusing to serve camera events without AWCAMS_API_TOKEN "
                         "(it is required on every bind, loopback included)")
    root = Path(clips_root).resolve()
    hosts = {"localhost", "127.0.0.1", "::1", *(h.lower() for h in allowed_hosts)}
    if host not in ("", "0.0.0.0", "::"):
        hosts.add(host.lower())

    class Handler(BaseHTTPRequestHandler):
        server_version = "awcams"

        def log_message(self, fmt, *args):  # no per-request access log to stderr
            pass

        def _json(self, code: int, body) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            got = self.headers.get("Authorization", "")
            return hmac.compare_digest(got.encode(), f"Bearer {token}".encode())

        def do_GET(self):  # noqa: N802 (http.server's name)
            if _host_only(self.headers.get("Host", "")) not in hosts:
                return self._json(421, {"error": "unknown Host"})
            url = urlsplit(self.path)
            path = url.path.rstrip("/") or "/"
            if path == "/health":
                if not self._authorized():  # liveness only; counts are for the token
                    return self._json(200, {"ok": True})
                return self._json(200, {"ok": True, "cameras": len(store.cameras()),
                                        "events": store.count_events()})
            if not self._authorized():
                return self._json(401, {"error": "bearer token required"})
            if path == "/cameras":
                return self._json(200, {"cameras": store.cameras()})
            if path == "/events":
                q = parse_qs(url.query)
                try:
                    since = float(q["since"][0]) if "since" in q else None
                    if since is not None and not math.isfinite(since):
                        raise ValueError("since must be finite")
                    limit = int(q.get("limit", ["50"])[0])
                except ValueError:
                    return self._json(400, {"error": "since must be a finite number, limit an int"})
                return self._json(200, {"events": store.events(q.get("camera", [None])[0],
                                                               since, limit)})
            m = re.fullmatch(r"/events/(\d+)(/clip)?", path)
            if m:
                ev = store.event(int(m.group(1)))
                if ev is None:
                    return self._json(404, {"error": "no such event"})
                if not m.group(2):
                    return self._json(200, ev)
                return self._clip(ev, parse_qs(url.query))
            return self._json(404, {"error": "not found"})

        def _clip(self, ev: dict, q: dict) -> None:
            rel = ev.get("clip_path")
            if not rel or ev.get("clip_pruned"):
                return self._json(404, {"error": "no clip (recording was off, or pruned)"})
            p = (root / rel).resolve()
            if root not in p.parents or not p.is_file():
                return self._json(404, {"error": "clip not on disk"})
            remux = q.get("remux", [""])[0]
            if remux:
                if remux != "mp4":
                    return self._json(400, {"error": "remux supports mp4 only"})
                try:
                    start = float(q["start"][0]) if "start" in q else float(
                        ev.get("clip_offset_s") or 0.0)
                    if not math.isfinite(start):
                        raise ValueError("start must be finite")
                except ValueError:
                    return self._json(400, {"error": "start must be a finite number"})
                return self._remux_mp4(p, max(0.0, start))
            size = p.stat().st_size
            rng = byte_range(self.headers.get("Range", ""), size)
            if rng == "unsatisfiable":
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            start, end = rng if rng else (0, size - 1)
            self.send_response(206 if rng else 200)
            self.send_header("Content-Type", _CLIP_TYPES.get(p.suffix, "application/octet-stream"))
            self.send_header("Accept-Ranges", "bytes")
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            left = end - start + 1 if size else 0
            self.send_header("Content-Length", str(left))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(p, "rb") as fh:
                fh.seek(start)
                while left > 0:
                    chunk = fh.read(min(1 << 16, left))
                    if not chunk:
                        break
                    left -= len(chunk)
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
            return None

        def _remux_mp4(self, p: Path, start: float) -> None:
            """Codec copy into fragmented MP4 on the fly: no re-encode, no temp file,
            nothing new on disk. The length is unknown up front, so the response ends
            when the connection closes (HTTP/1.0, this handler's default)."""
            from .media import MediaError, ffmpeg_bin
            try:
                exe = ffmpeg_bin()
            except MediaError as exc:
                return self._json(503, {"error": str(exc)})
            argv = [exe, "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}",
                    "-i", str(p), "-map", "0:v", "-map", "0:a?", "-c", "copy", "-f", "mp4",
                    "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1"]
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
            try:
                chunk = proc.stdout.read(1 << 16)
                if not chunk:
                    proc.wait(timeout=10)
                    return self._json(500, {"error": f"remux failed (ffmpeg exit "
                                                     f"{proc.returncode})"})
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while chunk:
                    self.wfile.write(chunk)
                    chunk = proc.stdout.read(1 << 16)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                if proc.stdout is not None:
                    proc.stdout.close()
            return None

        def do_POST(self):  # noqa: N802
            self._json(405, {"error": "read-only"})

        do_PUT = do_DELETE = do_PATCH = do_POST

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def serve_forever(store: Store, clips_root, host: str, port: int, token: str = "",
                  allowed_hosts=()) -> None:
    srv = make_server(store, clips_root, host, port, token or os.environ.get(
        "AWCAMS_API_TOKEN", ""), allowed_hosts)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
