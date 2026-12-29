// Pure in-memory tests. The only dispatch closure records synthetic values.
import Foundation

private typealias Route = DraftBook.Route
private let phone = "+12025550123"
private let peer = "fixture@example.invalid"
private let body = "Café 🧑‍💻\nFixture"
private let direct = Route(participants: [phone], guid: "", account: "fixture")
private let group = Route(participants: [phone, peer], guid: "iMessage;+;chat123", account: "fixture")

private final class Fixture {
    var time: Int64 = 1_800_000_000_000
    var current = direct
    var lookups = 0
    var attempts = 0
    var lookupFailure: DraftBook.Failure?
    var lookupDelay: Int64 = 0
    var outcome: Bool? = true

    func start() -> DraftBook {
        DraftBook(
            clock: { self.time },
            lookup: { target in
                precondition(target.count == 1 && target["text"] == nil)
                self.lookups += 1
                self.time += self.lookupDelay
                if let failure = self.lookupFailure { throw failure }
                return self.current
            },
            attempt: { route, text, deadline in
                self.attempts += 1
                precondition(route == self.current && text.utf8.elementsEqual(body.utf8))
                precondition(self.time < deadline && deadline <= self.time + 10_000)
                guard let result = self.outcome else { throw DraftBook.Failure.unavailable }
                return result
            })
    }

    func prepare(_ book: DraftBook, _ selector: Object = ["recipient": phone]) -> Object {
        var args = selector
        args["text"] = body
        var reply = book.execute("draft", args, deadline: time + 10_000)
        if selector["contact"] != nil {
            precondition(reply.removeValue(forKey: "confirmation_name") as? String == current.savedName)
            precondition(current.savedName != nil)
        }
        precondition(Set(reply.keys) == ["draft_id", "recipients", "text", "expires_at"])
        guard let id = reply["draft_id"] as? String,
            UUID(uuidString: id)?.uuidString.lowercased() == id,
            reply["expires_at"] as? Int64 == time + 180_000,
            let text = reply["text"] as? String, text.utf8.elementsEqual(body.utf8),
            let recipients = reply["recipients"] as? [String], recipients == current.participants
        else { preconditionFailure("invalid draft projection") }
        return ["draft_id": id, "recipients": recipients, "text": text]
    }

    func submit(_ book: DraftBook, _ args: Object) -> Object {
        book.execute("submit_draft", args, deadline: time + 10_000)
    }
}

private func rejected(_ reply: Object) -> Bool {
    reply["error"] is String || reply["status"] as? String == "blocked"
}

@main struct DraftTests {
    static func malformed() {
        let f = Fixture()
        let book = f.start()
        let invalid: [Object] = [
            [:], ["text": body], ["recipient": phone], ["chat_id": true, "text": body],
            ["chat_id": 0, "text": body], ["chat_id": 1.5, "text": body],
            ["contact": "Alex", "recipient": phone, "text": body],
            ["chat_id": 7, "contact": "Alex", "text": body],
            ["recipient": phone, "text": body, "approved": true],
            ["recipient": "…0123", "text": body], ["recipient": "abc@-bad.invalid", "text": body],
            ["contact": "Alex", "text": " \n"], ["contact": "Alex", "text": false],
            ["contact": "Alex", "text": "\u{200d}\u{fe0f}"],
            ["contact": "Alex", "text": "invisible\u{202e}override"],
            ["contact": "Alex", "text": String(repeating: "a", count: 1501)],
        ]
        for args in invalid {
            precondition(rejected(book.execute("draft", args, deadline: f.time + 10_000)))
        }
        precondition(f.lookups == 0 && f.attempts == 0)
        f.lookupFailure = .ambiguous
        precondition(rejected(book.execute("draft", ["contact": "Alex", "text": body], deadline: f.time + 10_000)))
        f.lookupFailure = nil
        f.current = Route(participants: [peer], guid: "", account: "fixture")
        precondition(
            rejected(book.execute("draft", ["recipient": phone, "text": body], deadline: f.time + 10_000)))
        precondition(f.attempts == 0)
    }

