import AppKit
import Contacts
import IOKit

private func isEnrolledHost() -> Bool {
    guard getuid() == geteuid(), Bundle.main.bundleIdentifier == "local.chatgpt.MessageBridge",
        let resources = Bundle.main.resourceURL,
        let uid = try? String(contentsOf: resources.appendingPathComponent("host-uid"), encoding: .utf8),
        matchesUser(effectiveUID: geteuid(), enrolled: uid),
        let expected = try? String(contentsOf: resources.appendingPathComponent("host-uuid"), encoding: .utf8)
    else { return false }

    let service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOPlatformExpertDevice"))
    guard service != IO_OBJECT_NULL else { return false }
    defer { IOObjectRelease(service) }
    let hardware =
        IORegistryEntryCreateCFProperty(
            service, kIOPlatformUUIDKey as CFString,
            kCFAllocatorDefault, 0)?.takeRetainedValue() as? String
    return matchesHardware(hardware: hardware, enrolled: expected)
}

private func authorization() -> String {
    switch CNContactStore.authorizationStatus(for: .contacts) {
    case .authorized: return "authorized"
    case .notDetermined: return "not_determined"
    case .restricted: return "restricted"
    case .denied: return "denied"
    default: return "unknown"
    }
}

private func lookupCard(_ query: Query, sending: Bool) throws -> Results {
    var keys = [CNContactFormatter.descriptorForRequiredKeys(for: .fullName)]
    let predicate: NSPredicate
    switch query.kind {
    case .name: predicate = CNContact.predicateForContacts(matchingName: query.text)
    case .email: predicate = CNContact.predicateForContacts(matchingEmailAddress: query.text)
    case .phone:
        predicate = CNContact.predicateForContacts(matching: CNPhoneNumber(stringValue: query.text))
    }
    if query.kind != .email { keys.append(CNContactPhoneNumbersKey as CNKeyDescriptor) }
    if query.kind != .phone { keys.append(CNContactEmailAddressesKey as CNKeyDescriptor) }
    let request = CNContactFetchRequest(keysToFetch: keys)
    request.predicate = predicate

    var results = Results()
    var matchedCards = 0
    var cardIndex = 0
    var incomplete = false
    try CNContactStore().enumerateContacts(with: request) { card, stop in
        cardIndex += 1
        let name = CNContactFormatter.string(from: card, style: .fullName) ?? ""
        if sending && query.kind == .name {
            guard query.matchesName(name) else { return }
            matchedCards += 1
            // A local-format number must not disappear and leave a work
            // email looking like the only choice. Reject incomplete cards.
            let handles =
                card.phoneNumbers.map { $0.value.stringValue } + card.emailAddresses.map { $0.value as String }
            guard matchedCards == 1, !handles.isEmpty, handles.allSatisfy(Query.usableAddress)
            else {
                incomplete = true
                stop.pointee = true
                return
            }
        }
        if query.kind != .email {
            for entry in card.phoneNumbers {
                results.add(query, name: name, rawHandle: entry.value.stringValue, card: cardIndex)
                if results.truncated { break }
            }
        }
        if query.kind != .phone && !results.truncated {
            for entry in card.emailAddresses {
                results.add(query, name: name, rawHandle: entry.value as String, card: cardIndex)
                if results.truncated { break }
            }
        }
        stop.pointee = ObjCBool(results.truncated)
    }
    if incomplete { throw LookupError.invalidRequest }
    return results
}

private func output<T: Encodable>(_ result: T) {
    guard var data = try? JSONEncoder().encode(result) else { exit(1) }
    data.append(10)
    FileHandle.standardOutput.write(data)
}

private func fail(_ code: String) -> Never {
    output(["error": code])
    exit(1)
}

// The daemon and lookup path never call requestAccess. Run this only as an explicit
// foreground action in the signed-in user's desktop session.
@MainActor private func requestAccess() {
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    DispatchQueue.main.async {
        app.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "Allow Contacts lookup on this Mac?"
        alert.informativeText =
            "macOS grants access to your address book. ChatGPT can see matching names and masked addresses when you read messages. If sending is enabled, ChatGPT receives full addresses for routing and uses names for confirmation when available."
        alert.addButton(withTitle: "Continue")
        alert.addButton(withTitle: "Cancel")
        guard alert.runModal() == .alertFirstButtonReturn else {
            output(["authorization": authorization()])
            app.terminate(nil)
            return
        }
        CNContactStore().requestAccess(for: .contacts) { _, _ in
            DispatchQueue.main.async {
                let result = NSAlert()
                result.messageText =
                    "Contacts access is " + authorization().replacingOccurrences(of: "_", with: " ") + "."
                result.informativeText = "You can change this in System Settings → Privacy & Security → Contacts."
                result.runModal()
                output(["authorization": authorization()])
                app.terminate(nil)
            }
        }
    }
    app.run()
}

@main private struct MessageBridge {
    @MainActor static func main() {
        guard isEnrolledHost() else { fail("wrong_machine") }
        let args = Array(CommandLine.arguments.dropFirst())
        switch args {
        case ["--resolve-batch"], ["--resolve-contact"], ["--resolve-recipient"], ["--thread-candidates"]:
            if args[0] == "--resolve-recipient" || args[0] == "--thread-candidates" {
                guard sendingEnabled else { fail("scope_disabled") }
            }
            guard authorization() == "authorized", isatty(STDIN_FILENO) == 0 else { fail("contacts_unavailable") }
            guard let data = try? FileHandle.standardInput.readToEnd(), data.count <= 12288 else {
                fail("invalid_request")
            }
            do {
                output(
                    try NamePage.resolve(
                        data,
                        strictContact: args[0] == "--resolve-contact" || args[0] == "--resolve-recipient",
                        threadCandidates: args[0] == "--thread-candidates",
                        lookup: { try lookupCard($0, sending: args[0] == "--resolve-recipient") }))
            } catch { fail("contacts_unavailable") }
        case ["--request-access"]: requestAccess()
        case ["--request-messages"]:
            guard sendingEnabled else { fail("scope_disabled") }
            let ok = MessagesAdapter.requestPermission()
            let panel = NSAlert()
            panel.messageText = ok ? "Messages access is ready" : "Messages access is unavailable"
            panel.informativeText =
                ok
                ? "One connected iMessage account was found. No message was sent."
                : "Check that Messages is signed in and the bridge can control Messages under Privacy & Security → Automation."
            panel.runModal()
        case ["--agent"], ["--provision"], ["--forget"], ["--check"], ["--enrollment-status"]:
            exit(runTransport(args[0]))
        default: fail("invalid_request")
        }
    }
}
