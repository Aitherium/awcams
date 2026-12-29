"""End to end through the daemon: fake Home Assistant, generated video, fake vision look.

Two cameras cover both lanes:
  camera.front_door  -- has a motion sensor; recorded from a configured source (a file
                        standing in for RTSP); events triggered by the sensor.
  camera.yard        -- no sensor; recorded from Home Assistant's HLS stream (websocket
                        camera/stream); events triggered by frame diff on HA snapshots.
"""
import os
import time

import pytest

from awcams.config import Config
from awcams.daemon import Daemon
from awcams.ha import HAClient
from awcams.store import Store

from conftest import TOKEN, needs_ffmpeg, probe_codec, state


def _states(motion="off"):
    return [state("camera.front_door", "streaming", friendly_name="Front door"),
            state("camera.yard", "idle", friendly_name="Yard"),
            state("binary_sensor.front_door_motion", motion, device_class="motion")]


class FakeLook:
    def __init__(self):
        self.frames = []

    def __call__(self, frame, *, endpoint="", model=""):
        assert os.path.getsize(frame) > 0  # a real frame, present while it is looked at
        self.frames.append(frame)
        return "A person walks up to the door.", ""


def _daemon(tmp_path, fake_ha, media, look):
    cfg = Config(ha_url=fake_ha.url, ha_token=TOKEN, root=str(tmp_path),
                 sources={"camera.front_door": str(media["video"])},
                 segment_s=2, quiet_s=1.0, max_event_s=60, diff_interval_s=0.0,
                 discover_every_s=3600, prune_every_s=3600)
    store = Store(cfg.db_path)
    return cfg, store, Daemon(cfg, store, HAClient(cfg.ha_url, TOKEN), summarize_fn=look)


@needs_ffmpeg
def test_nothing_is_recorded_or_watched_until_a_guardian_enables_it(tmp_path, fake_ha, media):
    fake_ha.set_states(_states("on"))
    fake_ha.snapshots = [media["black"], media["white"]]
    cfg, store, d = _daemon(tmp_path, fake_ha, media, FakeLook())
    now = time.time()
    for i in range(4):
        d.tick(now + i)
    assert sorted(c["entity_id"] for c in store.cameras()) == ["camera.front_door",
                                                              "camera.yard"]
    assert all(c["record"] == 0 and c["events"] == 0 for c in store.cameras())
    assert all(st.recorder is None for st in d.cams.values())
    assert store.count_events() == 0
    assert fake_ha.snapshot_calls == 0  # not even a look at a disabled camera
    assert not (tmp_path / "clips").exists()


@needs_ffmpeg
def test_motion_camera_records_and_gets_a_summarised_event_with_a_clip(tmp_path, fake_ha,
                                                                       media):
    fake_ha.set_states(_states("off"))
    fake_ha.snapshots = [media["white"]]
    look = FakeLook()
    cfg, store, d = _daemon(tmp_path, fake_ha, media, look)
    d.discover(time.time())
    store.set_flags("camera.front_door", by="parent", record=True, events=True)

    t = time.time()
    d.tick(t)                                # recorder starts
    rec = d.cams["camera.front_door"].recorder
    assert rec is not None and rec.running()
    time.sleep(1.5)                          # a segment exists before the event starts
    fake_ha.set_states(_states("on"))
    t = time.time()
    d.tick(t)                                # motion on -> event opens
    fake_ha.set_states(_states("off"))
    d.tick(t + 0.5)                          # still inside quiet_s
    d.tick(t + 1.5)                          # quiet -> event closes, summary queued
    assert d.drain() == 1
    rec.proc.wait(timeout=30)                # the 4 s file ends; recorder exits cleanly

    [ev] = store.events("camera.front_door")
    assert ev["trigger"] == "motion"
    assert ev["summary"] == "A person walks up to the door."
    assert ev["summary_error"] == ""
    assert ev["ended_at"] == pytest.approx(t + 1.5)
    assert ev["clip_path"].startswith("camera.front_door/")
    clip = cfg.clips_path / ev["clip_path"]
    assert clip.is_file() and probe_codec(clip) == "h264"
    assert 0 <= ev["clip_offset_s"] <= 3
    # the summary frame is gone: the recording is the footage, not a second copy
    assert look.frames and not any(os.path.exists(f) for f in look.frames)
    # the yard camera was never enabled
    assert store.events("camera.yard") == []
    d.stop_all()


