# awcams

Private camera recording and one-line event summaries, on storage you own.

awcams finds your cameras (from Home Assistant, or RTSP URLs you list), records each one
to your own disk in 10-minute segments, notices when something happens, describes each
event in one line through a local vision model, and keeps the event list in SQLite
behind a small read-only HTTP API.

The contract: **Point it at one RTSP camera, enable it, and read back a one-line
description of each event.**

## Defaults that matter

- **Every camera is off.** A newly discovered camera is neither recorded nor watched.
  `awcams enable <camera> --by <guardian>` turns it on; the change is logged with who
  made it (`awcams cameras --log`). `disable` stops the recorder within one poll.
- **No cloud, enforced.** Footage stays under the path you configure. A frame is sent
  only to the vision endpoint you name in `AWCAMS_VISION_URL`, and only if it is on this
  host or the home network (loopback, RFC 1918, 100.64/10) and is not a fleet router or
  gateway port (those can fall back to a cloud model). Unset or anything else, the
  event records `summary_error` and the frame never leaves the process.
- **Private on disk.** The CLI runs under umask 077 and every directory it makes is
  0700; event frames live in `<root>/.frames`, are deleted after their look, and the
  directory is emptied at start and removed at stop.
- **No face recognition.** Nothing here identifies people, and the summary prompt tells
  the model not to.
- **Retention: 7 days and 200 GB**, whichever bites first; the oldest segments go first,
  and the segment being written is never deleted. Events whose footage was pruned keep
  their summary and say `clip_pruned` until the event rows expire too
  (`event_retention_days`, default: the footage retention).
- **Codec copy.** Segments are the camera's own H.264/H.265 stream, never re-encoded.

## Install

```bash
pip install -e .              # recording, events, API
pip install -e ".[vision]"    # + one-line summaries through a local vision model
```

`ffmpeg` must be on `PATH`. Without the vision extra, events are still recorded and
each one carries `summary_error` saying the vision lane is not installed.

## Use

```bash
export AWCAMS_HA_URL=http://127.0.0.1:8123
export AWCAMS_HA_TOKEN=...                     # a Home Assistant long-lived token
export AWCAMS_API_TOKEN=...                    # required by `serve` / `run --serve`
export AWCAMS_VISION_URL=http://127.0.0.1:8000 # a LOCAL vision model server
awcams discover                                # cameras, their motion sensors, their source
awcams enable camera.front_door --by parent    # record + events (or --record / --events)
awcams run --serve                             # record, detect, summarise, prune; API on :8794
awcams events --hours 24
awcams prune --dry-run
awcams --self-test                             # offline proof: exit 0 only when it passed
```

A settings file (`~/.aither/awcams/config.json`, or `--config`) holds everything else.
An unknown key is an error, not a shrug. Prefer Home Assistant's stream over a
`sources` entry: an RTSP URL with `user:pass@` is visible on ffmpeg's command line to
anyone on the host who can run `ps` (`awcams enable` warns when it sees one). If a camera
needs credentials, give awcams a camera-side read-only user.

```json
{
  "root": "/srv/cams",
  "retention_days": 7,
  "max_gb": 200,
  "sources": {"camera.garage": "rtsp://192.168.1.40:554/stream1"},
  "motion_entities": {"camera.yard": ["binary_sensor.yard_occupancy"]}
}
```

## How it works

| step | how |
|---|---|
| discover | `GET /api/states` -> `camera.*`; a `binary_sensor` with device class motion/occupancy/presence named `<camera>` or `<camera>_...` pairs with it, and only with the longest such camera (override in `motion_entities`) |
| source | a configured RTSP URL wins; otherwise Home Assistant's `camera/stream` websocket command returns an HLS URL with a short-lived stream token, so the long-lived token never appears on an ffmpeg command line |
| record | `ffmpeg -c copy -f segment -segment_time 600 -strftime 1`, one process per enabled camera, restarted with backoff if it dies or if its segments stop growing for `stall_s` (180 s); its stderr is drained so a chatty stream cannot wedge it |
| detect | the camera's motion sensor if it has one; otherwise a Home Assistant snapshot every 5 s reduced to 32x32 grayscale and compared with the previous one |
| summarise | one frame per event, one look, one line; the frame is deleted afterwards (the recording is the footage) |
| store | SQLite: `cameras` (consent flags), `consent_log`, `events` (time, camera, trigger, summary, clip path + offset) |

## Read API

`GET /health`, `/cameras`, `/events?camera=&since=&limit=`, `/events/<id>`,
`/events/<id>/clip`. Read-only: nothing over HTTP can turn a camera on. It will not
start without `AWCAMS_API_TOKEN`, on any address, loopback included, and every route
but a bare `/health` (which then says only `{"ok": true}`) needs
`Authorization: Bearer <token>`. Requests whose `Host` is not the bind address,
localhost or one in `AWCAMS_API_ALLOWED_HOSTS` get 421 (DNS rebinding).

The clip route answers single byte ranges (206), so a player can seek to the event's
`clip_offset_s`. Browsers do not play Matroska: `/events/<id>/clip?remux=mp4` streams
the same footage as fragmented MP4 (codec copy, nothing written to disk), starting at
the event's offset or at `&start=<seconds>`.

`awcams run` stops cleanly on SIGTERM/SIGHUP (open events are closed and summarised,
segments closed). After a SIGKILL, the next run marks what was left open or
unsummarised with a `summary_error` and empties the frame directory.

## Switches

`AWCAMS=0` refuses to record or watch on this host. Settings via environment:
`AWCAMS_HA_URL`, `AWCAMS_HA_TOKEN` (its own token only; a shared
`HOME_ASSISTANT_TOKEN` is not read), `AWCAMS_ROOT`, `AWCAMS_DB`,
`AWCAMS_RETENTION_DAYS`, `AWCAMS_EVENT_RETENTION_DAYS`, `AWCAMS_MAX_GB`,
`AWCAMS_API_HOST`, `AWCAMS_API_PORT`, `AWCAMS_API_TOKEN`, `AWCAMS_API_ALLOWED_HOSTS`,
`AWCAMS_VISION_URL`, `AWCAMS_VISION_MODEL`.

## License

Apache-2.0.
