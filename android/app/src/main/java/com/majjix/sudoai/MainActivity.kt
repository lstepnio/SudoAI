package com.majjix.sudoai

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.media.projection.MediaProjectionManager
import android.net.ConnectivityManager
import android.net.Uri
import android.os.Bundle
import android.provider.OpenableColumns
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.semantics.*
import androidx.compose.ui.unit.dp
import java.io.File
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext

class MainActivity : ComponentActivity() {
    private lateinit var store: Store
    private var title by mutableStateOf("Meeting")
    private var mic by mutableStateOf(true)
    private var omi by mutableStateOf(false)
    private var playback by mutableStateOf(false)
    private var screen by mutableStateOf(false)
    private var message by mutableStateOf("")
    private var refresh by mutableStateOf(0)
    private var pendingImport: Uri? = null
    private var exportFile: File? = null
    private var pendingStart by mutableStateOf(false)
    private var confirmStart by mutableStateOf(false)
    private val startRequest = CaptureStartRequest()
    private var pendingStop by mutableStateOf(false)
    private var pendingPause by mutableStateOf<Boolean?>(null)
    private val permissions =
        registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { results ->
            if (!startRequest.pending) return@registerForActivityResult
            if (
                results
                    .filterKeys { it != Manifest.permission.POST_NOTIFICATIONS }
                    .values
                    .all { it }
            )
                consentProjection()
            else {
                pendingStart = false
                startRequest.cancel()
                message =
                    "Required permissions denied. Choose different sources or grant permissions in Settings."
            }
        }
    private val project =
        registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
            if (!startRequest.pending) return@registerForActivityResult
            if (result.resultCode == Activity.RESULT_OK && result.data != null)
                runCatching { startCapture(result.data) }
                    .onFailure {
                        pendingStart = false
                        startRequest.cancel()
                        showError(it)
                    }
            else {
                pendingStart = false
                startRequest.cancel()
                message = "Screen sharing declined. No session started."
            }
        }
    private val pick =
        registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
            uri?.let(::importFile)
        }
    private val export =
        registerForActivityResult(ActivityResultContracts.CreateDocument("audio/wav")) { uri ->
            val file = exportFile
            if (uri != null && file != null)
                store.executor.execute {
                    runCatching {
                            require(
                                file.parentFile?.let { it in store.visibleSessions() } == true
                            ) {
                                "This recording belongs to another sign-in"
                            }
                            contentResolver.openOutputStream(uri)!!.use { output ->
                                file.inputStream().use { it.copyTo(output) }
                            }
                        }
                        .onSuccess { runOnUiThread { message = "Local audio exported" } }
                        .onFailure { showError(it) }
                }
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge(
            statusBarStyle = SystemBarStyle.dark(android.graphics.Color.TRANSPARENT),
            navigationBarStyle = SystemBarStyle.dark(android.graphics.Color.TRANSPARENT),
        )
        pendingStop = savedInstanceState?.getBoolean("pending_stop") ?: false
        savedInstanceState?.let {
            title = it.getString("capture_title", "Meeting")
            mic = it.getBoolean("capture_mic", true)
            omi = it.getBoolean("capture_omi", false)
            playback = it.getBoolean("capture_playback", false)
            screen = it.getBoolean("capture_screen", false)
        }
        store = Store.get(this)
        scheduleUploads(this)
        store.executor.execute { runCatching { recoverInterrupted() }.onFailure { showError(it) } }
        handleIntent(intent)
        setContent {
            MaterialTheme(colorScheme = recorderColors()) {
                val focus = LocalFocusManager.current
                var history by rememberSaveable { mutableStateOf(false) }
                var seenReceipt by rememberSaveable { mutableStateOf<String?>(null) }
                var account by rememberSaveable { mutableStateOf(false) }
                var editServer by rememberSaveable { mutableStateOf(false) }
                var tick by remember { mutableIntStateOf(0) }
                var server by remember { mutableStateOf(store.base) }
                LaunchedEffect(Unit) {
                    while (true) {
                        delay(1000)
                        if (CaptureService.active) pendingStart = false
                        if (!CaptureService.active) {
                            pendingStop = false
                            pendingPause = null
                            if (CaptureService.snapshot.startsWith("Capture could not start"))
                                pendingStart = false
                        }
                        pendingPause?.let { expectedPaused ->
                            if (
                                CaptureService.snapshot.startsWith(
                                    if (expectedPaused) "Paused" else "Recording"
                                )
                            )
                                pendingPause = null
                        }
                        tick++
                    }
                }
                val active = CaptureService.active || pendingStart || pendingStop
                // Poll the foreground service while this screen is visible. Only read history on
                // its tab.
                val owner = remember(tick, refresh) { store.owner }
                val rawStatus = CaptureService.snapshot
                val status =
                    if (
                        CaptureService.snapshotOwner == owner &&
                            CaptureService.snapshotServer == store.base ||
                            rawStatus.startsWith("Capture could not start")
                    )
                        rawStatus
                    else "Ready"
                val receipt =
                    CaptureService.lastSavedId.takeIf {
                        owner != null && status.startsWith("Saved")
                    }
                LaunchedEffect(receipt) {
                    if (receipt != null && receipt != seenReceipt) {
                        seenReceipt = receipt
                        history = true
                        account = false
                    }
                }
                var bookmarkNote by
                    rememberSaveable(CaptureService.activeId, owner) { mutableStateOf("") }
                val sources =
                    listOfNotNull(
                        "Phone microphone".takeIf { mic },
                        "Omi microphone".takeIf { omi },
                        "App audio".takeIf { playback },
                        "Screen moments".takeIf { screen },
                    )
                LaunchedEffect(owner) { account = false }

                if (confirmStart) {
                    AlertDialog(
                        onDismissRequest = { confirmStart = false },
                        title = { Text("Start recording?") },
                        text = {
                            Text(
                                "Record \"${title.ifBlank { "Meeting" }}\" using ${sources.joinToString(", ")}? Make sure everyone involved has consented."
                            )
                        },
                        confirmButton = {
                            TextButton(
                                onClick = {
                                    confirmStart = false
                                    android.util.Log.i(
                                        "SudoAICapture",
                                        "start_confirmed activity=${System.identityHashCode(this@MainActivity)}",
                                    )
                                    requestStart()
                                }
                            ) {
                                Text("Start recording")
                            }
                        },
                        dismissButton = {
                            TextButton(onClick = { confirmStart = false }) { Text("Cancel") }
                        },
                    )
                }
                Surface(Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
                    Column(Modifier.systemBarsPadding().imePadding()) {
                        Row(
                            Modifier.fillMaxWidth()
                                .background(MaterialTheme.colorScheme.surface)
                                .padding(horizontal = 20.dp, vertical = 8.dp),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            RecordMark()
                            Spacer(Modifier.width(10.dp))
                            Text(
                                "SudoAI · Field Recorder",
                                Modifier.weight(1f),
                                style = MaterialTheme.typography.titleLarge,
                                color = MaterialTheme.colorScheme.onSurface,
                            )
                            if (owner != null)
                                TextButton(onClick = { account = !account }) {
                                    Text(if (account) "Close account" else "Account")
                                }
                        }
                        if (owner != null && !account) {
                            TabRow(selectedTabIndex = if (history) 1 else 0) {
                                Tab(
                                    selected = !history,
                                    onClick = { history = false },
                                    text = { Text("Recorder") },
                                )
                                Tab(
                                    selected = history,
                                    onClick = { history = true },
                                    text = { Text("Local history") },
                                )
                            }
                        }
                        key(owner, account, history) {
                            val scroll = rememberScrollState()
                            LaunchedEffect(message) { if (message.isNotBlank()) scroll.scrollTo(0) }
                            Column(
                                Modifier.weight(1f)
                                    .fillMaxWidth()
                                    .verticalScroll(scroll)
                                    .padding(20.dp),
                                verticalArrangement = Arrangement.spacedBy(14.dp),
                            ) {
                                if (message.isNotBlank()) {
                                    Text(
                                        message,
                                        Modifier.semantics { liveRegion = LiveRegionMode.Polite },
                                    )
                                    if (message.startsWith("Required permissions denied")) {
                                        OutlinedButton(
                                            onClick = {
                                                startActivity(
                                                    Intent(
                                                        Settings
                                                            .ACTION_APPLICATION_DETAILS_SETTINGS,
                                                        Uri.parse("package:" + packageName),
                                                    )
                                                )
                                            }
                                        ) {
                                            Text("Open app settings")
                                        }
                                    }
                                }
                                if (owner == null) {
                                    PageTitle("Sign in to record")
                                    Text(
                                        "Record on this phone and find your meetings in your private library."
                                    )
                                    Button(
                                        onClick = {
                                            runCatching {
                                                    store.base = server
                                                    browser(store.authStart())
                                                }
                                                .onFailure(::showError)
                                        }
                                    ) {
                                        Text("Sign in with browser")
                                    }
                                    TextButton(onClick = { editServer = !editServer }) {
                                        Text("Service settings")
                                    }
                                    if (editServer) {
                                        OutlinedTextField(
                                            server,
                                            { server = it },
                                            label = { Text("HTTPS service") },
                                            singleLine = true,
                                            modifier = Modifier.fillMaxWidth(),
                                        )
                                    }
                                } else if (account) {
                                    PageTitle("Your account")
                                    Text(store.vault.get("name").orEmpty().ifBlank { owner })
                                    Text(store.base)
                                    Button(onClick = { browser(store.base) }) {
                                        Text("Open meeting library")
                                    }
                                    OutlinedButton(
                                        enabled = !active,
                                        onClick = { browser(store.authStart()) },
                                    ) {
                                        Text("Sign in again")
                                    }
                                    TextButton(
                                        enabled = !active,
                                        onClick = {
                                            store.executor.execute {
                                                runCatching { store.revoke() }
                                                    .onSuccess {
                                                        runOnUiThread {
                                                            refresh++
                                                            message = store.status
                                                        }
                                                    }
                                                    .onFailure(::showError)
                                            }
                                        },
                                    ) {
                                        Text("Revoke sign-in")
                                    }
                                    TextButton(
                                        enabled = !active,
                                        onClick = {
                                            store.vault.clear()
                                            refresh++
                                            message =
                                                "Forgot sign-in on this phone. The server token is still valid."
                                        },
                                    ) {
                                        Text("Forget local sign-in")
                                    }
                                } else if (history) {
                                    val origin = store.base
                                    val sessions by
                                        produceState<List<LocalRecording>?>(
                                            null,
                                            owner,
                                            origin,
                                            refresh,
                                        ) {
                                            do {
                                                value =
                                                    withContext(Dispatchers.IO) {
                                                        store.readHistory(owner, origin)
                                                    }
                                                delay(1500)
                                            } while (true)
                                        }
                                    val uploaded = sessions.orEmpty().mapNotNull { it.uploadedId }
                                    var remote by
                                        remember(owner, origin, uploaded) {
                                            mutableStateOf(emptyMap<String, String>())
                                        }
                                    LaunchedEffect(owner, origin, uploaded, refresh) {
                                        do {
                                            remote =
                                                withContext(Dispatchers.IO) {
                                                    runCatching {
                                                            store.meetingStates(
                                                                owner,
                                                                origin,
                                                                uploaded,
                                                            )
                                                        }
                                                        .getOrDefault(emptyMap())
                                                }
                                            if ("processing" !in remote.values) break
                                            delay(30_000)
                                        } while (true)
                                    }
                                    PageTitle("Local history")
                                    Text(
                                        "New recordings upload automatically. You can hold a saved recording here."
                                    )
                                    val offline =
                                        getSystemService(ConnectivityManager::class.java)
                                            .activeNetwork == null
                                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                        OutlinedButton(
                                            onClick = {
                                                pick.launch(
                                                    arrayOf(
                                                        "audio/*",
                                                        "text/vtt",
                                                        "text/plain",
                                                        "application/octet-stream",
                                                    )
                                                )
                                            }
                                        ) {
                                            Text("Import file")
                                        }
                                        OutlinedButton(
                                            onClick = {
                                                store.executor.execute {
                                                    runCatching { store.sync() }
                                                        .onFailure(::showError)
                                                    runOnUiThread { refresh++ }
                                                }
                                            }
                                        ) {
                                            Text("Sync now")
                                        }
                                    }
                                    if (sessions?.isEmpty() == true)
                                        Text(
                                            "Recordings saved to this account on this phone appear here."
                                        )
                                    for (row in sessions.orEmpty()) key(row.dir.name) {
                                        RecordingCard(
                                            row,
                                            row.dir.name == receipt,
                                            remote[row.uploadedId],
                                            status.takeIf {
                                                CaptureService.activeId == row.dir.name
                                            },
                                            offline,
                                            store.uploadingId == row.dir.name,
                                            store.uploadIssues[row.dir.name],
                                            onHold = {
                                                store.controlExecutor.execute {
                                                    runCatching { store.holdUpload(row.dir) }
                                                        .onFailure(::showError)
                                                    runOnUiThread { refresh++ }
                                                }
                                            },
                                            onResume = {
                                                store.executor.execute {
                                                    runCatching {
                                                            store.resumeUpload(row.dir)
                                                            store.sync()
                                                        }
                                                        .onFailure(::showError)
                                                    runOnUiThread { refresh++ }
                                                }
                                            },
                                            onOpen = { store.meetingUrl(row.dir)?.let(::browser) },
                                            onExport = { file ->
                                                exportFile = file
                                                export.launch(
                                                    row.title +
                                                        "-" +
                                                        file.nameWithoutExtension +
                                                        ".wav"
                                                )
                                            },
                                            onSignIn =
                                                if (active) null
                                                else {
                                                    { browser(store.authStart()) }
                                                },
                                        )
                                    }
                                } else {
                                    val saving = pendingStop || status.startsWith("Saving")
                                    val captureState =
                                        when {
                                            saving -> "Saving recording"
                                            pendingStart -> "Starting recording"
                                            status.startsWith("Paused") -> "Paused"
                                            active -> "Recording"
                                            else -> "New recording"
                                        }
                                    val clock =
                                        if (
                                            status.startsWith("Recording ·") ||
                                                status.startsWith("Paused ·")
                                        )
                                            status.substringBefore('\n').substringAfter(" · ")
                                        else "00:00"
                                    val recordingTitle =
                                        remember(CaptureService.activeId, owner, store.base) {
                                            CaptureService.activeId
                                                ?.takeIf {
                                                    CaptureService.snapshotOwner == owner &&
                                                        CaptureService.snapshotServer == store.base
                                                }
                                                ?.let { id ->
                                                    runCatching {
                                                            store
                                                                .manifest(File(store.root, id))
                                                                .getString("title")
                                                        }
                                                        .getOrNull()
                                                }
                                        }
                                    RecorderDisplay(captureState, recordingTitle, clock)
                                    if (!active) {
                                        if (status != "Ready") {
                                            StateLabel(status)
                                            if (
                                                status.startsWith("Saved") ||
                                                    status.startsWith("Stopped")
                                            ) {
                                                TextButton(onClick = { history = true }) {
                                                    Text("View in local history")
                                                }
                                            }
                                        }
                                        OutlinedTextField(
                                            title,
                                            { title = it },
                                            label = { Text("Meeting title") },
                                            singleLine = true,
                                            modifier = Modifier.fillMaxWidth(),
                                        )
                                    }
                                    // Starting always requires a separate confirmation, even after
                                    // a repeated Stop tap.
                                    if (active) {
                                        Text(
                                            "Capture sources",
                                            Modifier.semantics { heading() },
                                            style = MaterialTheme.typography.titleMedium,
                                        )
                                        if (
                                            CaptureService.snapshotOwner == owner &&
                                                CaptureService.snapshotServer == store.base
                                        ) {
                                            CaptureService.sourceReadings.forEach { row ->
                                                AudioSourceRow(row.label, row.status, row.bars)
                                            }
                                            OutlinedTextField(
                                                bookmarkNote,
                                                { bookmarkNote = it.take(300) },
                                                label = { Text("Bookmark note (optional)") },
                                                singleLine = true,
                                                modifier = Modifier.fillMaxWidth(),
                                            )
                                            CaptureService.lastBookmark?.let {
                                                Text(
                                                    it,
                                                    Modifier.semantics {
                                                        liveRegion = LiveRegionMode.Polite
                                                    },
                                                )
                                            }
                                        }
                                        if (
                                            status.lines().any {
                                                it.startsWith("Omi microphone")
                                            } || omi
                                        ) {
                                            OutlinedButton(onClick = { command("connect") }) {
                                                Text("Connect Omi")
                                            }
                                            TextButton(onClick = { command("disconnect") }) {
                                                Text("Disconnect Omi")
                                            }
                                        }
                                    } else {
                                        Text(
                                            "Capture sources",
                                            Modifier.semantics { heading() },
                                            style = MaterialTheme.typography.titleMedium,
                                        )
                                        OutlinedCard(Modifier.fillMaxWidth()) {
                                            Source(
                                                "Phone microphone",
                                                "Room audio and audible speakerphone.",
                                                mic,
                                            ) {
                                                mic = it
                                            }
                                            HorizontalDivider()
                                            Source(
                                                "Omi microphone",
                                                "Connect a nearby Omi over Bluetooth.",
                                                omi,
                                            ) {
                                                omi = it
                                            }
                                            HorizontalDivider()
                                            Source(
                                                "App audio",
                                                "Media from supported apps. Call audio is unavailable.",
                                                playback,
                                            ) {
                                                playback = it
                                            }
                                            HorizontalDivider()
                                            Source(
                                                "Screen moments",
                                                "Save changed screen text and images. Android asks before sharing.",
                                                screen,
                                            ) {
                                                screen = it
                                            }
                                        }
                                    }
                                }
                                Spacer(Modifier.height(8.dp))
                            }
                        }
                        if (owner != null && active && !account) {
                            HorizontalDivider()
                            FlowRow(
                                Modifier.fillMaxWidth()
                                    .padding(horizontal = 12.dp, vertical = 6.dp),
                                horizontalArrangement = Arrangement.spacedBy(6.dp),
                            ) {
                                Button(
                                    enabled =
                                        CaptureService.active &&
                                            !pendingStop &&
                                            pendingPause == null,
                                    onClick = { command("pause") },
                                ) {
                                    Text(if (status.startsWith("Paused")) "Resume" else "Pause")
                                }
                                OutlinedButton(
                                    enabled = CaptureService.active && !pendingStop,
                                    onClick = {
                                        focus.clearFocus()
                                        command("bookmark", bookmarkNote)
                                        bookmarkNote = ""
                                    },
                                ) {
                                    Text("Bookmark")
                                }
                                OutlinedButton(
                                    enabled = CaptureService.active && !pendingStop,
                                    onClick = { command("stop") },
                                ) {
                                    Text("Stop & save")
                                }
                            }
                        }
                        if (owner != null && !history && !account && !active) {
                            HorizontalDivider()
                            Button(
                                enabled = sources.isNotEmpty() && !confirmStart,
                                onClick = {
                                    focus.clearFocus()
                                    confirmStart = true
                                },
                                modifier =
                                    Modifier.fillMaxWidth()
                                        .padding(horizontal = 20.dp, vertical = 10.dp)
                                        .heightIn(min = 48.dp),
                            ) {
                                Text("Start recording")
                            }
                        }
                    }
                }
            }
        }
    }

    @Composable
    private fun Source(
        name: String,
        description: String,
        checked: Boolean,
        onChange: (Boolean) -> Unit,
    ) {
        Row(
            Modifier.fillMaxWidth()
                .toggleable(checked, role = Role.Checkbox, onValueChange = onChange)
                .heightIn(min = 56.dp)
                .padding(14.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Column(Modifier.weight(1f)) {
                Text(name, style = MaterialTheme.typography.titleSmall)
                Text(
                    description,
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
            Checkbox(checked, onCheckedChange = null)
        }
    }

    private fun requestStart() {
        if (CaptureService.active || pendingStart || pendingStop) return
        if (!startRequest.begin()) return
        pendingStart = true
        runCatching { requestStartPermissions() }
            .onFailure {
                pendingStart = false
                startRequest.cancel()
                showError(it)
            }
    }

    private fun requestStartPermissions() {
        val needed = mutableListOf<String>()
        if (mic || playback) needed += Manifest.permission.RECORD_AUDIO
        if (omi)
            needed +=
                listOf(Manifest.permission.BLUETOOTH_CONNECT, Manifest.permission.BLUETOOTH_SCAN)
        // Notifications are optional for capture; Android still surfaces the foreground service.
        if (
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) !=
                PackageManager.PERMISSION_GRANTED
        )
            needed += Manifest.permission.POST_NOTIFICATIONS
        val missing = needed.filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
        if (missing.isEmpty()) consentProjection() else permissions.launch(missing.toTypedArray())
    }

    private fun consentProjection() {
        if (!startRequest.pending || CaptureService.active || pendingStop) return
        runCatching {
                if (screen || playback)
                    project.launch(
                        getSystemService(MediaProjectionManager::class.java)
                            .createScreenCaptureIntent()
                    )
                else startCapture(null)
            }
            .onFailure {
                pendingStart = false
                startRequest.cancel()
                showError(it)
            }
    }

    private fun startCapture(data: Intent?) {
        if (!startRequest.consume(canStart = !pendingStop && !CaptureService.active)) return
        val i =
            Intent(this, CaptureService::class.java)
                .setAction("start")
                .putExtra("title", title)
                .putExtra("mic", mic)
                .putExtra("omi", omi)
                .putExtra("playback", playback)
                .putExtra("screen", screen)
        if (data != null) i.putExtra("projection", data)
        i.putExtra(CaptureStartAuthorization.EXTRA, CaptureStartAuthorization.process.issue())
        try {
            startForegroundService(i)
        } catch (e: Exception) {
            CaptureStartAuthorization.process.cancel()
            pendingStart = false
            throw e
        }
        message = ""
    }

    private fun command(action: String, note: String? = null) {
        if (!CaptureService.active || pendingStop) return
        if (action == "stop") {
            pendingStop = true
            pendingStart = false
            startRequest.cancel()
        }
        if (action == "pause") {
            if (pendingPause != null) return
            pendingPause = !CaptureService.snapshot.startsWith("Paused")
        }
        runCatching {
                startService(
                    Intent(this, CaptureService::class.java)
                        .setAction(action)
                        .putExtra("note", note)
                )
            }
            .onFailure {
                if (action == "stop") pendingStop = false
                if (action == "pause") pendingPause = null
                showError(it)
            }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        outState.putBoolean("pending_stop", pendingStop)
        outState.putString("capture_title", title)
        outState.putBoolean("capture_mic", mic)
        outState.putBoolean("capture_omi", omi)
        outState.putBoolean("capture_playback", playback)
        outState.putBoolean("capture_screen", screen)
        super.onSaveInstanceState(outState)
    }

    private fun browser(url: String) {
        startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
    }

    private fun showError(e: Throwable) {
        runOnUiThread {
            message = e.message ?: "Operation failed; local data retained"
            refresh++
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIntent(intent)
    }

    private fun handleIntent(intent: Intent) {
        val uri = intent.data
        if (uri?.scheme == "sudoai" && uri.host == "auth" && uri.path == "/callback") {
            val code = uri.getQueryParameter("code")
            val state = uri.getQueryParameter("state")
            if (code != null && state != null)
                store.executor.execute {
                    runCatching {
                            store.exchange(code, state)
                            store.sync()
                        }
                        .onSuccess {
                            runOnUiThread {
                                message = "Signed in"
                                refresh++
                                pendingImport?.let {
                                    pendingImport = null
                                    importFile(it)
                                }
                            }
                        }
                        .onFailure(::showError)
                }
            else message = "Sign-in did not return a code"
        }
        if (intent.action == Intent.ACTION_SEND)
            intent.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)?.let(::importFile)
    }

    private fun importFile(uri: Uri) {
        if (store.owner == null) {
            pendingImport = uri
            message = "Sign in to import this file"
            return
        }
        store.executor.execute {
            var importDirectory: File? = null
            runCatching {
                    val name =
                        contentResolver
                            .query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)
                            ?.use { if (it.moveToFirst()) it.getString(0) else null }
                            ?: "Imported recording"
                    val mime =
                        contentResolver.getType(uri)
                            ?: if (name.endsWith(".vtt", true)) "text/vtt"
                            else "application/octet-stream"
                    require(mime.startsWith("audio/") || name.endsWith(".vtt", true)) {
                        "Choose an audio file or .vtt transcript"
                    }
                    val dir = File(store.root, uuid()).apply { mkdirs() }
                    importDirectory = dir
                    val local = File(dir, "source-import")
                    contentResolver.openInputStream(uri)!!.use { input ->
                        local.outputStream().use { output ->
                            val buffer = ByteArray(65536)
                            var total = 0L
                            while (true) {
                                val n = input.read(buffer)
                                if (n < 0) break
                                total += n
                                require(total <= 64 * 1024 * 1024) {
                                    "Pilot import limit is 64 MiB; split larger files first"
                                }
                                output.write(buffer, 0, n)
                            }
                        }
                    }
                    store.queueImport(dir, name, mime)
                    runOnUiThread { message = "Import saved locally; upload queued" }
                    scheduleUploads(this)
                    store.sync()
                }
                .onSuccess {
                    runOnUiThread {
                        refresh++
                        message =
                            if (
                                importDirectory?.let {
                                    store.manifest(it).optBoolean("uploaded")
                                } == true
                            )
                                "Uploaded. Open the meeting from Local history."
                            else "Import saved on this phone."
                    }
                }
                .onFailure { error ->
                    importDirectory
                        ?.takeIf { !File(it, "session.json").exists() }
                        ?.deleteRecursively()
                    showError(error)
                }
        }
    }

    private fun recoverInterrupted() {
        store.sweepAcknowledged()
        if (CaptureService.active) return
        store.sessions().forEach { store.recoverInterrupted(it) }
    }
}
