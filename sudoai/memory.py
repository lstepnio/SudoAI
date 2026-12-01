"""Private project membership and memory derived from retained meeting evidence."""

import hashlib
import json

from fastapi import HTTPException

from .db import canonical


def project_for(db, owner, project_id):
    row = db.execute(
        "SELECT id,name FROM projects WHERE id=? AND owner=?", (project_id, owner)
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Project not found")
    return dict(row)


def project_list(db, owner):
    return [
        dict(row)
        for row in db.execute(
            """SELECT p.id,p.name,count(s.id) AS meeting_count FROM projects p
            LEFT JOIN project_meetings pm ON pm.project_id=p.id
            LEFT JOIN sessions s ON s.id=pm.session_id AND s.owner=p.owner
            WHERE p.owner=? GROUP BY p.id ORDER BY p.name COLLATE NOCASE,p.id""",
            (owner,),
        )
    ]


def memory_for(db, owner, project_id, *, summary_for, contains_phrase):
    project = project_for(db, owner, project_id)
    meetings = db.execute(
        """SELECT s.id,s.title,s.started_at,s.summary,julianday(s.started_at) AS meeting_time
        FROM sessions s JOIN project_meetings pm ON pm.session_id=s.id
        WHERE s.owner=? AND pm.project_id=? ORDER BY meeting_time DESC,s.id""",
        (owner, project_id),
    ).fetchall()
    findings = []
    for meeting in meetings:
        summary = summary_for(db, meeting)
        for kind in ("decisions", "actions"):
            for item in summary[kind]:
                if item["references"]:
                    findings.append((meeting, kind, item))
    ids = list({ref["id"] for _, _, item in findings for ref in item["references"]})
    sources = {
        row["id"]: row
        for row in db.execute(
            """SELECT e.id,e.session_id,e.start_ms,e.text FROM evidence e
            JOIN sessions s ON s.id=e.session_id JOIN project_meetings pm ON pm.session_id=s.id
            JOIN json_each(?) lookup ON lookup.value=e.id
            WHERE pm.project_id=? AND s.owner=?""",
            (json.dumps(ids), project_id, owner),
        )
    }
    decisions, actions = [], []
    for meeting, kind, item in findings:
        refs = item["references"]
        if not all(
            (source := sources.get(ref["id"]))
            and source["session_id"] == ref["session_id"] == meeting["id"]
            and source["start_ms"] == ref["at_ms"]
            and contains_phrase(source["text"], ref["quote"])
            for ref in refs
        ):
            continue
        key = hashlib.sha256(
            canonical(
                [meeting["id"], item["text"], sorted(ref["id"] for ref in refs)]
            ).encode()
        ).hexdigest()
        entry = {
            **item,
            "key": key,
            "session_id": meeting["id"],
            "meeting": meeting["title"],
            "started_at": meeting["started_at"],
            "meeting_time": meeting["meeting_time"],
        }
        (decisions if kind == "decisions" else actions).append(entry)

    by_key = {item["key"]: item for item in decisions}
    for link in db.execute(
        "SELECT * FROM decision_replacements WHERE project_id=?", (project_id,)
    ):
        older = by_key.get(link["earlier_key"])
        newer = by_key.get(link["later_key"])
        if not older or older["session_id"] != link["earlier_session"]:
            continue
        if newer and newer["session_id"] == link["later_session"]:
            older["replaced_by"] = {
                k: newer[k] for k in ("key", "text", "meeting", "references")
            }
        else:
            older["replacement_unavailable"] = True
    return {
        **project,
        "meetings": [
            {k: row[k] for k in ("id", "title", "started_at")} for row in meetings
        ],
        "decisions": decisions,
        "open_actions": [item for item in actions if not item["completed"]],
    }
