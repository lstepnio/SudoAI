"""Synthetic PCM fixtures only; no live providers or captured recordings."""

import asyncio
import io
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from sudoai.ai import OpenAI, ProviderError, Worker, summary_payload
from sudoai.config import Settings
from sudoai.db import Store, digest


def wav(value=1000, frames=1000, rate=1000):
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(value.to_bytes(2, "little", signed=True) * frames)
    return out.getvalue()


class Provider:
    settings = SimpleNamespace(speech_model="fixture")

    def __init__(self):
        self.calls = []
        self.fail = None
        self.hook = None
        self.text = "synthetic tone"

    async def transcribe(self, data, mime):
        self.calls.append((data, mime))
        if self.hook:
            self.hook()
        if len(self.calls) == self.fail:
            raise ProviderError("fixture interruption")
        return self.text


class TrackWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.store = Store(
            Settings(data=root / "data", media=root / "raw", run_worker=False)
        )
        with self.store.connect(write=True) as db:
            db.execute("INSERT INTO users VALUES('owner','subject','Fixture')")
            db.execute(
                "INSERT INTO sessions(id,owner,title,started_at,device,revision) VALUES('sid','owner','Fixture','2026-01-01','macos',1)"
            )
        self.provider = Provider()
        self.worker = Worker(self.store, self.provider)

    def tearDown(self):
        self.temp.cleanup()

    def chunk(self, seq, start, end, track="mic", value=1000, data=None):
        data = data if data is not None else wav(value, end - start)
        asset = self.store.save_asset(data)
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?)",
                ("sid", track, seq, start, end, "audio/wav", digest(data), asset),
            )
        return asset

    def queue(self, track="mic", seq=-1):
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO jobs(session_id,kind,track,seq,revision) VALUES('sid','speech',?,?,1)",
                (track, seq),
            )

    def rows(self, table):
        with self.store.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM " + table)]

    def step(self):
        return asyncio.run(self.worker.step())

    def test_cross_chunk_tone_one_request_and_exact_source_frames(self):
        self.chunk(0, 0, 10000)
        self.chunk(1, 10000, 20000)
        self.queue()
        self.step()
        self.assertEqual(len(self.provider.calls), 1)
        with wave.open(io.BytesIO(self.provider.calls[0][0])) as audio:
            self.assertEqual(audio.getnframes(), 20000)
        evidence = self.rows("evidence")
        self.assertEqual([(r["start_ms"], r["end_ms"]) for r in evidence], [(0, 20000)])
        self.assertEqual(
            [
                (r["seq"], r["start_frame"], r["end_frame"])
                for r in self.rows("evidence_audio")
            ],
            [(0, 0, 10000), (1, 0, 10000)],
        )
        self.assertEqual(self.rows("jobs")[0]["state"], "done")

    def test_two_units_same_anchor_each_get_evidence(self):
        self.chunk(0, 0, 40000)
        self.queue()
        self.step()
        evidence = self.rows("evidence")
        self.assertEqual(len(evidence), 2)
        self.assertEqual([r["chunk_seq"] for r in evidence], [0, 0])
        self.assertEqual(
            [(r["start_frame"], r["end_frame"]) for r in self.rows("evidence_audio")],
            [(0, 20000), (20000, 40000)],
        )
        payload = summary_payload(evidence)
        self.assertEqual(payload[1]["continuation_of"], evidence[0]["id"])

    def test_retry_checkpoints_avoid_duplicate_calls_and_usage(self):
        self.chunk(0, 0, 40000)
        self.queue()
        self.provider.fail = 2
        self.step()
        self.assertEqual(len(self.rows("evidence")), 1)
        self.assertEqual(len(self.rows("usage")), 1)
        with self.store.connect(write=True) as db:
            db.execute("UPDATE jobs SET due=0")
        self.step()
        self.assertEqual(len(self.provider.calls), 3)
        self.assertEqual(len(self.rows("evidence")), 2)
        self.assertEqual(len(self.rows("usage")), 2)
        self.assertEqual(self.rows("jobs")[0]["state"], "done")

    def test_stale_lease_cannot_checkpoint_then_recovery_finishes(self):
        self.chunk(0, 0, 1000)
        self.queue()

        def supersede():
            with self.store.connect(write=True) as db:
                db.execute("UPDATE jobs SET lease='replacement'")

        self.provider.hook = supersede
        self.step()
        self.assertEqual(self.rows("evidence"), [])
        self.assertEqual(self.rows("usage"), [])
        self.assertEqual(self.rows("jobs")[0]["state"], "running")
        self.provider.hook = None
        self.worker.recover()
        self.step()
        self.assertEqual(len(self.rows("evidence")), 1)
        self.assertEqual(self.rows("jobs")[0]["state"], "done")

    def test_exact_silence_skipped_nonzero_empty_text_retained_tracks_independent(self):
        self.chunk(0, 0, 1000, value=0)
        self.chunk(0, 0, 1000, track="system", value=1)
        self.queue()
        self.queue("system")
        self.provider.text = ""
        self.step()
        self.step()
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(
            [(r["track"], r["text"]) for r in self.rows("evidence")], [("system", "")]
        )
        self.assertEqual(len(self.rows("usage")), 1)
        self.assertTrue(all(r["state"] == "done" for r in self.rows("jobs")))

    def test_recovery_preserves_completed_unit_checkpoint(self):
        self.chunk(0, 0, 40000)
        self.queue()
        self.provider.fail = 2
        self.step()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE jobs SET state='running',lease='abandoned'")
        recovered = Worker(self.store, self.provider)
        recovered.recover()
        asyncio.run(recovered.step())
        self.assertEqual(len(self.provider.calls), 3)
        self.assertEqual(len(self.rows("evidence")), 2)
        self.assertEqual(len(self.rows("usage")), 2)

    def test_unsupported_format_stays_full_chunk_without_source_spans(self):
        data = b"synthetic encoded fixture"
        self.chunk(0, 0, 1000, data=data)
        with self.store.connect(write=True) as db:
            db.execute("UPDATE chunks SET mime='audio/webm'")
        self.queue()
        self.step()
        self.assertEqual(self.provider.calls, [(data, "audio/webm")])
        self.assertEqual(len(self.rows("evidence")), 1)
        self.assertEqual(self.rows("evidence_audio"), [])

    def test_invalid_pcm_fails_without_provider_input(self):
        self.chunk(0, 0, 1000, data=b"not a WAV")
        self.queue()
        self.step()
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.rows("jobs")[0]["state"], "failed")
        self.assertEqual(
            self.rows("jobs")[0]["error"], "Invalid audio recognition input"
        )

    def test_source_integrity_failure_never_sends_provider_input(self):
        asset = self.chunk(0, 0, 1000)
        self.store.asset_path(asset).write_bytes(wav(2000))
        self.queue()
        self.step()
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.rows("jobs")[0]["state"], "failed")
        self.assertEqual(
            self.rows("jobs")[0]["error"], "Audio source failed integrity validation"
        )

    def test_legacy_chunk_job_preserves_behavior(self):
        self.chunk(0, 0, 1000)
        self.queue(seq=0)
        self.step()
        self.assertEqual(len(self.rows("evidence")), 1)
        self.assertEqual(self.rows("evidence_audio"), [])


class TranscriptionOptionsTests(unittest.TestCase):
    def test_chunking_only_for_requested_model_family(self):
        for model, expected in [("gpt-transcribe-fixture", True), ("whisper-1", False)]:
            provider = OpenAI(SimpleNamespace(speech_model=model), None)
            seen = []

            async def post(path, seen=seen, **kwargs):
                seen.append(kwargs)
                return {"text": "fixture"}

            provider.post = post
            asyncio.run(provider.transcribe(b"fixture", "audio/wav"))
            self.assertEqual("chunking_strategy" in seen[0]["data"], expected)
            self.assertEqual(seen[0]["data"]["model"], model)
