"""Store, retention bookkeeping, config, and the read-only API."""
import json
import os
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from awcams import config as cfgmod
from awcams.api import make_server
from awcams.cli import main
from awcams.config import Config
from awcams.daemon import Daemon
from awcams.store import Store


@pytest.fixture
def served(tmp_path):
    store = Store(tmp_path / "e.db")
    clips = tmp_path / "clips"
    (clips / "camera.porch").mkdir(parents=True)
    srv = make_server(store, clips, "127.0.0.1", 0, API_TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield store, clips, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


API_TOKEN = "api-tok"


def _get(url, **headers):
    req = Request(url, headers={"Authorization": f"Bearer {API_TOKEN}", **headers})
    with urlopen(req, timeout=5) as r:
        return r.status, r.headers.get("Content-Type"), r.read()


def test_api_serves_cameras_events_and_the_clip(served):
    store, clips, base = served
    store.upsert_camera("camera.porch", "Porch", "rtsp")
    seg = clips / "camera.porch" / "20261007-101000.mkv"
    seg.write_bytes(b"MKVDATA")
    ev = store.add_event("camera.porch", 100.0, "motion")
    store.update_event(ev, ended_at=130.0, summary="A cat crosses the porch.",
                       clip_path="camera.porch/20261007-101000.mkv", clip_offset_s=12.0)
    assert json.loads(_get(base + "/health")[2])["events"] == 1
    cams = json.loads(_get(base + "/cameras")[2])["cameras"]
    assert cams[0]["record"] == 0
    evs = json.loads(_get(base + "/events?camera=camera.porch&since=50")[2])["events"]
    assert evs[0]["summary"] == "A cat crosses the porch." and evs[0]["clip_offset_s"] == 12.0
    assert json.loads(_get(base + "/events?since=500")[2])["events"] == []
    status, ctype, body = _get(base + f"/events/{ev}/clip")
    assert (status, ctype, body) == (200, "video/x-matroska", b"MKVDATA")


def test_api_will_not_serve_outside_the_clips_root_or_a_pruned_clip(served, tmp_path):
    store, clips, base = served
    (tmp_path / "secret.mkv").write_bytes(b"nope")
    bad = store.add_event("camera.porch", 1.0, "motion")
    store.update_event(bad, clip_path="../secret.mkv")
    with pytest.raises(HTTPError) as e:
        _get(base + f"/events/{bad}/clip")
    assert e.value.code == 404
    gone = store.add_event("camera.porch", 2.0, "motion")
    store.update_event(gone, clip_path="camera.porch/x.mkv", clip_pruned=1)
    with pytest.raises(HTTPError) as e:
        _get(base + f"/events/{gone}/clip")
    assert e.value.code == 404
    with pytest.raises(HTTPError) as e:
        urlopen(Request(base + "/events", data=b"{}", method="POST"), timeout=5)
    assert e.value.code == 405


def test_prune_deletes_old_footage_and_marks_its_events(tmp_path):
    cfg = Config(root=str(tmp_path), retention_days=7, max_gb=200)
    store = Store(cfg.db_path)
    d = Daemon(cfg, store, ha=None)
    cam = cfg.clips_path / "camera.porch"
    cam.mkdir(parents=True)
    now = time.time()
    old, new = cam / "20260901-000000.mkv", cam / "20261007-000000.mkv"
    for f, age in ((old, 8 * 86400), (new, 60)):
        f.write_bytes(b"x")
        os.utime(f, (now - age, now - age))
    (cam / "notes.txt").write_text("not footage")
    os.utime(cam / "notes.txt", (now - 99 * 86400,) * 2)
    e_old = store.add_event("camera.porch", now - 8 * 86400, "motion")
    store.update_event(e_old, clip_path="camera.porch/20260901-000000.mkv")
    assert d.prune(now, dry_run=True) == ["camera.porch/20260901-000000.mkv"]
    assert old.exists()
    assert d.prune(now) == ["camera.porch/20260901-000000.mkv"]
    assert not old.exists() and new.exists() and (cam / "notes.txt").exists()
    assert store.event(e_old)["clip_pruned"] == 1


def test_config_unknown_key_is_an_error_and_tokens_never_print(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"retention_dayz": 30}))
    with pytest.raises(ValueError, match="retention_dayz"):
        cfgmod.load(str(p), env={})
    p.write_text(json.dumps({"sources": {"camera.a": "rtsp://admin:pw@10.0.0.2/s"}}))
    # the camera lane runs on its OWN token only; a shared HA token is never picked up
    assert cfgmod.load(str(p), env={"HOME_ASSISTANT_TOKEN": "shared"}).ha_token == ""
    cfg = cfgmod.load(str(p), env={"AWCAMS_HA_TOKEN": "sekrit", "AWCAMS_MAX_GB": "50"})
    assert cfg.ha_token == "sekrit" and cfg.max_gb == 50.0
    assert cfg.retention_days == 7.0 and cfg.segment_s == 600
    pub = json.dumps(cfg.public())
    assert "sekrit" not in pub and "admin:pw" not in pub
    assert "sekrit" not in repr(cfg)
    assert cfgmod.slug("../../etc/camera.x") == "_.._etc_camera.x"


