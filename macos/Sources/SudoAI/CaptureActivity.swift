import Foundation

/// Concurrent Stop/Quit callers share the same finalization barrier.
@MainActor final class CaptureFinalization {
  private(set) var running = false
  private var waiters: [CheckedContinuation<Void, Never>] = []
  func begin() {
    precondition(!running)
    running = true
  }
  func wait() async {
    guard running else { return }
    await withCheckedContinuation { waiters.append($0) }
  }
  func finish() {
    running = false
    let pending = waiters
    waiters.removeAll()
    for waiter in pending { waiter.resume() }
  }
}

/// A cancelled start must not clear the busy state of a newer stop or start.
struct CaptureTransition {
  private var owner: UUID?
  var isBusy: Bool { owner != nil }
  mutating func begin() -> UUID {
    let token = UUID()
    owner = token
    return token
  }
  mutating func end(_ token: UUID) {
    if owner == token { owner = nil }
  }
}

/// Main-actor owned metadata gate. It never contains audio or device state.
struct CaptureActivity {
  private struct Track {
    let token: UUID
    let enabledAt: Double
  }
  private var active = false
  private var paused = true
  private var startedAt = 0.0
  private var resumeAfter = 0.0
  private var tracks: [String: Track] = [:]

  mutating func start(at: Double) {
    stop()
    guard at.isFinite else { return }
    active = true
    paused = false
    startedAt = at
    resumeAfter = at
  }

  mutating func stop() {
    active = false
    paused = true
    tracks.removeAll()
  }

  @discardableResult
  mutating func setEnabled(_ track: String, enabled: Bool, at: Double) -> UUID? {
    // Every request invalidates the previous asynchronous start, including an
    // unsuccessful enable request or an enable while capture is inactive.
    tracks.removeValue(forKey: track)
    guard enabled, active, at.isFinite else { return nil }
    let token = UUID()
    tracks[track] = Track(token: token, enabledAt: at)
    return token
  }

  mutating func setPaused(_ paused: Bool, at: Double) {
    guard active else { return }
    guard at.isFinite else {
      self.paused = true
      return
    }
    if !paused, self.paused {
      resumeAfter = max(resumeAfter, at)
    }
    self.paused = paused
  }

  func isCurrent(_ track: String, token: UUID) -> Bool {
    active && tracks[track]?.token == token
  }

  func accepts(_ track: String, endedAt: Double) -> Bool {
    guard active, !paused, endedAt.isFinite, let state = tracks[track] else { return false }
    return endedAt >= max(startedAt, max(resumeAfter, state.enabledAt))
  }
}
