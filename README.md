# Keyboard Ensemble Simulator

Two keyboards plugged into **one** synthesizer, practising ensemble. The
service simulates attach/detach, key down/up and timbre changes, and returns a
replayable command stream so the same performance can be reproduced.

FastAPI + Pydantic, single process, in-memory state, `uvicorn`.

## Run it

With Docker Compose:

```bash
docker compose up --build
# open http://localhost:8000/docs and use "Try it out"
```

Locally instead:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

Then open <http://localhost:8000/docs>. A scripted end-to-end check against a
running instance:

```bash
python scripts/smoke_test.py http://localhost:8000
```

Tests: `pytest` (23 tests, including concurrent submissions, a seeded
300-operation replay, and monitor takes).

## Try it in /docs

1. `POST /connect` `{"keyboard_id": "kbd-left"}` and again with `kbd-right`.
   Keep each `connection_id` token.
2. `POST /key/down` note 60 from the left, then from the right. The second call
   returns `commands: []`: the shared voice is already sounding, and both tokens
   are listed in `sources`.
3. `POST /key/up` 60 from the left. Still sounding, only `right` remains.
   `key/up` from the right now emits `note_off`.
4. `POST /timbre` `{"timbre": "strings"}` while holding a note: the held voice
   keeps its original timbre; only the next `key/down` uses the new one.
5. `POST /disconnect`: its held keys are released (a shared voice survives if
   another connection still holds it).
6. `POST /connect` again with `kbd-left`: this is a **reconnect/takeover**. The
   old keys are released, the old token now returns `409 stale_connection` with
   the unchanged sounding list, and the new token works normally.
7. `GET /state`, `GET /audit`, `GET /audit/verify` show the state and prove the
   command log replays into the recorded sounding lists.
8. `GET /take?keyboard_id=kbd-left&start_seq=1&end_seq=<seq>` returns that
   keyboard's monitor cue list for the segment: notes it already held at the
   head sound at `time_ms: 0`, recorded presses/releases follow with
   millisecond offsets, and notes still held at the end get a `note_off` at
   `duration_ms`, so the segment plays from silence and finishes silent.

## API

| Method | Path            | Purpose |
| ------ | --------------- | ------- |
| POST   | `/connect`      | Attach a keyboard; same `keyboard_id` again = takeover |
| POST   | `/disconnect`   | Detach a keyboard, release its keys |
| POST   | `/key/down`     | Press a key (velocity 1–127) |
| POST   | `/key/up`       | Release a key |
| POST   | `/timbre`       | Change timbre for subsequent presses |
| GET    | `/state`        | Seq, current timbre, sounding list, live connections |
| GET    | `/audit`        | Replayable log of accepted operations |
| GET    | `/audit/verify` | Replay commands, check every recorded snapshot |
| GET    | `/take`         | Per-keyboard monitor take for an accepted seq range |
| GET    | `/healthz`      | Liveness (container healthcheck) |

Every accepted operation returns:

```json
{
  "seq": 4,
  "commands": [{"seq": 4, "type": "note_on", "timbre": "strings", "note": 64,
                "velocity": 100}],
  "sounding": [{"timbre": "strings", "note": 64, "velocity": 100,
                "sources": ["c-..."]}],
  "applied": true,
  "message": null,
  // connect only:
  "connection_id": "c-...", "keyboard_id": "kbd-right", "generation": 1,
  "previous_connection_id": null
}
```

`commands` holds only what *this* operation emitted (`[]` for shared presses,
redundant presses/releases and timbre changes); `sounding` is the full list
after it. Rejected operations return `seq: null` and never advance the
sequence: `404 unknown_connection` (token never issued), `409 stale_connection`
(superseded token), `400 unknown_timbre`; malformed bodies are FastAPI's `422`.

Each `/audit` entry carries `accepted_at` (wall clock) and `elapsed_ms` (whole
milliseconds since the engine started, monotonic). Take offsets are differences
of `elapsed_ms`, so a take can also be rebuilt from the audit log alone.

## Semantics

* A voice is identified by `(timbre, note)`. `note_on` fires for the first
  holder, `note_off` only when the last holder leaves; the velocity is the
  opener's.
* Timbre is pinned at press time. Changing timbre never re-timbres or cuts
  sounding voices; a key held across a change still releases against its
  original timbre.
* Re-pressing a note already held by the same connection under the same timbre
  is an idempotent no-op (`applied: false`). Pressing the same note again after
  a timbre change is a *different* voice (the same physical key reaches the
  synth under the new timbre); each `key/up` releases the most recent press of
  that note for the connection.
* Disconnect / takeover releases exactly that connection's presses, one
  `note_off` per voice that becomes unheld.
* All operations are applied under one lock in `seq` order, and the audit entry
  (commands + sounding snapshot) is written in the same critical section. Late
  operations from a superseded token are refused without touching state, so a
  disconnect/reconnect can never resurrect a note.

## Monitor takes (`GET /take`)

`GET /take?keyboard_id=…&start_seq=…&end_seq=…` compiles one keyboard's part
for an **accepted** sequence range (both ends inclusive; `1 <= start_seq <=
end_seq <= seq`, otherwise `400 invalid_range`; an id that never connected is
`404 unknown_keyboard`). It is the feed the recording engineer monitors, so it
must be playable from silence and must not inherit the other keyboard's
holding of a shared voice.

