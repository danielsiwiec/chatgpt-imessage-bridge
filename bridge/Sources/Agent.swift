import Contacts
import Foundation
import Security
import SystemConfiguration

private func setting(_ name: String) throws -> String {
    guard let resources = Bundle.main.resourceURL else { throw BridgeError.invalid }
    return try String(contentsOf: resources.appendingPathComponent(name), encoding: .utf8)
        .trimmingCharacters(in: .whitespacesAndNewlines)
}

let sendingEnabled = (try? setting("allow-send")) == "1"

// Reconfiguring the relay must never send existing credentials to a different origin.
private func keychainItem(_ origin: URL) -> Object {
    [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrAccount as String: origin.absoluteString,
        kSecAttrService as String: "local.chatgpt.MessageBridge.relay",
    ]
}

private func loadEnrollment(_ origin: URL) throws -> Enrollment {
    var query = keychainItem(origin)
    query[kSecReturnData as String] = true
    var item: CFTypeRef?
    guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
        let raw = item as? Data
    else { throw BridgeError.unavailable }
    return try Enrollment(raw)
}

private func pipeInput() throws -> Data {
    // Provision only over a private pipe. Never place credentials on a command line.
    var metadata = stat()
    guard fstat(STDIN_FILENO, &metadata) == 0,
        metadata.st_mode & S_IFMT == S_IFIFO
    else { throw BridgeError.invalid }
    var data = Data()
    while let chunk = try FileHandle.standardInput.read(upToCount: 16385 - data.count), !chunk.isEmpty {
        data.append(chunk)
        guard data.count <= 16384 else { throw BridgeError.invalid }
    }
    return data
}

private func provision(_ origin: URL) throws {
    let data = try pipeInput()
    _ = try Enrollment(data)
    // Never replace an existing enrollment implicitly.
    var query = keychainItem(origin)
    query[kSecValueData as String] = data
    let status = SecItemAdd(query as CFDictionary, nil)
    guard status == errSecSuccess else { throw BridgeError.unavailable }
}

private final class NoRedirect: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) { completionHandler(nil) }
}

private func post(_ origin: URL, _ path: String, _ body: Data, _ device: Enrollment, _ session: URLSession)
    async throws -> Data?
{
    var request = URLRequest(url: origin.appendingPathComponent("bridge").appendingPathComponent(path))
    request.httpMethod = "POST"
    request.httpBody = body
    request.setValue("text/plain", forHTTPHeaderField: "Content-Type")
    request.setValue("Bearer " + device.token, forHTTPHeaderField: "OAI-Sites-Authorization")
    let (bytes, response) = try await session.bytes(for: request)
    guard let http = response as? HTTPURLResponse else { throw BridgeError.invalid }
    if http.statusCode == 204 { return nil }
    guard http.statusCode == 200, path == "poll", response.expectedContentLength <= 2_150_000
    else { throw BridgeError.unavailable }
    var data = Data()
    for try await byte in bytes {
        guard data.count < 2_150_000 else { throw BridgeError.invalid }
        data.append(byte)
    }
    return data
}

private func readLocal(_ op: String, _ args: Object) throws -> Object {
    guard let resources = Bundle.main.resourceURL else { throw BridgeError.invalid }
    let process = Process()
    let python = try setting("python-path")
    guard python.hasPrefix("/"), !python.contains("\0"), FileManager.default.isExecutableFile(atPath: python)
    else { throw BridgeError.invalid }
    process.executableURL = URL(fileURLWithPath: python)
    process.arguments = ["-I", "-B", "-S", resources.appendingPathComponent("reader.py").path]
    let input: Object = ["op": op, "args": args]
    process.environment = ProcessInfo.processInfo.environment.filter {
        ["HOME", "USER", "LOGNAME", "TMPDIR", "LANG"].contains($0.key)
    }
    let stdinPipe = Pipe()
    let stdoutPipe = Pipe()
    process.standardInput = stdinPipe
    process.standardOutput = stdoutPipe
    process.standardError = FileHandle.nullDevice
    let body = try JSONSerialization.data(withJSONObject: input)
    guard body.count <= 4096 else { throw BridgeError.invalid }
    try process.run()
    let timeout = DispatchWorkItem { if process.isRunning { kill(process.processIdentifier, SIGKILL) } }
    DispatchQueue.global().asyncAfter(deadline: .now() + (op == "await_reply" ? 7.5 : 5), execute: timeout)
    defer { timeout.cancel() }
    try stdinPipe.fileHandleForWriting.write(contentsOf: body)
    try stdinPipe.fileHandleForWriting.close()
    let output = stdoutPipe.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    guard output.count <= (op == "attachment_chunk" ? 1_150_000 : 32768), process.terminationReason == .exit else { throw BridgeError.unavailable }
    var reply = try object(output)
    if process.terminationStatus != 0 && reply["error"] == nil { throw BridgeError.unavailable }
    if op == "status" {
        let auth = CNContactStore.authorizationStatus(for: .contacts)
        let code = reply["error"] as? String
        reply = [
            "read_access": reply["read_access"] as? Bool == true, "contacts_access": auth == .authorized,
            "writes_enabled": sendingEnabled && MessagesAdapter.permissionGranted(),
            "send_policy": "chat_review", "reactions_enabled": false,
        ]
        if let code { reply["diagnostic"] = code }
    }
    return reply
}

