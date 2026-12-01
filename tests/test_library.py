import asyncio
import base64
import io
import json
import tempfile
import unittest
import wave
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from sudoai.ai import EMPTY, answer, summarize
from sudoai.auth import COOKIE, csrf, pkce
from sudoai.config import Settings
from sudoai.db import digest, new_token, now
from sudoai.main import create_app

VTT = b"""WEBVTT

00:00:01.000 --> 00:00:04.000
<v Morgan>The launch review is Friday.</v>

00:00:05.000 --> 00:00:09.000
<v Alex>Morgan owns the network checklist.</v>
"""


def wav():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(bytes([0, 16, 0, 240]) * 800)
    return buf.getvalue()


class FixtureProvider:
    def __init__(self, settings):
        self.settings = settings
        self.calls = []

    async def transcribe(self, data, mime):
        self.calls.append("speech")
        return "Morgan owns the network checklist."

    async def structured(self, name, schema, instructions, payload, **options):
        self.calls.append(name)
        if name == "verify_citation_support":
            return {
                "verdicts": [
                    {"id": item["id"], "status": "supported"}
                    for item in payload["claims"]
                ]
            }, {}
        if name == "meeting_summary":
            row = next((x for x in payload if "Morgan owns" in x["text"]), payload[0])
            verified = {
                "text": row["text"],
                "owner": "Morgan",
                "due": "invented",
                "references": [{"id": row["id"], "quote": row["text"]}],
            }
            bogus = {
                "text": "A fabricated finding",
                "owner": None,
                "due": None,
                "references": [{"id": row["id"], "quote": "this is missing"}],
            }
            return {"actions": [verified], "decisions": [bogus], "highlights": []}, {
                "input_tokens": 12,
                "output_tokens": 8,
            }
        row = payload["evidence"][0]
        return {
            "claims": [
                {
                    "text": row["text"],
                    "references": [{"id": row["id"], "quote": row["text"]}],
                }
            ],
        }, {"input_tokens": 10, "output_tokens": 5}


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        root = Path(self.scratch.name)
        self.cfg = Settings(data=root / "data", media=root / "media", run_worker=False)
        self.provider = FixtureProvider(self.cfg)
        app = create_app(self.cfg, self.provider)
        self.client = TestClient(app, base_url="https://sudoai.example.com")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.store = app.state.store
        self.worker = app.state.worker
        with self.store.connect(write=True) as db:
            for user in ("u1", "u2"):
                db.execute(
                    "INSERT INTO users VALUES(?,?,?)", (user, "sub-" + user, user)
                )
            self.token = new_token(db, "u1", "device")
            self.second = {"Authorization": "Bearer " + new_token(db, "u2", "device")}
            self.browser = new_token(db, "u1", "browser")
        self.headers = {"Authorization": "Bearer " + self.token}
        self.sid = str(uuid4())
        self.base = "/api/v1/sessions/" + self.sid
        self.meta = {
            "title": "Network review",
            "device": "macos",
            "started_at": "2026-11-25T12:30:00Z",
        }

    def create(self):
        self.assertEqual(
            self.client.put(
                self.base, json=self.meta, headers=self.headers
            ).status_code,
            200,
        )

    def test_meeting_states_only_returns_requested_owned_meetings(self):
        ours = self.cited_meeting("u1", 24, "Publish the update.")
        theirs = self.cited_meeting("u2", 24, "Review timing.")
        response = self.client.post(
            "/api/v1/meeting-states", json={"ids": [ours, theirs]}, headers=self.headers
        )
        self.assertEqual(response.json(), {"states": {ours: "ready"}})

    def test_brief_picker_is_scoped_and_falls_back_to_an_excerpt(self):
        first = self.cited_meeting(
            "u1", 25, "Keep the brass finish.", "Mira will bring samples."
        )
        second = self.cited_meeting("u1", 24, "A transcript without a brief.")
        theirs = self.cited_meeting("u2", 26, "Private outcome.")
        with self.store.connect(write=True) as db:
            db.execute("UPDATE sessions SET summary=NULL WHERE id=?", (second,))
        self.client.cookies.set(COOKIE, self.browser)
        home = self.client.get("/")
        self.assertEqual(home.context["brief"]["id"], first)
        self.assertIn("Keep the brass finish.", home.text)
        self.assertIn("Mira will bring samples.", home.text)
        self.assertNotIn("Private outcome.", home.text)
        self.assertIn("Source at", home.text)
        titles = self.client.get("/", params={"q": "review 25"}).context[
            "title_matches"
        ]
        self.assertEqual([m["id"] for m in titles], [first])
        fallback = self.client.get("/", params={"meeting": second})
        self.assertIn("From the recording", fallback.text)
        self.assertIn("A transcript without a brief.", fallback.text)
        self.assertEqual(
            self.client.get("/", params={"meeting": theirs}).status_code, 404
        )

    def test_bookmark_frame_can_arrive_first_and_keeps_its_retention(self):
        self.create()
        marker, frame = str(uuid4()), str(uuid4())
        image = base64.b64encode(bytes.fromhex("ffd8ff00ffd9")).decode()
        payload = {
            "at_ms": 2300,
            "bookmarked": True,
            "text": "Paper sample",
            "image_base64": image,
            "bookmark_id": marker,
        }

        def put(mid, body):
            return self.client.put(
                f"{self.base}/moments/{mid}", json=body, headers=self.headers
            )

        self.assertEqual(put(frame, payload).status_code, 200)
        self.assertEqual(
            put(
                marker, {"at_ms": 2000, "bookmarked": True, "text": "Choose brass"}
            ).status_code,
            200,
        )
        self.assertEqual(put(frame, payload).status_code, 200)
        self.assertEqual(
            put(frame, dict(payload, bookmark_id=str(uuid4()))).status_code, 409
        )
        self.client.cookies.set(COOKIE, self.browser)
        page = self.client.get(f"/sessions/{self.sid}")
        self.assertEqual(page.text.count('class="bookmark-row"'), 1)
        self.assertIn("See accompanying screen moment", page.text)
        screen_section = page.text.split('id="moments"')[1].split("</section>")[0]
        self.assertIn("Paper sample", screen_section)
        self.assertNotIn("Choose brass", screen_section)
        self.assertEqual(len(page.context["m"]["bookmark_frames"]), 1)
        with self.store.connect() as db:
            bookmarked, asset = db.execute(
                "SELECT bookmarked,asset FROM moments WHERE session_id=? AND id=?",
                (self.sid, frame),
            ).fetchone()
        self.assertTrue(bookmarked and asset)

    def test_saved_fact_recall_is_cited_scoped_and_removed_with_source(self):
        sid = self.cited_meeting("u1", 24, "Mira likes working with paper maps.")
        with self.store.connect(write=True) as db:
            raw = db.execute(
                "SELECT summary FROM sessions WHERE id=?", (sid,)
            ).fetchone()
            summary = json.loads(raw[0])
            source = summary["decisions"][0]["references"]
            summary["memories"] = [
                {
                    "kind": "preferences",
                    "text": "Mira prefers analog navigation.",
                    "references": source,
                }
            ]
            db.execute(
                "UPDATE sessions SET summary=?,started_at='2026-11-24T09:30:00Z' WHERE id=?",
                (json.dumps(summary), sid),
            )
        self.client.cookies.set(COOKIE, self.browser)
        memories = self.client.get("/memories?q=analog")
        self.assertIn("Mira prefers analog navigation.", memories.text)
        self.assertIn(f"/sessions/{sid}#e-", memories.text)
        recap = self.client.get("/recap?day=2026-11-24&zone=America/Denver")
        self.assertIn("Mira prefers analog navigation.", recap.text)
        self.assertNotIn(
            "Mira prefers analog navigation.",
            self.client.get("/recap?day=2026-11-24&zone=Pacific/Honolulu").text,
        )
        self.assertEqual(self.client.get("/recap?zone=Unknown/Zone").status_code, 422)
        question = {"question": "What analog navigation does Mira prefer?"}
        result = self.client.post(
            "/api/v1/ask", json=question, headers=self.headers
        ).json()
        self.assertEqual(result["references"][0]["session_id"], sid)
        self.assertEqual(
            self.client.post("/api/v1/ask", json=question, headers=self.second).json(),
            {"answer": EMPTY, "references": []},
        )
        project = self.client.post(
            "/api/v1/projects", json={"name": "Empty"}, headers=self.headers
        ).json()
        self.assertEqual(
            self.client.post(
                "/api/v1/ask",
                json={**question, "project_id": project["id"]},
                headers=self.headers,
            ).json(),
            {"answer": EMPTY, "references": []},
        )
        with self.store.connect(write=True) as db:
            db.execute("DELETE FROM evidence WHERE session_id=?", (sid,))
        self.assertNotIn(
            "Mira prefers analog navigation.", self.client.get("/memories").text
        )
        self.assertNotIn(
            "Mira prefers analog navigation.",
            self.client.get("/recap?day=2026-11-24&zone=America/Denver").text,
        )

    def test_automatic_memory_extraction_checks_claim_support(self):
        row = {
            "id": "source",
            "session_id": "meeting",
            "kind": "screen",
            "track": None,
            "start_ms": 0,
            "end_ms": 0,
            "speaker": "Screen",
            "text": "Mira prefers paper maps.",
        }
        original = self.provider.structured

        async def structured(name, schema, instructions, payload, **options):
            if name == "meeting_summary":
                refs = [{"id": "source", "quote": row["text"]}]
                return {
                    "decisions": [],
                    "actions": [],
                    "highlights": [],
                    "memories": [
                        {
                            "kind": "preferences",
                            "text": "Mira likes paper maps.",
                            "references": refs,
                        },
                        {
                            "kind": "preferences",
                            "text": "Mira hates paper maps.",
                            "references": refs,
                        },
                    ],
                }, {}
            if name == "verify_citation_support":
                return {
                    "verdicts": [
                        {"id": 0, "status": "supported"},
                        {"id": 1, "status": "contradicted"},
                    ]
                }, {"input_tokens": 6}
            return await original(name, schema, instructions, payload, **options)

        self.provider.structured = structured
        summary, usage = asyncio.run(summarize(self.provider, [row]))
        self.assertEqual(
            [m["text"] for m in summary["memories"]], ["Mira likes paper maps."]
        )
        self.assertEqual(usage["input_tokens"], 6)

    def cited_meeting(self, owner, day, decision, action=None):
        sid = str(uuid4())
        summary = {"decisions": [], "actions": [], "highlights": []}
        with self.store.connect(write=True) as db:
            db.execute(
                """INSERT INTO sessions(id,owner,title,started_at,device,state)
                VALUES(?,?,?,?,?,'ready')""",
                (
                    sid,
                    owner,
                    f"Synthetic review {day}",
                    f"2026-11-{day:02}T10:00:00Z",
                    "macos",
                ),
            )
            for category, text in (("decisions", decision), ("actions", action)):
                if text:
                    eid = str(uuid4())
                    db.execute(
                        "INSERT INTO evidence VALUES(?,?,'screen',NULL,100,100,'Screen',?,NULL,NULL)",
                        (eid, sid, text),
                    )
                    summary[category].append(
                        {
                            "text": text,
                            "owner": None,
                            "due": None,
                            "references": [
                                {
                                    "id": eid,
                                    "quote": text,
                                    "session_id": sid,
                                    "at_ms": 100,
                                }
                            ],
                        }
                    )
            db.execute(
                "UPDATE sessions SET summary=? WHERE id=?", (json.dumps(summary), sid)
            )
        return sid

    def test_project_prep_respects_decision_replacements_and_commitment_status(self):
        earlier = self.cited_meeting(
            "u1", 24, "Use the blue uplink.", "Mira will verify the alarm."
        )
        later = self.cited_meeting("u1", 25, "Use the green uplink.")
        path = "/api/v1/projects"
        project = self.client.post(
            path, json={"name": "Change review"}, headers=self.headers
        )
        self.assertEqual(project.status_code, 201)
        pid = project.json()["id"]
        path += "/" + pid
        for sid in (earlier, later):
            self.assertEqual(
                self.client.put(
                    f"/api/v1/sessions/{sid}/project",
                    json={"project_id": pid},
                    headers=self.headers,
                ).status_code,
                200,
            )
        project = self.client.get(path, headers=self.headers).json()
        latest, prior = project["decisions"]
        self.assertEqual(
            [item["session_id"] for item in (latest, prior)], [later, earlier]
        )
        self.assertEqual(prior["references"][0]["quote"], prior["text"])
        action = project["open_actions"][0]
        self.assertEqual(
            self.client.put(
                f"/api/v1/sessions/{earlier}/tasks/{action['task_id']}",
                json={"completed": True},
                headers=self.headers,
            ).status_code,
            200,
        )
        route = path + "/decision-replacement"
        invalid = self.client.put(
            route,
            json={"earlier": latest["key"], "later": prior["key"]},
            headers=self.headers,
        )
        self.assertEqual(invalid.status_code, 422)
        updated = self.client.put(
            route,
            json={"earlier": prior["key"], "later": latest["key"]},
            headers=self.headers,
        )
        self.assertEqual(updated.status_code, 200)
        project = self.client.get(path, headers=self.headers).json()
        self.assertEqual(project["decisions"][1]["replaced_by"]["key"], latest["key"])
        self.assertEqual(project["open_actions"], [])
        self.client.cookies.set(COOKIE, self.browser)
        history = self.client.get(f"/projects/{pid}")
        self.assertEqual(history.status_code, 200)
        self.assertIn("Replaced by Use the green uplink.", history.text)
        prep = self.client.get(f"/projects/{pid}?view=prep")
        self.assertIn("Use the green uplink.", prep.text)
        self.assertNotIn("Use the blue uplink.", prep.text)
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE evidence SET text='Different content.' WHERE session_id=?",
                (later,),
            )
        project = self.client.get(path, headers=self.headers).json()
        self.assertTrue(project["decisions"][0]["replacement_unavailable"])
        prep = self.client.get(f"/projects/{pid}?view=prep")
        self.assertNotIn("Use the blue uplink.", prep.text)
        self.assertEqual(
            self.client.delete(
                route + "/" + prior["key"], headers=self.headers
            ).status_code,
            200,
        )
        self.assertIn(
            "Use the blue uplink.", self.client.get(f"/projects/{pid}?view=prep").text
        )
        self.assertEqual(
            self.client.delete(path, headers=self.headers).status_code, 200
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/sessions/{earlier}", headers=self.headers
            ).status_code,
            200,
        )

    def test_project_ask_scopes_retrieval_and_rechecks_membership(self):
        member = self.cited_meeting("u1", 24, "The network launch stays on Monday.")
        follow_up = self.cited_meeting(
            "u1", 27, "Mira owns the network launch checklist."
        )
        nonmember = self.cited_meeting("u1", 25, "The network launch moves to Friday.")
        foreign = self.cited_meeting("u2", 26, "The network launch moves to Saturday.")
        pid = self.client.post(
            "/api/v1/projects", json={"name": "Network"}, headers=self.headers
        ).json()["id"]
        self.assertEqual(
            self.client.get(f"/api/v1/projects/{pid}", headers=self.second).status_code,
            404,
        )
        for sid, headers in ((foreign, self.headers), (foreign, self.second)):
            self.assertEqual(
                self.client.put(
                    f"/api/v1/sessions/{sid}/project",
                    json={"project_id": pid},
                    headers=headers,
                ).status_code,
                404,
            )
        question = {
            "question": "What changed about the network launch?",
            "project_id": pid,
        }
        self.assertEqual(
            self.client.post(
                "/api/v1/ask", json=question, headers=self.second
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/ask",
                json={**question, "session_id": member},
                headers=self.headers,
            ).status_code,
            422,
        )
        self.assertEqual(
            self.client.post("/api/v1/ask", json=question, headers=self.headers).json(),
            {"answer": EMPTY, "references": []},
        )
        self.assertEqual(self.provider.calls, [])
        for sid in (member, follow_up):
            self.assertEqual(
                self.client.put(
                    f"/api/v1/sessions/{sid}/project",
                    json={"project_id": pid},
                    headers=self.headers,
                ).status_code,
                200,
            )
        original = self.provider.structured

        async def respond(name, schema, instructions, payload, **options):
            rows = (
                payload["evidence"] if name == "recall_answer" else payload["sources"]
            )
            self.assertEqual({row["session_id"] for row in rows}, {member, follow_up})
            if name == "recall_answer":
                return {
                    "claims": [
                        {
                            "text": row["text"],
                            "references": [{"id": row["id"], "quote": row["text"]}],
                        }
                        for row in rows
                    ]
                }, {}
            return await original(name, schema, instructions, payload, **options)

        self.provider.structured = respond
        result = self.client.post(
            "/api/v1/ask", json=question, headers=self.headers
        ).json()
        self.assertIn("Monday", result["answer"])
        self.assertIn("Mira", result["answer"])
        self.assertEqual(
            {ref["session_id"] for ref in result["references"]}, {member, follow_up}
        )

        async def move_during_ask(name, schema, instructions, payload, **options):
            if name == "verify_citation_support":
                with self.store.connect(write=True) as db:
                    db.execute(
                        "DELETE FROM project_meetings WHERE session_id=?", (member,)
                    )
            return await respond(name, schema, instructions, payload, **options)

        self.provider.structured = move_during_ask
        self.assertEqual(
            self.client.post("/api/v1/ask", json=question, headers=self.headers).json(),
            {"answer": EMPTY, "references": []},
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/sessions/{nonmember}", headers=self.headers
            ).status_code,
            200,
        )

    def upload(self, seq=0, track="mic"):
        data = wav()
        return self.client.put(
            self.base + f"/tracks/{track}/chunks/{seq}?start_ms=0&end_ms=100",
            content=data,
            headers={
                **self.headers,
                "content-type": "audio/wav",
                "x-content-sha256": digest(data),
            },
        )

    def run_jobs(self):
        async def drain():
            while await self.worker.step():
                pass

        asyncio.run(drain())

    def test_answer_rejects_quotes_outside_supplied_excerpt_and_word_fragments(self):
        self.create()
        text = "The checklist belongs to Morgan. "
        text += " " * (3493 - len(text)) + "approvedLater. The hidden note is Friday."
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO evidence VALUES(?,?,'speech','mic',0,100,'Microphone',?,0,NULL)",
                ("fixture", self.sid, text),
            )

        for quote in ("Friday", "approve", "Morgan"):
            with self.subTest(quote=quote):

                async def respond(
                    name, schema, instructions, payload, quote=quote, **options
                ):
                    self.assertEqual(options, {"reasoning_effort": "low"})
                    if name == "verify_citation_support":
                        self.assertEqual(quote, "Morgan")
                        return {"verdicts": [{"id": 0, "status": "supported"}]}, {}
                    self.assertNotIn("Friday", payload["evidence"][0]["text"])
                    self.assertNotIn("approve", payload["evidence"][0]["text"])
                    return {
                        "claims": [
                            {
                                "text": quote,
                                "references": [{"id": "fixture", "quote": quote}],
                            }
                        ],
                    }, {}

                self.provider.structured = respond
                result = asyncio.run(
                    answer(self.store, self.provider, "u1", "checklist", self.sid)
                )
                self.assertEqual(
                    result["answer"], "Morgan" if quote == "Morgan" else EMPTY
                )
                self.assertEqual(len(result["references"]), int(quote == "Morgan"))

    def test_answer_abstains_when_evidence_changes_during_generation(self):
        self.create()
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO evidence VALUES(?,?,'speech','mic',0,100,'Microphone',?,0,NULL)",
                ("fixture", self.sid, "Morgan owns the checklist."),
            )

        async def respond(name, schema, instructions, payload, **options):
            if name == "recall_answer":
                return {
                    "claims": [
                        {
                            "text": "Morgan owns the checklist.",
                            "references": [
                                {"id": "fixture", "quote": "Morgan owns the checklist."}
                            ],
                        }
                    ]
                }, {}
            self.assertEqual(name, "verify_citation_support")
            with self.store.connect(write=True) as db:
                db.execute(
                    "UPDATE evidence SET text=? WHERE id=?",
                    ("Alex owns the checklist.", "fixture"),
                )
            return {"verdicts": [{"id": 0, "status": "supported"}]}, {}

        self.provider.structured = respond
        self.assertEqual(
            asyncio.run(answer(self.store, self.provider, "u1", "checklist", self.sid)),
            {"answer": EMPTY, "references": []},
        )

    def test_capture_replay_recover_and_evidence(self):
        self.create()
        self.create()
        for _ in range(2):
            self.assertEqual(self.upload().status_code, 200)
        self.assertEqual(
            self.client.post(
                self.base + "/finalize",
                headers=self.headers,
                json={"duration_ms": 101, "tracks": {"mic": 2}},
            ).status_code,
            409,
        )
        manifest = {"duration_ms": 100, "tracks": {"mic": 1}}
        for _ in range(2):
            self.assertEqual(
                self.client.post(
                    self.base + "/finalize", headers=self.headers, json=manifest
                ).status_code,
                200,
            )
        self.assertEqual(self.worker.claim()["kind"], "speech")
        self.worker.recover()
        self.run_jobs()
        m = self.client.get(self.base, headers=self.headers).json()
        self.assertEqual(m["state"], "ready")
        action = m["summary"]["actions"][0]
        self.assertEqual(action["owner"], "Morgan")
        self.assertIsNone(action["due"])
        self.assertFalse(m["summary"]["decisions"])
        self.assertEqual(action["references"][0]["id"], m["evidence"][0]["id"])
        self.assertEqual(self.provider.calls.count("speech"), 1)
        self.assertEqual(
            self.client.put(
                self.base + "/tasks/" + action["task_id"],
                headers=self.headers,
                json={"completed": True},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(self.base + "/audio/mic/0", headers=self.headers).content,
            wav(),
        )
        self.assertIn(
            "Morgan", self.client.get(self.base + "/export", headers=self.headers).text
        )
        self.assertEqual(
            self.client.get("/sessions/" + self.sid, headers=self.headers).status_code,
            200,
        )

    def test_retry_after_delete_and_tenant_isolation(self):
        self.create()
        self.upload()
        for suffix in ("", "/audio/mic/0", "/export"):
            self.assertEqual(
                self.client.get(self.base + suffix, headers=self.second).status_code,
                404,
            )
        self.assertEqual(
            self.client.delete(self.base, headers=self.second).status_code, 404
        )
        self.assertEqual(
            self.client.put(self.base, headers=self.second, json=self.meta).status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(self.base, headers=self.headers).status_code, 200
        )
        self.assertEqual(
            self.client.put(
                self.base, headers=self.headers, json=self.meta
            ).status_code,
            410,
        )
        self.assertEqual(list(self.cfg.media.iterdir()), [])

    def test_transcript_import_search_and_ask(self):
        def send():
            return self.client.post(
                "/api/v1/import",
                headers=self.headers,
                files={"file": ("teams.vtt", VTT, "text/vtt")},
            )

        sid = send().json()["id"]
        self.assertEqual(send().json(), {"id": sid, "duplicate": True})
        self.provider.available = False
        self.assertFalse(asyncio.run(self.worker.step()))
        with self.store.connect() as db:
            row = db.execute(
                "SELECT state,attempts FROM jobs WHERE session_id=?", (sid,)
            ).fetchone()
            self.assertEqual(tuple(row), ("pending", 0))
        self.provider.available = True
        self.run_jobs()
        self.assertEqual(self.provider.calls.count("speech"), 0)
        self.assertEqual(
            len(
                self.client.get(
                    "/api/v1/search?q=checklist", headers=self.headers
                ).json()["results"]
            ),
            1,
        )
        self.assertFalse(
            self.client.get("/api/v1/search?q=checklist", headers=self.second).json()[
                "results"
            ]
        )
        question = {"question": "Who owns the network checklist?"}
        self.assertTrue(
            self.client.post("/api/v1/ask", headers=self.headers, json=question).json()[
                "references"
            ]
        )
        self.assertEqual(
            self.client.post("/api/v1/ask", headers=self.second, json=question).json()[
                "answer"
            ],
            EMPTY,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/ask", headers=self.second, json={**question, "session_id": sid}
            ).status_code,
            404,
        )
        other = self.client.post(
            "/api/v1/import",
            headers=self.second,
            data={"session_id": sid},
            files={"file": ("x.vtt", VTT, "text/vtt")},
        )
        self.assertEqual(other.status_code, 404)
        self.assertTrue(
            self.client.delete(
                "/api/v1/sessions/" + sid, headers=self.headers
            ).is_success
        )
        self.assertEqual(
            self.client.get("/api/v1/search?q=checklist", headers=self.headers).json()[
                "results"
            ],
            [],
        )

    def test_expiry_bookmark_and_fts(self):
        import base64

        self.create()
        self.upload()
        mids = [str(uuid4()), str(uuid4())]
        for i, mid in enumerate(mids):
            body = {
                "at_ms": 20,
                "text": "slide quartz",
                "bookmarked": bool(i),
                "image_base64": base64.b64encode(
                    b"\xff\xd8\xff\xe0test\xff\xd9"
                ).decode(),
            }
            for _ in range(2):
                self.assertEqual(
                    self.client.put(
                        self.base + "/moments/" + mid, json=body, headers=self.headers
                    ).status_code,
                    200,
                )
        self.assertEqual(
            self.client.post(
                self.base + "/finalize",
                headers=self.headers,
                json={"duration_ms": 200, "tracks": {"mic": 1}},
            ).status_code,
            200,
        )
        self.run_jobs()
        self.store.collect(now() + 8 * 86400)
        # The sweeper also intentionally expired the device credentials in the simulated future.
        with self.store.connect(write=True) as db:
            self.headers = {"Authorization": "Bearer " + new_token(db, "u1", "device")}
        self.assertEqual(
            self.client.get(
                self.base + "/audio/mic/0", headers=self.headers
            ).status_code,
            410,
        )
        self.assertEqual(
            self.client.get(
                self.base + "/images/" + mids[0], headers=self.headers
            ).status_code,
            410,
        )
        self.assertEqual(
            self.client.get(
                self.base + "/images/" + mids[1], headers=self.headers
            ).status_code,
            200,
        )
        self.assertEqual(
            len(
                self.client.get("/api/v1/search?q=quartz", headers=self.headers).json()[
                    "results"
                ]
            ),
            2,
        )

    def test_browser_csrf_and_one_time_native_exchange(self):
        self.client.cookies.set(COOKIE, self.browser)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.put(self.base, json=self.meta).status_code, 403)
        self.assertEqual(
            self.client.put(
                self.base, headers={"X-SudoAI-CSRF": csrf(self.browser)}, json=self.meta
            ).status_code,
            200,
        )
        verifier = "X" * 50
        code = "one-time-test-code"
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO exchanges VALUES(?,?,?,?)",
                (digest(code.encode()), "u1", pkce(verifier), now() + 60),
            )
        endpoint = "/api/v1/auth/exchange"
        self.assertEqual(
            self.client.post(
                endpoint, json={"verifier": "Y" * 50, "code": code}
            ).status_code,
            403,
        )
        body = {"verifier": verifier, "code": code}
        issued = self.client.post(endpoint, json=body).json()["access_token"]
        self.assertEqual(self.client.post(endpoint, json=body).status_code, 403)
        headers = {"Authorization": "Bearer " + issued}
        self.assertTrue(
            self.client.post("/api/v1/auth/revoke", headers=headers).is_success
        )
        self.assertEqual(
            self.client.get("/api/v1/me", headers=headers).status_code, 401
        )

    def test_real_audio_import(self):
        result = self.client.post(
            "/api/v1/import",
            headers=self.headers,
            files={"file": ("fixture.wav", wav(), "audio/wav")},
        )
        self.assertEqual(result.status_code, 200, result.text)
        self.run_jobs()
        m = self.client.get(
            "/api/v1/sessions/" + result.json()["id"], headers=self.headers
        ).json()
        self.assertEqual((m["duration_ms"], m["state"]), (100, "ready"))
