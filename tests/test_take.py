"""Tests for the recording-engineer monitor take (GET /take)."""

from __future__ import annotations

import random
from typing import Any, Dict, List, Tuple

import pytest
from fastapi.testclient import TestClient

from app import ensemble as ensemble_module
from app.main import create_app

TIMBRES = ["grand-piano", "strings", "organ"]


@pytest.fixture()
def client() -> TestClient:
    return TestClient(create_app(available_timbres=TIMBRES, default_timbre="grand-piano"))


def connect(client: TestClient, keyboard_id: str) -> Dict[str, Any]:
    resp = client.post("/connect", json={"keyboard_id": keyboard_id})
    assert resp.status_code == 200, resp.text
    return resp.json()


def down(client, cid, note, velocity=100):
    resp = client.post(
        "/key/down", json={"connection_id": cid, "note": note, "velocity": velocity}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def up(client, cid, note):
    resp = client.post("/key/up", json={"connection_id": cid, "note": note})
    assert resp.status_code == 200, resp.text
    return resp.json()


def timbre(client, cid, name):
    resp = client.post("/timbre", json={"connection_id": cid, "timbre": name})
    assert resp.status_code == 200, resp.text
    return resp.json()


def take(client, keyboard_id, start_seq, end_seq):
    resp = client.get(
        "/take",
        params={"keyboard_id": keyboard_id, "start_seq": start_seq, "end_seq": end_seq},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def cues(t: Dict[str, Any]) -> List[tuple]:
    """(time_ms, type, timbre, note, velocity, origin) per command."""
    return [
        (c["time_ms"], c["type"], c["timbre"], c["note"], c["velocity"], c["origin"])
        for c in t["commands"]
    ]


def test_whole_session_is_ordered_playable_and_ends_silent(client):
    left = connect(client, "kbd-left")["connection_id"]
    right = connect(client, "kbd-right")["connection_id"]
    down(client, left, 60, velocity=90)  # note_on grand-piano/60
    down(client, right, 60, velocity=50)  # shared press, no synth command
    up(client, left, 60)                  # left releases while shared
    up(client, right, 60)                 # last holder -> synth note_off
    last_seq = client.get("/state").json()["seq"]

    t = take(client, "kbd-left", 1, last_seq)
    assert t["keyboard_id"] == "kbd-left"
    assert (t["start_seq"], t["end_seq"]) == (1, last_seq)
    assert t["note_on_count"] == 1 and t["note_off_count"] == 1

    silent = cues(t)
    assert [c[1] for c in silent] == ["note_on", "note_off"]
    # The take is offset from the head (acceptance of seq 1), not from the press.
    assert silent[0][0] >= 0
    # Left's own part: its timbre, its velocity, and its own key-up time.
    assert silent[0][2:] == ("grand-piano", 60, 90, "segment")
    assert silent[1][2:] == ("grand-piano", 60, None, "segment")
    assert silent[0][0] < silent[1][0] <= t["duration_ms"]
    # Times are non-decreasing: the cue list plays in order from silence.
    assert [c[0] for c in silent] == sorted(c[0] for c in silent)
    assert silent[-1][1] == "note_off"


def test_shared_note_uses_selected_keyboards_own_release_time(client):
    """Two players hold the same note; each keyboard's monitor differs."""
    left = connect(client, "kbd-left")["connection_id"]
    right = connect(client, "kbd-right")["connection_id"]
    down(client, left, 60, velocity=90)   # left opens the voice
    down(client, right, 60, velocity=50)  # right shares (velocity 50)
    l_up = up(client, left, 60)           # left lets go first
    # The synth voice is still sounding here (right holds it).
    assert client.get("/state").json()["sounding"] != []

    # Left's take: opens at its press with its own velocity, stops at its own
    # key-up -- it must NOT keep sounding until right releases.
    left_take = take(client, "kbd-left", 1, l_up["seq"])
    left_cues = cues(left_take)
    assert [(c[1], c[2], c[3], c[4]) for c in left_cues] == [
        ("note_on", "grand-piano", 60, 90),
        ("note_off", "grand-piano", 60, None),
    ]
    assert left_cues[1][0] == left_take["duration_ms"]  # stops at the head-range end
    assert left_cues[0][0] < left_cues[1][0]

    # Right's take over the same seq range: opens at *its* press (velocity 50),
    # nothing else, and the tail release because right is still holding.
    right_take = take(client, "kbd-right", 1, l_up["seq"])
    r_cues = cues(right_take)
    assert [(c[1], c[2], c[3], c[4]) for c in r_cues] == [
        ("note_on", "grand-piano", 60, 50),
        ("note_off", "grand-piano", 60, None),
    ]
    assert r_cues[0][5] == "segment"
    assert r_cues[1][5] == "tail"
    assert r_cues[1][0] == right_take["duration_ms"]


def test_notes_held_at_head_start_at_zero_then_restore_to_end(client):
    left = connect(client, "kbd-left")["connection_id"]
    held = down(client, left, 60, velocity=90)  # already down before the head
    down(client, left, 64, velocity=70)
    up(client, left, 64)
    head_seq = client.get("/state").json()["seq"]  # head: 60 still down
    down(client, left, 67, velocity=80)            # after the head
    up(client, left, 60)
    end_seq = client.get("/state").json()["seq"]

    t = take(client, "kbd-left", head_seq, end_seq)
    cs = cues(t)
    # 60 was held when the head operation ended -> onset at 0 ms.
    assert cs[0] == (0, "note_on", "grand-piano", 60, 90, "head")
    assert cs[0][0] == 0
    # Then the recorded events after the head, in acceptance order, followed by
    # the tail release for 67 (still held when the segment ended).
    assert [(c[1], c[3], c[4], c[5]) for c in cs[1:]] == [
        ("note_on", 67, 80, "segment"),
        ("note_off", 60, None, "segment"),
        ("note_off", 67, None, "tail"),
    ]
    # 67's tail release lands at the segment end.
    assert cs[-1] == (
        t["duration_ms"],
        "note_off",
        "grand-piano",
        67,
        None,
        "tail",
    )
    # A head press keeps the original press and its 0 ms onset.
    assert cs[0][0] < cs[1][0]
    assert held["seq"] < head_seq


def test_disconnect_and_reconnect_silence_the_old_connection(client):
    left = connect(client, "kbd-left")["connection_id"]
    right = connect(client, "kbd-right")["connection_id"]
    down(client, left, 60)
    down(client, right, 60)          # shared; left disconnects, right keeps it
    bye = client.post("/disconnect", json={"connection_id": left}).json()
    # Synth voice survives on right...
    assert [v["note"] for v in bye["sounding"]] == [60]

    t = take(client, "kbd-left", 1, bye["seq"])
    cs = cues(t)
    # Left's part opens and then stops on its own disconnect, even though the
    # shared synth voice is still sounding under right.
    assert [(c[1], c[3], c[5]) for c in cs] == [
        ("note_on", 60, "segment"),
        ("note_off", 60, "segment"),
    ]
    assert cs[-1][0] == t["duration_ms"]

    # Reconnect/takeover of a keyboard with a held key: the old connection's
    # note is closed in its take at the reconnect operation.
    left2 = connect(client, "kbd-left")["connection_id"]
    down(client, left2, 72)
    again = connect(client, "kbd-left")  # takeover, seq T
    assert again["previous_connection_id"] == left2
    t2 = take(client, "kbd-left", 1, again["seq"])
    cs2 = cues(t2)
    assert (cs2[-1][1], cs2[-1][3], cs2[-1][5]) == ("note_off", 72, "segment")
    assert cs2[-1][0] == t2["duration_ms"]


def test_take_is_deterministic_and_does_not_disturb_performance(client):
    left = connect(client, "kbd-left")["connection_id"]
    right = connect(client, "kbd-right")["connection_id"]
    down(client, left, 60, velocity=91)
    down(client, right, 60, velocity=33)
    up(client, left, 60)
    end = client.get("/state").json()["seq"]

    seq_before = client.get("/state").json()["seq"]
    first = take(client, "kbd-left", 1, end)
    second = take(client, "kbd-left", 1, end)
    assert first == second  # same interval -> identical result
    assert client.get("/state").json()["seq"] == seq_before

    # Generating a take is a read: the ensemble still accepts performances and
    # the audit stays replayable.
    down(client, right, 64, velocity=77)  # other keyboard: no effect on the take
    assert client.get("/state").json()["seq"] == seq_before + 1
    assert client.get("/audit/verify").json()["ok"] is True
    assert take(client, "kbd-left", 1, seq_before + 1)["commands"] == first["commands"]

    # A press on the selected keyboard after the old end extends its take.
    down(client, left, 67, velocity=55)
    extended = take(client, "kbd-left", 1, seq_before + 2)
    assert extended["commands"] != first["commands"]
    assert cues(extended)[-1] == (
        extended["duration_ms"], "note_off", "grand-piano", 67, None, "tail"
    )


def test_invalid_take_requests_are_rejected_without_state_change(client):
    connect(client, "kbd-left")
    seq = client.get("/state").json()["seq"]

    unknown = client.get(
        "/take", params={"keyboard_id": "ghost", "start_seq": 1, "end_seq": seq}
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"] == "unknown_keyboard"

    for start, end in ((0, seq), (2, 1), (1, seq + 1)):
        resp = client.get(
            "/take",
            params={"keyboard_id": "kbd-left", "start_seq": start, "end_seq": end},
        )
        if start < 1:
            # Query-level bound is enforced by FastAPI.
            assert resp.status_code == 422, (start, end, resp.text)
        else:
            assert resp.status_code == 400, (start, end, resp.text)
            assert resp.json()["error"] == "invalid_range"

    assert client.get("/state").json()["seq"] == seq


def test_late_intervals_do_not_rescan_the_whole_session(client, monkeypatch):
    """Compiling a late range folds at most one checkpoint interval."""
    cid = connect(client, "kbd-left")["connection_id"]
    for note in range(400):
        down(client, cid, note % 128, velocity=100)
        up(client, cid, note % 128)
    end = client.get("/state").json()["seq"]

    engine = client.app.state.engine
    timeline = engine._timelines["kbd-left"]
    assert len(timeline.events) > 4 * ensemble_module.TAKE_CHECKPOINT_INTERVAL

    original = ensemble_module._KeyboardTimeline._fold
    folded: List[int] = []

    def counting_fold(self, start, stop, held=None):
        folded.append(stop - start)
        return original(self, start, stop, held)

    monkeypatch.setattr(ensemble_module._KeyboardTimeline, "_fold", counting_fold)
    t = take(client, "kbd-left", end - 10, end)
    assert t["commands"] != []
    # Bounded by the checkpoint interval, not by the ~800 recorded events.
    assert folded and max(folded) <= ensemble_module.TAKE_CHECKPOINT_INTERVAL
    assert max(folded) < len(timeline.events)

    # And the compiled result matches a from-scratch reconstruction.
    reference = ensemble_module._KeyboardTimeline()
    reference.events = list(timeline.events)
    reference.seqs = list(timeline.seqs)
    for i in range(ensemble_module.TAKE_CHECKPOINT_INTERVAL, len(reference.events) + 1,
                   ensemble_module.TAKE_CHECKPOINT_INTERVAL):
        reference.checkpoints.append(reference._fold(0, i))
        reference.checkpoint_indexes.append(i)
    monkeypatch.undo()

    engine_take = engine.take("kbd-left", end - 10, end)
    assert engine_take == take(client, "kbd-left", end - 10, end)
    # Checkpoint math agrees with folding everything from the start.
    assert timeline.state_after(end) == reference.state_after(end)


def _reference_take(
    entries: List[Dict[str, Any]], keyboard_id: str, start_seq: int, end_seq: int
) -> List[Dict[str, Any]]:
    """Rebuild one keyboard's take from the audit log alone (no engine state).

    Walks every accepted operation in sequence order, tracking each
    connection's physically held keys, mirroring disconnect and takeover
    releases, and attributing each press/release to the keyboard that made it.
    """
    times = {e["seq"]: e["elapsed_ms"] for e in entries}
    held: Dict[str, Dict[Tuple[str, int], int]] = {}
    keyboard: Dict[str, str] = {}
    own: List[Tuple[int, str, str, int, int, str]] = []  # seq, kind, t, n, vel, kb

    def close(connection_id: str, seq: int) -> None:
        keyboard_id_ = keyboard.pop(connection_id, None)
        for key in sorted(held.pop(connection_id, {})):
            own.append((seq, "note_off", key[0], key[1], 0, keyboard_id_))

    for entry in sorted(entries, key=lambda e: e["seq"]):
        seq, op, detail = entry["seq"], entry["op"], entry["detail"]
        cid = entry["connection_id"]
        if op == "connect":
            previous = detail.get("previous_connection_id")
            if previous is not None:
                close(previous, seq)
            held[cid] = {}
            keyboard[cid] = entry["keyboard_id"]
        elif op == "disconnect":
            close(cid, seq)
        elif op == "key_down" and not detail.get("repeat"):
            key = (detail["timbre"], detail["note"])
            held[cid][key] = detail["velocity"]
            own.append(
                (seq, "note_on", key[0], key[1], detail["velocity"], keyboard[cid])
            )
        elif op == "key_up" and detail.get("held", True):
            key = (detail["timbre"], detail["note"])
            held[cid].pop(key, None)
            own.append((seq, "note_off", key[0], key[1], 0, keyboard[cid]))

    head_at, end_at = times[start_seq], times[end_seq]
    at_head: Dict[Tuple[str, int], Tuple[int, int]] = {}
    for seq, kind, timbre, note, velocity, kb in own:
        if kb == keyboard_id and seq <= start_seq:
            if kind == "note_on":
                at_head[(timbre, note)] = (seq, velocity)
            else:
                at_head.pop((timbre, note), None)

    def cue(time_ms, kind, timbre, note, velocity, origin, seq):
        return {
            "time_ms": time_ms,
            "type": kind,
            "timbre": timbre,
            "note": note,
            "velocity": velocity,
            "keyboard_id": keyboard_id,
            "origin": origin,
            "seq": seq,
        }

    commands = [
        cue(0, "note_on", key[0], key[1], velocity, "head", seq)
        for key, (seq, velocity) in sorted(at_head.items(), key=lambda kv: (kv[1][0], kv[0]))
    ]
    still = dict(at_head)
    for seq, kind, timbre, note, velocity, kb in own:
        if kb != keyboard_id or not (start_seq < seq <= end_seq):
            continue
        time_ms = max(0, times[seq] - head_at)
        commands.append(
            cue(time_ms, kind, timbre, note, velocity or None, "segment", seq)
        )
        if kind == "note_on":
            still[(timbre, note)] = (seq, velocity)
        else:
            still.pop((timbre, note), None)

    tail_ms = max(0, end_at - head_at)
    commands += [
        cue(tail_ms, "note_off", key[0], key[1], None, "tail", None)
        for key, _ in sorted(still.items(), key=lambda kv: (kv[1][0], kv[0]))
    ]
    return commands


def test_randomized_take_matches_independent_reconstruction(client):
    """A seeded mixed session: every take equals a from-scratch rebuild."""
    rng = random.Random(987654321)
    keyboards = ("kbd-left", "kbd-right")
    tokens = {name: connect(client, name)["connection_id"] for name in keyboards}

    for _ in range(250):
        name = rng.choice(keyboards)
        note = rng.randint(48, 60)
        kind = rng.choices(
            ["down", "up", "timbre", "disconnect", "reconnect"],
            weights=[6, 4, 1, 1, 1],
        )[0]
        if kind == "down":
            down(client, tokens[name], note, rng.randint(1, 127))
        elif kind == "up":
            up(client, tokens[name], note)
        elif kind == "timbre":
            timbre(client, tokens[name], rng.choice(TIMBRES))
        elif kind == "disconnect":
            client.post("/disconnect", json={"connection_id": tokens[name]})
            tokens[name] = connect(client, name)["connection_id"]
        else:
            tokens[name] = connect(client, name)["connection_id"]

    entries = client.get("/audit").json()["entries"]
    assert client.get("/audit/verify").json()["ok"] is True
    end = client.get("/state").json()["seq"]

    for _ in range(25):
        start = rng.randint(1, end)
        stop = rng.randint(start, end)
        for name in keyboards:
            assert take(client, name, start, stop)["commands"] == _reference_take(
                entries, name, start, stop
            ), (name, start, stop)

    # Same range twice is identical, and the whole session compiles.
    for name in keyboards:
        assert take(client, name, 1, end) == take(client, name, 1, end)


def test_same_note_repressed_under_two_timbres(client):
    """A timbre change makes the same key a new pinned voice; takes follow it."""
    cid = connect(client, "kbd-left")["connection_id"]
    down(client, cid, 60)                    # grand-piano/60
    head = client.get("/state").json()["seq"]
    timbre(client, cid, "strings")
    down(client, cid, 60)                    # strings/60: a separate voice
    up(client, cid, 60)                      # releases the most recent press
    end = client.get("/state").json()["seq"]

    cs = cues(take(client, "kbd-left", head, end))
    assert cs == [
        (0, "note_on", "grand-piano", 60, 100, "head"),
        (cs[1][0], "note_on", "strings", 60, 100, "segment"),
        (cs[2][0], "note_off", "strings", 60, None, "segment"),
        (cs[3][0], "note_off", "grand-piano", 60, None, "tail"),
    ]
    assert cs[0][0] < cs[1][0] <= cs[2][0] <= cs[3][0]
    # The grand-piano voice really is still held at the end.
    assert [(v["timbre"], v["note"]) for v in client.get("/state").json()["sounding"]] == [
        ("grand-piano", 60)
    ]