private func ownerActive() -> Bool {
    var uid: uid_t = 0
    return SCDynamicStoreCopyConsoleUser(nil, &uid, nil) != nil && uid == geteuid()
}

private func nowMillis() -> Int64 { Int64(Date().timeIntervalSince1970 * 1000) }

// The agent processes one authenticated request at a time. Route data never
// enters a subprocess command line. No child process can initiate a send.
private func lookupRoute(_ selector: Object) throws -> DraftBook.Route {
    guard sendingEnabled, ownerActive(), MessagesAdapter.readyForDraft() else {
        throw DraftBook.Failure.unavailable
    }
    let value = try readLocal("send_route", selector)
    switch value["error"] as? String {
    case "ambiguous_recipient": throw DraftBook.Failure.ambiguous
    case "recipient_not_found": throw DraftBook.Failure.missing
    default: break
    }
    return try DraftBook.Route.snapshot(value, for: selector) { participants, guid in
        try DispatchQueue.main.sync {
            try MessagesAdapter.account(participants: participants, guid: guid)
        }
    }
}

// Resolve locally and fetch only a card's name and phones. Never open a
// conversation or prompt for missing permissions while routing an SMS.
private func smsCards(_ search: SMSContact.Search) throws -> [SMSContact] {
    guard CNContactStore.authorizationStatus(for: .contacts) == .authorized else {
        throw DraftBook.Failure.invalid
    }
    let request = CNContactFetchRequest(keysToFetch: [
        CNContactFormatter.descriptorForRequiredKeys(for: .fullName),
        CNContactPhoneNumbersKey as CNKeyDescriptor,
    ])
    switch search {
    case .name(let name): request.predicate = CNContact.predicateForContacts(matchingName: name)
    case .number(let number):
        request.predicate = CNContact.predicateForContacts(matching: CNPhoneNumber(stringValue: number))
    }
    var matches: [SMSContact] = []
    try CNContactStore().enumerateContacts(with: request) { card, stop in
        matches.append(SMSContact(
            identifier: card.identifier,
            name: CNContactFormatter.string(from: card, style: .fullName) ?? "",
            numbers: card.phoneNumbers.map { $0.value.stringValue }))
        if matches.count > 1 { stop.pointee = true }
    }
    return matches
}

private func lookupSMSRoute(_ selector: Object) throws -> DraftBook.Route {
    guard sendingEnabled, ownerActive(), MessagesAdapter.readyForDraft() else {
        throw DraftBook.Failure.unavailable
    }
    if let chat = selector["chat_id"] as? NSNumber {
        guard DraftBook.smsPolicy == .general else { throw DraftBook.Failure.invalid }
        let value = try readLocal("send_route", ["sms_chat_id": chat])
        return try DraftBook.Route.smsSnapshot(value, for: chat.int64Value) { address in
            try DispatchQueue.main.sync { try MessagesAdapter.smsAccount(address: address) }
        }
    }
    let sms: DraftBook.Route.SMS
    if let name = selector["contact"] as? String {
        guard DraftBook.smsPolicy == .general else { throw DraftBook.Failure.invalid }
        do {
            let (card, number) = try SMSContact.resolve(name, lookup: smsCards)
            sms = .init(address: number, contact: .init(identifier: card.identifier, name: card.name))
        } catch SMSContact.Failure.ambiguous { throw DraftBook.Failure.ambiguous }
        catch SMSContact.Failure.missing { throw DraftBook.Failure.missing }
    } else {
        guard let address = (selector["short_code"] ?? selector["recipient"]) as? String else {
            throw DraftBook.Failure.invalid
        }
        sms = .init(address: address)
    }
    let account = try DispatchQueue.main.sync { try MessagesAdapter.smsAccount(address: sms.address) }
    return DraftBook.Route(participants: [sms.address], guid: "", account: account, sms: sms)
}

