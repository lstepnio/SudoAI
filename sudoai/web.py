import hashlib
import json
from datetime import date
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from .ai import answer, contains_phrase, search
from .auth import COOKIE, csrf, principal
from .db import now, session_for, uid
from .memory import memory_for, project_for, project_list
from .recall import day_recap, facts
from .tasks import overlay

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).with_name("templates")))


def clock(ms):
    sec = max(0, int(ms or 0)) // 1000
    return (
        f"{sec // 3600}:{sec // 60 % 60:02}:{sec % 60:02}"
        if sec >= 3600
        else f"{sec // 60}:{sec % 60:02}"
    )


def library_date(value):
    try:
        return date.fromisoformat(value[:10]).strftime("%b %d, %Y").replace(" 0", " ")
    except (ValueError, TypeError):
        return value or ""


templates.env.filters["library_date"] = library_date
templates.env.filters["clock"] = clock


def summary_for(db, row):
    summary = (
        json.loads(row["summary"])
        if row["summary"]
        else {"decisions": [], "actions": [], "highlights": []}
    )
    checked = {
        r[0]
        for r in db.execute(
            "SELECT task_id FROM task_checks WHERE session_id=?", (row["id"],)
        )
    }
    for action in summary["actions"]:
        action["task_id"] = hashlib.sha256(action["text"].encode()).hexdigest()[:24]
        action["completed"] = action["task_id"] in checked
    return overlay(db, row["id"], summary)


def meeting_list(db, owner):
    return [
        dict(r)
        for r in db.execute(
            """SELECT s.id,s.title,s.started_at,s.device,s.duration_ms,s.state,s.error,
      (SELECT count(*) FROM moments WHERE session_id=s.id) AS moments
      FROM sessions s WHERE owner=? ORDER BY started_at DESC,id""",
            (owner,),
        )
    ]


def recent_brief(db, owner, meetings, selected):
    if not meetings:
        return None
    sid = (
        str(selected)
        if selected
        else next(
            (m["id"] for m in meetings if m["state"] == "ready"), meetings[0]["id"]
        )
    )
    row = session_for(db, owner, sid)
    brief = {k: row[k] for k in ("id", "title", "state", "started_at", "duration_ms")}
    summary = summary_for(db, row)
    brief["decision"] = next(iter(summary["decisions"]), None)
    brief["action"] = next((a for a in summary["actions"] if not a["completed"]), None)
    brief["excerpt"] = db.execute(
        """SELECT id,start_ms,speaker,text FROM evidence WHERE session_id=?
        ORDER BY CASE kind WHEN 'screen' THEN 1 ELSE 0 END,start_ms,id LIMIT 1""",
        (sid,),
    ).fetchone()
    refs = (brief["decision"] or {}).get("references", [])
    brief["speakers"] = {}
    if refs:
        slots = ",".join("?" for _ in refs)
        brief["speakers"] = dict(
            db.execute(
                f"SELECT id,speaker FROM evidence WHERE session_id=? AND id IN ({slots})",
                (sid, *(ref["id"] for ref in refs)),
            )
        )
    return brief