def test_cli_enable_requires_a_guardian_and_a_known_camera(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AWCAMS_ROOT", str(tmp_path))
    monkeypatch.setenv("AWCAMS_CONFIG", str(tmp_path / "none.json"))
    assert main(["enable", "camera.porch", "--by", "parent"]) == 2
    Store(tmp_path / "awcams.db").upsert_camera("camera.porch", "Porch", "rtsp")
    assert main(["enable", "camera.porch", "--by", " "]) == 2
    assert main(["enable", "camera.porch", "--by", "parent", "--events"]) == 0
    assert "record=off events=on" in capsys.readouterr().out
    assert main(["cameras", "--log", "--json"]) == 0
    log = json.loads(capsys.readouterr().out)
    assert [(r["field"], r["value"], r["by_whom"]) for r in log] == [("events", 1, "parent")]


def test_self_test_passes():
    assert main(["--self-test"]) == 0


def test_run_loop_honours_the_kill_switch_and_stops_cleanly(tmp_path, monkeypatch):
    cfg = Config(root=str(tmp_path), poll_s=0.05)
    d = Daemon(cfg, Store(cfg.db_path), ha=None)
    stop = threading.Event()
    monkeypatch.setenv("AWCAMS", "0")
    assert d.run(stop) == 3
    monkeypatch.delenv("AWCAMS")
    threading.Timer(0.3, stop.set).start()
    assert d.run(stop) == 0
    assert not os.path.exists(d._tmp)  # the temp frame dir does not outlive the run


def test_api_refuses_to_start_without_a_token_on_any_bind(tmp_path):
    store = Store(tmp_path / "e.db")
    for host in ("127.0.0.1", "localhost", "0.0.0.0"):
        with pytest.raises(ValueError, match="AWCAMS_API_TOKEN"):
            make_server(store, tmp_path, host, 0, "")


def test_api_auth_host_check_and_a_bare_health(served):
    store, clips, base = served
    store.upsert_camera("camera.kids_room", "Kids", "ha_stream")
    store.add_event("camera.kids_room", 1.0, "motion")
    with pytest.raises(HTTPError) as e:
        urlopen(base + "/events", timeout=5)          # no token, even on loopback
    assert e.value.code == 401
    with pytest.raises(HTTPError) as e:
        _get(base + "/cameras", Host="evil.example")  # a DNS-rebound page
    assert e.value.code == 421
    with urlopen(base + "/health", timeout=5) as r:   # liveness for the healthcheck
        assert json.loads(r.read()) == {"ok": True}
    assert json.loads(_get(base + "/health")[2]) == {"ok": True, "cameras": 1, "events": 1}
    assert _get(base + "/health", Host="localhost:8794")[0] == 200


def test_clip_honours_a_single_byte_range(served):
    store, clips, base = served
    (clips / "camera.porch" / "20261007-101000.mkv").write_bytes(b"0123456789")
    ev = store.add_event("camera.porch", 1.0, "motion")
    store.update_event(ev, clip_path="camera.porch/20261007-101000.mkv", clip_offset_s=3.0)
    url = base + f"/events/{ev}/clip"
    req = Request(url, headers={"Authorization": f"Bearer {API_TOKEN}", "Range": "bytes=2-5"})
    with urlopen(req, timeout=5) as r:
        assert r.status == 206 and r.read() == b"2345"
        assert r.headers["Content-Range"] == "bytes 2-5/10"
        assert r.headers["Accept-Ranges"] == "bytes"
    req = Request(url, headers={"Authorization": f"Bearer {API_TOKEN}", "Range": "bytes=-3"})
    with urlopen(req, timeout=5) as r:
        assert r.status == 206 and r.read() == b"789"
    req = Request(url, headers={"Authorization": f"Bearer {API_TOKEN}", "Range": "bytes=50-"})
    with pytest.raises(HTTPError) as e:
        urlopen(req, timeout=5)
    assert e.value.code == 416 and e.value.headers["Content-Range"] == "bytes */10"


def test_clip_remuxes_to_mp4_for_a_browser(served, media):
    import subprocess

    from conftest import probe_codec
    store, clips, base = served
    seg = clips / "camera.porch" / "20261007-101000.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i",
                    str(media["video"]), "-c", "copy", str(seg)], check=True)
    ev = store.add_event("camera.porch", 1.0, "motion")
    store.update_event(ev, clip_path="camera.porch/20261007-101000.mkv", clip_offset_s=1.0)
    status, ctype, body = _get(base + f"/events/{ev}/clip?remux=mp4")
    assert (status, ctype) == (200, "video/mp4") and body[4:8] == b"ftyp"
    out = seg.parent / "remuxed.mp4"
    out.write_bytes(body)
    assert probe_codec(out) == "h264"  # copied, not re-encoded
    with pytest.raises(HTTPError) as e:
        _get(base + f"/events/{ev}/clip?remux=webm")
    assert e.value.code == 400


