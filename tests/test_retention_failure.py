"""Synthetic collector interruption and worker continuity tests, using isolated stores."""

import asyncio
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sudoai.ai import Worker
from sudoai.config import Settings
from sudoai.db import Store, digest


class RetentionFailureTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        root = Path(self.scratch.name)
        self.cfg = Settings(data=root / "data", media=root / "media", run_worker=False)
        self.store = Store(self.cfg)
        self.assets = [
            self.store.save_asset(b"synthetic" + bytes([i])) for i in range(2)
        ]
        with self.store.connect(write=True) as db:
            db.execute("INSERT INTO users VALUES('u','s','Synthetic')")
            db.execute(
                "INSERT INTO sessions(id,owner,title,started_at,device,processed_at) VALUES('s','u','Synthetic','2026-01-01','fixture',1)"
            )
            for index, asset in enumerate(self.assets):
                db.execute(
                    "INSERT INTO chunks VALUES('s','mic',?,0,100,'audio/wav',?,?)",
                    (index, digest(b"synthetic"), asset),
                )

    def assert_retired(self):
        with self.store.connect() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM chunks WHERE asset IS NOT NULL"
                ).fetchone()[0],
                0,
            )

    def test_failure_after_unlink_preserves_retirement_and_restart_retries(self):
        unlink = Path.unlink
        failed_path = self.store.asset_path(self.assets[0])

        def interrupt(path, *args, **kwargs):
            unlink(path, *args, **kwargs)
            if path == failed_path:
                raise OSError("synthetic secret path must not surface")

        with patch.object(Path, "unlink", interrupt):
            with self.assertRaisesRegex(
                RuntimeError, "queued assets will be retried"
            ) as error:
                self.store.collect(7 * 86400 + 1)
        self.assertNotIn("secret", str(error.exception))
        self.assert_retired()
        with self.store.connect() as db:
            self.assertEqual(
                [r[0] for r in db.execute("SELECT asset FROM garbage")],
                [self.assets[0]],
            )
        self.assertFalse(self.store.asset_path(self.assets[1]).exists())
        Store(self.cfg).collect(7 * 86400 + 1)
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM garbage").fetchone()[0], 0
            )

    def test_database_failure_after_unlink_cannot_restore_retired_reference(self):
        connect = self.store.connect
        writes = [0]

        @contextmanager
        def interrupted_connect(write=False):
            with connect(write=write) as db:
                if write:
                    writes[0] += 1
                yield db
                if write and writes[0] == 2:
                    raise sqlite3.OperationalError("synthetic commit failure")

        with patch.object(self.store, "connect", interrupted_connect):
            with self.assertRaises(RuntimeError):
                self.store.collect(7 * 86400 + 1)
        self.assert_retired()
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM garbage").fetchone()[0], 1
            )
        Store(self.cfg).collect(7 * 86400 + 1)
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM garbage").fetchone()[0], 0
            )

    def test_directory_sync_failure_keeps_retry_intent(self):
        with patch("sudoai.db.os.fsync", side_effect=OSError("synthetic fsync")):
            with self.assertRaises(RuntimeError):
                self.store.collect(7 * 86400 + 1)
        self.assert_retired()
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM garbage").fetchone()[0], 2
            )
        Store(self.cfg).collect(7 * 86400 + 1)

    def test_orphan_discovery_failure_never_unlinks_referenced_bytes(self):
        with patch.object(
            Path, "iterdir", side_effect=OSError("synthetic enumeration failure")
        ):
            with self.assertRaises(OSError):
                self.store.collect(7 * 86400 + 1)
        with self.store.connect() as db:
            for row in db.execute("SELECT asset FROM chunks"):
                self.assertTrue(self.store.asset_path(row[0]).exists())
        self.store.collect(7 * 86400 + 1)
        self.assert_retired()

    def test_old_orphans_are_queued_and_retry_survives_restart(self):
        orphan = self.store.save_asset(b"synthetic orphan")
        path = self.store.asset_path(orphan)
        os.utime(path, (0, 0))
        unlink = Path.unlink

        def fail_one(candidate, *args, **kwargs):
            if candidate == path:
                raise OSError("synthetic permission denial")
            return unlink(candidate, *args, **kwargs)

        with patch.object(Path, "unlink", fail_one):
            with self.assertRaises(RuntimeError):
                self.store.collect(4000)
        with self.store.connect() as db:
            self.assertEqual(
                [r[0] for r in db.execute("SELECT asset FROM garbage")], [orphan]
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM chunks WHERE asset IS NOT NULL"
                ).fetchone()[0],
                2,
            )
        Store(self.cfg).collect(4000)
        self.assertFalse(path.exists())
        self.assertTrue(
            all(self.store.asset_path(asset).exists() for asset in self.assets)
        )

    def test_live_reference_is_not_deleted_by_stale_garbage_entry(self):
        with self.store.connect(write=True) as db:
            db.execute("INSERT INTO garbage VALUES(?)", (self.assets[0],))
        self.store.collect(4000)
        self.assertTrue(self.store.asset_path(self.assets[0]).exists())
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM garbage").fetchone()[0], 0
            )

    def test_maintenance_retry_clears_error_without_restart(self):
        worker = Worker(self.store, object())
        clock = [4000]
        calls = [0]

        async def step():
            calls[0] += 1
            if calls[0] > 3:
                raise asyncio.CancelledError()
            clock[0] = 4061
            return True

        worker.step = step
        with patch("sudoai.ai.now", side_effect=lambda: clock[0]):
            with patch.object(
                self.store, "collect", side_effect=[OSError("synthetic"), None]
            ) as collect:
                with self.assertLogs("sudoai.ai", level="ERROR"):
                    with self.assertRaises(asyncio.CancelledError):
                        asyncio.run(worker.loop())
        self.assertEqual(collect.call_count, 2)

    def test_maintenance_failure_logs_safely_and_processing_continues(self):
        worker = Worker(self.store, object())
        worker.step = AsyncMock(
            side_effect=[True, False, False, asyncio.CancelledError(), False, False]
        )
        with patch.object(
            self.store, "collect", side_effect=OSError("credential=synthetic-secret")
        ):
            with self.assertLogs("sudoai.ai", level="ERROR") as logs:
                with self.assertRaises(asyncio.CancelledError):
                    asyncio.run(worker.loop())
        self.assertGreaterEqual(worker.step.await_count, 3)
        self.assertIn(
            "Media maintenance failed; retry scheduled.", " ".join(logs.output)
        )
        self.assertNotIn("synthetic-secret", " ".join(logs.output))