def detail(db, owner, sid):
    base = session_for(db, owner, sid)
    m = {k: base[k] for k in base.keys() if k not in {"owner", "manifest"}}
    m["summary"] = summary_for(db, base)
    m["voice_samples"] = [
        dict(row)
        for row in db.execute(
            """SELECT track,seq,start_ms,end_ms FROM chunks
            WHERE session_id=? AND track='mic' AND asset IS NOT NULL
            AND mime IN ('audio/wav','audio/x-wav') AND end_ms-start_ms>=2000
            ORDER BY start_ms,seq""",
            (sid,),
        )
    ]
    m["evidence"] = [
        dict(r)
        for r in db.execute(
            """SELECT e.*, EXISTS(SELECT 1 FROM evidence_audio a WHERE a.evidence_id=e.id) AS has_audio_spans,
      CASE WHEN EXISTS(SELECT 1 FROM evidence_audio a WHERE a.evidence_id=e.id)
      THEN NOT EXISTS(SELECT 1 FROM evidence_audio a LEFT JOIN chunks src
      ON src.session_id=e.session_id AND src.track=e.track AND src.seq=a.seq
      WHERE a.evidence_id=e.id AND src.asset IS NULL)
      ELSE c.asset IS NOT NULL END AS has_audio,
      m.asset IS NOT NULL AS has_image, coalesce(m.bookmarked,0) AS bookmarked,
      marker.id AS bookmark_evidence_id,
      (coalesce(m.bookmarked,0) AND m.asset IS NULL) AS text_bookmark
      FROM evidence e LEFT JOIN chunks c ON c.session_id=e.session_id AND c.track=e.track AND c.seq=e.chunk_seq
      LEFT JOIN moments m ON m.session_id=e.session_id AND m.id=e.moment_id
      LEFT JOIN bookmark_frames f ON f.session_id=e.session_id AND f.frame_id=m.id
      LEFT JOIN evidence marker ON marker.session_id=f.session_id AND marker.moment_id=f.bookmark_id
      WHERE e.session_id=? ORDER BY start_ms,e.id""",
            (sid,),
        )
    ]
    m["speakers"] = {e["id"]: e["speaker"] for e in m["evidence"]}
    m["bookmark_frames"] = {
        e["bookmark_evidence_id"]: e["id"]
        for e in m["evidence"]
        if e["bookmark_evidence_id"]
    }
    m["gaps"] = [
        dict(r)
        for r in db.execute(
            "SELECT track,start_ms,end_ms,reason FROM gaps WHERE session_id=? ORDER BY start_ms",
            (sid,),
        )
    ]
    m["usage"] = [
        dict(r)
        for r in db.execute(
            "SELECT operation,model,sum(audio_ms) audio_ms,sum(input_tokens) input_tokens,sum(output_tokens) output_tokens,count(*) requests FROM usage WHERE session_id=? GROUP BY operation,model",
            (sid,),
        )
    ]
    m["processing"] = dict(
        db.execute(
            """SELECT count(*) total, count(CASE WHEN state='done' THEN 1 END) completed
        FROM jobs WHERE session_id=? AND revision=?""",
            (sid, base["revision"]),
        ).fetchone()
    )
    m["retries"] = db.execute(
        "SELECT coalesce(sum(max(0,attempts-1)),0) FROM jobs WHERE session_id=?", (sid,)
    ).fetchone()[0]
    return m


def template(request, name, user=None, **context):
    return templates.TemplateResponse(
        request=request,
        name=name,
        context={
            "user": user,
            "csrf": csrf(request.cookies.get(COOKIE, "")),
            "section": "library",
            "ai_available": request.app.state.worker.available if user else False,
            "android_build": (
                request.app.state.settings.data / "distribution" / "SudoAI-Android.apk"
            ).is_file(),
            **context,
        },
    )


@router.get("/downloads/android")
def download_android(request: Request, user=Depends(principal)):
    path = request.app.state.settings.data / "distribution" / "SudoAI-Android.apk"
    if not path.is_file():
        raise HTTPException(404, "Android pilot build unavailable")
    return FileResponse(
        path, filename=path.name, media_type="application/vnd.android.package-archive"
    )


