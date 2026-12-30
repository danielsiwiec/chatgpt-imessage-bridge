// No Messages adapter, Contacts, network or user database. The fixture uses an isolated bundle.
import Foundation
import CryptoKit

@main private struct SMSTests {
    static func main() throws {
        let code = "05551"
        let body = "Café 🌲\nFixture"
        let args: Object = ["short_code": code, "text": body]
        let mode = CommandLine.arguments.dropFirst().first
        let probe = ["correlation_id": UUID().uuidString.lowercased()]
        precondition(Enrollment.validInbox("check_sms_send", probe) == (mode != "disabled"))
        precondition(!Enrollment.validInbox("check_sms_send", ["correlation_id": "invalid"]))
        precondition(!Enrollment.validInbox("check_sms_send", probe.merging(["text": body]) { a, _ in a }))
        precondition(!Enrollment.validInbox("check_sms_send", ["draft_id": probe["correlation_id"]!]))
        precondition(Enrollment.validInbox("sms_draft", ["chat_id": 9, "text": body]) == (mode == "general"))
        if mode == "general" {
            chatDraft()
            general()
            return
        }
        precondition(!Enrollment.validInbox("sms_draft", ["recipient": "+12025550123", "text": body]))
        precondition(!Enrollment.validInbox("sms_draft", ["contact": "Alex", "text": body]))
        if mode == "disabled" {
            precondition(!DraftBook.allowedSMS(code))
            precondition(!Enrollment.validInbox("sms_draft", args))
            return
        }
        precondition(DraftBook.allowedSMS(code))
        precondition(!DraftBook.handle(code))
        precondition(!Enrollment.validInbox("draft", ["recipient": code, "text": body]))
        precondition(!Enrollment.validInbox("draft", args))
        for other in ["05552", "5551", "05551\n", " 05551", "+05551", "０５５５１", "05551@x.test"] {
            precondition(!DraftBook.allowedSMS(other))
            precondition(!Enrollment.validInbox("sms_draft", ["short_code": other, "text": body]))
        }
        for extra in ["contact", "chat_id", "recipient", "recipients", "skip_review"] {
            precondition(!Enrollment.validInbox("sms_draft", args.merging([extra: "X"]) { a, _ in a }))
        }
        typealias Route = DraftBook.Route
        let sms = Route(participants: [code], guid: "", account: "SMS:fixture", sms: .init(address: code))
        let peer = "recipient@example.invalid"
        let direct = Route(participants: [peer], guid: "", account: "fixture")
        var now: Int64 = 1_800_000_000_000
        var attempts = 0
        var candidate: Route? = sms
        var fail = false
        var outcome = "sent"
        var tracking = true
        var preflights = 0
        var checks = 0
        let drafts = DraftBook(
            clock: { now },
            lookup: { target in
                precondition(target["recipient"] as? String == peer)
                return direct
            },
            lookupSMS: { target in
                guard target["short_code"] as? String == code, let route = candidate else {
                    throw DraftBook.Failure.invalid
                }
                return route
            },
            smsReceipt: { args in
                precondition(args["address"] as? String == code)
                if args.count == 1 {
                    preflights += 1
                    if !tracking { return ["error": "unavailable"] }
                    return ["since_ms": now, "watermark": 8, "store": String(repeating: "b", count: 64)]
                }
                checks += 1
                precondition(Set(args.keys) == ["address","since_ms","watermark","store","sha256","wait_ms"])
                precondition(args["sha256"] as? String ==
                    "4e002845e7b5dcde3c3f1ad28930f4ba1b6db8b85f8fd3f3e2d9308a788af098")
                precondition(args["wait_ms"] as? Int64 == 0)
                if outcome == "unavailable" { throw DraftBook.Failure.unavailable }
                if outcome == "sent" { return ["status": outcome, "message_id": 9] }
                return ["status": outcome]
            },
            attempt: { target, payload, _ in
                precondition(target == sms && payload.utf8.elementsEqual(body.utf8))
                attempts += 1
                if fail { throw DraftBook.Failure.unavailable }
                return true
            })
        func call(_ op: String, _ data: Object) -> Object {
            drafts.execute(op, data, deadline: now + 10000)
        }
        func prepare() -> Object {
            let result = call("sms_draft", args)
            precondition(Set(result.keys) == ["draft_id", "short_code", "text", "expires_at"])
            precondition(result["short_code"] as? String == code && result["text"] as? String == body)
            return ["draft_id": result["draft_id"] as! String, "short_code": code, "text": body]
        }
        for invalid in [
            nil, direct, Route(participants: ["05552"], guid: "", account: sms.account, sms: .init(address: code)),
            Route(participants: [code], guid: "", account: sms.account),
            Route(participants: [code], guid: "iMessage;-;05551", account: sms.account, sms: .init(address: code)),
        ] {
            candidate = invalid
            precondition(call("sms_draft", args)["error"] as? String == "sms_route_unavailable")
        }
        candidate = sms
        let old = prepare()
        let current = prepare()
        precondition(call("submit_sms", old)["error"] as? String == "draft_unavailable")
        var changed = current
        changed["text"] = "Cafe\u{301} 🌲\nFixture"
        precondition(call("submit_sms", changed)["status"] as? String == "blocked")
        precondition(call("submit_sms", current)["error"] as? String == "draft_unavailable")
        let switched = prepare()
        candidate = Route(participants: [code], guid: "", account: "different", sms: .init(address: code))
        precondition(call("submit_sms", switched)["status"] as? String == "blocked")
        candidate = sms
        let cross = prepare()
        let mix: Object = ["draft_id": cross["draft_id"]!, "recipients": [peer], "text": body]
        precondition(call("submit_draft", mix)["status"] as? String == "blocked")
        let normal = call("draft", ["recipient": peer, "text": body])
        var other = args
        other["draft_id"] = normal["draft_id"]
        precondition(call("submit_sms", other)["status"] as? String == "blocked")
        let expired = prepare()
        now += 180000
        precondition(call("submit_sms", expired)["error"] as? String == "draft_unavailable")
        precondition(attempts == 0)
        let approved = prepare()
        let confirmed = call("submit_sms", approved)
        precondition(confirmed["status"] as? String == "sent" && confirmed["message_id"] as? Int == 9)
        precondition(call("submit_sms", approved)["error"] as? String == "draft_unavailable")
        fail = true
        outcome = "unverified"
        let uncertain = prepare()
        precondition(call("submit_sms", uncertain)["status"] as? String == "unverified")
        precondition(call("submit_sms", uncertain)["error"] as? String == "draft_unavailable")
        precondition(attempts == 2)
        // Exercise the authenticated transport with the same fake attempt closure.
        fail = false
        outcome = "sent"
        let fixture: Object = [
            "owner": "fixture", "device": UUID().uuidString.lowercased(),
            "token": String(repeating: "x", count: 32),
            "key": Data(repeating: 4, count: 32).base64EncodedString(),
        ]
        let device = try Enrollment(JSONSerialization.data(withJSONObject: fixture))
        func roundTrip(_ op: String, _ input: Object) throws -> Object {
            let job = try device.seal(
                "job",
                ["ticket": UUID().uuidString.lowercased(), "deadline": now + 9000, "op": op, "args": input])
            let packet = try device.seal(
                "assignment", ["challenge": "fixture", "packet": String(decoding: job, as: UTF8.self)])
            let reply = try device.answer(
                packet, challenge: "fixture", now: { now }, drafts: drafts,
                read: { _, _ in fatalError("SMS must never access the inbox") })
            return try device.open("result", reply)
        }
        let result = try roundTrip("sms_draft", args)
        let prepared = result["data"] as! Object
        precondition(prepared["short_code"] as? String == code && prepared["text"] as? String == body)
        var wire = args
        wire["draft_id"] = prepared["draft_id"]
        let sent = try roundTrip("submit_sms", wire)
        precondition((sent["data"] as? Object)?["status"] as? String == "sent")
        precondition((sent["data"] as? Object)?["message_id"] as? Int == 9)
        let checked = try roundTrip("check_sms_send", ["correlation_id": wire["draft_id"]!])
        let proof = checked["data"] as! Object
        precondition(proof.count == 2 && proof["status"] as? String == "sent" && proof["message_id"] as? Int == 9)
        let missing = try roundTrip("check_sms_send", probe)
        precondition((missing["data"] as? Object)?["status"] as? String == "unknown")
        let repeated = try roundTrip("submit_sms", wire)
        precondition(repeated["error"] as? String == "draft_unavailable" && attempts == 3)
        precondition(preflights == 3 && checks == 3)
        tracking = false
        precondition(call("submit_sms", prepare())["status"] as? String == "blocked")
        precondition(preflights == 4 && attempts == 3 && checks == 3)
        tracking = true
        for (proof, expected) in [("failed", "failed"), ("submitted", "unverified"),
                                  ("unavailable", "unverified"), ("sent", "sent")] {
            outcome = proof
            fail = true  // An event timeout must never trigger another send.
            let draft = prepare()
            let before = attempts
            precondition(call("submit_sms", draft)["status"] as? String == expected)
            precondition(call("submit_sms", draft)["error"] as? String == "draft_unavailable")
            precondition(attempts == before + 1 && checks == attempts)
        }
        delayedReceipt(sms, args)
        try restartReceipt(sms, args, device, fixture)
        print(
            "PASS exact SMS route, one-use drafts, transport separation, account changes and no retry")
    }

