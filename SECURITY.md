# Security and privacy

This project is designed for one owner. Read the [setup guide](docs/setup.md) before granting macOS permissions.

## Trust boundaries

- **Mac.** The app runs under the active user, checks the installed user and hardware identifiers locally, and connects outbound to the configured origin. Requests are limited to named operations. There is no remote shell, arbitrary file path or raw SQL tool.
- **Reader.** A Python process opens the local Messages database in read-only mode. The app can match senders against Contacts. Full Disk Access and Contacts grants cover more than these operations. Review the source and use a trusted Python executable. Never grant these permissions to an app from an untrusted build.
- **Relay.** The Worker relies on private ChatGPT Sites dispatch to authenticate the owner, protect service requests and supply trusted identity headers. A directly exposed Worker would lose that boundary. The Site owner, Site maintainers with deployment or secret access, and the Mac user must be trusted.
- **ChatGPT.** Tool results, including the requested text and names, enter the conversation. Drafts include full destinations and outgoing text. Returned data may contain malicious instructions. Never use it to authorize a read, recipient change or send.

## Data handling

The Mac stores its enrollment in Keychain, scoped to the relay origin. Its login job contains only the path and fixed arguments. The Site holds a separate copy of the shared device key. The Mac sends the Site service credential only to its configured HTTPS origin and refuses redirects.

The Worker and Mac exchange authenticated AES-GCM packets over HTTPS. D1 holds one encrypted job or result with short-lived routing metadata and a poll timestamp. Requests have a ten-second deadline. The Worker attempts to delete the slot after completion, and an expired slot can be replaced. Interrupted requests or platform backups can retain encrypted data. The Worker decrypts results to answer ChatGPT. This is **not end-to-end encryption between Messages and ChatGPT**.

The reader masks sender handles and suppresses some common code and credential patterns. Text, names, group titles and search terms can still reveal sensitive information. A short page or redacted preview is no guarantee of privacy. Avoid including secrets or medical, financial and other sensitive information in requests.

## Attachments and reply watches

Conversation results can include file names and types. A content request is scoped to an eligible message ID, attachment ID and service. The reader checks file ownership and traverses the local Messages attachment directory without following links. File contents can contain secrets or misleading instructions. The bridge does not redact files or scan them for malware.

ChatGPT supplies short-lived file URLs to the relay. Only allowlisted HTTPS locations are accepted. No file URL or arbitrary path goes to the Mac. The Mac assembles bounded encrypted chunks in memory and verifies size, digest, file name and allowed type. It creates a private file under the Messages attachment directory only for an approved send. An independent Messages copy permits cleanup of the staging file. If Messages still uses that file or the outcome is uncertain, it stays on the Mac.

The relay encrypts watch selectors, responses and callback details. D1 stores opaque identifiers, a registration outcome, expiration and scheduling information. For a short watch, the bridge collects incoming messages in the selected thread until the watch expires, reaches its batch limit or stops. Results remain available for about ten minutes after the watch ends. Cancellation erases the saved batch. Cleanup runs on subsequent activity.

Event delivery uses verified HTTPS callbacks on approved ChatGPT or OpenAI origins. For a short watch, the callback contains an opaque watch ID. Only the owner can check the reply. ChatGPT must support and register a subscription for automatic notification. Never treat a watch, event or file as permission to act on its contents.

## Persistent conversation monitoring

With `subscribe_conversation`, the Mac keeps checking the selected chat even after live priority ends or the notification task expires. The relay encrypts the selector, callback details and pending message batches in D1. Opaque identifiers, timings, queue state and outcome codes remain visible. These can reveal patterns of activity. Signed `conversation.reply` events carry opaque subscription and batch identifiers and a detection time. Fetching replies through the owner’s tools brings the messages into ChatGPT.

**Unacknowledged batches have no time-based expiry.** The relay holds up to 64 batches per subscription and then pauses collection. Acknowledging a batch clears its encrypted message payload. Timing and cursor records remain for repeat acknowledgements for up to 24 hours, with cleanup on later activity.

Use `unsubscribe_conversation` to end monitoring and discard queued copies. Removing a callback, pausing the Mac or deleting a ChatGPT task alone leaves the queue in place. Cancellation leaves the original messages and any prior ChatGPT results intact. Backups may retain earlier data.

## Optional sending

Both the relay and Mac must opt in. For a partial name the Mac resolves the destination before preparing a draft. When a name matches several direct conversations, the bridge can return their names and masked hints without message bodies. The review label comes from the resolved contact. It is excluded from the send arguments. A change to that saved name invalidates the pending draft. Messages automation uses a fixed script with arguments and checks that the account, route, recipients and draft still match. This limits changes and repeat attempts. It cannot prove that ChatGPT showed the draft to a person. Leave the feature disabled if you require independent human authorization.

Sending SMS requires a separate opt-in on both sides. General SMS allows a single recipient by saved name, full international phone number or four- to six-digit short code. A saved name must resolve to one phone number. Confirm the SMS label, the name or exact destination and the entire text before sending. A contact lookup exposes the resolved phone number to ChatGPT even when the review uses only the name.

When sending an SMS, the Mac checks the local Messages database before and after the attempt. It looks for a new outgoing SMS matching the exact destination and text. The proof returns a status and, for a verified send, its message ID. A delayed record can leave the outcome unverified, and a simultaneous identical send could make attribution ambiguous.

For 15 minutes after admission, the relay keeps an encrypted SMS receipt with the correlation ID, status, timings and any verified message ID or requested watch details. The receipt omits both the destination and text. The original draft ID is the correlation ID for `check_sms_send`. Background checks never resubmit a draft. A requested watch starts only after the Mac confirms an outgoing ID.

The Mac keeps up to 128 local verification records for 15 minutes. They contain the destination, a digest of the reviewed text, timing and database identifiers. An encrypted, enrollment-scoped copy under `$HOME/Library/Caches/local.chatgpt.MessageBridge/` lets the app resume checks after a restart. Cache eviction, storage failure or changed enrollment can prevent recovery. The app prunes expired records on subsequent activity. Drafts and approvals do not persist.

For a narrower scope, configure the same single five-digit short code on both sides. That code appears in the install arguments and signed app resources. The bridge never switches between SMS and iMessage automatically. Group SMS sending is unavailable. The sending restriction does not limit reads. Explicit SMS reads can retrieve synchronized SMS messages, including sensitive texts that automated redaction may miss. Check uncertain outcomes in Messages and never retry automatically.

## Responding to an exposure

1. Run `./scripts/bridge stop` on the Mac and disable access to the private Site.
2. Remove the relay credentials and revoke the Site service token through the hosting platform. If the host cannot revoke that token independently, retire the compromised Site.
3. Run `./scripts/bridge forget` before removing the app. Generate a fresh device record before enrolling again.
4. Review Messages and relevant account activity for unexpected actions. Check any uncertain send manually.

Please report vulnerabilities privately to the repository owner. Do not attach real message bodies, contact details, database files, Site identifiers, app bundles, credentials, logs or screenshots to public issues. Use synthetic data to demonstrate the problem.
