import AppKit
import CoreAudio
import SudoCore
import SwiftUI

private let amber = Color(red: 1.0, green: 0.69, blue: 0.39)
private let graphite = Color(red: 0.10, green: 0.105, blue: 0.10)
private let panel = Color(red: 0.145, green: 0.15, blue: 0.14)
private let display = Color(red: 0.91, green: 0.91, blue: 0.73)
private let displayInk = Color(red: 0.16, green: 0.17, blue: 0.11)
private func clock(_ seconds: Int) -> String {
  String(format: "%d:%02d", seconds / 60, seconds % 60)
}

private struct SectionTitle: View {
  let text: String
  var body: some View {
    Text(text).font(.headline).accessibilityAddTraits(.isHeader)
  }
}

private struct RecordingActions: View {
  @ObservedObject var model: Model
  var body: some View {
    Button {
      model.togglePause()
    } label: {
      Label(
        model.paused ? "Resume" : "Pause", systemImage: model.paused ? "play.fill" : "pause.fill")
    }.keyboardShortcut("p", modifiers: [.command, .shift])
    Button {
      model.bookmark()
    } label: {
      Label("Bookmark", systemImage: "bookmark")
    }
    .keyboardShortcut("b", modifiers: [.command])
    Button {
      Task { await model.stop() }
    } label: {
      Label("Stop & save", systemImage: "stop.fill")
    }
    .keyboardShortcut("s", modifiers: [.command, .shift])
  }
}

struct RecorderMenu: View {
  @Environment(\.openWindow) private var openWindow
  @ObservedObject var model: Model
  @ObservedObject var auth: Auth
  var body: some View {
    if model.session != nil {
      Text("\(model.paused ? "Paused" : "Recording") · \(clock(model.elapsed))")
      Text(model.title)
      if !model.paused {
        ForEach(model.enabledTracks, id: \.self) { track in
          let name =
            [
              "mic": "Microphone", "system": "Teams audio", "omi": "Omi",
              "screen": "Screen moments",
            ][track] ?? track
          Text(
            name + " · "
              + (track == "screen"
                ? model.screenStatus : (model.states[track] ?? "Waiting for source")))
        }
      }
      RecordingActions(model: model).disabled(model.busy)
      Divider()
    }
    Button(
      model.session != nil
        ? "Open recorder" : (auth.credential == nil ? "Sign in to record…" : "New recording…")
    ) {
      model.showHistory = false
      openWindow(id: "controls")
      NSApp.activate(ignoringOtherApps: true)
    }
    if auth.credential != nil {
      Button("Local history") {
        model.showHistory = true
        openWindow(id: "controls")
        NSApp.activate(ignoringOtherApps: true)
      }
    }
    if let c = auth.credential, let library = URL(string: c.server) {
      Link("Open meeting library", destination: library)
    }
    Divider()
    Button("Quit SudoAI") { NSApp.terminate(nil) }.keyboardShortcut("q")
  }
}

struct MainView: View {
  @ObservedObject var model: Model
  @ObservedObject var auth: Auth
  @State private var accountShown = false
  @State private var optionsShown = false
  @State private var meetingStates: [UUID: String] = [:]
  @State private var statusRefresh = 0
  @State private var confirmStart = false
  private var active: Bool { model.session != nil }

