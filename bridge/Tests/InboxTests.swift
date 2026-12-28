// Pure codec tests. No device, network, user data or Keychain.
import Foundation

@main struct InboxTests {
    static func testPages(_ device: Enrollment, _ now: Int64) throws {
        func check(_ op: String, _ args: Object, _ rows: [Object], _ metadata: Object = [:], accepted: Bool) throws
        {
            let job = try device.seal(
                "job", ["ticket": UUID().uuidString.lowercased(), "deadline": now + 9000, "op": op, "args": args])
            let packet = try device.seal(
                "assignment", ["challenge": "fixture", "packet": String(decoding: job, as: UTF8.self)])
            var calls = 0
            func read(_ local: String, _ query: Object) throws -> Object {
                calls += 1
                let scoped = args["contact"] != nil || args["chat_id"] != nil
                precondition(local == "inbox_" + op && query.count == (scoped ? 3 : 2))
                precondition(query["contact"] as? String == args["contact"] as? String)
                precondition(query["chat_id"] as? Int == args["chat_id"] as? Int)
                let latest = op == "recent" && !scoped
                let direction = args["direction"] as? String ?? (latest ? "received" : "both")
                let limit = args["limit"] as? Int ?? (latest ? 1 : 5)
                precondition(query["direction"] as? String == direction && query["limit"] as? Int == limit)
                let field = op == "recent" ? "messages" : "chats"
                let reply: Object = [field: rows, "truncated": false]
                return try object(JSONSerialization.data(withJSONObject: reply.merging(metadata) { _, new in new }))
            }
            let reply = try device.answer(packet, challenge: "fixture", now: { now }, read: read)
            let result = try device.open("result", reply)
            precondition(calls == 1)
            if accepted {
                precondition(result["data"] != nil && result["error"] == nil)
            } else {
                precondition(result["data"] == nil && result["error"] as? String == "read_failed")
            }
        }
        for op in ["recent", "conversations"] {
            for bad: Any in [NSNull(), 0, true, "in", "outgoing", "Received", "sent ", "both\n", ["received"]] {
                precondition(!Enrollment.validInbox(op, ["direction": bad]))
            }
            for bad: Any in [0, -1, true, 1.2, 21, "10"] {
                precondition(!Enrollment.validInbox(op, ["direction": "sent", "limit": bad]))
            }
            precondition(!Enrollment.validInbox(op, ["direction": "sent", "match": "unexpected"]))
            try check(op, [:], [], accepted: true)
        }
        for op in ["status", "unread", "list", "history", "search"] {
            precondition(!Enrollment.validInbox(op, ["direction": "received"]))
        }

        let stamp = "2026-01-10T02:03:04-08:00"
        let incoming: Object = [
            "id": 1, "from_me": false, "text": "Fixture", "sent_at": stamp, "sender": "…1234",
            "sender_name": "Fixture Person", "unread": true,
        ]
        let sent: Object = ["id": 2, "from_me": true, "text": "Reply", "sent_at": stamp]
        func thread(_ id: Any, _ preview: Object) -> Object {
            ["id": id, "last_message_at": stamp, "preview": preview]
        }
        let a = thread(10, incoming)
        let b = thread(11, sent)
        try check("recent", [:], [incoming], accepted: true)
        try check("recent", [:], [sent], accepted: false)
        try check("recent", ["direction": "sent"], [sent], accepted: true)
        try check("recent", ["direction": "sent"], [incoming], accepted: false)
        try check("recent", ["direction": "both"], [sent, incoming], accepted: false)
        try check("recent", ["direction": "both", "limit": 2], [sent, incoming], accepted: true)
        try check("recent", ["limit": 2], [sent, incoming], accepted: false)
        try check("conversations", [:], [b, a], accepted: true)
        try check("conversations", ["limit": 1], [b, a], accepted: false)
        try check("conversations", ["direction": "received"], [b], accepted: false)
        try check("conversations", ["direction": "received"], [a], accepted: true)
        try check("conversations", ["direction": "sent"], [b], accepted: true)
        try check("conversations", ["direction": "sent"], [a], accepted: false)
        try check("conversations", [:], [a, thread(10, sent)], accepted: false)
        try check("conversations", [:], [a, thread(11, incoming)], accepted: false)
        for bad: Any in [true, 0, -1, 1.1, "10", 9_007_199_254_740_992] {
            try check("conversations", [:], [thread(bad, incoming)], accepted: false)
        }
        for patch: Object in [
            ["from_me": 0], ["text": String(repeating: "a", count: 241)], ["sender": "+12025550123"],
            ["chat_id": 8], ["extra": "omitted"], ["sent_at": "2026-01-10T02:03:05-08:00"],
        ] {
            try check(
                "conversations", [:], [thread(10, incoming.merging(patch) { _, new in new })], accepted: false)
        }
        for patch: Object in [["unread": true], ["sender": "…1234"], ["sender_name": "Wrong direction"]] {
            try check("conversations", [:], [thread(11, sent.merging(patch) { _, new in new })], accepted: false)
        }
        for patch: Object in [
            ["preview": NSNull()], ["unread": true], ["is_group": true, "peer": "…1234"], ["id": true],
        ] {
            try check("conversations", [:], [b.merging(patch) { _, new in new }], accepted: false)
        }
        let six = (1...6).map { i in thread(i, incoming.merging(["id": i]) { _, new in new }) }
        try check("conversations", [:], six, accepted: false)
        try check("conversations", ["limit": 6], six, accepted: true)
        print("PASS received-first single read, direction and per-conversation preview bounds")

        for valid in ["Zoë Kim", "O’Connor", "A.e\u{301}b", "Ji-Yeon", "李明", String(repeating: "é", count: 128)] {
            precondition(Enrollment.validInbox("recent", ["contact": valid]))
        }
        for bad: Any in [
            true, 5, NSNull(), "", " ", "x", "x Y", "…1234", "zoe@example.invalid", "Zoë\n", "a\u{301}",
            "*", "Å\u{200d}b", "Zoë_Kim", "Zoë2", String(repeating: "a", count: 129),
        ] {
            precondition(!Enrollment.validInbox("recent", ["contact": bad]))
        }
        for op in ["list", "history", "search", "status", "unread", "conversations"] {
            precondition(!Enrollment.validInbox(op, ["contact": "Zoë"]))
        }
        precondition(!Enrollment.validInbox("recent", ["contact": "Zoë", "chat_id": 5]))
        for bad: Any in [true, "1", 0, -1, 1.2, 9_007_199_254_740_992] {
            precondition(!Enrollment.validInbox("recent", ["chat_id": bad]))
        }
        let named: Object = ["contact": "Zoë"]
        let scoped: Object = ["chat_id": 5]
        let first = incoming.merging(["chat_id": 5]) { _, new in new }
        let second = sent.merging(["chat_id": 5]) { _, new in new }
        let other = sent.merging(["chat_id": 6]) { _, new in new }
        for args in [named, scoped] {
            try check("recent", args, [second, first], accepted: true)
            try check("recent", args, [other, first], accepted: false)
            try check("recent", args, [incoming], accepted: false)
            try check(
                "recent", args.merging(["direction": "received"]) { _, new in new }, [second], accepted: false)
            try check("recent", args.merging(["limit": 1]) { _, new in new }, [second, first], accepted: false)
        }
        try check("recent", scoped, [other], accepted: false)
        let options: [Object] = [
            ["id": 5, "name": "Zoë Kim", "peer": "…1234"], ["id": 9, "name": "Zoë Jones", "peer": "[email]"],
        ]
        let ambiguous: Object = ["resolution": "ambiguous", "candidates": options]
        try check("recent", named, [], ambiguous, accepted: true)
        try check("recent", named, [], ["resolution": "not_found", "candidates": []], accepted: true)
        try check(
            "recent", named, [], ["resolution": "incomplete", "candidates": [], "truncated": true], accepted: true)
        try check("recent", named, [first], ambiguous, accepted: false)
        try check("recent", scoped, [], ambiguous, accepted: false)
        try check("recent", [:], [], ambiguous, accepted: false)
        for patch: Object in [
            ["resolution": "not_found"], ["resolution": "unknown"], ["truncated": true], ["truncated": 0],
            ["candidates": []], ["candidates": [options[0]]], ["candidates": [options[0], options[0]]],
            ["other": "omit"], ["resolution": "incomplete", "candidates": []],
        ] {
            try check("recent", named, [], ambiguous.merging(patch) { _, new in new }, accepted: false)
        }
        for patch: Object in [
            ["id": false], ["id": 0], ["id": 9_007_199_254_740_992], ["name": "zoe@example.invalid"],
            ["name": " "], ["peer": "+12025550123"], ["text": "never expose"],
        ] {
            let invalid = options[0].merging(patch) { _, new in new }
            try check(
                "recent", named, [], ["resolution": "ambiguous", "candidates": [invalid, options[1]]],
                accepted: false)
        }
        let many = (1...11).map { i in options[0].merging(["id": i]) { _, new in new } }
        try check("recent", named, [], ["resolution": "ambiguous", "candidates": many], accepted: false)
        print("PASS one contact or chat ID, mixed default, thread isolation and ambiguity without content")
    }