```json
{
  "keyboard_id": "kbd-left", "start_seq": 1, "end_seq": 8, "duration_ms": 1520,
  "note_on_count": 2, "note_off_count": 2,
  "commands": [
    {"time_ms": 0, "type": "note_on", "timbre": "grand-piano", "note": 60,
     "velocity": 90, "keyboard_id": "kbd-left", "origin": "head", "seq": 3},
    {"time_ms": 410, "type": "note_on", "timbre": "strings", "note": 64,
     "velocity": 80, "keyboard_id": "kbd-left", "origin": "segment", "seq": 6},
    {"time_ms": 900, "type": "note_off", "timbre": "grand-piano", "note": 60,
     "velocity": null, "keyboard_id": "kbd-left", "origin": "segment", "seq": 7},
    {"time_ms": 1520, "type": "note_off", "timbre": "strings", "note": 64,
     "velocity": null, "keyboard_id": "kbd-left", "origin": "tail", "seq": null}
  ]
}
```

* `time_ms` is the offset from the segment head (acceptance of `start_seq`);
  times are non-decreasing and `duration_ms` is the offset of the end
  operation.
* **Head**: every key this keyboard still held when the start operation ended
  gets a `note_on` at `0 ms`, with the timbre/velocity pinned at its original
  press (`origin: "head"`, `seq` = that press).
* **Segment**: every press/release this keyboard made after the head through
  the end operation, in acceptance order (`origin: "segment"`). This includes
  the keyboard's own key-up on a shared note even though the synth voice keeps
  sounding for the other keyboard, and the implicit release caused by its
  disconnect or by a same-id reconnect/takeover (`origin: "segment"`).
* **Tail**: whatever this keyboard still holds when the end operation is
  accepted gets a `note_off` at `duration_ms` (`origin: "tail"`, `seq: null`),
  so the segment finishes silent.
* A shared voice is rendered per keyboard: each take carries the selected
  keyboard's own timbre, velocity and release time. Velocity on a head onset
  is that keyboard's press velocity, not the synth opener's.
* Takes are pure reads under the engine lock: performance keeps being accepted
  while you generate them, and the same range compiles to byte-identical
  output. The per-keyboard timeline is append-only and checkpointed
  (every `TAKE_CHECKPOINT_INTERVAL` events), so a head lookup and a late range
  cost O(interval + range), never a rescan of the session.

## Layout

```
app/ensemble.py   state machine: voices, refcounts, tokens, audit/replay,
                  per-keyboard take timelines and the take compiler
app/models.py     request/response models (served in /docs)
app/main.py       FastAPI wiring and error mapping
tests/            HTTP-level tests incl. concurrency, replay and takes
scripts/          smoke_test.py for a live instance
Dockerfile, docker-compose.yml
```

## Implemented vs verified

Implemented: attach/detach/takeover, key down/up with velocity, shared-voice
reference counting, press-pinned timbre, stale-token rejection, sequenced
audit log with replay verification, per-keyboard monitor takes over accepted
sequence ranges (head onsets, ordered segment events, tail releases,
checkpointed incremental lookup), OpenAPI docs, Docker/Compose packaging.

Verified in this workspace (2026-12-01, Python 3.11, dependencies from
`requirements-dev.txt`):

* `pytest`: 23 tests pass. The original 14 cover shared-voice on/off, duplicate
  press, same-note-two-timbres, timbre pinning, disconnect/reconnect, stale
  rejection, audit replay, concurrent submissions, validation, determinism and
  a seeded 300-operation replay. The 9 new take tests cover a whole-session
  take, a shared note released first by one keyboard (each keyboard's own
  release time and velocity), head onsets at 0 ms plus tail release, disconnect
  and reconnect/takeover silencing the old connection, determinism/read-only
  behaviour while performance continues, invalid-range/unknown-keyboard
  rejection, and a late interval that provably folds no more than one
  checkpoint interval instead of rescanning ~800 events, and a seeded
  250-operation mixed session whose every take is checked against an
  independent rebuild from the audit log, plus a same-note/two-timbres take.
* The smoke test passed against a locally run `uvicorn` instance (without
  Docker), including the new cross-head shared-note and reconnect take checks.
* `docker compose config` validates. The image was **not** built or run here:
  this sandbox has no Docker daemon.

Not verified here: `docker compose up --build` and the container healthcheck.
Run them before relying on the container image.

## Known limits

* Single-process, in-memory state: every restart loses connections and audit;
  running multiple workers/replicas would give each its own state (the lock
  serializes only within one process). Takes share this lifetime.
* Timbres are fixed at startup (`ENSEMBLE_TIMBRES`, comma separated); no
  persistence, auth or rate limiting.
* `GET /audit` reads the audit from a lock-protected deep copy per request;
  fine for practice-scale sessions, not an archival log. The per-keyboard take
  timelines are likewise in memory and unbounded: they keep one small event per
  key press/release plus one held-set checkpoint per `TAKE_CHECKPOINT_INTERVAL`
  events. Compilation is O(checkpoint interval + events in range) per call.
* Take timing uses acceptance time, not the performer's intended tempo, and
  clock resolution/traffic jitter show up in `time_ms`; it is a faithful
  reconstruction of what the service accepted, not a quantised musical grid.
