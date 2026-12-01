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

Tests: `pytest` (14 tests, including concurrent submissions and a seeded
300-operation replay).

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

## Layout

```
app/ensemble.py   state machine: voices, refcounts, tokens, audit/replay
app/models.py     request/response models (served in /docs)
app/main.py       FastAPI wiring and error mapping
tests/            HTTP-level tests incl. concurrency and replay
scripts/          smoke_test.py for a live instance
Dockerfile, docker-compose.yml
```

## Implemented vs verified

Implemented: attach/detach/takeover, key down/up with velocity, shared-voice
reference counting, press-pinned timbre, stale-token rejection, sequenced
audit log with replay verification, OpenAPI docs, Docker/Compose packaging.

Verified in this workspace: 14 pytest cases pass (shared voice on/off,
duplicate press, same-note-two-timbres, timbre pinning, disconnect/reconnect,
stale rejection, audit replay, concurrent submissions, validation, determinism,
and a seeded 300-operation randomized session replayed step-by-step into the
recorded snapshots); the smoke test passed twice against a live uvicorn
instance; `docker compose config` validates.

Not verified here: the image was never built or run, because this sandbox has
no Docker daemon and no privileges to start one. Run `docker compose up
--build` and the smoke script before relying on the container.

## Known limits

* Single-process, in-memory state: every restart loses connections and audit;
  running multiple workers/replicas would give each its own state (the lock
  serializes only within one process).
* Timbres are fixed at startup (`ENSEMBLE_TIMBRES`, comma separated); no
  persistence, auth or rate limiting.
* `GET /audit` reads the audit from a lock-protected deep copy per request;
  fine for practice-scale sessions, not an archival log.
