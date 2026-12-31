"""Home Assistant, read-only: which cameras exist, which motion sensors go with them,
a snapshot, and a stream URL. Standard library only.

Three HA surfaces, all with the long-lived token as a Bearer header:

* ``GET /api/states``                  -- every entity; cameras are ``camera.*``.
* ``GET /api/camera_proxy/<entity>``   -- one JPEG, used for the frame-diff fallback and
                                          for the frame an event is summarised from.
* websocket ``camera/stream``          -- an HLS URL (``/api/hls/<stream token>/...``)
                                          that ffmpeg can record with codec copy.

Why the websocket rather than ``/api/camera_proxy_stream`` with an ``Authorization``
header: ffmpeg would need the long-lived token on its command line, readable by every
process on the host for as long as it records. The HLS URL carries a short-lived
stream token instead, scoped to one camera. The websocket client below is the minimum
RFC 6455 a single request/response needs (text frames, client masking, no extensions).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import struct
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

MOTION_CLASSES = ("motion", "occupancy", "presence")


class HAError(RuntimeError):
    """Home Assistant refused or could not be reached. The message names which."""


@dataclass
class Camera:
    entity_id: str
    name: str
    state: str = ""
    motion_entities: list = field(default_factory=list)


class HAClient:
    def __init__(self, base_url: str, token: str, opener: Callable = urlopen,
                 timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._open = opener
        self.timeout = timeout

    def _get(self, path: str) -> bytes:
        if not self._token:
            raise HAError("no Home Assistant token (set AWCAMS_HA_TOKEN)")
        req = Request(self.base_url + path, headers={"Authorization": f"Bearer {self._token}"})
        try:
            with self._open(req, timeout=self.timeout) as resp:
                return resp.read()
        except OSError as exc:  # URLError and HTTPError are OSErrors
            code = getattr(exc, "code", None)
            raise HAError(f"GET {path}: {'HTTP ' + str(code) if code else exc}") from exc

    def states(self) -> list:
        data = json.loads(self._get("/api/states") or b"[]")
        if not isinstance(data, list):
            raise HAError("GET /api/states did not return a list")
        return data

    def cameras(self, states: Optional[list] = None, overrides: Optional[dict] = None) -> list:
        states = self.states() if states is None else states
        return cameras_from_states(states, overrides or {})

    def snapshot(self, entity_id: str) -> bytes:
        body = self._get(f"/api/camera_proxy/{quote(entity_id)}")
        if not body:
            raise HAError(f"{entity_id}: empty snapshot")
        return body

    def stream_url(self, entity_id: str) -> str:
        """Absolute HLS URL for ``entity_id`` from the ``camera/stream`` websocket command."""
        result = ws_call(self.base_url, self._token,
                         {"type": "camera/stream", "entity_id": entity_id, "format": "hls"},
                         timeout=self.timeout)
        url = (result or {}).get("url", "")
        if not url:
            raise HAError(f"{entity_id}: camera/stream returned no url")
        return url if "://" in url else self.base_url + url


def cameras_from_states(states: list, overrides: dict) -> list:
    """Pure: ``camera.*`` entities, each with the motion sensors that belong to it.

    A sensor belongs to a camera when the operator says so (``motion_entities`` in the
    config) or, failing that, when it is a ``binary_sensor`` of a motion-like device
    class whose object id is the camera's, or the camera's plus ``_`` and a suffix
    (``camera.front_door`` -> ``binary_sensor.front_door_motion``) -- how most
    integrations name them. A sensor goes to ONE camera, the longest such match, so
    ``camera.front`` never claims ``binary_sensor.front_door_motion`` from
    ``camera.front_door``.
    """
    sensors = [s for s in states
               if str(s.get("entity_id", "")).startswith("binary_sensor.")
               and (s.get("attributes") or {}).get("device_class") in MOTION_CLASSES]
    cam_objs = [str(s.get("entity_id", "")).split(".", 1)[1] for s in states
                if str(s.get("entity_id", "")).startswith("camera.")]
    owner = {}
    for x in sensors:
        sobj = x["entity_id"].split(".", 1)[1]
        fits = [o for o in cam_objs if sobj == o or sobj.startswith(o + "_")]
        if fits:
            owner[x["entity_id"]] = max(fits, key=len)
    out = []
    for s in states:
        eid = str(s.get("entity_id", ""))
        if not eid.startswith("camera."):
            continue
        attrs = s.get("attributes") or {}
        if eid in overrides:
            motion = list(overrides[eid])
        else:
            obj = eid.split(".", 1)[1]
            motion = sorted(sid for sid, o in owner.items() if o == obj)
        out.append(Camera(eid, attrs.get("friendly_name") or eid, str(s.get("state", "")),
                          motion))
    return out


def motion_active(states: list, entity_ids: list) -> bool:
    on = {s.get("entity_id") for s in states if s.get("state") == "on"}
    return any(e in on for e in entity_ids)


# ── the smallest websocket client one request needs ─────────────────────────────

def _ws_send(sock, text: str) -> None:
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x81, 0x80 | n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x81, 0x80 | 126, n)
    else:
        head = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
    sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


class _Reader:
    """Socket reads with a carry-over buffer: HA may send ``auth_required`` in the same
    TCP segment as the 101 response, and those bytes must not be dropped."""

    def __init__(self, sock, buf: bytes = b""):
        self.sock, self.buf = sock, buf

    def read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise HAError("websocket closed mid-frame")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


_MAX_WS_HEAD = 65536
_MAX_WS_FRAME = 16 * 1024 * 1024


def _ws_recv(rd: "_Reader", deadline: Optional[float] = None) -> dict:
    """One text message as JSON. Continuation frames are joined; pings are skipped."""
    import time

    parts = []
    total = 0
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise HAError("websocket timed out waiting for frame")
        b1, b2 = rd.read(2)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", rd.read(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", rd.read(8))[0]
        if n > _MAX_WS_FRAME or total + n > _MAX_WS_FRAME:
            raise HAError(f"websocket frame too large ({n} bytes)")
        mask = rd.read(4) if b2 & 0x80 else None
        data = rd.read(n)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        op = b1 & 0x0F
        if op == 0x8:
            raise HAError("websocket closed by Home Assistant")
        if op in (0x9, 0xA):
            continue
        parts.append(data)
        total += len(data)
        if b1 & 0x80:
            return json.loads(b"".join(parts).decode("utf-8"))


def ws_call(base_url: str, token: str, message: dict, timeout: float = 10.0) -> dict:
    """Authenticate, send ``message`` as id 1, return its ``result``. Raises HAError."""
    import time

    if not token:
        raise HAError("no Home Assistant token (set AWCAMS_HA_TOKEN)")
    u = urlsplit(base_url)
    secure = u.scheme == "https"
    host, port = u.hostname or "127.0.0.1", u.port or (443 if secure else 80)
    deadline = time.monotonic() + max(0.1, float(timeout))
    raw_sock = None
    sock = None
    try:
        raw_sock = socket.create_connection((host, port), timeout=timeout)
        sock = raw_sock
        if secure:
            sock = ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host)
    except OSError as exc:
        if raw_sock is not None:
            try:
                raw_sock.close()
            except OSError:
                pass
        raise HAError(f"websocket connect {host}:{port}: {exc}") from exc
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET /api/websocket HTTP/1.1\r\nHost: {host}:{port}\r\n"
                      "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
                     .encode())
        head = b""
        while b"\r\n\r\n" not in head:
            if time.monotonic() >= deadline:
                raise HAError("websocket handshake timed out")
            chunk = sock.recv(1024)
            if not chunk:
                raise HAError("websocket handshake: connection closed")
            head += chunk
            if len(head) > _MAX_WS_HEAD:
                raise HAError("websocket handshake headers too large")
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise HAError("websocket handshake refused: " + head.split(b"\r\n", 1)[0].decode(
                "latin-1"))
        rd = _Reader(sock, head.split(b"\r\n\r\n", 1)[1])
        _ws_recv(rd, deadline=deadline)  # auth_required
        _ws_send(sock, json.dumps({"type": "auth", "access_token": token}))
        if _ws_recv(rd, deadline=deadline).get("type") != "auth_ok":
            raise HAError("websocket auth refused (check the token)")
        _ws_send(sock, json.dumps({"id": 1, **message}))
        while True:
            msg = _ws_recv(rd, deadline=deadline)
            if msg.get("id") == 1 and msg.get("type") == "result":
                if not msg.get("success"):
                    err = (msg.get("error") or {}).get("message", "unknown error")
                    raise HAError(f"{message.get('type')}: {err}")
                return msg.get("result") or {}
    except OSError as exc:
        raise HAError(f"websocket: {exc}") from exc
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