    static func main() throws {
        let base = try relayOrigin("https://relay.example.invalid")
        precondition(base.appendingPathComponent("bridge").appendingPathComponent("poll").path == "/bridge/poll")
        for invalid in [
            "http://example.invalid", "https://example.invalid/", "https://user@example.invalid",
            "https://@example.invalid", "https://example.invalid/path", "https://example.invalid#",
            "https://example.invalid?test", "https://example.invalid:0", "https://example.invalid:",
            "https://example.invalid:65536", "https://.example.invalid", "https://ex%20ample.invalid",
        ] {
            precondition((try? relayOrigin(invalid)) == nil)
        }
        let fixture: Object = [
            "owner": "fixture", "device": UUID().uuidString.lowercased(),
            "token": String(repeating: "x", count: 32),
            "key": Data(repeating: 4, count: 32).base64EncodedString(),
        ]
        let device = try Enrollment(JSONSerialization.data(withJSONObject: fixture))
        let now: Int64 = 1_700_000_000_000
        for patch: Object in [
            ["token": ""], ["device": "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"], ["device": "bad"], ["owner": false],
            ["owner": "a,b"], ["owner": "a b"], ["extra": true],
            ["key": Data(repeating: 4, count: 31).base64EncodedString()],
        ] {
            let invalid = try JSONSerialization.data(withJSONObject: fixture.merging(patch) { _, new in new })
            precondition((try? Enrollment(invalid)) == nil)
        }
        let poll = try device.poll(challenge: "fixture", now: now)
        precondition((try? device.open("job", poll)) == nil)
        for (op, args): (String, Object) in [
            ("draft", ["recipient": "+12025550100", "text": "Hello"]),
            (
                "submit_draft",
                ["draft_id": UUID().uuidString.lowercased(), "recipients": ["+12025550100"], "text": "Hello"]
            ),
        ] {
            let job = try device.seal(
                "job",
                [
                    "ticket": UUID().uuidString.lowercased(), "deadline": now + 9000,
                    "op": op, "args": args,
                ])
            let packet = try device.seal(
                "assignment", ["challenge": "fixture", "packet": String(decoding: job, as: UTF8.self)])
            let answer = try device.answer(
                packet, challenge: "fixture", now: { now }, read: { _, _ in fatalError() })
            let result = try device.open("result", answer)
            precondition(result["error"] as? String == "scope_disabled")
        }
        print("PASS strict enrollment, packet type and read-only mode")
        try testPages(device, now)
    }
}
