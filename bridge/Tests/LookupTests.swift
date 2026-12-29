// Foundation only. Do not link the Contacts service or read a real address book.
import Foundation

private func search(_ text: String, limit: Int = 10) throws -> Results {
    let query = try Query(text, limit: limit)
    var result = Results()
    // Simulate an overinclusive provider, including a duplicate and an inexact phone.
    for (name, handle) in [
        ("Jo Diaz", "+1 (202) 555-0100"),
        ("Jo Diaz", "+12025550100"),
        ("Jo Diaz", "jo+home@example.test"),
        ("Jo Diaz", "+1 202 555 0101"),
        ("Jo Diaz", "other@example.test"),
        ("Sam Lee", "+12025550102"),
        ("Sam Lee", "+12025550103"),
        ("Zoë Smith", "zoe@example.test"),
        ("Zoë Smith", "zoe2@example.test"),
        ("Billy Lee", "202-555-0100"),
        ("Billy Lee", "+1-202-555-0100 x44"),
        ("Billy Lee", "+1-202-555-0100;44"),
        ("Billy Lee", "malformed..name@example.test"),
        ("Billy Lee", "+12025550100,123"),
        ("Bad\u{202e}Name", "eve@example.test"),
    ] {
        result.add(query, name: name, rawHandle: handle, card: 0)
    }
    return result
}

