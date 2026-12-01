"""Owner-scoped projections of cited conversation facts and daily activity."""

import hashlib
import json
import re
import unicodedata
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

MEMORY_KINDS = ("people", "places", "preferences", "commitments")


# Adapted from MIT-licensed Omi backend/models/product_memory.py, revision
# 01363aa14f50338464e491c6214038ed9eac3d4d. See sudoai/OMI-LICENSE.txt.
def normalized_memory_content_key(content: Optional[str]) -> Optional[str]:
    """Stable casefolded content identity used by authority-safe dedupe."""

    if content is None:
        return None
    normalized = " ".join(unicodedata.normalize("NFKC", content).casefold().split())
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def terms(text):
    return set(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))


def checked_items(db, items, contains_phrase):
    ids = {ref["id"] for item in items for ref in item["references"]}
    sources = {
        row["id"]: row
        for row in db.execute(
            """SELECT id,session_id,start_ms,text FROM evidence
            WHERE id IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(ids)),),
        )
    }
    return [
        item
        for item in items
        if item["references"]
        and all(
            (row := sources.get(ref["id"]))
            and row["session_id"] == ref["session_id"] == item["session_id"]
            and row["start_ms"] == ref["at_ms"]
            and contains_phrase(row["text"], ref["quote"])
            for ref in item["references"]
        )
    ]


def facts(
    db,
    owner,
    contains_phrase,
    query="",
    *,
    session_id=None,
    project_id=None,
    limit=100,
    related=False,
):
    words = terms(query)
    items = []
    for row in db.execute(
        """SELECT s.id,s.title,m.value FROM sessions s
        JOIN json_each(s.summary, '$.memories') m
        WHERE s.owner=? AND (? IS NULL OR s.id=?) AND
        (? IS NULL OR EXISTS(SELECT 1 FROM project_meetings pm
          WHERE pm.session_id=s.id AND pm.project_id=?))
        ORDER BY julianday(s.started_at) DESC,s.id,m.key""",
        (owner, session_id, session_id, project_id, project_id),
    ):
        item = json.loads(row["value"])
        searchable = terms(item["kind"] + " " + item["text"])
        if words and not (words & searchable if related else words <= searchable):
            continue
        items.append({**item, "session_id": row["id"], "meeting": row["title"]})
    result = {}
    for item in checked_items(db, items, contains_phrase):
        key = (item["kind"], normalized_memory_content_key(item["text"]))
        result.setdefault(key, item)
        if len(result) >= limit:
            break
    return list(result.values())


def day_recap(db, owner, day, zone, summary_for, contains_phrase):
    try:
        tz = ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(422, "Choose a valid IANA time zone") from exc
    day = day or datetime.now(tz).date()
    if not date.min < day < date.max:
        raise HTTPException(422, "Choose a valid recap date")
    start = datetime.combine(day, time.min, tzinfo=tz).isoformat()
    until = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).isoformat()
    meetings = []
    items = []
    for row in db.execute(
        """SELECT id,title,started_at,summary FROM sessions WHERE owner=?
        AND julianday(started_at)>=julianday(?) AND julianday(started_at)<julianday(?)
        ORDER BY julianday(started_at),id""",
        (owner, start, until),
    ):
        meetings.append({k: row[k] for k in ("id", "title", "started_at")})
        for kind, entries in summary_for(db, row).items():
            items.extend(
                {
                    **item,
                    "section": kind,
                    "session_id": row["id"],
                    "meeting": row["title"],
                }
                for item in entries
            )
    return {
        "day": day.isoformat(),
        "zone": zone,
        "meetings": meetings,
        "items": checked_items(db, items, contains_phrase),
    }
