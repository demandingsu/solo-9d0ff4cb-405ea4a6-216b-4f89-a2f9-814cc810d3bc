"""Core ensemble engine.

Semantics
---------
* The synth keeps **one sounding voice per ``(timbre, note)`` pair**.
* A key press pins the connection's key to the timbre that was current at
  press time. Releasing it releases that same pinned timbre, regardless of any
  later timbre change. Timbre changes only affect keys pressed afterwards.
* Several connections (of any or the same keyboard) may hold the same
  ``(timbre, note)`` voice. ``note_on`` is emitted only for the first holder;
  ``note_off`` only when the last holder leaves. Holders are tracked per
  connection token, so a connection re-pressing an already held
  ``(timbre, note)`` is an idempotent no-op (no double count, no command).
* The velocity stored in a voice is the one of the ``note_on`` that opened it;
  later shared presses do not change it.
* A disconnect releases every key held by that connection, emitting
  ``note_off`` only for voices that become unheld.
* Reconnecting the same ``keyboard_id`` is a takeover: the old connection's
  held keys are released (same last-holder rule), the old token becomes stale,
  and a fresh connection token/generation is issued. All other connections are
  untouched.
* Operations are submitted concurrently but linearized under one lock: an
  accepted operation gets a monotonically increasing ``seq`` and is applied,
  together with its audit record, strictly in that order. A rejected operation
  advances nothing.
* A late operation bearing a stale or unknown token is rejected and changes
  nothing; the sounding list is returned unchanged for observability. A
  ``disconnect`` racing a key press on the same token may win the race, in
  which case the press is rejected as stale. Command effects already emitted
  for other voices are never rolled back.

Audit / replay
--------------
Every audit entry stores the commands emitted by that operation plus a
snapshot of the sounding list right after it. ``replay_commands`` rebuilds the
sounding voices from the command stream alone; comparing it with the stored
snapshots proves the command stream is deterministic and replayable.

Monitor takes
-------------
The synth's voice is shared, but a recording engineer monitoring *one*
keyboard must hear that keyboard's own part: if two players press the same
note and one releases first, the mix keeps sounding, yet that keyboard's
monitor note must stop at its own key-up. The engine therefore keeps a
per-keyboard timeline of accepted press/release events (with the timbre and
velocity pinned at that keyboard's press, and including implicit releases on
disconnect and same-id reconnect). A take compiles an accepted ``[start, end]``
sequence range from that timeline:

* notes this keyboard still holds after the start operation sound at 0 ms;
* recorded events after the start operation up to the end operation follow in
  acceptance order with millisecond offsets from the head;
* any note still held at the end gets an extra ``note_off`` at the tail.

The timeline is append-only and indexed (sequence-sorted events plus periodic
held-state checkpoints), so compiling a take never rescans the whole session:
head state costs at most one checkpoint interval, and the range is located by
binary search. Compilation is read-only and deterministic for a given range.
"""

from __future__ import annotations

import bisect
import copy
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

VoiceKey = Tuple[str, int]  # (timbre, note)

# Per-keyboard event count between held-state checkpoints. Bounds the work of
# reconstructing the state at an arbitrary start sequence.
TAKE_CHECKPOINT_INTERVAL = 64


class EnsembleError(Exception):
    """Base class for rejected operations."""

    http_status = 400
    error = "bad_request"

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class UnknownConnection(EnsembleError):
    http_status = 404
    error = "unknown_connection"


class StaleConnection(EnsembleError):
    http_status = 409
    error = "stale_connection"


class UnknownTimbre(EnsembleError):
    http_status = 400
    error = "unknown_timbre"


class UnknownKeyboard(EnsembleError):
    http_status = 404
    error = "unknown_keyboard"


class InvalidRange(EnsembleError):
    http_status = 400
    error = "invalid_range"


@dataclass
class _KeyPress:
    """A key physically held by one connection, pinned to a timbre."""

    timbre: str
    note: int
    velocity: int


@dataclass
class _Connection:
    connection_id: str
    keyboard_id: str
    generation: int
    connected_at: float
    # (timbre, note) -> press.  A connection may hold the same note under two
    # different timbres (press, change timbre, press the same note again).
    held: Dict[VoiceKey, _KeyPress] = field(default_factory=dict)


@dataclass
class _Voice:
    timbre: str
    note: int
    velocity: int
    holders: List[str] = field(default_factory=list)  # ordered connection tokens


