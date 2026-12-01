import XCTest

@testable import SudoAI

private actor DeniedPermission {
  let entered: XCTestExpectation
  private var continuation: CheckedContinuation<Bool, Never>?
  init(entered: XCTestExpectation) { self.entered = entered }
  func wait() async -> Bool {
    await withCheckedContinuation {
      continuation = $0
      entered.fulfill()
    }
  }
  func deny() {
    continuation?.resume(returning: false)
    continuation = nil
  }
}

final class AudioStartTests: XCTestCase {
  func testStopBeforeAsyncStartBodyCancelsWithoutRequestingPermission() async throws {
    let input = AudioInput()
    let request = input.prepareStart()
    input.stop()
    var authorizationCalls = 0
    do {
      try await input.start(
        device: nil, request: request,
        authorize: {
          authorizationCalls += 1
          return false  // No device activation even if cancellation regresses.
        })
      XCTFail("A cancelled start must not succeed")
    } catch { XCTAssertTrue(error.localizedDescription.contains("cancelled")) }
    XCTAssertEqual(authorizationCalls, 0)
    // A fresh generation remains usable and reaches the injected denied prompt.
    let fresh = input.prepareStart()
    do {
      try await input.start(device: nil, request: fresh, authorize: { false })
      XCTFail("Synthetic permission denial must fail")
    } catch { XCTAssertTrue(error.localizedDescription.contains("permission blocked")) }
  }

  func testStopDuringPermissionWaitRejectsOldCompletion() async throws {
    let input = AudioInput()
    let entered = expectation(description: "Synthetic permission request suspended")
    let permission = DeniedPermission(entered: entered)
    let request = input.prepareStart()
    let pending = Task {
      try await input.start(device: nil, request: request, authorize: { await permission.wait() })
    }
    await fulfillment(of: [entered], timeout: 2)
    input.stop()
    let next = input.prepareStart()
    XCTAssertNotEqual(request, next)
    await permission.deny()
    do {
      try await pending.value
      XCTFail("An old permission completion must not succeed")
    } catch { XCTAssertTrue(error.localizedDescription.contains("cancelled")) }
  }
}
