import asyncio
import io
import sqlite3
import tempfile
import unittest
import wave
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from sudoai.config import Settings
from sudoai.db import SCHEMA, Store, digest, new_token
from sudoai.main import create_app


def wav(value):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(value.to_bytes(2, "little", signed=True) * 1600)
    return buffer.getvalue()


class FixtureProvider:
    available = True

    def __init__(self, settings):
        self.settings = settings
        self.calls = 0

    async def transcribe(self, data, mime):
        self.calls += 1
        return "Both captured parts."

    async def structured(self, *args):
        return {"decisions": [], "actions": [], "highlights": []}, {}


class RecognitionPlaybackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        cfg = Settings(data=root / "data", media=root / "media", run_worker=False)
        self.provider = FixtureProvider(cfg)
        self.app = create_app(cfg, self.provider)
        self.client = TestClient(self.app, base_url=cfg.public_url)
        self.client.__enter__()
        self.sid = str(uuid4())
        with self.app.state.store.connect(write=True) as db:
            db.execute("INSERT INTO users VALUES('owner','subject','Fixture')")
            db.execute("INSERT INTO users VALUES('other','other-subject','Other')")
            self.headers = {
                "authorization": "Bearer " + new_token(db, "owner", "device")
            }
            self.other = {"authorization": "Bearer " + new_token(db, "other", "device")}
        self.base = "/api/v1/sessions/" + self.sid
        response = self.client.put(
            self.base,
            headers=self.headers,
            json={
                "title": "Fixture",
                "device": "macos",
                "started_at": "2026-11-26T12:00:00Z",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.originals = []
        for seq, value in enumerate([111, 222]):
            data = wav(value)
            self.originals.append(data)
            response = self.client.put(
                self.base
                + f"/tracks/mic/chunks/{seq}?start_ms={seq * 100}&end_ms={(seq + 1) * 100}",
                headers={
                    **self.headers,
                    "content-type": "audio/wav",
                    "X-Content-SHA256": digest(data),
                },
                content=data,
            )
            self.assertEqual(response.status_code, 200)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def finish(self):
        self.assertEqual(
            self.client.post(
                self.base + "/finalize",
                headers=self.headers,
                json={"duration_ms": 200, "tracks": {"mic": 2}},
            ).status_code,
            200,
        )

        async def drain():
            while await self.app.state.worker.step():
                pass

        asyncio.run(drain())

    def test_grouped_evidence_replays_exact_frames_and_finalize_is_idempotent(self):
        self.finish()
        detail = self.client.get(self.base, headers=self.headers).json()
        self.assertEqual(detail["state"], "ready")
        self.assertEqual(len(detail["evidence"]), 1)
        evidence = detail["evidence"][0]
        self.assertTrue(evidence["has_audio_spans"])
        url = self.base + f"/evidence/{evidence['id']}/audio"
        response = self.client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        with wave.open(io.BytesIO(response.content)) as stream:
            pcm = stream.readframes(stream.getnframes())
        self.assertEqual(pcm, b"".join(data[44:] for data in self.originals))
        self.assertIn(
            url, self.client.get("/sessions/" + self.sid, headers=self.headers).text
        )
        for seq, data in enumerate(self.originals):
            self.assertEqual(
                self.client.get(
                    self.base + f"/audio/mic/{seq}", headers=self.headers
                ).content,
                data,
            )
        self.assertEqual(self.client.get(url, headers=self.other).status_code, 404)
        self.finish()
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(
            self.client.get(self.base, headers=self.headers).json()["state"], "ready"
        )

    def test_audio_attachment_keeps_completed_track_evidence_without_retranscription(
        self,
    ):
        self.finish()
        original = self.client.get(self.base, headers=self.headers).json()["evidence"]
        response = self.client.post(
            "/api/v1/import",
            headers=self.headers,
            data={"session_id": self.sid},
            files={"file": ("attachment.wav", wav(333), "audio/wav")},
        )
        self.assertEqual(response.status_code, 200, response.text)

        async def drain():
            while await self.app.state.worker.step():
                pass

        asyncio.run(drain())
        detail = self.client.get(self.base, headers=self.headers).json()
        self.assertEqual(detail["state"], "ready")
        self.assertEqual(
            [e["id"] for e in detail["evidence"] if e["track"] == "mic"],
            [e["id"] for e in original],
        )
        self.assertEqual(
            self.provider.calls, 2
        )  # Original microphone and new attachment only.
        url = self.base + f"/evidence/{original[0]['id']}/audio"
        self.assertEqual(self.client.get(url, headers=self.headers).status_code, 200)

    def test_attachment_restarts_partial_track_and_discards_partial_source_map(self):
        response = self.client.post(
            self.base + "/finalize",
            headers=self.headers,
            json={"duration_ms": 200, "tracks": {"mic": 2}},
        )
        self.assertEqual(response.status_code, 200)
        eid = str(uuid4())
        with self.app.state.store.connect(write=True) as db:
            db.execute(
                "UPDATE jobs SET state='failed' WHERE session_id=? AND kind='speech'",
                (self.sid,),
            )
            db.execute(
                "INSERT INTO evidence VALUES(?,?,'speech','mic',0,100,'Microphone','Partial',0,NULL)",
                (eid, self.sid),
            )
            db.execute("INSERT INTO evidence_audio VALUES(?,0,0,1600)", (eid,))
        response = self.client.post(
            "/api/v1/import",
            headers=self.headers,
            data={"session_id": self.sid},
            files={"file": ("attachment.wav", wav(333), "audio/wav")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.app.state.store.connect() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM evidence WHERE id=?", (eid,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM evidence_audio WHERE evidence_id=?", (eid,)
                ).fetchone()[0],
                0,
            )
            tracks = {
                row[0]
                for row in db.execute(
                    "SELECT track FROM jobs WHERE session_id=? AND kind='speech' AND state='pending'",
                    (self.sid,),
                )
            }
            self.assertEqual(tracks, {"mic", "import"})

    def test_expired_continuation_hides_playback_and_returns_gone(self):
        self.finish()
        evidence = self.client.get(self.base, headers=self.headers).json()["evidence"][
            0
        ]
        with self.app.state.store.connect(write=True) as db:
            db.execute(
                "UPDATE chunks SET asset=NULL WHERE session_id=? AND seq=1", (self.sid,)
            )
        detail = self.client.get(self.base, headers=self.headers).json()
        self.assertFalse(detail["evidence"][0]["has_audio"])
        self.assertEqual(
            self.client.get(
                self.base + f"/evidence/{evidence['id']}/audio", headers=self.headers
            ).status_code,
            410,
        )

    def test_invalid_source_span_cannot_return_unrelated_samples(self):
        self.finish()
        evidence = self.client.get(self.base, headers=self.headers).json()["evidence"][
            0
        ]
        with self.app.state.store.connect(write=True) as db:
            db.execute(
                "UPDATE evidence_audio SET end_frame=999999 WHERE evidence_id=? AND seq=1",
                (evidence["id"],),
            )
        self.assertEqual(
            self.client.get(
                self.base + f"/evidence/{evidence['id']}/audio", headers=self.headers
            ).status_code,
            410,
        )


class RecognitionSchemaTests(unittest.TestCase):
    def test_existing_database_gets_source_map_table_without_changing_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = Settings(data=root / "data", media=root / "media", run_worker=False)
            cfg.data.mkdir()
            old_schema = "\n".join(
                line
                for line in SCHEMA.splitlines()
                if not line.startswith("CREATE TABLE IF NOT EXISTS evidence_audio(")
            )
            db = sqlite3.connect(cfg.data / "library.sqlite3")
            db.executescript(old_schema)
            db.execute("INSERT INTO users VALUES('owner','subject','Fixture')")
            db.execute(
                "INSERT INTO sessions(id,owner,title,started_at,device) VALUES('session','owner','Fixture','date','macos')"
            )
            db.execute(
                "INSERT INTO evidence VALUES('evidence','session','speech','mic',0,100,'Microphone','Original text',0,NULL)"
            )
            before = db.execute("SELECT * FROM evidence").fetchall()
            db.commit()
            db.close()
            store = Store(cfg)
            with store.connect() as db:
                self.assertEqual(
                    [tuple(row) for row in db.execute("SELECT * FROM evidence")], before
                )
                self.assertEqual(
                    db.execute("SELECT count(*) FROM evidence_audio").fetchone()[0], 0
                )
