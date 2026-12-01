"""User-authored action overlays and opt-in Todoist drafts, never evidence.

Todoist URL scheme reference: https://developer.todoist.com/api/v1/#tag/Url-schemes
No credentials, outbound requests or external-task completion claims are used.
"""

import hashlib
import json
from urllib.parse import quote, urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from .auth import principal
from .db import now, session_for

router = APIRouter()


class TaskEdit(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    owner: str = Field(default="", max_length=120)
    due: str = Field(default="", max_length=120)

    @field_validator("text", "owner", "due")
    @classmethod
    def clean(cls, value):
        value = value.strip()
        if any(ord(c) < 32 for c in value):
            raise ValueError("Use a single line of text")
        return value

    @field_validator("text")
    @classmethod
    def nonempty(cls, value):
        if not value:
            raise ValueError("Task text is required")
        return value


def draft_links(action):
    """Open a review UI only. Due/owner stay literal notes to avoid date shifts."""
    notes = []
    if action.get("owner"):
        notes.append("Owner: " + action["owner"])
    if action.get("due"):
        notes.append("Due (review): " + action["due"])
    notes.append("From SudoAI. Review all details before adding.")
    notes.append(
        "Original cited action: " + action.get("original_text", action["text"])
    )
    encoded = lambda values: urlencode(values, quote_via=quote)
    return {
        "desktop": "todoist://openquickadd?"
        + encoded({"content": action["text"], "description": "\n".join(notes)}),
        "mobile": "todoist://addtask?"
        + encoded({"content": action["text"] + " (" + "; ".join(notes) + ")"}),
    }


def overlay(db, session_id, summary):
    edits = {
        r["task_id"]: r
        for r in db.execute(
            "SELECT * FROM task_edits WHERE session_id=?", (session_id,)
        )
    }
    for action in summary.get("actions", []):
        for key in ("text", "owner", "due"):
            action["original_" + key] = action.get(key)
        edit = edits.get(action["task_id"])
        action["user_edited"] = edit is not None
        if edit:
            for key in ("text", "owner", "due"):
                action[key] = edit[key]
        action["todoist_links"] = draft_links(action)
    return summary


@router.put("/api/v1/sessions/{sid}/tasks/{task_id}/edit")
def edit_task(
    request: Request, sid: UUID, task_id: str, body: TaskEdit, user=Depends(principal)
):
    with request.app.state.store.connect(write=True) as db:
        row = session_for(db, user["id"], str(sid))
        actions = json.loads(row["summary"] or "{}").get("actions", [])
        if not any(
            hashlib.sha256(a["text"].encode()).hexdigest()[:24] == task_id
            for a in actions
        ):
            raise HTTPException(404, "Action item unavailable")
        db.execute(
            """INSERT INTO task_edits(session_id,task_id,text,owner,due,updated_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(session_id,task_id) DO UPDATE SET
            text=excluded.text,owner=excluded.owner,due=excluded.due,updated_at=excluded.updated_at""",
            (str(sid), task_id, body.text, body.owner, body.due, now()),
        )
    return {"saved": True, "user_edited": True}
