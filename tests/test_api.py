"""End-to-end tests through the HTTP API (FastAPI TestClient)."""

from __future__ import annotations

import concurrent.futures
import random
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

TIMBRES = ["grand-piano", "strings", "organ"]


@pytest.fixture()
def client() -> TestClient:
    return TestClient(create_app(available_timbres=TIMBRES, default_timbre="grand-piano"))


def connect(client: TestClient, keyboard_id: str) -> Dict[str, Any]:
    resp = client.post("/connect", json={"keyboard_id": keyboard_id})
    assert resp.status_code == 200, resp.text
    return resp.json()


def down(client: TestClient, cid: str, note: int, velocity: int = 100) -> Dict[str, Any]:
    resp = client.post(
        "/key/down", json={"connection_id": cid, "note": note, "velocity": velocity}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def up(client: TestClient, cid: str, note: int) -> Dict[str, Any]:
    resp = client.post("/key/up", json={"connection_id": cid, "note": note})
    assert resp.status_code == 200, resp.text
    return resp.json()


def timbre(client: TestClient, cid: str, name: str) -> Dict[str, Any]:
    resp = client.post("/timbre", json={"connection_id": cid, "timbre": name})
    assert resp.status_code == 200, resp.text
    return resp.json()


def sounding(client: TestClient) -> List[Dict[str, Any]]:
    return client.get("/state").json()["sounding"]


def command_types(result: Dict[str, Any]) -> List[str]:
    return [c["type"] for c in result["commands"]]


def test_connect_issues_token_and_sequence(client: TestClient) -> None:
    first = connect(client, "kbd-left")
    second = connect(client, "kbd-right")
    assert first["connection_id"] != second["connection_id"]
    assert first["seq"] < second["seq"]
    assert first["generation"] == second["generation"] == 1
    assert first["sounding"] == []


def test_shared_voice_opens_once_and_closes_on_last_source(client: TestClient) -> None:
    left = connect(client, "kbd-left")["connection_id"]
    right = connect(client, "kbd-right")["connection_id"]

    first = down(client, left, 60, velocity=90)
    assert command_types(first) == ["note_on"]
    assert first["commands"][0]["timbre"] == "grand-piano"
    assert first["commands"][0]["velocity"] == 90
    assert first["sounding"] == [
        {"timbre": "grand-piano", "note": 60, "velocity": 90, "sources": [left]}
    ]

    shared = down(client, right, 60, velocity=50)
    assert shared["commands"] == []
    assert shared["applied"] is True  # adds a source even though no command fires
    assert shared["sounding"] == [
        {"timbre": "grand-piano", "note": 60, "velocity": 90, "sources": [left, right]}
    ]

    released_one = up(client, left, 60)
    assert released_one["commands"] == []
    assert released_one["sounding"][0]["sources"] == [right]

    released_last = up(client, right, 60)
    assert command_types(released_last) == ["note_off"]
    assert released_last["sounding"] == []
    assert sounding(client) == []


def test_duplicate_press_same_connection_is_noop(client: TestClient) -> None:
    cid = connect(client, "kbd-left")["connection_id"]
    down(client, cid, 61)
    again = down(client, cid, 61)
    assert again["commands"] == []
    assert again["sounding"][0]["sources"] == [cid]
    up(client, cid, 61)
    assert sounding(client) == []


def test_same_keyboard_duplicate_note_under_two_timbres(client: TestClient) -> None:
    cid = connect(client, "kbd-left")["connection_id"]
    down(client, cid, 60)
    timbre(client, cid, "strings")
    second = down(client, cid, 60)
    assert command_types(second) == ["note_on"]
    assert second["commands"][0]["timbre"] == "strings"
    assert len(sounding(client)) == 2

    # A physical key-up carries no timbre; it releases the most recent press
    # of that note for this connection. The older grand-piano voice survives.
    up(client, cid, 60)
    assert sounding(client) == [
        {"timbre": "grand-piano", "note": 60, "velocity": 100, "sources": [cid]}
    ]
    up(client, cid, 60)
    assert sounding(client) == []


def test_timbre_change_only_affects_later_presses(client: TestClient) -> None:
    cid = connect(client, "kbd-left")["connection_id"]
    down(client, cid, 60)
    changed = timbre(client, cid, "strings")
    assert changed["commands"] == []
    assert changed["applied"] is True
    assert changed["sounding"][0]["timbre"] == "grand-piano"

    again = timbre(client, cid, "strings")
    assert again["applied"] is False  # same timbre, nothing changed

    down(client, cid, 64)
    assert {
        (v["timbre"], v["note"]) for v in sounding(client)
    } == {("grand-piano", 60), ("strings", 64)}

    # Releasing the old key closes the old-timbre voice only.
    released = up(client, cid, 60)
    assert released["commands"] == [
        {"seq": released["seq"], "type": "note_off", "timbre": "grand-piano", "note": 60}
    ] or [c["type"] for c in released["commands"]] == ["note_off"]
    assert released["commands"][0]["timbre"] == "grand-piano"
    assert [v["timbre"] for v in sounding(client)] == ["strings"]

    back = timbre(client, cid, "grand-piano")
    down(client, cid, 67)
    assert back["sounding"] and all(v["timbre"] == "strings" for v in back["sounding"])
    assert {(v["timbre"], v["note"]) for v in sounding(client)} == {
        ("strings", 64),
        ("grand-piano", 67),
    }


def test_unknown_timbre_rejected_without_state_change(client: TestClient) -> None:
    cid = connect(client, "kbd-left")["connection_id"]
    down(client, cid, 60)
    before = client.get("/state").json()
    resp = client.post("/timbre", json={"connection_id": cid, "timbre": "theremin"})
    assert resp.status_code == 400
    body = resp.json()
    assert body["seq"] is None
    assert body["error"] == "unknown_timbre"
    assert client.get("/state").json() == before
    assert body["sounding"] == before["sounding"]


def test_disconnect_releases_only_its_own_keys(client: TestClient) -> None:
    left = connect(client, "kbd-left")["connection_id"]
    right = connect(client, "kbd-right")["connection_id"]
    down(client, left, 60)
    down(client, right, 60)
    down(client, right, 64)

    resp = client.post("/disconnect", json={"connection_id": left})
    assert resp.status_code == 200, resp.text
    left_bye = resp.json()
    # 60 is still held by right, so no note_off is emitted on left's disconnect.
    assert left_bye["commands"] == []
    assert [(v["timbre"], v["note"], v["sources"]) for v in left_bye["sounding"]] == [
        ("grand-piano", 60, [right]),
        ("grand-piano", 64, [right]),
    ]

    resp = client.post("/disconnect", json={"connection_id": right})
    final = resp.json()
    assert sorted(c["note"] for c in final["commands"]) == [60, 64]
    assert final["sounding"] == []


def test_reconnect_releases_old_keys_and_rejects_old_token(client: TestClient) -> None:
    old = connect(client, "kbd-left")["connection_id"]
    down(client, old, 60)
    shared = connect(client, "kbd-right")["connection_id"]
    down(client, shared, 60)

    reconnected = connect(client, "kbd-left")
    new = reconnected["connection_id"]
    assert new != old
    assert reconnected["generation"] == 2
    assert reconnected["previous_connection_id"] == old
    # Old left press is released, but 60 is shared with right so it keeps sounding.
    assert reconnected["commands"] == []
    assert [(v["note"], v["sources"]) for v in reconnected["sounding"]] == [
        (60, [shared])
    ]

    # Late operation from the old connection: rejected, sounding unchanged.
    before_seq = client.get("/state").json()["seq"]
    stale = client.post(
        "/key/down", json={"connection_id": old, "note": 72, "velocity": 100}
    )
    assert stale.status_code == 409
    stale_body = stale.json()
    assert stale_body["error"] == "stale_connection"
    assert stale_body["seq"] is None
    assert stale_body["sounding"] == [
        {"timbre": "grand-piano", "note": 60, "velocity": 100, "sources": [shared]}
    ]
    assert client.get("/state").json()["seq"] == before_seq

    stale_up = client.post("/key/up", json={"connection_id": old, "note": 60})
    assert stale_up.status_code == 409
    assert client.get("/state").json()["seq"] == before_seq

    # New token works and shares the still-sounding voice.
    result = down(client, new, 60)
    assert result["commands"] == []
    assert result["sounding"][0]["sources"] == [shared, new]

    # Explicitly disconnected tokens are stale too.
    client.post("/disconnect", json={"connection_id": shared})
    assert client.post("/disconnect", json={"connection_id": shared}).status_code == 409

    unknown = client.post(
        "/key/down", json={"connection_id": "never-seen", "note": 60, "velocity": 100}
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"] == "unknown_connection"


def test_audit_is_replayable_and_rejected_ops_do_not_advance_seq(
    client: TestClient,
) -> None:
    left = connect(client, "kbd-left")["connection_id"]
    right = connect(client, "kbd-right")["connection_id"]
    down(client, left, 60)
    down(client, right, 60)
    timbre(client, left, "strings")
    down(client, left, 62)
    client.post("/key/up", json={"connection_id": "bogus", "note": 99})
    up(client, right, 60)
    up(client, left, 60)
    up(client, left, 62)
    client.post("/disconnect", json={"connection_id": left})
    client.post("/disconnect", json={"connection_id": right})

    audit = client.get("/audit").json()
    seqs = [e["seq"] for e in audit["entries"]]
    assert seqs == list(range(1, len(seqs) + 1))
    assert audit["seq"] == seqs[-1] == client.get("/state").json()["seq"]

    verify = client.get("/audit/verify").json()
    assert verify == {"ok": True, "entries": len(seqs), "mismatches": []}

    # Final snapshot after replay also matches the final sounding list.
    assert audit["entries"][-1]["sounding"] == sounding(client) == []


def test_concurrent_submissions_are_sequenced_and_audit_replays(
    client: TestClient,
) -> None:
    tokens = {
        name: connect(client, name)["connection_id"]
        for name in ("kbd-left", "kbd-right", "kbd-extra")
    }
    notes = [36, 40, 43, 48, 52, 55, 60, 64, 67, 72]

    # Fire everything at once; HTTP arrival order is intentionally unspecified.
    # The engine must still linearize the operations into one seq-ordered log.
    operations = []
    for cid in tokens.values():
        for note in notes:
            operations.append(("down", cid, note))
    for cid in tokens.values():
        operations.append(("timbre", cid, "strings"))
        for note in notes:
            operations.append(("down", cid, note))
    for cid in tokens.values():
        for note in notes:
            operations.append(("up", cid, note))

    def run(op):
        kind, cid, note = op
        if kind == "down":
            return client.post(
                "/key/down",
                json={"connection_id": cid, "note": note, "velocity": 100},
            ).status_code
        if kind == "up":
            return client.post(
                "/key/up", json={"connection_id": cid, "note": note}
            ).status_code
        if kind == "timbre":
            return client.post(
                "/timbre", json={"connection_id": cid, "timbre": note}
            ).status_code
        return client.post("/disconnect", json={"connection_id": cid}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        statuses = list(pool.map(run, operations))

    assert all(code == 200 for code in statuses)

    # Disconnects are issued only after the concurrent phase: a disconnect
    # racing a key-up on the same token would legitimately make that key-up
    # stale, which is tested separately.
    for cid in tokens.values():
        assert client.post("/disconnect", json={"connection_id": cid}).status_code == 200

    entries = client.get("/audit").json()["entries"]
    # The three connects happened first (sequential), everything else is mixed
    # but must form a dense, unique, ascending sequence.
    seqs = [e["seq"] for e in entries]
    assert seqs == list(range(1, len(seqs) + 1))
    assert len(entries) == 3 + len(operations) + len(tokens)

    # Replaying the accepted commands reproduces every recorded snapshot.
    verify = client.get("/audit/verify").json()
    assert verify["ok"] is True, verify
    assert client.get("/state").json()["sounding"] == []

    # Reproducibility: feeding the *accepted* order back into a fresh engine
    # yields exactly the same commands and sounding snapshots.
    by_token = {t: n for n, t in tokens.items()}
    fresh = TestClient(
        create_app(available_timbres=TIMBRES, default_timbre="grand-piano")
    )
    tokens2 = {name: connect(fresh, name)["connection_id"] for name in tokens}
    for entry in entries:
        if entry["op"] == "connect":
            continue
        cid2 = tokens2[by_token[entry["connection_id"]]]
        detail = entry["detail"]
        if entry["op"] == "key_down":
            down(fresh, cid2, detail["note"], detail.get("velocity", 100))
        elif entry["op"] == "key_up":
            up(fresh, cid2, detail["note"])
        elif entry["op"] == "set_timbre":
            timbre(fresh, cid2, detail["timbre"])
        elif entry["op"] == "disconnect":
            fresh.post("/disconnect", json={"connection_id": cid2})
        else:  # pragma: no cover
            raise AssertionError(entry["op"])

    replay_entries = fresh.get("/audit").json()["entries"]
    by_token2 = {t: n for n, t in tokens2.items()}

    def source_map(audit_entries, mapping):
        out = []
        for e in audit_entries:
            out.append(
                {
                    "op": e["op"],
                    "commands": [
                        {k: v for k, v in c.items() if k != "seq"}
                        for c in e["commands"]
                    ],
                    "sounding": [
                        {
                            **{k: v for k, v in v.items() if k != "sources"},
                            "sources": [mapping[s] for s in v["sources"]],
                        }
                        for v in e["sounding"]
                    ],
                }
            )
        return out

    # The fresh run's connects may land in a different seq slot, so compare the
    # operations that follow them.
    original_ops = source_map(entries, by_token)[3:]
    replay_ops = source_map(replay_entries, by_token2)[3:]
    assert original_ops == replay_ops


def test_sounding_list_is_sorted_by_timbre_then_note(client: TestClient) -> None:
    cid = connect(client, "kbd-left")["connection_id"]
    for note in (72, 36, 60):
        down(client, cid, note)
    timbre(client, cid, "organ")
    for note in (67, 40):
        down(client, cid, note)
    keys = [(v["timbre"], v["note"]) for v in sounding(client)]
    assert keys == sorted(keys)
    assert len(keys) == 5


def test_validation_errors_are_422_and_do_not_change_state(client: TestClient) -> None:
    cid = connect(client, "kbd-left")["connection_id"]
    bad_velocity = client.post(
        "/key/down", json={"connection_id": cid, "note": 60, "velocity": 0}
    )
    assert bad_velocity.status_code == 422
    bad_note = client.post(
        "/key/down", json={"connection_id": cid, "note": 200, "velocity": 100}
    )
    assert bad_note.status_code == 422
    missing = client.post("/connect", json={})
    assert missing.status_code == 422
    assert sounding(client) == []
    assert client.get("/state").json()["seq"] == 1

    # Bodies are strict: unknown fields are refused.
    extra = client.post(
        "/connect", json={"keyboard_id": "kbd-left", "surprise": True}
    )
    assert extra.status_code == 422


def test_repeated_session_scenario_is_deterministic(client: TestClient) -> None:
    """The same real-world sequence twice on fresh engines gives equal commands."""

    def run() -> Dict[str, Any]:
        local = TestClient(
            create_app(available_timbres=TIMBRES, default_timbre="grand-piano")
        )
        left = connect(local, "kbd-left")["connection_id"]
        right = connect(local, "kbd-right")["connection_id"]
        steps = [
            down(local, left, 60),
            down(local, right, 60),
            timbre(local, left, "strings"),
            down(local, right, 60),
            up(local, left, 60),
            up(local, right, 60),
            up(local, right, 60),
        ]
        return local.get("/audit").json()["entries"], steps

    a, a_steps = run()
    b, b_steps = run()
    # The same logical sequence yields the same command stream and per-step
    # voice sets; only the random connection tokens differ.
    assert normalized_commands(a) == normalized_commands(b)

    def strip_tokens(steps):
        return [
            [
                {k: v for k, v in voice.items() if k != "sources"}
                for voice in step["sounding"]
            ]
            for step in steps
        ]

    assert strip_tokens(a_steps) == strip_tokens(b_steps)
    assert [
        [len(voice["sources"]) for voice in step["sounding"]] for step in a_steps
    ] == [[len(voice["sources"]) for voice in step["sounding"]] for step in b_steps]
    assert a_steps[-1]["sounding"] == []  # every press was released


def normalized_commands(entries):
    return [
        {k: v for k, v in cmd.items() if k != "seq"}
        for e in entries
        for cmd in e["commands"]
    ]


def test_randomized_session_replays_into_recorded_snapshots(
    client: TestClient,
) -> None:
    """300 mixed operations, then feed the accepted log into a fresh engine."""
    rng = random.Random(20261201)
    keyboards = ("kbd-left", "kbd-right", "kbd-extra")
    tokens = {name: connect(client, name)["connection_id"] for name in keyboards}
    names = {token: name for name, token in tokens.items()}

    for _ in range(300):
        name = rng.choice(keyboards)
        token = tokens[name]
        note = rng.randint(48, 72)
        kind = rng.choices(
            ["down", "up", "timbre", "reconnect"], weights=[5, 3, 1, 1]
        )[0]
        if kind == "down":
            down(client, token, note, rng.randint(1, 127))
        elif kind == "up":
            up(client, token, note)
        elif kind == "timbre":
            timbre(client, token, rng.choice(TIMBRES))
        else:
            tokens[name] = connect(client, name)["connection_id"]

    entries = client.get("/audit").json()["entries"]
    assert client.get("/audit/verify").json()["ok"] is True

    fresh = TestClient(
        create_app(available_timbres=TIMBRES, default_timbre="grand-piano")
    )
    remap: Dict[str, str] = {}
    for entry in entries:
        if entry["op"] == "connect":
            remap[entry["connection_id"]] = connect(
                fresh, entry["keyboard_id"]
            )["connection_id"]
            continue
        token = remap[entry["connection_id"]]
        detail = entry["detail"]
        if entry["op"] == "key_down":
            result = down(fresh, token, detail["note"], detail.get("velocity", 100))
        elif entry["op"] == "key_up":
            result = up(fresh, token, detail["note"])
        elif entry["op"] == "set_timbre":
            result = timbre(fresh, token, detail["timbre"])
        elif entry["op"] == "disconnect":
            result = fresh.post(
                "/disconnect", json={"connection_id": token}
            ).json()
        else:  # pragma: no cover
            raise AssertionError(entry["op"])

        assert normalized_commands([result]) == normalized_commands([entry]), (
            f"commands diverged at seq {entry['seq']}"
        )
        assert sounding_voices(result["sounding"]) == sounding_voices(
            entry["sounding"]
        ), f"seq {entry['seq']} diverged"

    assert sounding_voices(client.get("/state").json()["sounding"]) == sounding_voices(
        fresh.get("/state").json()["sounding"]
    )


def sounding_voices(state):
    return [{k: v for k, v in voice.items() if k != "sources"} for voice in state]
