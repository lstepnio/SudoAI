import asyncio
import unittest

from sudoai.ai import checked_refs, summarize, summary_payload


class SummaryContextTests(unittest.TestCase):
    def test_speech_continuity_requires_same_session_track_sequence_and_time(self):
        first = {
            "id": "first",
            "session_id": "meeting",
            "kind": "speech",
            "track": "system",
            "chunk_seq": 0,
            "speaker": "Application audio",
            "start_ms": 22946,
            "end_ms": 42946,
            "text": "Morgan.",
        }
        second = {
            **first,
            "id": "second",
            "chunk_seq": 1,
            "start_ms": 42944,
            "end_ms": 62944,
            "text": "Owns the network checklist.",
        }
        # Physical Teams chunks overlap by two milliseconds due to timestamp rounding.
        payload = summary_payload([first, second])
        self.assertEqual(payload[1]["continuation_of"], "first")
        self.assertEqual(payload[0]["text"], "Morgan.")
        self.assertEqual(payload[1]["text"], "Owns the network checklist.")
        for change in (
            {"session_id": "other"},
            {"track": "mic"},
            {"chunk_seq": 2},
            {"start_ms": 43000},
            {"start_ms": 42000},
            {"kind": "screen"},
        ):
            with self.subTest(change=change):
                self.assertNotIn(
                    "continuation_of", summary_payload([first, {**second, **change}])[1]
                )
        # Interleaved independent microphone evidence must not break or join system chunks.
        mic = {**first, "id": "mic", "track": "mic"}
        self.assertEqual(
            summary_payload([first, mic, second])[2]["continuation_of"], "first"
        )
        self.assertNotIn("continuation_of", summary_payload([first, mic, second])[1])

    def test_explicit_short_gap_blocks_continuation_even_with_adjacent_stamps(self):
        first = {
            "id": "first",
            "session_id": "meeting",
            "kind": "speech",
            "track": "system",
            "chunk_seq": 0,
            "speaker": "Application audio",
            "start_ms": 0,
            "end_ms": 1000,
            "text": "First part.",
        }
        gap = {
            "session_id": "meeting",
            "track": "system",
            "start_ms": 1000,
            "end_ms": 1010,
        }
        for start in (1000, 1010):
            second = {
                **first,
                "id": "second",
                "chunk_seq": 1,
                "start_ms": start,
                "end_ms": 2000,
            }
            self.assertIn("continuation_of", summary_payload([first, second])[1])
            self.assertNotIn(
                "continuation_of", summary_payload([first, second], [gap])[1]
            )
            for change in (
                {"track": "mic"},
                {"session_id": "other"},
                {"start_ms": 500, "end_ms": 600},
            ):
                self.assertIn(
                    "continuation_of",
                    summary_payload([first, second], [{**gap, **change}])[1],
                )

    def test_wrapped_screen_context_preserves_original_citation_evidence(self):
        # Exact visual wrapping observed in the physical Pixel fixture, invented facts only.
        original = (
            "SudoAI Pixel screen fixture\nMorgan owns the network\nchecklist.\n"
            "Review is Friday at ten.\nCodeword: amber\nlighthouse 47\nInvented test facts only"
        )
        row = {
            "id": "screen-evidence",
            "session_id": "fixture-meeting",
            "kind": "screen",
            "speaker": "Screen",
            "text": original,
            "start_ms": 15179,
        }
        speech = {
            **row,
            "id": "speech-evidence",
            "kind": "speech",
            "text": "First speech line.\nSecond speech line.",
        }
        calls = []

        class InputCheckingProvider:
            async def structured(self, name, schema, instructions, payload):
                calls.append((name, instructions, payload))
                return {
                    "actions": [],
                    "decisions": [],
                    "highlights": [
                        {
                            "text": "Morgan owns the network checklist.",
                            "owner": "Morgan",
                            "due": None,
                            "references": [
                                {
                                    "id": row["id"],
                                    "quote": "Morgan owns the network\nchecklist.",
                                }
                            ],
                        },
                        {
                            "text": "The codeword is amber lighthouse 47.",
                            "owner": None,
                            "due": None,
                            "references": [
                                {
                                    "id": row["id"],
                                    "quote": "Codeword: amber\nlighthouse 47",
                                }
                            ],
                        },
                        {
                            "text": "An unsupported invented finding",
                            "owner": None,
                            "due": None,
                            "references": [
                                {"id": row["id"], "quote": "The codeword is blue"}
                            ],
                        },
                    ],
                }, {"input_tokens": 1, "output_tokens": 1}

        result, _ = asyncio.run(summarize(InputCheckingProvider(), [row, speech]))
        self.assertEqual(len(calls), 1)
        name, instructions, payload = calls[0]
        self.assertEqual(name, "meeting_summary")
        self.assertEqual(payload[0]["source_kind"], "screen")
        self.assertEqual(payload[0]["text"], " ".join(original.split()))
        self.assertEqual(row["text"], original)
        self.assertEqual(payload[1]["text"], speech["text"])
        self.assertEqual(speech["text"], "First speech line.\nSecond speech line.")
        self.assertIn("complete semantic finding", instructions)
        self.assertIn("not automatically a decision or action", instructions)
        self.assertEqual(len(result["highlights"]), 2)
        self.assertEqual(result["decisions"], [])
        self.assertEqual(
            result["highlights"][0]["references"][0]["quote"],
            "Morgan owns the network\nchecklist.",
        )
        self.assertEqual(result["highlights"][1]["references"][0]["at_ms"], 15179)
        normalized = checked_refs(
            [{"id": row["id"], "quote": "Morgan owns the network checklist."}],
            {row["id"]: row},
        )
        self.assertEqual(len(normalized), 1)
        self.assertEqual(normalized[0]["at_ms"], 15179)
        # Reflow is interpretation guidance only. Unsupported or reordered quote text still fails.
        self.assertEqual(
            checked_refs(
                [{"id": row["id"], "quote": "Morgan owns the checklist network"}],
                {row["id"]: row},
            ),
            [],
        )