@dataclass
class _TakeEvent:
    """One sounding-relevant change for a single keyboard's monitor mix.

    The event lives in that keyboard's own timeline, so the keyboard id is
    implicit and nothing here changes when a connection token is superseded.
    """

    seq: int
    type: str  # "note_on" | "note_off"
    timbre: str
    note: int
    velocity: Optional[int]


@dataclass
class _HeldKey:
    """A key the selected keyboard is holding at some point in the session."""

    timbre: str
    note: int
    velocity: int
    seq: int  # acceptance sequence that pressed it


class _KeyboardTimeline:
    """Append-only, sequence-indexed press/release history for one keyboard.

    ``events`` is sorted by ``(seq, append order)``. Checkpoints snapshot the
    held set every ``TAKE_CHECKPOINT_INTERVAL`` events; rebuilding the state
    after an arbitrary sequence therefore folds at most one interval's worth of
    events, never the whole session. Each checkpoint is built from its
    predecessor, so appending stays linear in the number of new events.
    """

    __slots__ = ("events", "seqs", "checkpoints", "checkpoint_indexes")

    def __init__(self) -> None:
        self.events: List[_TakeEvent] = []
        self.seqs: List[int] = []
        self.checkpoints: List[Dict[VoiceKey, _HeldKey]] = []
        self.checkpoint_indexes: List[int] = []

    def append(self, event: _TakeEvent) -> None:
        self.events.append(event)
        self.seqs.append(event.seq)
        if len(self.events) % TAKE_CHECKPOINT_INTERVAL == 0:
            start, held = (
                (self.checkpoint_indexes[-1], self.checkpoints[-1])
                if self.checkpoints
                else (0, {})
            )
            self.checkpoints.append(self._fold(start, len(self.events), held))
            self.checkpoint_indexes.append(len(self.events))

    def state_after(self, seq: int) -> Dict[VoiceKey, _HeldKey]:
        """Held keys after every event with ``event.seq <= seq``.

        Binary-searches the checkpoint index, so the work is bounded by one
        checkpoint interval regardless of how long the session is.
        """
        limit = bisect.bisect_right(self.seqs, seq)
        slot = bisect.bisect_right(self.checkpoint_indexes, limit)
        if slot:
            start = self.checkpoint_indexes[slot - 1]
            held = self.checkpoints[slot - 1]
        else:
            start, held = 0, {}
        return self._fold(start, limit, held)

    def events_between(self, after_seq: int, up_to_seq: int) -> List[_TakeEvent]:
        """Events with ``after_seq < event.seq <= up_to_seq``, in order."""
        lo = bisect.bisect_right(self.seqs, after_seq)
        hi = bisect.bisect_right(self.seqs, up_to_seq)
        return self.events[lo:hi]

    def _fold(
        self,
        start: int,
        stop: int,
        held: Optional[Dict[VoiceKey, _HeldKey]] = None,
    ) -> Dict[VoiceKey, _HeldKey]:
        state = dict(held) if held else {}
        for event in self.events[start:stop]:
            key = (event.timbre, event.note)
            if event.type == "note_on":
                state[key] = _HeldKey(
                    timbre=event.timbre,
                    note=event.note,
                    velocity=int(event.velocity or 0),
                    seq=event.seq,
                )
            else:
                state.pop(key, None)
        return state


def _ms_between(head_at: int, at: int) -> int:
    """Milliseconds from the head, never negative."""
    return max(0, at - head_at)


def replay_commands(entries: List[dict]) -> List[Tuple[int, List[dict]]]:
    """Replay commands in seq order.

    Returns ``(seq, sounding)`` after each accepted entry, where ``sounding``
    is rebuilt purely from note_on/note_off commands (voices only, no source
    attribution). Used to verify that the recorded command stream alone
    reproduces the recorded sounding snapshots.
    """
    voices: Dict[VoiceKey, dict] = {}
    out: List[Tuple[int, List[dict]]] = []
    for entry in sorted(entries, key=lambda e: e["seq"]):
        for cmd in entry.get("commands", []):
            key = (cmd["timbre"], cmd["note"])
            if cmd["type"] == "note_on":
                voices[key] = {
                    "timbre": cmd["timbre"],
                    "note": cmd["note"],
                    "velocity": cmd.get("velocity"),
                }
            elif cmd["type"] == "note_off":
                voices.pop(key, None)
            else:  # pragma: no cover - guarded by the API model
                raise ValueError(f"unknown command type {cmd['type']!r}")
        out.append(
            (
                entry["seq"],
                [voices[k] for k in sorted(voices)],
            )
        )
    return out