@router.get("/")
def home(
    request: Request, q: str = "", view: str = "library", meeting: UUID | None = None
):
    try:
        user = principal(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return template(request, "welcome.html")
        raise
    if len(q) > 500:
        raise HTTPException(422, "Shorten the search")
    q = q.strip()
    with request.app.state.store.connect() as db:
        meetings = meeting_list(db, user["id"])
        results = search(db, user["id"], q) if q.strip() else []
        brief = (
            recent_brief(db, user["id"], meetings, meeting)
            if not q.strip() and view != "actions"
            else None
        )
        tasks = []
        if view == "actions":
            for row in db.execute(
                "SELECT * FROM sessions WHERE owner=? AND summary IS NOT NULL ORDER BY started_at DESC",
                (user["id"],),
            ):
                tasks.extend(
                    {**task, "meeting": row["title"], "session_id": row["id"]}
                    for task in summary_for(db, row)["actions"]
                )
    return template(
        request,
        "library.html",
        user,
        meetings=meetings,
        brief=brief,
        results=results,
        title_matches=[m for m in meetings if q.casefold() in m["title"].casefold()]
        if q
        else [],
        q=q,
        section="actions" if view == "actions" else "library",
        tasks=tasks,
    )


@router.get("/sessions/{sid}")
def page(request: Request, sid: UUID):
    try:
        user = principal(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return RedirectResponse("/auth/login", 303)
        raise
    with request.app.state.store.connect() as db:
        meeting = detail(db, user["id"], str(sid))
        projects = project_list(db, user["id"])
        membership = db.execute(
            "SELECT project_id FROM project_meetings WHERE session_id=?", (str(sid),)
        ).fetchone()
    return template(
        request,
        "meeting.html",
        user,
        m=meeting,
        projects=projects,
        project_id=membership[0] if membership else None,
    )


def project_memory(db, owner, project_id):
    return memory_for(
        db, owner, project_id, summary_for=summary_for, contains_phrase=contains_phrase
    )


@router.get("/projects")
def projects_page(request: Request):
    try:
        user = principal(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return RedirectResponse("/auth/login", 303)
        raise
    with request.app.state.store.connect() as db:
        projects = project_list(db, user["id"])
    return template(
        request, "projects.html", user, section="projects", projects=projects
    )


@router.get("/memories")
@router.get("/recap")
def recall_page(
    request: Request, q: str = "", day: date | None = None, zone: str = "UTC"
):
    try:
        user = principal(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return RedirectResponse("/auth/login", 303)
        raise
    is_recap = request.url.path == "/recap"
    with request.app.state.store.connect() as db:
        if is_recap:
            recap = day_recap(db, user["id"], day, zone, summary_for, contains_phrase)
            items = recap["items"]
        else:
            if len(q) > 500:
                raise HTTPException(422, "Shorten the search")
            recap = None
            items = facts(db, user["id"], contains_phrase, q)
    return template(
        request,
        "recall.html",
        user,
        section="recap" if is_recap else "memories",
        items=items,
        recap=recap,
        q=q,
    )


@router.get("/projects/{pid}")
def project_page(request: Request, pid: UUID, view: str = ""):
    try:
        user = principal(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return RedirectResponse("/auth/login", 303)
        raise
    with request.app.state.store.connect() as db:
        project = project_memory(db, user["id"], str(pid))
    return template(
        request,
        "project.html",
        user,
        section="projects",
        project=project,
        prep=view == "prep",
    )


class ProjectName(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class ProjectMembership(BaseModel):
    project_id: UUID | None


class DecisionReplacement(BaseModel):
    earlier: str = Field(pattern=r"^[0-9a-f]{64}$")
    later: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/api/v1/projects", status_code=201)
def create_project(request: Request, body: ProjectName, user=Depends(principal)):
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "Enter a project name")
    pid = uid()
    with request.app.state.store.connect(write=True) as db:
        if db.execute(
            "SELECT 1 FROM projects WHERE owner=? AND name=? COLLATE NOCASE",
            (user["id"], name),
        ).fetchone():
            raise HTTPException(409, "A project already has that name")
        db.execute("INSERT INTO projects VALUES(?,?,?)", (pid, user["id"], name))
    return {"id": pid, "name": name}


@router.get("/api/v1/projects/{pid}")
def get_project(request: Request, pid: UUID, user=Depends(principal)):
    with request.app.state.store.connect() as db:
        return project_memory(db, user["id"], str(pid))


@router.delete("/api/v1/projects/{pid}")
def delete_project(request: Request, pid: UUID, user=Depends(principal)):
    with request.app.state.store.connect(write=True) as db:
        project_for(db, user["id"], str(pid))
        db.execute(
            "DELETE FROM projects WHERE id=? AND owner=?", (str(pid), user["id"])
        )
    return {"ok": True}


@router.put("/api/v1/sessions/{sid}/project")
def set_project(
    request: Request, sid: UUID, body: ProjectMembership, user=Depends(principal)
):
    project_id = str(body.project_id) if body.project_id else None
    with request.app.state.store.connect(write=True) as db:
        session_for(db, user["id"], str(sid))
        if project_id:
            project_for(db, user["id"], project_id)
        db.execute(
            "DELETE FROM project_meetings WHERE session_id=? AND project_id IS NOT ?",
            (str(sid), project_id),
        )
        if project_id:
            db.execute(
                "INSERT OR IGNORE INTO project_meetings VALUES(?,?)",
                (project_id, str(sid)),
            )
    return {"project_id": project_id}


@router.put("/api/v1/projects/{pid}/decision-replacement")
def replace_decision(
    request: Request, pid: UUID, body: DecisionReplacement, user=Depends(principal)
):
    with request.app.state.store.connect(write=True) as db:
        project = project_memory(db, user["id"], str(pid))
        decisions = {item["key"]: item for item in project["decisions"]}
        older, newer = decisions.get(body.earlier), decisions.get(body.later)
        if older is None or newer is None:
            raise HTTPException(404, "Decision not found in this project")
        if not (
            older["session_id"] != newer["session_id"]
            and older["meeting_time"] is not None
            and newer["meeting_time"] is not None
            and older["meeting_time"] < newer["meeting_time"]
        ):
            raise HTTPException(422, "Choose a replacement from a newer meeting")
        db.execute(
            """INSERT INTO decision_replacements VALUES(?,?,?,?,?)
            ON CONFLICT(project_id,earlier_key) DO UPDATE SET
            later_session=excluded.later_session,later_key=excluded.later_key""",
            (
                str(pid),
                older["session_id"],
                body.earlier,
                newer["session_id"],
                body.later,
            ),
        )
    return {"ok": True}


@router.delete("/api/v1/projects/{pid}/decision-replacement/{earlier}")
def undo_decision_replacement(
    request: Request, pid: UUID, earlier: str, user=Depends(principal)
):
    with request.app.state.store.connect(write=True) as db:
        project_for(db, user["id"], str(pid))
        db.execute(
            "DELETE FROM decision_replacements WHERE project_id=? AND earlier_key=?",
            (str(pid), earlier),
        )
    return {"ok": True}


@router.get("/api/v1/sessions")
def sessions(request: Request, user=Depends(principal)):
    with request.app.state.store.connect() as db:
        return {"sessions": meeting_list(db, user["id"])}


class MeetingStatusRequest(BaseModel):
    ids: list[UUID] = Field(min_length=1, max_length=100)


@router.post("/api/v1/meeting-states")
def meeting_states(
    body: MeetingStatusRequest, request: Request, user=Depends(principal)
):
    ids = [str(sid) for sid in body.ids]
    placeholders = ",".join("?" for _ in ids)
    with request.app.state.store.connect() as db:
        rows = db.execute(
            f"SELECT id,state FROM sessions WHERE owner=? AND id IN ({placeholders})",
            [user["id"], *ids],
        )
        return {"states": {row["id"]: row["state"] for row in rows}}


@router.get("/api/v1/sessions/{sid}")
def get_session(request: Request, sid: UUID, user=Depends(principal)):
    with request.app.state.store.connect() as db:
        return detail(db, user["id"], str(sid))


@router.get("/api/v1/search")
def find(
    request: Request, q: str, session_id: UUID | None = None, user=Depends(principal)
):
    if not 1 <= len(q) <= 500:
        raise HTTPException(422, "Enter a search of up to 500 characters")
    with request.app.state.store.connect() as db:
        if session_id:
            session_for(db, user["id"], str(session_id))
        return {
            "results": search(
                db, user["id"], q, str(session_id) if session_id else None
            )
        }


class Question(BaseModel):
    question: str = Field(min_length=2, max_length=1200)
    session_id: UUID | None = None
    project_id: UUID | None = None


@router.post("/api/v1/ask")
async def ask(request: Request, body: Question, user=Depends(principal)):
    store = request.app.state.store
    if body.session_id and body.project_id:
        raise HTTPException(422, "Choose a meeting or a project")
    project_id = str(body.project_id) if body.project_id else None
    with store.connect(write=True) as db:
        if body.session_id:
            session_for(db, user["id"], str(body.session_id))
        if project_id:
            project_for(db, user["id"], project_id)
        hour = now() // 3600
        db.execute("DELETE FROM ask_limits WHERE hour<?", (hour,))
        count = db.execute(
            "INSERT INTO ask_limits VALUES(?,?,1) ON CONFLICT(owner,hour) DO UPDATE SET n=n+1 RETURNING n",
            (user["id"], hour),
        ).fetchone()[0]
        if count > 60:
            raise HTTPException(429, "Hourly question limit reached")
    return await answer(
        store,
        request.app.state.provider,
        user["id"],
        body.question,
        str(body.session_id) if body.session_id else None,
        project_id=project_id,
    )


@router.post("/api/v1/sessions/{sid}/retry")
def retry(request: Request, sid: UUID, user=Depends(principal)):
    with request.app.state.store.connect(write=True) as db:
        row = session_for(db, user["id"], str(sid))
        if row["state"] != "failed":
            raise HTTPException(409, "No failed work to retry")
        db.execute(
            "UPDATE jobs SET state='pending',due=0,attempts=0,error=NULL WHERE session_id=? AND state='failed'",
            (str(sid),),
        )
        db.execute(
            "UPDATE sessions SET state='processing',error=NULL WHERE id=?", (str(sid),)
        )
    return {"queued": True}


class Completion(BaseModel):
    completed: bool


@router.put("/api/v1/sessions/{sid}/tasks/{task_id}")
def toggle(
    request: Request, sid: UUID, task_id: str, body: Completion, user=Depends(principal)
):
    with request.app.state.store.connect(write=True) as db:
        row = session_for(db, user["id"], str(sid))
        if task_id not in {a["task_id"] for a in summary_for(db, row)["actions"]}:
            raise HTTPException(404, "Action item unavailable")
        if body.completed:
            db.execute(
                "INSERT OR IGNORE INTO task_checks VALUES(?,?)", (str(sid), task_id)
            )
        else:
            db.execute(
                "DELETE FROM task_checks WHERE session_id=? AND task_id=?",
                (str(sid), task_id),
            )
    return {"completed": body.completed}


@router.delete("/api/v1/sessions/{sid}")
def delete(request: Request, sid: UUID, user=Depends(principal)):
    sid = str(sid)
    store = request.app.state.store
    with store.connect(write=True) as db:
        session_for(db, user["id"], sid)
        for table in ("chunks", "moments"):
            db.execute(
                f"INSERT OR IGNORE INTO garbage SELECT asset FROM {table} WHERE session_id=? AND asset IS NOT NULL",
                (sid,),
            )
        db.execute(
            "INSERT INTO deleted_sessions VALUES(?,?,?)", (sid, user["id"], now())
        )
        db.execute("DELETE FROM sessions WHERE id=?", (sid,))
    store.collect()
    return {"deleted": True}


@router.get("/api/v1/sessions/{sid}/export")
def export(request: Request, sid: UUID, user=Depends(principal)):
    with request.app.state.store.connect() as db:
        m = detail(db, user["id"], str(sid))
    lines = ["# " + m["title"], "", m["started_at"], ""]
    for key, items in m["summary"].items():
        lines.extend(["## " + key.title(), ""])
        for item in items:
            refs = " ".join(
                f"[{clock(r['at_ms'])}]({request.app.state.settings.public_url}/sessions/{sid}#e-{r['id']})"
                for r in item["references"]
            )
            prefix = (
                "[x] " if item.get("completed") else "[ ] " if key == "actions" else ""
            )
            if item.get("user_edited"):
                lines.append("- " + prefix + item["text"] + " (edited task)")
                lines.append(
                    "  Original commitment: " + item["original_text"] + " " + refs
                )
            else:
                lines.append("- " + prefix + item["text"] + " " + refs)
        lines.append("")
    lines += ["## Timeline", ""]
    lines.extend(
        f"- {clock(e['start_ms'])} · {e['speaker']} · {e['text']}"
        for e in m["evidence"]
    )
    return Response(
        "\n".join(lines) + "\n",
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="sudoai-{sid}.md"'},
    )