  var body: some View {
    VStack(spacing: 0) {
      HStack(spacing: 10) {
        Image(systemName: "slider.vertical.3")
          .foregroundStyle(amber).accessibilityHidden(true)
        Text("Field Recorder").font(.headline)
        Spacer()
        if let c = auth.credential {
          Picker("Workspace", selection: $model.showHistory) {
            Text("Recorder").tag(false)
            Text("Local history").tag(true)
          }.pickerStyle(.segmented).labelsHidden().fixedSize()
          Button {
            accountShown.toggle()
          } label: {
            Image(systemName: "person.crop.circle")
          }.buttonStyle(.borderless).help("Account settings for \(c.name)")
            .accessibilityLabel("Account settings for \(c.name)")
        }
      }.padding(.horizontal, 16).padding(.vertical, 9).background(panel)
      Divider()
      ViewThatFits(in: .vertical) {
        content.fixedSize(horizontal: false, vertical: true)
        ScrollView { content }
      }.frame(maxHeight: .infinity, alignment: .top)
      if auth.credential != nil && (active || !model.showHistory) {
        Divider()
        HStack {
          if active {
            RecordingActions(model: model)
          } else {
            Text(
              model.enabledTracks.count == 1
                ? "1 source selected" : "\(model.enabledTracks.count) sources selected"
            )
            .font(.callout).foregroundStyle(.secondary)
            Spacer()
            startButton
          }
        }.padding(.vertical, 9).padding(.horizontal, 16).controlSize(.regular).disabled(model.busy)
      }
    }
    .background(graphite)
    .tint(amber)
    .environment(\.colorScheme, .dark)
    .preferredColorScheme(.dark)
    .alert("Start recording?", isPresented: $confirmStart) {
      Button("Cancel", role: .cancel) {}
      Button("Start recording") { Task { await model.start() } }
    } message: {
      Text(
        "Sources: "
          + model.enabledTracks.map {
            [
              "mic": "Microphone", "omi": "Omi microphone", "system": "Microsoft Teams audio",
              "screen": "Screen moments",
            ][$0] ?? $0
          }.joined(separator: ", ") + ". "
          + (model.holdNewUploads
            ? "The recording will be saved on this Mac with upload on hold."
            : "Upload is enabled for this recording."))
    }
    .onChange(of: auth.credential?.owner) { identityChanged() }
    .onChange(of: auth.credential?.server) { identityChanged() }
  }

  private var content: some View {
    VStack(alignment: .leading, spacing: 12) {
      if auth.credential == nil {
        Text("Sign in to record").font(.title3.weight(.semibold))
        Text("Record on this Mac and find your meetings in your private library.")
        account
      } else {
        if accountShown {
          account
          Divider()
        }
        if model.showHistory {
          VStack(alignment: .leading, spacing: 12) { history }.task(
            id: StatusQuery(
              owner: auth.credential?.owner, server: auth.credential?.server,
              ids: model.history.filter { $0.finalized && $0.pending == 0 && $0.retired != true }
                .map(\.id),
              refresh: statusRefresh)
          ) { await refreshMeetingStates() }
        } else {
          recorder
        }
      }
    }.accessibilityElement(children: .contain)
      .frame(maxWidth: 660, alignment: .leading).padding(16)
      .frame(maxWidth: .infinity, alignment: .top)
  }

  private var startButton: some View {
    Button {
      confirmStart = true
    } label: {
      Label("Start recording", systemImage: "record.circle")
    }.buttonStyle(.borderedProminent).controlSize(.regular)
      .disabled(
        model.enabledTracks.isEmpty || model.busy
          || (model.holdNewUploads && model.liveTranscription))
  }

  private func identityChanged() {
    model.resetLiveConsent()
    model.refresh()
    meetingStates = [:]
    model.syncStatus = ""
    model.status = active ? model.status : "Ready"
    accountShown = false
    model.lastSavedID = nil
    model.lastBookmark = nil
    model.showHistory = false
  }

  private var account: some View {
    VStack(alignment: .leading, spacing: 10) {
      TextField("HTTPS service", text: $auth.server).textFieldStyle(.roundedBorder)
      Text(auth.status).font(.callout).foregroundStyle(.secondary)
      HStack {
        Button(auth.credential == nil ? "Sign in with browser" : "Sign in again") { auth.signIn() }
          .buttonStyle(.borderedProminent)
        if let c = auth.credential {
          if let url = URL(string: c.server) { Link("Open library", destination: url) }
          Button("Sign out") {
            Task {
              await auth.signOut()
              model.refresh()
            }
          }
        }
      }
    }.disabled(active || model.busy)
  }

