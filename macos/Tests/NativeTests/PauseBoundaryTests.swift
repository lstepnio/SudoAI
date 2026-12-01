import Foundation
import SudoCore
import XCTest

@testable import SudoAI

private final class BoundaryClock {
  var time = 1000.0
}

final class PauseBoundaryTests: XCTestCase {
  private var root: URL!
  override func setUp() {
    root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
  }
  override func tearDown() { try? FileManager.default.removeItem(at: root) }

  private func samples(_ chunk: Upload, in store: CaptureStore) throws -> [Int16] {
    try store.body(chunk).dropFirst(44).withUnsafeBytes {
      Array($0.bindMemory(to: Int16.self)).map { Int16(littleEndian: $0) }
    }
  }
  private func start(_ chunk: Upload) throws -> Int {
    let url = try XCTUnwrap(URLComponents(string: "https://fixture.test" + chunk.path))
    return try XCTUnwrap(Int(try XCTUnwrap(url.queryItems?.first { $0.name == "start_ms" }?.value)))
  }

  func testFractionalSampleCutoffAcrossRatesAndLongUptime() throws {
    for rate in [16000, 44100, 48000, 96000] {
      let directory = root.appendingPathComponent(String(rate))
      let store = try CaptureStore(root: directory)
      let id = try store.begin(
        owner: "fixture", server: "https://fixture.test", title: "Fractional", holdUploads: true)
      let clock = BoundaryClock()
      clock.time = 10_000_000
      let origin = clock.time
      let sink = CaptureSink(store: store, clock: { clock.time })
      sink.configure(id: id, origin: origin, paused: false)
      clock.time += 1.123456
      let boundary = sink.configure(id: id, origin: origin, paused: false)
      // The cutoff is in the middle of a sample at 44.1 kHz. Prefix markers
      // must never survive, even after floating-point rounding at long uptime.
      let count = rate / 100
      let prefixCount = Int(ceil(Double(count) / 2))
      let pcm =
        [Int16](repeating: 30000, count: prefixCount)
        + [Int16](repeating: 123, count: count - prefixCount)
      clock.time = boundary + Double(count) / Double(rate) / 2
      sink.receive(pcm, rate: rate, track: "mic")
      sink.drain()
      try store.finish(id, duration: 2000)
      let chunk = try XCTUnwrap(store.history()[0].uploads.first { $0.mime == "audio/wav" })
      let saved = try samples(chunk, in: store)
      XCTAssertFalse(saved.isEmpty)
      XCTAssertTrue(saved.allSatisfy { $0 == 123 }, "rate \(rate)")
      XCTAssertGreaterThanOrEqual(try start(chunk), Int((boundary - origin) * 1000))
      // A conservative ceil may discard one extra rounding-edge sample.
      XCTAssertLessThanOrEqual(abs(saved.count - (count - prefixCount)), 1)
    }
  }

