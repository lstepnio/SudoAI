"""Revocable, owner-scoped references to retained audio, never a second audio copy."""

import base64
import io
import wave
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .auth import principal
from .db import digest, session_for, uid

router = APIRouter()


class Enrollment(BaseModel):
    name: str = Field(min_length=1, max_length=80, pattern=r"^[\w .-]+$")
    session_id: UUID
    track: str
    seq: int = Field(ge=0)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    consent: bool = False


def reference_audio(data, start_ms, end_ms):
    if not 2000 <= end_ms - start_ms <= 10000:
        raise ValueError("Reference must be 2 to 10 seconds")
    with wave.open(io.BytesIO(data)) as src:
        rate = src.getframerate()
        if (
            src.getnchannels() != 1
            or src.getsampwidth() != 2
            or src.getcomptype() != "NONE"
            or end_ms * rate > src.getnframes() * 1000
        ):
            raise ValueError("Reference requires retained mono PCM16 WAV")
        src.setpos(start_ms * rate // 1000)
        pcm = src.readframes((end_ms - start_ms) * rate // 1000)
    if not any(pcm):
        raise ValueError("Reference is silent")
    out = io.BytesIO()
    with wave.open(out, "wb") as dest:
        dest.setnchannels(1)
        dest.setsampwidth(2)
        dest.setframerate(rate)
        dest.writeframes(pcm)
    return "data:audio/wav;base64," + base64.b64encode(out.getvalue()).decode()


def references(db, store, owner, ids):
    result = []
    for profile_id in ids:
        profile = db.execute(
            """SELECT p.*,c.asset,c.digest FROM voice_profiles p JOIN chunks c
            ON c.session_id=p.session_id AND c.track=p.track AND c.seq=p.seq
            WHERE p.id=? AND p.owner=?""",
            (str(profile_id), owner),
        ).fetchone()
        if not profile or not profile["asset"]:
            raise HTTPException(
                409, "Voice reference unavailable or expired; enroll again"
            )
        try:
            data = store.asset_path(profile["asset"]).read_bytes()
            if digest(data) != profile["digest"]:
                raise ValueError("Changed reference audio")
            data_url = reference_audio(
                data,
                profile["start_ms"],
                profile["end_ms"],
            )
        except (ValueError, OSError, wave.Error, EOFError):
            raise HTTPException(
                409, "Voice reference unavailable; enroll again"
            ) from None
        result.append({"name": profile["name"], "data_url": data_url})
    if len({r["name"] for r in result}) != len(result):
        raise HTTPException(422, "Voice reference names must be distinct")
    return result


@router.post("/voice-profiles")
def enroll(
    body: Enrollment, request: Request, user: Annotated[dict, Depends(principal)]
):
    if not body.consent:
        raise HTTPException(
            422, "Explicit consent to reuse this voice sample is required"
        )
    store, pid = request.app.state.store, uid()
    with store.connect(write=True) as db:
        session_for(db, user["id"], str(body.session_id))
        chunk = db.execute(
            "SELECT asset,mime FROM chunks WHERE session_id=? AND track=? AND seq=?",
            (str(body.session_id), body.track, body.seq),
        ).fetchone()
        if (
            not chunk
            or not chunk["asset"]
            or chunk["mime"] not in {"audio/wav", "audio/x-wav"}
        ):
            raise HTTPException(422, "Reference requires retained mono PCM16 WAV")
        try:
            reference_audio(
                store.asset_path(chunk["asset"]).read_bytes(),
                body.start_ms,
                body.end_ms,
            )
        except (ValueError, OSError, wave.Error, EOFError):
            raise HTTPException(
                422, "Select 2 to 10 seconds of non-silent mono PCM16 WAV"
            ) from None
        db.execute(
            "INSERT INTO voice_profiles VALUES(?,?,?,?,?,?,?,?)",
            (
                pid,
                user["id"],
                body.name,
                str(body.session_id),
                body.track,
                body.seq,
                body.start_ms,
                body.end_ms,
            ),
        )
    return {
        "id": pid,
        "name": body.name,
        "identity": "unverified reference",
        "retention": "Expires with original audio; no separate audio copy retained",
    }


@router.get("/voice-profiles")
def profiles(request: Request, user: Annotated[dict, Depends(principal)]):
    with request.app.state.store.connect() as db:
        return [
            dict(r)
            for r in db.execute(
                """SELECT p.id,p.name,c.asset IS NOT NULL AS available FROM voice_profiles p
            JOIN chunks c ON c.session_id=p.session_id AND c.track=p.track AND c.seq=p.seq WHERE p.owner=?""",
                (user["id"],),
            )
        ]


@router.delete("/voice-profiles/{pid}")
def revoke(pid: UUID, request: Request, user: Annotated[dict, Depends(principal)]):
    with request.app.state.store.connect(write=True) as db:
        db.execute(
            "DELETE FROM voice_profiles WHERE id=? AND owner=?", (str(pid), user["id"])
        )
    return {
        "revoked": True,
        "notice": "Existing requests cannot be recalled. Future requests cannot use this reference.",
    }
