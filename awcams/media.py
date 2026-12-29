"""ffmpeg: record in codec-copy segments, grab one frame, reduce a frame to 32x32 gray.

Recording never re-encodes (``-c copy``): a camera's own H.264/H.265 goes to disk as it
arrived, so a recorder costs a socket and a disk write, not a CPU core. Segments are
named by the wall clock at which ffmpeg opened them (``%Y%m%d-%H%M%S``, LOCAL time --
ffmpeg's strftime and ``segment_start`` below both use the host's local zone), which is
what lets an event point at the segment and the offset inside it without an index.

The 32x32 grayscale signature is computed by ffmpeg too, so the frame-diff fallback
needs no imaging library.

Footage is family footage: every directory this lane makes is 0700 (``private_dir``),
and the CLI runs under umask 077, so a segment on a shared host is readable by the
service's own user and nobody else.
"""
from __future__ import annotations

import collections
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from .config import redact_url, slug

SEGMENT_PATTERN = "%Y%m%d-%H%M%S"
SEGMENT_EXTS = (".mkv", ".mp4", ".ts")
_MUXERS = {"mkv": "matroska", "mp4": "mp4", "ts": "mpegts"}
SIG_SIDE = 32


class MediaError(RuntimeError):
    """ffmpeg is missing or produced nothing. The message never contains a credential."""


def private_dir(path) -> Path:
    """``mkdir -p`` with mode 0700, and tighten an existing directory to 0700 too (a
    directory made before this rule, or by a looser umask, is not left world-readable).
    On Windows ``chmod`` only toggles read-only; ACLs are the host's business there."""
    p = Path(path)
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass
    return p


def ffmpeg_bin() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise MediaError("ffmpeg is required and is not on PATH")
    return exe


def input_args(source: str) -> list:
    if source.startswith(("rtsp://", "rtsps://")):
        return ["-rtsp_transport", "tcp", "-i", source]
    if "://" not in source:
        # A local file stands in for a live camera (tests, replays): read it at its own
        # frame rate so segments open at the wall-clock times their names claim.
        return ["-re", "-i", source]
    return ["-i", source]


def record_argv(source: str, out_dir: Path, segment_s: int, fmt: str = "mkv") -> list:
    if fmt not in _MUXERS:
        raise ValueError(f"segment_format must be one of {sorted(_MUXERS)}")
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", *input_args(source),
            "-map", "0:v", "-map", "0:a?", "-c", "copy",
            "-f", "segment", "-segment_time", str(int(segment_s)),
            "-segment_format", _MUXERS[fmt], "-reset_timestamps", "1", "-strftime", "1",
            str(out_dir / f"{SEGMENT_PATTERN}.{fmt}")]


