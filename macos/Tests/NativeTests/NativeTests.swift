import AppKit
import CoreText
import Foundation
import SudoCore
import Vision
import XCTest

@testable import SudoAI

final class MockHTTP: URLProtocol {
  static var code = 204
  static var requests: [URLRequest] = []
  static var onRequest: (() -> Void)?
  static var responseError: URLError?
  override class func canInit(with request: URLRequest) -> Bool { true }
  override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
  override func startLoading() {
    Self.requests.append(request)
    Self.onRequest?()
    if let error = Self.responseError {
      client?.urlProtocol(self, didFailWithError: error)
      return
    }
    client?.urlProtocol(
      self,
      didReceive: HTTPURLResponse(
        url: request.url!, statusCode: Self.code, httpVersion: nil, headerFields: nil)!,
      cacheStoragePolicy: .notAllowed)
    client?.urlProtocol(self, didLoad: Data())
    client?.urlProtocolDidFinishLoading(self)
  }
  override func stopLoading() {}
}
final class NativeTests: XCTestCase {
  var root: URL!
  override func setUpWithError() throws {
    root = FileManager.default.temporaryDirectory.appendingPathComponent("SudoAI-native-\(UUID())")
    MockHTTP.requests = []
    MockHTTP.onRequest = nil
    MockHTTP.responseError = nil
    MockHTTP.code = 204
  }
  override func tearDownWithError() throws { try? FileManager.default.removeItem(at: root) }
  func uploader(_ store: CaptureStore) -> Uploader {
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [MockHTTP.self]
    return Uploader(store: store, session: URLSession(configuration: config))
  }
  func testOptionalLiveConfigAndPreviewFailuresDoNotStarveFinalUpload() async throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(owner: "alice", server: "https://a.test", title: "Synthetic live", liveTranscription: true)
    try store.append(id, track: "mic", pcm: [Int16](repeating: 1, count: 1000), rate: 1000, at: 0)
    try store.finish(id, duration: 1000)
    MockHTTP.onRequest = {
      MockHTTP.code = MockHTTP.requests.last!.url!.path.contains("/live") ? 502 : 204
    }
    _ = await uploader(store).run(Credential(token: "fixture", owner: "alice", name: "Alice", server: "https://a.test"))
    XCTAssertTrue(MockHTTP.requests.last!.url!.path.hasSuffix("/finalize"))
    XCTAssertEqual(store.history().first?.pending, 0)
  }
  func testOwnerAndOriginBoundUploadAndDurableAck() async throws {
    let store = try CaptureStore(root: root)
    let alice = try store.begin(owner: "alice", server: "https://a.test", title: "Owned")
    try store.append(alice, track: "mic", pcm: [1, 2, 3, 4], rate: 16000, at: 0)
    try store.finish(alice, duration: 1)
    let other = try store.begin(owner: "bob", server: "https://a.test", title: "Other account")
    try store.finish(other, duration: 0)
    let origin = try store.begin(owner: "alice", server: "https://b.test", title: "Other service")
    try store.finish(origin, duration: 0)
    let result = await uploader(store).run(
      Credential(token: "fixture", owner: "alice", name: "Alice", server: "https://a.test"))
    XCTAssertEqual(result, "Uploads up to date")
    XCTAssertEqual(MockHTTP.requests.count, 3)
    XCTAssertTrue(
      MockHTTP.requests.allSatisfy { $0.url!.absoluteString.contains(alice.uuidString) })
    XCTAssertTrue(MockHTTP.requests.last!.url!.path.hasSuffix("/finalize"))
    let chunk = try XCTUnwrap(
      MockHTTP.requests.first { $0.value(forHTTPHeaderField: "Content-Type") == "audio/wav" })
    XCTAssertEqual(chunk.value(forHTTPHeaderField: "X-Content-SHA256")?.count, 64)
    XCTAssertEqual(chunk.value(forHTTPHeaderField: "Authorization"), "Bearer fixture")
    XCTAssertEqual(store.history().first { $0.id == alice }?.pending, 0)
    XCTAssertEqual(store.history().first { $0.id == other }?.pending, 2)
    XCTAssertEqual(store.history().first { $0.id == origin }?.pending, 2)
  }
  func testLegacyAndNewHeldCapturesMakeNoRequestsUntilSelectedResume() async throws {
    let original = try CaptureStore(root: root)
    let legacy = try original.begin(owner: "a", server: "https://a.test", title: "Legacy")
    try original.finish(legacy, duration: 0)
    let index = root.appendingPathComponent("index.json")
    var rows = try JSONSerialization.jsonObject(with: Data(contentsOf: index)) as! [[String: Any]]
    rows[0].removeValue(forKey: "uploadHeld")
    try JSONSerialization.data(withJSONObject: rows).write(to: index)
    let store = try CaptureStore(root: root)
    let held = try store.begin(owner: "a", server: "https://a.test", title: "New held", holdUploads: true)
    try store.finish(held, duration: 0)
    let credential = Credential(token: "fixture", owner: "a", name: "A", server: "https://a.test")
    let client = uploader(store)
    _ = await client.run(credential)
    XCTAssertEqual(MockHTTP.requests.count, 0)
    try store.setUploadHeld(held, held: false, owner: "a", server: "https://a.test")
    _ = await client.run(credential)
    XCTAssertEqual(MockHTTP.requests.count, 2)
    XCTAssertTrue(MockHTTP.requests.allSatisfy { $0.url!.path.contains(held.uuidString) })
    XCTAssertEqual(store.history().first { $0.id == legacy }?.pending, 2)
    XCTAssertTrue(store.history().first { $0.id == legacy }!.isUploadHeld)
  }
  func testHoldingDuringInFlightRequestStopsRemainingItems() async throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(owner: "a", server: "https://a.test", title: "In flight")
    try store.finish(id, duration: 0)
    MockHTTP.onRequest = {
      do { try store.setUploadHeld(id, held: true, owner: "a", server: "https://a.test") }
      catch { XCTFail("Cannot hold fixture: \(error)") }
    }
    _ = await uploader(store).run(
      Credential(token: "fixture", owner: "a", name: "A", server: "https://a.test"))
    XCTAssertEqual(MockHTTP.requests.count, 1)
    XCTAssertEqual(store.history()[0].pending, 1)
    XCTAssertTrue(store.history()[0].isUploadHeld)
  }
  func testExpiredTokenPreservesAllQueueEntriesAndBytes() async throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(owner: "a", server: "https://a.test", title: "Expired")
    try store.finish(id, duration: 0)
    MockHTTP.code = 401
    let result = await uploader(store).run(
      Credential(token: "expired", owner: "a", name: "A", server: "https://a.test"))
    XCTAssertTrue(result.contains("Sign-in expired"))
    XCTAssertEqual(MockHTTP.requests.count, 1)
    XCTAssertEqual(store.history()[0].pending, 2)
    for item in store.history()[0].uploads { XCTAssertFalse(try store.body(item).isEmpty) }
  }
  func testGoneAfterHoldKeepsSessionAndPendingBytesAfterReopen() async throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(owner: "a", server: "https://a.test", title: "Held on response")
    try store.finish(id, duration: 0)
    let original = try store.history()[0].uploads.map { try store.body($0) }
    MockHTTP.code = 410
    MockHTTP.onRequest = {
      do { try store.setUploadHeld(id, held: true, owner: "a", server: "https://a.test") }
      catch { XCTFail("Cannot hold fixture: \(error)") }
    }
    _ = await uploader(store).run(
      Credential(token: "fixture", owner: "a", name: "A", server: "https://a.test"))
    let reopened = try CaptureStore(root: root)
    let held = try XCTUnwrap(reopened.history().first)
    XCTAssertEqual(MockHTTP.requests.count, 1)
    XCTAssertTrue(held.isUploadHeld)
    XCTAssertNotEqual(held.retired, true)
    XCTAssertEqual(held.pending, 2)
    XCTAssertEqual(try held.uploads.map { try reopened.body($0) }, original)
  }
  func testFailedHoldWriteBlocksUploadForCurrentProcess() async throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(owner: "a", server: "https://a.test", title: "Hold write failure")
    try store.finish(id, duration: 0)
    let index = root.appendingPathComponent("index.json")
    try FileManager.default.removeItem(at: index)
    try FileManager.default.createDirectory(at: index, withIntermediateDirectories: false)
    XCTAssertThrowsError(
      try store.setUploadHeld(id, held: true, owner: "a", server: "https://a.test"))
    _ = await uploader(store).run(
      Credential(token: "fixture", owner: "a", name: "A", server: "https://a.test"))
    XCTAssertTrue(store.history()[0].isUploadHeld)
    XCTAssertEqual(store.history()[0].pending, 2)
    XCTAssertTrue(MockHTTP.requests.isEmpty)
  }
  func testConflictStopsBeforeFinalizeAndPreservesQueue() async throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(owner: "a", server: "https://a.test", title: "Conflict")
    try store.finish(id, duration: 0)
    MockHTTP.code = 409
    let result = await uploader(store).run(
      Credential(token: "x", owner: "a", name: "A", server: "https://a.test"))
    XCTAssertTrue(result.contains("409"))
    XCTAssertEqual(MockHTTP.requests.count, 1)
    XCTAssertEqual(store.history()[0].pending, 2)
  }
  func testOlderConflictDoesNotStarveHealthySessionAcrossPasses() async throws {
    let store = try CaptureStore(root: root)
    let old = try store.begin(owner: "a", server: "https://a.test", title: "Conflict")
    try store.finish(old, duration: 0)
    let healthy = try store.begin(owner: "a", server: "https://a.test", title: "Healthy")
    try store.finish(healthy, duration: 0)
    let credential = Credential(token: "fixture", owner: "a", name: "A", server: "https://a.test")
    let client = uploader(store)
    MockHTTP.onRequest = {
      MockHTTP.code = MockHTTP.requests.last!.url!.path.contains(old.uuidString) ? 409 : 204
    }
    for pass in 0..<2 {
      let result = await client.run(credential)
      XCTAssertTrue(result.contains("409"))
      XCTAssertTrue(result.contains("1 meeting(s) pending retry"))
      XCTAssertEqual(store.history().first { $0.id == old }?.pending, 2)
      XCTAssertEqual(store.history().first { $0.id == healthy }?.pending, 0)
      XCTAssertEqual(MockHTTP.requests.count, pass == 0 ? 3 : 4)
    }
    let recovered = try CaptureStore(root: root)
    XCTAssertEqual(recovered.history().first { $0.id == healthy }?.pending, 0)
    for item in recovered.history().first(where: { $0.id == old })!.uploads {
      XCTAssertFalse(try recovered.body(item).isEmpty)
    }
  }
  func testConflictThenExpiredTokenStopsBeforeThirdSession() async throws {
    let store = try CaptureStore(root: root)
    var ids: [UUID] = []
    for title in ["Conflict", "Expired", "Untouched"] {
      let id = try store.begin(owner: "a", server: "https://a.test", title: title)
      try store.finish(id, duration: 0)
      ids.append(id)
    }
    MockHTTP.onRequest = {
      MockHTTP.code = MockHTTP.requests.last!.url!.path.contains(ids[0].uuidString) ? 409 : 401
    }
    let result = await uploader(store).run(
      Credential(token: "fixture", owner: "a", name: "A", server: "https://a.test"))
    XCTAssertTrue(result.contains("Sign-in expired"))
    XCTAssertEqual(MockHTTP.requests.count, 2)
    XCTAssertFalse(MockHTTP.requests.contains { $0.url!.path.contains(ids[2].uuidString) })
    XCTAssertTrue(store.history().allSatisfy { $0.pending == 2 })
  }
  func testCancelledTransportStopsAccountPass() async throws {
    let store = try CaptureStore(root: root)
    for title in ["Cancelled", "Untouched"] {
      let id = try store.begin(owner: "a", server: "https://a.test", title: title)
      try store.finish(id, duration: 0)
    }
    MockHTTP.responseError = URLError(.cancelled)
    let result = await uploader(store).run(
      Credential(token: "fixture", owner: "a", name: "A", server: "https://a.test"))
    XCTAssertTrue(result.contains("cancelled"))
    XCTAssertEqual(MockHTTP.requests.count, 1)
    XCTAssertTrue(store.history().allSatisfy { $0.pending == 2 })
  }
  func testTimeoutAdvancesToHealthySession() async throws {
    let store = try CaptureStore(root: root)
    let old = try store.begin(owner: "a", server: "https://a.test", title: "Timeout")
    try store.finish(old, duration: 0)
    let healthy = try store.begin(owner: "a", server: "https://a.test", title: "Healthy")
    try store.finish(healthy, duration: 0)
    MockHTTP.onRequest = {
      MockHTTP.responseError =
        MockHTTP.requests.last!.url!.path.contains(old.uuidString)
        ? URLError(.timedOut) : nil
    }
    let result = await uploader(store).run(
      Credential(token: "fixture", owner: "a", name: "A", server: "https://a.test"))
    XCTAssertTrue(result.contains("pending retry"))
    XCTAssertEqual(MockHTTP.requests.count, 3)
    XCTAssertEqual(store.history().first { $0.id == healthy }?.pending, 0)
  }
  func testMissingOldBodyDoesNotStarveHealthySession() async throws {
    let store = try CaptureStore(root: root)
    let old = try store.begin(owner: "a", server: "https://a.test", title: "Missing body")
    try store.finish(old, duration: 0)
    let healthy = try store.begin(owner: "a", server: "https://a.test", title: "Healthy")
    try store.finish(healthy, duration: 0)
    let item = try XCTUnwrap(store.history().first { $0.id == old }?.uploads.first)
    try FileManager.default.removeItem(at: root.appendingPathComponent(item.file))
    let result = await uploader(store).run(
      Credential(token: "fixture", owner: "a", name: "A", server: "https://a.test"))
    XCTAssertTrue(result.contains("pending retry"))
    XCTAssertEqual(MockHTTP.requests.count, 2)
    XCTAssertTrue(MockHTTP.requests.allSatisfy { $0.url!.path.contains(healthy.uuidString) })
    XCTAssertEqual(store.history().first { $0.id == old }?.pending, 2)
    XCTAssertEqual(store.history().first { $0.id == healthy }?.pending, 0)
  }
  func testVisionRecognizesSyntheticMeetingFixture() throws {
    let context = try XCTUnwrap(
      CGContext(
        data: nil, width: 1200, height: 200, bitsPerComponent: 8, bytesPerRow: 4800,
        space: CGColorSpaceCreateDeviceRGB(),
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue))
    context.setFillColor(CGColor(gray: 1, alpha: 1))
    context.fill(CGRect(x: 0, y: 0, width: 1200, height: 200))
    let font = CTFontCreateWithName("Helvetica" as CFString, 48, nil)
    let text = NSAttributedString(
      string: "Project Orion launch Monday",
      attributes: [
        NSAttributedString.Key(kCTFontAttributeName as String): font,
        NSAttributedString.Key(kCTForegroundColorAttributeName as String): CGColor(
          gray: 0, alpha: 1),
      ])
    context.textPosition = CGPoint(x: 30, y: 80)
    CTLineDraw(CTLineCreateWithAttributedString(text), context)
    let image = try XCTUnwrap(context.makeImage())
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    try VNImageRequestHandler(cgImage: image).perform([request])
    let recognized =
      request.results?.compactMap { $0.topCandidates(1).first?.string }.joined(separator: " ") ?? ""
    XCTAssertTrue(recognized.contains("Project Orion"), recognized)
  }
  func testDeletedSessionIsNeverResurrectedAndPendingBytesRemain() async throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(owner: "a", server: "https://a.test", title: "Deleted")
    try store.moment(id, at: 100, text: "Pending", bookmark: true)
    try store.finish(id, duration: 100)
    MockHTTP.code = 410
    let client = uploader(store)
    let credential = Credential(token: "x", owner: "a", name: "A", server: "https://a.test")
    _ = await client.run(credential)
    XCTAssertEqual(store.history()[0].retired, true)
    XCTAssertEqual(MockHTTP.requests.count, 1)
    for item in store.history()[0].uploads { XCTAssertFalse(try store.body(item).isEmpty) }
    MockHTTP.code = 204
    _ = await client.run(credential)
    XCTAssertEqual(MockHTTP.requests.count, 1)
    let recovered = try CaptureStore(root: root)
    _ = await uploader(recovered).run(credential)
    XCTAssertEqual(MockHTTP.requests.count, 1)
  }
  func testPinnedOpusDecodesCV1AndDevKitDurations() throws {
    let macos = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
      .deletingLastPathComponent().deletingLastPathComponent()
    let bundled = macos.appendingPathComponent(
      "dist/SudoAI.app/Contents/Frameworks/libopus.0.dylib")
    let candidates = [
      bundled,
      macos.deletingLastPathComponent().appendingPathComponent(
        "dist/SudoAI.app/Contents/Frameworks/libopus.0.dylib"),
      macos.appendingPathComponent(".cache/opus-1.5.2/.libs/libopus.0.dylib"),
    ]
    guard let library = candidates.first(where: { FileManager.default.fileExists(atPath: $0.path) })
    else {
      throw XCTSkip("Run scripts/package.sh to build pinned libopus first")
    }
    let decoder = try OpusDecoder(libraryURL: library)
    XCTAssertEqual(try decoder.pcm(Data([0xf8, 0xff, 0xfe])).count, 320)
    XCTAssertEqual(try decoder.pcm(Data([0xf0, 0xff, 0xfe])).count, 160)
    XCTAssertThrowsError(try decoder.pcm(Data([255])))
  }
}