    static func alteredReview() {
        let changed: [Object] = [
            ["text": "Cafe\u{301} 🧑‍💻\nFixture"],  // Swift String equality would accept this.
            ["text": body + " "], ["text": NSNull()], ["draft_id": UUID().uuidString.lowercased()],
            ["approved": true], ["recipients": [peer, phone]], ["recipients": [phone]],
            ["recipients": [phone, peer, peer]], ["recipients": [phone, peer.uppercased()]],
            ["recipients": phone], ["recipients": [phone, NSNull()]],
        ]
        for patch in changed {
            let f = Fixture()
            let book = f.start()
            f.current = group
            let args = f.prepare(book, ["chat_id": 7]).merging(patch) { _, new in new }
            precondition(rejected(f.submit(book, args)) && f.attempts == 0)
        }
    }

    static func expiration() {
        let f = Fixture()
        let book = f.start()
        let args = f.prepare(book)
        precondition(rejected(f.submit(f.start(), args)))
        f.time += 180_000
        precondition(rejected(f.submit(book, args)) && f.attempts == 0)

        let pending = f.prepare(book)
        f.time += 179_000
        f.lookupDelay = 1_100
        precondition(rejected(f.submit(book, pending)) && f.attempts == 0)
    }

    static func superseded() {
        let f = Fixture()
        let book = f.start()
        let first = f.prepare(book)
        let second = f.prepare(book)
        precondition(rejected(f.submit(book, first)))
        f.lookupFailure = .missing
        precondition(rejected(book.execute("draft", ["contact": "Alex", "text": body], deadline: f.time + 10_000)))
        f.lookupFailure = nil
        precondition(rejected(f.submit(book, second)) && f.attempts == 0)

        let current = f.prepare(book)
        var edited = current
        edited["text"] = "Changed"
        precondition(rejected(f.submit(book, edited)))
        precondition(rejected(f.submit(book, current)) && f.attempts == 0)
    }

    static func routeChanges() {
        for changed in [
            Route(participants: [phone, "other@example.invalid"], guid: group.guid, account: group.account),
            Route(participants: group.participants, guid: group.guid, account: "another"),
            Route(participants: group.participants, guid: "iMessage;+;chat456", account: group.account),
            Route(participants: group.participants, guid: "any;+;chat123", account: group.account),
        ] {
            let f = Fixture()
            let book = f.start()
            f.current = group
            let args = f.prepare(book, ["chat_id": 7])
            f.current = changed
            precondition(rejected(f.submit(book, args)) && f.lookups == 2)
            f.current = group
            precondition(rejected(f.submit(book, args)) && f.attempts == 0)
        }
        let f = Fixture()
        let book = f.start()
        f.current.savedName = "Alex Taylor"
        let args = f.prepare(book, ["contact": "Alex"])
        f.lookupFailure = .ambiguous
        precondition(rejected(f.submit(book, args)))
        f.lookupFailure = nil
        precondition(rejected(f.submit(book, args)) && f.attempts == 0)
    }

