"""Opt-in chunk-level transcript preview, separate from final citation evidence."""

import asyncio
import io
import json
import wave
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .auth import principal
from .db import digest, now, session_for, uid
from .speakers import diarize, reconcile_speaker_text, source_speaker
from .voice_profiles import references
from .voice_profiles import router as profile_router

router = APIRouter()
router.include_router(profile_router)


class LivePolicy(BaseModel):
    enabled: bool = False
    consent: bool = False
    held: bool = True
    diarize: bool = False
    profiles: list[UUID] = Field(default_factory=list, max_length=4)


def allowed(policy):
    return bool(
        policy and policy["enabled"] and policy["consent"] and not policy["held"]
    )


@router.put("/sessions/{sid}/live")
def configure(
    sid: UUID,
    body: LivePolicy,
    request: Request,
    user: Annotated[dict, Depends(principal)],
):
    sid = str(sid)
    if body.enabled and (not body.consent or body.held):
        raise HTTPException(
            422,
            "Live transcription requires explicit processing consent and released uploads",
        )
    if body.profiles and not body.diarize:
        raise HTTPException(422, "Voice references require speaker separation")
    with request.app.state.store.connect(write=True) as db:
        session = session_for(db, user["id"], sid)
        if session["manifest"] is not None:
            raise HTTPException(409, "Meeting was already finalized")
        if body.profiles:
            references(db, request.app.state.store, user["id"], body.profiles)
        db.execute(
            """INSERT INTO live_capture(session_id,enabled,consent,held,revision,diarize,profiles)
            VALUES(?,?,?,?,1,?,?) ON CONFLICT(session_id) DO UPDATE SET enabled=excluded.enabled,
            consent=excluded.consent,held=excluded.held,revision=live_capture.revision+1,diarize=excluded.diarize,profiles=excluded.profiles""",
            (
                sid,
                body.enabled,
                body.consent,
                body.held,
                body.diarize,
                json.dumps([str(p) for p in body.profiles]),
            ),
        )
    return {
        "enabled": body.enabled,
        "held": body.held,
        "notice": "Requests already in flight cannot be recalled. Drafts are not final citation evidence.",
    }


@router.get("/sessions/{sid}/live")
def transcript(sid: UUID, request: Request, user: Annotated[dict, Depends(principal)]):
    sid = str(sid)
    with request.app.state.store.connect() as db:
        session_for(db, user["id"], sid)
        policy = db.execute(
            "SELECT * FROM live_capture WHERE session_id=?", (sid,)
        ).fetchone()
        rows = db.execute(
            "SELECT track,seq,start_ms,end_ms,text,segments FROM live_transcript WHERE session_id=? AND state='done' ORDER BY start_ms,track,seq",
            (sid,),
        ).fetchall()
    return {
        "enabled": allowed(policy),
        "draft": True,
        "segments": [
            {
                **dict(r),
                "speaker": source_speaker(r["track"]),
                "segments": json.loads(r["segments"]),
            }
            for r in rows
        ],
    }


