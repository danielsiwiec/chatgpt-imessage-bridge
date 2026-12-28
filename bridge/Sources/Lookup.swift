import Foundation

// This file has no Contacts dependency. The same filters run on synthetic and Apple data.
enum LookupError: Error {
    case invalidRequest
}

struct Query {
    enum Kind { case name, phone, email }
    let kind: Kind
    let text: String
    let limit: Int

    static func usableAddress(_ raw: String) -> Bool {
        raw.utf8.count <= 254 && (phone(raw) != nil || email(raw) != nil)
    }
    func matchesName(_ value: String) -> Bool {
        let parts = words(value)
        return words(text).allSatisfy { part in parts.contains { $0.hasPrefix(part) } }
    }

    init(_ input: String, limit: Int = 10) throws {
        guard (1...10).contains(limit) else { throw LookupError.invalidRequest }
        let raw = input.trimmingCharacters(in: .whitespaces)
        guard (2...254).contains(raw.unicodeScalars.count), safe(raw) else {
            throw LookupError.invalidRequest
        }
        self.limit = limit
        if let number = phone(raw) {
            kind = .phone
            text = number
        } else if let address = email(raw) {
            kind = .email
            text = address
        } else {
            guard
                raw.unicodeScalars.count <= 128,
                raw.unicodeScalars.allSatisfy({
                    CharacterSet.letters.contains($0) || CharacterSet.nonBaseCharacters.contains($0)
                        || " .-'’".unicodeScalars.contains($0)
                }), words(raw).contains(where: { $0.count >= 2 })
            else {
                throw LookupError.invalidRequest
            }
            kind = .name
            text = raw
        }
    }
}

private func safe(_ value: String) -> Bool {
    value.unicodeScalars.allSatisfy {
        switch $0.properties.generalCategory {
        case .control, .format, .lineSeparator, .paragraphSeparator: return false
        default: return true
        }
    }
}

private func phone(_ value: String) -> String? {
    let digits = value.filter { !" ()-.\u{a0}\u{202f}".contains($0) }
    guard digits.range(of: #"\A\+[1-9][0-9]{6,14}\z"#, options: .regularExpression) != nil else {
        return nil  // Never infer a missing country code or drop an extension.
    }
    return digits
}

private func email(_ value: String) -> String? {
    let pattern = #"\A[A-Za-z0-9_+.-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}\z"#
    guard value.utf8.count <= 254, value.range(of: pattern, options: .regularExpression) != nil,
        !value.hasPrefix("."), !value.contains(".."), !value.contains(".@"),
        value.prefix(while: { $0 != "@" }).count <= 64
    else { return nil }
    return value
}

private func words(_ name: String) -> [Substring] {
    name.folding(options: [.caseInsensitive, .diacriticInsensitive], locale: Locale(identifier: "en_US_POSIX"))
        .split(whereSeparator: { !$0.isLetter })
}

struct Match: Equatable {
    let name: String
    let handle: String
    // An ordinal disambiguates duplicates across cards without exposing
    // a Contacts identifier or retaining labels.
    let card: Int
}

struct Results {
    private(set) var matches: [Match] = []
    private(set) var truncated = false

    // Contacts can return a fuzzy phone match or a whole card for one exact email.
    // Do a second, exact comparison before releasing any individual handle.
    mutating func add(_ query: Query, name: String, rawHandle: String, card: Int) {
        guard !truncated, name.unicodeScalars.count <= 128, safe(name),
            rawHandle.utf8.count <= 254, let handle = phone(rawHandle) ?? email(rawHandle)
        else { return }

        switch query.kind {
        case .name:
            guard query.matchesName(name) else { return }
        case .email, .phone:
            guard handle.lowercased() == query.text.lowercased() else { return }
        }

        let match = Match(name: name, handle: handle, card: card)
        guard !matches.contains(match) else { return }
        if matches.count == query.limit {
            truncated = true
        } else {
            matches.append(match)
        }
    }
}

func matchesHardware(hardware: String?, enrolled: String?) -> Bool {
    guard let hardware, let enrolled,
        let actual = UUID(uuidString: hardware),
        let expected = UUID(uuidString: enrolled.trimmingCharacters(in: .whitespacesAndNewlines))
    else {
        return false
    }
    return actual == expected
}

func matchesUser(effectiveUID: UInt32, enrolled: String) -> Bool {
    effectiveUID > 0 && String(effectiveUID) == enrolled.trimmingCharacters(in: .whitespacesAndNewlines)
}

// A local child resolves exact handles for a single bounded iMessage page.
// No complete Contacts cards or alternative numbers can enter message output.
struct NamePage: Encodable {
    var names: [String: String] = [:]
    var matched: [String] = []

