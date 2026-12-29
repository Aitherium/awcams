"""Command-line interface for awcams."""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import __version__
from .config import has_userinfo, kill_switch, load, redact_url


def _store(cfg):
    from .store import Store
    return Store(cfg.db_path)


def _ha(cfg):
    from .ha import HAClient
    return HAClient(cfg.ha_url, cfg.ha_token)


def cmd_discover(cfg, args) -> int:
    from .daemon import Daemon
    from .ha import HAError
    if not cfg.ha_token and not cfg.sources:
        print("no Home Assistant token and no configured sources: nothing to discover",
              file=sys.stderr)
        return 2
    store = _store(cfg)
    d = Daemon(cfg, store, summarize_fn=lambda *a, **k: ("", ""))
    try:
        ids = d.discover(time.time())
    except HAError as exc:
        print(f"discover: {exc}", file=sys.stderr)
        return 1
    rows = []
    for eid in ids:
        st, row = d.cams[eid], store.camera(eid) or {}
        rows.append({"entity_id": eid, "name": st.name,
                     "source": redact_url(cfg.sources[eid]) if eid in cfg.sources
                     else "home-assistant stream",
                     "trigger": "motion: " + ", ".join(st.motion_entities)
                     if st.motion_entities else "frame_diff",
                     "record": bool(row.get("record")), "events": bool(row.get("events"))})
    _print(rows, args.json)
    if not ids:
        print("no cameras found (Home Assistant has no camera.* entities and no source "
              "is configured)", file=sys.stderr)
    return 0


def _print(rows, as_json: bool) -> None:
    if as_json:
        print(json.dumps(rows, indent=2))
        return
    for r in rows:
        print("  ".join(f"{k}={v}" for k, v in r.items()))


def cmd_cameras(cfg, args) -> int:
    store = _store(cfg)
    rows = store.cameras()
    if args.log:
        rows = store.consent_log()
    _print(rows, args.json)
    return 0


def cmd_consent(cfg, args, value: bool) -> int:
    store = _store(cfg)
    both = not args.record and not args.events
    try:
        row = store.set_flags(args.entity_id, by=args.by,
                              record=value if (args.record or both) else None,
                              events=value if (args.events or both) else None)
    except (KeyError, ValueError) as exc:
        print(str(exc).strip("'\""), file=sys.stderr)
        return 2
    print(f"{row['entity_id']}: record={'on' if row['record'] else 'off'} "
          f"events={'on' if row['events'] else 'off'} (by {args.by})")
    if value and has_userinfo(cfg.sources.get(args.entity_id, "")):
        print(f"warning: the configured source for {args.entity_id} carries a username/"
              "password; ffmpeg shows it on its command line to every user on this host "
              "who can run `ps`. Prefer the Home Assistant stream (no source entry), or a "
              "camera-side read-only user with no other privilege.", file=sys.stderr)
    return 0


def cmd_events(cfg, args) -> int:
    store = _store(cfg)
    since = time.time() - args.hours * 3600 if args.hours else None
    rows = store.events(args.camera, since, args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for e in rows:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e["started_at"]))
        line = e["summary"] or f"({e['summary_error'] or 'summary pending'})"
        clip = (f"  [{e['clip_path']} @{e['clip_offset_s']}s]" if e["clip_path"]
                and not e["clip_pruned"] else "")
        print(f"{when}  {e['camera']}  {line}{clip}")
    return 0


def cmd_prune(cfg, args) -> int:
    from .daemon import Daemon
    d = Daemon(cfg, _store(cfg), ha=None)
    removed = d.prune(time.time(), dry_run=args.dry_run)
    verb = "would remove" if args.dry_run else "removed"
    print(f"{verb} {len(removed)} segment(s)"
          + ("" if args.dry_run else f" and {d.events_pruned} expired event(s)"))
    for r in removed:
        print(f"  {r}")
    return 0


def cmd_run(cfg, args) -> int:
    from .api import make_server
    from .daemon import Daemon
    if kill_switch():
        print("AWCAMS=0 on this host: refusing to record or watch", file=sys.stderr)
        return 3
    logging.basicConfig(level=logging.INFO, format="%(asctime)s awcams %(message)s")
    store = _store(cfg)
    srv = None
    if args.serve:
        try:
            srv = make_server(store, cfg.clips_path, cfg.api_host, cfg.api_port,
                              cfg.api_token, cfg.api_allowed_hosts)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        logging.info("read API on http://%s:%d", cfg.api_host, cfg.api_port)
    stop = threading.Event()
    _stop_on_signals(stop)
    try:
        return Daemon(cfg, store).run(stop)
    except KeyboardInterrupt:
        stop.set()
        return 0
    finally:
        if srv is not None:
            srv.shutdown()