  @ViewBuilder private var recorder: some View {
    VStack(alignment: .leading, spacing: 10) {
      if active {
        HStack(spacing: 10) {
          Image(systemName: model.paused ? "pause.circle.fill" : "record.circle")
            .foregroundStyle(amber).accessibilityHidden(true)
          VStack(alignment: .leading, spacing: 2) {
            Text(model.title).font(.headline).lineLimit(2).accessibilityAddTraits(.isHeader)
            Text(model.paused ? "Paused" : "Recording").font(.callout).foregroundStyle(.secondary)
          }
          Spacer()
          Text(clock(model.elapsed))
            .font(.system(.title2, design: .monospaced)).monospacedDigit()
            .foregroundStyle(displayInk).padding(.horizontal, 8).padding(.vertical, 4)
            .background(display, in: RoundedRectangle(cornerRadius: 4))
            .accessibilityLabel("Elapsed time \(clock(model.elapsed))")
        }
        TextField("Bookmark note (optional)", text: $model.bookmarkText).textFieldStyle(.roundedBorder)
      } else {
        Text(model.busy ? "Saving recording" : "New recording")
          .font(.title3.weight(.semibold)).accessibilityAddTraits(.isHeader)
        LabeledContent("Meeting title") {
          TextField("Meeting title", text: $model.title).labelsHidden().textFieldStyle(.roundedBorder)
            .accessibilityLabel("Meeting title")
        }
      }
      if active, let mark = model.lastBookmark {
        Label(mark, systemImage: "bookmark.fill").font(.callout)
      }
      if model.status != "Ready" && model.status != "Bookmark saved"
        && !model.status.hasPrefix("Saved on this Mac")
      {
        Text(model.status).font(.callout).textSelection(.enabled)
      }
    }
    VStack(alignment: .leading, spacing: 8) {
      SectionTitle(text: "Capture sources")
      Divider()
      source("Microphone", "mic", "mic", model.micEnabled) { on in
        Task { await model.enableMic(on) }
      }
      if model.micEnabled {
        Picker("Audio input", selection: $model.selectedMic) {
          Text("System default").tag(AudioObjectID(0))
          ForEach(model.devices) { Text($0.name).tag($0.id) }
        }.disabled(active || model.busy)
      }
      Divider()
      source(
        "Microsoft Teams audio", "speaker.wave.2", "system", model.teamsEnabled, model.enableTeams)
      Divider()
      source(
        "Omi microphone", "dot.radiowaves.left.and.right", "omi", model.omiEnabled, model.enableOmi)
      if model.omiEnabled {
        Text(active ? model.omiStatus : "Disconnect Omi from your phone before recording.").font(
          .callout)
        ForEach(model.omiDevices) { device in
          Button("Connect \(device.name) (\(device.id.uuidString.suffix(4)))") {
            model.connectOmi(device.id)
          }
        }
      }
      Divider()
      source("Screen moments", "macwindow", "screen", model.screenEnabled) { on in
        Task { await model.enableScreen(on) }
      }
      if model.screenEnabled {
        Text(
          active
            ? model.screenStatus
            : "Choose a window or display when recording starts. Text recognition runs on this Mac."
        ).font(.callout)
        if active { Button("Choose window or display") { Task { await model.enableScreen(true) } } }
      }
    }.padding(12).background(panel, in: RoundedRectangle(cornerRadius: 7))
    if !active {
      VStack(alignment: .leading, spacing: 3) {
        Toggle("Hold new uploads on this Mac", isOn: $model.holdNewUploads).disabled(model.busy)
          .onChange(of: model.holdNewUploads) { if model.holdNewUploads { model.resetLiveConsent() } }
        Text(model.holdNewUploads ? "Resume each upload in Local history." : "Uploads can begin during recording.")
          .font(.callout).foregroundStyle(.secondary)
      }
    }
    DisclosureGroup("Live transcription and voice options", isExpanded: $optionsShown) {
      VStack(alignment: .leading, spacing: 10) {
        Toggle(
          "I consent to live audio processing for this recording", isOn: $model.liveTranscription
        )
        .disabled(model.session != nil || model.busy || model.holdNewUploads)
        if model.liveTranscription {
          Text(
            "Uploads audio during capture. Incremental drafts update after 20-second chunks, the next sync (normally 5 to 15 seconds), and transcription. Final processing may change them."
          )
          .font(.caption).foregroundStyle(.secondary)
          Toggle("Separate speakers in live drafts", isOn: $model.separateSpeakers)
            .disabled(model.session != nil || model.busy)
          Text(
            "Speaker labels are estimates scoped to each chunk. Enroll voice references in the meeting library."
          )
          .font(.caption).foregroundStyle(.secondary)
        }
        if model.liveTranscription && model.separateSpeakers {
          Button("Load my enrolled voice references") { Task { await model.loadVoiceReferences() } }
            .disabled(model.session != nil)
          Toggle(
            "I consent to reuse selected voice samples for this recording",
            isOn: $model.voiceReuseConsent
          )
          .disabled(model.session != nil)
          if model.voiceReuseConsent {
            ForEach(model.voiceReferences) { reference in
              Toggle(
                reference.name,
                isOn: Binding(
                  get: { model.selectedVoiceProfiles.contains(reference.id) },
                  set: { value in
                    if value {
                      model.selectedVoiceProfiles.insert(reference.id)
                    } else {
                      model.selectedVoiceProfiles.remove(reference.id)
                    }
                  })
              )
              .disabled(
                model.session != nil
                  || (!model.selectedVoiceProfiles.contains(reference.id)
                    && model.selectedVoiceProfiles.count >= 4)
              )
            }
            Text(
              "Up to four references. Matches remain unverified estimates; references expire with their original audio."
            )
            .font(.caption).foregroundStyle(.secondary)
          }
        }
      }.padding(.top, 8)
    }
    if !model.liveDraft.isEmpty {
      SectionTitle(text: "Live draft")
      Text(model.liveDraft).textSelection(.enabled)
    }
  }

