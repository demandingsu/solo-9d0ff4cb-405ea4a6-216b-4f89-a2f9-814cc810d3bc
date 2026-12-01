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

    # Restore the starting timbre, then clean up so the run is repeatable.
    call(
        base,
        "POST",
        "/timbre",
        {"connection_id": again["connection_id"], "timbre": initial_timbre},
    )
    call(base, "POST", "/disconnect", {"connection_id": again["connection_id"]})
    print("smoke test passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"))
    except AssertionError as exc:
        print(f"FAILED: {exc}")
        sys.exit(1)
