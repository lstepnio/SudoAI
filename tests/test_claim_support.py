import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi import HTTPException

from sudoai.ai import (
    EMPTY,
    OpenAI,
    answer,
    answer_neighbors,
    gap_weekday_mention,
    linked_quote_runs,
)
from sudoai.config import Settings
from sudoai.db import Store


def speech(identifier, sequence, text):
    return {
        "id": identifier,
        "session_id": "meeting",
        "kind": "speech",
        "track": "system",
        "chunk_seq": sequence,
        "start_ms": sequence * 20000,
        "end_ms": (sequence + 1) * 20000,
        "speaker": "Application audio",
        "text": text,
    }


ROWS = [
    speech("decision", 0, "The release was not approved."),
    speech("owner", 1, "Alex will handle the"),
    speech("action", 2, "release checklist by Friday."),
    speech("review", 3, "The review starts at ten."),
]
PARAPHRASE = "The review begins at 10."
MULTI_SPAN = "Alex is responsible for the release checklist, due Friday."
CONTRADICTION = "The release was approved."
PARTLY_SUPPORTED = "The review starts at ten and lasts two hours."


def claim(text, *refs):
    return {
        "text": text,
        "references": [{"id": eid, "quote": quote} for eid, quote in refs],
    }


CLAIMS = [
    claim(CONTRADICTION, ("decision", "approved")),
    claim(PARAPHRASE, ("review", ROWS[3]["text"])),
    claim(MULTI_SPAN, ("owner", ROWS[1]["text"]), ("action", ROWS[2]["text"])),
    claim(PARTLY_SUPPORTED, ("review", ROWS[3]["text"])),
]


class ScriptedProvider:
    """Use hand-labeled verdicts to exercise application behavior without a hosted model."""

    settings = SimpleNamespace(text_model="fixture")

    def __init__(self, test, malformed=None):
        self.test = test
        self.malformed = malformed
        self.calls = []

    async def structured(self, name, schema, instructions, payload, **options):
        self.calls.append(name)
        self.test.assertEqual(
            options,
            {"reasoning_effort": "low"}
            if self.calls == ["recall_answer", "verify_citation_support"]
            else {},
        )
        if name == "recall_answer":
            self.test.assertTrue(
                any("continuation_of" in row for row in payload["evidence"])
            )
            self.test.assertIn(
                "keep those details together in one self-contained claim", instructions
            )
            return {"claims": CLAIMS}, {"input_tokens": 7}
        self.test.assertEqual(name, "verify_citation_support")
        self.test.assertIn("every factual assertion", instructions)
        self.test.assertIn("faithful paraphrases", instructions)
        source = {row["id"]: row for row in payload["sources"]}
        self.test.assertEqual(len(source), len(payload["sources"]))
        self.test.assertEqual(
            source["decision"]["text"], "The release was not approved."
        )
        self.test.assertEqual(source["action"]["continuation_of"], "owner")
        by_text = {item["text"]: item for item in payload["claims"]}
        self.test.assertEqual(
            [ref["id"] for ref in by_text[MULTI_SPAN]["references"]],
            ["owner", "action"],
        )
        if self.calls[0] == "recall_answer":
            self.test.assertIn("standalone statement", instructions)
            self.test.assertIn("question", payload)
            self.test.assertEqual(
                by_text[MULTI_SPAN]["linked_quotes"],
                [
                    {
                        "ids": ["owner", "action"],
                        "text": "Alex will handle the release checklist by Friday.",
                    }
                ],
            )
        else:
            self.test.assertNotIn("question", payload)
            self.test.assertNotIn("linked_quotes", by_text[MULTI_SPAN])
        statuses = {
            CONTRADICTION: "contradicted",
            PARAPHRASE: "supported",
            MULTI_SPAN: "supported",
            PARTLY_SUPPORTED: "insufficient",
        }
        verdicts = [
            {"id": item["id"], "status": statuses[item["text"]]}
            for item in reversed(payload["claims"])
        ]
        if self.malformed == "missing":
            verdicts.pop()
        elif self.malformed == "duplicate":
            verdicts[-1] = verdicts[0]
        return {"verdicts": verdicts}, {"input_tokens": 4}


class ClaimSupportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.store = Store(
            Settings(data=root / "data", media=root / "media", run_worker=False)
        )
        with self.store.connect(write=True) as db:
            db.execute("INSERT INTO users VALUES ('owner', 'fixture', 'Fixture')")
            db.execute(
                "INSERT INTO sessions(id,owner,title,started_at,device) "
                "VALUES('meeting','owner','Fixture','2026-11-27','macos')"
            )
            db.executemany(
                "INSERT INTO evidence VALUES(:id,:session_id,:kind,:track,:start_ms,"
                ":end_ms,:speaker,:text,:chunk_seq,NULL)",
                ROWS,
            )

    def test_neighbors_follow_two_hops_and_respect_gap_and_budget(self):
        with self.store.connect() as db:
            self.assertEqual(
                [row["id"] for row in answer_neighbors(db, [ROWS[0]], [], limit=2)],
                ["owner", "action"],
            )
            gap = {
                "session_id": "meeting",
                "track": "system",
                "start_ms": 39999,
                "end_ms": 40001,
            }
            self.assertEqual(
                [row["id"] for row in answer_neighbors(db, [ROWS[0]], [gap])],
                ["owner"],
            )

    def test_linked_quote_runs_preserve_original_order_and_never_bridge_hidden_words(
        self,
    ):
        first = {"id": "a", "text": "Riley will finish the"}
        second = {
            "id": "b",
            "text": "paint checklist by Friday.",
            "continuation_of": "a",
        }
        sources = {"a": first, "b": second}
        refs = [
            {"id": "b", "at_ms": 20000, "quote": second["text"]},
            {"id": "a", "at_ms": 0, "quote": first["text"]},
        ]
        self.assertEqual(
            linked_quote_runs(refs, sources),
            [
                {
                    "ids": ["a", "b"],
                    "text": "Riley will finish the paint checklist by Friday.",
                }
            ],
        )
        self.assertEqual(
            linked_quote_runs([refs[0], {**refs[1], "quote": "Riley will"}], sources),
            [],
        )
        first["text_truncated"] = True
        self.assertEqual(linked_quote_runs(refs, sources), [])
        first.pop("text_truncated")
        second.pop("continuation_of")
        self.assertEqual(linked_quote_runs(refs, sources), [])

    async def test_openai_sends_low_effort_only_for_qualified_models_when_requested(
        self,
    ):
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"output": [{"content": [{"type": "output_text", "text": "{}"}]}]},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for model, effort in (
                ("gpt-5-mini", "low"),
                ("gpt-5-mini-2025-08-07", "low"),
                ("gpt-5-mini", None),
                ("other-model", "low"),
            ):
                provider = OpenAI(
                    SimpleNamespace(text_model=model, openai_key=lambda: "fixture"),
                    client,
                )
                await provider.structured(
                    "fixture", {}, "fixture", {}, reasoning_effort=effort
                )

        self.assertEqual(
            [request.get("reasoning") for request in requests],
            [{"effort": "low"}, {"effort": "low"}, None, None],
        )

    async def test_meeting_summary_recovers_from_output_limit(self):
        budgets = []

        def respond(request):
            budgets.append(json.loads(request.content)["max_output_tokens"])
            usage = {"input_tokens": 250, "output_tokens": 5000, "total_tokens": 5250}
            if len(budgets) == 1:
                return httpx.Response(
                    200,
                    json={
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_output_tokens"},
                        "output": [
                            {"content": [{"type": "output_text", "text": "{}"}]}
                        ],
                        "usage": usage,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "content": [
                                {"type": "output_text", "text": '{"actions": []}'}
                            ]
                        }
                    ],
                    "usage": {
                        "input_tokens": 250,
                        "output_tokens": 5100,
                        "total_tokens": 5350,
                    },
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            provider = OpenAI(
                SimpleNamespace(text_model="gpt-5-mini", openai_key=lambda: "fixture"),
                client,
            )
            result, usage = await provider.structured("meeting_summary", {}, "", [])

        self.assertEqual(result, {"actions": []})
        self.assertEqual(budgets, [5000, 12000])
        self.assertEqual(
            usage, {"input_tokens": 500, "output_tokens": 10100, "total_tokens": 10600}
        )

    async def test_ask_returns_only_supported_claims_and_their_exact_references(self):
        provider = ScriptedProvider(self)
        result = await answer(
            self.store, provider, "owner", "release review", "meeting"
        )
        self.assertEqual(result["answer"], f"{PARAPHRASE}\n{MULTI_SPAN}")
        self.assertEqual(
            [(ref["id"], ref["at_ms"]) for ref in result["references"]],
            [("review", 60000), ("owner", 20000), ("action", 40000)],
        )
        self.assertEqual(provider.calls, ["recall_answer", "verify_citation_support"])
        with self.store.connect() as db:
            self.assertEqual(
                [
                    tuple(row)
                    for row in db.execute(
                        "SELECT operation,input_tokens FROM usage ORDER BY id"
                    )
                ],
                [("ask", 7), ("ask_verify", 4)],
            )

    async def test_missing_or_duplicate_verdict_never_publishes_unverified_claims(self):
        for verdicts in ("missing", "duplicate"):
            with (
                self.subTest(verdicts=verdicts),
                self.assertRaises(HTTPException) as error,
            ):
                await answer(
                    self.store,
                    ScriptedProvider(self, verdicts),
                    "owner",
                    "release review",
                    "meeting",
                )
            self.assertEqual(error.exception.status_code, 503)

    async def test_ask_abstains_if_every_claim_is_rejected(self):
        class RejectingProvider(ScriptedProvider):
            async def structured(self, name, schema, instructions, payload, **options):
                output, usage = await super().structured(
                    name, schema, instructions, payload, **options
                )
                if name == "verify_citation_support":
                    for verdict in output["verdicts"]:
                        verdict["status"] = "insufficient"
                return output, usage

        result = await answer(
            self.store, RejectingProvider(self), "owner", "release review", "meeting"
        )
        self.assertEqual(result, {"answer": EMPTY, "references": []})

    async def test_ask_does_not_retrieve_cross_gap_fragment_or_verify_incomplete_claim(
        self,
    ):
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO gaps VALUES ('cut','meeting','system',39999,40001,'pause')"
            )
        test = self

        class GapProvider(ScriptedProvider):
            async def structured(self, name, schema, instructions, payload, **options):
                self.calls.append(name)
                test.assertEqual(name, "recall_answer")
                evidence = {row["id"]: row for row in payload["evidence"]}
                test.assertNotIn("owner", evidence)
                test.assertNotIn("continuation_of", evidence["action"])
                return {"claims": [CLAIMS[2]]}, {}

        provider = GapProvider(self)
        result = await answer(
            self.store, provider, "owner", "checklist review", "meeting"
        )
        self.assertEqual(result, {"answer": EMPTY, "references": []})
        self.assertEqual(provider.calls, ["recall_answer"])

    async def test_ask_filters_a_claim_crossing_a_gap_when_both_sources_are_retrieved(
        self,
    ):
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO gaps VALUES ('cut','meeting','system',39999,40001,'pause')"
            )
        test = self

        class GapProvider(ScriptedProvider):
            async def structured(self, name, schema, instructions, payload, **options):
                self.calls.append(name)
                if name == "recall_answer":
                    evidence = {row["id"]: row for row in payload["evidence"]}
                    test.assertIn("owner", evidence)
                    test.assertIn("action", evidence)
                    test.assertNotIn("continuation_of", evidence["action"])
                    return {"claims": [CLAIMS[2], CLAIMS[1]]}, {}
                test.assertEqual(name, "verify_citation_support")
                test.assertEqual([c["text"] for c in payload["claims"]], [PARAPHRASE])
                return {"verdicts": [{"id": 0, "status": "supported"}]}, {}

        provider = GapProvider(self)
        result = await answer(
            self.store, provider, "owner", "Alex release checklist review", "meeting"
        )
        self.assertEqual(result["answer"], PARAPHRASE)
        self.assertEqual([ref["id"] for ref in result["references"]], ["review"])

    async def test_ask_keeps_a_supported_date_but_drops_raw_gap_quotes(self):
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO gaps VALUES ('cut','meeting','system',39999,40001,'pause')"
            )
        fragment = ROWS[2]["text"]
        date = "The transcript mentions Friday for the release checklist."
        test = self

        class GapProvider(ScriptedProvider):
            async def structured(self, name, schema, instructions, payload, **options):
                if name == "recall_answer":
                    sources = {row["id"]: row for row in payload["evidence"]}
                    if "review" not in sources:
                        test.assertEqual(set(sources), {"action"})
                        test.assertIn("single excerpt", instructions)
                        return {"claims": [claim(date, ("action", fragment))]}, {
                            "input_tokens": 2,
                        }
                    test.assertTrue(sources["owner"]["at_capture_gap"])
                    test.assertTrue(sources["action"]["at_capture_gap"])
                    test.assertNotIn("at_capture_gap", sources["review"])
                    return {
                        "claims": [
                            claim("“Alex will handle the”", ("owner", ROWS[1]["text"])),
                            claim(
                                'The transcript contains the fragment "Alex will handle the".',
                                ("owner", ROWS[1]["text"]),
                            ),
                            claim(
                                "An incomplete line references Alex and the checklist.",
                                ("owner", ROWS[1]["text"]),
                            ),
                            claim(f'"{fragment}"', ("action", fragment)),
                            claim(fragment, ("action", fragment)),
                            claim(ROWS[3]["text"], ("review", ROWS[3]["text"])),
                        ]
                    }, {}
                test.assertEqual(name, "verify_citation_support")
                test.assertEqual(
                    [c["text"] for c in payload["claims"]], [ROWS[3]["text"], date]
                )
                return {
                    "verdicts": [
                        {"id": c["id"], "status": "supported"}
                        for c in payload["claims"]
                    ]
                }, {}

        result = await answer(
            self.store,
            GapProvider(self),
            "owner",
            "Alex release checklist Friday review",
            "meeting",
        )
        self.assertEqual(result["answer"], f"{ROWS[3]['text']}\n{date}")
        self.assertEqual(
            [(ref["id"], ref["quote"]) for ref in result["references"]],
            [("review", ROWS[3]["text"]), ("action", fragment)],
        )

    async def test_ask_recovers_literal_gap_day_after_verifier_or_rewrite_miss(self):
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT INTO gaps VALUES ('cut','meeting','system',39999,40001,'pause')"
            )
        fragment = ROWS[2]["text"]
        question = "Who handles the release checklist, and on what day?"

        class DateProvider(ScriptedProvider):
            def __init__(self, test, raw):
                super().__init__(test)
                self.raw = raw

            async def structured(self, name, schema, instructions, payload, **options):
                self.calls.append(name)
                if name == "recall_answer":
                    text = (
                        f'The transcript says "{fragment}"'
                        if self.raw
                        else "The transcript mentions Friday for the release checklist."
                    )
                    return {"claims": [claim(text, ("action", fragment))]}, {}
                return {"verdicts": [{"id": 0, "status": "insufficient"}]}, {}

        for raw in (False, True):
            provider = DateProvider(self, raw)
            result = await answer(self.store, provider, "owner", question, "meeting")
            self.assertEqual(result["answer"], "The cited excerpt mentions Friday.")
            self.assertEqual(
                [(ref["id"], ref["quote"]) for ref in result["references"]],
                [("action", fragment)],
            )
            self.assertEqual(
                provider.calls,
                [
                    "recall_answer",
                    "recall_answer" if raw else "verify_citation_support",
                ],
            )

    async def test_ask_does_not_cite_silence_as_an_unassigned_room(self):
        class AbsenceProvider(ScriptedProvider):
            async def structured(self, name, schema, instructions, payload, **options):
                self.calls.append(name)
                if name == "recall_answer":
                    return {
                        "claims": [
                            claim(
                                "No room is specified in the provided evidence.",
                                ("review", ROWS[3]["text"]),
                            ),
                            claim(
                                "The rehearsal room is explicitly unassigned.",
                                ("decision", "No room is assigned."),
                            ),
                        ]
                    }, {}
                self.test.assertEqual(
                    [item["text"] for item in payload["claims"]],
                    [
                        "The rehearsal room is explicitly unassigned.",
                    ],
                )
                return {"verdicts": [{"id": 0, "status": "supported"}]}, {}

        provider = AbsenceProvider(self)
        result = await answer(
            self.store,
            provider,
            "owner",
            "What room is assigned for the review?",
            "meeting",
        )
        self.assertEqual(result, {"answer": EMPTY, "references": []})
        self.assertEqual(provider.calls, ["recall_answer"])
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE evidence SET text='No room is assigned.' WHERE id='decision'"
            )
        result = await answer(
            self.store,
            provider,
            "owner",
            "What room is assigned for the review?",
            "meeting",
        )
        self.assertEqual(
            result["answer"], "The rehearsal room is explicitly unassigned."
        )
        self.assertEqual([ref["id"] for ref in result["references"]], ["decision"])

    def test_literal_gap_day_declines_ambiguous_or_unrelated_quotes(self):
        question = "Who handles the release checklist, and on what day?"
        for quote in (
            "release checklist on Thursday or Friday.",
            "release checklist was not due Thursday.",
            "deliver the spare parts on Thursday.",
            "release checklist on Thursday instead of next week.",
            "on Thursday.",
        ):
            with self.subTest(quote=quote):
                self.assertIsNone(
                    gap_weekday_mention(
                        question,
                        [{"id": "a", "quote": quote}],
                        {"a": {"text": quote}},
                        [],
                    )
                )

    async def test_ask_filters_raw_and_combined_claims_at_a_cross_track_cut(self):
        with self.store.connect(write=True) as db:
            db.execute("UPDATE evidence SET track='mic' WHERE id='action'")
        test = self

        class TrackProvider(ScriptedProvider):
            async def structured(self, name, schema, instructions, payload, **options):
                test.assertEqual(name, "recall_answer")
                sources = {row["id"]: row for row in payload["evidence"]}
                test.assertTrue(sources["owner"]["at_track_cut"])
                test.assertTrue(sources["action"]["at_track_cut"])
                test.assertNotIn("continuation_of", sources["action"])
                test.assertNotIn("at_track_cut", sources["review"])
                fragment = ROWS[2]["text"]
                return {
                    "claims": [
                        CLAIMS[2],
                        claim(
                            f'The evidence states "{fragment}"', ("action", fragment)
                        ),
                    ]
                }, {}

        result = await answer(
            self.store,
            TrackProvider(self),
            "owner",
            "Alex release checklist review",
            "meeting",
        )
        self.assertEqual(result, {"answer": EMPTY, "references": []})

    async def test_ask_retries_failed_verification_once_without_regenerating(self):
        for failure in ("interrupted_once", "interrupted_twice", "unauthorized"):
            with self.subTest(failure=failure):
                stages, attempts = [], []

                def respond(request, stages=stages, attempts=attempts, failure=failure):
                    body = json.loads(request.content)
                    stage = body["text"]["format"]["name"]
                    stages.append(stage)
                    if stage == "recall_answer":
                        output = {"claims": [CLAIMS[1]]}
                    else:
                        attempts.append(body)
                        if failure == "unauthorized":
                            return httpx.Response(401, json={})
                        if len(attempts) == 1 or failure == "interrupted_twice":
                            raise httpx.ReadError(
                                "fixture interruption", request=request
                            )
                        output = {"verdicts": [{"id": 0, "status": "supported"}]}
                    return httpx.Response(
                        200,
                        json={
                            "output": [
                                {
                                    "content": [
                                        {
                                            "type": "output_text",
                                            "text": json.dumps(output),
                                        }
                                    ]
                                }
                            ],
                            "usage": {"input_tokens": 2},
                        },
                    )

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(respond)
                ) as client:
                    provider = OpenAI(
                        SimpleNamespace(
                            text_model="gpt-5-mini", openai_key=lambda: "fixture"
                        ),
                        client,
                    )
                    if failure == "interrupted_once":
                        result = await answer(
                            self.store, provider, "owner", "release review", "meeting"
                        )
                        self.assertEqual(result["answer"], PARAPHRASE)
                        self.assertEqual(
                            [ref["id"] for ref in result["references"]], ["review"]
                        )
                    else:
                        with self.assertRaises(HTTPException) as error:
                            await answer(
                                self.store,
                                provider,
                                "owner",
                                "release review",
                                "meeting",
                            )
                        self.assertEqual(error.exception.status_code, 503)
                self.assertEqual(stages.count("recall_answer"), 1)
                self.assertEqual(len(attempts), 1 if failure == "unauthorized" else 2)
                if len(attempts) == 2:
                    self.assertEqual(attempts[0], attempts[1])
