"""Retention: footage older than N days goes, then the oldest goes until under the cap.

Both limits always apply (default 7 days AND 200 GB). A segment written to in the last
``protect_s`` seconds is never deleted by the size pass -- it is the one ffmpeg has
open -- so a cap smaller than one segment degrades to "keep only the live segment",
never to "delete the file being recorded". Only files this lane writes (segment
extensions, inside ``clips/<camera>/``) are candidates; nothing else under the root is
ever touched.
"""
from __future__ import annotations

import os
from pathlib import Path

from .media import SEGMENT_EXTS


def segments(clips_root: Path) -> list:
    """``[(path, size, mtime)]`` for every segment file, oldest first."""
    out = []
    root = Path(clips_root)
    if not root.is_dir():
        return out
    for cam in root.iterdir():
        if not cam.is_dir():
            continue
        for f in cam.iterdir():
            if f.suffix in SEGMENT_EXTS and f.is_file():
                st = f.stat()
                out.append((f, st.st_size, st.st_mtime))
    out.sort(key=lambda t: (t[2], t[0].name))
    return out


def plan(clips_root: Path, *, max_age_s: float, max_bytes: int, now: float,
         protect_s: float) -> list:
    """Pure over the directory listing: which segments to delete, oldest first."""
    segs = segments(clips_root)
    doomed = [s for s in segs if now - s[2] > max_age_s]
    kept = [s for s in segs if s not in doomed]
    total = sum(s[1] for s in kept)
    for s in list(kept):
        if total <= max_bytes:
            break
        if now - s[2] < protect_s:
            continue
        doomed.append(s)
        total -= s[1]
    return [s[0] for s in doomed]


def prune(clips_root: Path, *, max_age_s: float, max_bytes: int, now: float,
          protect_s: float, dry_run: bool = False) -> list:
    """Delete what ``plan`` says; return the deleted paths relative to ``clips_root``."""
    removed = []
    for p in plan(clips_root, max_age_s=max_age_s, max_bytes=max_bytes, now=now,
                  protect_s=protect_s):
        rel = p.relative_to(clips_root).as_posix()
        if not dry_run:
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            except OSError:
                continue
        removed.append(rel)
    return removed
