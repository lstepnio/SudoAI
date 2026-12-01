import AppKit
import CryptoKit
import Foundation
import LocalAuthentication
import Security
import SudoCore

final class OriginRedirects: NSObject, URLSessionTaskDelegate {
  func urlSession(
    _ session: URLSession, task: URLSessionTask,
    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
    completionHandler: @escaping (URLRequest?) -> Void
  ) {
    guard let original = task.originalRequest?.url, let next = request.url,
      next.scheme == "https", original.host == next.host, original.port == next.port
    else {
      completionHandler(nil)
      return
    }
    completionHandler(request)
  }
}
enum HTTP {
  static let session = URLSession(
    configuration: .ephemeral, delegate: OriginRedirects(), delegateQueue: nil)
}
struct Credential: Codable, Sendable {
  var token: String
  var owner: String
  var name: String
  var server: String
}
enum AppError: LocalizedError {
  case message(String)
  var errorDescription: String? {
    if case .message(let s) = self { return s }
    return nil
  }
}
enum SignInPersistencePolicy {
  static func enabled(requested: Bool, pinnedCertificate: String?, leafCertificate: Data?) -> Bool {
    guard requested, let pin = pinnedCertificate?.lowercased(), pin.count == 64,
      pin.allSatisfy({ $0.isHexDigit }), let leafCertificate
    else { return false }
    return sha256(leafCertificate) == pin
  }
}

/// LAContext does not suppress legacy file-Keychain authorization dialogs.
/// Keep the legacy API noninteractive for the lifetime of this process. Restoring
/// a previous global value around individual calls would race concurrent reads.
final class LegacyKeychainInteraction: @unchecked Sendable {
  static let live = LegacyKeychainInteraction {
    SecKeychainSetUserInteractionAllowed(false)
  }
  private let lock = NSLock()
  private var result: OSStatus?
  private let disable: @Sendable () -> OSStatus
  init(disable: @escaping @Sendable () -> OSStatus) { self.disable = disable }
  func prepare() throws {
    let status = lock.withLock {
      if let result { return result }
      let status = disable()
      result = status
      return status
    }
    guard status == errSecSuccess else {
      throw AppError.message("Cannot disable Keychain interaction (\(status))")
    }
  }
}