class Recorder:
    """One ffmpeg process recording one camera. ``stop`` asks ffmpeg to finish (``q`` on
    stdin) so the open segment is closed cleanly, then terminates if it will not.

    ffmpeg's stderr is drained by a thread into the last ``ERR_LINES`` lines: a pipe
    nobody reads fills at ~64 KB, after which ffmpeg blocks on its next log write and
    stops recording while still alive -- invisible to ``running()``. ``last_growth``
    is the other half: the daemon restarts a live recorder whose segments stopped
    growing."""

    ERR_LINES = 40

    def __init__(self, entity_id: str, source: str, clips_root: Path, segment_s: int,
                 fmt: str = "mkv", popen=subprocess.Popen):
        self.entity_id = entity_id
        self.out_dir = Path(clips_root) / slug(entity_id)
        self.argv = record_argv(source, self.out_dir, segment_s, fmt)
        self.source_shown = redact_url(source)
        self._popen = popen
        self.proc = None
        self.started_at = 0.0
        self._err = collections.deque(maxlen=self.ERR_LINES)
        self._drain = None

    def start(self) -> None:
        private_dir(self.out_dir)
        exe = ffmpeg_bin() if self._popen is subprocess.Popen else self.argv[0]
        argv = [exe, *self.argv[1:]]
        self.proc = self._popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE)
        self.started_at = time.time()
        if getattr(self.proc, "stderr", None) is not None:
            self._drain = threading.Thread(target=self._read_err, args=(self.proc.stderr,),
                                           daemon=True, name=f"awcams-err-{self.entity_id}")
            self._drain.start()

    def _read_err(self, stream) -> None:
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self._err.append(line)
        except (OSError, ValueError):
            pass

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def last_growth(self) -> float:
        """When the recording last moved: the newest segment's mtime, or the start."""
        newest = self.started_at
        try:
            for f in self.out_dir.iterdir():
                if f.suffix in SEGMENT_EXTS:
                    newest = max(newest, f.stat().st_mtime)
        except OSError:
            pass
        return newest

    def exit_reason(self) -> str:
        """Last stderr line of a dead recorder, with any URL in it redacted."""
        if self.proc is None or self.proc.poll() is None:
            return ""
        if self._drain is not None:
            self._drain.join(timeout=2)  # ffmpeg is gone; the pipe is at EOF
            lines = list(self._err)
        else:  # a process handed in without start() (tests): read what it left
            try:
                lines = (self.proc.stderr.read() or b"").decode("utf-8", "replace")                     .strip().splitlines()
            except (OSError, ValueError, AttributeError):
                lines = []
        tail = lines[-1:] or [f"exit {self.proc.returncode}"]
        return " ".join(redact_url(w) if "://" in w else w for w in tail[0].split())

    def stop(self, timeout: float = 10.0) -> None:
        if not self.running():
            return
        try:
            self.proc.stdin.write(b"q")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def grab_frame(source: str, out: str, timeout: float = 20.0) -> str:
    """One JPEG from a stream/file into ``out``."""
    args = input_args(source)
    if args and args[0] == "-re":
        args = args[1:]  # one frame from a file needs no pacing
    argv = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", *args,
            "-frames:v", "1", "-q:v", "4", out]
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaError(f"no frame from {redact_url(source)}: {type(exc).__name__}") from exc
    if proc.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
        raise MediaError(f"no frame from {redact_url(source)} (ffmpeg exit {proc.returncode})")
    return out


def signature(image: str, timeout: float = 15.0) -> Optional[bytes]:
    """32x32 8-bit grayscale pixels of ``image`` (1024 bytes), or None if unreadable."""
    argv = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", image,
            "-vf", f"scale={SIG_SIDE}:{SIG_SIDE},format=gray", "-frames:v", "1",
            "-f", "rawvideo", "pipe:1"]
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or len(proc.stdout) != SIG_SIDE * SIG_SIDE:
        return None
    return proc.stdout


def frame_diff(a: Optional[bytes], b: Optional[bytes]) -> float:
    """Mean absolute grayscale difference, 0..255. Unknown vs anything = 0: a camera that
    cannot be read is not motion (a dead stream must not fire an event every poll)."""
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(abs(x - y) for x, y in zip(a, b)) / float(len(a))


def segment_start(path: Path) -> Optional[float]:
    try:
        return time.mktime(time.strptime(Path(path).stem, SEGMENT_PATTERN))
    except ValueError:
        return None


def find_clip(clips_root: Path, entity_id: str, at: float,
              segment_s: Optional[float] = None) -> Optional[tuple]:
    """``(relative posix path, offset seconds)`` of the segment that contains ``at`` --
    the newest segment that started at or before it -- or None if none does. With
    ``segment_s``, a segment that started longer ago than one segment (plus a minute of
    slack) is not "containing": the recorder was down, and the event has no footage."""
    d = Path(clips_root) / slug(entity_id)
    if not d.is_dir():
        return None
    best = None
    for f in d.iterdir():
        if f.suffix not in SEGMENT_EXTS:
            continue
        t0 = segment_start(f)
        if t0 is not None and t0 <= at + 1.0 and (best is None or t0 > best[1]):
            best = (f, t0)
    if best is None or (segment_s is not None and at - best[1] > segment_s + 60):
        return None
    rel = best[0].relative_to(clips_root).as_posix()
    return rel, max(0.0, round(at - best[1], 1))