def sounding_voices(state: List[dict]) -> List[dict]:
    """Project a sounding list onto voices only (drop ``sources``)."""
    return [
        {"timbre": v["timbre"], "note": v["note"], "velocity": v["velocity"]}
        for v in state
    ]


class Ensemble:
    """Thread-safe ensemble/synth state machine."""

    def __init__(
        self,
        available_timbres: Optional[List[str]] = None,
        default_timbre: str = "grand-piano",
    ) -> None:
        timbres = list(available_timbres or [default_timbre])
        if default_timbre not in timbres:
            timbres.insert(0, default_timbre)
        self.available_timbres: List[str] = timbres
        self.timbre: str = default_timbre

        self._lock = threading.RLock()
        self._seq = 0
        self._voices: Dict[VoiceKey, _Voice] = {}
        # Live connection token -> connection.
        self._connections: Dict[str, _Connection] = {}
        # keyboard_id -> current live connection token.
        self._keyboards: Dict[str, str] = {}
        # keyboard_id -> highest generation issued.
        self._generations: Dict[str, int] = {}
        # Every token ever issued, to tell "stale" from "never existed".
        self._issued: set[str] = set()
        self._audit: List[dict] = []
        # keyboard_id -> ordered per-keyboard press/release timeline for takes.
        self._timelines: Dict[str, _KeyboardTimeline] = {}
        # Keyboard ids that have ever connected (takes may reference them).
        self._known_keyboards: set[str] = set()
        # Accepted seq -> elapsed whole milliseconds since the engine started
        # (monotonic clock). Take offsets are differences of these values, so
        # they are exact, reproducible, and recoverable from the audit log.
        self._elapsed_ms: Dict[int, int] = {}
        self._mono_start = time.monotonic()

    # ------------------------------------------------------------------ util
    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _sounding(self) -> List[dict]:
        return [
            {
                "timbre": v.timbre,
                "note": v.note,
                "velocity": v.velocity,
                "sources": list(v.holders),
            }
            for v in sorted(self._voices.values(), key=lambda v: (v.timbre, v.note))
        ]

    def _require_connection(self, connection_id: str) -> _Connection:
        conn = self._connections.get(connection_id)
        if conn is not None:
            return conn
        if connection_id in self._issued:
            raise StaleConnection(
                f"connection {connection_id!r} has been superseded; "
                "reconnect for a fresh token"
            )
        raise UnknownConnection(f"unknown connection {connection_id!r}")

    def _check_timbre(self, timbre: str) -> str:
        if timbre not in self.available_timbres:
            raise UnknownTimbre(
                f"unknown timbre {timbre!r}; available: {self.available_timbres}"
            )
        return timbre

    def _record(
        self,
        seq: int,
        op: str,
        connection_id: Optional[str],
        keyboard_id: Optional[str],
        detail: dict,
        commands: List[dict],
        sounding: List[dict],
    ) -> None:
        accepted_at = time.time()
        elapsed_ms = int(round((time.monotonic() - self._mono_start) * 1000.0))
        self._elapsed_ms[seq] = elapsed_ms
        self._audit.append(
            {
                "seq": seq,
                "op": op,
                "connection_id": connection_id,
                "keyboard_id": keyboard_id,
                "accepted_at": accepted_at,
                "elapsed_ms": elapsed_ms,
                "detail": detail,
                "commands": commands,
                "sounding": sounding,
            }
        )

    # ---------------------------------------------------------------- takes
    def _timeline(self, keyboard_id: str) -> _KeyboardTimeline:
        timeline = self._timelines.get(keyboard_id)
        if timeline is None:
            timeline = self._timelines[keyboard_id] = _KeyboardTimeline()
        return timeline

    def _note_take_event(
        self,
        keyboard_id: str,
        seq: int,
        kind: str,
        timbre: str,
        note: int,
        velocity: Optional[int] = None,
    ) -> None:
        """Record a physical press/release of this keyboard for its monitor mix.

        This mirrors the *keyboard's own* keys, not the synth's voice edges: a
        shared press emits no synth ``note_on`` yet this keyboard really is
        holding the note, and a disconnect emits no synth ``note_off`` while
        another keyboard still holds the voice yet this keyboard's part stops.
        """
        self._timeline(keyboard_id).append(
            _TakeEvent(
                seq=seq,
                type=kind,
                timbre=timbre,
                note=note,
                velocity=velocity,
            )
        )

    def _release_take_keys(
        self, keyboard_id: str, seq: int, held: Dict[VoiceKey, _KeyPress]
    ) -> None:
        """Record note_off for every key a connection drops implicitly."""
        for key in sorted(held):
            self._note_take_event(keyboard_id, seq, "note_off", key[0], key[1])

    @staticmethod
    def _result(
        seq: int,
        commands: List[dict],
        sounding: List[dict],
        applied: bool = True,
        message: Optional[str] = None,
    ) -> dict:
        return {
            "seq": seq,
            "commands": commands,
            "sounding": sounding,
            "applied": applied,
            "message": message,
        }

    def _new_token(self) -> str:
        token = f"c-{secrets.token_hex(8)}"
        while token in self._issued:
            token = f"c-{secrets.token_hex(8)}"
        return token

    # ------------------------------------------------------------- lifecycle
    def connect(self, keyboard_id: str) -> dict:
        """Connect a keyboard; an existing connection of it is taken over."""
        with self._lock:
            seq = self._next_seq()
            commands: List[dict] = []
            old = None
            old_token = self._keyboards.get(keyboard_id)
            if old_token is not None:
                old = self._connections.pop(old_token, None)
                if old is not None:
                    released = dict(old.held)
                    commands = self._release_all(old, seq)
                    # Takeover silences the old connection's monitor part.
                    self._release_take_keys(keyboard_id, seq, released)
            self._known_keyboards.add(keyboard_id)

            generation = self._generations.get(keyboard_id, 0) + 1
            self._generations[keyboard_id] = generation
            token = self._new_token()
            self._issued.add(token)
            conn = _Connection(
                connection_id=token,
                keyboard_id=keyboard_id,
                generation=generation,
                connected_at=time.time(),
            )
            self._connections[token] = conn
            self._keyboards[keyboard_id] = token
            sounding = self._sounding()
            self._record(
                seq,
                "connect",
                token,
                keyboard_id,
                {
                    "generation": generation,
                    "previous_connection_id": old.connection_id if old else None,
                    "released_commands": len(commands),
                    "timbre": self.timbre,
                },
                commands,
                sounding,
            )
            result = self._result(
                seq,
                commands,
                sounding,
                applied=True,
                message="takeover" if old is not None else None,
            )
            result.update(
                {
                    "connection_id": token,
                    "keyboard_id": keyboard_id,
                    "generation": generation,
                    "previous_connection_id": old.connection_id if old else None,
                }
            )
            return result

    def disconnect(self, connection_id: str) -> dict:
        with self._lock:
            conn = self._require_connection(connection_id)
            seq = self._next_seq()
            released = dict(conn.held)
            commands = self._release_all(conn, seq)
            self._release_take_keys(conn.keyboard_id, seq, released)
            del self._connections[connection_id]
            if self._keyboards.get(conn.keyboard_id) == connection_id:
                del self._keyboards[conn.keyboard_id]
            sounding = self._sounding()
            self._record(
                seq,
                "disconnect",
                connection_id,
                conn.keyboard_id,
                {"released_commands": len(commands)},
                commands,
                sounding,
            )
            return self._result(seq, commands, sounding)

    # ----------------------------------------------------------------- notes
    def key_down(self, connection_id: str, note: int, velocity: int = 100) -> dict:
        with self._lock:
            conn = self._require_connection(connection_id)
            timbre = self.timbre
            key = (timbre, note)
            seq = self._next_seq()
            if key in conn.held:
                sounding = self._sounding()
                self._record(
                    seq,
                    "key_down",
                    connection_id,
                    conn.keyboard_id,
                    {"note": note, "timbre": timbre, "repeat": True},
                    [],
                    sounding,
                )
                return self._result(
                    seq,
                    [],
                    sounding,
                    applied=False,
                    message=f"note {note} already held under timbre {timbre!r}",
                )

            commands: List[dict] = []
            voice = self._voices.get(key)
            if voice is None:
                voice = _Voice(timbre=timbre, note=note, velocity=velocity)
                self._voices[key] = voice
                commands.append(
                    {
                        "seq": seq,
                        "type": "note_on",
                        "timbre": timbre,
                        "note": note,
                        "velocity": velocity,
                    }
                )
            voice.holders.append(connection_id)
            conn.held[key] = _KeyPress(timbre=timbre, note=note, velocity=velocity)
            self._note_take_event(
                conn.keyboard_id, seq, "note_on", timbre, note, velocity
            )
            sounding = self._sounding()
            self._record(
                seq,
                "key_down",
                connection_id,
                conn.keyboard_id,
                {
                    "note": note,
                    "timbre": timbre,
                    "velocity": velocity,
                    "sources": len(voice.holders),
                },
                commands,
                sounding,
            )
            return self._result(seq, commands, sounding)

    def key_up(self, connection_id: str, note: int) -> dict:
        with self._lock:
            conn = self._require_connection(connection_id)
            key = self._find_held(conn, note)
            seq = self._next_seq()
            if key is None:
                sounding = self._sounding()
                self._record(
                    seq,
                    "key_up",
                    connection_id,
                    conn.keyboard_id,
                    {"note": note, "held": False},
                    [],
                    sounding,
                )
                return self._result(
                    seq,
                    [],
                    sounding,
                    applied=False,
                    message=f"note {note} is not held by this connection",
                )

            del conn.held[key]
            commands = self._release_holder(key, connection_id, seq)
            self._note_take_event(
                conn.keyboard_id, seq, "note_off", key[0], key[1]
            )
            sounding = self._sounding()
            self._record(
                seq,
                "key_up",
                connection_id,
                conn.keyboard_id,
                {"note": note, "timbre": key[0]},
                commands,
                sounding,
            )
            return self._result(seq, commands, sounding)

    def _find_held(self, conn: _Connection, note: int) -> Optional[VoiceKey]:
        # A physical key-up carries only a note number. If the same note is
        # somehow held under several timbres, release the most recent press.
        for key in reversed(list(conn.held.keys())):
            if key[1] == note:
                return key
        return None

    def _release_holder(
        self, key: VoiceKey, connection_id: str, seq: int
    ) -> List[dict]:
        voice = self._voices.get(key)
        if voice is None or connection_id not in voice.holders:
            return []
        voice.holders.remove(connection_id)
        if voice.holders:
            return []
        del self._voices[key]
        return [
            {
                "seq": seq,
                "type": "note_off",
                "timbre": voice.timbre,
                "note": voice.note,
            }
        ]

    def _release_all(self, conn: _Connection, seq: int) -> List[dict]:
        commands: List[dict] = []
        for key in list(conn.held.keys()):
            del conn.held[key]
            commands.extend(self._release_holder(key, conn.connection_id, seq))
        return commands

    # ---------------------------------------------------------------- timbre
    def set_timbre(self, connection_id: str, timbre: str) -> dict:
        with self._lock:
            conn = self._require_connection(connection_id)
            self._check_timbre(timbre)
            seq = self._next_seq()
            previous = self.timbre
            self.timbre = timbre
            sounding = self._sounding()
            self._record(
                seq,
                "set_timbre",
                connection_id,
                conn.keyboard_id,
                {"timbre": timbre, "previous_timbre": previous},
                [],
                sounding,
            )
            return self._result(
                seq,
                [],
                sounding,
                applied=timbre != previous,
                message=f"timbre {previous!r} -> {timbre!r}",
            )

    # ------------------------------------------------------------------ take
    def take(self, keyboard_id: str, start_seq: int, end_seq: int) -> dict:
        """Compile a monitor take for one keyboard over an accepted range.

        ``start_seq`` and ``end_seq`` are *accepted* sequence numbers (an
        operation was accepted if it appears in ``GET /audit``; rejected ones
        never advance ``seq``). Both ends are inclusive: the start operation
        is the segment head, and events caused by the end operation are the
        last recorded ones. Requires ``1 <= start_seq <= end_seq <= seq``.

        The result is independent of audio playback and of other keyboards'
        shared presses: it carries the selected keyboard's own timbre,
        velocity and release times. Compilation is a pure read under the
        engine lock, so regenerating the same range returns identical output.
        """
        with self._lock:
            if keyboard_id not in self._known_keyboards:
                raise UnknownKeyboard(f"unknown keyboard {keyboard_id!r}")
            if start_seq < 1 or end_seq < start_seq or end_seq > self._seq:
                raise InvalidRange(
                    f"need 1 <= start_seq <= end_seq <= {self._seq}; got "
                    f"start_seq={start_seq}, end_seq={end_seq}"
                )
            head_ms = self._elapsed_ms.get(start_seq)
            end_ms = self._elapsed_ms.get(end_seq)
            if head_ms is None or end_ms is None:
                raise InvalidRange(
                    "start_seq/end_seq must be accepted operation sequence numbers"
                )

            timeline = self._timelines.get(keyboard_id)
            if timeline is None:
                # Known keyboard that never pressed a key: an empty take.
                timeline = _KeyboardTimeline()
            # Held by this keyboard after the head operation => onsets at 0 ms,
            # emitted in the order they were pressed (acceptance order).
            held_at_head = timeline.state_after(start_seq)
            commands: List[dict] = []
            for key in sorted(
                held_at_head, key=lambda k: (held_at_head[k].seq, k)
            ):
                press = held_at_head[key]
                commands.append(
                    self._take_command(
                        time_ms=0,
                        kind="note_on",
                        timbre=press.timbre,
                        note=press.note,
                        velocity=press.velocity,
                        keyboard_id=keyboard_id,
                        origin="head",
                        seq=press.seq,
                    )
                )

            # Recorded events after the head through the end operation.
            for event in timeline.events_between(start_seq, end_seq):
                commands.append(
                    self._take_command(
                        time_ms=_ms_between(head_ms, self._elapsed_ms[event.seq]),
                        kind=event.type,
                        timbre=event.timbre,
                        note=event.note,
                        velocity=event.velocity,
                        keyboard_id=keyboard_id,
                        origin="segment",
                        seq=event.seq,
                    )
                )

            # Anything still held at the end gets a tail release at end time,
            # in press order so the tail is deterministic.
            tail_ms = _ms_between(head_ms, end_ms)
            still_held = timeline.state_after(end_seq)
            for key in sorted(still_held, key=lambda k: (still_held[k].seq, k)):
                commands.append(
                    self._take_command(
                        time_ms=tail_ms,
                        kind="note_off",
                        timbre=key[0],
                        note=key[1],
                        velocity=None,
                        keyboard_id=keyboard_id,
                        origin="tail",
                        seq=None,
                    )
                )

            return {
                "keyboard_id": keyboard_id,
                "start_seq": start_seq,
                "end_seq": end_seq,
                "duration_ms": tail_ms,
                "note_on_count": sum(1 for c in commands if c["type"] == "note_on"),
                "note_off_count": sum(
                    1 for c in commands if c["type"] == "note_off"
                ),
                "commands": commands,
            }

    @staticmethod
    def _take_command(
        time_ms: int,
        kind: str,
        timbre: str,
        note: int,
        velocity: Optional[int],
        keyboard_id: str,
        origin: str,
        seq: Optional[int],
    ) -> dict:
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

    # ----------------------------------------------------------------- state
    def state(self) -> dict:
        with self._lock:
            return {
                "seq": self._seq,
                "timbre": self.timbre,
                "available_timbres": list(self.available_timbres),
                "sounding": self._sounding(),
                "connections": [
                    {
                        "connection_id": c.connection_id,
                        "keyboard_id": c.keyboard_id,
                        "generation": c.generation,
                        "connected_at": c.connected_at,
                        "held_notes": sorted(k[1] for k in c.held),
                    }
                    for c in self._connections.values()
                ],
            }

    def audit(self, after_seq: int = 0) -> dict:
        with self._lock:
            return {
                "seq": self._seq,
                "entries": [
                    copy.deepcopy(e) for e in self._audit if e["seq"] > after_seq
                ],
            }

    def audit_verification(self, after_seq: int = 0) -> dict:
        """Check that replaying commands reproduces each stored snapshot."""
        with self._lock:
            entries = [copy.deepcopy(e) for e in self._audit if e["seq"] > after_seq]
        replayed = replay_commands(entries)
        mismatches = []
        for entry, (seq, sounding) in zip(entries, replayed):
            expected = sounding_voices(entry["sounding"])
            if sounding != expected:
                mismatches.append(
                    {"seq": seq, "replayed": sounding, "recorded": expected}
                )
        return {
            "ok": not mismatches,
            "entries": len(entries),
            "mismatches": mismatches,
        }
