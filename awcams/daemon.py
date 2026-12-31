"""The loop: discover -> reconcile recorders with consent -> detect -> summarise -> prune.

Every step is a method with the clock passed in, so a test drives ``tick(now)`` by hand
against a fake Home Assistant and a generated video; ``run`` is just ``tick`` on a timer
plus one worker thread for summaries (a vision look takes seconds, and the poll loop
must not stall behind it).

Consent is re-read from the store every tick: ``awcams disable`` from another shell
stops a recorder within one poll, without restarting anything.

Event frames live in ``<root>/.frames`` (0700, on the family's own disk, never a
container's /tmp). ``run`` empties it on the way in and removes it on the way out, and
closes any event a killed previous run left open -- so a SIGKILL costs at most one
summary, never a frame that outlives the run or an event open forever.
"""
from __future__ import annotations

import logging
import os
import queue
import shutil
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import media, retention
from .config import Config, kill_switch, redact_url
from .detect import EventTracker, FrameDiffTrigger
from .ha import HAClient, HAError, cameras_from_states, motion_active
from .store import Store
from .summarize import summarize as default_summarize

log = logging.getLogger("awcams")
RESTART_BACKOFF_S = 30.0


@dataclass
class CamState:
    entity_id: str
    name: str
    from_ha: bool
    motion_entities: list = field(default_factory=list)
    recorder: Optional[media.Recorder] = None
    restart_after: float = 0.0
    tracker: Optional[EventTracker] = None
    diff: Optional[FrameDiffTrigger] = None
    next_diff_at: float = 0.0
    open_event: Optional[int] = None
    open_frame: Optional[str] = None
    last_error: str = ""