@router.post("/sessions/{sid}/live/{track}/{seq}")
async def transcribe(
    sid: UUID,
    track: str,
    seq: int,
    request: Request,
    user: Annotated[dict, Depends(principal)],
):
    sid, store = str(sid), request.app.state.store
    if track not in {"mic", "system", "omi"} or not 0 <= seq < 100000:
        raise HTTPException(422, "Invalid live chunk")
    lease = uid()
    with store.connect(write=True) as db:
        session = session_for(db, user["id"], sid)
        policy = db.execute(
            "SELECT * FROM live_capture WHERE session_id=?", (sid,)
        ).fetchone()
        if not allowed(policy):
            raise HTTPException(409, "Live processing is disabled or held")
        if session["manifest"] is not None:
            raise HTTPException(409, "Meeting was already finalized")
        chunk = db.execute(
            "SELECT * FROM chunks WHERE session_id=? AND track=? AND seq=?",
            (sid, track, seq),
        ).fetchone()
        if chunk is None or chunk["asset"] is None:
            raise HTTPException(404, "Audio chunk unavailable")
        if chunk["end_ms"] - chunk["start_ms"] > 30000:
            raise HTTPException(422, "Live chunk must fit in 30 seconds")
        try:
            data = store.asset_path(chunk["asset"]).read_bytes()
            if digest(data) != chunk["digest"]:
                raise ValueError("Changed source audio")
            with wave.open(io.BytesIO(data)) as audio:
                actual_ms = audio.getnframes() * 1000 / audio.getframerate()
                if (
                    audio.getnchannels() != 1
                    or audio.getsampwidth() != 2
                    or not 0 < actual_ms <= 30000
                    or abs(actual_ms - (chunk["end_ms"] - chunk["start_ms"])) > 2
                ):
                    raise ValueError()
        except (OSError, ValueError, wave.Error, EOFError, ZeroDivisionError):
            raise HTTPException(
                422,
                "Live preview requires at most 30 seconds of mono PCM16 WAV matching its timestamps",
            ) from None
        existing = db.execute(
            "SELECT * FROM live_transcript WHERE session_id=? AND track=? AND seq=?",
            (sid, track, seq),
        ).fetchone()
        if existing and existing["state"] == "done":
            return {
                "state": "done",
                "draft": True,
                "text": existing["text"],
                "speaker": source_speaker(track),
                "segments": json.loads(existing["segments"]),
            }
        if (
            existing
            and existing["state"] == "running"
            and existing["claimed_at"] > now() - 120
        ):
            raise HTTPException(409, "Live chunk is already processing")
        revision = policy["revision"]
        db.execute(
            """INSERT INTO live_transcript(session_id,track,seq,start_ms,end_ms,text,state,lease,claimed_at) VALUES(?,?,?,?,?,?,'running',?,?)
            ON CONFLICT(session_id,track,seq) DO UPDATE SET state='running',lease=excluded.lease,claimed_at=excluded.claimed_at""",
            (sid, track, seq, chunk["start_ms"], chunk["end_ms"], "", lease, now()),
        )
        mime = chunk["mime"]
        use_diarization = bool(policy["diarize"])
        voice_refs = (
            references(db, store, user["id"], json.loads(policy["profiles"]))
            if use_diarization
            else []
        )
    try:
        segments = []
        models = []
        provider = request.app.state.provider
        speech_model = getattr(
            getattr(provider, "settings", None), "speech_model", "unknown"
        )
        if use_diarization:
            speaker_result, speech_result = await asyncio.gather(
                diarize(
                    provider,
                    data,
                    mime,
                    chunk["end_ms"] - chunk["start_ms"],
                    voice_refs,
                ),
                provider.transcribe(data, mime),
                return_exceptions=True,
            )
            if not isinstance(speaker_result, BaseException):
                text, segments = speaker_result
                models.append("gpt-4o-transcribe-diarize")
            else:
                text = ""
            if (
                isinstance(speech_result, str)
                and speech_result.strip()
                and len(speech_result) <= 100000
            ):
                text = speech_result
                segments = reconcile_speaker_text(text, segments)
                models.append(speech_model)
            if not models:
                raise ValueError("Neither preview provider returned usable text")
        else:
            text = await provider.transcribe(data, mime)
            models.append(speech_model)
        if not isinstance(text, str) or len(text) > 100000:
            raise ValueError("Invalid preview response")
    except Exception:  # noqa: BLE001 - optional providers must not leak errors or strand the lease
        with store.connect(write=True) as db:
            db.execute(
                "UPDATE live_transcript SET state='failed' WHERE session_id=? AND track=? AND seq=? AND lease=?",
                (sid, track, seq, lease),
            )
        raise HTTPException(
            502, "Live transcription unavailable; original audio retained"
        ) from None
    with store.connect(write=True) as db:
        if db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
            db.executemany(
                "INSERT INTO usage(session_id,operation,model,audio_ms) VALUES(?,'live_transcribe',?,?)",
                [(sid, model, chunk["end_ms"] - chunk["start_ms"]) for model in models],
            )
        policy = db.execute(
            "SELECT * FROM live_capture WHERE session_id=?", (sid,)
        ).fetchone()
        session = db.execute(
            "SELECT manifest FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        if (
            not allowed(policy)
            or policy["revision"] != revision
            or not session
            or session["manifest"] is not None
        ):
            db.execute(
                "DELETE FROM live_transcript WHERE session_id=? AND track=? AND seq=? AND lease=?",
                (sid, track, seq, lease),
            )
            discarded = True
        else:
            discarded = False
        if not discarded:
            db.execute(
                "UPDATE live_transcript SET state='done',text=?,segments=? WHERE session_id=? AND track=? AND seq=? AND lease=?",
                (text, json.dumps(segments), sid, track, seq, lease),
            )
    if discarded:
        raise HTTPException(409, "Live processing changed; draft response discarded")
    return {
        "state": "done",
        "draft": True,
        "text": text,
        "speaker": source_speaker(track),
        "segments": segments,
    }