def test_prune_expires_old_event_rows_but_not_open_ones(tmp_path):
    cfg = Config(root=str(tmp_path), retention_days=7)
    store = Store(cfg.db_path)
    d = Daemon(cfg, store, ha=None)
    now = time.time()
    old = store.add_event("camera.porch", now - 8 * 86400, "motion")
    store.update_event(old, ended_at=now - 8 * 86400 + 30, summary="Two children play.")
    still_open = store.add_event("camera.porch", now - 9 * 86400, "motion")
    recent = store.add_event("camera.porch", now - 3600, "motion")
    store.update_event(recent, ended_at=now - 3500)
    d.prune(now, dry_run=True)
    assert store.event(old) is not None
    d.prune(now)
    assert d.events_pruned == 1
    assert store.event(old) is None
    assert store.event(still_open) is not None and store.event(recent) is not None
    cfg.event_retention_days = 30.0                     # an explicit longer window
    e2 = store.add_event("camera.porch", now - 10 * 86400, "motion")
    store.update_event(e2, ended_at=now - 10 * 86400)
    d.prune(now)
    assert store.event(e2) is not None


def test_run_closes_events_a_killed_run_left_and_removes_its_frames(tmp_path):
    cfg = Config(root=str(tmp_path), poll_s=0.05)
    store = Store(cfg.db_path)
    t = time.time() - 600  # recent: inside event retention, so prune keeps them
    left_open = store.add_event("camera.porch", t, "motion")
    unsummarised = store.add_event("camera.porch", t + 1, "motion")
    store.update_event(unsummarised, ended_at=t + 2)
    done = store.add_event("camera.porch", t + 3, "motion")
    store.update_event(done, ended_at=t + 4, summary="A cat.")
    frames = cfg.root_path / ".frames"
    frames.mkdir(parents=True)
    (frames / "camera.porch-1.jpg").write_bytes(b"\xff\xd8a leftover frame")
    d = Daemon(cfg, store, ha=None)
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    assert d.run(stop) == 0
    assert "mid-event" in store.event(left_open)["summary_error"]
    assert store.event(left_open)["ended_at"] is not None
    assert "before this event was summarised" in store.event(unsummarised)["summary_error"]
    assert store.event(done)["summary_error"] == "" and store.event(done)["summary"] == "A cat."
    assert not frames.exists()


def test_run_serve_without_a_token_exits_2_not_a_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AWCAMS_ROOT", str(tmp_path))
    monkeypatch.setenv("AWCAMS_CONFIG", str(tmp_path / "none.json"))
    monkeypatch.delenv("AWCAMS_API_TOKEN", raising=False)
    monkeypatch.delenv("AWCAMS", raising=False)
    assert main(["run", "--serve"]) == 2
    assert "AWCAMS_API_TOKEN" in capsys.readouterr().err
    assert main(["serve"]) == 2


