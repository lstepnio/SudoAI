import XCTest

@testable import SudoAI

final class CaptureActivityTests: XCTestCase {
  @MainActor func testRepeatedStopAndQuitWaitForFinalization() async {
    let finalization = CaptureFinalization()
    finalization.begin()
    let entered = expectation(description: "Second Stop and Quit reached barrier")
    entered.expectedFulfillmentCount = 2
    var completions = 0
    let stop = Task { @MainActor in
      entered.fulfill()
      await finalization.wait()
      completions += 1
    }
    let quit = Task { @MainActor in
      entered.fulfill()
      await finalization.wait()
      completions += 1
    }
    await fulfillment(of: [entered], timeout: 2)
    XCTAssertEqual(completions, 0)
    XCTAssertTrue(finalization.running)
    finalization.finish()
    await stop.value
    await quit.value
    XCTAssertEqual(completions, 2)
    XCTAssertFalse(finalization.running)
    await finalization.wait()  // Idle Stop/Quit need not wait.
    // A later session must use a fresh barrier, with no inherited waiters.
    finalization.begin()
    XCTAssertTrue(finalization.running)
    finalization.finish()
  }

  func testLateStartCompletionCannotClearNewerStopOrStartBusyState() {
    var transition = CaptureTransition()
    let start = transition.begin()
    let stop = transition.begin()
    transition.end(start)
    XCTAssertTrue(transition.isBusy)
    transition.end(stop)
    XCTAssertFalse(transition.isBusy)
    let nextStart = transition.begin()
    transition.end(stop)
    XCTAssertTrue(transition.isBusy)
    transition.end(nextStart)
    XCTAssertFalse(transition.isBusy)
  }
  func testDisableAndReenableRejectQueuedTelemetryAndOldStartCompletion() throws {
    var activity = CaptureActivity()
    activity.start(at: 10)
    let old = try XCTUnwrap(activity.setEnabled("mic", enabled: true, at: 11))
    XCTAssertTrue(activity.accepts("mic", endedAt: 12))
    activity.setEnabled("mic", enabled: false, at: 13)
    XCTAssertFalse(activity.accepts("mic", endedAt: 12))
    XCTAssertFalse(activity.isCurrent("mic", token: old))
    let current = try XCTUnwrap(activity.setEnabled("mic", enabled: true, at: 14))
    XCTAssertNotEqual(old, current)
    XCTAssertFalse(activity.isCurrent("mic", token: old))
    XCTAssertTrue(activity.isCurrent("mic", token: current))
    XCTAssertFalse(activity.accepts("mic", endedAt: 12))
    XCTAssertTrue(activity.accepts("mic", endedAt: 14))
  }

  func testStopAndNewSessionRejectPriorSessionTimestampAndTokens() throws {
    var activity = CaptureActivity()
    XCTAssertNil(activity.setEnabled("mic", enabled: true, at: 1))
    activity.start(at: 10)
    let first = try XCTUnwrap(activity.setEnabled("mic", enabled: true, at: 10))
    activity.stop()
    XCTAssertFalse(activity.isCurrent("mic", token: first))
    XCTAssertFalse(activity.accepts("mic", endedAt: 12))
    XCTAssertNil(activity.setEnabled("mic", enabled: true, at: 13))
    activity.start(at: 20)
    XCTAssertFalse(activity.accepts("mic", endedAt: 21))
    let second = try XCTUnwrap(activity.setEnabled("mic", enabled: true, at: 20))
    XCTAssertFalse(activity.isCurrent("mic", token: first))
    XCTAssertTrue(activity.isCurrent("mic", token: second))
    XCTAssertFalse(activity.accepts("mic", endedAt: 12))
    XCTAssertTrue(activity.accepts("mic", endedAt: 20))
  }

  func testPauseKeepsStartTokenButRejectsBufferedTelemetryUntilResumeBoundary() throws {
    var activity = CaptureActivity()
    activity.start(at: 10)
    let token = try XCTUnwrap(activity.setEnabled("mic", enabled: true, at: 10))
    activity.setPaused(true, at: 12)
    activity.setPaused(true, at: 13)
    XCTAssertTrue(activity.isCurrent("mic", token: token))
    XCTAssertFalse(activity.accepts("mic", endedAt: 14))
    activity.setPaused(false, at: 15)
    XCTAssertFalse(activity.accepts("mic", endedAt: 14))
    XCTAssertTrue(activity.accepts("mic", endedAt: 15))
    // An idempotent unpause does not discard otherwise valid telemetry.
    activity.setPaused(false, at: 16)
    XCTAssertTrue(activity.accepts("mic", endedAt: 15))
    activity.setPaused(true, at: 17)
    activity.setPaused(false, at: 18)
    XCTAssertFalse(activity.accepts("mic", endedAt: 16))
    XCTAssertTrue(activity.accepts("mic", endedAt: 18))
  }

  func testTracksAndTheirEnableBoundariesAreIndependent() throws {
    var activity = CaptureActivity()
    activity.start(at: 10)
    let mic = try XCTUnwrap(activity.setEnabled("mic", enabled: true, at: 10))
    let teams = try XCTUnwrap(activity.setEnabled("system", enabled: true, at: 12))
    XCTAssertTrue(activity.accepts("mic", endedAt: 11))
    XCTAssertFalse(activity.accepts("system", endedAt: 11))
    XCTAssertFalse(activity.accepts("omi", endedAt: 15))
    XCTAssertFalse(activity.isCurrent("system", token: mic))
    activity.setEnabled("mic", enabled: false, at: 13)
    XCTAssertTrue(activity.isCurrent("system", token: teams))
    XCTAssertTrue(activity.accepts("system", endedAt: 13))
  }

  func testNonfiniteTimestampsFailClosedAndFiniteEventsCanRecover() throws {
    for invalid in [Double.nan, .infinity, -.infinity] {
      var activity = CaptureActivity()
      activity.start(at: 10)
      let original = try XCTUnwrap(activity.setEnabled("mic", enabled: true, at: 10))
      XCTAssertFalse(activity.accepts("mic", endedAt: invalid))
      XCTAssertNil(activity.setEnabled("mic", enabled: true, at: invalid))
      XCTAssertFalse(activity.isCurrent("mic", token: original))
      XCTAssertFalse(activity.accepts("mic", endedAt: 20))
      let token = try XCTUnwrap(activity.setEnabled("mic", enabled: true, at: 11))
      activity.setPaused(false, at: invalid)
      XCTAssertFalse(activity.accepts("mic", endedAt: 20))
      XCTAssertTrue(activity.isCurrent("mic", token: token))
      activity.setPaused(false, at: 21)
      XCTAssertFalse(activity.accepts("mic", endedAt: 20))
      XCTAssertTrue(activity.accepts("mic", endedAt: 21))
      activity.start(at: invalid)
      XCTAssertFalse(activity.isCurrent("mic", token: token))
      XCTAssertNil(activity.setEnabled("mic", enabled: true, at: 22))
      XCTAssertFalse(activity.accepts("mic", endedAt: 23))
      activity.start(at: 24)
      activity.setEnabled("mic", enabled: true, at: 23)
      XCTAssertFalse(activity.accepts("mic", endedAt: 23))
      XCTAssertTrue(activity.accepts("mic", endedAt: 24))
    }
  }
}
