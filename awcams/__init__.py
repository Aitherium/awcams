"""awcams: private camera recording and one-line event summaries, on storage you own.

Discover cameras from Home Assistant (or name them yourself), record each one in
codec-copy ffmpeg segments under a path you choose with a retention cap, notice
events cheaply (a motion sensor if the camera has one, a 32x32 frame diff if not),
describe each event in one line through a local vision model, and keep the event
list in SQLite behind a small read-only HTTP API.

Off by default, per camera: nothing is recorded and nothing is looked at until a
named guardian turns it on (``awcams enable``). No cloud, no face recognition.
"""

__version__ = "0.1.0"
