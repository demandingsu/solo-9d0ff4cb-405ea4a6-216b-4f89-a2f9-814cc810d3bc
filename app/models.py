"""Pydantic request/response models for the keyboard ensemble API."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class ConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keyboard_id: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description=(
            "Stable identity of the physical keyboard (e.g. 'kbd-left'). "
            "Connecting an id that is already live is a reconnect/takeover: "
            "the previous connection's held keys are released and its token "
            "becomes stale."
        ),
        examples=["kbd-left"],
    )


class DisconnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="Connection token returned by POST /connect.",
    )


class KeyDownRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: str = Field(..., min_length=1, max_length=128)
    note: int = Field(
        ...,
        ge=0,
        le=127,
        description="MIDI note number. The timbre is resolved at press time and "
        "pinned to this key until it is released.",
        examples=[60],
    )
    velocity: int = Field(default=100, ge=1, le=127)


class KeyUpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: str = Field(..., min_length=1, max_length=128)
    note: int = Field(..., ge=0, le=127)


class SetTimbreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: str = Field(..., min_length=1, max_length=128)
    timbre: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="New synth timbre; affects only keys pressed afterwards.",
        examples=["strings"],
    )


class VoiceState(BaseModel):
    """One sounding voice: a (timbre, note) pair currently held down."""

    timbre: str
    note: int
    velocity: int
    sources: List[str] = Field(
        ...,
        description="Connection tokens currently holding this voice down.",
    )


CommandType = Literal["note_on", "note_off"]


class Command(BaseModel):
    """A synthesizer command, applied in acceptance-sequence order."""

    seq: int = Field(..., description="Acceptance sequence number of the operation.")
    type: CommandType
    timbre: str
    note: int
    velocity: Optional[int] = Field(
        default=None, description="Only present for note_on."
    )


class AuditEntry(BaseModel):
    """Persistent, replayable record of one accepted operation."""

    seq: int
    op: str
    connection_id: Optional[str]
    keyboard_id: Optional[str]
    accepted_at: float
    elapsed_ms: int = Field(
        ...,
        description=(
            "Whole milliseconds since the engine started (monotonic clock). "
            "Take offsets are differences of these values, so a take can be "
            "rebuilt from the audit log alone."
        ),
    )
    detail: Dict[str, Any]
    commands: List[Command]
    sounding: List[VoiceState] = Field(
        ..., description="Sounding state immediately after this operation."
    )


class OperationResult(BaseModel):
    """Returned by every accepted operation (HTTP 200).

    ``seq`` is the acceptance sequence number. ``commands`` are the note_on /
    note_off instructions produced by *this* operation (empty when it emitted
    no command, e.g. a shared press or a timbre change). ``sounding`` is the
    full sounding list after applying this operation in sequence order.
    """

    seq: int
    commands: List[Command]
    sounding: List[VoiceState]
    applied: bool = Field(
        ...,
        description=(
            "True when this operation changed ensemble state or emitted "
            "commands; False for accepted but inert operations (a repeated "
            "press of a note already held under the current timbre, a release "
            "of a note not held by this connection, or setting the timbre that "
            "is already current). Setting a timbre is otherwise applied with "
            "no commands."
        ),
    )
    message: Optional[str] = None


class ConnectResult(OperationResult):
    connection_id: str = Field(..., description="Token to use for later operations.")
    keyboard_id: str
    generation: int = Field(
        ...,
        description="Reconnect counter for this keyboard_id; a new connect issues "
        "a new token and increments it.",
    )
    previous_connection_id: Optional[str] = Field(
        default=None,
        description="Token of the same keyboard's connection that was taken over, "
        "if any.",
    )


class RejectResult(BaseModel):
    """Returned for stale (409) or unknown (404) connections, unknown timbres etc."""

    error: str
    detail: str
    seq: Optional[int] = Field(
        default=None, description="Always null: rejected operations are not accepted."
    )
    commands: List[Command] = Field(default_factory=list)
    sounding: List[VoiceState] = Field(
        ..., description="Unchanged sounding state at rejection time."
    )


class StateResponse(BaseModel):
    seq: int
    timbre: str
    available_timbres: List[str]
    sounding: List[VoiceState]
    connections: List[Dict[str, Any]]


class AuditResponse(BaseModel):
    seq: int
    entries: List[AuditEntry]


TakeOrigin = Literal["head", "segment", "tail"]


class TakeCommand(BaseModel):
    """One cue instruction for the recording engineer's monitor feed.

    ``time_ms`` is the offset from the *segment head*: the acceptance of the
    requested ``start_seq``. Commands are ordered for playback from silence:
    every key the selected keyboard still held at the head sounds at 0 ms,
    recorded presses/releases follow in acceptance order, and releases added at
    the tail make the segment end silent.
    """

    time_ms: int = Field(..., ge=0)
    type: CommandType
    timbre: str
    note: int
    velocity: Optional[int] = Field(
        default=None, description="Only present for note_on."
    )
    keyboard_id: str = Field(
        ..., description="Keyboard whose press pinned the timbre/velocity."
    )
    origin: TakeOrigin = Field(
        ...,
        description=(
            "head: already held when the start operation ended, sounded at "
            "0 ms. segment: recorded between start_seq (exclusive) and "
            "end_seq (inclusive). tail: release appended at the segment end "
            "so playback finishes silent."
        ),
    )
    seq: Optional[int] = Field(
        default=None,
        description=(
            "Acceptance sequence of the operation that caused this change; "
            "for head onsets the original press (<= start_seq), for tail "
            "releases null."
        ),
    )


class TakeResponse(BaseModel):
    """A per-keyboard monitor take compiled from an accepted sequence range."""

    keyboard_id: str
    start_seq: int = Field(..., description="Accepted seq of the segment head.")
    end_seq: int = Field(..., description="Accepted seq of the segment end.")
    duration_ms: int = Field(
        ..., description="Time from the segment head to the end operation."
    )
    note_on_count: int
    note_off_count: int
    commands: List[TakeCommand]