class Daemon:
    def __init__(self, cfg: Config, store: Store, ha: Optional[HAClient] = None, *,
                 summarize_fn: Callable = default_summarize, popen=None):
        self.cfg = cfg
        self.store = store
        self.ha = ha if ha is not None else (HAClient(cfg.ha_url, cfg.ha_token)
                                              if cfg.ha_token else None)
        self.summarize_fn = summarize_fn
        self._popen = popen
        self.cams: dict = {}
        self.jobs: "queue.Queue" = queue.Queue()
        self._tmp = str(cfg.root_path / ".frames")
        self._next_discover = 0.0
        self._next_prune = 0.0
        self._states: list = []
        self.events_pruned = 0

    # ── discovery ───────────────────────────────────────────────────────────

    def discover(self, now: float) -> list:
        """HA cameras plus any camera named only in ``sources``. Registers each in the
        store (consent flags untouched) and returns the entity ids."""
        found = []
        if self.ha is not None:
            try:
                self._states = self.ha.states()
            except HAError as exc:
                # Stale states would hold a motion sensor "on" for as long as HA is down,
                # and max_event_s would open a new frameless event every few minutes.
                self._states = []
                log.warning("discover: %s", exc)
            else:
                for cam in cameras_from_states(self._states, self.cfg.motion_entities):
                    found.append((cam.entity_id, cam.name, True, cam.motion_entities))
        known = {f[0] for f in found}
        for eid in self.cfg.sources:
            if eid not in known:
                found.append((eid, eid, False, list(self.cfg.motion_entities.get(eid, []))))
        for eid, name, from_ha, motion in found:
            kind = "rtsp" if eid in self.cfg.sources else "ha_stream"
            self.store.upsert_camera(eid, name, kind, now)
            st = self.cams.get(eid)
            if st is None:
                st = self.cams[eid] = CamState(eid, name, from_ha)
            st.name, st.from_ha, st.motion_entities = name, from_ha, motion
        return [f[0] for f in found]

    def source_for(self, eid: str) -> str:
        if eid in self.cfg.sources:
            return self.cfg.sources[eid]
        if self.ha is None:
            raise HAError(f"{eid}: no configured source and no Home Assistant token")
        return self.ha.stream_url(eid)

    # ── recording ───────────────────────────────────────────────────────────

    def reconcile_recorders(self, now: float) -> None:
        for eid, st in self.cams.items():
            row = self.store.camera(eid) or {}
            want = bool(row.get("record"))
            running = st.recorder is not None and st.recorder.running()
            if running and now - st.recorder.last_growth() > self.cfg.stall_s:
                # Alive but not writing: a hung stream. Kill it; the backoff restarts it
                # with a fresh source URL (an HA stream token may have expired).
                st.recorder.stop(timeout=5)
                st.last_error = f"stalled: no segment growth for {int(self.cfg.stall_s)}s"
                log.warning("%s: recorder %s", eid, st.last_error)
                st.recorder = None
                st.restart_after = now + RESTART_BACKOFF_S
                continue
            if st.recorder is not None and not running and st.recorder.proc is not None:
                st.last_error = st.recorder.exit_reason()
                log.warning("%s: recorder exited: %s", eid, st.last_error)
                st.recorder = None
                st.restart_after = now + RESTART_BACKOFF_S
            if want and not running and now >= st.restart_after:
                try:
                    src = self.source_for(eid)
                    kw = {"popen": self._popen} if self._popen else {}
                    st.recorder = media.Recorder(eid, src, self.cfg.clips_path,
                                                 self.cfg.segment_s, self.cfg.segment_format,
                                                 **kw)
                    st.recorder.start()
                    log.info("%s: recording from %s", eid, redact_url(src))
                except (HAError, media.MediaError, OSError) as exc:
                    msg = " ".join(redact_url(w) if "://" in w else w for w in str(exc).split())
                    st.last_error = msg
                    st.recorder = None
                    st.restart_after = now + RESTART_BACKOFF_S
                    log.warning("%s: cannot record: %s", eid, msg)
            elif not want and running:
                st.recorder.stop()
                st.recorder = None
                log.info("%s: recording stopped (consent withdrawn)", eid)

    # ── events ──────────────────────────────────────────────────────────────

    def _grab(self, st: CamState) -> Optional[str]:
        """One frame to a temp file: the HA snapshot when HA has the camera (no extra
        stream session), else one frame from the configured source."""
        path = os.path.join(self._tmp, f"{media.slug(st.entity_id)}-{time.time_ns()}.jpg")
        try:
            media.private_dir(self._tmp)
            if st.from_ha and self.ha is not None:
                try:
                    with open(path, "wb") as fh:
                        fh.write(self.ha.snapshot(st.entity_id))
                    return path
                except HAError:
                    if st.entity_id not in self.cfg.sources:
                        raise
            return media.grab_frame(self.cfg.sources[st.entity_id], path)
        except (HAError, media.MediaError, OSError, KeyError) as exc:
            msg = " ".join(redact_url(w) if "://" in w else w for w in str(exc).split())
            st.last_error = f"frame: {msg}"
            _unlink(path)
            return None

    def _active(self, st: CamState, now: float) -> tuple:
        """``(active, trigger name, frame path or None)`` for this poll."""
        if st.motion_entities:
            return motion_active(self._states, st.motion_entities), "motion", None
        if now < st.next_diff_at:
            return False, "frame_diff", None
        st.next_diff_at = now + self.cfg.diff_interval_s
        frame = self._grab(st)
        if frame is None:
            return False, "frame_diff", None
        if st.diff is None:
            st.diff = FrameDiffTrigger(self.cfg.diff_threshold)
        changed = st.diff.update(media.signature(frame))
        return changed, "frame_diff", frame

    def poll_events(self, now: float) -> None:
        for eid, st in self.cams.items():
            row = self.store.camera(eid) or {}
            if not row.get("events"):
                if st.open_event is not None:  # consent withdrawn mid-event: close it now
                    self._finish(st, now)
                st.tracker = st.diff = None
                continue
            if st.tracker is None:
                st.tracker = EventTracker(self.cfg.quiet_s, self.cfg.max_event_s)
            active, trigger, frame = self._active(st, now)
            action = st.tracker.update(active, now)
            if action == "start":
                st.open_event = self.store.add_event(eid, now, trigger)
                st.open_frame = frame or self._grab(st)
                frame = None
            elif action == "end":
                self._finish(st, now)
                if active:  # max_event_s cut a live event: the next one starts at once
                    st.tracker.update(True, now)
                    st.open_event = self.store.add_event(eid, now, trigger)
                    st.open_frame = frame or self._grab(st)
                    frame = None
            if frame:
                _unlink(frame)

    def _finish(self, st: CamState, now: float) -> None:
        ev_id, frame = st.open_event, st.open_frame
        st.open_event = st.open_frame = None
        if ev_id is None:
            return
        ev = self.store.event(ev_id) or {}
        fields = {"ended_at": now}
        row = self.store.camera(st.entity_id) or {}
        if row.get("record"):
            clip = media.find_clip(self.cfg.clips_path, st.entity_id,
                                   ev.get("started_at", now), self.cfg.segment_s)
            if clip:
                fields["clip_path"], fields["clip_offset_s"] = clip
        self.store.update_event(ev_id, **fields)
        self.jobs.put((ev_id, frame))

    def drain(self) -> int:
        """Summarise every queued event now (tests, and shutdown). Returns how many."""
        n = 0
        while True:
            try:
                ev_id, frame = self.jobs.get_nowait()
            except queue.Empty:
                return n
            if ev_id is not None:
                self._summarize_one(ev_id, frame)
                n += 1

    def _summarize_one(self, ev_id: int, frame: Optional[str]) -> None:
        """The frame is deleted afterwards, whatever happened: the recording is the
        footage; a summary frame is never a second copy of it."""
        try:
            if frame is None:
                summary, err = "", "no frame could be captured for this event"
            else:
                summary, err = self.summarize_fn(frame, endpoint=self.cfg.vision_endpoint,
                                                 model=self.cfg.vision_model)
            self.store.update_event(ev_id, summary=summary, summary_error=err)
        except Exception as exc:  # a store error must not kill the worker thread
            log.warning("event %s: summary not stored: %s", ev_id, exc)
        finally:
            _unlink(frame)

    # ── retention ───────────────────────────────────────────────────────────

    def prune(self, now: float, dry_run: bool = False) -> list:
        """Footage past retention, then event rows past theirs. Returns the removed
        segments; ``self.events_pruned`` holds how many event rows went."""
        removed = retention.prune(self.cfg.clips_path, max_age_s=self.cfg.max_age_s,
                                  max_bytes=self.cfg.max_bytes, now=now,
                                  protect_s=self.cfg.segment_s + 60, dry_run=dry_run)
        if removed and not dry_run:
            self.store.mark_clips_pruned(removed)
            log.info("pruned %d segment(s)", len(removed))
        self.events_pruned = 0
        if not dry_run:
            self.events_pruned = self.store.delete_events_before(now - self.cfg.event_max_age_s)
            if self.events_pruned:
                log.info("pruned %d event(s)", self.events_pruned)
        return removed

    # ── the loop ────────────────────────────────────────────────────────────

    def tick(self, now: float) -> None:
        if now >= self._next_discover:
            self.discover(now)
            self._next_discover = now + self.cfg.discover_every_s
        elif self.ha is not None and any(st.motion_entities for st in self.cams.values()):
            try:
                self._states = self.ha.states()
            except HAError as exc:
                self._states = []  # unknown is not motion (see discover)
                log.warning("states: %s", exc)
        self.reconcile_recorders(now)
        self.poll_events(now)
        if now >= self._next_prune:
            self.prune(now)
            self._next_prune = now + self.cfg.prune_every_s

    def stop_all(self) -> None:
        for st in self.cams.values():
            if st.recorder is not None:
                st.recorder.stop()
                st.recorder = None

    def run(self, stop: threading.Event, clock: Callable = time.time) -> int:
        if kill_switch():
            log.error("AWCAMS=0 on this host: refusing to record or watch")
            return 3
        shutil.rmtree(self._tmp, ignore_errors=True)  # frames a killed run left behind
        orphans = self.store.close_orphans(clock())
        if orphans:
            log.warning("closed %d event(s) a previous run left unfinished", orphans)
        worker = threading.Thread(target=self._work, args=(stop,), daemon=True)
        worker.start()
        try:
            while not stop.is_set():
                self.tick(clock())
                stop.wait(self.cfg.poll_s)
        finally:
            for st in self.cams.values():
                if st.open_event is not None:
                    self._finish(st, clock())
            self.stop_all()
            self.jobs.put((None, None))
            worker.join(timeout=60)
            shutil.rmtree(self._tmp, ignore_errors=True)  # no frame outlives the run
        return 0

    def _work(self, stop: threading.Event) -> None:
        while True:
            try:
                ev_id, frame = self.jobs.get(timeout=1.0)
            except queue.Empty:
                continue
            if ev_id is None:  # shutdown sentinel: finish what is queued, then exit
                self.drain()
                return
            self._summarize_one(ev_id, frame)


def _unlink(path: Optional[str]) -> None:
    if path:
        try:
            os.remove(path)
        except OSError:
            pass
