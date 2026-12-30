import CryptoKit
import Foundation

typealias Object = [String: Any]
enum BridgeError: Error { case invalid, unavailable }

func object(_ data: Data) throws -> Object {
    guard let value = try JSONSerialization.jsonObject(with: data) as? Object else { throw BridgeError.invalid }
    return value
}

// The signed configuration specifies only an HTTPS origin. A path, embedded
// credentials or extra URL components must never affect the fixed endpoints.
func relayOrigin(_ value: String) throws -> URL {
    guard let parts = URLComponents(string: value), parts.scheme == "https",
        parts.user == nil, parts.password == nil, parts.path.isEmpty,
        parts.query == nil, parts.fragment == nil,
        let host = parts.host, !host.isEmpty, host.utf8.count <= 253,
        host.split(separator: ".", omittingEmptySubsequences: false).allSatisfy({
            (1...63).contains($0.utf8.count) && !$0.hasPrefix("-") && !$0.hasSuffix("-")
                && $0.utf8.allSatisfy({
                    (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 45
                })
        }),
        (1...65535).contains(parts.port ?? 443),
        value == "https://" + host + (parts.port.map { ":" + String($0) } ?? ""),
        let url = parts.url
    else { throw BridgeError.invalid }
    return url
}

struct Enrollment {
    let token: String
    let key: SymmetricKey
    let owner: String
    let device: String

    private static func validSecond(_ stamp: String) -> Bool {
        guard stamp.utf8.count == 25,
            stamp.range(
                of:
                    #"\A[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9][+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00)\z"#,
                options: .regularExpression) != nil
        else { return false }
        // Round-trip the calendar fields to reject dates normalized by Foundation.
        let fields = String(stamp.prefix(19)) + "Z"
        let formatter = ISO8601DateFormatter()
        guard let date = formatter.date(from: fields) else { return false }
        return formatter.string(from: date) == fields
    }

    static func validateDisplayName(_ value: Any) throws {
        guard let name = value as? String,
            (1...128).contains(name.unicodeScalars.count),
            !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
            !name.unicodeScalars.contains(where: {
                $0.value == 64
                    || [.control, .format, .lineSeparator, .paragraphSeparator].contains(
                        $0.properties.generalCategory)
            }),
            name.unicodeScalars.filter({ $0.properties.generalCategory == .decimalNumber }).count < 3
        else { throw BridgeError.invalid }
    }

    init(_ data: Data) throws {
        let info = try object(data)
        guard Set(info.keys) == ["owner", "device", "token", "key"],
            let token = info["token"] as? String, (16...8192).contains(token.utf8.count),
            token.utf8.allSatisfy({ (33...126).contains($0) }),
            let encoded = info["key"] as? String, let raw = Data(base64Encoded: encoded), raw.count == 32,
            raw.base64EncodedString() == encoded,
            let owner = info["owner"] as? String, (1...256).contains(owner.utf8.count),
            owner.utf8.allSatisfy({ (33...126).contains($0) && $0 != 44 }),
            let device = info["device"] as? String,
            UUID(uuidString: device)?.uuidString.lowercased() == device
        else { throw BridgeError.invalid }
        self.token = token
        self.key = SymmetricKey(data: raw)
        self.owner = owner
        self.device = device
    }

    // AES-GCM combined format is nonce || ciphertext || tag. Direction and
    // packet type are authenticated so a poll can never act as a result or job.
    func seal(_ kind: String, _ fields: Object) throws -> Data {
        var value = fields
        value["owner"] = owner
        value["device"] = device
        let body = try JSONSerialization.data(withJSONObject: value, options: .withoutEscapingSlashes)
        guard body.count <= Self.plainLimit(kind, fields),
            let sealed = try AES.GCM.seal(
                body, using: key, authenticating: Data(("imessage-bridge/1/" + kind).utf8)
            ).combined
        else { throw BridgeError.invalid }
        return sealed.base64EncodedData()
    }

    // Only file operations may use the larger encrypted packet budget.
    // The assignment contains a second, independently sealed base64 job.
    private static func plainLimit(_ kind: String, _ fields: Object) -> Int {
        if kind == "assignment" { return 1_600_000 }
        if kind == "job" && fields["op"] as? String == "file_draft" { return 1_150_000 }
        if kind == "result", let data = fields["data"] as? Object, data["data_base64"] is String {
            return 1_150_000
        }
        return 46080
    }

    func open(_ kind: String, _ packet: Data) throws -> Object {
        let maximum = kind == "assignment" ? 2_150_000 : (kind == "job" || kind == "result" ? 1_600_000 : 65536)
        guard packet.count <= maximum, let raw = Data(base64Encoded: packet) else { throw BridgeError.invalid }
        let box = try AES.GCM.SealedBox(combined: raw)
        let data = try AES.GCM.open(box, using: key, authenticating: Data(("imessage-bridge/1/" + kind).utf8))
        let fields = try object(data)
        guard data.count <= Self.plainLimit(kind, fields),
            fields["owner"] as? String == owner, fields["device"] as? String == device
        else { throw BridgeError.invalid }
        return fields
    }

    func poll(challenge: String, now: Int64) throws -> Data {
        try seal("poll", ["time": now, "challenge": challenge])
    }

    private static func positiveID(_ value: Any?) -> Int64? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
            number == NSNumber(value: number.int64Value),
            (1...9_007_199_254_740_991).contains(number.int64Value)
        else { return nil }
        return number.int64Value
    }

    // This wire format accepts a saved name only. A handle or search pattern
    // must never be treated as a request for a contact's conversation.
    private static func contactName(_ value: Any) -> Bool {
        guard let text = value as? String, (2...128).contains(text.unicodeScalars.count) else { return false }
        var letters = 0
        var hasWord = false
        for scalar in text.unicodeScalars {
            switch scalar.properties.generalCategory {
            case .lowercaseLetter, .uppercaseLetter, .titlecaseLetter, .otherLetter, .modifierLetter:
                letters += 1
                if letters >= 2 { hasWord = true }
            case .nonspacingMark, .spacingMark, .enclosingMark: continue
            default:
                guard " .-'’".unicodeScalars.contains(scalar) else { return false }
                letters = 0
            }
        }
        return hasWord
    }

    static func validInbox(_ op: String, _ args: Object) -> Bool {
        if op == "check_sms_send" {
            guard DraftBook.smsPolicy != .disabled, args.count == 1,
                let id = args["correlation_id"] as? String
            else { return false }
            return UUID(uuidString: id)?.uuidString.lowercased() == id
        }
        if op == "await_reply" {
            guard Set(args.keys).isSubset(of: ["service", "after_id", "chat_id", "wait_ms", "from_now"]),
                let service = args["service"] as? String, ["imessage","sms"].contains(service),
                let wait = FileContract.number(args["wait_ms"], 0...5500),
                args["chat_id"] != nil || args["after_id"] != nil
            else { return false }
            if let pin = args["from_now"] {
                guard let flag = pin as? NSNumber, CFGetTypeID(flag) == CFBooleanGetTypeID(),
                    flag.boolValue, wait == 0, args["chat_id"] != nil, args["after_id"] == nil
                else { return false }
            }
            return ["chat_id","after_id"].allSatisfy { args[$0] == nil || positiveID(args[$0]) != nil }
        }
        if ["attachment_chunk", "file_draft", "submit_file"].contains(op) {
            return FileContract.valid(op, args)
        }
        if op == "sms_draft" || op == "submit_sms" {
            guard let text = args["text"] as? String, DraftBook.validText(text) else { return false }
            if op == "sms_draft" {
                guard args.count == 2 else { return false }
                if let name = args["contact"] { return DraftBook.smsPolicy == .general && contactName(name) }
                if let chat = args["chat_id"] { return DraftBook.smsPolicy == .general && positiveID(chat) != nil }
            } else {
                guard args.count == 3, let id = args["draft_id"] as? String,
                    UUID(uuidString: id)?.uuidString.lowercased() == id
                else { return false }
            }
            if let code = args["short_code"] as? String {
                return !code.hasPrefix("+") && DraftBook.allowedSMS(code)
            }
            guard let phone = args["recipient"] as? String else { return false }
            return phone.hasPrefix("+") && DraftBook.allowedSMS(phone)
        }
        if op == "draft" || op == "submit_draft" {
            guard let text = args["text"] as? String, DraftBook.validText(text) else { return false }
            if op == "draft" {
                guard args.count == 2 else { return false }
                if let value = args["recipient"] as? String { return DraftBook.handle(value) }
                if let name = args["contact"] { return contactName(name) }
                return positiveID(args["chat_id"]) != nil
            }
            guard Set(args.keys) == ["draft_id", "recipients", "text"], let id = args["draft_id"] as? String,
                UUID(uuidString: id)?.uuidString.lowercased() == id,
                let members = args["recipients"] as? [String], (1...20).contains(members.count),
                members.allSatisfy(DraftBook.handle), members == members.sorted(),
                Set(members.map { $0.lowercased() }).count == members.count
            else { return false }
            return true
        }
        let allowed: [String: Set<String>] = [
            "status": [], "recent": ["limit", "direction", "contact", "chat_id", "service", "sms_address"],
            "conversations": ["limit", "direction", "service"],
            "unread": ["limit", "chat_id", "service"],
            "history": ["chat_id", "before_id", "limit", "service"], "list": ["match", "limit", "service"],
            "search": ["query", "limit", "chat_id", "service"],
        ]
        guard let fields = allowed[op], Set(args.keys).isSubset(of: fields),
            ["contact", "chat_id", "sms_address"].filter({ args[$0] != nil }).count <= 1,
            op != "history" || args["chat_id"] != nil,
            op != "search" || args["query"] != nil
        else { return false }
        for (k, v) in args {
            if k == "service" {
                guard let service = v as? String, ["imessage", "sms"].contains(service) else { return false }
            } else if k == "sms_address" {
                // Inbox access is independent of the installation's outbound SMS policy.
                guard args["service"] as? String == "sms", let address = v as? String,
                    address.range(of: #"\A(?:[0-9]{4,6}|\+[1-9][0-9]{6,14})\z"#,
                                  options: .regularExpression) != nil
                else { return false }
            } else if k == "direction" {
                guard let direction = v as? String, ["received", "sent", "both"].contains(direction)
                else { return false }
            } else if k == "contact" {
                guard contactName(v) else { return false }
            } else if k == "query" || k == "match" {
                guard let text = v as? String, (1...128).contains(text.unicodeScalars.count),
                    !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                    !text.unicodeScalars.contains(where: { $0.properties.generalCategory == .control })
                else { return false }
            } else {
                guard let n = positiveID(v), k != "limit" || n <= 20 else { return false }
            }
        }
        return true
    }

    private static func masked(_ handle: Any?) -> Bool {
        guard let value = handle as? String else { return false }
        let scalars = value.unicodeScalars
        return value == "[email]"
            || (scalars.count == 5 && scalars.first == "…"
                && scalars.dropFirst().allSatisfy { (48...57).contains($0.value) })
    }

    static func validateResolution(_ reply: Object) throws {
        guard Set(reply.keys) == ["messages", "resolution", "truncated", "candidates"],
            let messages = reply["messages"] as? [Object], messages.isEmpty,
            let resolution = reply["resolution"] as? String,
            ["ambiguous", "not_found", "incomplete"].contains(resolution),
            let truncated = reply["truncated"] as? NSNumber, CFGetTypeID(truncated) == CFBooleanGetTypeID(),
            truncated.boolValue == (resolution == "incomplete"),
            let candidates = reply["candidates"] as? [Object],
            resolution == "ambiguous" ? (2...10).contains(candidates.count) : candidates.isEmpty
        else { throw BridgeError.invalid }
        var ids = Set<Int64>()
        for candidate in candidates {
            guard Set(candidate.keys) == ["id", "name", "peer"],
                let id = positiveID(candidate["id"]), ids.insert(id).inserted,
                let name = candidate["name"] as? String, masked(candidate["peer"])
            else { throw BridgeError.invalid }
            try validateDisplayName(name)
        }
    }

    private static func validateInboxPage(_ op: String, _ args: Object, _ reply: Object) throws {
        let byNameOrAddress = args["contact"] != nil || args["sms_address"] != nil
        if op == "recent" && byNameOrAddress && reply["resolution"] != nil {
            try validateResolution(reply)
            return
        }
        let grouped = op == "conversations"
        let field = op == "list" || grouped ? "chats" : "messages"
        let limit = args["limit"] as? Int ?? 10
        guard Set(reply.keys).isSubset(of: [field, "truncated"]),
            let rows = reply[field] as? [Object], rows.count <= limit
        else { throw BridgeError.invalid }
        if op == "list" {
            // Conversation metadata has no message-level service or send status.
            for row in rows {
                guard Set(row.keys).isSubset(of: ["id", "last_message_at", "name", "peer", "is_group", "unread"])
                else { throw BridgeError.invalid }
            }
            return
        }

        // Reject a whole page on mismatch. Filtering after LIMIT could falsely
        // report no messages when newer outgoing texts filled the page.
        let direction: String
        if grouped || op == "recent" {
            guard let requested = args["direction"] as? String,
                let truncated = reply["truncated"] as? NSNumber, CFGetTypeID(truncated) == CFBooleanGetTypeID()
            else { throw BridgeError.invalid }
            direction = requested
        } else {
            direction = op == "unread" ? "received" : "both"
        }
        let sms = args["service"] as? String == "sms"
        var messageFields: Set<String> = ["id", "from_me", "text", "sent_at", "unread", "sender", "sender_name"]
        messageFields.formUnion(["attachments", "attachments_truncated", "text_status"])
        if sms { messageFields.formUnion(["service", "send_status"]) }
        if !grouped { messageFields.formUnion(["chat_id", "chat_name", "peer"]) }
        var chats = Set<Int64>()
        var messages = Set<Int64>()
        var scopedID = positiveID(args["chat_id"])
        for row in rows {
            let message: Object
            if grouped {
                guard
                    Set(row.keys).isSubset(of: [
                        "id", "last_message_at", "name", "peer", "is_group", "unread", "preview",
                    ]),
                    let id = positiveID(row["id"]), chats.insert(id).inserted,
                    let preview = row["preview"] as? Object,
                    let date = row["last_message_at"] as? String, date == preview["sent_at"] as? String,
                    row["unread"] == nil || (row["unread"] as? Bool == true && preview["unread"] as? Bool == true),
                    row["is_group"] as? Bool != true || row["peer"] == nil
                else { throw BridgeError.invalid }
                message = preview
            } else {
                guard row["chat_id"] == nil || positiveID(row["chat_id"]) != nil
                else { throw BridgeError.invalid }
                if byNameOrAddress || scopedID != nil {
                    guard let id = positiveID(row["chat_id"]), scopedID == nil || scopedID == id
                    else { throw BridgeError.invalid }
                    scopedID = id
                }
                message = row
            }
            guard FileContract.validMetadata(message),
                Set(message.keys).isSubset(of: messageFields),
                !sms || message["service"] as? String == "sms",
                let id = positiveID(message["id"]), messages.insert(id).inserted,
                let mine = message["from_me"] as? NSNumber, CFGetTypeID(mine) == CFBooleanGetTypeID(),
                direction == "both" || mine.boolValue == (direction == "sent"),
                !mine.boolValue
                    || (message["sender"] == nil && message["sender_name"] == nil && message["unread"] == nil),
                let date = message["sent_at"] as? String, validSecond(date),
                let text = message["text"] as? String,
                (1...(grouped ? 240 : 1501)).contains(text.unicodeScalars.count)
            else { throw BridgeError.invalid }
            if let status = message["text_status"] {
                switch status as? String {
                case "sensitive_redaction" where text == "[sensitive message hidden]":
                    break
                case "unsupported_content" where text == "[no displayable text]",
                     "parse_error" where text == "[no displayable text]":
                    break
                default: throw BridgeError.invalid
                }
            }
            if let status = message["send_status"] {
                guard sms, mine.boolValue, let value = status as? String,
                    ["sent", "delivered", "unknown"].contains(value)
                else { throw BridgeError.invalid }
            }
            for case let flag? in [row["is_group"], row["unread"], message["unread"]] {
                guard let number = flag as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID()
                else { throw BridgeError.invalid }
            }
            for case let name? in [row["name"], row["chat_name"], message["sender_name"]] {
                try validateDisplayName(name)
            }
            for case let handle? in [row["peer"], message["sender"]] {
                guard masked(handle) else { throw BridgeError.invalid }
            }
        }
    }

    func answer(
        _ packet: Data, challenge: String, now: () -> Int64, drafts: DraftBook? = nil,
        read: (String, Object) throws -> Object
    ) throws -> Data {
        let assignment = try open("assignment", packet)
        guard assignment["challenge"] as? String == challenge,
            let inner = assignment["packet"] as? String
        else { throw BridgeError.invalid }
        let job = try open("job", Data(inner.utf8))
        let start = now()
        guard let ticket = job["ticket"] as? String,
            UUID(uuidString: ticket)?.uuidString.lowercased() == ticket,
            let deadline = job["deadline"] as? Int64, deadline > start + 500, deadline <= start + 10000,
            let op = job["op"] as? String, let args = job["args"] as? Object,
            Self.validInbox(op, args)
        else { throw BridgeError.invalid }
        var result: Object = ["ticket": ticket, "deadline": deadline]
        do {
            let reply: Object
            if ["draft", "submit_draft", "sms_draft", "submit_sms", "check_sms_send", "file_draft", "submit_file"].contains(op) {
                reply = drafts?.execute(op, args, deadline: deadline) ?? ["error": "scope_disabled"]
            } else if op == "await_reply" {
                var query = args
                // Reserve time for the signed reply and transport, even when
                // an assignment has already spent part of its life in transit.
                let budget = deadline - now() - 1900
                guard budget >= 0, let requested = FileContract.number(args["wait_ms"], 0...5500)
                else { throw BridgeError.unavailable }
                query["wait_ms"] = min(requested, Int(budget))
                reply = try read(op, query)
                if reply["error"] == nil {
                    var page = reply
                    guard let anchor = Self.positiveID(page.removeValue(forKey: "anchor_id")),
                        args["after_id"] == nil || anchor == Self.positiveID(args["after_id"]),
                        let rows = page["messages"] as? [Object], rows.count <= 20,
                        args["from_now"] == nil || rows.isEmpty,
                        !rows.isEmpty || page["truncated"] as? Bool == false
                    else { throw BridgeError.invalid }
                    // Even when only the anchor was supplied, every reply must
                    // belong to one chat. Date order can differ from insert order.
                    if query["chat_id"] == nil, let first = rows.first {
                        guard let chat = Self.positiveID(first["chat_id"]) else { throw BridgeError.invalid }
                        query["chat_id"] = chat
                    }
                    query["direction"] = "received"
                    query["limit"] = 20
                    try Self.validateInboxPage("recent", query, page)
                    var cursor = anchor
                    for row in rows {
                        guard let id = Self.positiveID(row["id"]), id > cursor else { throw BridgeError.invalid }
                        cursor = id
                    }
                }
            } else if op == "attachment_chunk" {
                reply = try read(op, args)
                guard reply["error"] != nil || FileContract.validChunk(reply, args)
                else { throw BridgeError.invalid }
            } else if op == "status" {
                reply = try read(op, args)
            } else {
                var query = args
                if op == "recent" || op == "conversations" {
                    let latestOnly = op == "recent" && args["contact"] == nil
                        && args["chat_id"] == nil && args["sms_address"] == nil
                    query["direction"] = args["direction"] ?? (latestOnly ? "received" : "both")
                    query["limit"] = args["limit"] ?? (latestOnly ? 1 : 5)
                }
                reply = try read("inbox_" + op, query)
                if reply["error"] == nil { try Self.validateInboxPage(op, query, reply) }
            }
            if let error = reply["error"] as? String { result["error"] = error } else { result["data"] = reply }
        } catch { result["error"] = "read_failed" }
        guard now() < deadline else { throw BridgeError.invalid }
        return try seal("result", result)
    }
}