private func attemptMessage(_ route: DraftBook.Route, _ text: String, _ deadline: Int64) throws -> Bool {
    guard sendingEnabled, ownerActive(), MessagesAdapter.permissionGranted(), nowMillis() < deadline else {
        return false
    }
    return try DispatchQueue.main.sync {
        guard ownerActive() else { return false }
        if let sms = route.sms {
            return try MessagesAdapter.submitSMS(
                address: sms.address, account: route.account, text: text, deadline: deadline)
        }
        return try MessagesAdapter.submit(
            participants: route.participants, guid: route.guid,
            account: route.account, text: text, deadline: deadline)
    }
}

private func attemptFile(_ route: DraftBook.Route, _ file: URL, _ deadline: Int64) throws -> Bool {
    guard sendingEnabled, ownerActive(), MessagesAdapter.permissionGranted(), nowMillis() < deadline
    else { return false }
    return try DispatchQueue.main.sync {
        guard ownerActive() else { return false }
        return try MessagesAdapter.submitFile(route, file: file, deadline: deadline)
    }
}

private func runLoopAgent(_ origin: URL, _ endpoint: Enrollment) async {
    let config = URLSessionConfiguration.ephemeral
    config.urlCache = nil
    config.urlCredentialStorage = nil
    config.httpCookieStorage = nil
    config.timeoutIntervalForRequest = 26
    config.timeoutIntervalForResource = 28
    let session = URLSession(configuration: config, delegate: NoRedirect(), delegateQueue: nil)
    defer { session.invalidateAndCancel() }
    // Hold a scoped assertion only during the login service. Display sleep
    // and explicit system sleep stay under the owner's control.
    let activity = ProcessInfo.processInfo.beginActivity(
        options: [.idleSystemSleepDisabled], reason: "Answer private iMessage requests")
    defer { ProcessInfo.processInfo.endActivity(activity) }
    var delay: UInt64 = 1
    var failures = 0
    let drafts = sendingEnabled
        ? DraftBook(clock: nowMillis, lookup: lookupRoute, lookupSMS: lookupSMSRoute,
            smsReceipt: { try readLocal("sms_receipt", $0) },
            smsEnrollment: endpoint,
            fileRead: { try readLocal("attachment_receipt", $0) },
            fileAttempt: attemptFile, attempt: attemptMessage)
        : nil
    while !Task.isCancelled {
        drafts?.prune()
        do {
            if !ownerActive() {
                try? await Task.sleep(nanoseconds: 5_000_000_000)
                continue
            }
            let nonce = UUID().uuidString.lowercased()
            let poll = try endpoint.poll(challenge: nonce, now: nowMillis())
            let started = ProcessInfo.processInfo.systemUptime
            if let assignment = try await post(origin, "poll", poll, endpoint, session) {
                // One assignment, one attempt. Never retry a lost result.
                guard ownerActive() else { throw BridgeError.unavailable }
                let result = try endpoint.answer(
                    assignment, challenge: nonce, now: nowMillis,
                    drafts: drafts, read: readLocal)
                _ = try await post(origin, "result", result, endpoint, session)
                delay = 0
            } else {
                let elapsed = ProcessInfo.processInfo.systemUptime - started
                delay = elapsed >= 5 ? 0 : 3
            }
            failures = 0
        } catch {
            // Never log the request, identity, response or underlying framework error.
            failures = min(failures + 1, 6)
            delay = min(1 << failures, 60)
        }
        try? await Task.sleep(nanoseconds: delay * 1_000_000_000)
    }
}

func runTransport(_ mode: String) -> Int32 {
    signal(SIGPIPE, SIG_IGN)
    do {
        let origin = try relayOrigin(setting("relay-origin"))
        switch mode {
        case "--provision": try provision(origin)
        case "--enrollment-status":
            _ = try loadEnrollment(origin)
            print("Enrolled")
        case "--forget":
            let status = SecItemDelete(keychainItem(origin) as CFDictionary)
            guard [errSecSuccess, errSecItemNotFound].contains(status) else { throw BridgeError.unavailable }
        case "--check":
            // The non-interactive Automation permission check requires a background thread.
            Task.detached {
                do {
                    let data = try readLocal("status", [:])
                    FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: data) + Data([10]))
                    exit(data["read_access"] as? Bool == true ? 0 : 1)
                } catch {
                    FileHandle.standardError.write(Data("Could not run the local access check.\n".utf8))
                    exit(1)
                }
            }
            dispatchMain()
        case "--agent":
            let endpoint = try loadEnrollment(origin)
            Task.detached { await runLoopAgent(origin, endpoint) }
            // NSAppleScript must execute on the actual main thread.
            let keepAlive = Port()
            RunLoop.main.add(keepAlive, forMode: .default)
            RunLoop.main.run()
            return 1
        default: throw BridgeError.invalid
        }
        return 0
    } catch {
        FileHandle.standardError.write(Data("iMessage bridge unavailable. Check setup and Keychain access.\n".utf8))
        return 1
    }
}
