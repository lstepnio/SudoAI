package com.majjix.sudoai

import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import java.io.File
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class QueuePrivacyTest {
    @Test
    fun heldRecoveryRetainsBytesAndSyncOnlySendsExplicitlyResumedSession() =
        fixture { store, _, dirs ->
            val intended = store.create("Intended synthetic recording").also(dirs::add)
            val other = store.create("Held synthetic recording").also(dirs::add)
            for (dir in listOf(intended, other)) {
                atomic(
                    File(dir, "session.json"),
                    store.manifest(dir).put("upload_held", true).toString(),
                )
                File(dir, "partial-mic.pcm").writeBytes(ByteArray(3200) { 42 })
                atomic(
                    File(dir, "partial-mic.json"),
                    JSONObject().put("start_ms", 0).put("seq", 0).put("track", "mic").toString(),
                )
                store.recoverInterrupted(dir)
                assertTrue(store.manifest(dir).getBoolean("closed"))
                assertTrue(store.manifest(dir).getBoolean("upload_held"))
            }
            var sends = 0
            store.sync { _, _, _, _, _ ->
                sends++
                "{}"
            }
            assertEquals(0, sends)
            val otherBytes =
                other
                    .listFiles()!!
                    .filter { it.extension == "bin" }
                    .associate { it.name to it.readBytes() }
            store.resumeUpload(intended)
            store.sync { _, path, _, _, _ ->
                assertTrue(path.contains(intended.name))
                sends++
                "{}"
            }
            assertTrue(sends > 0)
            assertTrue(store.manifest(intended).getBoolean("uploaded"))
            assertTrue(store.manifest(other).getBoolean("upload_held"))
            otherBytes.forEach { (name, bytes) ->
                assertArrayEquals(bytes, File(other, name).readBytes())
            }
        }

    @Test
    fun holdCommitsWhileRequestWaitsAndPreventsNextChunkAndFinalize() = fixture { store, _, dirs ->
        val dir = store.create("Blocked synthetic request").also(dirs::add)
        store.chunk(dir, "mic", 0, 100, AudioBytes.wav(ByteArray(3200)))
        store.close(dir, 100)
        val started = java.util.concurrent.CountDownLatch(1)
        val release = java.util.concurrent.CountDownLatch(1)
        val requests = java.util.concurrent.CopyOnWriteArrayList<String>()
        val failure = java.util.concurrent.atomic.AtomicReference<Throwable?>()
        val uploader = Thread {
            try {
                store.sync { _, path, _, _, _ ->
                    requests.add(path)
                    started.countDown()
                    check(release.await(10, java.util.concurrent.TimeUnit.SECONDS))
                    "{}"
                }
            } catch (e: Throwable) {
                failure.set(e)
            }
        }
        uploader.start()
        try {
            assertTrue(started.await(5, java.util.concurrent.TimeUnit.SECONDS))
            val held = java.util.concurrent.CountDownLatch(1)
            store.controlExecutor.execute {
                try {
                    store.holdUpload(dir)
                } finally {
                    held.countDown()
                }
            }
            assertTrue(
                "Hold must not wait for the response",
                held.await(5, java.util.concurrent.TimeUnit.SECONDS),
            )
            assertTrue(store.manifest(dir).getBoolean("upload_held"))
        } finally {
            release.countDown()
            uploader.join(10000)
        }
        assertFalse(uploader.isAlive)
        failure.get()?.let { throw AssertionError(it) }
        assertEquals(1, requests.size)
        assertTrue(store.manifest(dir).getBoolean("upload_held"))
        assertFalse(store.manifest(dir).getBoolean("uploaded"))
        assertTrue(dir.listFiles()!!.any { it.extension == "job" })
        store.sync { _, _, _, _, _ ->
            fail("Held session started another request")
            "{}"
        }
        store.resumeUpload(dir)
        store.sync { _, _, _, _, _ -> "{}" }
        assertTrue(store.manifest(dir).getBoolean("uploaded"))
    }

    @Test
    fun holdDuringImportRetainsHeldStateWhenAdmittedResponseCommits() = fixture { store, _, dirs ->
        val dir = File(store.root, uuid()).apply { mkdirs() }.also(dirs::add)
        File(dir, "source-import").writeText("WEBVTT\n\n00:00.000 --> 00:01.000\nInvented words")
        store.queueImport(dir, "invented.vtt", "text/vtt")
        val canonical = uuid()
        var requests = 0
        store.sync { _, path, _, _, _ ->
            assertEquals("/api/v1/import", path)
            requests++
            store.holdUpload(dir)
            JSONObject().put("id", canonical).toString()
        }
        assertEquals(1, requests)
        val m = store.manifest(dir)
        assertTrue(m.getBoolean("upload_held"))
        assertTrue(m.getBoolean("uploaded"))
        assertEquals(canonical, m.getString("canonical_id"))
    }

    @Test
    fun schedulerStopAccountAndTokenChangesPreventLaterAdmissions() =
        fixture { store, owner, dirs ->
            for (kind in listOf("stop", "owner", "token", "origin")) {
                store.vault.put("owner", owner)
                store.vault.put("token", "synthetic-offline-token")
                val dir = store.create("Synthetic $kind").also(dirs::add)
                store.close(dir, 0)
                var stopped = false
                var requests = 0
                store.sync(
                    canContinue = { !stopped },
                    send = { _, _, _, _, _ ->
                        requests++
                        when (kind) {
                            "stop" -> stopped = true
                            "owner" -> store.vault.put("owner", "other-fixture-owner")
                            "token" -> store.vault.put("token", "replacement-fixture-token")
                            "origin" -> {
                                store.vault.clear()
                                store.base = "https://another.invalid"
                                store.vault.put("owner", owner)
                                store.vault.put("token", "synthetic-offline-token")
                            }
                        }
                        "{}"
                    },
                )
                assertEquals(kind, 1, requests)
                assertFalse(store.manifest(dir).getBoolean("uploaded"))
                store.vault.clear()
                store.base = "https://127.0.0.1:1"
                // Keep earlier pending sessions excluded from the next case.
                store.vault.put("owner", owner)
                store.holdUpload(dir)
            }
        }

    @Test
    fun canonicalAcknowledgedImportRecoversWithoutDuplicateRequest() = fixture { store, _, dirs ->
        val dir = File(store.root, uuid()).apply { mkdirs() }.also(dirs::add)
        File(dir, "source-import").writeText("Invented words")
        store.queueImport(dir, "invented.vtt", "text/vtt")
        val canonical = uuid()
        store.sync { _, _, _, _, _ -> JSONObject().put("id", canonical).toString() }
        atomic(File(dir, "session.json"), store.manifest(dir).put("uploaded", false).toString())
        store.sync { _, _, _, _, _ ->
            fail("Canonical import must not be sent twice")
            "{}"
        }
        assertTrue(store.manifest(dir).getBoolean("uploaded"))
        assertEquals(canonical, store.manifest(dir).getString("canonical_id"))
    }

    @Test
    fun failedHoldWriteBlocksAdmissionUntilExplicitSuccessfulHoldAndResume() =
        fixture { store, _, dirs ->
            val dir = store.create("Synthetic disk failure").also(dirs::add)
            store.close(dir, 0)
            val obstruction = File(dir, "session.json.tmp").apply { mkdirs() }
            assertThrows(Exception::class.java) { store.holdUpload(dir) }
            obstruction.delete()
            store.sync { _, _, _, _, _ ->
                fail("Failed Hold must fail closed")
                "{}"
            }
            assertFalse(store.manifest(dir).getBoolean("uploaded"))
            store.holdUpload(dir)
            store.resumeUpload(dir)
            store.sync { _, _, _, _, _ -> "{}" }
            assertTrue(store.manifest(dir).getBoolean("uploaded"))
        }

    @Test
    fun concurrentCloseDoesNotFinalizeUntilNewJobsAreAcknowledged() = fixture { store, _, dirs ->
        val dir = store.create("Synthetic concurrent close").also(dirs::add)
        var requests = 0
        store.sync { _, path, _, _, _ ->
            requests++
            assertFalse(path.endsWith("/finalize"))
            store.chunk(dir, "mic", 0, 100, AudioBytes.wav(ByteArray(3200)))
            store.close(dir, 100)
            "{}"
        }
        assertEquals(1, requests)
        assertFalse(store.manifest(dir).getBoolean("uploaded"))
        val paths = mutableListOf<String>()
        store.sync { _, path, _, _, _ ->
            paths.add(path)
            "{}"
        }
        assertEquals(2, paths.size)
        assertTrue(paths.last().endsWith("/finalize"))
        assertTrue(store.manifest(dir).getBoolean("uploaded"))
    }

    @Test
    fun serverDeletionOfAdmittedRequestPreservesHeldBytesUntilResume() = fixture { store, _, dirs ->
        val dir = store.create("Synthetic server deletion").also(dirs::add)
        store.close(dir, 0)
        store.sync { _, _, _, _, _ ->
            store.holdUpload(dir)
            throw ServerResponseException(410)
        }
        assertFalse(store.manifest(dir).optBoolean("deleted"))
        assertTrue(store.manifest(dir).getBoolean("upload_held"))
        assertTrue(dir.listFiles()!!.any { it.extension == "bin" })
        store.resumeUpload(dir)
        store.sync { _, _, _, _, _ -> throw ServerResponseException(410) }
        assertTrue(store.manifest(dir).getBoolean("deleted"))
        assertTrue(dir.listFiles()!!.all { it.name == "session.json" })
    }

    private fun fixture(test: (Store, String, MutableList<File>) -> Unit) {
        val store = Store.get(InstrumentationRegistry.getInstrumentation().targetContext)
        store.vault.clear()
        store.base = "https://127.0.0.1:1"
        val owner = uuid()
        store.vault.put("owner", owner)
        store.vault.put("token", "synthetic-offline-token")
        val dirs = mutableListOf<File>()
        try {
            test(store, owner, dirs)
        } finally {
            dirs.forEach { it.deleteRecursively() }
            store.vault.clear()
        }
    }

    @Test
    fun acknowledgedPayloadsArePurgedAndHistoryIsAccountScoped() = fixture { store, owner, dirs ->
        val dir = store.create("Private synthetic recording").also(dirs::add)
        store.chunk(dir, "mic", 0, 100, AudioBytes.wav(ByteArray(3200)))
        store.moment(dir, 9000, "Synthetic screen fact", true)
        store.close(dir, 100)
        assertEquals(9000, store.manifest(dir).getLong("duration_ms"))
        store.sync { _, _, _, _, _ -> "{}" }
        assertTrue(store.manifest(dir).getBoolean("uploaded"))
        assertFalse(dir.listFiles()!!.any { it.extension in listOf("bin", "job") })
        val ack = dir.listFiles()!!.first { it.extension == "ack" }
        val leftover = File(dir, JSONObject(ack.readText()).getString("body"))
        leftover.writeBytes(byteArrayOf(1, 2, 3))
        val pending = store.create("Pending synthetic recording").also(dirs::add)
        val pendingBody = pending.listFiles()!!.single { it.extension == "bin" }
        store.sweepAcknowledged()
        assertFalse("Acknowledged leftovers removed", leftover.exists())
        assertTrue("Pending bytes retained", pendingBody.exists())
        assertTrue(dir in store.visibleSessions())
        store.vault.put("owner", "other-owner")
        assertFalse(dir in store.visibleSessions())
        assertNull(store.meetingUrl(dir))
        store.vault.clear()
        assertTrue(store.visibleSessions().isEmpty())
        store.base = "https://another.invalid"
        store.vault.put("owner", owner)
        assertFalse(dir in store.visibleSessions())
    }

    @Test
    fun interruptedRecoveryIncludesAcknowledgedScreenAndPendingAudioBounds() =
        fixture { store, _, dirs ->
            val dir = store.create("Synthetic interrupted capture").also(dirs::add)
            store.moment(dir, 8500, "Screen-only invented detail", true)
            store.gap(dir, "screen", 9000, 10000, "Synthetic lock gap")
            store.sync { _, _, _, _, _ -> "{}" }
            assertFalse(dir.listFiles()!!.any { it.extension == "bin" })
            File(dir, "partial-mic.pcm").writeBytes(ByteArray(3200))
            atomic(
                File(dir, "partial-mic.json"),
                JSONObject().put("start_ms", 1000).put("seq", 0).put("track", "mic").toString(),
            )
            store.recoverInterrupted(dir)
            val m = store.manifest(dir)
            assertTrue(m.getBoolean("closed"))
            assertEquals(10000, m.getLong("duration_ms"))
            assertEquals(1, m.getInt("count_mic"))
            assertFalse(File(dir, "partial-mic.pcm").exists())
            var finalizedDuration = 0L
            store.sync { _, path, bytes, _, _ ->
                if (path.endsWith("/finalize"))
                    finalizedDuration = JSONObject(String(bytes!!)).getLong("duration_ms")
                "{}"
            }
            assertEquals(10000, finalizedDuration)
        }

    @Test
    fun serverDeletionDoesNotBlockAnotherSessionAndFailuresRetainPendingBytes() =
        fixture { store, _, dirs ->
            val deleted = store.create("Deleted synthetic session").also(dirs::add)
            val healthy = store.create("Healthy synthetic session").also(dirs::add)
            store.close(deleted, 0)
            store.close(healthy, 0)
            store.sync { _, path, _, _, _ ->
                if (path.contains(deleted.name)) throw ServerResponseException(410)
                "{}"
            }
            assertTrue(store.manifest(deleted).getBoolean("deleted"))
            assertEquals(listOf("session.json"), deleted.listFiles()!!.map { it.name })
            assertTrue(store.manifest(healthy).getBoolean("uploaded"))
            val failed = store.create("Retry synthetic session").also(dirs::add)
            assertThrows(IllegalStateException::class.java) {
                store.sync { _, _, _, _, _ -> throw ServerResponseException(503) }
            }
            assertTrue(failed.listFiles()!!.any { it.extension == "job" })
            assertTrue(failed.listFiles()!!.any { it.extension == "bin" })
        }

    @Test
    fun duplicateImportOpensCanonicalMeetingAndRemovesSourceCopy() = fixture { store, owner, dirs ->
        val dir = File(store.root, uuid()).apply { mkdirs() }.also(dirs::add)
        File(dir, "source-import")
            .writeText("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nInvented words\n")
        store.queueImport(dir, "synthetic.vtt", "text/vtt")
        val canonical = uuid()
        store.sync { _, _, _, _, _ ->
            JSONObject().put("id", canonical).put("duplicate", true).toString()
        }
        assertEquals("${store.base}/sessions/$canonical", store.meetingUrl(dir))
        assertTrue(store.manifest(dir).getBoolean("uploaded"))
        assertFalse(File(dir, "source-import").exists())
        assertFalse(dir.listFiles()!!.any { it.extension == "bin" })
    }

    @Test
    fun interruptedImportQueueCommitRecoversBeforeAcknowledgment() = fixture { store, owner, dirs ->
        val dir = File(store.root, uuid()).apply { mkdirs() }.also(dirs::add)
        File(dir, "source-import").writeText("Invented recovery payload")
        atomic(
            File(dir, "session.json"),
            JSONObject()
                .put("owner", owner)
                .put("server", store.base)
                .put("title", "Interrupted import")
                .put("is_import", true)
                .put("closed", true)
                .put("import_name", "synthetic.vtt")
                .put("import_mime", "text/vtt")
                .put("import_boundary", "recovered-boundary")
                .toString(),
        )
        val canonical = uuid()
        var sent = false
        store.sync { _, path, bytes, mime, _ ->
            assertEquals("/api/v1/import", path)
            assertTrue(String(bytes!!).contains("Invented recovery payload"))
            assertTrue(mime.contains("recovered-boundary"))
            sent = true
            JSONObject().put("id", canonical).toString()
        }
        assertTrue(sent)
        assertTrue(store.manifest(dir).getBoolean("uploaded"))
        assertEquals("${store.base}/sessions/$canonical", store.meetingUrl(dir))
        assertFalse(File(dir, "source-import").exists())
    }
}
