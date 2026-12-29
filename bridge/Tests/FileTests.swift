// Synthetic files only, never invoke Messages or access the enrolled store.
import CryptoKit
import Foundation

@main struct FileTests {
    static func main() throws {
        let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let root = home.appendingPathComponent("Library/Messages/Attachments")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: home) }
        let peer = "+12025550123"
        var account = "fixture"
        var now: Int64 = 1_800_000_000_000
        var calls = 0
        var expected = Data("File message".utf8)
        var verified = true
        var ready = true
        let book = DraftBook(clock: { now }, lookup: { target in
            DraftBook.Route(participants: [peer], guid: "", account: account,
                            savedName: target["contact"] == nil ? nil : "Gary Miller")
        }, lookupSMS: { _ in
            DraftBook.Route(participants: [peer], guid: "", account: account, sms: .init(address: peer))
        }, fileHome: home, fileRead: { args in
            precondition(args["address"] as? String == peer)
            if args.count == 2 {
                guard ready else { throw BridgeError.unavailable }
                return ["store": String(repeating: "0", count: 64), "since_ms": now, "watermark": 5]
            }
            precondition(args["size"] as? Int == expected.count && args["stage_id"] is String)
            return verified ? ["status": "sent", "message_id": 6, "attachment_id": 12, "copied": true]
                : ["status": "unverified"]
        }, fileAttempt: { route, url, _ in
            calls += 1
            let received = try Data(contentsOf: url)
            precondition(received == expected && route.participants == [peer])
            return true
        }, attempt: { _, _, _ in fatalError("Never send text") })
        func call(_ op: String, _ args: Object) -> Object { book.execute(op, args, deadline: now + 10000) }
        func file(_ name: String, _ service: String = "imessage") -> Object {
            let digest = SHA256.hash(data: expected).map { String(format: "%02x", $0) }.joined()
            return ["recipient": peer, "file_name": name, "service": service,
                    "size": expected.count, "sha256": digest, "offset": 0,
                    "data_base64": expected.prefix(FileContract.chunk).base64EncodedString(),
                    "upload_id": UUID().uuidString.lowercased()]
        }
        func review(_ args: Object) -> Object {
            var result = call("file_draft", args)
            precondition(result.removeValue(forKey: "expires_at") != nil)
            return result
        }
        let draft = file("note.txt")
        var named = draft
        named.removeValue(forKey: "recipient")
        named["contact"] = "Gar"
        var prepared = review(named)
        precondition(prepared.removeValue(forKey: "confirmation_name") as? String == "Gary Miller")
        precondition(Enrollment.validInbox("submit_file", prepared))
        for name in [".hidden.txt", "../x.txt", "a/b.txt", "x\\y.txt", "a:b.txt",
                     "note\u{202e}.txt", "x.exe", "x.txt\n"] {
            precondition(!FileContract.valid("file_draft", file(name)))
        }
        precondition(!FileContract.valid("file_draft", file("x.txt", "sms")))
        precondition(call("file_draft", file("x.png"))["error"] as? String == "unsupported_attachment")
        for (field, value) in [("file_name","new.txt"), ("sha256",String(repeating:"a",count:64))] {
            let approved = review(draft)
            var changed = approved
            changed[field] = value
            precondition(call("submit_file", changed)["status"] as? String == "blocked")
            precondition(call("submit_file", approved)["error"] as? String == "draft_unavailable")
        }
        let expired = review(draft)
        now += 180001
        precondition(call("submit_file", expired)["error"] as? String == "draft_unavailable")
        let moved = review(draft)
        account = "other"
        precondition(call("submit_file", moved)["status"] as? String == "blocked")
        ready = false
        precondition(call("submit_file", review(draft))["status"] as? String == "blocked")
        ready = true
        let replaced = review(draft)
        _ = call("draft", ["recipient": peer, "text": "New draft"])
        precondition(call("submit_file", replaced)["error"] as? String == "draft_unavailable")
        precondition(calls == 0)
        let approved = review(draft)
        let sent = call("submit_file", approved)
        precondition(sent["message_id"] as? Int == 6 && sent["attachment_id"] as? Int == 12)
        precondition(call("submit_file", approved)["error"] as? String == "draft_unavailable" && calls == 1)
        let empty = try FileManager.default.contentsOfDirectory(atPath: root.path)
        precondition(empty.isEmpty)

        let config: Object = ["owner": "fixture", "device": UUID().uuidString.lowercased(),
            "token": String(repeating: "x", count: 32), "key": Data(repeating: 3, count: 32).base64EncodedString()]
        let device = try Enrollment(JSONSerialization.data(withJSONObject: config))
        func exchange(_ op: String, _ args: Object) throws -> Object {
            let nonce = UUID().uuidString.lowercased()
            let job = try device.seal("job", ["op": op, "args": args, "deadline": now + 9000,
                "ticket": UUID().uuidString.lowercased()])
            let envelope = try device.seal("assignment", ["challenge": nonce, "packet": String(decoding: job, as: UTF8.self)])
            let packet = try device.answer(envelope, challenge: nonce, now: { now }, drafts: book) { op, _ in
                if op == "await_reply" {
                    precondition(args["wait_ms"] as? Int == 5500)
                    let reply: Object = ["id": 7, "chat_id": 3, "from_me": false, "text": "Received",
                                         "sent_at": "2026-02-04T11:22:33-08:00"]
                    return ["messages": [reply], "anchor_id": 6, "truncated": false]
                }
                precondition(op == "attachment_chunk")
                return ["name": "pic.png", "mime_type": "image/png", "size": expected.count, "offset": 0,
                        "data_base64": expected.prefix(FileContract.chunk).base64EncodedString()]
            }
            return try device.open("result", packet)["data"] as! Object
        }
        expected = Data([137,80,78,71,13,10,26,10]) + Data(repeating: 255, count: FileContract.chunk)
        let first = file("pic.png", "sms")
        var last = first
        last["offset"] = FileContract.chunk
        last["data_base64"] = expected.suffix(8).base64EncodedString()
        precondition(call("file_draft", last)["error"] as? String == "invalid_arguments")
        _ = call("file_draft", first)
        var mixed = last
        mixed["recipient"] = "+12025550124"
        precondition(call("file_draft", mixed)["error"] as? String == "invalid_arguments")
        let partial = try exchange("file_draft", first)
        precondition(partial["next_offset"] as? Int == FileContract.chunk)
        var sms = try exchange("file_draft", last)
        sms.removeValue(forKey: "expires_at")
        verified = false
        let result = try exchange("submit_file", sms)
        precondition(result["status"] as? String == "unverified" && calls == 2)
        precondition(call("submit_file", sms)["error"] as? String == "draft_unavailable" && calls == 2)
        let read = try exchange("attachment_chunk", ["service":"sms","message_id":1,"attachment_id":2,"offset":0])
        precondition(read["data_base64"] as? String == first["data_base64"] as? String)
        precondition(!FileContract.validMetadata(["attachments":[["id":1,"size":2,"name":"../secret","mime_type":"text/plain"]]]))
        let wait: Object = ["service": "imessage", "after_id": 6, "chat_id": 3, "wait_ms": 5500]
        let response = try exchange("await_reply", wait)
        precondition(response["anchor_id"] as? Int == 6)
        precondition(!Enrollment.validInbox("await_reply", ["service": "sms", "wait_ms": 0]))
        precondition(!Enrollment.validInbox("await_reply", wait.merging(["wait_ms":5501]) { _, new in new }))
        precondition(!Enrollment.validInbox("await_reply", wait.merging(["webhook":"no"]) { _, new in new }))
        print("PASS authenticated wait for incoming message in one chat")
        print("PASS bound file approval, expiry, exact bytes, no retry and encrypted multi-part carrier transfer")
    }
}
