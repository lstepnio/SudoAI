import AppKit
import SudoCore
import SwiftUI
import XCTest

@testable import SudoAI

final class RecorderJourneyTests: XCTestCase {
  @MainActor
  func testSavedStatusAndIndividualHoldsSurviveReopen() async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: root) }
    let c = Credential(
      token: "fixture", owner: "studio", name: "Studio account", server: "https://127.0.0.1:1")
    let auth = Auth(storage: CredentialStorage(load: { c }, save: { _ in }, clear: {}))
    await auth.restoreTask?.value
    let model = Model(root: root, auth: auth, automaticSync: false)
    model.title = "Studio design review"
    let id = try model.beginLocalRecording(c)
    model.sink.receive(
      [Int16](repeating: 42, count: 1600), rate: 16_000,
      track: "mic", endedAt: ProcessInfo.processInfo.systemUptime + 0.1)
    model.sink.drain()
    model.togglePause()
    XCTAssertTrue(model.paused)
    model.bookmarkText = "Brass finish"
    model.bookmark()
    XCTAssertTrue(model.lastBookmark?.hasSuffix("Brass finish") == true)
    XCTAssertEqual(model.status, "Bookmark saved")
    model.togglePause()
    await model.stop()
    XCTAssertEqual(model.status, "Saved on this Mac · Upload on hold")
    XCTAssertTrue(model.showHistory)
    XCTAssertEqual(model.lastSavedID, id)
    XCTAssertTrue(try XCTUnwrap(model.history.first).finalized)
    _ = try model.store.begin(
      owner: c.owner, server: c.server, title: "Interrupted session", holdUploads: true)
    let reopened = Model(root: root, auth: auth, automaticSync: false)
    let recovered = try XCTUnwrap(reopened.history.first { $0.id != id })
    XCTAssertEqual(recovered.recovered, true)
    XCTAssertTrue(recovered.finalized && recovered.isUploadHeld)
    reopened.setUploadHeld(try XCTUnwrap(reopened.history.first { $0.id == id }), held: false)
    XCTAssertFalse(try XCTUnwrap(reopened.history.first { $0.id == id }).isUploadHeld)
    XCTAssertTrue(try XCTUnwrap(reopened.history.first { $0.id == recovered.id }).isUploadHeld)
  }
}