def test_sigterm_stops_the_run_loop_so_it_unwinds():
    import signal

    from awcams.cli import _stop_on_signals
    before = signal.getsignal(signal.SIGTERM)
    stop = threading.Event()
    try:
        _stop_on_signals(stop)
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler) and handler is not before
        handler(signal.SIGTERM, None)
        assert stop.is_set()
    finally:
        signal.signal(signal.SIGTERM, before)
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, signal.SIG_DFL)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_footage_and_the_event_db_are_private(tmp_path):
    from awcams.media import private_dir
    loose = tmp_path / "root"
    loose.mkdir(mode=0o755)
    os.chmod(loose, 0o755)
    private_dir(loose)
    assert loose.stat().st_mode & 0o077 == 0
    store = Store(tmp_path / "db" / "awcams.db")
    store.add_event("camera.porch", 1.0, "motion")
    assert (tmp_path / "db").stat().st_mode & 0o077 == 0
    assert os.stat(tmp_path / "db" / "awcams.db").st_mode & 0o077 == 0


def test_summarize_rejects_empty_dns_and_public_ipv4_mapped_ipv6_and_bounds_one_line():
    from awcams.summarize import endpoint_problem, one_line

    assert "no addresses" in endpoint_problem("http://empty.local:8098", resolve=lambda _: [])
    assert "not on this host" in endpoint_problem(
        "http://mapped-public.local:8098", resolve=lambda _: ["::ffff:8.8.8.8"]
    )
    assert endpoint_problem(
        "http://mapped-lan.local:8098", resolve=lambda _: ["::ffff:192.168.1.50"]
    ) == ""
    out = one_line("X" * 300, limit=50)
    assert len(out) <= 50 and out.endswith(".")
    assert one_line("hello", limit=0) == ""


def test_api_rejects_non_finite_since_query(tmp_path):
    import urllib.error
    import urllib.request

    from awcams.api import make_server

    store = Store(tmp_path / "awcams.db")
    srv = make_server(store, tmp_path / "clips", port=0, token="tok")
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        for bad in ("nan", "inf", "-inf"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/events?since={bad}",
                headers={"Authorization": "Bearer tok"},
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req, timeout=5)
            assert exc.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_redact_text_and_recorder_exit_reason_scrub_quoted_urls(tmp_path):
    import io
    import types

    from awcams.config import redact_text
    from awcams.media import Recorder

    line = (
        "Error opening input file 'rtsp://alice:s3cr3t@192.168.1.50:554/stream1': "
        "also [http://ha.local/api/hls/tok12345/master.m3u8]"
    )
    scrubbed = redact_text(line)
    assert "s3cr3t" not in scrubbed and "tok12345" not in scrubbed
    assert "'rtsp://***@192.168.1.50:554/stream1':" in scrubbed
    assert "[http://ha.local/api/hls/***/master.m3u8]" in scrubbed

    rec = Recorder("camera.porch", "rtsp://alice:s3cr3t@192.168.1.50:554/stream1", tmp_path, 60)
    rec.proc = types.SimpleNamespace(
        poll=lambda: 1,
        returncode=1,
        stderr=io.BytesIO(line.encode("utf-8")),
    )
    reason = rec.exit_reason()
    assert "s3cr3t" not in reason and "tok12345" not in reason


def test_set_flags_rolls_back_camera_update_if_consent_log_insert_fails(tmp_path):
    import sqlite3

    store = Store(tmp_path / "awcams.db")
    store.upsert_camera("camera.porch", "Porch", "rtsp")
    # Force INSERT INTO consent_log to fail via SQLite trigger
    store._db.execute(
        "CREATE TRIGGER fail_consent BEFORE INSERT ON consent_log "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    store._db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        store.set_flags("camera.porch", by="owner", record=True)
    # Trigger another write to verify no uncommitted UPDATE lingered on the connection
    store.add_event("camera.porch", 10.0, "motion")
    cam = store.camera("camera.porch")
    assert cam["record"] == 0
    assert store.consent_log() == []


