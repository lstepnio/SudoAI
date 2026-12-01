package com.majjix.sudoai

import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import java.io.File

internal data class LocalRecording(
    val dir: File,
    val title: String,
    val started: String,
    val durationMs: Long,
    val closed: Boolean,
    val held: Boolean,
    val deleted: Boolean,
    val uploadedId: String?,
    val recovered: Boolean,
    val audio: File?,
    val pending: Int,
)

internal fun Store.readHistory(owner: String, server: String): List<LocalRecording> =
    visibleSessions()
        .mapNotNull { dir ->
            val m = runCatching { manifest(dir) }.getOrNull() ?: return@mapNotNull null
            if (m.optString("owner") != owner || m.optString("server") != server)
                return@mapNotNull null
            val uploaded = m.optBoolean("uploaded") && !m.optBoolean("deleted")
            val id =
                if (m.optBoolean("is_import")) m.optString("canonical_id").ifBlank { null }
                else dir.name
            val files = dir.listFiles().orEmpty()
            LocalRecording(
                dir,
                m.optString("title"),
                m.optString("started_at"),
                m.optLong("duration_ms"),
                m.optBoolean("closed"),
                m.optBoolean("upload_held"),
                m.optBoolean("deleted"),
                id.takeIf { uploaded },
                m.optBoolean("recovered"),
                files
                    .filter { it.name.startsWith("200-") && it.extension == "bin" }
                    .minByOrNull { it.name },
                files.count { it.extension == "job" },
            )
        }
        .sortedByDescending { it.started }

@Composable
internal fun RecordingCard(
    row: LocalRecording,
    justSaved: Boolean,
    remoteState: String?,
    captureStatus: String?,
    offline: Boolean,
    uploading: Boolean,
    issue: String?,
    onHold: () -> Unit,
    onResume: () -> Unit,
    onOpen: () -> Unit,
    onExport: (File) -> Unit,
    onSignIn: (() -> Unit)?,
) {
    OutlinedCard(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            if (justSaved)
                Text(
                    "Recording saved",
                    color = MaterialTheme.colorScheme.primary,
                    style = MaterialTheme.typography.titleMedium,
                )
            val duration = android.text.format.DateUtils.formatElapsedTime(row.durationMs / 1000)
            Text(
                formatDate(row.started) +
                    (if (row.closed && row.durationMs > 0) " · " + duration else ""),
                style = MaterialTheme.typography.bodySmall,
            )
            Text(row.title, style = MaterialTheme.typography.titleMedium)
            val state =
                when {
                    row.deleted -> "Deleted from library"
                    row.uploadedId != null ->
                        when (remoteState) {
                            "ready" -> "Ready in library"
                            "processing" -> "Uploaded · Processing"
                            "failed" -> "Processing needs attention"
                            else -> "Uploaded"
                        }
                    captureStatus != null -> captureStatus.lineSequence().first()
                    !row.closed -> "Checking local recording"
                    row.held -> "Saved on this phone · Upload on hold"
                    uploading -> "Uploading"
                    issue == "Sign in again to upload" -> issue
                    offline -> "Offline · Saved on this phone"
                    issue != null -> issue
                    else -> "Saved on this phone · Waiting to upload"
                }
            StateLabel(state)
            if (row.recovered)
                Text("Recovered after interruption", style = MaterialTheme.typography.bodySmall)
            if (row.uploadedId != null) TextButton(onClick = onOpen) { Text("Open meeting") }
            if (issue == "Sign in again to upload" && onSignIn != null) {
                TextButton(onClick = onSignIn) { Text("Sign in again") }
            }
            if (row.closed && !row.deleted && row.uploadedId == null && captureStatus == null) {
                // Separate targets keep a repeated Hold tap from releasing the recording.
                FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    TextButton(onClick = onHold, enabled = !row.held) { Text("Hold upload") }
                    TextButton(onClick = onResume, enabled = row.held) { Text("Resume upload") }
                }
            }
            var expanded by rememberSaveable(row.dir.name) { mutableStateOf(false) }
            TextButton(onClick = { expanded = !expanded }) {
                Text(if (expanded) "Hide recording details" else "Recording details")
            }
            if (expanded) {
                Text(row.dir.name, style = MaterialTheme.typography.bodySmall)
                Text(row.started, style = MaterialTheme.typography.bodySmall)
                Text(
                    "${row.pending} upload items pending",
                    style = MaterialTheme.typography.bodySmall,
                )
            }
            row.audio?.let { file ->
                TextButton(onClick = { onExport(file) }) { Text("Export first audio segment") }
            }
        }
    }
}
