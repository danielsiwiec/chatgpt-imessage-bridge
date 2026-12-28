import AppKit
import Carbon
import Foundation

/// The caller must consume the one-use draft before submission. Never log
/// an AppleScript error because it may contain addresses or outgoing text.
enum MessagesAdapter {
    private enum Failure: Error { case unavailable, uncertain }
    private typealias Descriptor = NSAppleEventDescriptor

    /// Check without prompting or launching Messages. Apple's API requires
    /// a running target and should be called off the main thread.
    static func permissionGranted() -> Bool {
        guard !Thread.isMainThread else { return false }
        let target = Descriptor(bundleIdentifier: "com.apple.MobileSMS")
        guard let address = target.aeDesc else { return false }
        return AEDeterminePermissionToAutomateTarget(
            address, AEEventClass(typeWildCard),
            AEEventID(typeWildCard), false) == noErr
    }

    // On a draft request only, a logged-in Mac may have no Messages process
    // yet. Never ask for more permissions or activate a conversation here.
    static func readyForDraft() -> Bool {
        guard !Thread.isMainThread else { return false }
        let bundleID = "com.apple.MobileSMS"
        if NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).isEmpty {
            let signal = DispatchSemaphore(value: 0)
            DispatchQueue.main.async {
                let config = NSWorkspace.OpenConfiguration()
                config.activates = false
                config.hides = true
                config.promptsUserIfNeeded = false
                NSWorkspace.shared.openApplication(
                    at: URL(fileURLWithPath: "/System/Applications/Messages.app"),
                    configuration: config
                ) { _, _ in signal.signal() }
            }
            guard signal.wait(timeout: .now() + 3) == .success else { return false }
        }
        return permissionGranted()
    }

    /// Explicit owner-initiated setup only. Check the account state without
    /// enumerating chats, contacts or messages, or returning account details.
    static func requestPermission() -> Bool {
        (try? invoke("bridgepermission", []).stringValue) == "available"
    }

    static func account(participants: [String], guid: String) throws -> String {
        guard validRoute(participants, guid) else { throw Failure.unavailable }
        let reply = try invoke(
            "bridgeroute",
            [
                strings(participants), Descriptor(string: guid), Descriptor(string: ""),
                Descriptor(string: ""), Descriptor(boolean: false), Descriptor(date: Date()),
            ])
        guard reply.descriptorType == typeAEList, reply.numberOfItems == 2,
            reply.atIndex(1)?.stringValue == "ready",
            let account = reply.atIndex(2)?.stringValue,
            validAccount(account)
        else { throw Failure.unavailable }
        return account
    }

    /// false is a definite preflight refusal. A thrown error is conservatively
    /// uncertain. A positive result acknowledges the Apple event, not delivery.
    static func submit(
        participants: [String], guid: String, account: String,
        text: String, deadline: Int64
    ) throws -> Bool {
        guard validRoute(participants, guid), validAccount(account),
            DraftBook.validText(text),
            deadline > Int64(Date().timeIntervalSince1970 * 1000)
        else { return false }
        // AppleScript dates have second precision. Round the deadline down.
        let cutoff = Date(timeIntervalSince1970: TimeInterval(deadline / 1000))
        let reply = try invoke(
            "bridgeroute",
            [
                strings(participants), Descriptor(string: guid), Descriptor(string: account),
                Descriptor(string: text), Descriptor(boolean: true), Descriptor(date: cutoff),
            ])
        switch reply.stringValue {
        case "blocked": return false
        case "submitted": return true
        default: throw Failure.uncertain
        }
    }

    /// Resolve the exact address on a live SMS account. Keep its ID
    /// on the device so submission can verify the exact same route.
    static func smsAccount(address: String) throws -> String {
        guard DraftBook.allowedSMS(address) else { throw Failure.unavailable }
        let reply = try invoke(
            "bridgesms",
            [
                Descriptor(string: address), Descriptor(string: ""), Descriptor(string: ""),
                Descriptor(boolean: false), Descriptor(date: Date()),
            ], from: smsSource)
        guard reply.descriptorType == typeAEList, reply.numberOfItems == 2,
            reply.atIndex(1)?.stringValue == "ready",
            let account = reply.atIndex(2)?.stringValue, validAccount(account)
        else { throw Failure.unavailable }
        return account
    }

    static func submitSMS(address: String, account: String, text: String, deadline: Int64) throws -> Bool {
        guard DraftBook.allowedSMS(address), validAccount(account), DraftBook.validText(text),
            deadline > Int64(Date().timeIntervalSince1970 * 1000)
        else { return false }
        let cutoff = Date(timeIntervalSince1970: TimeInterval(deadline / 1000))
        let reply = try invoke(
            "bridgesms",
            [
                Descriptor(string: address), Descriptor(string: account), Descriptor(string: text),
                Descriptor(boolean: true), Descriptor(date: cutoff),
            ], from: smsSource)
        switch reply.stringValue {
        case "blocked": return false
        case "submitted": return true
        default: throw Failure.uncertain
        }
    }

    // A typed file descriptor goes through the same account, service,
    // participant and expiry checks as a text. No shell or script interpolation.
    static func submitFile(_ route: DraftBook.Route, file: URL, deadline: Int64) throws -> Bool {
        guard file.isFileURL, validAccount(route.account),
            deadline > Int64(Date().timeIntervalSince1970 * 1000) else { return false }
        let tail = [
            Descriptor(string: route.account), Descriptor(fileURL: file),
            Descriptor(boolean: true), Descriptor(date: Date(timeIntervalSince1970: TimeInterval(deadline / 1000))),
        ]
        let reply: Descriptor
        if let sms = route.sms {
            guard DraftBook.allowedSMS(sms.address), route.participants == [sms.address], route.guid.isEmpty
            else { return false }
            reply = try invoke("bridgesms", [Descriptor(string: sms.address)] + tail, from: smsSource)
        } else {
            guard validRoute(route.participants, route.guid) else { return false }
            reply = try invoke("bridgeroute", [strings(route.participants), Descriptor(string: route.guid)] + tail)
        }
        switch reply.stringValue {
        case "blocked": return false
        case "submitted": return true
        default: throw Failure.uncertain
        }
    }

    private static func validAccount(_ id: String) -> Bool {
        (1...254).contains(id.utf8.count) && id.utf8.allSatisfy { (33...126).contains($0) }
    }

    private static func validRoute(_ participants: [String], _ guid: String) -> Bool {
        guard (1...20).contains(participants.count),
            Set(participants.map { $0.lowercased() }).count == participants.count,
            participants.allSatisfy(DraftBook.handle)
        else { return false }
        if participants.count == 1 {
            return guid.isEmpty || guid.utf8.elementsEqual(("iMessage;-;" + participants[0]).utf8)
        }
        return guid.range(of: #"\AiMessage;\+;chat[0-9]{1,128}\z"#, options: .regularExpression) != nil
    }

    private static func strings(_ values: [String]) -> Descriptor {
        let list = Descriptor.list()
        // Zero appends to the end of an Apple event descriptor list.
        for value in values { list.insert(Descriptor(string: value), at: 0) }
        return list
    }

    private static func invoke(
        _ handler: String, _ args: [Descriptor], from scriptSource: String = source
    ) throws -> Descriptor {
        guard Thread.isMainThread, let script = NSAppleScript(source: scriptSource),
            script.compileAndReturnError(nil)
        else { throw Failure.unavailable }
        let event = Descriptor(
            eventClass: AEEventClass(kASAppleScriptSuite),
            eventID: AEEventID(kASSubroutineEvent),
            targetDescriptor: nil, returnID: AEReturnID(kAutoGenerateReturnID),
            transactionID: AETransactionID(kAnyTransactionID))
        event.setParam(Descriptor(string: handler), forKeyword: AEKeyword(keyASSubroutineName))
        let params = Descriptor.list()
        for arg in args { params.insert(arg, at: 0) }
        event.setParam(params, forKeyword: AEKeyword(keyDirectObject))
        var errorInfo: NSDictionary?
        let result = script.executeAppleEvent(event, error: &errorInfo) as Descriptor?
        guard errorInfo == nil, let result else { throw Failure.uncertain }
        return result
    }

    // Compile SMS separately. An unavailable SMS dictionary or route must
    // neither disable iMessage nor cause a fallback to a different service.
    private static let smsSource = """
        on samevalue(aValue, bValue)
            if (class of aValue) is not text or (class of bValue) is not text then return false
            return (id of aValue) is (id of bValue)
        end samevalue

        on bridgesms(targetAddress, pinnedID, outgoingText, submitNow, expiresOn)
            try
                with timeout of 3 seconds
                    tell application id "com.apple.MobileSMS"
                        set foundCount to 0
                        repeat with candidateRef in (get every account whose service type is SMS)
                            set candidateAccount to contents of candidateRef
                            if (enabled of candidateAccount) is true and (connection status of candidateAccount) is connected then
                                set foundCount to foundCount + 1
                                set chosenAccount to candidateAccount
                            end if
                        end repeat
                        if foundCount is not 1 then return "blocked"
                        set activeID to get id of chosenAccount
                        if submitNow then
                            if not my samevalue(activeID, pinnedID) then return "blocked"
                        end if
                        -- Use an existing direct SMS chat when Messages can
                        -- verify it. Never target a unified or group chat.
                        set chatKey to "SMS;-;" & targetAddress
                        set hasSMSChat to false
                        try
                            if exists chat id chatKey then
                                set existingChat to chat id chatKey
                                set existingID to get id of existingChat
                                set hasSMSChat to my samevalue(existingID, chatKey)
                            end if
                        on error number -1728
                            set hasSMSChat to false
                        end try
                        if hasSMSChat then
                            set exactTarget to existingChat
                            set peers to get handle of every participant of exactTarget
                            if (count of peers) is not 1 then return "blocked"
                            set observedHandle to item 1 of peers
                        else
                            set exactTarget to participant targetAddress of chosenAccount
                            set observedHandle to get handle of exactTarget
                        end if
                        if not my samevalue(observedHandle, targetAddress) then return "blocked"
                        set routeAccount to get account of exactTarget
                        if (service type of routeAccount) is not SMS then return "blocked"
                        if (enabled of routeAccount) is not true then return "blocked"
                        if (connection status of routeAccount) is not connected then return "blocked"
                        set routeID to get id of routeAccount
                        if not my samevalue(routeID, activeID) then return "blocked"
                    end tell
                    if not submitNow then return {"ready", activeID}
                    if (class of outgoingText) is not text then set outgoingText to (outgoingText as alias)
                    if (current date) is greater than or equal to expiresOn then return "blocked"
                end timeout
            on error
                return "blocked"
            end try

            -- Once the send starts, an error has an uncertain outcome.
            with timeout of 3 seconds
                tell application id "com.apple.MobileSMS" to send outgoingText to exactTarget
            end timeout
            return "submitted"
        end bridgesms
        """

    // All inputs arrive as typed Apple event parameters. No interpolation,
    // subprocess arguments, clipboard, UI scripting, transport fallback or retry.
    // Compare Unicode code points, avoiding AppleScript's case-insensitive
    // string equality. Check the entire member set including duplicate handles.
    private static let source = """
        on samevalue(aValue, bValue)
            if (class of aValue) is not text or (class of bValue) is not text then return false
            return (id of aValue) is (id of bValue)
        end samevalue

        on samemembers(actualList, wantedList)
            if (count of actualList) is not (count of wantedList) then return false
            repeat with expectedValue in wantedList
                set matchesFound to 0
                repeat with observedValue in actualList
                    if my samevalue(contents of observedValue, contents of expectedValue) then set matchesFound to matchesFound + 1
                end repeat
                if matchesFound is not 1 then return false
            end repeat
            return true
        end samemembers

        on activeaccount()
            tell application id "com.apple.MobileSMS"
                set foundCount to 0
                repeat with candidateRef in (get every account whose service type is iMessage)
                    set candidateAccount to contents of candidateRef
                    if (enabled of candidateAccount) is true and (connection status of candidateAccount) is connected then
                        set foundCount to foundCount + 1
                        set chosenAccount to candidateAccount
                    end if
                end repeat
                if foundCount is not 1 then error number -1700
                return chosenAccount
            end tell
        end activeaccount

        on bridgepermission()
            with timeout of 5 seconds
                my activeaccount()
            end timeout
            return "available"
        end bridgepermission

        on bridgeroute(wantedList, chatKey, pinnedID, outgoingText, submitNow, expiresOn)
            try
                with timeout of 3 seconds
                    set chosenAccount to my activeaccount()
                    tell application id "com.apple.MobileSMS"
                        set activeID to get id of chosenAccount
                        if submitNow then
                            if not my samevalue(activeID, pinnedID) then return "blocked"
                        end if
                        if chatKey is "" then
                            set desiredAddress to item 1 of wantedList
                            set exactTarget to participant desiredAddress of chosenAccount
                            set observedList to {(get handle of exactTarget)}
                        else
                            set exactTarget to chat id chatKey
                            set actualID to get id of exactTarget
                            if not my samevalue(actualID, chatKey) then return "blocked"
                            set observedList to get handle of every participant of exactTarget
                        end if
                        set routeAccount to get account of exactTarget
                        if (service type of routeAccount) is not iMessage then return "blocked"
                        set routeID to get id of routeAccount
                        if not my samevalue(routeID, activeID) then return "blocked"
                    end tell
                    if not my samemembers(observedList, wantedList) then return "blocked"
                    if not submitNow then return {"ready", activeID}
                    if (class of outgoingText) is not text then set outgoingText to (outgoingText as alias)
                    if (current date) is greater than or equal to expiresOn then return "blocked"
                end timeout
            on error
                return "blocked"
            end try

            -- Outside the preflight error handler. A timeout or exception here
            -- must propagate as uncertain and must never cause a second attempt.
            with timeout of 3 seconds
                tell application id "com.apple.MobileSMS" to send outgoingText to exactTarget
            end timeout
            return "submitted"
        end bridgeroute
        """
}
