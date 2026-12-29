// Compile with Relay and Drafts only. No network, agent, Keychain or data adapters.
import Foundation

@main struct Fixture {
    static func main() throws {
        let test = try object(FileHandle.standardInput.readDataToEndOfFile())
        let cfg = try JSONSerialization.data(withJSONObject: test["enrollment"]!)
        let device = try Enrollment(cfg)
        let time = test["time"] as! Int64
        let challenge = test["challenge"] as! String
        guard let packet = test["packet"] as? String else {
            FileHandle.standardOutput.write(try device.poll(challenge: challenge, now: time))
            return
        }
        var count = 0
        let draft = DraftBook(
            clock: { time },
            lookup: { target in
                precondition(target["contact"] as? String == "Zoë")
                count += 1
                return DraftBook.Route(participants: ["+12025550123"], guid: "", account: "fixture", savedName: "Zoë Kim")
            }, lookupSMS: { target in
                count += 1
                let name = target["contact"] as? String
                let address = (target["short_code"] ?? target["recipient"]) as? String ?? "+12025550123"
                precondition(name == nil || name == "Zoë")
                let sms = DraftBook.Route.SMS(
                    address: address, contact: name.map { _ in .init(identifier: "fixture", name: "Zoë Kim") })
                return DraftBook.Route(participants: [address], guid: "", account: "SMS:fixture", sms: sms)
            }, attempt: { _, _, _ in fatalError("Never run a real adapter") })
        func run(_ packet: String, _ c: String, _ t: Int64) throws -> Data {
            func read(_ op: String, _ args: Object) -> Object {
                count += 1
                if op == "inbox_recent" {
                    let limit = args["limit"] as? Int
                    let direction = args["direction"] as? String
                    var row: Object = [
                        "id": 13, "chat_id": 5, "sent_at": "2026-01-10T02:03:04-08:00", "text": "Fixture only",
                        "from_me": false, "unread": true, "sender": "…1234", "sender_name": "Zoë Kim",
                    ]
                    if args["service"] as? String == "sms" {
                        row["service"] = "sms"
                        if let address = args["sms_address"] as? String {
                            precondition(args.count == 4 && address == "01234" && direction == "both" && limit == 5)
                            let sent: Object = [
                                "id": 14, "chat_id": 5, "sent_at": "2026-01-10T02:04:05-08:00",
                                "text": "Reply only", "from_me": true, "service": "sms", "send_status": "sent",
                            ]
                            return ["messages": [sent, row], "truncated": false]
                        }
                    }
                    let fields = args.count - (args["service"] == nil ? 0 : 1)
                    if let contact = args["contact"] as? String {
                        precondition(fields == 3 && direction == "both" && limit == 5)
                        if contact == "Zoë" {
                            let candidates: [Object] = [
                                ["id": 5, "name": "Zoë Kim", "peer": "…1234"],
                                ["id": 9, "name": "Zoë Jones", "peer": "[email]"],
                            ]
                            return [
                                "messages": [], "truncated": false, "resolution": "ambiguous",
                                "candidates": candidates,
                            ]
                        }
                        precondition(contact == "Zoë Kim")
                        let sent: Object = [
                            "id": 14, "chat_id": 5, "sent_at": "2026-01-10T02:04:05-08:00",
                            "text": "Reply only", "from_me": true,
                        ]
                        return ["messages": [sent, row], "truncated": false]
                    }
                    precondition(direction == "received" && limit == 1)
                    if let chat = args["chat_id"] as? Int {
                        precondition(fields == 3 && chat == 5)
                    } else {
                        precondition(fields == 2)
                    }
                    return ["messages": [row], "truncated": true]
                }
                if op == "inbox_conversations" {
                    precondition(
                        args.count == 2 && args["limit"] as? Int == 5 && args["direction"] as? String == "both")
                    let date = "2026-01-10T02:03:04-08:00"
                    let preview: Object = [
                        "id": 13, "sent_at": date, "text": "Fixture only", "from_me": false,
                        "unread": true, "sender": "…1234", "sender_name": "Zoë Kim",
                    ]
                    let row: Object = [
                        "id": 5, "last_message_at": date, "name": "Fixture team", "is_group": true,
                        "unread": true, "preview": preview,
                    ]
                    return ["chats": [row], "truncated": false]
                }
                precondition(op == "status" && args.isEmpty)
                return [
                    "read_access": true, "contacts_access": false, "writes_enabled": false,
                    "send_policy": "chat_review", "reactions_enabled": false,
                ]
            }
            return try device.answer(Data(packet.utf8), challenge: c, now: { t }, drafts: draft, read: read)
        }
        precondition((try? run(packet, "other", time)) == nil)
        precondition((try? run(packet, challenge, time + 10001)) == nil)
        precondition((try? run(packet, challenge, time - 10001)) == nil)
        precondition((try? run(packet + "!", challenge, time)) == nil)
        precondition(count == 0)
        let result = try run(packet, challenge, time)
        precondition(count == 1)
        FileHandle.standardOutput.write(result)
    }
}