  private func source(
    _ title: String, _ icon: String, _ key: String, _ enabled: Bool,
    _ change: @escaping (Bool) -> Void
  ) -> some View {
    VStack(alignment: .leading, spacing: 4) {
      Toggle(isOn: Binding(get: { enabled }, set: change)) {
        HStack {
          Label(title, systemImage: icon)
          Spacer()
        }
      }.toggleStyle(.switch).disabled(model.busy).accessibilityLabel(title)
      if active && enabled && key == "mic"
        && (model.states[key] ?? "").localizedCaseInsensitiveContains("permission"),
        let url = URL(
          string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone")
      {
        Link("Open microphone settings", destination: url)
      }
      if active && enabled && key == "mic" && !model.paused,
        let status = model.states[key], !["Receiving", "Silent or source muted"].contains(status)
      {
        Button("Retry microphone") {
          Task {
            await model.enableMic(false)
            await model.enableMic(true)
          }
        }
      }
      if active && enabled && key != "screen" {
        Text(model.paused ? "Paused" : (model.states[key] ?? "Waiting for source"))
          .font(.callout).accessibilityLabel(
            "\(title), \(model.paused ? "Paused" : (model.states[key] ?? "Waiting for source"))")
        let receiving = !model.paused && model.states[key] == "Receiving"
        let bars = receiving ? Int(ceil((model.levels[key] ?? 0) * 12)) : 0
        HStack(spacing: 3) {
          ForEach(0..<12) { index in
            RoundedRectangle(cornerRadius: 1).fill(index < bars ? amber : Color(white: 0.32))
              .frame(maxWidth: 17).frame(height: 6)
          }
        }.accessibilityHidden(true)

      }
    }
  }

  private struct StatusQuery: Equatable {
    let owner: String?
    let server: String?
    let ids: [UUID]
    let refresh: Int
  }

  @MainActor private func refreshMeetingStates() async {
    meetingStates = [:]
    guard let credential = auth.credential,
      let url = URL(string: credential.server + "/api/v1/meeting-states")
    else { return }
    let ids = model.history.filter { $0.finalized && $0.pending == 0 && $0.retired != true }.map(
      \.id)
    repeat {
      var latest: [UUID: String] = [:]
      do {
        for start in stride(from: 0, to: ids.count, by: 100) {
          var request = URLRequest(url: url)
          request.httpMethod = "POST"
          request.setValue("Bearer " + credential.token, forHTTPHeaderField: "Authorization")
          request.setValue("application/json", forHTTPHeaderField: "Content-Type")
          request.httpBody = try JSONEncoder().encode([
            "ids": Array(ids[start..<min(start + 100, ids.count)])
          ])
          let (data, response) = try await HTTP.session.data(for: request)
          guard let http = response as? HTTPURLResponse, http.statusCode == 200 else { return }
          let states =
            try JSONDecoder().decode([String: [String: String]].self, from: data)["states"] ?? [:]
          for (key, state) in states { if let id = UUID(uuidString: key) { latest[id] = state } }
        }
        guard !Task.isCancelled, auth.credential?.owner == credential.owner,
          auth.credential?.server == credential.server
        else { return }
        meetingStates = latest
        guard latest.values.contains("processing") else { return }
        try await Task.sleep(for: .seconds(30))
      } catch { return }
    } while !Task.isCancelled
  }

  @ViewBuilder private var history: some View {
    Text("Local history").font(.title3.weight(.semibold)).accessibilityAddTraits(.isHeader)
    HStack {
      Button {
        Task {
          await model.sync()
          statusRefresh += 1
        }
      } label: {
        Label("Sync now", systemImage: "arrow.clockwise")
      }
      Button("Show local files") { model.folder() }
    }
    if !model.syncStatus.isEmpty { Text(model.syncStatus).font(.callout) }
    if model.history.isEmpty {
      Text("Recordings saved to this account on this Mac appear here.").foregroundStyle(.secondary)
    }
    ForEach(model.history) { s in
      let uploaded = s.finalized && s.pending == 0 && s.retired != true
      let held = s.isUploadHeld
      VStack(alignment: .leading, spacing: 8) {
        if s.id == model.lastSavedID {
          Label("Recording saved", systemImage: "checkmark.circle.fill").foregroundStyle(amber)
            .font(.headline)
        }
        Text(
          s.started.formatted(date: .abbreviated, time: .shortened)
            + (s.finalized ? " · " + clock(s.duration / 1000) : "")
        ).font(.caption)
          .foregroundStyle(.secondary)
        Text(s.title).font(.headline)
        if s.retired == true {
          Label("Deleted from library", systemImage: "trash")
        } else if !s.finalized {
          Label(model.paused ? "Paused" : "Recording", systemImage: "waveform")
        } else if uploaded {
          switch meetingStates[s.id] {
          case "ready": Label("Ready in library", systemImage: "checkmark.circle")
          case "processing": Label("Uploaded · Processing", systemImage: "clock")
          case "failed": Label("Processing needs attention", systemImage: "exclamationmark.circle")
          default: Label("Uploaded", systemImage: "arrow.up.circle")
          }
        } else if held {
          Label("Saved on this Mac · Upload on hold", systemImage: "pause.circle")
        } else if model.uploadingID == s.id {
          Label("Uploading", systemImage: "arrow.up.circle")
        } else if let issue = model.uploadIssues[s.id] {
          Label(issue, systemImage: "exclamationmark.circle")
        } else {
          Label("Saved on this Mac · Waiting to upload", systemImage: "clock")
        }
        DisclosureGroup("Recording details") {
          VStack(alignment: .leading, spacing: 4) {
            Text(s.id.uuidString).textSelection(.enabled)
            Text(s.started.ISO8601Format())
            Text("\(s.pending) of \(s.uploads.count) upload items pending")
          }.font(.callout).frame(maxWidth: .infinity, alignment: .leading)
        }
        if s.recovered == true { Text("Recovered after interruption").font(.callout) }
        if s.finalized && s.pending > 0 && s.retired != true {
          HStack {
            Button("Hold upload") { model.setUploadHeld(s, held: true) }.disabled(held)
            Button("Resume upload") { model.setUploadHeld(s, held: false) }.disabled(!held)
          }
          if model.uploadIssues[s.id]?.hasPrefix("Sign in") == true {
            Button("Sign in again") { auth.signIn() }.disabled(active)
          }
        }
        if uploaded { Button("Open meeting") { model.open(s) } }
      }.frame(maxWidth: .infinity, alignment: .leading).padding(16)
        .background(panel, in: RoundedRectangle(cornerRadius: 7))
        .accessibilityElement(children: .contain)
    }
  }
}