@needs_ffmpeg
def test_sensorless_camera_records_from_ha_stream_and_triggers_on_frame_diff(tmp_path,
                                                                             fake_ha, media):
    fake_ha.set_states(_states("off"))
    fake_ha.snapshots = [media["black"], media["black"], media["white"]]
    look = FakeLook()
    cfg, store, d = _daemon(tmp_path, fake_ha, media, look)
    d.discover(time.time())
    store.set_flags("camera.yard", by="parent", record=True, events=True)

    t = time.time()
    d.tick(t)              # recorder starts on the HLS URL; first frame = baseline (black)
    rec = d.cams["camera.yard"].recorder
    assert rec is not None
    assert "camera/stream" in [m["type"] for m in fake_ha.ws_messages]
    assert "streamtok123" not in rec.source_shown
    d.tick(t + 0.1)        # black vs black: nothing
    assert store.count_events() == 0
    d.tick(t + 0.2)        # black -> white: an event opens
    [ev] = store.events("camera.yard")
    assert ev["trigger"] == "frame_diff" and ev["ended_at"] is None
    d.tick(t + 2.0)        # white -> black is another change: still open
    d.tick(t + 3.5)        # black -> black, 1.5 s quiet: closes
    assert d.drain() == 1
    [ev] = store.events("camera.yard")
    assert ev["ended_at"] == pytest.approx(t + 3.5)
    assert ev["summary"].startswith("A person")
    rec.proc.wait(timeout=30)
    segs = list((cfg.clips_path / "camera.yard").glob("*.mkv"))
    assert segs and probe_codec(segs[0]) == "h264"


@needs_ffmpeg
def test_withdrawing_consent_stops_the_recorder_and_closes_the_open_event(tmp_path, fake_ha,
                                                                          media):
    fake_ha.set_states(_states("on"))
    cfg, store, d = _daemon(tmp_path, fake_ha, media, FakeLook())
    fake_ha.snapshots = [media["white"]]
    d.discover(time.time())
    store.set_flags("camera.front_door", by="parent", record=True, events=True)
    t = time.time()
    d.tick(t)
    st = d.cams["camera.front_door"]
    assert st.recorder is not None and st.open_event is not None
    store.set_flags("camera.front_door", by="parent", record=False, events=False)
    d.tick(t + 0.2)
    assert st.recorder is None and st.open_event is None
    assert d.drain() == 1
    assert [r["field"] for r in store.consent_log("camera.front_door")] == [
        "record", "events", "record", "events"]


def test_no_vision_lane_is_reported_on_the_event_not_swallowed(tmp_path, monkeypatch):
    from awcams import summarize as s
    monkeypatch.setattr(s, "_default_look", lambda: None)
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"\xff\xd8not really")
    local = "http://127.0.0.1:8000"
    assert s.summarize(str(frame), endpoint=local) == ("", s.NOT_INSTALLED)

    def boom(*a):
        raise RuntimeError("endpoint down")
    summary, err = s.summarize(str(frame), look_fn=boom, endpoint=local)
    assert summary == "" and "endpoint down" in err
    assert s.summarize(str(frame), look_fn=lambda *a: ("Line one.\n\n**Two**", 5),
                       endpoint=local) == ("Line one. Two", "")
    assert "face" in s.PROMPT and "Do not identify" in s.PROMPT


