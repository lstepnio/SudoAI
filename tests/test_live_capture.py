"""Synthetic PCM and deterministic provider fixtures. No hosted calls or devices."""

import asyncio
import io
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from sudoai.config import Settings
from sudoai.db import digest, new_token
from sudoai.main import create_app
from sudoai.speakers import reconcile_speaker_text


def wav(seconds=3):
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(1000)
        audio.writeframes(b"\x00\x10" * (seconds * 1000))
    return out.getvalue()


class Fixture:
    def __init__(self):
        self.settings = SimpleNamespace(speech_model="synthetic-fixture")
        self.calls = []
        self.hook = None
        self.fail = False
        self.fail_speakers = False
        self.plain_text = "Synthetic words."
        self.turn_text = ("Synthetic", "words.")

    async def transcribe(self, data, mime):
        self.calls.append("plain")
        if self.hook:
            self.hook()
        if self.fail:
            raise RuntimeError("fixture only")
        return self.plain_text

    async def post(self, path, **kwargs):
        self.calls.append(kwargs)
        if self.fail_speakers:
            raise RuntimeError("fixture diarization unavailable")
        name = kwargs["data"].get("known_speaker_names[]", ["A"])[0]
        return {
            "text": "Synthetic words.",
            "segments": [
                {"speaker": name, "start": 0, "end": 1, "text": self.turn_text[0]},
                {"speaker": "B", "start": 1, "end": 3, "text": self.turn_text[1]},
            ],
        }


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.provider = Fixture()
        app = create_app(
            Settings(data=root / "data", media=root / "raw", run_worker=False),
            self.provider,
        )
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.store = app.state.store
        self.worker = app.state.worker
        with self.store.connect(write=True) as db:
            db.execute("INSERT INTO users VALUES('u1','subject1','One')")
            db.execute("INSERT INTO users VALUES('u2','subject2','Two')")
            self.headers = {"Authorization": "Bearer " + new_token(db, "u1", "device")}
            self.other = {"Authorization": "Bearer " + new_token(db, "u2", "device")}
        self.sid = str(uuid4())
        self.base = "/api/v1/sessions/" + self.sid
        self.client.put(
            self.base,
            json={
                "title": "Synthetic",
                "device": "macos",
                "started_at": "2026-11-30T12:00:00Z",
            },
            headers=self.headers,
        ).raise_for_status()
        data = wav()
        self.client.put(
            self.base + "/tracks/mic/chunks/0?start_ms=0&end_ms=3000",
            content=data,
            headers={
                **self.headers,
                "Content-Type": "audio/wav",
                "X-Content-SHA256": digest(data),
            },
        ).raise_for_status()

    def policy(self, **extra):
        return self.client.put(
            self.base + "/live",
            json={"enabled": True, "consent": True, "held": False, **extra},
            headers=self.headers,
        )

    def preview(self, headers=None):
        return self.client.post(
            self.base + "/live/mic/0", headers=headers or self.headers
        )

    def enroll(self, **extra):
        return self.client.post(
            "/api/v1/voice-profiles",
            json={
                "name": "Morgan",
                "session_id": self.sid,
                "track": "mic",
                "seq": 0,
                "start_ms": 0,
                "end_ms": 3000,
                "consent": True,
                **extra,
            },
            headers=self.headers,
        )

    def test_default_and_hold_prevent_provider(self):
        self.assertEqual(self.preview().status_code, 409)
        self.assertEqual(self.policy(held=True).status_code, 422)
        self.assertEqual(self.policy(consent=False).status_code, 422)
        self.assertEqual(self.provider.calls, [])

    def test_incremental_idempotent_and_separate_from_final_evidence(self):
        self.policy().raise_for_status()
        self.assertEqual(self.preview().json()["text"], "Synthetic words.")
        self.assertEqual(self.preview().status_code, 200)
        self.assertEqual(len(self.provider.calls), 1)
        rows = self.client.get(self.base + "/live", headers=self.headers).json()[
            "segments"
        ]
        self.assertEqual(rows[0]["speaker"]["identity_status"], "unknown")
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM evidence").fetchone()[0], 0
            )

    def test_finalize_and_final_speech_survive_failed_draft(self):
        self.policy()
        self.provider.fail = True
        self.assertEqual(self.preview().status_code, 502)
        self.provider.fail = False
        manifest = {"duration_ms": 3000, "tracks": {"mic": 1}}
        self.client.post(
            self.base + "/finalize", json=manifest, headers=self.headers
        ).raise_for_status()
        self.client.post(
            self.base + "/finalize", json=manifest, headers=self.headers
        ).raise_for_status()
        asyncio.run(self.worker.step())
        with self.store.connect() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM evidence WHERE kind='speech'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM jobs WHERE kind='speech'").fetchone()[
                    0
                ],
                1,
            )
        self.assertEqual(self.preview().status_code, 409)

    def test_account_isolation(self):
        self.policy()
        self.assertEqual(self.preview(self.other).status_code, 404)
        self.assertEqual(
            self.client.get(self.base + "/live", headers=self.other).status_code, 404
        )
        self.assertEqual(self.provider.calls, [])

    def test_hold_changed_during_call_discards_result(self):
        self.policy()

        def revoke():
            with self.store.connect(write=True) as db:
                db.execute(
                    "UPDATE live_capture SET enabled=0,held=1,revision=revision+1 WHERE session_id=?",
                    (self.sid,),
                )

        self.provider.hook = revoke
        self.assertEqual(self.preview().status_code, 409)
        self.assertEqual(
            self.client.get(self.base + "/live", headers=self.headers).json()[
                "segments"
            ],
            [],
        )
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM live_transcript").fetchone()[0], 0
            )

    def test_provider_failure_retry(self):
        self.policy()
        self.provider.fail = True
        self.assertEqual(self.preview().status_code, 502)
        self.provider.fail = False
        self.assertEqual(self.preview().status_code, 200)

    def test_diarization_is_actual_segments_and_chunk_scoped(self):
        self.policy(diarize=True)
        result = self.preview().json()
        self.assertEqual([r["label"] for r in result["segments"]], ["A", "B"])
        self.assertTrue(all(r["speaker_scope"] == "chunk" for r in result["segments"]))
        self.assertEqual(
            self.provider.calls[0]["data"]["response_format"], "diarized_json"
        )

    def test_profile_consent_validation_and_revocation(self):
        self.assertEqual(self.enroll(consent=False).status_code, 422)
        self.assertEqual(self.enroll(end_ms=1000).status_code, 422)
        pid = self.enroll().json()["id"]
        self.policy(diarize=True, profiles=[pid]).raise_for_status()
        result = self.preview().json()
        self.assertEqual(result["segments"][0]["identity_status"], "unverified_match")
        self.assertEqual(
            self.provider.calls[0]["data"]["known_speaker_names[]"], ["Morgan"]
        )
        self.client.delete(
            "/api/v1/voice-profiles/" + pid, headers=self.headers
        ).raise_for_status()
        self.assertEqual(self.policy(diarize=True, profiles=[pid]).status_code, 409)

    def test_diarized_draft_repairs_transcript_words_without_moving_speaker_cut(self):
        self.provider.turn_text = (
            "The Kobold lantern demo runs on Thursday. I will send the copper check list off to lunch.",
            "The violet beacon is ready for Monday. I will bring the silver note book to the demo.",
        )
        expected = [
            "The cobalt lantern demo runs on Thursday. I will send the copper checklist after lunch.",
            "The violet beacon is ready for Monday. I will bring the silver notebook to the demo.",
        ]
        self.provider.plain_text = " ".join(expected)
        self.policy(diarize=True).raise_for_status()
        result = self.preview().json()
        self.assertEqual(result["text"], self.provider.plain_text)
        self.assertEqual([turn["text"] for turn in result["segments"]], expected)
        self.assertEqual([turn["label"] for turn in result["segments"]], ["A", "B"])
        self.assertTrue(
            all(t["text_source"] == "speech_transcription" for t in result["segments"])
        )
        self.assertEqual(self.preview().json(), result)
        self.assertEqual(len(self.provider.calls), 2)
        with self.store.connect() as db:
            self.assertEqual(
                {
                    r[0]
                    for r in db.execute(
                        "SELECT model FROM usage WHERE operation='live_transcribe'"
                    )
                },
                {"synthetic-fixture", "gpt-4o-transcribe-diarize"},
            )

    def test_ambiguous_shared_boundary_preserves_original_speaker_turns(self):
        self.provider.turn_text = ("Yes now yes now", "yes now yes now.")
        self.provider.plain_text = "Yes now, yes now, yes now, yes now."
        self.policy(diarize=True).raise_for_status()
        result = self.preview().json()
        self.assertEqual(result["text"], self.provider.plain_text)
        self.assertEqual(
            [t["text"] for t in result["segments"]], list(self.provider.turn_text)
        )
        self.assertTrue(
            all(t["text_source"] == "diarization" for t in result["segments"])
        )

    def test_compound_split_merges_only_uncertain_break_within_same_speaker(self):
        shared = {
            "source": "provider_diarization",
            "identity_status": "unknown",
            "speaker_scope": "chunk",
            "text_source": "diarization",
        }
        turns = [
            {**shared, "label": label, "start_ms": start, "end_ms": end, "text": text}
            for label, start, end, text in (
                ("A", 0, 1900, "Morgan owns the Network check list."),
                ("A", 2200, 4300, "The Network review is Friday at ten."),
                ("B", 5050, 6800, "Riley will bring the green folder."),
                ("B", 7200, 8800, "The team approved the new schedule."),
            )
        ]
        expected = [
            "Morgan owns the network checklist. The network review is Friday at 10.",
            "Riley will bring the green folder.",
            "The team approved the new schedule.",
        ]
        text = " ".join(expected)
        result = reconcile_speaker_text(text, turns)
        self.assertEqual([turn["text"] for turn in result], expected)
        self.assertEqual([turn["label"] for turn in result], ["A", "B", "B"])
        self.assertEqual(
            [(turn["start_ms"], turn["end_ms"]) for turn in result],
            [(0, 4300), (5050, 6800), (7200, 8800)],
        )
        self.assertTrue(
            all(turn["text_source"] == "speech_transcription" for turn in result)
        )
        turns[1] = {**turns[1], "label": "C"}
        self.assertIs(reconcile_speaker_text(text, turns), turns)

    def test_diarization_outage_preserves_plain_transcript(self):
        self.provider.fail_speakers = True
        self.policy(diarize=True).raise_for_status()
        result = self.preview().json()
        self.assertEqual(result["text"], "Synthetic words.")
        self.assertEqual(result["segments"], [])

    def test_same_spoken_number_can_anchor_a_speaker_boundary(self):
        self.provider.turn_text = (
            "The review is at ten.",
            "Riley will bring the folder.",
        )
        self.provider.plain_text = "The review is at 10. Riley will bring the folder."
        self.policy(diarize=True).raise_for_status()
        result = self.preview().json()
        self.assertEqual(
            [t["text"] for t in result["segments"]],
            ["The review is at 10.", "Riley will bring the folder."],
        )

    def test_profiles_cannot_cross_accounts(self):
        pid = self.enroll().json()["id"]
        self.assertEqual(
            self.client.get("/api/v1/voice-profiles", headers=self.other).json(), []
        )
        self.client.delete("/api/v1/voice-profiles/" + pid, headers=self.other)
        self.assertEqual(
            len(self.client.get("/api/v1/voice-profiles", headers=self.headers).json()),
            1,
        )

    def test_expired_audio_invalidates_profile(self):
        pid = self.enroll().json()["id"]
        with self.store.connect(write=True) as db:
            db.execute("UPDATE chunks SET asset=NULL WHERE session_id=?", (self.sid,))
        self.assertEqual(self.policy(diarize=True, profiles=[pid]).status_code, 409)

    def test_finalized_prevents_new_preview(self):
        self.policy()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE sessions SET manifest='{}' WHERE id=?", (self.sid,))
        self.assertEqual(self.preview().status_code, 409)
        self.assertEqual(self.provider.calls, [])

    def test_forged_audio_duration_blocked(self):
        self.policy()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE chunks SET end_ms=2000 WHERE session_id=?", (self.sid,))
        self.assertEqual(self.preview().status_code, 422)
        self.assertEqual(self.provider.calls, [])


if __name__ == "__main__":
    unittest.main()
