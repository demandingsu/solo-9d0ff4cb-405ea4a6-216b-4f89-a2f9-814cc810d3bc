"""FastAPI entry point for the keyboard ensemble simulator.

Run locally:      uvicorn app.main:app --reload
Run with Docker:  docker compose up --build   ->  http://localhost:8000/docs
"""

from __future__ import annotations

import os
from typing import List, Optional

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from app.ensemble import Ensemble, EnsembleError
from app.models import (
    AuditResponse,
    Command,
    ConnectRequest,
    ConnectResult,
    DisconnectRequest,
    KeyDownRequest,
    KeyUpRequest,
    OperationResult,
    RejectResult,
    SetTimbreRequest,
    StateResponse,
)

_DEFAULT_TIMBRES = ["grand-piano", "electric-piano", "strings", "organ", "synth-lead"]


def _timbres_from_env() -> List[str]:
    raw = os.environ.get("ENSEMBLE_TIMBRES", "")
    timbres = [t.strip() for t in raw.split(",") if t.strip()]
    return timbres or list(_DEFAULT_TIMBRES)


def create_app(
    available_timbres: Optional[List[str]] = None,
    default_timbre: Optional[str] = None,
) -> FastAPI:
    timbres = available_timbres or _timbres_from_env()
    timbre = default_timbre or os.environ.get("ENSEMBLE_DEFAULT_TIMBRE", timbres[0])
    engine = Ensemble(available_timbres=timbres, default_timbre=timbre)

    app = FastAPI(
        title="Keyboard Ensemble Simulator",
        version="1.0.0",
        description=(
            "Two keyboards plugged into one synthesizer, practising ensemble. "
            "Every accepted operation returns an acceptance `seq`, the "
            "`note_on`/`note_off` commands it produced, and the full sounding "
            "list afterwards.\n\n"
            "**Voice rules**\n"
            "* One voice per `(timbre, note)`; shared presses across "
            "connections make `note_on` fire once, and `note_off` fires only "
            "when the last source releases.\n"
            "* A timbre change affects only keys pressed afterwards; keys "
            "already down keep the timbre pinned at press time.\n"
            "* Disconnect releases the connection's held keys. Reconnecting "
            "the same `keyboard_id` takes over: old keys are released and the "
            "old token is rejected as stale (409) with the sounding list "
            "unchanged.\n"
            "* Accepted operations are serialized and applied in `seq` order; "
            "`GET /audit` is a replayable log "
            "(`GET /audit/verify` replays commands and checks snapshots).\n\n"
            "**Errors**\n"
            "* `404 unknown_connection` - token never issued.\n"
            "* `409 stale_connection` - token was superseded by a reconnect or "
            "disconnect; the operation is refused and the sounding list is "
            "returned unchanged.\n"
            "* `400 unknown_timbre`; schema/validation errors are FastAPI's "
            "`422` with a `detail` list.\n\n"
            "Try it in **/docs**: connect two keyboards, press the same note "
            "from both, release one, change timbre, disconnect, reconnect."
        ),
        openapi_tags=[
            {"name": "lifecycle", "description": "Connect / disconnect keyboards."},
            {"name": "performance", "description": "Key presses, releases, timbre."},
            {"name": "inspection", "description": "State, audit and replay checks."},
        ],
        responses={
            400: {"model": RejectResult, "description": "Unknown timbre."},
            404: {"model": RejectResult, "description": "Unknown connection."},
            409: {"model": RejectResult, "description": "Stale connection."},
        },
    )

    def _reject(exc: EnsembleError) -> JSONResponse:
        body = RejectResult(
            error=exc.error,
            detail=exc.detail,
            seq=None,
            commands=[],
            sounding=engine.state()["sounding"],
        )
        return JSONResponse(status_code=exc.http_status, content=body.model_dump())

    @app.exception_handler(EnsembleError)
    async def _ensemble_error_handler(_request, exc: EnsembleError) -> JSONResponse:
        return _reject(exc)

    # ------------------------------------------------------------- lifecycle
    @app.post(
        "/connect",
        response_model=ConnectResult,
        tags=["lifecycle"],
        summary="Attach a keyboard (reconnecting the same keyboard takes over)",
    )
    def connect(body: ConnectRequest) -> dict:
        return engine.connect(keyboard_id=body.keyboard_id)

    @app.post(
        "/disconnect",
        response_model=OperationResult,
        tags=["lifecycle"],
        summary="Detach a keyboard and release every key it holds",
    )
    def disconnect(body: DisconnectRequest) -> dict:
        return engine.disconnect(connection_id=body.connection_id)

    # ----------------------------------------------------------- performance
    @app.post(
        "/key/down",
        response_model=OperationResult,
        tags=["performance"],
        summary="Press a key",
    )
    def key_down(body: KeyDownRequest) -> dict:
        return engine.key_down(
            connection_id=body.connection_id, note=body.note, velocity=body.velocity
        )

    @app.post(
        "/key/up",
        response_model=OperationResult,
        tags=["performance"],
        summary="Release a key",
    )
    def key_up(body: KeyUpRequest) -> dict:
        return engine.key_up(connection_id=body.connection_id, note=body.note)

    @app.post(
        "/timbre",
        response_model=OperationResult,
        tags=["performance"],
        summary="Change timbre (affects only later key presses)",
    )
    def set_timbre(body: SetTimbreRequest) -> dict:
        return engine.set_timbre(connection_id=body.connection_id, timbre=body.timbre)

    # ------------------------------------------------------------ inspection
    @app.get(
        "/state",
        response_model=StateResponse,
        tags=["inspection"],
        summary="Current sequence, timbre, sounding voices and connections",
    )
    def state() -> dict:
        return engine.state()

    @app.get(
        "/audit",
        response_model=AuditResponse,
        tags=["inspection"],
        summary="Replayable log of accepted operations",
    )
    def audit(after_seq: int = Query(default=0, ge=0)) -> dict:
        return engine.audit(after_seq=after_seq)

    @app.get(
        "/audit/verify",
        tags=["inspection"],
        summary="Replay the command stream and verify recorded sounding snapshots",
    )
    def audit_verify(after_seq: int = Query(default=0, ge=0)) -> dict:
        return engine.audit_verification(after_seq=after_seq)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict:
        return {"status": "ok"}

    app.state.engine = engine
    return app


app = create_app()
