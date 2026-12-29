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
                precondition(local == (op == "await_reply" ? op : "inbox_" + op))
                var expected = args
                if op == "recent" || op == "conversations" {
                    let scoped = args["contact"] != nil || args["chat_id"] != nil || args["sms_address"] != nil
                    let latest = op == "recent" && !scoped
                    expected["direction"] = args["direction"] ?? (latest ? "received" : "both")
                    expected["limit"] = args["limit"] ?? (latest ? 1 : 5)
                }
                precondition(NSDictionary(dictionary: expected).isEqual(to: query))
                let field = op == "conversations" || op == "list" ? "chats" : "messages"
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

        // No DraftBook or outbound entitlement is provided for these reads.
        let sms: Object = ["service": "sms"]
        let address: Object = ["service": "sms", "sms_address": "01234"]
        let receivedSMS = first.merging(sms) { _, value in value }
        let sentSMS = second.merging(sms) { _, value in value }
        let sentStatus = sentSMS.merging(["send_status": "sent"]) { _, value in value }
        let smsPreview = sent.merging(["service": "sms", "send_status": "delivered"]) { _, value in value }
        for valid in ["0000", "00001", "555555", "+1234567", "+123456789012345"] {
            precondition(Enrollment.validInbox("recent", ["service": "sms", "sms_address": valid]))
        }
        for bad: Any in [1234, NSNull(), "123", "1234567", "1234\n", "１２３４", "+01234567", "+123456",
                         "+1234567890123456", "+1 202 555 0100", "jo@example.test", "…1234"] {
            precondition(!Enrollment.validInbox("recent", ["service": "sms", "sms_address": bad]))
        }
        for bad: Object in [
            ["sms_address": "01234"], ["sms_address": "01234", "service": "imessage"],
            ["sms_address": "01234", "service": "sms", "contact": "Zoë"],
            ["sms_address": "01234", "service": "sms", "chat_id": 5],
        ] {
            precondition(!Enrollment.validInbox("recent", bad))
        }
        precondition(!Enrollment.validInbox("status", sms))
        for op in ["recent", "history", "search", "unread", "conversations", "list"] {
            var fields: Object = [:]
            if op == "history" { fields["chat_id"] = 5 }
            if op == "search" { fields["query"] = "Fixture" }
            for bad: Any in [true, 1, NSNull(), "", "SMS", "sms ", "rcs", "both"] {
                fields["service"] = bad
                precondition(!Enrollment.validInbox(op, fields))
            }
            fields["service"] = "sms"
            if op != "recent" {
                var unsupported = fields
                unsupported["sms_address"] = "01234"
                precondition(!Enrollment.validInbox(op, unsupported))
            }
            let chat: Object = ["id": 5, "last_message_at": stamp, "unread": true]
            let smsRow = op == "list" ? chat : op == "conversations" ? thread(5, smsPreview) : receivedSMS
            let ordinary = op == "list" ? chat : op == "conversations" ? a : first
            try check(op, fields, [smsRow], accepted: true)
            if op != "list" {
                try check(op, fields, [ordinary], accepted: false)
            } else {
                try check(op, fields, [chat.merging(sms) { _, v in v }], accepted: false)
            }
            if op == "history" || op == "search" {
                try check(op, fields, [sentStatus], accepted: true)
            }
            fields["service"] = "imessage"
            try check(op, fields, [ordinary], accepted: true)
            if op != "list" { try check(op, fields, [smsRow], accepted: false) }
        }
        try check("recent", address, [sentStatus, receivedSMS], accepted: true)
        try check("recent", ["service": "sms", "contact": "Zoë"], [sentSMS, receivedSMS], accepted: true)
        try check("recent", address, [], ambiguous, accepted: true)
        try check("recent", address, [other.merging(sms) { _, v in v }, receivedSMS], accepted: false)
        try check("recent", address, [incoming.merging(sms) { _, v in v }], accepted: false)
        try check("recent", sms, [sentStatus], accepted: false)
        try check("recent", [:], [receivedSMS], accepted: false)
        try check("recent", address, [receivedSMS.merging(["service": "imessage"]) { _, v in v }], accepted: false)
        for status in ["unknown", "sent", "delivered"] {
            let update: Object = ["send_status": status]
            try check("recent", address, [sentSMS.merging(update) { _, v in v }], accepted: true)
            try check("recent", address, [receivedSMS.merging(update) { _, v in v }], accepted: false)
            try check("recent", scoped, [second.merging(update) { _, v in v }], accepted: false)
        }
        for status: Any in [true, NSNull(), "read", "pending", "Sent", ""] {
            let update: Object = ["send_status": status]
            try check("recent", address, [sentSMS.merging(update) { _, v in v }], accepted: false)
            try check("conversations", sms, [thread(5, smsPreview.merging(update) { _, v in v })], accepted: false)
        }
        print("PASS service-specific reads, SMS addresses, previews and outgoing-only status")

        for (reason, placeholder) in [
            ("sensitive_redaction", "[sensitive message hidden]"),
            ("unsupported_content", "[no displayable text]"),
            ("parse_error", "[no displayable text]"),
        ] {
            let fields: Object = ["text": placeholder, "text_status": reason]
            let hidden = incoming.merging(fields) { _, value in value }
            try check("recent", [:], [hidden], accepted: true)
            try check("conversations", [:], [thread(5, hidden)], accepted: true)
            try check("recent", address, [receivedSMS.merging(fields) { _, value in value }], accepted: true)
            for other in ["[sensitive message hidden]", "[no displayable text]", "Plaintext"] where other != placeholder {
                try check("recent", [:], [hidden.merging(["text": other]) { _, v in v }], accepted: false)
            }
        }
        for bad: Any in [true, 0, NSNull(), "redacted", "private error"] {
            let invalid = incoming.merging(["text": "[no displayable text]", "text_status": bad]) { _, v in v }
            try check("recent", [:], [invalid], accepted: false)
        }

        let watch: Object = ["after_id": 10, "service": "sms", "wait_ms": 0]
        let anchor: Object = ["anchor_id": 10]
        let burst = (11...30).map { id in receivedSMS.merging(["id": id]) { _, value in value } }
        try check("await_reply", watch, [], anchor, accepted: true)
        try check("await_reply", watch, burst, anchor, accepted: true)
        try check("await_reply", watch, burst, ["anchor_id": 10, "truncated": true], accepted: true)
        try check("await_reply", watch, [], ["anchor_id": 10, "truncated": true], accepted: false)
        try check("await_reply", watch, burst, ["anchor_id": 9], accepted: false)
        try check("await_reply", watch, burst + [receivedSMS.merging(["id": 31]) { _, v in v }], anchor, accepted: false)
        try check("await_reply", watch, [burst[0], burst[0]], anchor, accepted: false)
        try check("await_reply", watch.merging(["chat_id": 6]) { _, v in v }, burst, anchor, accepted: false)
        let later = burst[0].merging(["sent_at": "2026-01-10T02:03:05-08:00"]) { _, v in v }
        try check("await_reply", watch, [burst[1], later], anchor, accepted: false)
        try check("await_reply", watch, [later, burst[1]], anchor, accepted: true)
        try check("await_reply", watch, [burst[1], burst[0]], anchor, accepted: false)
        let pin: Object = ["chat_id": 5, "service": "sms", "wait_ms": 0, "from_now": true]
        try check("await_reply", pin, [], anchor, accepted: true)
        try check("await_reply", pin, [burst[0]], anchor, accepted: false)
        try check("await_reply", pin, [], ["anchor_id": 10, "truncated": true], accepted: false)
        for bad: Object in [
            ["after_id": 10], ["from_now": false], ["from_now": 1], ["from_now": "true"],
            ["from_now": NSNull()], ["chat_id": 0], ["extra": true], ["wait_ms": 1],
        ] {
            precondition(!Enrollment.validInbox("await_reply", pin.merging(bad) { _, new in new }))
        }
        precondition(!Enrollment.validInbox("await_reply", pin.filter { $0.key != "chat_id" }))
        for patch: Object in [
            ["id": 10], ["id": 9], ["from_me": true], ["chat_id": 6], ["service": "imessage"],
            ["text_status": "parse_error"], ["sender": "unmasked"],
        ] {
            let bad = burst[1].merging(patch) { _, v in v }
            try check("await_reply", watch, [burst[0], bad], anchor, accepted: false)
        }
        var missingChat = burst[1]
        missingChat.removeValue(forKey: "chat_id")
        try check("await_reply", watch, [burst[0], missingChat], anchor, accepted: false)
        let unreadable = burst[0].merging(["text_status": "parse_error", "text": "[no displayable text]"]) { _, v in v }
        try check("await_reply", watch, [unreadable, burst[1]], anchor, accepted: true)
        print("PASS reply page scope, ordering, size and text status placeholders")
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