    private static func usableName(_ name: String) -> Bool {
        !name.isEmpty && safe(name) && !name.contains("@") && name.unicodeScalars.count <= 128
            && name.unicodeScalars.filter({ $0.properties.generalCategory == .decimalNumber }).count < 3
    }

    static func resolve(
        _ data: Data, strictContact: Bool = false, threadCandidates: Bool = false,
        lookup: (Query) throws -> Results
    ) throws -> NamePage {
        guard !(strictContact && threadCandidates),
            data.count <= 12288, let input = try JSONSerialization.jsonObject(with: data) as? [String: Any],
            Set(input.keys).isSubset(of: ["handles", "match"]),
            let handles = input["handles"] as? [String], handles.count <= 20,
            input["match"] == nil || input["match"] is String
        else { throw LookupError.invalidRequest }
        var page = NamePage()
        // A name that selects message content must have a complete set of
        // matching addresses. Partial matches suffice only for metadata lists.
        var expected = [String: String]()
        if strictContact || threadCandidates {
            guard handles.isEmpty, let filter = input["match"] as? String else { throw LookupError.invalidRequest }
            let q = try Query(filter)
            guard q.kind == .name else { throw LookupError.invalidRequest }
            let choices = try lookup(q)
            guard !choices.truncated, choices.matches.count <= q.limit else { throw LookupError.invalidRequest }
            for item in choices.matches {
                let address = item.handle.lowercased()
                let name = item.name.trimmingCharacters(in: .whitespacesAndNewlines)
                guard expected[address] == nil || expected[address] == name else {
                    throw LookupError.invalidRequest
                }
                if expected[address] == nil { page.matched.append(item.handle) }
                expected[address] = name
            }
            if threadCandidates {
                // These are search keys, never a destination on their own.
                // The caller reverse-checks the one exact peer with an
                // existing direct conversation before returning a route.
                for address in page.matched {
                    guard let name = expected[address.lowercased()], usableName(name), q.matchesName(name)
                    else { throw LookupError.invalidRequest }
                    page.names[address] = name
                }
                return page
            }
        } else if let filter = input["match"] as? String, let q = try? Query(filter), let choices = try? lookup(q) {
            for item in choices.matches where !page.matched.contains(item.handle) {
                page.matched.append(item.handle)
            }
        }
        for handle in handles + page.matched {
            guard page.names[handle] == nil, let q = try? Query(handle), q.text == handle, q.kind != .name,
                let matches = try? lookup(q), !matches.truncated, matches.matches.count == 1,
                let card = matches.matches.first, card.handle.lowercased() == handle.lowercased()
            else { continue }
            let name = card.name.trimmingCharacters(in: .whitespacesAndNewlines)
            if usableName(name) {
                page.names[handle] = name
            }
        }
        if strictContact {
            guard page.names.count == expected.count,
                page.names.allSatisfy({ expected[$0.key.lowercased()] == $0.value })
            else { throw LookupError.invalidRequest }
        }
        return page
    }
}

// SMS never considers email addresses. The provider stops at the second
// matching card, enough to reject a non-unique name or shared number.
struct SMSContact {
    enum Search { case name(String), number(String) }
    enum Failure: Error { case ambiguous, missing }

    let identifier: String
    let name: String
    let numbers: [String]

    private func uniqueNumber() throws -> String {
        var resolved: String?
        for raw in numbers {
            guard raw.utf8.count <= 254, let value = phone(raw),
                resolved == nil || resolved == value
            else { throw Failure.ambiguous }
            resolved = value
        }
        guard let resolved else { throw Failure.missing }
        return resolved
    }

    static func resolve(_ input: String, lookup: (Search) throws -> [SMSContact]) throws
        -> (card: SMSContact, number: String)
    {
        let cards = try lookup(.name(input))
        guard let card = cards.first else { throw Failure.missing }
        // A prefix search may suggest a card, but only complete name
        // components can select one for sending. A first name is sufficient.
        let tokens = words(input)
        let full = words(card.name)
        guard cards.count == 1, !card.identifier.isEmpty,
            safe(card.name), !tokens.isEmpty, tokens.allSatisfy(full.contains)
        else { throw Failure.ambiguous }
        let number = try card.uniqueNumber()
        let reverse = try lookup(.number(number))
        guard reverse.count == 1, let check = reverse.first,
            check.identifier == card.identifier, check.name == card.name,
            try check.uniqueNumber() == number
        else { throw Failure.ambiguous }
        return (card, number)
    }
}