    private static func delayedReceipt(_ route: DraftBook.Route, _ args: Object) {
        var now: Int64 = 1_800_000_000_000
        var baseline = 8
        var evidence: Object = ["status": "unverified"]
        var pendingQuery: Object = [:]
        var attempts = 0
        var timeout = false
        var blocked = false
        let book = DraftBook(
            clock: { now }, lookup: { _ in fatalError() }, lookupSMS: { _ in route },
            smsReceipt: { query in
                if query.count == 1 {
                    return ["since_ms": now, "watermark": baseline, "store": String(repeating: "a", count: 64)]
                }
                pendingQuery = query
                return evidence
            },
            attempt: { _, _, deadline in
                attempts += 1
                if timeout {
                    now = deadline + 1
                    throw DraftBook.Failure.unavailable
                }
                return !blocked
            })
        func call(_ op: String, _ fields: Object) -> Object {
            book.execute(op, fields, deadline: now + 9000)
        }
        func prepare() -> Object {
            var draft = call("sms_draft", args)
            draft.removeValue(forKey: "expires_at")
            return draft
        }
        func check(_ draft: Object) -> Object {
            call("check_sms_send", ["correlation_id": draft["draft_id"]!])
        }
        let first = prepare()
        precondition(check(first)["status"] as? String == "unknown")
        precondition(call("submit_sms", first)["status"] as? String == "unverified")
        let firstQuery = pendingQuery
        precondition(check(first)["status"] as? String == "unverified")
        precondition(pendingQuery["wait_ms"] as? Int64 == 0)
        now += 10000
        baseline = 12
        let second = prepare()
        evidence = ["status": "sent", "message_id": 13]
        precondition(call("submit_sms", second)["message_id"] as? Int == 13)
        // The newer send's row must never satisfy the earlier correlation.
        precondition(check(first)["status"] as? String == "unverified")
        precondition(pendingQuery["through_id"] as? Int == 12)
        precondition(pendingQuery["since_ms"] as? Int64 == firstQuery["since_ms"] as? Int64)
        precondition(pendingQuery["watermark"] as? Int == 8)
        precondition(pendingQuery["sha256"] as? String == firstQuery["sha256"] as? String)
        for malformed: Object in [
            ["status": "sent"], ["status": "sent", "message_id": true],
            ["status": "sent", "message_id": 8], ["status": "sent", "message_id": 11.0],
            ["status": "sent", "message_id": 11, "text": "unexpected"],
            ["status": "failed", "message_id": 11],
        ] {
            evidence = malformed
            let result = check(first)
            precondition(result.count == 1 && result["status"] as? String == "unverified")
        }
        evidence = ["status": "sent", "message_id": 11]
        precondition(check(first)["message_id"] as? Int == 11)
        precondition(check(second)["message_id"] as? Int == 13)
        precondition(attempts == 2)
        precondition(call("submit_sms", first)["error"] as? String == "draft_unavailable")
        baseline = 14
        timeout = true
        let uncertain = prepare()
        precondition(call("submit_sms", uncertain)["status"] as? String == "unverified")
        timeout = false
        evidence = ["status": "sent", "message_id": 15]
        precondition(check(uncertain)["message_id"] as? Int == 15)
        precondition(attempts == 3)
        blocked = true
        let refused = prepare()
        precondition(call("submit_sms", refused)["status"] as? String == "blocked")
        precondition(check(refused)["status"] as? String == "unknown")
        now += 900_000
        for draft in [first, second, uncertain] {
            precondition(check(draft)["status"] as? String == "unknown")
        }
        precondition(attempts == 4)
        print("PASS correlated SMS verification, bounded row ranges, timeout recovery and expiry")
    }

