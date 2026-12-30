import CryptoKit
import Darwin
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
        struct SMS: Equatable {
            // Contact identity stays in memory. A renamed or replaced card
            // invalidates an old draft even if its number has not changed.
            struct Identity: Equatable {
                let identifier: String
                let name: String
            }
            let address: String
            var contact: Identity?
            var field: String { address.hasPrefix("+") ? "recipient" : "short_code" }
        }
        var sms: SMS?
        // Part of the route snapshot so a changed contact invalidates a draft.
        var savedName: String?
        var confirmationName: String? { sms?.contact?.name ?? savedName }

        // The SMS chat ID and GUID are local evidence. Only the exact
        // resolved address is eligible for review and live account lookup.
        static func smsSnapshot(
            _ value: Object, for chatID: Int64, account: (String) throws -> String
        ) throws -> Route {
            guard DraftBook.smsPolicy == .general,
                Set(value.keys) == ["address", "thread_id", "thread_guid"],
                let address = value["address"] as? String, DraftBook.allowedSMS(address),
                let number = value["thread_id"] as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
                !CFNumberIsFloatType(number), number == NSNumber(value: chatID),
                (1...9_007_199_254_740_991).contains(chatID),
                let guid = value["thread_guid"] as? String,
                guid == "SMS;-;" + address || guid == "any;-;" + address
            else { throw Failure.invalid }
            return Route(participants: [address], guid: "", account: try account(address),
                         source: Source(id: chatID, guid: guid), sms: SMS(address: address))
        }

        static func snapshot(
            _ value: Object, for target: Object,
            account: ([String], String) throws -> String
        ) throws -> Route {
            var value = value
            var savedName: String?
            if target.count == 1, target["contact"] is String {
                if value["resolution"] as? String == "ambiguous" {
                    try Enrollment.validateResolution(value)
                    value.removeValue(forKey: "messages")
                    throw Failure.choices(value)
                }
                guard let name = value.removeValue(forKey: "confirmation_name") as? String
                else { throw Failure.invalid }
                try Enrollment.validateDisplayName(name)
                savedName = name
            }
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
            return Route(participants: peers, guid: guid, account: try account(peers, guid), source: source, savedName: savedName)
        }
    }
    private struct Draft {
        let destination: Object
        let text: String
        let route: Route
        let expires: Int64
    }
    private var drafts: [String: Draft] = [:]
    // A consumed draft ID can identify a read-only receipt, never another
    // send. Store the original database boundary and digest, not the text.
    private struct SMSAttempt {
        var query: Object
        let expires: Int64
        var verifiedID: Int?
    }
    private var smsAttempts: [String: SMSAttempt] = [:]
    private static let maximumID = 9_007_199_254_740_991
    private static let receiptLifetime: Int64 = 900_000
    private static let receiptLimit = 128
    private let receiptCache: ReceiptCache?

    // Short-lived read-only evidence survives a login service restart. The
    // local packet is authenticated for this enrollment and cannot be used
    // as a job. It contains no message text, draft or approval to replay.
    private struct ReceiptCache {
        let endpoint: Enrollment
        let path: URL
        static let kind = "local-sms-receipts-v1"

        init?(endpoint: Enrollment, home: URL) {
            let folder = home.appendingPathComponent("Library/Caches/local.chatgpt.MessageBridge")
            let fm = FileManager.default
            do {
                try fm.createDirectory(at: folder, withIntermediateDirectories: true,
                                       attributes: [.posixPermissions: 0o700])
                let attrs = try fm.attributesOfItem(atPath: folder.path)
                guard attrs[.type] as? FileAttributeType == .typeDirectory,
                    attrs[.ownerAccountID] as? UInt32 == getuid(),
                    let mode = attrs[.posixPermissions] as? Int, mode & 0o077 == 0
                else { return nil }
            } catch { return nil }
            self.endpoint = endpoint
            let scope = SHA256.hash(data: Data((endpoint.owner + "/" + endpoint.device).utf8))
                .map { String(format: "%02x", $0) }.joined()
            path = folder.appendingPathComponent(scope + ".receipts")
        }

        func load() -> [String: SMSAttempt] {
            let fd = Darwin.open(path.path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC)
            guard fd >= 0 else { return [:] }
            let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
            defer { try? file.close() }
            var info = stat()
            guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_uid == getuid(),
                info.st_nlink == 1, (1...65536).contains(info.st_size),
                let packet = try? file.read(upToCount: 65537), packet.count == info.st_size,
                let fields = try? endpoint.open(Self.kind, packet),
                let records = fields["receipts"] as? [String: Object], records.count <= receiptLimit
            else { return [:] }
            var restored: [String: SMSAttempt] = [:]
            for (id, var row) in records {
                let verified = row.removeValue(forKey: "verified_id")
                guard UUID(uuidString: id)?.uuidString.lowercased() == id,
                    let address = row["address"] as? String, allowedSMS(address),
                    let since = FileContract.number(row["since_ms"], 1...maximumID),
                    let low = FileContract.number(row["watermark"], 0...(maximumID - 1)),
                    let high = FileContract.number(row["through_id"] ?? maximumID, low...maximumID),
                    Set(row.keys).subtracting(["through_id"]) == ["since_ms","watermark","store","address","sha256"],
                    let store = row["store"] as? String, let digest = row["sha256"] as? String,
                    [store, digest].allSatisfy({ $0.range(of: #"\A[a-f0-9]{64}\z"#, options: .regularExpression) != nil })
                else { continue }
                var attempt = SMSAttempt(query: row, expires: Int64(since) + receiptLifetime)
                if let verified {
                    guard low < high, let mid = FileContract.number(verified, (low + 1)...high) else { continue }
                    attempt.verifiedID = mid
                }
                restored[id] = attempt
            }
            return restored
        }

        func save(_ attempts: [String: SMSAttempt]) {
            if attempts.isEmpty {
                _ = unlink(path.path)
                return
            }
            let records = attempts.mapValues { attempt in
                var row = attempt.query
                if let mid = attempt.verifiedID { row["verified_id"] = mid }
                return row
            }
            do {
                let packet = try endpoint.seal(Self.kind, ["receipts": records])
                try packet.write(to: path, options: .atomic)
                try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
            } catch {
                // Drop a stale snapshot rather than let its old open-ended
                // row range absorb later attempts after a restart.
                _ = unlink(path.path)
            }
        }
    }
    var upload: Upload?
    var pendingFile: PendingFile?
    let fileHome: URL
    let fileRead: (Object) throws -> Object
    let fileAttempt: (Route, URL, Int64) throws -> Bool
    let now: () -> Int64
    private let lookup: (Object) throws -> Route
    private let lookupSMS: (Object) throws -> Route
    private let smsReceipt: (Object) throws -> Object
    private let attempt: (Route, String, Int64) throws -> Bool

    enum Failure: Error { case ambiguous, choices(Object), missing, unavailable, invalid }

    init(
        clock: @escaping () -> Int64, lookup: @escaping (Object) throws -> Route,
        lookupSMS: @escaping (Object) throws -> Route = { _ in throw Failure.invalid },
        smsReceipt: @escaping (Object) throws -> Object = { _ in throw Failure.unavailable },
        smsEnrollment: Enrollment? = nil,
        fileHome: URL = FileManager.default.homeDirectoryForCurrentUser,
        fileRead: @escaping (Object) throws -> Object = { _ in throw Failure.unavailable },
        fileAttempt: @escaping (Route, URL, Int64) throws -> Bool = { _, _, _ in throw Failure.unavailable },
        attempt: @escaping (Route, String, Int64) throws -> Bool
    ) {
        now = clock
        self.lookup = lookup
        self.lookupSMS = lookupSMS
        self.smsReceipt = smsReceipt
        self.fileHome = fileHome
        self.fileRead = fileRead
        self.fileAttempt = fileAttempt
        self.attempt = attempt
        receiptCache = smsEnrollment.flatMap { ReceiptCache(endpoint: $0, home: fileHome) }
        smsAttempts = receiptCache?.load() ?? [:]
        prune()
    }
    private func fresh() -> String { UUID().uuidString.lowercased() }
    func prune() {
        let t = now()
        if let upload, upload.expires <= t { self.upload = nil }
        if let pendingFile, pendingFile.expires <= t { self.pendingFile = nil }
        drafts = drafts.filter { $0.value.expires > t }
        let priorCount = smsAttempts.count
        smsAttempts = smsAttempts.filter { $0.value.expires > t && $0.value.expires - Self.receiptLifetime <= t }
        if smsAttempts.count != priorCount { receiptCache?.save(smsAttempts) }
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

    // Signed installations opt in to either general SMS or a single legacy
    // code. Missing, conflicting or malformed settings never broaden access.
    enum SMSPolicy: Equatable {
        case disabled, general, pinned(String)

        static func read(_ resources: URL?) -> SMSPolicy {
            guard let resources,
                let files = try? FileManager.default.contentsOfDirectory(atPath: resources.path)
            else { return .disabled }
            let general = files.contains("allow-sms")
            let pinned = files.contains("sms-short-code")
            guard general != pinned,
                let raw = try? Data(contentsOf: resources.appendingPathComponent(
                    general ? "allow-sms" : "sms-short-code"))
            else { return .disabled }
            let value = String(decoding: raw.last == 10 ? raw.dropLast() : raw, as: UTF8.self)
            if general { return value == "1" ? .general : .disabled }
            guard value.utf8.count == 5, value.utf8.allSatisfy({ (48...57).contains($0) })
            else { return .disabled }
            return .pinned(value)
        }
    }

    static var smsPolicy: SMSPolicy { SMSPolicy.read(Bundle.main.resourceURL) }

    static func allowedSMS(_ address: String) -> Bool {
        switch smsPolicy {
        case .disabled: return false
        case .pinned(let code): return address == code
        case .general:
            if address.hasPrefix("+") { return !address.contains("@") && handle(address) }
            return (4...6).contains(address.utf8.count) && address.utf8.allSatisfy { (48...57).contains($0) }
        }
    }

    func verified(_ target: Object, sms: Bool) throws -> Route {
        if sms {
            let r = try lookupSMS(target)
            guard target.count == 1, let route = r.sms, Self.allowedSMS(route.address),
                r.participants == [route.address], r.guid.isEmpty, r.savedName == nil,
                (1...254).contains(r.account.utf8.count), r.account.utf8.allSatisfy({ (33...126).contains($0) })
            else { throw Failure.invalid }
            if let source = r.source {
                guard Self.smsPolicy == .general, route.contact == nil,
                    target["chat_id"] as? NSNumber == NSNumber(value: source.id),
                    source.guid == "SMS;-;" + route.address || source.guid == "any;-;" + route.address
                else { throw Failure.invalid }
            } else if target["contact"] is String {
                guard route.field == "recipient", let card = route.contact,
                    !card.identifier.isEmpty, !card.name.isEmpty
                else { throw Failure.invalid }
                try Enrollment.validateDisplayName(card.name)
            } else {
                guard route.contact == nil, target[route.field] as? String == route.address
                else { throw Failure.invalid }
            }
            return r
        }
        let r = try lookup(target)
        guard r.sms == nil, (target["contact"] != nil) == (r.savedName != nil) else { throw Failure.invalid }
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
        if op == "check_sms_send", let id = args["correlation_id"] as? String {
            return verifySMS(id, deadline: deadline)
        }
        if op == "file_draft" {
            drafts.removeAll()
            pendingFile = nil
            return prepareFile(args, deadline: deadline)
        }
        if op == "submit_file" {
            if let id = args["draft_id"] as? String { drafts.removeValue(forKey: id) }
            return submitFile(args, deadline: deadline)
        }
        if op == "draft" || op == "sms_draft" {
            upload = nil
            pendingFile = nil
            drafts.removeAll()  // A new preparation retires the previous draft, even on failure.
            var target = args
            guard let body = target.removeValue(forKey: "text") as? String else { return invalid }
            do {
                let route = try verified(target, sms: op == "sms_draft")
                guard now() < deadline else { return expired }
                let id = fresh()
                let expiry = now() + 180000
                drafts[id] = Draft(destination: target, text: body, route: route, expires: expiry)
                var result: Object = ["draft_id": id, "expires_at": expiry, "text": body]
                if let sms = route.sms { result[sms.field] = sms.address }
                else { result["recipients"] = route.participants }
                if let name = route.confirmationName { result["confirmation_name"] = name }
                return result
            } catch Failure.choices(let choices) { return choices }
            catch Failure.ambiguous { return ["error": "ambiguous_recipient"] } catch Failure.missing {
                return ["error": "recipient_not_found"]
            } catch Failure.unavailable { return ["error": "messages_automation_unavailable"] } catch {
                return ["error": op == "sms_draft" ? "sms_route_unavailable" : "unverified_route"]
            }
        }
        // Consume before revalidation. ChatGPT controls the dialogue. The
        // device can verify exact text and participants, not voice playback.
        if let pendingFile, args["draft_id"] as? String == pendingFile.id { self.pendingFile = nil }
        guard op == "submit_draft" || op == "submit_sms", let id = args["draft_id"] as? String,
            let d = drafts.removeValue(forKey: id)
        else { return expired }
        guard let text = args["text"] as? String, d.text.utf8.elementsEqual(text.utf8)
        else { return ["status": "blocked"] }
        if let sms = d.route.sms {
            guard op == "submit_sms", args[sms.field] as? String == sms.address
            else { return ["status": "blocked"] }
        } else {
            guard op == "submit_draft", args["recipients"] as? [String] == d.route.participants
            else { return ["status": "blocked"] }
        }
        let end = min(d.expires, deadline)
        guard let live = try? verified(d.destination, sms: op == "submit_sms"),
            live == d.route, now() + 500 < end
        else { return ["status": "blocked"] }
        if let sms = live.sms {
            return submitSMS(id, live, sms.address, d.text, end, deadline)
        }
        do {
            return ["status": try attempt(live, d.text, end) ? "submitted" : "blocked"]
        } catch { return ["status": "uncertain"] }
    }

    // A returned Apple event alone says nothing about the outgoing record.
    // Take the baseline before the sole send. Only read-only checks may poll.
    private func submitSMS(
        _ id: String, _ route: Route, _ address: String, _ text: String, _ expires: Int64, _ deadline: Int64
    ) -> Object {
        let start = now()
        guard var query = try? smsReceipt(["address": address]),
            Set(query.keys) == ["watermark", "since_ms", "store"],
            let watermark = FileContract.number(query["watermark"], 0...(Self.maximumID - 1)),
            let since = query["since_ms"] as? NSNumber, CFGetTypeID(since) != CFBooleanGetTypeID(),
            !CFNumberIsFloatType(since), since.int64Value >= start, since.int64Value <= now(),
            let store = query["store"] as? String,
            store.range(of: #"\A[a-f0-9]{64}\z"#, options: .regularExpression) != nil,
            now() + 500 < expires, now() + 2500 < deadline
        else { return ["status": "blocked"] }

        query["address"] = address
        query["sha256"] = SHA256.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined()
        // The next preflight closes the previous attempt's row range. This
        // prevents a later SMS to the same number from verifying an older one.
        for (key, prior) in smsAttempts where prior.verifiedID == nil
            && prior.query["through_id"] == nil && prior.query["address"] as? String == address
            && prior.query["store"] as? String == store {
            smsAttempts[key]?.query["through_id"] = watermark
        }
        if smsAttempts.count >= Self.receiptLimit, let oldest = smsAttempts.min(by: { $0.value.expires < $1.value.expires }) {
            smsAttempts.removeValue(forKey: oldest.key)
        }
        smsAttempts[id] = SMSAttempt(query: query, expires: since.int64Value + Self.receiptLifetime)
        receiptCache?.save(smsAttempts)
        do {
            guard try attempt(route, text, expires) else {
                smsAttempts.removeValue(forKey: id)
                receiptCache?.save(smsAttempts)
                return ["status": "blocked"]
            }
        } catch {
            // Even a timed-out Apple event can complete. Check the same
            // baseline exactly as for an acknowledgement. Never send again.
        }
        return verifySMS(id, deadline: deadline)
    }

    private func verifySMS(_ id: String, deadline: Int64) -> Object {
        guard let record = smsAttempts[id], record.expires > now(),
            let address = record.query["address"] as? String, Self.allowedSMS(address)
        else { return ["status": "unknown"] }
        if let mid = record.verifiedID { return ["status": "sent", "message_id": mid] }
        let uncertain = ["status": "unverified"]
        let budget = deadline - now() - 1600
        let high = record.query["through_id"] as? Int ?? Self.maximumID
        guard budget >= 0, let low = FileContract.number(record.query["watermark"], 0...(Self.maximumID - 1)),
            low < high else { return uncertain }
        var query = record.query
        // One fresh snapshot now. Rechecks run as separate read-only jobs
        // so delayed carrier state never holds up a pending reply or send.
        query["wait_ms"] = Int64(0)
        guard let proof = try? smsReceipt(query), let result = proof["status"] as? String
        else { return uncertain }
        if result == "failed" && proof.count == 1 { return ["status": "failed"] }
        guard result == "sent", proof.count == 2,
            let mid = FileContract.number(proof["message_id"], (low + 1)...high)
        else { return uncertain }
        // A successful proof remains specific to its original row even when
        // other sends or database deletions follow. It says nothing about delivery.
        smsAttempts[id]?.verifiedID = mid
        receiptCache?.save(smsAttempts)
        return ["status": "sent", "message_id": mid]
    }
}
