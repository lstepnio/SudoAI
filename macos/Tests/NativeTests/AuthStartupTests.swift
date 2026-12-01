import Foundation
import SudoCore
import XCTest

@testable import SudoAI

private final class RestoreFixture: @unchecked Sendable {
  let gate = DispatchSemaphore(value: 0)
  let entered = XCTestExpectation(description: "Background restore entered")
  private let lock = NSLock()
  private var attempts = 0
  func failOnce() throws -> Credential? {
    lock.lock()
    attempts += 1
    let attempt = attempts
    lock.unlock()
    if attempt == 1 { throw AppError.message("fixture inaccessible") }
    return Self.credential
  }
  static var credential: Credential {
    Credential(
      token: "synthetic-token", owner: "fixture", name: "Fixture", server: "https://fixture.test")
  }
  func blocked() -> Credential? {
    XCTAssertFalse(Thread.isMainThread)
    entered.fulfill()
    _ = gate.wait(timeout: .now() + 5)
    return Self.credential
  }
}

private final class MutationFixture: @unchecked Sendable {
  let gate = DispatchSemaphore(value: 0)
  let entered = XCTestExpectation(description: "Secure write blocked")
  private let lock = NSLock()
  private var writes = 0
  var count: Int { lock.withLock { writes } }
  func save() {
    let n = lock.withLock {
      writes += 1
      return writes
    }
    if n == 1 {
      entered.fulfill()
      _ = gate.wait(timeout: .now() + 5)
    }
  }
}

final class AuthStartupTests: XCTestCase {
  private func storage(_ load: @escaping @Sendable () throws -> Credential?) -> CredentialStorage {
    CredentialStorage(
      load: load, save: { _ in XCTFail("Unexpected save") }, clear: { XCTFail("Unexpected clear") })
  }
  func testLegacyPromptSuppressionIsConfiguredOnceAcrossConcurrentOperations() async throws {
    let calls = LockedStatusCounter()
    let interaction = LegacyKeychainInteraction { calls.record(status: 0) }
    try await withThrowingTaskGroup(of: Void.self) { group in
      for _ in 0..<20 { group.addTask { try interaction.prepare() } }
      try await group.waitForAll()
    }
    XCTAssertEqual(calls.count, 1)
  }

  func testLegacyPromptSuppressionFailureStaysFailClosed() {
    let calls = LockedStatusCounter()
    let interaction = LegacyKeychainInteraction { calls.record(status: -50) }
    for _ in 0..<2 {
      XCTAssertThrowsError(try interaction.prepare()) { error in
        XCTAssertTrue(error.localizedDescription.contains("Cannot disable Keychain interaction"))
      }
    }
    XCTAssertEqual(calls.count, 1)
  }

  func testPersistentSignInRequiresPinnedLeafAndExplicitEnable() {
    let leaf = Data("synthetic signing certificate".utf8)
    let pin = sha256(leaf)
    XCTAssertTrue(
      SignInPersistencePolicy.enabled(
        requested: true, pinnedCertificate: pin, leafCertificate: leaf))
    XCTAssertTrue(
      SignInPersistencePolicy.enabled(
        requested: true, pinnedCertificate: pin.uppercased(), leafCertificate: leaf))
    XCTAssertFalse(
      SignInPersistencePolicy.enabled(
        requested: false, pinnedCertificate: pin, leafCertificate: leaf))
    XCTAssertFalse(
      SignInPersistencePolicy.enabled(requested: true, pinnedCertificate: pin, leafCertificate: nil)
    )
    XCTAssertFalse(
      SignInPersistencePolicy.enabled(
        requested: true, pinnedCertificate: nil, leafCertificate: leaf))
    XCTAssertFalse(
      SignInPersistencePolicy.enabled(
        requested: true, pinnedCertificate: String(repeating: "g", count: 64), leafCertificate: leaf
      ))
    XCTAssertFalse(
      SignInPersistencePolicy.enabled(
        requested: true, pinnedCertificate: pin, leafCertificate: Data("other signer".utf8)))
  }

