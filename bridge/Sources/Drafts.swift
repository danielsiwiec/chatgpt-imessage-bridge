import Foundation

// Only the single authenticated inbox loop owns this store. A restart destroys
// all drafts. No queue of approved or retryable writes exists.
final class DraftBook {
    struct Route: Equatable {
        // The local chat is evidence for an address, never an AppleScript
        // destination. Synthesized equality pins both identifiers at review.
        struct Source: Equatable {
            let id: Int64
            let guid: String
        }
        let participants: [String]
        let guid: String
        let account: String
        var source: Source?

        static func snapshot(
            _ value: Object, for target: Object,
            account: ([String], String) throws -> String
        ) throws -> Route {
            guard let peers = value["participants"] as? [String], let guid = value["guid"] as? String
            else { throw Failure.invalid }
            var source: Source?
            if Set(value.keys) != ["participants", "guid"] {
                guard Set(value.keys) == ["participants", "guid", "thread_id", "thread_guid"],
                    let number = value["thread_id"] as? NSNumber,
                    CFGetTypeID(number) != CFBooleanGetTypeID(),
                    !CFNumberIsFloatType(number),
                    let threadGUID = value["thread_guid"] as? String
                else { throw Failure.invalid }
                source = Source(id: number.int64Value, guid: threadGUID)
            }
            try validateTarget(target, peers, guid, source)
            return Route(participants: peers, guid: guid, account: try account(peers, guid), source: source)
        }
    }
    private struct Draft {
        let destination: Object
        let text: String
        let route: Route
        let expires: Int64
    }
    private var drafts: [String: Draft] = [:]
    private let now: () -> Int64
    private let lookup: (Object) throws -> Route
    private let attempt: (Route, String, Int64) throws -> Bool

    enum Failure: Error { case ambiguous, missing, unavailable, invalid }

    init(
        clock: @escaping () -> Int64, lookup: @escaping (Object) throws -> Route,
        attempt: @escaping (Route, String, Int64) throws -> Bool
    ) {
        now = clock
        self.lookup = lookup
        self.attempt = attempt
    }
    private func fresh() -> String { UUID().uuidString.lowercased() }
    func prune() {
        let t = now()
        drafts = drafts.filter { $0.value.expires > t }
    }

    // Recipient strings travel only as data. The reviewed projection forbids
    // invisible overrides and control characters other than line breaks.
    static func validText(_ text: String) -> Bool {
        (1...1500).contains(text.unicodeScalars.count)
            && text.range(of: #"[\p{L}\p{N}\p{P}\p{S}]"#, options: .regularExpression) != nil
            && !text.unicodeScalars.contains(where: {
                $0.value != 10 && $0.value != 0x200d
                    && [.control, .format, .lineSeparator, .paragraphSeparator, .surrogate].contains(
                        $0.properties.generalCategory)
            })
    }
    static func handle(_ s: String) -> Bool {
        s.utf8.count <= 254 && !s.hasPrefix(".") && !s.contains("..") && !s.contains(".@")
            && s.range(
                of:
                    #"\A(?:\+[1-9][0-9]{6,14}|[A-Za-z0-9_+.-]{1,64}@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63})\z"#,
                options: .regularExpression) != nil
    }
    private static func validateTarget(
        _ target: Object, _ peers: [String], _ guid: String,
        _ source: Route.Source?
    ) throws {
        guard target.count == 1, (1...20).contains(peers.count), peers.allSatisfy(handle),
            Set(peers.map { $0.lowercased() }).count == peers.count, peers == peers.sorted()
        else { throw Failure.invalid }
        if let source {
            let unified = source.guid == "any;-;" + peers[0]
            guard guid.isEmpty, peers.count == 1, (1...9_007_199_254_740_991).contains(source.id),
                unified || source.guid == "iMessage;-;" + peers[0],
                target["contact"] is String
                    || (unified && target["chat_id"] as? NSNumber == NSNumber(value: source.id))
            else { throw Failure.invalid }
        } else if target["chat_id"] != nil {
            if peers.count == 1 {
                guard guid == "iMessage;-;" + peers[0] else { throw Failure.invalid }
            } else {
                guard guid.range(of: #"\AiMessage;\+;chat[0-9]{1,128}\z"#, options: .regularExpression) != nil
                else { throw Failure.invalid }
            }
        } else {
            guard guid.isEmpty, peers.count == 1,
                target["contact"] is String || target["recipient"] as? String == peers[0]
            else { throw Failure.invalid }
        }
    }
    private func verified(_ target: Object) throws -> Route {
        let r = try lookup(target)
        try Self.validateTarget(target, r.participants, r.guid, r.source)
        guard r.account.range(of: #"\A[A-Za-z0-9._@+-]{1,254}\z"#, options: .regularExpression) != nil
        else { throw Failure.invalid }
        return r
    }
    func execute(_ op: String, _ args: Object, deadline: Int64) -> Object {
        prune()
        let invalid = ["error": "invalid_arguments"]
        let expired = ["error": "draft_unavailable"]
        guard Enrollment.validInbox(op, args), now() < deadline else { return invalid }
        if op == "draft" {
            drafts.removeAll()  // A new preparation retires the previous draft, even on failure.
            var target = args
            guard let body = target.removeValue(forKey: "text") as? String else { return invalid }
            do {
                let route = try verified(target)
                guard now() < deadline else { return expired }
                let id = fresh()
                let expiry = now() + 180000
                drafts[id] = Draft(destination: target, text: body, route: route, expires: expiry)
                return ["draft_id": id, "expires_at": expiry, "recipients": route.participants, "text": body]
            } catch Failure.ambiguous { return ["error": "ambiguous_recipient"] } catch Failure.missing {
                return ["error": "recipient_not_found"]
            } catch Failure.unavailable { return ["error": "messages_automation_unavailable"] } catch {
                return ["error": "unverified_route"]
            }
        }
        // Consume before revalidation. ChatGPT controls the dialogue. The
        // device can verify exact text and participants, not voice playback.
        guard op == "submit_draft", let id = args["draft_id"] as? String,
            let d = drafts.removeValue(forKey: id)
        else { return expired }
        guard let text = args["text"] as? String, d.text.utf8.elementsEqual(text.utf8),
            let recipients = args["recipients"] as? [String], recipients == d.route.participants
        else { return ["status": "blocked"] }
        let end = min(d.expires, deadline)
        guard let live = try? verified(d.destination), live == d.route, now() + 500 < end
        else { return ["status": "blocked"] }
        do {
            return ["status": try attempt(live, d.text, end) ? "submitted" : "blocked"]
        } catch { return ["status": "uncertain"] }
    }
}
