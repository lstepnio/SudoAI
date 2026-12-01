package com.majjix.sudoai

import android.content.Intent
import android.graphics.Bitmap
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import java.io.File
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class RecorderJourneyTest {
    @get:Rule val compose = createEmptyComposeRule()
    private val instrumentation = InstrumentationRegistry.getInstrumentation()

    private fun screenshot(name: String) {
        if (InstrumentationRegistry.getArguments().getString("screenshots") != "true") return
        compose.waitForIdle()
        val bitmap = instrumentation.uiAutomation.takeScreenshot()
        File(instrumentation.targetContext.cacheDir, "design-$name.png").outputStream().use {
            bitmap.compress(Bitmap.CompressFormat.PNG, 100, it)
        }
        bitmap.recycle()
    }

    @Test
    fun saveAndRecoverFromRecorderAndHistory() {
        check(android.os.Build.FINGERPRINT.startsWith("google/sdk"))
        val ctx = instrumentation.targetContext
        val store = Store.get(ctx)
        store.vault.clear()
        store.base = "https://127.0.0.1:1"
        for (p in listOf("BLUETOOTH_CONNECT", "BLUETOOTH_SCAN", "POST_NOTIFICATIONS")) {
            instrumentation.uiAutomation
                .executeShellCommand("pm grant " + ctx.packageName + " android.permission." + p)
                .close()
        }
        val activity =
            instrumentation.startActivitySync(
                Intent(ctx, MainActivity::class.java)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
            )
        val owner = uuid()
        val testDirs = mutableListOf<File>()
        try {
            compose.onNodeWithText("Sign in with browser").assertIsDisplayed()
            screenshot("signin")
            store.vault.put("owner", owner)
            store.vault.put("name", "Studio account")
            compose.waitUntil(5_000) {
                compose.onAllNodesWithText("New recording").fetchSemanticsNodes().isNotEmpty()
            }
            if (InstrumentationRegistry.getArguments().getString("deny_microphone") == "true") {
                compose.onNodeWithText("Start recording").performClick()
                compose
                    .onNode(hasText("Start recording") and hasAnyAncestor(isDialog()))
                    .performClick()
                val automation = instrumentation.uiAutomation
                compose.waitUntil(8_000) {
                    val deny =
                        automation.rootInActiveWindow
                            ?.findAccessibilityNodeInfosByViewId(
                                "com.android.permissioncontroller:id/permission_deny_button"
                            )
                            ?.firstOrNull()
                    deny?.performAction(
                        android.view.accessibility.AccessibilityNodeInfo.ACTION_CLICK
                    ) == true
                }
                compose.waitUntil(6_000) {
                    compose
                        .onAllNodesWithText("Open app settings")
                        .fetchSemanticsNodes()
                        .isNotEmpty()
                }
                compose.onNodeWithText("Open app settings").assertIsDisplayed()
                assertFalse(CaptureService.active)
            }
            val source = compose.onNode(isToggleable() and hasText("Phone microphone"))
            source.performScrollTo().assertIsOn().performClick().assertIsOff()
            compose
                .onNode(isToggleable() and hasText("Omi microphone"))
                .performScrollTo()
                .performClick()
                .assertIsOn()
            compose
                .onNodeWithText("Meeting title")
                .performScrollTo()
                .performTextReplacement("Studio design review")
            screenshot("recorder")
            compose.onNodeWithText("Start recording").performClick()
            compose.onNodeWithText("Start recording?").assertIsDisplayed()
            compose.onNode(hasText("Start recording") and hasAnyAncestor(isDialog())).performClick()
            compose.waitUntil(10_000) { CaptureService.active && CaptureService.activeId != null }
            val dir = File(store.root, requireNotNull(CaptureService.activeId))
            testDirs.add(dir)
            compose.waitUntil(6_000) {
                compose
                    .onAllNodes(hasText("Pause") and isEnabled())
                    .fetchSemanticsNodes()
                    .isNotEmpty()
            }
            compose.onNodeWithText("Pause").performClick()
            compose.waitUntil(6_000) {
                compose
                    .onAllNodes(hasText("Resume") and isEnabled())
                    .fetchSemanticsNodes()
                    .isNotEmpty()
            }
            compose
                .onNodeWithText("Bookmark note (optional)")
                .performScrollTo()
                .performTextReplacement("Brass finish")
            compose.onNodeWithText("Bookmark").performClick()
            compose.waitUntil(6_000) {
                CaptureService.lastBookmark?.endsWith("Brass finish") == true
            }
            compose.onAllNodesWithText("Paused").onFirst().performScrollTo()

            compose.waitUntil(5_000) {
                val insets = activity.window.decorView.rootWindowInsets
                insets != null && !insets.isVisible(android.view.WindowInsets.Type.ime())
            }
            compose.onNodeWithText("Stop & save").assertIsDisplayed()
            screenshot("paused")
            compose.onNodeWithText("Resume").performClick()
            compose.onNodeWithText("Stop & save").performClick()
            compose.waitUntil(10_000) {
                !CaptureService.active && store.manifest(dir).optBoolean("closed")
            }
            compose.waitUntil(6_000) {
                compose.onAllNodesWithText("Recording saved").fetchSemanticsNodes().isNotEmpty()
            }
            compose.onNodeWithText("Hold upload").performScrollTo().performClick()
            compose.waitUntil(5_000) { store.manifest(dir).optBoolean("upload_held") }
            compose.waitUntil(5_000) {
                compose
                    .onAllNodesWithText("Saved on this phone · Upload on hold")
                    .fetchSemanticsNodes()
                    .isNotEmpty()
            }
            screenshot("history")
            compose.onNodeWithText("Resume upload").performClick()
            compose.waitUntil(5_000) { !store.manifest(dir).optBoolean("upload_held") }
            assertTrue(dir.listFiles()!!.any { it.extension == "job" })
        } finally {
            if (CaptureService.active) {
                ctx.startService(Intent(ctx, CaptureService::class.java).setAction("stop"))
                compose.waitUntil(10_000) { !CaptureService.active }
            }
            instrumentation.runOnMainSync { activity.finish() }
            instrumentation.waitForIdleSync()
            testDirs.forEach { it.deleteRecursively() }
            store.vault.clear()
        }
    }
}