  @MainActor func testRevokedSignOutClearsMemoryEvenWhenSecureDeleteIsDenied() async {
    let auth = Auth(
      storage: CredentialStorage(
        load: { nil }, save: { _ in }, clear: { throw AppError.message("fixture denied") }))
    await auth.restoreTask?.value
    await auth.acceptVerifiedCredential(RestoreFixture.credential)
    XCTAssertNotNil(auth.credential)
    await auth.finishRevokedSignOut()
    XCTAssertNil(auth.credential)
    XCTAssertTrue(auth.status.hasPrefix("Signed out"))
    XCTAssertTrue(auth.status.contains("revoked"))
  }

  @MainActor func testDevelopmentSessionNeverReadsWritesOrClearsKeychain() async throws {
    let storage = CredentialStorage(
      load: {
        XCTFail("Development build must not read Keychain")
        return nil
      },
      save: { _ in XCTFail("Development build must not write Keychain") },
      clear: { XCTFail("Development build must leave old items alone") },
      persistsCredentials: false)
    let auth = Auth(storage: storage)
    await auth.restoreTask?.value
    XCTAssertNil(auth.credential)
    await auth.acceptVerifiedCredential(RestoreFixture.credential)
    XCTAssertEqual(auth.credential?.owner, "fixture")
    XCTAssertTrue(auth.status.contains("for this session"))
    try await storage.clear()
    let restored = try await storage.load()
    XCTAssertNil(restored)
  }

  @MainActor func testVerifiedSignInRemainsUsableWhenSecureSaveIsDenied() async {
    let auth = Auth(
      storage: CredentialStorage(
        load: { nil }, save: { _ in throw AppError.message("fixture denied") },
        clear: { XCTFail("Must not delete an inaccessible existing item") }))
    await auth.restoreTask?.value
    await auth.acceptVerifiedCredential(RestoreFixture.credential)
    XCTAssertEqual(auth.credential?.owner, "fixture")
    XCTAssertTrue(auth.status.contains("for this session"))
    XCTAssertTrue(auth.status.contains("after quitting"))
  }

  @MainActor func testBlockedSaveTimesOutWithoutBlockingVerifiedSession() async {
    let fixture = MutationFixture()
    let auth = Auth(
      storage: CredentialStorage(
        load: { nil }, save: { _ in fixture.save() }, clear: {}, timeout: 0.1))
    defer { fixture.gate.signal() }
    await auth.restoreTask?.value
    let accepting = Task { await auth.acceptVerifiedCredential(RestoreFixture.credential) }
    await fulfillment(of: [fixture.entered], timeout: 2)
    XCTAssertEqual(auth.credential?.owner, "fixture")
    await accepting.value
    XCTAssertTrue(auth.status.contains("for this session"))
    XCTAssertEqual(auth.credential?.owner, "fixture")
  }

  @MainActor func testRestoreTimeoutCannotOverwriteLaterVerifiedSignIn() async {
    let fixture = RestoreFixture()
    let auth = Auth(
      storage: CredentialStorage(
        load: { fixture.blocked() }, save: { _ in }, clear: {}, timeout: 0.1))
    defer { fixture.gate.signal() }
    await fulfillment(of: [fixture.entered], timeout: 2)
    await auth.restoreTask?.value
    XCTAssertNil(auth.credential)
    XCTAssertTrue(auth.status.contains("unavailable"))
    await auth.acceptVerifiedCredential(RestoreFixture.credential)
    fixture.gate.signal()
    XCTAssertEqual(auth.credential?.owner, "fixture")
    XCTAssertEqual(auth.status, "Signed in as Fixture")
  }

