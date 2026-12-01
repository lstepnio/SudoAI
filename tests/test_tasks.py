"""Synthetic task-edit authorization, provenance and draft-only export checks."""

import hashlib
import json
import unittest
from urllib.parse import parse_qs, urlsplit

import test_library

from sudoai.auth import COOKIE
from sudoai.tasks import draft_links
from sudoai.web import summary_for


class TaskTests(unittest.TestCase):
    setUp = test_library.LibraryTests.setUp
    create = test_library.LibraryTests.create

    def prepare(self):
        self.create()
        self.original = {
            "text": "Review A & B #release + café",
            "owner": "Morgan",
            "due": "Friday",
            "references": [{"id": "fixture", "quote": "Review A & B"}],
        }
        self.task_id = hashlib.sha256(self.original["text"].encode()).hexdigest()[:24]
        with self.store.connect(write=True) as db:
            db.execute(
                "UPDATE sessions SET summary=? WHERE id=?",
                (
                    json.dumps(
                        {"actions": [self.original], "decisions": [], "highlights": []}
                    ),
                    self.sid,
                ),
            )
        return self.base + "/tasks/" + self.task_id

    def test_edit_preserves_evidence_identity_and_completion(self):
        path = self.prepare()
        self.assertEqual(
            self.client.put(
                path, json={"completed": True}, headers=self.headers
            ).status_code,
            200,
        )
        response = self.client.put(
            path + "/edit",
            json={"text": "My changed plan", "owner": "Me", "due": "2026-12-02"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        with self.store.connect() as db:
            row = db.execute(
                "SELECT * FROM sessions WHERE id=?", (self.sid,)
            ).fetchone()
            self.assertEqual(json.loads(row["summary"])["actions"][0], self.original)
            action = summary_for(db, row)["actions"][0]
            self.assertTrue(action["completed"])
            self.assertTrue(action["user_edited"])
            self.assertEqual(action["task_id"], self.task_id)
            self.assertEqual(action["original_text"], self.original["text"])
            self.assertEqual(action["references"], self.original["references"])
            self.assertEqual(action["text"], "My changed plan")
        self.client.cookies.set(COOKIE, self.browser)
        page = self.client.get("/sessions/" + self.sid)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Original cited action:", page.text)
        self.assertIn(
            "User-entered task details are not transcript evidence", page.text
        )
        self.assertIn("todoist://openquickadd?", page.text)

    def test_owner_csrf_unknown_and_validation(self):
        path = self.prepare() + "/edit"
        body = {"text": "Mine"}
        self.assertEqual(
            self.client.put(path, json=body, headers=self.second).status_code, 404
        )
        self.assertEqual(
            self.client.put(
                self.base + "/tasks/missing/edit", json=body, headers=self.headers
            ).status_code,
            404,
        )
        for text in (" ", "x" * 501, "line\nbreak"):
            self.assertEqual(
                self.client.put(
                    path, json={"text": text}, headers=self.headers
                ).status_code,
                422,
            )
        self.client.cookies.set(COOKIE, self.browser)
        self.assertEqual(self.client.put(path, json=body).status_code, 403)

    def test_drafts_encode_literal_data_and_have_no_submit_or_date(self):
        text = "Review & verify #launch + café"
        action = {"text": text, "owner": "Morgan", "due": "2026-12-01"}
        links = draft_links(action)
        desktop = urlsplit(links["desktop"])
        self.assertEqual((desktop.scheme, desktop.netloc), ("todoist", "openquickadd"))
        params = parse_qs(desktop.query)
        self.assertEqual(params["content"], [text])
        self.assertIn("Due (review): 2026-12-01", params["description"][0])
        self.assertNotIn("date", params)
        self.assertEqual(urlsplit(links["mobile"]).netloc, "addtask")
        self.assertNotIn("submit", links["mobile"])


if __name__ == "__main__":
    unittest.main()