  func testRepeatedShortPausesKeepTheirGapsAndRejectOldBuffers() throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(
      owner: "fixture", server: "https://fixture.test", title: "Rapid pauses", holdUploads: true)
    let clock = BoundaryClock()
    let sink = CaptureSink(store: store, clock: { clock.time })
    sink.configure(id: id, origin: 1000, paused: false)
    for round in 0..<10 {
      clock.time = 1000.1 + Double(round) * 0.02
      sink.configure(id: id, origin: 1000, paused: true)
      try store.flush(id)
      let pauseStart = clock.time
      clock.time += 0.005
      let resume = sink.configure(id: id, origin: 1000, paused: false)
      try store.gap(
        id, track: "mic", start: Int((pauseStart - 1000) * 1000),
        end: Int((resume - 1000) * 1000), reason: "Paused by user")
      // Simulate old source buffers arriving only after this rapid Resume.
      sink.receive([30000, 30000], rate: 48000, track: "mic", endedAt: pauseStart)
      clock.time += 0.005
      sink.receive([Int16](repeating: Int16(round + 1), count: 48), rate: 48000, track: "mic")
      sink.drain()
    }
    try store.finish(id, duration: 400)
    let chunks = store.history()[0].uploads.filter { $0.mime == "audio/wav" }
    XCTAssertEqual(chunks.count, 10)
    for (round, chunk) in chunks.enumerated() {
      XCTAssertEqual(try samples(chunk, in: store), [Int16](repeating: Int16(round + 1), count: 48))
    }
    XCTAssertEqual(store.history()[0].uploads.filter { $0.path.contains("/gaps/") }.count, 10)
  }

  func testStopWhilePausedThenNewSessionRejectsOldAudio() throws {
    let store = try CaptureStore(root: root)
    let first = try store.begin(
      owner: "fixture", server: "https://fixture.test", title: "First", holdUploads: true)
    let clock = BoundaryClock()
    let sink = CaptureSink(store: store, clock: { clock.time })
    sink.configure(id: first, origin: 1000, paused: false)
    clock.time = 1000.1
    sink.receive([11, 12], rate: 48000, track: "mic")
    sink.drain()
    clock.time = 1000.2
    sink.configure(id: first, origin: 1000, paused: true)
    try store.flush(first)
    sink.configure(id: nil, origin: 1000, paused: true)
    try store.finish(first, duration: 200)
    sink.receive([30000], rate: 48000, track: "mic")
    let second = try store.begin(
      owner: "fixture", server: "https://fixture.test", title: "Second", holdUploads: true)
    clock.time = 1001
    sink.configure(id: second, origin: 1001, paused: false)
    sink.receive([30000], rate: 48000, track: "mic", endedAt: 1000.9)
    clock.time = 1001.1
    sink.receive([21, 22], rate: 48000, track: "mic")
    sink.drain()
    sink.configure(id: nil, origin: 1001, paused: true)
    try store.finish(second, duration: 100)
    let firstChunk = try XCTUnwrap(
      store.history().first { $0.id == first }?.uploads.first { $0.mime == "audio/wav" })
    let secondChunk = try XCTUnwrap(
      store.history().first { $0.id == second }?.uploads.first { $0.mime == "audio/wav" })
    XCTAssertEqual(try samples(firstChunk, in: store), [11, 12])
    XCTAssertEqual(try samples(secondChunk, in: store), [21, 22])
    XCTAssertTrue(store.history().allSatisfy { $0.finalized && $0.isUploadHeld })
  }

  func testInvalidAndOutOfRangeTimestampsCannotTrapOrSaveSamples() throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(
      owner: "fixture", server: "https://fixture.test", title: "Invalid clocks", holdUploads: true)
    let clock = BoundaryClock()
    let sink = CaptureSink(store: store, clock: { clock.time })
    sink.configure(id: id, origin: 1000, paused: false)
    for time in [Double.nan, .infinity, -.infinity, .greatestFiniteMagnitude, -1] {
      sink.receive([30000], rate: 48000, track: "mic", endedAt: time)
    }
    sink.receive([30000], rate: 0, track: "mic")
    sink.receive([], rate: 48000, track: "mic")
    clock.time = .nan
    sink.configure(id: id, origin: 1000, paused: false)
    clock.time = 1001
    sink.receive([30000], rate: 48000, track: "mic")
    sink.drain()
    try store.finish(id, duration: 1000)
    XCTAssertTrue(store.history()[0].uploads.allSatisfy { $0.mime != "audio/wav" })
  }

  func testStorageFailureClosesSinkBeforeLaterCallbacks() throws {
    let store = try CaptureStore(root: root)
    let id = try store.begin(
      owner: "fixture", server: "https://fixture.test", title: "Write failure", holdUploads: true)
    let clock = BoundaryClock()
    let sink = CaptureSink(store: store, clock: { clock.time })
    var failures = 0
    sink.failure = { _ in failures += 1 }
    sink.configure(id: id, origin: 1000, paused: false)
    // Fault only this temporary fixture: block atomic index replacement.
    let index = root.appendingPathComponent("index.json")
    let backup = root.appendingPathComponent("index.saved")
    try FileManager.default.moveItem(at: index, to: backup)
    try FileManager.default.createDirectory(at: index, withIntermediateDirectories: false)
    clock.time = 1000.1
    sink.receive([11, 12], rate: 48000, track: "mic")
    sink.drain()
    XCTAssertEqual(failures, 1)
    let wav = root.appendingPathComponent("\(id)-mic-0.wav")
    let size = try Data(contentsOf: wav).count
    try FileManager.default.removeItem(at: index)
    try FileManager.default.moveItem(at: backup, to: index)
    // Restoring storage does not implicitly restart the closed capture gate.
    clock.time = 1000.2
    sink.receive([30000, 30000], rate: 48000, track: "mic")
    sink.drain()
    XCTAssertEqual(failures, 1)
    XCTAssertEqual(try Data(contentsOf: wav).count, size)
  }
}