  func testQueuedTimedOutMutationIsSkippedWhenBlockedWriterReturns() async throws {
    let fixture = MutationFixture()
    let store = CredentialStorage(
      load: { nil }, save: { _ in fixture.save() }, clear: {}, timeout: 0.1)
    defer { fixture.gate.signal() }
    let first = Task { try await store.save(RestoreFixture.credential) }
    await fulfillment(of: [fixture.entered], timeout: 2)
    do {
      try await store.save(RestoreFixture.credential)
      XCTFail("Queued save must time out")
    } catch { XCTAssertTrue(error.localizedDescription.contains("did not respond")) }
    do {
      try await first.value
      XCTFail("Blocked save must time out")
    } catch { XCTAssertTrue(error.localizedDescription.contains("did not respond")) }
    fixture.gate.signal()
    try await store.clear()  // Barrier behind both writes on the mutation queue.
    XCTAssertEqual(fixture.count, 1)
  }

  @MainActor func testBlockedRestoreReturnsImmediatelyAndMainActorStaysResponsive() async {
    let fixture = RestoreFixture()
    let auth = Auth(storage: storage { fixture.blocked() })
    XCTAssertNil(auth.credential)
    XCTAssertEqual(auth.status, "Loading saved sign-in securely")
    await fulfillment(of: [fixture.entered], timeout: 2)
    // This main-actor turn runs while the background storage operation is blocked.
    XCTAssertNil(auth.credential)
    fixture.gate.signal()
    await auth.restoreTask?.value
    XCTAssertEqual(auth.credential?.owner, "fixture")
    XCTAssertEqual(auth.status, "Signed in as Fixture")
  }
  @MainActor func testBlockedRestoreDoesNotBlockSecureSave() async throws {
    let fixture = RestoreFixture()
    let saved = expectation(description: "Secure save completed despite blocked read")
    let storage = CredentialStorage(
      load: { fixture.blocked() },
      save: { credential in
        XCTAssertFalse(Thread.isMainThread)
        XCTAssertEqual(credential.owner, "fixture")
        saved.fulfill()
      }, clear: { XCTFail("Unexpected clear") })
    let auth = Auth(storage: storage)
    defer { fixture.gate.signal() }
    await fulfillment(of: [fixture.entered], timeout: 2)
    let save = Task { try await storage.save(RestoreFixture.credential) }
    await fulfillment(of: [saved], timeout: 1)
    try await save.value
    fixture.gate.signal()
    await auth.restoreTask?.value
  }
  @MainActor func testFailureCanRetryWithoutClearingStoredCredential() async {
    let fixture = RestoreFixture()
    let auth = Auth(storage: storage { try fixture.failOnce() })
    await auth.restoreTask?.value
    XCTAssertNil(auth.credential)
    XCTAssertTrue(auth.status.contains("fixture inaccessible"))
    auth.restoreSavedCredential()
    await auth.restoreTask?.value
    XCTAssertEqual(auth.credential?.owner, "fixture")
  }
  @MainActor func testLateRestoreCannotOverrideExplicitSignOut() async {
    let fixture = RestoreFixture()
    let auth = Auth(storage: storage { fixture.blocked() })
    await fulfillment(of: [fixture.entered], timeout: 2)
    await auth.signOut()
    fixture.gate.signal()
    await auth.restoreTask?.value
    XCTAssertNil(auth.credential)
    XCTAssertTrue(auth.status.hasPrefix("Signed out"))
  }
  @MainActor func testLateRestoreCannotOverrideNewCallbackAction() async {
    let fixture = RestoreFixture()
    let auth = Auth(storage: storage { fixture.blocked() })
    await fulfillment(of: [fixture.entered], timeout: 2)
    await auth.callback(URL(string: "sudoai://auth/callback")!)
    let status = auth.status
    fixture.gate.signal()
    await auth.restoreTask?.value
    XCTAssertNil(auth.credential)
    XCTAssertEqual(auth.status, status)
    XCTAssertTrue(status.contains("unsolicited"))
  }
}

private final class LockedStatusCounter: @unchecked Sendable {
  private let lock = NSLock()
  private var calls = 0
  var count: Int { lock.withLock { calls } }
  func record(status: Int32) -> Int32 {
    lock.withLock { calls += 1 }
    return status
  }
}
