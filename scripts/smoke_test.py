"""Smoke test against a running service.

Usage:
    python scripts/smoke_test.py [http://localhost:8000]

Exercises the two-keyboard ensemble flow the way a tester would in /docs:
connect, press a shared note, release one source, change timbre, disconnect,
reconnect, and a late operation from the superseded connection.
Exits non-zero on the first mismatch.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from typing import Any, Optional, Tuple


def call(
    base: str, method: str, path: str, body: Optional[dict] = None
) -> Tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        base.rstrip("/") + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw or b"null")
            except json.JSONDecodeError:
                return resp.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw or b"null")
        except json.JSONDecodeError:
            return exc.code, raw.decode("utf-8", "replace")


def check(label: str, actual: Any, expected: Any) -> None:
    if actual != expected:
        raise AssertionError(f"{label}\n  expected: {expected!r}\n  actual:   {actual!r}")
    print(f"  ok  {label}")


def types(result: dict) -> list:
    return [c["type"] for c in result["commands"]]


def voices(result: dict) -> list:
    return sorted((v["timbre"], v["note"]) for v in result["sounding"])


def sources(result: dict) -> list:
    return [tuple(v["sources"]) for v in result["sounding"]]


def main(base: str) -> int:
    status, state = call(base, "GET", "/state")
    check("service reachable", status, 200)
    check("docs served", call(base, "GET", "/docs")[0], 200)
    check("openapi served", call(base, "GET", "/openapi.json")[0], 200)

    initial_timbre = state["timbre"]
    other_timbre = next(
        t for t in state["available_timbres"] if t != initial_timbre
    )

    # Take over the smoke keyboards, which also releases any keys a previous
    # aborted run left behind.
    _, left = call(base, "POST", "/connect", {"keyboard_id": "smoke-left"})
    _, right = call(base, "POST", "/connect", {"keyboard_id": "smoke-right"})
    print(f"connected {left['connection_id']} / {right['connection_id']}")
    check("no leftover voices before the run", call(base, "GET", "/state")[1]["sounding"], [])

    _, r = call(base, "POST", "/key/down", {"connection_id": left["connection_id"], "note": 60})
    check("left presses C4 -> note_on", types(r), ["note_on"])
    check("voice sounding", voices(r), [(initial_timbre, 60)])

    _, r = call(base, "POST", "/key/down", {"connection_id": right["connection_id"], "note": 60})
    check("shared press -> no second note_on", r["commands"], [])
    check("both sources listed", sources(r), [(left["connection_id"], right["connection_id"])])

    _, r = call(base, "POST", "/key/up", {"connection_id": left["connection_id"], "note": 60})
    check("first release -> still sounding", r["commands"], [])
    check("remaining source", sources(r), [(right["connection_id"],)])

    _, r = call(base, "POST", "/timbre", {"connection_id": right["connection_id"], "timbre": other_timbre})
    check("timbre change emits no command", r["commands"], [])
    check("held voice keeps old timbre", voices(r), [(initial_timbre, 60)])

    _, r = call(base, "POST", "/key/down", {"connection_id": right["connection_id"], "note": 64})
    check("new press uses new timbre", r["commands"][0]["timbre"], other_timbre)
    check(
        "both timbres sounding",
        voices(r),
        sorted([(initial_timbre, 60), (other_timbre, 64)]),
    )

    _, r = call(base, "POST", "/disconnect", {"connection_id": right["connection_id"]})
    check("disconnect releases both voices", sorted(types(r)), ["note_off", "note_off"])
    check("silent after disconnect", r["sounding"], [])

    _, again = call(base, "POST", "/connect", {"keyboard_id": "smoke-left"})
    check("reconnect issues new generation", again["generation"], left["generation"] + 1)
    check("reconnect issues new token", again["connection_id"] != left["connection_id"], True)

    # --- monitor take: a note one keyboard holds across the segment head ---
    # smoke-left holds 60 now; start the segment just after that press, so the
    # take must open it at 0 ms, then release it at the end.
    take_timbre = call(base, "GET", "/state")[1]["timbre"]
    _, down_a = call(
        base, "POST", "/key/down", {"connection_id": again["connection_id"], "note": 60, "velocity": 88}
    )
    head_seq = call(base, "GET", "/state")[1]["seq"]
    _, down_b = call(
        base, "POST", "/key/down", {"connection_id": again["connection_id"], "note": 64, "velocity": 66}
    )
    _, up_b = call(
        base, "POST", "/key/up", {"connection_id": again["connection_id"], "note": 64}
    )
    end_seq = call(base, "GET", "/state")[1]["seq"]

    status, take = call(
        base,
        "GET",
        f"/take?keyboard_id=smoke-left&start_seq={head_seq}&end_seq={end_seq}",
    )
    check("take accepted", status, 200)
    check("take starts at silence with the held note", take["commands"][0]["origin"], "head")
    check("head onset at 0 ms", take["commands"][0]["time_ms"], 0)
    check("head keeps its own timbre", take["commands"][0]["timbre"], take_timbre)
    check("head keeps its own velocity", take["commands"][0]["velocity"], 88)
    check(
        "segment events in acceptance order",
        [(c["type"], c["note"]) for c in take["commands"][1:] if c["origin"] == "segment"],
        [("note_on", 64), ("note_off", 64)],
    )
    check("held note released at the tail", take["commands"][-1]["origin"], "tail")
    check("tail release note", take["commands"][-1]["note"], 60)
    check("tail at the segment end", take["commands"][-1]["time_ms"], take["duration_ms"])
    check("every note has a matching release",
          take["note_on_count"], take["note_off_count"])
    check(
        "times are non-decreasing",
        [c["time_ms"] for c in take["commands"]] == sorted(c["time_ms"] for c in take["commands"]),
        True,
    )

    # Cross-head shared note: both keyboards hold the same note; the head
    # happens while it is shared, and smoke-left releases first.
    call(base, "POST", "/key/up", {"connection_id": again["connection_id"], "note": 60})
    _, right2 = call(base, "POST", "/connect", {"keyboard_id": "smoke-right"})
    _, shared_left = call(
        base, "POST", "/key/down", {"connection_id": again["connection_id"], "note": 67, "velocity": 71}
    )
    _, shared_right = call(
        base, "POST", "/key/down", {"connection_id": right2["connection_id"], "note": 67, "velocity": 42}
    )
    shared_head = call(base, "GET", "/state")[1]["seq"]
    _, left_up = call(
        base, "POST", "/key/up", {"connection_id": again["connection_id"], "note": 67}
    )
    shared_end = call(base, "GET", "/state")[1]["seq"]
    check("shared voice still sounding under the other keyboard",
          [v["note"] for v in call(base, "GET", "/state")[1]["sounding"]], [67])

    _, left_take = call(
        base, "GET", f"/take?keyboard_id=smoke-left&start_seq={shared_head}&end_seq={shared_end}"
    )
    check("shared head onset velocity is this keyboard's own",
          left_take["commands"][0]["velocity"], 71)
    check("this keyboard's shared note stops at its own release",
          [(c["origin"], c["type"], c["note"]) for c in left_take["commands"]],
          [("head", "note_on", 67), ("segment", "note_off", 67)])
    _, right_take = call(
        base, "GET", f"/take?keyboard_id=smoke-right&start_seq={shared_head}&end_seq={shared_end}"
    )
    check("other keyboard's take uses its own velocity",
          right_take["commands"][0]["velocity"], 42)
    check("other keyboard still holds it at the end -> tail release",
          [(c["origin"], c["type"], c["note"]) for c in right_take["commands"]],
          [("head", "note_on", 67), ("tail", "note_off", 67)])

    # Generating a take is a read: repeat it, and performance still continues.
    repeat = call(
        base, "GET", f"/take?keyboard_id=smoke-left&start_seq={shared_head}&end_seq={shared_end}"
    )[1]
    check("take is deterministic", repeat, left_take)
    check("take did not advance seq", call(base, "GET", "/state")[1]["seq"], shared_end)

    _, bad = call(
        base, "GET", f"/take?keyboard_id=smoke-left&start_seq={shared_end}&end_seq={shared_head}"
    )
    check("invalid range rejected", bad["error"], "invalid_range")
    check("invalid take did not advance seq", call(base, "GET", "/state")[1]["seq"], shared_end)

    # Reconnect while holding a note: the old connection's part is closed.
    call(base, "POST", "/key/down", {"connection_id": again["connection_id"], "note": 69})
    _, taken = call(base, "POST", "/connect", {"keyboard_id": "smoke-left"})
    _, take_after = call(
        base,
        "GET",
        f"/take?keyboard_id=smoke-left&start_seq={shared_end}&end_seq={taken['seq']}",
    )
    check("reconnect closes the old connection's held note",
          take_after["commands"][-1]["type"], "note_off")
    check("reconnect release is tagged segment",
          take_after["commands"][-1]["origin"], "segment")

    # Tidy up and restore the starting timbre so the run is repeatable.
    call(base, "POST", "/disconnect", {"connection_id": right2["connection_id"]})
    call(
        base,
        "POST",
        "/timbre",
        {"connection_id": taken["connection_id"], "timbre": initial_timbre},
    )
    call(base, "POST", "/disconnect", {"connection_id": taken["connection_id"]})

    status, stale = call(
        base,
        "POST",
        "/key/down",
        {"connection_id": left["connection_id"], "note": 72},
    )
    check("late op from old connection -> 409", status, 409)
    check("stale op has no seq", stale["seq"], None)
    check("sounding unchanged", stale["sounding"], [])

    seq_before = call(base, "GET", "/state")[1]["seq"]
    _, audit = call(base, "GET", "/audit")
    check("rejected op did not advance seq", call(base, "GET", "/state")[1]["seq"], seq_before)
    check("audit seq matches state seq", audit["seq"], seq_before)

    _, verify = call(base, "GET", "/audit/verify")
    check("command replay reproduces snapshots", verify["ok"], True)

    print("smoke test passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"))
    except AssertionError as exc:
        print(f"FAILED: {exc}")
        sys.exit(1)