enum Vault {
  // A flag alone cannot enable persistence. The running, valid signed bundle
  // must carry the pinned leaf certificate that stays stable across updates.
  static let persistenceAllowed: Bool = {
    guard Bundle.main.object(forInfoDictionaryKey: "SudoAIUsePersistentSignIn") as? Bool == true
    else { return false }
    var code: SecCode?
    var staticCode: SecStaticCode?
    var info: CFDictionary?
    guard SecCodeCopySelf([], &code) == errSecSuccess, let code,
      SecCodeCopyStaticCode(code, [], &staticCode) == errSecSuccess, let staticCode,
      SecStaticCodeCheckValidity(staticCode, [], nil) == errSecSuccess,
      SecCodeCopySigningInformation(
        staticCode, SecCSFlags(rawValue: kSecCSSigningInformation), &info) == errSecSuccess,
      let metadata = info as? [String: Any],
      let certificates = metadata[kSecCodeInfoCertificates as String] as? [SecCertificate],
      let leaf = certificates.first
    else { return false }
    return SignInPersistencePolicy.enabled(
      requested: true,
      pinnedCertificate: Bundle.main.object(forInfoDictionaryKey: "SudoAISigningCertificateSHA256")
        as? String,
      leafCertificate: SecCertificateCopyData(leaf) as Data)
  }()
  private static var query: [String: Any] {
    let context = LAContext()
    context.interactionNotAllowed = true
    return [
      kSecUseAuthenticationContext as String: context,
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: "com.majjix.sudoai.native.stable.v1",
      kSecAttrAccount as String: "native-token",
    ]
  }
  static func load() throws -> Credential? {
    guard persistenceAllowed else { return nil }
    try LegacyKeychainInteraction.live.prepare()
    var q = query
    q[kSecReturnData as String] = true
    q[kSecMatchLimit as String] = kSecMatchLimitOne
    var result: CFTypeRef?
    let status = SecItemCopyMatching(q as CFDictionary, &result)
    if status == errSecItemNotFound { return nil }
    if status == errSecInteractionNotAllowed || status == errSecAuthFailed {
      throw AppError.message(
        "macOS denied silent access to saved sign-in. The Keychain may be locked or this app update may need authorization; the saved item was left unchanged."
      )
    }
    guard status == errSecSuccess, let data = result as? Data else {
      throw AppError.message("Keychain unavailable (\(status))")
    }
    return try JSONDecoder().decode(Credential.self, from: data)
  }
  static func save(_ credential: Credential) throws {
    guard persistenceAllowed else { throw AppError.message("Session sign-in only") }
    try LegacyKeychainInteraction.live.prepare()
    let data = try JSONEncoder().encode(credential)
    let status = SecItemUpdate(
      query as CFDictionary, [kSecValueData as String: data] as CFDictionary)
    if status == errSecItemNotFound {
      var q = query
      q[kSecValueData as String] = data
      q[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
      let s = SecItemAdd(q as CFDictionary, nil)
      guard s == errSecSuccess else { throw AppError.message("Cannot save Keychain token (\(s))") }
    } else if status != errSecSuccess {
      throw AppError.message("Cannot update Keychain token (\(status))")
    }
  }
  static func clear() throws {
    guard persistenceAllowed else { return }
    try LegacyKeychainInteraction.live.prepare()
    let status = SecItemDelete(query as CFDictionary)
    guard status == errSecSuccess || status == errSecItemNotFound else {
      throw AppError.message("Cannot clear Keychain token (\(status))")
    }
  }
}
/// A timed-out system call may return later; resume its Swift caller only once.
private final class CredentialCompletion<Value: Sendable>: @unchecked Sendable {
  private let lock = NSLock()
  private var continuation: CheckedContinuation<Value, Error>?
  init(_ continuation: CheckedContinuation<Value, Error>) { self.continuation = continuation }
  private var started = false
  func begin() -> Bool {
    lock.withLock {
      guard continuation != nil, !started else { return false }
      started = true
      return true
    }
  }
  func finish(_ result: Result<Value, Error>) {
    let target = lock.withLock {
      let target = continuation
      continuation = nil
      return target
    }
    target?.resume(with: result)
  }
}

/// Background reads cannot block the serial mutation queue or the GUI.
/// Injection allows startup and cancellation tests without accessing real Keychain data.
final class CredentialStorage: @unchecked Sendable {
  static var live: CredentialStorage {
    CredentialStorage(persistsCredentials: Vault.persistenceAllowed)
  }
  let persistsCredentials: Bool
  private let readQueue = DispatchQueue(
    label: "com.majjix.sudoai.credentials.read", attributes: .concurrent)
  private let mutationQueue = DispatchQueue(label: "com.majjix.sudoai.credentials.mutations")
  private let timeout: TimeInterval
  private let read: @Sendable () throws -> Credential?
  private let write: @Sendable (Credential) throws -> Void
  private let remove: @Sendable () throws -> Void
  init(
    load: @escaping @Sendable () throws -> Credential? = { try Vault.load() },
    save: @escaping @Sendable (Credential) throws -> Void = { try Vault.save($0) },
    clear: @escaping @Sendable () throws -> Void = { try Vault.clear() },
    timeout: TimeInterval = 8,
    persistsCredentials: Bool = true
  ) {
    precondition(timeout.isFinite && timeout > 0)
    read = load
    write = save
    remove = clear
    self.timeout = timeout
    self.persistsCredentials = persistsCredentials
  }
  private func perform<T: Sendable>(
    on queue: DispatchQueue, _ operation: @escaping @Sendable () throws -> T
  ) async throws -> T {
    try await withCheckedThrowingContinuation { continuation in
      let completion = CredentialCompletion(continuation)
      DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + timeout) {
        completion.finish(.failure(AppError.message("Secure sign-in storage did not respond")))
      }
      queue.async {
        // A queued mutation that timed out before starting must not run later.
        guard completion.begin() else { return }
        do { completion.finish(.success(try operation())) } catch {
          completion.finish(.failure(error))
        }
      }
    }
  }
  func load() async throws -> Credential? {
    guard persistsCredentials else { return nil }
    return try await perform(on: readQueue, read)
  }
  func save(_ credential: Credential) async throws {
    guard persistsCredentials else { throw AppError.message("Session sign-in only") }
    try await perform(on: mutationQueue) { try self.write(credential) }
  }
  func clear() async throws {
    guard persistsCredentials else { return }
    try await perform(on: mutationQueue, remove)
  }
}
@MainActor final class Auth: ObservableObject {
  @Published var credential: Credential?
  @Published var server: String =
    UserDefaults.standard.string(forKey: "server") ?? "https://sudoai.example.com"
  @Published var status = "Sign in to bind captures to your account"
  private var flowServer: String?
  private var verifier: String?
  private var state: String?
  private var began: Date?
  private let storage: CredentialStorage
  private var generation = 0
  private(set) var restoreTask: Task<Void, Never>?
  init(storage: CredentialStorage = .live) {
    self.storage = storage
    restoreSavedCredential()
  }
  func restoreSavedCredential() {
    generation += 1
    let expected = generation
    credential = nil
    status = "Loading saved sign-in securely"
    restoreTask = Task { [weak self, storage] in
      do {
        let restored = try await storage.load()
        guard let self, self.generation == expected else { return }
        self.credential = restored
        if let restored {
          self.server = restored.server
          self.status = "Signed in as \(restored.name)"
        } else {
          self.status = "Sign in to bind captures to your account"
        }
      } catch {
        guard let self, self.generation == expected else { return }
        self.status =
          "Saved sign-in unavailable; sign in again or retry. \(error.localizedDescription)"
      }
    }
  }
  func validatedServer() throws -> URL {
    guard let url = URL(string: server), url.scheme == "https", url.host != nil, url.user == nil,
      url.password == nil, url.query == nil, url.fragment == nil,
      url.path.isEmpty || url.path == "/"
    else {
      throw AppError.message("Enter an HTTPS service origin, such as https://sudoai.example.com")
    }
    return url
  }
  func signIn() {
    generation += 1
    do {
      let base = try validatedServer()
      server = base.absoluteString.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
      UserDefaults.standard.set(server, forKey: "server")
      var bytes = [UInt8](repeating: 0, count: 32)
      guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
        throw AppError.message("Secure randomness unavailable")
      }
      let v = base64url(Data(bytes))
      verifier = v
      flowServer = server
      guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
        throw AppError.message("Secure randomness unavailable")
      }
      let s = base64url(Data(bytes))
      state = s
      began = Date()
      var components = URLComponents(
        url: base.appendingPathComponent("auth/native/start"), resolvingAgainstBaseURL: false)!
      components.queryItems = [
        URLQueryItem(name: "platform", value: "macos"),
        URLQueryItem(name: "challenge", value: base64url(Data(SHA256.hash(data: Data(v.utf8))))),
        URLQueryItem(name: "state", value: s),
      ]
      NSWorkspace.shared.open(components.url!)
      status = "Complete sign-in in your browser"
    } catch { status = error.localizedDescription }
  }
  func callback(_ url: URL) async {
    generation += 1
    let expected = generation
    do {
      guard url.scheme == "sudoai", url.host == "auth", url.path == "/callback",
        let c = URLComponents(url: url, resolvingAgainstBaseURL: false), let v = verifier,
        let expectedState = state, let flowServer, let base = URL(string: flowServer), let began,
        Date().timeIntervalSince(began) < 600
      else { throw AppError.message("Expired or unsolicited sign-in callback") }
      let items = c.queryItems ?? []
      guard items.filter({ $0.name == "state" }).count == 1,
        items.filter({ $0.name == "code" }).count == 1,
        items.first(where: { $0.name == "state" })?.value == expectedState,
        let code = items.first(where: { $0.name == "code" })?.value, !code.isEmpty
      else { throw AppError.message("Sign-in state mismatch") }
      verifier = nil
      state = nil
      var request = URLRequest(url: base.appendingPathComponent("api/v1/auth/exchange"))
      request.httpMethod = "POST"
      request.setValue("application/json", forHTTPHeaderField: "Content-Type")
      request.httpBody = try JSONSerialization.data(withJSONObject: ["code": code, "verifier": v])
      let (data, response) = try await HTTP.session.data(for: request)
      guard (response as? HTTPURLResponse)?.statusCode == 200,
        let value = try JSONSerialization.jsonObject(with: data) as? [String: Any],
        let token = value["access_token"] as? String
      else { throw AppError.message("Sign-in exchange failed") }
      var me = URLRequest(url: base.appendingPathComponent("api/v1/me"))
      me.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
      let (profile, r) = try await HTTP.session.data(for: me)
      guard (r as? HTTPURLResponse)?.statusCode == 200,
        let p = try JSONSerialization.jsonObject(with: profile) as? [String: Any],
        let id = p["id"] as? String
      else { throw AppError.message("Cannot verify account owner") }
      let cred = Credential(
        token: token, owner: id, name: p["name"] as? String ?? "Account", server: flowServer)
      guard generation == expected else { return }
      await acceptVerifiedCredential(cred)
    } catch { if generation == expected { status = error.localizedDescription } }
  }
  // Called only after the normal PKCE exchange and account-owner verification.
  // Keychain failure changes persistence, never the authentication requirement.
  func acceptVerifiedCredential(_ verified: Credential) async {
    generation += 1
    let expected = generation
    credential = verified
    server = verified.server
    status = "Signed in as \(verified.name) for this session. Sign in again after quitting."
    guard storage.persistsCredentials else { return }
    status = "Signed in as \(verified.name). Saving sign-in securely"
    do {
      try await storage.save(verified)
      guard generation == expected else { return }
      status = "Signed in as \(verified.name)"
    } catch {
      guard generation == expected else { return }
      status =
        "Signed in as \(verified.name) for this session. Sign in again after quitting; secure storage is unavailable."
    }
  }

  func signOut() async {
    generation += 1
    let expected = generation
    guard let c = credential else {
      status = "Signed out; pending captures retain their original owner"
      return
    }
    do {
      var r = URLRequest(url: URL(string: c.server + "/api/v1/auth/revoke")!)
      r.httpMethod = "POST"
      r.setValue("Bearer \(c.token)", forHTTPHeaderField: "Authorization")
      let (_, response) = try await HTTP.session.data(for: r)
      guard let http = response as? HTTPURLResponse,
        (200..<300).contains(http.statusCode) || http.statusCode == 401
      else { throw AppError.message("Token revocation failed; retry when connected") }
      guard generation == expected else { return }
      await finishRevokedSignOut()
    } catch { if generation == expected { status = error.localizedDescription } }
  }
  // Invoked only after server revocation succeeds. Keep the revoked token out
  // of active memory even when its old protected Keychain item cannot clear.
  func finishRevokedSignOut() async {
    generation += 1
    let expected = generation
    credential = nil
    status = "Signed out; pending captures retain their original owner"
    do {
      try await storage.clear()
    } catch {
      guard generation == expected else { return }
      status =
        "Signed out. The revoked saved sign-in could not be cleared; pending captures retain their original owner."
    }
  }

}
actor Uploader {
  let store: CaptureStore
  let session: URLSession
  private var running = false
  private var uploadingID: UUID?
  private var issues: [UUID: String] = [:]
  var progress: (UUID?, [UUID: String]) { (uploadingID, issues) }
  init(store: CaptureStore, session: URLSession = HTTP.session) {
    self.store = store
    self.session = session
  }
  func run(_ credential: Credential) async -> String {
    guard !running else { return "Upload already running" }
    running = true
    defer { running = false }
    var failures: [String] = []
    for session in store.history().reversed()
    where session.owner == credential.owner && session.server == credential.server
      && session.retired != true && !session.isUploadHeld
    {
      guard !Task.isCancelled else { return "Upload cancelled; local captures retained" }
      defer { uploadingID = nil }
      do {
        for item in session.uploads where !item.acknowledged {
          guard !Task.isCancelled else { return "Upload cancelled; local captures retained" }
          guard let url = URL(string: credential.server + item.path) else {
            throw AppError.message("Invalid queued endpoint")
          }
          let body = try store.body(item)
          var request = URLRequest(url: url)
          request.httpMethod = item.method
          request.httpBody = body
          request.timeoutInterval = 45
          request.setValue("Bearer \(credential.token)", forHTTPHeaderField: "Authorization")
          request.setValue(item.mime, forHTTPHeaderField: "Content-Type")
          if item.mime == "audio/wav" {
            request.setValue(sha256(body), forHTTPHeaderField: "X-Content-SHA256")
          }
          // Consult the live store again, rather than the history snapshot: a user
          // can hold a closed session while a preceding request is in flight.
          guard store.uploadAllowed(session.id, owner: credential.owner, server: credential.server)
          else { break }
          uploadingID = session.id
          let (_, response) = try await self.session.data(for: request)
          guard let http = response as? HTTPURLResponse else {
            throw AppError.message("No HTTP response")
          }
          if http.statusCode == 410 {
            try store.retireIfUploadAllowed(
              session.id, owner: credential.owner, server: credential.server)
            break
          }
          if http.statusCode == 401 {
            issues[session.id] = "Sign in again to upload"
            return "Sign-in expired; local captures retained"
          }
          if (item.path.contains("/live/") || item.path.hasSuffix("/live")), !(200..<300).contains(http.statusCode) {
            // Preview is optional. Its failure must not prevent final audio processing.
            try store.acknowledge(session: session.id, upload: item.id)
            failures.append("Live preview unavailable; original uploaded audio retained")
            continue
          }
          guard (200..<300).contains(http.statusCode) else {
            throw AppError.message("Upload HTTP \(http.statusCode); local bytes retained")
          }
          try store.acknowledge(session: session.id, upload: item.id)
        }
        issues.removeValue(forKey: session.id)
      } catch {
        issues[session.id] = (error as? URLError)?.code == .notConnectedToInternet ? "Offline · Saved on this Mac" : "Upload interrupted · Will retry"
        if Task.isCancelled || error is CancellationError
          || (error as? URLError)?.code == .cancelled
        {
          return "Upload cancelled; local captures retained"
        }
        // One damaged or conflicting meeting must not starve unrelated queues.
        // Keep its remaining requests ordered and retry them on a later pass.
        failures.append(error.localizedDescription)
      }
    }
    guard let firstFailure = failures.first else { return "Uploads up to date" }
    return "\(failures.count) meeting(s) pending retry: \(firstFailure)"
  }
}
