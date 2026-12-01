import AppKit
import CoreAudio
import SudoCore
import SwiftUI

struct VoiceReference: Decodable, Identifiable {
  let id: String
  let name: String
  let available: Int
}

final class CaptureSink: @unchecked Sendable {
  let store: CaptureStore
  private let queue = DispatchQueue(label: "com.majjix.sudoai.spool", qos: .utility)
  private var id: UUID?
  private var origin = 0.0
  private var paused = false
  private var acceptAfter = 0.0
  private let clock: () -> Double
  var failure: ((String) -> Void)?
  init(
    store: CaptureStore, clock: @escaping () -> Double = { ProcessInfo.processInfo.systemUptime }
  ) {
    self.store = store
    self.clock = clock
  }
  @discardableResult func configure(id: UUID?, origin: Double, paused: Bool) -> Double {
    queue.sync {
      let boundary = clock()
      guard boundary.isFinite, origin.isFinite, origin >= 0, boundary >= origin else {
        self.id = nil
        self.paused = true
        return 0
      }
      self.id = id
      self.origin = origin
      self.paused = paused
      self.acceptAfter = boundary
      return boundary
    }
  }
  func receive(_ pcm: [Int16], rate: Int, track: String, endedAt: Double? = nil) {
    guard rate > 0, !pcm.isEmpty else { return }
    let now = endedAt ?? clock()
    guard now.isFinite else { return }
    queue.async {
      guard let id = self.id, !self.paused, now > self.acceptAfter else { return }
      let began = now - Double(pcm.count) / Double(rate)
      // The first delivered buffer can span a resume boundary. Discard its paused
      // prefix rather than backdating those samples into the saved pause gap.
      let prefix = max(0, (self.acceptAfter - began) * Double(rate))
      guard prefix.isFinite, prefix < Double(pcm.count) else { return }
      let skipped = min(pcm.count, Int(ceil(prefix)))
      guard skipped < pcm.count else { return }
      let start = max(self.acceptAfter, began + Double(skipped) / Double(rate))
      let relative = max(0, (start - self.origin) * 1000)
      guard relative.isFinite, relative < Double(Int.max) else { return }
      let at = Int(relative)
      let samples = skipped == 0 ? pcm : Array(pcm.dropFirst(skipped))
      do { try self.store.append(id, track: track, pcm: samples, rate: rate, at: at) } catch {
        self.id = nil
        self.paused = true
        self.failure?(
          "Local storage failed: \(error.localizedDescription). Stop capture and check free space.")
      }
    }
  }
  func drain() { queue.sync {} }
}
@MainActor final class Model: ObservableObject {
  let auth: Auth
  let store: CaptureStore
  let sink: CaptureSink
  let uploader: Uploader
  private let mic = AudioInput()
  private let teams = TeamsTap()
  private let screen = ScreenMoments()
  private let omi = Omi()
  @Published var session: UUID?
  @Published var paused = false
  @Published var title = "Meeting"
  @Published var holdNewUploads = true
  @Published var liveTranscription = false
  @Published var separateSpeakers = false
  @Published var liveDraft = ""
  @Published var voiceReferences: [VoiceReference] = []
  @Published var selectedVoiceProfiles: Set<String> = []
  @Published var voiceReuseConsent = false
  @Published var micEnabled = true
  @Published var teamsEnabled = false
  @Published var omiEnabled = false
  @Published var screenEnabled = false
  @Published var devices: [Microphone] = []
  @Published var selectedMic: AudioObjectID = 0
  @Published var status = "Ready"
  @Published var screenStatus = "Off; choose a window or display to opt in"
  @Published var omiStatus = "Released"
  @Published var omiDevices: [OmiDevice] = []
  @Published var states: [String: String] = [:]
  @Published var levels: [String: Double] = [:]
  @Published var lastSavedID: UUID?
  @Published var lastBookmark: String?
  @Published var showHistory = false
  @Published var history: [Session] = []
  @Published var syncStatus = ""
  @Published var uploadingID: UUID?
  @Published var uploadIssues: [UUID: String] = [:]
  @Published var elapsed = 0
  @Published private var transition = CaptureTransition()
  var busy: Bool { transition.isBusy }
  @Published var bookmarkText = ""
  private var origin = 0.0
  private var pauseAt = 0
  private var pauseTracks: [String] = []
  private var gapStarts: [String: Int] = [:]
  private var gapReasons: [String: String] = [:]
  private var lastAudio: [String: Double] = [:]
  private var lastUpdate: [String: Double] = [:]
  private var timer: Timer?
  private var retryTask: Task<Void, Never>?
  private var fatalStorageError = false
  private var activity = CaptureActivity()
  private let finalization = CaptureFinalization()
  convenience init() { self.init(root: nil, auth: Auth(), automaticSync: true) }
  init(root: URL?, auth: Auth, automaticSync: Bool) {
    self.auth = auth
    do {
      let path = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        .appendingPathComponent("SudoAI/Captures")
      store = try CaptureStore(root: root ?? path)
    } catch {
      fatalError("Cannot safely open SudoAI capture storage: \(error.localizedDescription)")
    }
    sink = CaptureSink(store: store)
    uploader = Uploader(store: store)
    devices = microphones()
    history = auth.credential.map { store.history(owner: $0.owner, server: $0.server) } ?? []
    sink.failure = { [weak self] message in
      Task { @MainActor in
        self?.haltForStorageFailure(message)
      }
    }
    mic.receive = { [weak self] pcm, rate, endedAt in
      self?.audio(pcm, rate: rate, track: "mic", endedAt: endedAt)
    }
    teams.receive = { [weak self] pcm, rate in self?.audio(pcm, rate: rate, track: "system") }
    omi.found = { [weak self] devices in Task { @MainActor in self?.omiDevices = devices } }
    omi.receive = { [weak self] pcm, rate in self?.audio(pcm, rate: rate, track: "omi") }
    teams.status = { [weak self] text in
      let capturedAt = ProcessInfo.processInfo.systemUptime
      Task { @MainActor in
        guard let self, self.activity.accepts("system", endedAt: capturedAt) else { return }
        self.setSourceStatus("system", text)
      }
    }
    omi.status = { [weak self] text in
      Task { @MainActor in
        self?.omiStatus = text
        if text.lowercased().contains("gap") || text.lowercased().contains("blocked")
          || text.lowercased().contains("disconnected")
        {
          self?.setSourceStatus("omi", text)
        }
      }
    }
    screen.status = { [weak self] text in
      Task { @MainActor in
        self?.screenStatus = text
        if text.lowercased().contains("gap") || text.lowercased().contains("blocked")
          || text.lowercased().contains("unavailable")
        {
          self?.setSourceStatus("screen", text)
        }
      }
    }
    screen.receive = { [weak self] image, text in
      Task { @MainActor in
        guard let self, let id = self.session, !self.paused, self.screenEnabled else { return }
        do {
          try self.store.moment(
            id, at: self.offset, text: text, bookmark: false, jpeg: image.isEmpty ? nil : image)
          self.closeGap("screen")
          self.refresh()
        } catch { self.status = error.localizedDescription }
      }
    }
    timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
      Task { @MainActor in self?.tick() }
    }
    guard automaticSync else { return }
    retryTask = Task { [weak self] in
      var delay: UInt64 = 5
      while !Task.isCancelled {
        try? await Task.sleep(nanoseconds: delay * 1_000_000_000)
        guard let self else { return }
        if let c = self.auth.credential {
          let result = await self.uploader.run(c)
          guard self.auth.credential?.owner == c.owner, self.auth.credential?.server == c.server else { continue }
          self.syncStatus = result
          await self.refreshLiveDraft(c)
          self.refresh()
          delay = result == "Uploads up to date" ? 15 : min(300, delay * 2)
        }
      }
    }
  }
  nonisolated private func audio(_ pcm: [Int16], rate: Int, track: String, endedAt: Double? = nil) {
    let capturedAt = endedAt ?? ProcessInfo.processInfo.systemUptime
    sink.receive(pcm, rate: rate, track: track, endedAt: capturedAt)
    let sum = pcm.reduce(0.0) { $0 + pow(Double($1) / 32768, 2) }
    let level = min(1, sqrt(sum / Double(max(1, pcm.count))) * 5)
    Task { @MainActor in
      guard self.activity.accepts(track, endedAt: capturedAt) else { return }
      let now = ProcessInfo.processInfo.systemUptime
      self.lastAudio[track] = now
      guard now - (self.lastUpdate[track] ?? 0) > 0.15 else { return }
      self.lastUpdate[track] = now
      self.levels[track] = level
      if self.session != nil, !self.paused {
        self.states[track] = level < 0.005 ? "Silent or source muted" : "Receiving"
        self.closeGap(track)
      }
    }
  }
  var offset: Int { max(0, Int((ProcessInfo.processInfo.systemUptime - origin) * 1000)) }
  private func tick() {
    Task {
      let (id, issues) = await uploader.progress
      if uploadingID != id { uploadingID = id }
      if uploadIssues != issues { uploadIssues = issues }
    }
    if let session {
      if store.history().first(where: { $0.id == session })?.retired == true {
        status = "This session was deleted on the service; capture stopped"
        Task { await stop() }
        return
      }
      elapsed = offset / 1000
      if !paused {
        for (track, on) in [("mic", micEnabled), ("system", teamsEnabled), ("omi", omiEnabled)]
        where on && gapStarts[track] == nil && ProcessInfo.processInfo.systemUptime - (lastAudio[track] ?? origin) > 5 {
          setSourceStatus(track, "No samples; capture gap")
        }
      }
    }
  }
  func resetLiveConsent() {
    guard session == nil else { return }
    liveTranscription = false
    separateSpeakers = false
    voiceReuseConsent = false
    selectedVoiceProfiles = []
    voiceReferences = []
    liveDraft = ""
  }
  func loadVoiceReferences() async {
    guard session == nil, let credential = auth.credential,
      let url = URL(string: credential.server + "/api/v1/voice-profiles") else { return }
    var request = URLRequest(url: url)
    request.setValue("Bearer \(credential.token)", forHTTPHeaderField: "Authorization")
    do {
      let (data, response) = try await HTTP.session.data(for: request)
      guard session == nil, auth.credential?.owner == credential.owner,
        auth.credential?.server == credential.server,
        (response as? HTTPURLResponse)?.statusCode == 200 else { return }
      voiceReferences = try JSONDecoder().decode([VoiceReference].self, from: data).filter { $0.available != 0 }
    } catch { status = "Voice references unavailable; recording can continue without references" }
  }
  func refreshLiveDraft(_ credential: Credential) async {
    guard let id = session, liveTranscription,
      store.uploadAllowed(id, owner: credential.owner, server: credential.server),
      let url = URL(string: credential.server + "/api/v1/sessions/\(id)/live") else { return }
    var request = URLRequest(url: url)
    request.setValue("Bearer \(credential.token)", forHTTPHeaderField: "Authorization")
    do {
      let (data, response) = try await HTTP.session.data(for: request)
      guard session == id, auth.credential?.owner == credential.owner,
        auth.credential?.server == credential.server,
        (response as? HTTPURLResponse)?.statusCode == 200,
        let result = try JSONSerialization.jsonObject(with: data) as? [String: Any],
        let rows = result["segments"] as? [[String: Any]] else { return }
      liveDraft = rows.map { row in
        let source = (row["speaker"] as? [String: Any])?["label"] as? String ?? "Audio"
        if let turns = row["segments"] as? [[String: Any]], !turns.isEmpty {
          let aligned = turns.allSatisfy { $0["text_source"] as? String == "speech_transcription" }
          let prefix = aligned ? "" : "\(source) transcript: \(row["text"] as? String ?? "")\nSpeaker-model wording:\n"
          return prefix + turns.map { "\(source) / \($0["label"] as? String ?? "Unknown"): \($0["text"] as? String ?? "")" }.joined(separator: "\n")
        }
        return "\(source): \(row["text"] as? String ?? "")"
      }.joined(separator: "\n")
    } catch { /* Capture and upload continue if preview polling is offline. */ }
  }
  func refresh() {
    history = auth.credential.map { store.history(owner: $0.owner, server: $0.server) } ?? []
  }
  func start() async {
    guard session == nil, !busy, let credential = auth.credential else {
      status = "Sign in before recording"
      return
    }
    guard micEnabled || teamsEnabled || omiEnabled || screenEnabled else {
      status = "Choose at least one source"
      return
    }
    guard !liveTranscription || !holdNewUploads else {
      status = "Release new upload Hold before consenting to live transcription"
      return
    }
    let operation = transition.begin()
    defer { transition.end(operation) }
    do {
      let id = try beginLocalRecording(credential)
      if micEnabled { await enableMic(true) }
      guard session == id else { return }
      if teamsEnabled { enableTeams(true) }
      if omiEnabled { enableOmi(true) }
      if screenEnabled { screen.choose() }
      status = "Recording locally"
      refresh()
    } catch { status = error.localizedDescription }
  }
  func beginLocalRecording(_ credential: Credential) throws -> UUID {
    liveDraft = ""
    let id = try store.begin(
      owner: credential.owner, server: credential.server,
      title: title.isEmpty ? "Meeting" : title,
      holdUploads: holdNewUploads, liveTranscription: liveTranscription,
      separateSpeakers: separateSpeakers,
      voiceProfiles: separateSpeakers && voiceReuseConsent ? Array(selectedVoiceProfiles).sorted() : []
    )
    session = id
    lastSavedID = nil
    lastBookmark = nil
    bookmarkText = ""
    origin = ProcessInfo.processInfo.systemUptime
    elapsed = 0
    paused = false
    fatalStorageError = false
    states = [:]
    lastAudio = [:]
    let boundary = sink.configure(id: id, origin: origin, paused: false)
    activity.start(at: boundary)
    return id
  }
  func stop() async {
    if finalization.running {
      await finalization.wait()
      return
    }
    guard let id = session else { return }
    finalization.begin()
    let operation = transition.begin()
    defer {
      transition.end(operation)
      finalization.finish()
    }
    // Close the session and audio gate before the first suspension. Source
    // controls cannot reopen capture while asynchronous screen cleanup runs.
    let boundary = sink.configure(id: nil, origin: origin, paused: true)
    let duration = max(0, Int((boundary - origin) * 1000))
    session = nil
    activity.stop()
    mic.stop()
    teams.stop()
    omi.release()
    screenEnabled = false
    await screen.stop()
    sink.drain()
    do {
      if paused {
        for track in pauseTracks {
          try store.gap(id, track: track, start: pauseAt, end: duration, reason: "Paused by user")
        }
      }
      for (track, start) in gapStarts {
        try store.gap(
          id, track: track, start: start, end: duration,
          reason: gapReasons[track] ?? "Source unavailable")
      }
      try store.finish(id, duration: duration)
      if store.history().first(where: { $0.id == id })?.retired == true {
        status = "Deleted from library · Capture stopped"
      } else if !fatalStorageError {
        lastSavedID = id
        showHistory = true
        status = holdNewUploads ? "Saved on this Mac · Upload on hold" : "Saved on this Mac · Upload enabled"
      }
    } catch { status = "Local save error: \(error.localizedDescription)" }
    session = nil
    paused = false
    screenEnabled = false
    gapStarts = [:]
    gapReasons = [:]
    levels = [:]
    resetLiveConsent()
    refresh()
  }
  var enabledTracks: [String] {
    [("mic", micEnabled), ("system", teamsEnabled), ("omi", omiEnabled), ("screen", screenEnabled)]
      .filter { $0.1 }.map { $0.0 }
  }
  private func haltForStorageFailure(_ message: String) {
    status = message
    fatalStorageError = true
    sink.configure(id: nil, origin: origin, paused: true)
    activity.stop()
    Task { await stop() }
  }
  func togglePause() {
    guard let id = session, !busy, !fatalStorageError else { return }
    paused.toggle()
    let boundary = sink.configure(id: id, origin: origin, paused: paused)
    let boundaryOffset = max(0, Int((boundary - origin) * 1000))
    activity.setPaused(paused, at: boundary)
    screen.setPaused(paused)
    if paused {
      pauseAt = boundaryOffset
      pauseTracks = enabledTracks
      do {
        try store.flush(id)
        status = "Paused; elapsed timeline continues"
      } catch {
        haltForStorageFailure(
          "Cannot save pause boundary. Recording stopped; local files retained.")
      }
    } else {
      do {
        for track in pauseTracks {
          try store.gap(
            id, track: track, start: pauseAt, end: boundaryOffset, reason: "Paused by user")
        }
        status = "Recording locally"
      } catch {
        haltForStorageFailure(
          "Cannot save resume boundary. Recording stopped; local files retained.")
      }
    }
  }
  func bookmark() {
    guard let id = session else { return }
    do {
      let at = offset
      let name = bookmarkText.trimmingCharacters(in: .whitespacesAndNewlines)
      let label = name.isEmpty ? "Bookmark" : name
      try store.moment(id, at: at, text: label, bookmark: true)
      lastBookmark = String(format: "%d:%02d", at / 60_000, at / 1000 % 60) + " · " + label
      bookmarkText = ""
      status = "Bookmark saved"
      refresh()
    } catch { status = error.localizedDescription }
  }
  private func setSourceStatus(_ track: String, _ text: String) {
    states[track] = text
    if session != nil, gapStarts[track] == nil {
      gapStarts[track] = offset
      gapReasons[track] = text
    }
  }
  private func closeGap(_ track: String) {
    if let id = session, let start = gapStarts.removeValue(forKey: track) {
      try? store.gap(
        id, track: track, start: start, end: offset,
        reason: gapReasons.removeValue(forKey: track) ?? "Source unavailable")
    }
  }
  func enableMic(_ on: Bool) async {
    guard !busy || session != nil else { return }
    micEnabled = on
    guard let expectedSession = session else { return }
    let token = activity.setEnabled("mic", enabled: on, at: ProcessInfo.processInfo.systemUptime)
    if on {
      guard let token else { return }
      let request = mic.prepareStart()
      do {
        try await mic.start(device: selectedMic == 0 ? nil : selectedMic, request: request)
        guard session == expectedSession, activity.isCurrent("mic", token: token) else { return }
        states["mic"] = "Waiting for microphone"
      } catch {
        guard session == expectedSession, activity.isCurrent("mic", token: token) else { return }
        activity.setEnabled("mic", enabled: false, at: ProcessInfo.processInfo.systemUptime)
        setSourceStatus("mic", error.localizedDescription)
      }
    } else {
      mic.stop()
      sink.drain()
      if let id = session { try? store.flush(id, track: "mic") }
      setSourceStatus("mic", "Microphone muted by user")
    }
  }
  func enableTeams(_ on: Bool) {
    guard !busy || session != nil else { return }
    teamsEnabled = on
    guard session != nil else { return }
    activity.setEnabled("system", enabled: on, at: ProcessInfo.processInfo.systemUptime)
    if on {
      do {
        try teams.start()
        states["system"] = "Waiting for Teams audio"
      } catch {
        activity.setEnabled("system", enabled: false, at: ProcessInfo.processInfo.systemUptime)
        setSourceStatus("system", error.localizedDescription)
      }
    } else {
      teams.stop()
      sink.drain()
      if let id = session { try? store.flush(id, track: "system") }
      setSourceStatus("system", "Teams capture muted by user")
    }
  }
  func connectOmi(_ id: UUID) {
    guard !busy, session != nil, omiEnabled else { return }
    omi.connect(id)
  }
  func enableOmi(_ on: Bool) {
    guard !busy || session != nil else { return }
    omiEnabled = on
    guard session != nil else { return }
    activity.setEnabled("omi", enabled: on, at: ProcessInfo.processInfo.systemUptime)
    if on {
      do { try omi.claim() } catch {
        activity.setEnabled("omi", enabled: false, at: ProcessInfo.processInfo.systemUptime)
        omi.release()
        setSourceStatus("omi", error.localizedDescription)
        omiStatus = error.localizedDescription
      }
    } else {
      omi.release()
      sink.drain()
      if let id = session { try? store.flush(id, track: "omi") }
      setSourceStatus("omi", "Omi released by user")
    }
  }
  func enableScreen(_ on: Bool) async {
    guard !busy || session != nil else { return }
    screenEnabled = on
    if on, session != nil {
      screen.choose()
    } else if !on {
      await screen.stop()
      setSourceStatus("screen", "Screen capture disabled by user")
    }
  }
  func sync() async {
    guard let c = auth.credential else { return }
    let result = await uploader.run(c)
    guard auth.credential?.owner == c.owner, auth.credential?.server == c.server else { return }
    syncStatus = result
    refresh()
  }
  func setUploadHeld(_ s: Session, held: Bool) {
    guard let c = auth.credential else {
      status = "Sign in to change upload hold"
      return
    }
    do {
      try store.setUploadHeld(s.id, held: held, owner: c.owner, server: c.server)
      syncStatus =
        held
        ? "Upload held on this Mac. In-flight requests cannot be recalled."
        : "Selected recording released for upload; other holds remain in place."
      refresh()
    } catch {
      syncStatus =
        "Upload hold unchanged: recording must be closed, pending and owned by this account/service"
    }
  }
  func open(_ s: Session) { NSWorkspace.shared.open(URL(string: s.server + "/sessions/\(s.id)")!) }
  func folder() { NSWorkspace.shared.open(store.root) }
}
final class Delegate: NSObject, NSApplicationDelegate {
  var model: Model?
  func application(_ application: NSApplication, open urls: [URL]) {
    guard let model else { return }
    for url in urls {
      Task { @MainActor in
        await model.auth.callback(url)
        await model.sync()
      }
    }
  }
  func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
    guard let model, model.session != nil || model.busy else { return .terminateNow }
    Task { @MainActor in
      await model.stop()
      sender.reply(toApplicationShouldTerminate: true)
    }
    return .terminateLater
  }
}
@main struct SudoApp: App {
  @NSApplicationDelegateAdaptor(Delegate.self) var delegate
  @StateObject private var model = Model()
  var body: some Scene {
    Window("SudoAI controls", id: "controls") {
      MainView(model: model, auth: model.auth)
          .onAppear { delegate.model = model }
        .frame(minWidth: 420, minHeight: 390)
    }.defaultSize(width: 480, height: 540)
    MenuBarExtra {
      RecorderMenu(model: model, auth: model.auth)
        .onAppear { delegate.model = model }
    } label: {
      Image(
        systemName: model.session == nil
          ? "waveform.circle" : (model.paused ? "pause.circle.fill" : "record.circle.fill"))
        .accessibilityLabel(model.session == nil ? "SudoAI recorder" : (model.paused ? "SudoAI paused" : "SudoAI recording"))
    }.menuBarExtraStyle(.menu)
  }
}