def test_no_cloud_a_frame_only_goes_to_a_named_local_endpoint(tmp_path, monkeypatch):
    """Unset, awvision would probe its own candidates -- first MicroScheduler, whose
    fallback chain ends at a cloud API. So with no endpoint nothing is looked at, and
    nothing is resolved or contacted either."""
    from awcams import summarize as s
    calls = []

    def look(*a):
        calls.append(a)
        return "seen", 1

    def no_dns(host):
        raise AssertionError(f"resolved {host}")
    frame = str(tmp_path / "f.jpg")
    assert s.summarize(frame, look_fn=look, resolve=no_dns) == ("", s.NO_ENDPOINT)
    for bad in ("https://127.0.0.1:8150", "http://localhost:8777", "ftp://10.0.0.2/x",
                "http://8.8.8.8:8000"):
        summary, err = s.summarize(frame, look_fn=look, endpoint=bad)
        assert summary == "" and err, bad
    public_name = s.summarize(frame, look_fn=look, endpoint="https://vision.example.com",
                              resolve=lambda h: ["93.184.216.34"])
    assert public_name[0] == "" and "home network" in public_name[1]
    rebound = s.summarize(frame, look_fn=look, endpoint="http://dgx:8000",
                          resolve=lambda h: ["192.168.1.20", "52.1.2.3"])
    assert rebound[0] == ""  # one public answer is enough to refuse
    assert calls == []
    for ok in ("http://127.0.0.1:8000", "http://100.64.0.38:8124", "http://[::1]:8000",
               "http://192.168.1.20:8000"):
        assert s.summarize(frame, look_fn=look, endpoint=ok) == ("seen", ""), ok
    assert s.summarize(frame, look_fn=look, endpoint="http://dgx:8000",
                       resolve=lambda h: ["10.0.0.7"]) == ("seen", "")
    assert calls[-1][2] == "http://dgx:8000"  # the endpoint is passed, never None


def test_ha_going_down_does_not_hold_a_motion_sensor_on(tmp_path):
    from awcams.ha import HAError

    class FlakyHA:
        down = False

        def states(self):
            if self.down:
                raise HAError("GET /api/states: connection refused")
            return [state("camera.porch", "idle"),
                    state("binary_sensor.porch_motion", "on", device_class="motion")]

        def snapshot(self, eid):
            raise HAError("down")

    cfg = Config(root=str(tmp_path), quiet_s=1.0, max_event_s=5.0, discover_every_s=3600,
                 prune_every_s=3600)
    store = Store(cfg.db_path)
    ha = FlakyHA()
    d = Daemon(cfg, store, ha, summarize_fn=lambda *a, **k: ("", "x"))
    t = 1000.0
    d.tick(t)
    store.set_flags("camera.porch", by="parent", events=True)
    d.tick(t + 0.1)
    assert store.count_events() == 1          # motion on: one event
    ha.down = True
    for i in range(1, 60):                    # a minute of HA outage, max_event_s = 5
        d.tick(t + i)
    assert store.count_events() == 1          # no storm of new frameless events
    assert d.cams["camera.porch"].open_event is None


def test_a_live_recorder_that_stops_writing_is_restarted(tmp_path):
    import subprocess
    import sys

    def popen(argv, **kw):  # alive, writes nothing, exits on ffmpeg's "q"
        return subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read(1)"], **kw)

    cfg = Config(root=str(tmp_path), sources={"camera.x": "rtsp://10.0.0.9/live"},
                 stall_s=60, discover_every_s=3600, prune_every_s=3600)
    store = Store(cfg.db_path)
    d = Daemon(cfg, store, ha=None, popen=popen)
    d.discover(time.time())
    store.set_flags("camera.x", by="parent", record=True)
    t = time.time()
    d.tick(t)
    st = d.cams["camera.x"]
    rec = st.recorder
    assert rec is not None and rec.running()
    d.tick(t + 30)                            # inside stall_s: left alone
    assert st.recorder is rec
    d.tick(t + 61)                            # a minute with no segment growth
    assert st.recorder is None and st.last_error.startswith("stalled")
    assert rec.proc.poll() is not None        # the hung process is gone
    d.tick(t + 61 + 31)                       # after the backoff: a fresh recorder
    assert st.recorder is not None and st.recorder is not rec
    d.stop_all()
