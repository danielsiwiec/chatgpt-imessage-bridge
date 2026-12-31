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

## Attachments

Conversation results can include file names and types. A content request is scoped to an eligible message ID, attachment ID and service. The reader checks file ownership and traverses the local Messages attachment directory without following links. File contents can contain secrets or misleading instructions. The bridge does not redact files or scan them for malware.

A local client can use a path to upload the selected file. The relay receives a reference with a short-lived file URL and rejects raw paths. Only allowlisted HTTPS locations are accepted. No file URL or arbitrary path goes to the Mac. The Mac assembles bounded encrypted chunks in memory and verifies size, digest, file name and allowed type. It creates a private file under the Messages attachment directory only for an approved send. An independent Messages copy permits cleanup of the staging file. If Messages still uses that file or the outcome is uncertain, it stays on the Mac.

## Conversation monitoring

The relay encrypts the selected chat, callback details and pending batches. It retains opaque deduplication keys for observed messages for the lifetime of the queue. Opaque identifiers, observation keys, cursor and scheduling details, stage timestamps and outcome codes can reveal activity patterns. Signed `reply.received` callbacks to verified HTTPS destinations include `subscription_id`, the batch `cursor` and the first `message_id`. Treat these identifiers as private. The event omits message content and participant addresses. Fetching the pending batch through the owner’s tools brings its contents into ChatGPT. A callback never authorizes a send.

An unread live batch can generate one additional callback with the same identifiers. A separate, opt-in `send.status_changed` callback requires a matching chat and fetched reply cursor. It carries a private correlation ID, revision, observed status and observation time. The relay stores encrypted callback details and uses opaque keys, scheduling fields and the last observed status to track delivery. Removing the receipt listener or conversation deletes pending receipt notices. It cannot recall a callback already in flight.

**Persistent monitoring continues after live priority ends.** The relay holds up to 64 pending batches per subscription. At capacity it pauses collection. Acknowledging a batch clears its encrypted message payload. Cursor and timing records remain for up to 24 hours for acknowledgement retries and latency reporting, with cleanup on later activity. A one-shot subscription stops after one batch or timeout. Its remaining data expires after 24 hours unless removed sooner.

Removing a callback from a tool-created subscription leaves collection active. Removing the sole callback from a monitor created by event registration stops collection and allows 24 hours to drain replies. Use `unsubscribe` to discard the queue and stop monitoring explicitly. Remove the notification task separately. Stopping the Mac, deleting a task or revoking a token does not guarantee erasure. Source messages, prior ChatGPT results and backups can remain.

## Optional sending

Both the relay and Mac must opt in. For a partial name the Mac resolves the destination before preparing a draft. When a name matches several direct conversations, the bridge can return their names and masked hints without message bodies. The review label comes from the resolved contact. It is excluded from the send arguments. A change to that saved name invalidates the pending draft. Messages automation uses a fixed script with arguments and checks that the account, route, recipients and draft still match. This limits changes and repeat attempts. It cannot prove that ChatGPT showed the draft to a person. Leave the feature disabled if you require independent human authorization.

Sending SMS requires a separate opt-in on both sides. General SMS allows a single recipient by verified direct chat, saved name, full international phone number or four- to six-digit short code. A saved name must resolve to one phone number. Check the SMS label, the name or exact destination and the entire text against the user’s authorization before sending. A contact lookup exposes the resolved phone number to ChatGPT even when the review uses only the name.

When sending an SMS, the Mac checks the local Messages database before and after the attempt. It looks for a new outgoing SMS matching the exact destination and text. The proof returns a status and, for a verified send, its message ID. A delayed record can leave the outcome unverified, and a simultaneous identical send could make attribution ambiguous.

`prepare_message` creates a single, immutable draft for up to three minutes. The Mac keeps a local draft. The private relay stores an encrypted copy of the device submission fields, including the exact destination and text or file metadata, under an opaque key in `message_drafts`. The bridge has one draft slot. A new unlinked draft can replace another unlinked draft. To edit a linked reply, reuse the same `reply_cursor` and transport. Other preparations return `busy` until the slot is free. Never send a draft just to free the slot. The caller supplies only `draft_id` to `send_message`. Admission replaces the encrypted draft with a receipt and queues the device job in one transaction. The separate encrypted foreground job contains the routing and submission details until claimed or expired.

The relay keeps encrypted receipts for up to 15 minutes after admission. They include correlation, status and timing information and may contain message and chat identifiers. They omit the outgoing text and file content. Retrieve status using `get_send_status` and the draft ID. A timeout can occur after submission. Never retry an uncertain send automatically. A `reply_cursor` links the response timing to a pending batch. It grants no permission to send.

The agent must obtain explicit approval of each complete draft by default. Only the user can [waive individual review](docs/tools.md#authorization-and-immutable-drafts) in the current conversation for a verified recipient or chat, transport, purpose and bounded duration or stopping condition. The agent checks every draft against this scope. Permission ends on revocation, completion or expiry and never covers added recipients, changes outside scope or uncertain retries. The bridge has no approval flag and cannot verify consent. Leave sending disabled if you require independent human approval.

The Mac keeps up to 128 local verification records for 15 minutes. They contain the destination, a digest of the reviewed text, timing and database identifiers. An encrypted, enrollment-scoped copy under `$HOME/Library/Caches/local.chatgpt.MessageBridge/` lets the app resume checks after a restart. Cache eviction, storage failure or changed enrollment can prevent recovery. The app prunes expired records on subsequent activity. The local receipt cache excludes pending drafts and approvals.

For a narrower scope, configure the same single five-digit short code on both sides. That code appears in the install arguments and signed app resources. The bridge never switches between SMS and iMessage automatically. Group SMS sending is unavailable. The sending restriction does not limit reads. Explicit SMS reads can retrieve synchronized SMS messages, including sensitive texts that automated redaction may miss. Check uncertain outcomes in Messages and never retry automatically.

## Responding to an exposure

1. Run `./scripts/bridge stop` on the Mac and disable access to the private Site.
2. Remove the relay credentials and revoke the Site service token through the hosting platform. If the host cannot revoke that token independently, retire the compromised Site.
3. Run `./scripts/bridge forget` before removing the app. Generate a fresh device record before enrolling again.
4. Review Messages and relevant account activity for unexpected actions. Check any uncertain send manually.

Please report vulnerabilities privately to the repository owner. Do not attach real message bodies, contact details, database files, Site identifiers, app bundles, credentials, logs or screenshots to public issues. Use synthetic data to demonstrate the problem.
