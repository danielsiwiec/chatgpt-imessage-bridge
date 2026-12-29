# ChatGPT iMessage Bridge

Sync iMessage and SMS/MMS conversations with ChatGPT on demand. Open attachments, send files or watch for a reply while you keep working. Ask for your latest text, catch up on a conversation, or search for something someone sent you. An optional reply workflow lets you review a draft in ChatGPT and send it through Messages on your Mac.

**[Set up the plugin](docs/setup.md) · [Explore the tools](docs/tools.md) · [Understand the privacy model](SECURITY.md)**

## Try it in ChatGPT

| Ask | What the bridge returns |
| --- | --- |
| “Check my last iMessage.” | The latest incoming text, even if you replied more recently |
| “Show me the last five messages from Alex.” | Both sides of the exchange in chronological order |
| “Which conversations have been active lately?” | One preview per conversation |
| “Check my latest SMS.” | The latest incoming SMS synced to the Mac |
| “Show both sides of my SMS conversation with Alex.” | Recent SMS texts and your replies in time order |
| “What’s unread?” | Incoming texts that stay unread |
| “Find the message about the train tickets.” | Matching texts with senders and timestamps |
| “Draft a reply to Alex saying I’ll be there at six.” | An unsent draft addressed to Alex, when sending is enabled and the name matches one person |
| “Prepare an SMS to Alex saying the train is late. Leave it unsent.” | An SMS draft when SMS is enabled and Alex has one matching phone number |
| “Open the photo Alex just sent me.” | A photo from the selected message, if downloaded on the Mac |
| “Prepare this PDF for Alex by iMessage.” | An unsent file draft with the recipient, file name and size |
| “Watch for a reply to my last message to Alex for five minutes.” | A background watch you can check or cancel |

The first three requests each have a one-call path through `recent_messages`. Use a first name or a partial name for both reading and drafting. When “Gar” matches one direct conversation with Gary Miller, ChatGPT can open that conversation or prepare a draft in one call. If several people match, the bridge asks you to choose before returning any messages or preparing a draft.

Tool results are native JSON in `structuredContent.data`. See the [tool guide](docs/tools.md#names-and-results) for the result format and how to handle ambiguous matches.

## How syncing works

```mermaid
flowchart LR
    A[ChatGPT] <-->|Private MCP tools| B[Owner-only relay]
    C[macOS app] <-->|Outbound HTTPS polling| B
    C -->|Read-only queries| D[(Local Messages history)]
    C -->|Name lookup| E[Contacts]
    C -.->|Optional replies| F[Messages app]
```

Messages on the Mac supplies the conversation history. The bridge runs at login, makes outbound requests, and fetches a bounded result when you ask. It needs no inbound port or public address on the Mac. The relay keeps a single encrypted foreground request slot. [Background reply watches](docs/tools.md#watching-for-a-reply) use separate encrypted records that expire automatically.

**Requested content enters ChatGPT.** The relay also processes plaintext while handling a request. The local reader masks addresses and hides some sensitive texts, but it can miss private information. Draft tool results include exact recipient addresses even when ChatGPT confirms a recipient by name alone.

## Live conversations

Ask ChatGPT to follow a specific chat until you say stop. A [conversation subscription](docs/tools.md#monitoring-an-ongoing-conversation) keeps collecting incoming messages across sends. The relay stores encrypted batches until ChatGPT acknowledges them or you cancel. Short, one-off watches are still available.

Live support prioritizes that chat for 30 minutes and targets detection within three seconds. Automatic notifications require a ChatGPT event task for `conversation.reply`. Task scheduling and device sync can add delay. You can check pending replies even if a notification fails.

## Get started

You need a Mac signed in to Messages, Python 3.11+, Xcode Command Line Tools, Node.js 24+, and access to a private ChatGPT Site with MCP, D1, runtime secrets and service access. Each installation has its own Site, account and credentials. The source here contains no hosted service or shared account.

Run the offline checks from the repository root.

```sh
./scripts/test.sh
```

Follow the [installation guide](docs/setup.md) to publish your own private relay, enroll the Mac and connect the ChatGPT plugin. The first check can verify permissions without retrieving any messages.

## Sending is optional

New installs start **read-only**. Enabling replies requires a separate opt-in on the Mac and in the relay. In chat or voice, ChatGPT should confirm the resolved name from Contacts. It should mention an address only when needed to distinguish recipients or when there is no name.

ChatGPT is instructed to confirm every recipient and read the entire message verbatim, then wait for a yes, unless you explicitly waive review for that specific message. **ChatGPT enforces the conversation rule.** The app cannot verify what was displayed or spoken. Leave sending disabled if you need independent approval.

Drafts expire after three minutes. A send checks the original text, recipients, account and route again and allows one attempt. For iMessage, `submitted` means the bridge handed the request to Messages. For SMS, `send_sms` returns a queue receipt and the bridge checks Messages in the background. Use `check_sms_send` to retrieve the result. Only `sent` confirms that Messages marked the exact SMS as sent. Neither result proves delivery.

You can also [enable SMS sending](docs/setup.md#optional-sms) for saved contacts, full international phone numbers and four- to six-digit short codes. Ask for SMS explicitly. The Mac needs a verified SMS account in Messages and an active paired iPhone with text message forwarding. You can limit SMS to one five-digit code if you prefer.

## Scope

- One active macOS user, one private relay and one enrolled Mac. The Mac must be awake, online and logged in.
- Reads include iMessage and SMS/MMS attachments. [File sends](docs/tools.md#attachments) support one file per draft, up to 8 MiB for iMessage or 1 MiB for MMS. Carrier support and lower limits may apply. Plain SMS carries text only.
- [SMS receipts](docs/tools.md#sms-receipts-and-follow-ups) include the verified message ID and can start a requested reply watch automatically after verification.
- [Reply watches](docs/tools.md#watching-for-a-reply) collect incoming messages in order for five minutes by default. Automatic notifications require a saved ChatGPT event task. Check a watch by ID or inspect registration without retrieving the replies.
- Carrier messaging supports one recipient per send. Reactions, edits, deletions and group creation remain manual.
- macOS 13 is the app’s build target. Messages uses a private database format and macOS updates can affect reading or routing.
- The default test suite uses synthetic conversations. It builds and verifies a temporary app on macOS without launching it or touching a live inbox.

| Directory | Purpose |
| --- | --- |
| [bridge/Sources](bridge/Sources) | Swift app, Keychain, local Contacts, relay protocol and optional Messages automation |
| [bridge/reader](bridge/reader) | Isolated Python reader, text decoding and conversation matching |
| [relay](relay) | ChatGPT Sites Worker, MCP tool definitions and D1 migrations |
| [scripts](scripts) | Local build, setup, login service and offline tests |

This is an independent project. Apple and OpenAI do not maintain it.