    static func boundConversations() throws {
        let named: Object = ["contact": "Alex"]
        let selected: Object = ["chat_id": 7]
        let anonymous: Object = ["participants": [phone], "guid": "", "thread_id": 7, "thread_guid": "any;-;" + phone]
        var base = anonymous
        base["confirmation_name"] = "Alex Taylor"
        var accountChecks = 0
        func resolve(_ value: Object, _ target: Object) throws -> Route {
            let snapshot = try object(JSONSerialization.data(withJSONObject: value))
            return try Route.snapshot(snapshot, for: target) { recipients, guid in
                accountChecks += 1
                precondition(recipients == [phone] && guid.isEmpty)
                return "fixture"
            }
        }
        let unified = try resolve(base, named)
        let byID = try resolve(anonymous, selected)
        precondition((try? resolve(base, selected)) == nil)
        precondition((try? resolve(anonymous, named)) == nil)
        precondition(unified.savedName == "Alex Taylor" && byID.savedName == nil)
        precondition(unified.source == byID.source && unified.source?.id == 7 && unified.source?.guid == "any;-;" + phone)
        var imessage = base
        imessage["thread_guid"] = "iMessage;-;" + phone
        let original = try resolve(imessage, named)
        var another = base
        another["thread_id"] = 8
        let replaced = try resolve(another, named)
        for (route, target) in [(unified, named), (byID, selected), (original, named)] {
            let f = Fixture()
            let book = f.start()
            f.current = route
            let args = f.prepare(book, target)
            precondition(f.submit(book, args)["status"] as? String == "submitted" && f.attempts == 1)
        }
        var renamed = unified
        var noThread = direct
        renamed.savedName = "Alex Smith"
        noThread.savedName = unified.savedName
        for (initial, next) in [
            (unified, noThread), (noThread, unified), (unified, replaced), (unified, original), (unified, renamed),
        ] {
            let f = Fixture()
            let book = f.start()
            f.current = initial
            let args = f.prepare(book, named)
            f.current = next
            precondition(rejected(f.submit(book, args)) && f.lookups == 2)
            f.current = initial
            precondition(rejected(f.submit(book, args)) && f.attempts == 0)
        }
        let choices: [Object] = [
            ["id": 7, "name": "Alex Taylor", "peer": "…0123"],
            ["id": 8, "name": "Alex Smith", "peer": "[email]"],
        ]
        let ambiguous: Object = [
            "resolution": "ambiguous", "messages": [], "candidates": choices, "truncated": false,
        ]
        let checked = accountChecks
        do {
            _ = try resolve(ambiguous, named)
            preconditionFailure("Multiple matches must not create a route")
        } catch DraftBook.Failure.choices(let result) {
            let f = Fixture()
            let book = f.start()
            f.lookupFailure = .choices(result)
            let reply = book.execute("draft", ["contact": "Alex", "text": body], deadline: f.time + 10_000)
            precondition(Set(reply.keys) == ["resolution", "candidates", "truncated"])
            precondition((reply["candidates"] as? [Object])?.count == 2 && f.attempts == 0)
        }
        var invalid = ambiguous
        invalid["messages"] = [["text": "private"]]
        do {
            _ = try resolve(invalid, named)
            preconditionFailure("Expected invalid resolution")
        } catch BridgeError.invalid {}

        for selector: Object in [["chat_id": 8], ["recipient": phone], ["contact": "Alex", "chat_id": 7]] {
            precondition((try? resolve(base, selector)) == nil)
        }
        for patch: Object in [
            ["thread_id": true], ["thread_id": 0], ["thread_id": -1], ["thread_id": 1.5],
            ["thread_id": "7"], ["thread_id": 9_007_199_254_740_992], ["thread_id": NSNull()],
            ["thread_guid": NSNull()], ["thread_guid": "any;-;" + peer],
            ["thread_guid": "SMS;-;" + phone], ["thread_guid": "any;+;chat123"],
            ["thread_guid": "imessage;-;" + phone], ["guid": "iMessage;-;" + phone],
            ["participants": [phone, peer]], ["extra": 1], ["confirmation_name": phone], ["confirmation_name": peer],
        ] {
            let bad = base.merging(patch) { _, new in new }
            precondition((try? resolve(bad, named)) == nil)
        }
        for key in ["thread_id", "thread_guid", "participants", "guid"] {
            var partial = base
            partial.removeValue(forKey: key)
            precondition((try? resolve(partial, named)) == nil)
        }
        precondition(accountChecks == checked)
        print("PASS private direct chat bindings, exact participant routing and changed thread rejection")
    }

    static func terminalOutcomes() {
        let outcomes: [(Bool?, String)] = [(true, "submitted"), (false, "blocked"), (nil, "uncertain")]
        for (outcome, status) in outcomes {
            let f = Fixture()
            let book = f.start()
            f.outcome = outcome
            let args = f.prepare(book)
            precondition(f.lookups == 1 && f.attempts == 0)
            let reply = f.submit(book, args)
            precondition(reply["status"] as? String == status && f.attempts == 1 && f.lookups == 2)
            precondition(rejected(f.submit(book, args)) && f.attempts == 1 && f.lookups == 2)
        }
        let f = Fixture()
        let book = f.start()
        f.current = group
        let args = f.prepare(book, ["chat_id": 7])
        precondition(f.submit(book, args)["status"] as? String == "submitted" && f.attempts == 1)
    }

    static func main() throws {
        malformed()
        alteredReview()
        expiration()
        superseded()
        routeChanges()
        try boundConversations()
        terminalOutcomes()
        print("PASS synthetic draft binding, expiry, revalidation and one-attempt submission")
    }
}