    private static func restartReceipt(
        _ route: DraftBook.Route, _ args: Object, _ device: Enrollment, _ fixture: Object
    ) throws {
        let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: home, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: home) }
        var now: Int64 = 1_800_000_000_000
        var watermark = 9
        var attempts = 0
        var checks = 0
        var response: Object = ["status": "unverified"]
        func agent(_ endpoint: Enrollment) -> DraftBook {
            DraftBook(clock: { now }, lookup: { _ in fatalError() }, lookupSMS: { _ in route },
                smsReceipt: { query in
                    if query.count == 1 {
                        return ["since_ms": now, "watermark": watermark, "store": String(repeating: "a", count: 64)]
                    }
                    precondition(query["wait_ms"] as? Int64 == 0)
                    checks += 1
                    return response
                },
                smsEnrollment: endpoint, fileHome: home,
                attempt: { _, _, _ in attempts += 1; return true })
        }
        func submit(_ book: DraftBook) -> Object {
            var draft = book.execute("sms_draft", args, deadline: now + 10_000)
            draft.removeValue(forKey: "expires_at")
            let proof = book.execute("submit_sms", draft, deadline: now + 10_000)
            precondition(proof["status"] as? String == "unverified")
            return draft
        }
        func probe(_ book: DraftBook, _ draft: Object) -> Object {
            book.execute("check_sms_send", ["correlation_id": draft["draft_id"]!], deadline: now + 10_000)
        }
        let first = submit(agent(device))
        now += 2000
        watermark = 12
        let second = submit(agent(device))
        let folder = home.appendingPathComponent("Library/Caches/local.chatgpt.MessageBridge")
        let files = try FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)
        precondition(files.count == 1)
        let path = files[0]
        let sealed = try Data(contentsOf: path)
        let storage = try device.open("local-sms-receipts-v1", sealed)
        let decoded = storage["receipts"] as! [String: Object]
        let firstID = first["draft_id"] as! String
        precondition(decoded[firstID]?["through_id"] as? Int == 12)
        precondition(decoded[firstID]?["text"] == nil)
        precondition(sealed.range(of: Data(firstID.utf8)) == nil)
        precondition((try? device.open("job", sealed)) == nil)
        // The cache remains isolated if the relay owner or key changes.
        var different = fixture
        different["owner"] = "another-installation"
        let other = try Enrollment(JSONSerialization.data(withJSONObject: different))
        precondition(probe(agent(other), first)["status"] as? String == "unknown")
        different = fixture
        different["key"] = Data(repeating: 8, count: 32).base64EncodedString()
        let rekeyed = try Enrollment(JSONSerialization.data(withJSONObject: different))
        precondition(probe(agent(rekeyed), first)["status"] as? String == "unknown")
        response = ["status": "sent", "message_id": 13]
        precondition(probe(agent(device), first)["status"] as? String == "unverified")
        precondition(probe(agent(device), second)["message_id"] as? Int == 13)
        response = ["status": "sent", "message_id": 10]
        precondition(probe(agent(device), first)["message_id"] as? Int == 10)
        let count = checks
        let restored = agent(device)
        precondition(probe(restored, second)["message_id"] as? Int == 13)
        precondition(probe(restored, first)["message_id"] as? Int == 10)
        precondition(checks == count)
        let replay = restored.execute("submit_sms", first, deadline: now + 10_000)
        precondition(replay["error"] as? String == "draft_unavailable" && attempts == 2)
        try Data("damaged".utf8).write(to: path, options: .atomic)
        precondition(probe(agent(device), first)["status"] as? String == "unknown")
        try sealed.write(to: path, options: .atomic)
        now += 900_000
        precondition(probe(agent(device), second)["status"] as? String == "unknown")
        precondition(!FileManager.default.fileExists(atPath: path.path))
        print("PASS encrypted receipt restart, bounded range, no send replay, isolation and expiry")
    }

    private static func chatDraft() {
        typealias Route = DraftBook.Route
        var address = "00123"
        var guid = "SMS;-;" + address
        var attempts = 0
        let book = DraftBook(clock: {100}, lookup: { _ in fatalError("Unexpected iMessage route") },
            lookupSMS: { target in
                precondition(target["chat_id"] as? Int == 9)
                return try Route.smsSnapshot(["address": address, "thread_id": 9, "thread_guid": guid],
                                             for: 9) { _ in "SMS:fixture" }
            }, smsReceipt: { args in
                if args.count == 1 {
                    return ["since_ms": 100, "watermark": 0, "store": String(repeating: "0", count: 64)]
                }
                return ["status": "sent", "message_id": 1]
            }, attempt: { target, text, _ in
                precondition(target.sms?.address == address && target.guid.isEmpty && text == "fixture")
                attempts += 1
                return true
            })
        func draft() -> Object {
            var d = book.execute("sms_draft", ["chat_id": 9, "text": "fixture"], deadline: 9000)
            precondition(d.removeValue(forKey: "expires_at") != nil)
            precondition(Set(d.keys) == ["draft_id", "text", address.hasPrefix("+") ? "recipient" : "short_code"])
            precondition((d["recipient"] ?? d["short_code"]) as? String == address)
            return d
        }
        let png = Data([137,80,78,71,13,10,26,10])
        let file: Object = ["service": "sms", "chat_id": 9, "file_name": "test.png", "offset": 0,
            "size": png.count, "upload_id": UUID().uuidString.lowercased(),
            "data_base64": png.base64EncodedString(),
            "sha256": SHA256.hash(data: png).map { String(format: "%02x", $0) }.joined()]
        var mms = book.execute("file_draft", file, deadline: 9000)
        precondition(mms.removeValue(forKey: "expires_at") != nil && mms["recipients"] as? [String] == [address])
        guid = "any;-;" + address
        precondition(book.execute("submit_file", mms, deadline: 9000)["status"] as? String == "blocked")
        guid = "SMS;-;" + address
        let original = draft()
        guid = "any;-;" + address
        precondition(book.execute("submit_sms", original, deadline: 9000)["status"] as? String == "blocked")
        let unified = draft()
        address = "+12025550123"
        guid = "any;-;" + address
        precondition(book.execute("submit_sms", unified, deadline: 9000)["status"] as? String == "blocked")
        precondition(attempts == 0)
        let approved = draft()
        precondition(book.execute("submit_sms", approved, deadline: 9000)["status"] as? String == "sent")
        precondition(attempts == 1)
        let bad: [Object] = [
            ["address": address, "thread_id": 7, "thread_guid": guid],
            ["address": address, "thread_id": 9, "thread_guid": "iMessage;-;" + address],
            ["address": "…0123", "thread_id": 9, "thread_guid": "SMS;-;…0123"],
            ["address": address, "thread_id": 9, "thread_guid": guid, "extra": true],
        ]
        for snapshot in bad {
            precondition((try? Route.smsSnapshot(snapshot, for: 9) { _ in fatalError("Invalid snapshot") }) == nil)
        }
        print("PASS SMS chat snapshot, exact destination and route revalidation")
    }

    private static func general() {
        let body = "Exact text 🌳"
        let phone = "+12025550123"
        let name = "Alex"
        let person: Object = ["contact": name, "text": body]
        let number: Object = ["recipient": phone, "text": body]
        let code: Object = ["short_code": "004321", "text": body]
        let id = UUID().uuidString.lowercased()
        for destination in [code, number, person] {
            precondition(Enrollment.validInbox("sms_draft", destination))
            var submit = destination
            submit["draft_id"] = id
            precondition(Enrollment.validInbox("submit_sms", submit) == (destination["contact"] == nil))
            for key in ["recipient", "short_code", "contact", "chat_id", "skip_review"] where destination[key] == nil {
                var extra = destination
                extra[key] = phone
                precondition(!Enrollment.validInbox("sms_draft", extra))
            }
        }
        for valid in ["0000", "00001", "456789"] {
            precondition(Enrollment.validInbox("sms_draft", ["short_code": valid, "text": body]))
        }
        for valid in ["+1234567", "+123456789012345"] {
            precondition(Enrollment.validInbox("sms_draft", ["recipient": valid, "text": body]))
        }
        for bad in ["123", "1234567", " 05551", "+05551", "０５５５１", "05551\n", phone] {
            precondition(!Enrollment.validInbox("sms_draft", ["short_code": bad, "text": body]))
        }
        for bad in ["00001", "2025550123", "+01234567", "+12025550;12", "+12025550123\n", "+123456",
                    "+1234567890123456", "+1234567@invalid.test", "a@invalid.test", "+１２３４５６７"] {
            precondition(!Enrollment.validInbox("sms_draft", ["recipient": bad, "text": body]))
        }
        precondition(!Enrollment.validInbox("sms_draft", ["contact": phone, "text": body]))

        typealias Route = DraftBook.Route
        let direct = Route(participants: [phone], guid: "", account: "fixture")
        func route(_ address: String, _ card: Route.SMS.Identity? = nil) -> Route {
            Route(participants: [address], guid: "", account: "SMS:fixture", sms: .init(address: address, contact: card))
        }
        var contact = Route.SMS.Identity(identifier: "fixture", name: "Alex Lee")
        var resolved = phone
        var attempts = 0
        var invalid = false
        let book = DraftBook(
            clock: { 100 },
            lookup: { _ in direct },
            lookupSMS: { target in
                if invalid { return direct }
                if target["contact"] as? String == name { return route(resolved, contact) }
                if let short = target["short_code"] as? String { return route(short) }
                return route(resolved)
            },
            smsReceipt: { args in
                if args.count == 1 {
                    return ["since_ms": 100, "watermark": 0, "store": String(repeating: "0", count: 64)]
                }
                return ["status": "sent", "message_id": 1]
            },
            attempt: { target, text, _ in
                precondition(target.sms != nil && text == body)
                attempts += 1
                return true
            })
        func call(_ op: String, _ data: Object) -> Object { book.execute(op, data, deadline: 9000) }
        func draft(_ data: Object) -> Object {
            var reply = call("sms_draft", data)
            if data["contact"] != nil {
                precondition(reply.removeValue(forKey: "confirmation_name") as? String == contact.name)
            }
            let field = data["short_code"] == nil ? "recipient" : "short_code"
            precondition(Set(reply.keys) == [field, "text", "draft_id", "expires_at"])
            precondition(reply[field] as? String == (data["short_code"] as? String ?? phone))
            precondition(reply["text"] as? String == body)
            reply.removeValue(forKey: "expires_at")
            return reply
        }
        invalid = true
        precondition(call("sms_draft", number)["error"] as? String == "sms_route_unavailable")
        invalid = false
        var pending = draft(person)
        resolved = "+12025550124"
        precondition(call("submit_sms", pending)["status"] as? String == "blocked")
        precondition(call("sms_draft", number)["error"] as? String == "sms_route_unavailable")
        resolved = phone
        pending = draft(person)
        contact = .init(identifier: "different", name: "Alex Lee")
        precondition(call("submit_sms", pending)["status"] as? String == "blocked")
        pending = draft(person)
        contact = .init(identifier: "different", name: "Alex Kim")
        precondition(call("submit_sms", pending)["status"] as? String == "blocked")
        pending = draft(number)
        pending["recipient"] = "+12025550124"
        precondition(call("submit_sms", pending)["status"] as? String == "blocked")
        pending = draft(code)
        pending["short_code"] = "004322"
        precondition(call("submit_sms", pending)["status"] as? String == "blocked")
        // Both services can accept the same number. The operation is pinned too.
        let sms = draft(number)
        let changed: Object = ["draft_id": sms["draft_id"]!, "text": body, "recipients": [phone]]
        precondition(call("submit_draft", changed)["status"] as? String == "blocked")
        let imessage = call("draft", number)
        pending = number
        pending["draft_id"] = imessage["draft_id"]
        precondition(call("submit_sms", pending)["status"] as? String == "blocked")
        precondition(attempts == 0)
        for data in [person, number, code] {
            pending = draft(data)
            precondition(call("submit_sms", pending)["status"] as? String == "sent")
            precondition(call("submit_sms", pending)["error"] as? String == "draft_unavailable")
        }
        precondition(attempts == 3)
        print("PASS SMS numbers, saved contacts, short codes, exact routes and transport separation")
    }
}