def _stop_on_signals(stop: threading.Event) -> None:
    """SIGTERM (docker stop, systemctl stop) and SIGHUP end the loop like Ctrl-C does,
    so ``Daemon.run`` unwinds: open events are closed and summarised, recorders close
    their segment, and the frame directory is removed. Without this, Python as PID 1
    ignores SIGTERM until the SIGKILL, and under systemd it dies without unwinding."""
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:  # Windows has no SIGHUP
            continue
        try:
            signal.signal(sig, lambda *_: stop.set())
        except ValueError:  # not the main thread (embedded use): the caller owns signals
            return


def cmd_serve(cfg, args) -> int:
    from .api import make_server
    try:
        srv = make_server(_store(cfg), cfg.clips_path, cfg.api_host, cfg.api_port,
                          cfg.api_token, cfg.api_allowed_hosts)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"awcams read API on http://{cfg.api_host}:{cfg.api_port}")
    stop = threading.Event()
    _stop_on_signals(stop)
    threading.Thread(target=lambda: (stop.wait(), srv.shutdown()), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def cmd_config(cfg, args) -> int:
    print(json.dumps(cfg.public(), indent=2))
    return 0


# ── self-test: no camera, no Home Assistant, no ffmpeg, no network beyond loopback ──

def self_test() -> int:
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError

    from .api import make_server
    from .detect import EventTracker
    from .retention import plan
    from .store import Store

    failures = []

    def check(name, ok):
        print(f"  {'ok  ' if ok else 'FAIL'} {name}")
        if not ok:
            failures.append(name)

    t = EventTracker(quiet_s=30, max_event_s=300)
    seq = [t.update(a, n) for a, n in ((False, 0), (True, 1), (True, 10), (False, 39),
                                       (False, 40), (True, 50), (True, 349), (True, 350))]
    check("tracker: start, stays open, ends after quiet, caps a stuck trigger",
          seq == [None, "start", None, None, "end", "start", None, "end"])

    with tempfile.TemporaryDirectory() as td:
        s = Store(os.path.join(td, "t.db"))
        s.upsert_camera("camera.porch", "Porch", "rtsp", 1.0)
        cam = s.camera("camera.porch")
        check("consent: a new camera records nothing and watches nothing",
              cam["record"] == 0 and cam["events"] == 0)
        try:
            s.set_flags("camera.porch", by="", record=True)
            check("consent: enabling without naming a guardian is refused", False)
        except ValueError:
            check("consent: enabling without naming a guardian is refused", True)
        s.set_flags("camera.porch", by="parent", record=True)
        check("consent: the change is logged with who made it",
              s.consent_log("camera.porch")[-1]["by_whom"] == "parent")
        if os.name == "posix":
            from .media import private_dir
            seg_dir = private_dir(Path(td) / "clips" / "camera.private")
            check("privacy: a footage directory is not group- or world-readable",
                  (seg_dir.stat().st_mode & 0o077) == 0)

        clips = Path(td) / "clips" / "camera.porch"
        clips.mkdir(parents=True)
        now = time.time()
        for i, age in enumerate((10 * 86400, 3 * 86400, 2 * 86400, 30)):
            f = clips / f"seg{i}.mkv"
            f.write_bytes(b"x" * 100)
            os.utime(f, (now - age, now - age))
        doomed = [p.name for p in plan(clips.parent, max_age_s=7 * 86400, max_bytes=150,
                                       now=now, protect_s=660)]
        check("retention: past-age first, then oldest to the cap, never the live segment",
              doomed == ["seg0.mkv", "seg1.mkv", "seg2.mkv"])

        ev = s.add_event("camera.porch", now, "motion")
        s.update_event(ev, summary="A person leaves a parcel at the door.")
        srv = make_server(s, Path(td) / "clips", "127.0.0.1", 0, token="tok")
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            try:
                urlopen(base + "/events", timeout=5)
                check("api: refuses without the bearer token", False)
            except HTTPError as exc:
                check("api: refuses without the bearer token", exc.code == 401)
            check("api: /health without the token says only that it is alive",
                  json.loads(urlopen(base + "/health", timeout=5).read()) == {"ok": True})
            try:
                urlopen(Request(base + "/events", headers={
                    "Authorization": "Bearer tok", "Host": "evil.example"}), timeout=5)
                check("api: refuses a foreign Host header (DNS rebinding)", False)
            except HTTPError as exc:
                check("api: refuses a foreign Host header (DNS rebinding)", exc.code == 421)
            body = json.loads(urlopen(Request(base + "/events", headers={
                "Authorization": "Bearer tok"}), timeout=5).read())
            check("api: lists the event with its summary",
                  body["events"][0]["summary"].startswith("A person"))
            try:
                urlopen(Request(base + "/events", data=b"{}", headers={
                    "Authorization": "Bearer tok"}), timeout=5)
                check("api: is read-only", False)
            except HTTPError as exc:
                check("api: is read-only", exc.code == 405)
        finally:
            srv.shutdown()
            srv.server_close()
        try:
            make_server(s, td, "127.0.0.1", 0, token="")
            check("api: will not start without a token, even on loopback", False)
        except ValueError:
            check("api: will not start without a token, even on loopback", True)
        s.close()

    check("redaction: credentials and HLS tokens never print",
          redact_url("rtsp://u:pw@10.0.0.5/s") == "rtsp://***@10.0.0.5/s"
          and "abc" not in redact_url("http://ha:8123/api/hls/abc/master_playlist.m3u8"))

    from .summarize import NO_ENDPOINT, endpoint_problem, summarize
    check("no cloud: no vision endpoint means no look at all",
          summarize("frame.jpg", look_fn=lambda *a: ("seen", 1)) == ("", NO_ENDPOINT))
    check("no cloud: a router port or a public host is refused",
          bool(endpoint_problem("https://127.0.0.1:8150"))
          and bool(endpoint_problem("https://api.example.com", resolve=lambda h: [
              "93.184.216.34"]))
          and endpoint_problem("http://100.64.0.38:8000") == "")

    print(f"awcams self-test: {'FAILED ' + str(len(failures)) if failures else 'all checks pass'}")
    return 1 if failures else 0


def main(argv=None) -> int:
    # GENERATED doctor intercept (gen_aw_doctor.py) -- do not edit
    _dv = locals().get("argv")
    if (_dv if _dv is not None else __import__("sys").argv[1:])[:1] == ["doctor"]:
        from ._doctor import report
        return report()
    # GENERATED repo-state intercept (gen_aw_doctor.py) -- do not edit
    try:
        from awgit import state as _aw_state
    except Exception:
        _aw_state = None
    if _aw_state is not None:
        _sv = locals().get("argv")
        if _aw_state.cli_banner(_sv if _sv is not None else __import__("sys").argv[1:]):
            return 0
    p = argparse.ArgumentParser(
        prog="awcams",
        description="Private camera recording and one-line event summaries, on storage "
                    "you own. Every camera is off until a guardian enables it.")
    p.add_argument("--version", action="version", version=f"awcams {__version__}")
    p.add_argument("--self-test", action="store_true", help="prove the core works offline")
    p.add_argument("--config", default=None, help="settings JSON (env: AWCAMS_CONFIG)")
    sub = p.add_subparsers(dest="command")

    d = sub.add_parser("discover", help="find cameras (Home Assistant + configured sources)")
    d.add_argument("--json", action="store_true")
    c = sub.add_parser("cameras", help="list known cameras and their consent flags")
    c.add_argument("--log", action="store_true", help="show the consent log instead")
    c.add_argument("--json", action="store_true")
    for name, helptext in (("enable", "a guardian turns recording/events ON for a camera"),
                           ("disable", "turn recording/events OFF for a camera")):
        e = sub.add_parser(name, help=helptext)
        e.add_argument("entity_id")
        e.add_argument("--by", required=True, help="the guardian making this change")
        e.add_argument("--record", action="store_true", help="only the recording switch")
        e.add_argument("--events", action="store_true", help="only the event-summary switch")
    ev = sub.add_parser("events", help="recent events, newest first")
    ev.add_argument("--camera", default=None)
    ev.add_argument("--hours", type=float, default=0, help="only the last N hours")
    ev.add_argument("--limit", type=int, default=50)
    ev.add_argument("--json", action="store_true")
    pr = sub.add_parser("prune", help="apply retention now")
    pr.add_argument("--dry-run", action="store_true")
    r = sub.add_parser("run", help="record + detect + summarise + prune, until stopped")
    r.add_argument("--serve", action="store_true", help="also serve the read API")
    sub.add_parser("serve", help="serve the read-only event API")
    sub.add_parser("config", help="print the effective settings (secrets as booleans)")

    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.command:
        p.print_help()
        return 0
    os.umask(0o077)  # footage, frames and the event DB: this user's alone
    try:
        cfg = load(args.config)
    except (OSError, ValueError) as exc:
        print(f"config: {exc}", file=sys.stderr)
        return 2
    handlers = {
        "discover": cmd_discover, "cameras": cmd_cameras, "events": cmd_events,
        "prune": cmd_prune, "run": cmd_run, "serve": cmd_serve, "config": cmd_config,
        "enable": lambda cf, a: cmd_consent(cf, a, True),
        "disable": lambda cf, a: cmd_consent(cf, a, False),
    }
    return handlers[args.command](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
