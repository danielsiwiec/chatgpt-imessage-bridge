// No Messages adapter, Contacts, network or user database. The fixture uses an isolated bundle.
import Foundation

@main private struct SMSTests {
    static func main() throws {
        let code = "05551"
        let body = "Café 🌲\nFixture"
        let args: Object = ["short_code": code, "text": body]
        if CommandLine.arguments.dropFirst().first == "disabled" {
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
        let sms = Route(participants: [code], guid: "", account: "SMS:fixture", smsCode: code)
        let peer = "recipient@example.invalid"
        let direct = Route(participants: [peer], guid: "", account: "fixture")
        var now: Int64 = 1_800_000_000_000
        var attempts = 0
        var candidate: Route? = sms
        var fail = false
        let drafts = DraftBook(
            clock: { now },
            lookup: { target in
                if target["recipient"] as? String == peer { return direct }
                guard target["short_code"] as? String == code, let route = candidate else {
                    throw DraftBook.Failure.invalid
                }
                return route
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
            nil, direct, Route(participants: ["05552"], guid: "", account: sms.account, smsCode: code),
            Route(participants: [code], guid: "", account: sms.account),
            Route(participants: [code], guid: "iMessage;-;05551", account: sms.account, smsCode: code),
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
        candidate = Route(participants: [code], guid: "", account: "different", smsCode: code)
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
        precondition(call("submit_sms", approved)["status"] as? String == "submitted")
        precondition(call("submit_sms", approved)["error"] as? String == "draft_unavailable")
        fail = true
        let uncertain = prepare()
        precondition(call("submit_sms", uncertain)["status"] as? String == "uncertain")
        precondition(call("submit_sms", uncertain)["error"] as? String == "draft_unavailable")
        precondition(attempts == 2)
        // Exercise the authenticated transport with the same fake attempt closure.
        fail = false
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
        precondition((sent["data"] as? Object)?["status"] as? String == "submitted")
        let repeated = try roundTrip("submit_sms", wire)
        precondition(repeated["error"] as? String == "draft_unavailable" && attempts == 3)
        print(
            "PASS exact SMS route, one-use drafts, transport separation, account changes and no retry")
    }
}
