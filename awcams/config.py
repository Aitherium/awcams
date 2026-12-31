"""Settings: one JSON file plus environment overrides. Nothing here is a secret store.

The Home Assistant token and the API token come from the environment (or the JSON file
the operator keeps root-only); neither is ever printed -- ``Config.public()`` is the
only shape that leaves this module for display, and it says *whether* a token is set,
never what it is. RTSP URLs routinely carry ``user:password@``; ``redact_url`` strips
that before any URL reaches a log line or an API response.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

KILL_ENV = "AWCAMS"  # AWCAMS=0 refuses to start recording or event detection on this host

DEFAULT_ROOT = "~/.aither/awcams"
DEFAULT_CONFIG = "~/.aither/awcams/config.json"


@dataclass
class Config:
    ha_url: str = "http://127.0.0.1:8123"
    ha_token: str = field(default="", repr=False)
    root: str = DEFAULT_ROOT              # recordings live under <root>/clips/<camera>/
    db: str = ""                          # default <root>/awcams.db
    segment_s: int = 600                  # 10-minute segments
    segment_format: str = "mkv"           # mkv survives a kill mid-segment; mp4 does not
    retention_days: float = 7.0
    max_gb: float = 200.0
    event_retention_days: float = 0.0     # event rows (summaries); 0 = same as footage
    sources: dict = field(default_factory=dict)          # entity_id -> rtsp:// (overrides HA)
    motion_entities: dict = field(default_factory=dict)  # entity_id -> [binary_sensor.*]
    diff_threshold: float = 6.0           # mean abs grayscale diff (0..255) that counts as motion
    diff_interval_s: float = 5.0
    poll_s: float = 2.0
    quiet_s: float = 30.0                 # an event ends after this long with no trigger
    max_event_s: float = 300.0
    stall_s: float = 180.0                # a recorder whose newest segment has not grown
                                          # for this long is restarted (a hung stream)
    discover_every_s: float = 300.0
    prune_every_s: float = 3600.0
    api_host: str = "127.0.0.1"
    api_port: int = 8794
    api_token: str = field(default="", repr=False)
    api_allowed_hosts: list = field(default_factory=list)  # extra Host headers to accept
    vision_endpoint: str = ""
    vision_model: str = ""

    @property
    def root_path(self) -> Path:
        return Path(os.path.expanduser(self.root))

    @property
    def clips_path(self) -> Path:
        return self.root_path / "clips"

    @property
    def db_path(self) -> Path:
        return Path(os.path.expanduser(self.db)) if self.db else self.root_path / "awcams.db"

    @property
    def max_bytes(self) -> int:
        return int(self.max_gb * 1024 ** 3)

    @property
    def max_age_s(self) -> float:
        return self.retention_days * 86400.0

    @property
    def event_max_age_s(self) -> float:
        days = self.event_retention_days or self.retention_days
        return days * 86400.0

    def public(self) -> dict:
        """Everything an operator may see. Tokens become booleans; URLs lose credentials."""
        out = asdict(self)
        out["ha_token"] = bool(self.ha_token)
        out["api_token"] = bool(self.api_token)
        out["sources"] = {k: redact_url(v) for k, v in self.sources.items()}
        return out


_ENV = {
    "AWCAMS_HA_URL": ("ha_url", str),
    "AWCAMS_ROOT": ("root", str),
    "AWCAMS_DB": ("db", str),
    "AWCAMS_SEGMENT_S": ("segment_s", int),
    "AWCAMS_RETENTION_DAYS": ("retention_days", float),
    "AWCAMS_MAX_GB": ("max_gb", float),
    "AWCAMS_EVENT_RETENTION_DAYS": ("event_retention_days", float),
    "AWCAMS_API_HOST": ("api_host", str),
    "AWCAMS_API_PORT": ("api_port", int),
    "AWCAMS_API_TOKEN": ("api_token", str),
    "AWCAMS_API_ALLOWED_HOSTS": ("api_allowed_hosts",
                                 lambda v: [h.strip() for h in v.split(",") if h.strip()]),
    "AWCAMS_VISION_URL": ("vision_endpoint", str),
    "AWCAMS_VISION_MODEL": ("vision_model", str),
}


def load(path: Optional[str] = None, env: Optional[dict] = None) -> Config:
    """File first (``--config``, ``AWCAMS_CONFIG`` or the default path, if present),
    then the environment on top. An unknown key in the file is an error, not a shrug:
    a misspelt ``retention_dayz`` would otherwise keep footage forever in silence."""
    env = os.environ if env is None else env
    cfg = Config()
    p = path or env.get("AWCAMS_CONFIG") or os.path.expanduser(DEFAULT_CONFIG)
    if p and os.path.exists(p):
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        unknown = sorted(set(data) - set(Config.__dataclass_fields__))
        if unknown:
            raise ValueError(f"{p}: unknown setting(s): {', '.join(unknown)}")
        for k, v in data.items():
            setattr(cfg, k, v)
    elif path:
        raise FileNotFoundError(path)
    for name, (attr, cast) in _ENV.items():
        if env.get(name):
            setattr(cfg, attr, cast(env[name]))
    # Only this lane's own token: no fallback to a shared HOME_ASSISTANT_TOKEN, so the
    # camera lane can never quietly run on a broader token another service holds.
    if env.get("AWCAMS_HA_TOKEN"):
        cfg.ha_token = env["AWCAMS_HA_TOKEN"]
    if cfg.segment_s < 10:
        raise ValueError("segment_s must be at least 10 seconds")
    return cfg


def kill_switch(env: Optional[dict] = None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(KILL_ENV, "")).strip().lower() in ("0", "false", "off", "no")


_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>()\[\]]+")


def redact_url(url: str) -> str:
    """``rtsp://user:pw@host/x`` -> ``rtsp://***@host/x``; a Home Assistant HLS path
    (``/api/hls/<stream token>/...``) loses its token too."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparseable url>"
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "***@" + netloc.rsplit("@", 1)[1]
    path = re.sub(r"(/api/hls/)[^/]+", r"\1***", parts.path)
    return urlunsplit((parts.scheme, netloc, path, "", ""))


def redact_text(text: str) -> str:
    """Redact credentials/tokens from every URL inside arbitrary text (quoted or bare)."""
    return _URL_RE.sub(lambda m: redact_url(m.group(0)), str(text or ""))


def has_userinfo(url: str) -> bool:
    """True when ``url`` carries ``user[:password]@`` -- which ffmpeg then shows on its
    command line to anyone on the host who can run ``ps``."""
    try:
        return "@" in urlsplit(url or "").netloc
    except ValueError:
        return False


def slug(entity_id: str) -> str:
    """A camera's directory name: the entity id with anything outside [a-z0-9_.-] removed,
    so an entity id can never become a path traversal."""
    s = re.sub(r"[^a-z0-9_.-]", "_", (entity_id or "").lower()).strip(".")
    return s or "camera"