@main private struct Tests {
    static func main() throws {
        try smsContacts()
        let names = try search("Jo Di")
        let label = String(repeating: "a", count: 60)
        let longEmail = try Query("user@\(label).\(label).example.test")
        assert(longEmail.kind == .email)
        assert((try? Query(String(repeating: "a", count: 129))) == nil)
        assert(!Query.usableAddress("202-555-0123") && Query.usableAddress("+1 202-555-0123"))
        assert(!Query.usableAddress("no@domain") && Query.usableAddress("jo@example.invalid"))
        assert(names.matches.count == 4 && !names.truncated)
        assert(names.matches[0] == Match(name: "Jo Diaz", handle: "+12025550100", card: 0))
        let limited = try search("jo", limit: 1)
        assert(limited.matches.count == 1 && limited.truncated)
        let ambiguous = try search("Sam Lee")
        assert(ambiguous.matches.map(\.handle) == ["+12025550102", "+12025550103"])
        let folded = try search("zoe smi", limit: 2)
        assert(folded.matches.count == 2 && !folded.truncated)
        let mail = try search("JO+HOME@example.test")
        assert(mail.matches.map(\.handle) == ["jo+home@example.test"])
        let phone = try search("+1 202 555 0100", limit: 1)
        assert(phone.matches.map(\.handle) == ["+12025550100"] && !phone.truncated)
        let invalid = try search("Billy")
        assert(invalid.matches.isEmpty)
        let hidden = try search("eve@example.test")
        assert(hidden.matches.isEmpty)
        for bad in [
            "", "*", "?", "J", "J J", ".", " ", "Jo*", "2025550100", "+0123456789",
            "a@", "@example.test", "A\nB", "A\u{2067}B", String(repeating: "A", count: 129),
        ] {
            assert((try? search(bad)) == nil)
        }
        assert((try? search("Jo", limit: 0)) == nil)
        assert((try? search("Jo", limit: 11)) == nil)
        let batch = try JSONSerialization.data(withJSONObject: [
            "handles": ["+12025550100", "2025550100", "+12025550103"], "match": "Zoë",
        ])
        let page = try NamePage.resolve(batch) { query in try search(query.text) }
        assert(page.names["+12025550100"] == "Jo Diaz")
        assert(page.names["2025550100"] == nil)
        assert(page.names["+12025550103"] == "Sam Lee")
        assert(page.matched.count == 2 && page.names["zoe@example.test"] == "Zoë Smith")
        let ambiguousBatch = try NamePage.resolve(batch) { query in
            var rows = Results()
            for name in ["First", "Second"] { rows.add(query, name: name, rawHandle: "+12025550100", card: 0) }
            return rows
        }
        assert(ambiguousBatch.names.isEmpty)
        let duplicateCard = try NamePage.resolve(batch) { query in
            var rows = Results()
            for index in 1...2 {
                rows.add(query, name: "Jo Diaz", rawHandle: "+12025550100", card: index)
            }
            return rows
        }
        assert(duplicateCard.names.isEmpty)
        let contactInput = try JSONSerialization.data(withJSONObject: ["handles": [String](), "match": "Jo"])
        let matched = try NamePage.resolve(contactInput, strictContact: true) { try search($0.text) }
        assert(matched.matched.count == 4 && matched.names.count == 4)
        // Never use the surviving subset of an incomplete list to choose a chat.
        let clipped = try? NamePage.resolve(contactInput, strictContact: true) { try search($0.text, limit: 1) }
        assert(clipped == nil)
        let missing = try? NamePage.resolve(contactInput, strictContact: true) { q in
            if q.kind == .name { return try search(q.text) }
            return Results()
        }
        assert(missing == nil)
        let duplicate = try? NamePage.resolve(contactInput, strictContact: true) { q in
            var rows = try search(q.text)
            if q.kind == .phone { rows.add(q, name: "Shared Phone", rawHandle: q.text, card: 0) }
            return rows
        }
        assert(duplicate == nil)
        let changed = try? NamePage.resolve(contactInput, strictContact: true) { q in
            if q.kind == .name { return try search(q.text) }
            var rows = Results()
            rows.add(q, name: "Changed", rawHandle: q.text, card: 0)
            return rows
        }
        assert(changed == nil)
        assert((try? NamePage.resolve(batch, strictContact: true) { try search($0.text) }) == nil)
        // Conversation matching uses a complete bounded set of exact addresses
        // without needing to reverse-resolve unrelated email addresses.
        var queries = 0
        let candidates = try NamePage.resolve(contactInput, threadCandidates: true) { q in
            queries += 1
            assert(q.kind == .name)
            var rows = try search(q.text)
            rows.add(q, name: "Jo Diaz", rawHandle: "2025550100", card: 0)
            rows.add(q, name: "Jo Diaz", rawHandle: "+12025550100", card: 0)
            rows.add(q, name: "Jo Diaz", rawHandle: "OTHER@example.test", card: 0)
            return rows
        }
        assert(queries == 1 && candidates.matched == matched.matched && candidates.names == matched.names)
        let shared = try? NamePage.resolve(contactInput, threadCandidates: true) { q in
            var rows = try search(q.text)
            rows.add(q, name: "Jo Lee", rawHandle: "OTHER@example.test", card: 0)
            return rows
        }
        assert(shared == nil)
        let clippedCandidates = try? NamePage.resolve(contactInput, threadCandidates: true) {
            try search($0.text, limit: 1)
        }
        assert(clippedCandidates == nil)
        for invalidName in ["Jo 123", "Jo@home"] {
            let bad = try? NamePage.resolve(contactInput, threadCandidates: true) { q in
                var rows = Results()
                rows.add(q, name: invalidName, rawHandle: "+12025550100", card: 0)
                return rows
            }
            assert(bad == nil)
        }
        for bad in [
            batch, Data(#"{"handles":[]}"#.utf8),
            Data(#"{"handles":[],"match":"+12025550100"}"#.utf8),
            Data(#"{"handles":[],"match":"jo@example.test"}"#.utf8),
        ] {
            assert((try? NamePage.resolve(bad, threadCandidates: true) { _ in fatalError() }) == nil)
        }
        let uuid = UUID().uuidString
        assert(matchesHardware(hardware: uuid, enrolled: uuid.lowercased() + "\n"))
        assert(!matchesHardware(hardware: UUID().uuidString, enrolled: uuid))
        assert(!matchesHardware(hardware: nil, enrolled: nil))
        assert(!matchesHardware(hardware: "garbage", enrolled: "garbage"))
        assert(matchesUser(effectiveUID: 501, enrolled: "501\n"))
        assert(!matchesUser(effectiveUID: 0, enrolled: "0"))
        assert(!matchesUser(effectiveUID: 502, enrolled: "501"))
        assert(!matchesUser(effectiveUID: 501, enrolled: "-1"))
        assert(!matchesUser(effectiveUID: 501, enrolled: ""))
        print("Synthetic contact filters and host identity tests passed")
    }

    private static func smsContacts() throws {
        let phone = "+12025550100"
        let card = SMSContact(identifier: "card", name: "Zoë Lee", numbers: ["+1 (202) 555-0100", phone])
        let other = SMSContact(identifier: "other", name: card.name, numbers: [phone])
        func resolve(_ cards: [SMSContact], _ reverse: [SMSContact], query: String = "Zoe") throws -> String {
            try SMSContact.resolve(query) { search in
                switch search {
                case .name(let name):
                    precondition(name == query)
                    return cards
                case .number(let exact):
                    precondition(exact == phone)
                    return reverse
                }
            }.number
        }
        let single = try resolve([card], [card])
        precondition(single == phone)
        precondition((try? resolve([card], [card], query: "Zo")) == phone)
        precondition((try? resolve([card], [card], query: "oë")) == nil)
        precondition((try? resolve([card, other], [card], query: "Zo")) == nil)
        precondition((try? resolve([], [card])) == nil)
        precondition((try? resolve([card, other], [card])) == nil)
        precondition((try? resolve([card], [card, other])) == nil)
        precondition((try? resolve([card], [other])) == nil)
        precondition((try? resolve([card], [])) == nil)
        // A local-format number or extension cannot disappear and silently
        // make an incomplete card look like a single safe destination.
        for numbers in [[], [phone, "202-555-0101"], [phone, "+12025550101"], [phone, phone + " x4"]] {
            let changed = SMSContact(identifier: card.identifier, name: card.name, numbers: numbers)
            precondition((try? resolve([changed], [card])) == nil)
            precondition((try? resolve([card], [changed])) == nil)
        }
    }
}
