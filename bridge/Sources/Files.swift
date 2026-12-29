import CryptoKit
import Darwin
import Foundation

// A caller supplies bytes or a ChatGPT file through the relay. No path or
// download URL is accepted by the Mac. The API never exposes a local path.
enum FileContract {
    static let chunk = 786432
    static let maxFile = 8 * 1024 * 1024
    static let maxID = 9_007_199_254_740_991
    static let fields: Set<String> = ["service", "file_name", "size", "sha256"]
    static let uploadFields = fields.union(["upload_id", "offset", "data_base64"])

    static func number(_ value: Any?, _ bounds: ClosedRange<Int>) -> Int? {
        guard let n = value as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(),
            !CFNumberIsFloatType(n), n == NSNumber(value: n.intValue), bounds.contains(n.intValue)
        else { return nil }
        return n.intValue
    }

    static func safeName(_ name: String) -> Bool {
        (1...128).contains(name.unicodeScalars.count) && !name.hasPrefix(".")
            && name == name.trimmingCharacters(in: .whitespacesAndNewlines)
            && name.range(of: #"[\\/:\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]"#, options: .regularExpression) == nil
    }

    private static func ext(_ name: String) -> String {
        (name as NSString).pathExtension.lowercased()
    }

    static func supported(_ data: Data, _ name: String) -> Bool {
        let head = [UInt8](data.prefix(16))
        func begins(_ value: String) -> Bool { head.starts(with: value.utf8) }
        switch ext(name) {
        case "jpeg", "jpg": return head.starts(with: [255, 216, 255])
        case "png": return head.starts(with: [137, 80, 78, 71, 13, 10, 26, 10])
        case "gif": return begins("GIF87a") || begins("GIF89a")
        case "webp": return begins("RIFF") && head.dropFirst(8).starts(with: "WEBP".utf8)
        case "wav": return begins("RIFF") && head.dropFirst(8).starts(with: "WAVE".utf8)
        case "mp3":
            return begins("ID3") || (head.count >= 2 && head[0] == 255 && head[1] & 224 == 224)
        case "heif", "heic", "mp4", "mov", "m4a": return head.dropFirst(4).starts(with: "ftyp".utf8)
        case "pdf": return begins("%PDF-")
        case "txt", "csv", "vcf":
            guard let s = String(data: data, encoding: .utf8),
                !s.unicodeScalars.contains(where: {
                    $0.properties.generalCategory == .control && ![9, 10, 13].contains($0.value)
                }) else { return false }
            return ext(name) != "vcf" || begins("BEGIN:VCARD")
        default: return false
        }
    }

    static func valid(_ op: String, _ a: Object) -> Bool {
        guard let service = a["service"] as? String, ["imessage", "sms"].contains(service) else { return false }
        let sms = service == "sms"
        if op == "attachment_chunk" {
            guard Set(a.keys) == ["message_id", "attachment_id", "service", "offset"],
                number(a["message_id"], 1...maxID) != nil, number(a["attachment_id"], 1...maxID) != nil,
                let offset = number(a["offset"], 0...(maxFile - 1)) else { return false }
            return offset % chunk == 0
        }
        let drafting = op == "file_draft"
        let media = ["png", "jpg", "jpeg", "gif", "mp3", "m4a", "mp4", "mov", "vcf"]
        let all = media + ["txt", "csv", "pdf", "webp", "wav", "heic", "heif"]
        guard drafting || op == "submit_file",
            let name = a["file_name"] as? String, safeName(name), name.utf8.count <= 200,
            name.utf8.elementsEqual(name.precomposedStringWithCanonicalMapping.utf8),
            (sms ? media : all).contains(ext(name)),
            let size = number(a["size"], 1...(sms ? 1024 * 1024 : maxFile)),
            let sha = a["sha256"] as? String,
            sha.range(of: #"\A[0-9a-f]{64}\z"#, options: .regularExpression) != nil,
            let id = a[drafting ? "upload_id" : "draft_id"] as? String,
            UUID(uuidString: id)?.uuidString.lowercased() == id
        else { return false }
        if drafting {
            guard uploadFields.isSubset(of: a.keys), a.count == uploadFields.count + 1,
                let offset = number(a["offset"], 0...(size - 1)), offset % chunk == 0,
                let b64 = a["data_base64"] as? String, b64.utf8.count == 4 * ((min(size - offset, chunk) + 2) / 3)
            else { return false }
            var target = a.filter { !uploadFields.contains($0.key) }
            target["text"] = "file"
            return Enrollment.validInbox(sms ? "sms_draft" : "draft", target)
        }
        guard Set(a.keys) == fields.union(["draft_id", "recipients"]),
            let peers = a["recipients"] as? [String] else { return false }
        if sms { return peers.count == 1 && DraftBook.allowedSMS(peers[0]) }
        return Enrollment.validInbox("submit_draft", ["draft_id": id, "recipients": peers, "text": "file"])
    }

    static func validDescription(_ object: Object) -> Bool {
        guard let name = object["name"] as? String, safeName(name),
            let mime = object["mime_type"] as? String, mime.utf8.count <= 100,
            mime.range(of: #"\A[a-z0-9][a-z0-9.+_-]*/[a-z0-9][a-z0-9.+_-]*\z"#, options: .regularExpression) != nil,
            number(object["size"], 0...maxID) != nil else { return false }
        return true
    }

    static func validMetadata(_ row: Object) -> Bool {
        guard let values = row["attachments"] else { return row["attachments_truncated"] == nil }
        guard let list = values as? [Object], (1...8).contains(list.count) else { return false }
        if let flag = row["attachments_truncated"] {
            guard let n = flag as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID(), n.boolValue, list.count == 8
            else { return false }
        }
        var ids = Set<Int>()
        for f in list {
            guard Set(f.keys) == ["name", "mime_type", "id", "size"], validDescription(f),
                let id = number(f["id"], 1...maxID), ids.insert(id).inserted else { return false }
        }
        return true
    }

    static func validChunk(_ f: Object, _ args: Object) -> Bool {
        guard Set(f.keys) == ["name", "mime_type", "size", "offset", "data_base64"],
            validDescription(f), let size = number(f["size"], 1...maxFile),
            let offset = number(f["offset"], 0...(size - 1)), offset == number(args["offset"], 0...maxFile),
            let b64 = f["data_base64"] as? String, let data = Data(base64Encoded: b64),
            data.count == min(chunk, size - offset), data.base64EncodedString() == b64 else { return false }
        return true
    }
}

// Create the reviewed file only after consuming its draft. Messages can
// keep the staged path as its own attachment, even after the event returns.
struct StagedAttachment {
    let url: URL
    let id: String

    init(_ data: Data, _ name: String, home: URL) throws {
        guard FileContract.safeName(name) else { throw BridgeError.invalid }
        let root = home.appendingPathComponent("Library/Messages/Attachments", isDirectory: true)
        let flags = O_RDONLY | O_NOFOLLOW | O_DIRECTORY | O_CLOEXEC
        var directory = open(home.path, flags)
        guard directory >= 0 else { throw BridgeError.unavailable }
        defer { close(directory) }
        for part in ["Library", "Messages", "Attachments"] {
            let next = openat(directory, part, flags)
            guard next >= 0 else { throw BridgeError.unavailable }
            close(directory)
            directory = next
        }
        let token = UUID().uuidString.lowercased()
        guard mkdirat(directory, token, 0o700) == 0 else { throw BridgeError.unavailable }
        var complete = false
        defer { if !complete { unlinkat(directory, token, AT_REMOVEDIR) } }
        let folder = openat(directory, token, flags)
        guard folder >= 0 else { throw BridgeError.unavailable }
        defer { close(folder) }
        let fd = openat(folder, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw BridgeError.unavailable }
        defer {
            close(fd)
            if !complete { unlinkat(folder, name, 0) }
        }
        try data.withUnsafeBytes { buf in
            guard let ptr = buf.baseAddress, buf.count > 0 else { throw BridgeError.invalid }
            var written = 0
            while written < buf.count {
                let count = Darwin.write(fd, ptr.advanced(by: written), buf.count - written)
                if count < 0 && errno == EINTR { continue }
                guard count > 0 else { throw BridgeError.unavailable }
                written += count
            }
        }
        id = token
        url = root.appendingPathComponent(token, isDirectory: true).appendingPathComponent(name)
        complete = true
    }

    func remove() {
        // Only the individual file we staged and its now-empty directory.
        unlink(url.path)
        rmdir(url.deletingLastPathComponent().path)
    }
}

extension DraftBook {
    struct Upload {
        let binding: Data
        var data: Data
        let expires: Int64
    }
    struct PendingFile {
        let id: String
        let metadata: Object
        let selector: Object
        let route: Route
        let data: Data
        let expires: Int64
    }

    func prepareFile(_ a: Object, deadline: Int64) -> Object {
        let prior = upload
        upload = nil
        let bad = ["error": "invalid_arguments"]
        guard let offset = FileContract.number(a["offset"], 0...FileContract.maxFile),
            let size = FileContract.number(a["size"], 1...FileContract.maxFile),
            let encoded = a["data_base64"] as? String, let part = Data(base64Encoded: encoded),
            part.count == min(FileContract.chunk, size - offset), part.base64EncodedString() == encoded,
            let name = a["file_name"] as? String,
            let binding = try? JSONSerialization.data(withJSONObject: a.filter {
                $0.key != "offset" && $0.key != "data_base64"
            }, options: [.sortedKeys, .withoutEscapingSlashes])
        else { return bad }
        var current = offset == 0 ? Upload(binding: binding, data: Data(), expires: now() + 120000) : prior
        guard var file = current, file.data.count == offset, file.binding == binding else { return bad }
        current = nil
        file.data.append(part)
        if file.data.count < size {
            upload = file
            return ["next_offset": file.data.count]
        }
        let digest = SHA256.hash(data: file.data).map { String(format: "%02x", $0) }.joined()
        guard a["sha256"] as? String == digest else { return bad }
        guard FileContract.supported(file.data, name) else { return ["error": "unsupported_attachment"] }
        let selector = a.filter { !FileContract.uploadFields.contains($0.key) }
        do {
            let route = try verified(selector, sms: a["service"] as? String == "sms")
            guard now() < deadline else { return ["error": "draft_unavailable"] }
            let id = UUID().uuidString.lowercased()
            let expires = now() + 180000
            var meta = a.filter { FileContract.fields.contains($0.key) }
            meta["recipients"] = route.participants
            meta["draft_id"] = id
            pendingFile = PendingFile(id: id, metadata: meta, selector: selector,
                                      route: route, data: file.data, expires: expires)
            meta["expires_at"] = expires
            if let name = route.confirmationName { meta["confirmation_name"] = name }
            return meta
        } catch Failure.choices(let choices) { return choices }
        catch Failure.ambiguous { return ["error": "ambiguous_recipient"] }
        catch Failure.missing { return ["error": "recipient_not_found"] }
        catch Failure.unavailable { return ["error": "messages_automation_unavailable"] }
        catch { return ["error": a["service"] as? String == "sms" ? "sms_route_unavailable" : "unverified_route"] }
    }

    func submitFile(_ args: Object, deadline: Int64) -> Object {
        guard let d = pendingFile, args["draft_id"] as? String == d.id else { return ["error": "draft_unavailable"] }
        pendingFile = nil
        let blocked = ["status": "blocked"]
        let unverified = ["status": "unverified"]
        let expires = min(d.expires, deadline)
        guard let name = d.metadata["file_name"] as? String, let service = d.metadata["service"] as? String,
            (d.metadata as NSDictionary).isEqual(to: args),
            let route = try? verified(d.selector, sms: service == "sms"), route == d.route,
            now() + 500 < expires, now() + 2500 < deadline
        else { return blocked }
        let destination = route.participants.count == 1 ? route.participants[0] : route.guid
        let base: Object = ["address": destination, "service": service]
        let start = now()
        guard var query = try? fileRead(base), Set(query.keys) == ["store", "since_ms", "watermark"],
            let since = FileContract.number(query["since_ms"], 1...FileContract.maxID),
            since >= start, since <= now(),
            FileContract.number(query["watermark"], 0...FileContract.maxID) != nil,
            let store = query["store"] as? String,
            store.range(of: #"\A[0-9a-f]{64}\z"#, options: .regularExpression) != nil,
            now() + 500 < expires, now() + 2500 < deadline,
            let file = try? StagedAttachment(d.data, name, home: fileHome)
        else { return blocked }
        do {
            guard try fileAttempt(route, file.url, expires) else {
                file.remove()
                return blocked
            }
        } catch {
            // A timeout can occur after the event reaches Messages.
        }
        let budget = deadline - now() - 1500
        guard budget >= 0 else { return unverified }
        query.merge(base) { current, _ in current }
        for key in ["size", "file_name", "sha256"] { query[key] = d.metadata[key] }
        query["stage_id"] = file.id
        query["wait_ms"] = min(3800, budget)
        guard let result = try? fileRead(query), let status = result["status"] as? String else { return unverified }
        if status == "failed" { return ["status": "failed"] }
        guard status == "sent", let mid = FileContract.number(result["message_id"], 1...FileContract.maxID),
            let aid = FileContract.number(result["attachment_id"], 1...FileContract.maxID) else { return unverified }
        if result["copied"] as? Bool == true { file.remove() }
        return ["status": "sent", "message_id": mid, "attachment_id": aid]
    }
}
