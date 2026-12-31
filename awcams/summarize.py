"""One line per event, from one frame, through a LOCAL vision model.

The look itself is the vision brick's (``awvision.sight.look``): it resolves the
endpoint and model the same way every other sight on the host does, and treats an empty
answer as a failure. Installed with ``pip install 'awcams[vision]'``. Without it an
event is still recorded, with ``summary_error`` saying exactly why there is no summary
-- a missing lane is reported on every event, never turned into a quiet blank.

The prompt asks for what HAPPENED, and tells the model not to identify anyone: this
lane does no face recognition and does not ask a model to do it on its behalf.

No cloud is ENFORCED here, not hoped for. ``look`` with no endpoint lets awvision probe
its own candidates, and the first of those is MicroScheduler -- a router whose fallback
chain ends at cloud providers. So a frame from inside the home is only ever sent to an
endpoint the operator named (``AWCAMS_VISION_URL``), and only when that endpoint is on
this host or the home network (loopback, RFC 1918, the 100.64/10 tailnet range) and is
not one of the fleet's routers or gateways. Anything else is a ``summary_error`` on the
event, and the frame never leaves the process.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from typing import Callable, Optional
from urllib.parse import urlsplit

PROMPT = (
    "This is a frame from a home security camera, taken when motion was detected. "
    "In one short plain sentence, say what is happening: people (how many, what they "
    "are doing), vehicles, animals, deliveries. Do not identify, name or describe the "
    "face of any person. No preamble."
)
LIMIT = 200
NOT_INSTALLED = "vision lane not installed: pip install 'awcams[vision]'"
NO_ENDPOINT = "no local vision endpoint configured (set AWCAMS_VISION_URL)"

_LOCAL_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
    "::1/128", "fc00::/7"))
# Routers that can forward a request beyond the house: MicroScheduler (cloud fallback
# chain), Gateway, ExternalGateway, PortalGateway, MCPGateway (config/services.yaml).
# The summary must go to a model server directly, never to something that picks one.
ROUTER_PORTS = frozenset({8150, 8777, 8185, 8206, 8182})


def _resolve(host: str) -> list:
    return [ai[4][0] for ai in socket.getaddrinfo(host, None)]


def endpoint_problem(endpoint: str, resolve: Callable = _resolve) -> str:
    """Why ``endpoint`` may not see a home camera frame, or "" if it may."""
    if not endpoint:
        return NO_ENDPOINT
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return "vision endpoint is not a valid URL"
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host:
        return "vision endpoint must be an http(s) URL with a host"
    if port in ROUTER_PORTS:
        return (f"vision endpoint port {port} is a fleet router/gateway that can fall back "
                "to a cloud model; point AWCAMS_VISION_URL at a local model server")
    try:
        addrs = [host] if host == "localhost" else resolve(host)
    except OSError:
        return f"vision endpoint host {host} does not resolve"
    if not addrs:
        return f"vision endpoint host {host} resolved to no addresses"
    for a in addrs:
        if a == "localhost":
            continue
        try:
            ip = ipaddress.ip_address(a.split("%", 1)[0])
        except ValueError:
            return f"vision endpoint host {host} resolved to {a}"
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if not any(ip in n for n in _LOCAL_NETS):
            return f"vision endpoint {host} is not on this host or the home network"
    return ""


def one_line(text: str, limit: int = LIMIT) -> str:
    flat = re.sub(r"[`*_#>{}\[\]]", "", " ".join((text or "").split()))
    if limit <= 0:
        return ""
    if len(flat) <= limit:
        return flat
    cut = flat[:limit]
    stop = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if stop >= 40:
        return cut[: stop + 1]
    if " " in cut:
        head = cut.rsplit(" ", 1)[0].rstrip(",;:")
    else:
        head = cut[: max(0, limit - 1)].rstrip(",;:")
    if not head:
        return cut[:limit]
    return (head[: max(0, limit - 1)] + ".") if len(head) >= limit else (head + ".")


def _default_look() -> Optional[Callable]:
    try:
        from awvision.sight import look  # type: ignore[import-not-found]
    except ImportError:
        return None
    return look


def summarize(frame: str, *, look_fn: Optional[Callable] = None, endpoint: str = "",
              model: str = "", resolve: Callable = _resolve) -> tuple:
    """``(summary, error)`` -- exactly one of them non-empty. The endpoint is checked
    before anything else, and ``look`` is never called without one."""
    problem = endpoint_problem(endpoint, resolve)
    if problem:
        return "", problem
    look = look_fn or _default_look()
    if look is None:
        return "", NOT_INSTALLED
    try:
        text, _latency = look(frame, PROMPT, endpoint, model or None)
    except Exception as exc:  # the vision lane's own errors are many; record, don't crash
        return "", f"vision lane failed: {type(exc).__name__}: {' '.join(str(exc).split())[:160]}"
    line = one_line(text)
    return (line, "") if line else ("", "vision lane answered with nothing")
