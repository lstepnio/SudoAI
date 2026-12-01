import AppKit
import SudoCore
import SwiftUI
import XCTest

@testable import SudoAI

final class RecorderWindowTests: XCTestCase {
  @MainActor
  private func attribute(_ node: NSObject, _ name: String) -> Any? {
    let selector = NSSelectorFromString(name)
    guard node.responds(to: selector) else { return nil }
    return node.perform(selector)?.takeUnretainedValue()
  }

  @MainActor
  private func elements(_ root: NSObject, depth: Int = 0) -> [NSObject] {
    guard depth < 24 else { return [] }
    var children = attribute(root, "accessibilityChildren") as? [NSObject] ?? []
    for key in [
      "accessibilityChildrenInNavigationOrder", "accessibilityContents",
      "accessibilityVisibleChildren",
    ] {
      for child in attribute(root, key) as? [NSObject] ?? []
      where child !== root && !children.contains(where: { $0 === child }) {
        children.append(child)
      }
    }
    if let scroll = root as? NSScrollView, let document = scroll.documentView {
      children.append(document)
    }
    return [root] + children.flatMap { elements($0, depth: depth + 1) }
  }

  @MainActor
  private func screenshot(_ view: NSView, _ name: String) throws {
    guard let path = ProcessInfo.processInfo.environment["SUDOAI_PREVIEW_DIRECTORY"] else { return }
    view.layoutSubtreeIfNeeded()
    let bitmap = try XCTUnwrap(view.bitmapImageRepForCachingDisplay(in: view.bounds))
    view.cacheDisplay(in: view.bounds, to: bitmap)
    let data = try XCTUnwrap(bitmap.representation(using: .png, properties: [:]))
    try data.write(to: URL(fileURLWithPath: path).appendingPathComponent("mac-" + name + ".png"))
  }

  @MainActor
  func testRecorderKeyboardFocusAndHistoryAccessibility() async throws {
    _ = NSApplication.shared
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: root) }
    let auth = Auth(storage: CredentialStorage(persistsCredentials: false))
    await auth.restoreTask?.value
    let model = Model(root: root, auth: auth, automaticSync: false)
    let window = NSWindow(
      contentRect: NSRect(x: 0, y: 0, width: 480, height: 540),
      styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
    window.title = "SudoAI · Local UI fixture"
    window.isReleasedWhenClosed = false
    let view = NSHostingView(
      rootView: MainView(model: model, auth: auth).environment(\.accessibilityEnabled, true))
    window.contentView = view
    window.appearance = NSAppearance(named: .aqua)
    window.makeKeyAndOrderFront(nil)
    defer { window.close() }
    try await Task.sleep(for: .milliseconds(200))
    try screenshot(view, "signin")

    let credential = Credential(
      token: "fixture", owner: "studio", name: "Studio account", server: "https://127.0.0.1:1")
    auth.credential = credential
    model.title = "Studio design review"
    try await Task.sleep(for: .milliseconds(250))
    func labels() -> [String] {
      elements(window).flatMap { node in
        ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
          attribute(node, $0) as? String
        }
      }
    }
    XCTAssertTrue(labels().contains("Start recording"), "\(labels())")
    window.recalculateKeyViewLoop()
    window.selectNextKeyView(nil)
    XCTAssertNotNil(window.firstResponder as? NSView)
    try screenshot(view, "recorder")

    _ = try model.beginLocalRecording(credential)
    model.togglePause()
    try await Task.sleep(for: .milliseconds(200))
    XCTAssertTrue(labels().contains("Bookmark"), "\(labels())")
    XCTAssertTrue(labels().contains("Stop & save"))
    try screenshot(view, "paused")
    await model.stop()
    try await Task.sleep(for: .milliseconds(200))
    let history = try XCTUnwrap(
      elements(window).compactMap { $0 as? any NSAccessibilityProtocol }
        .first {
          $0.accessibilityLabel() == "Local history" && $0.accessibilityRole() == .radioButton
        })
    _ = history.accessibilityPerformPress()
    try await Task.sleep(for: .milliseconds(250))
    XCTAssertTrue(labels().contains("Resume upload"), "\(labels())")
    try screenshot(view, "history")
  }
}
