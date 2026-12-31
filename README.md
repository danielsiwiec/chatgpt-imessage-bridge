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
| “What’s unread?” | Conversations with unread previews, leaving unread flags unchanged |
| “Find the message about the train tickets.” | Matching texts with senders and timestamps |
| “Draft a reply to Alex saying I’ll be there at six.” | An unsent draft addressed to Alex, when sending is enabled and the name matches one person |
| “Prepare an SMS to Alex saying the train is late. Leave it unsent.” | An SMS draft when SMS is enabled and Alex has one matching phone number |
| “Open the photo Alex just sent me.” | A photo from the selected message, if downloaded on the Mac |
| “Prepare this PDF for Alex by iMessage.” | An unsent file draft with the recipient, file name and size |
| “Watch for a reply to my last message to Alex for five minutes.” | A one-shot subscription you can check or cancel |

The [tool guide](docs/tools.md) covers 11 operations when sending is enabled. Use `list_conversations` for inbox previews, name lookup and unread activity. Use `get_messages` for recent messages, history, search and pagination. A first name or word prefix can select one direct chat. When there are several matches, choose from the masked candidates before reading or drafting. Results are native JSON in `structuredContent.data`.

## How syncing works

```mermaid
flowchart LR
    A[ChatGPT] <-->|Private MCP tools| B[Owner-only relay]
    C[macOS app] <-->|Outbound HTTPS polling| B
    C -->|Read-only queries| D[(Local Messages history)]
    C -->|Name lookup| E[Contacts]
    C -.->|Optional replies| F[Messages app]
```

Messages on the Mac supplies the conversation history. The bridge runs at login, makes outbound requests, and fetches a bounded result when you ask. It needs no inbound port or public address on the Mac. The relay keeps a single encrypted foreground request slot. Monitored conversations use a separate encrypted queue.

**Requested content enters ChatGPT.** The relay also processes plaintext while handling a request. The local reader masks addresses and hides some sensitive texts, but it can miss private information. Draft tool results include exact recipient addresses even when ChatGPT confirms a recipient by name alone.

## Live conversations

Ask “Follow this conversation about my booking for 30 minutes. Alert me to each reply and ask me before sending anything.” A [conversation subscription](docs/tools.md#monitoring-an-ongoing-conversation) keeps a single position in the chat across sends. Use `mode: "once"` for one batch. Persistent monitoring continues until cancelled, even after live priority ends.

Register `reply.received` once with the chat ID and transport. For a monitor already created with `subscribe`, register its `data.event.arguments` containing the stable `subscription_id`. The host supplies the callback. For live support, use the event’s `data.cursor` to claim the batch and `data.message_id` to identify its first message. Handle pending messages in order and [acknowledge each fetched batch](docs/tools.md#handle-replies-before-housekeeping) after processing it. On request, stop collection and clear queued copies with `unsubscribe`.

Live support targets detection within three seconds. Choose 30 minutes with `live_support` or set `live_until` up to four hours ahead. An unread live batch can trigger one reminder after ten seconds. A running client can wait 15–30 seconds for a fallback check. [Latency diagnostics](docs/tools.md#live-support-and-timing) include per-stage p50 and p95 values. Phone arrival time is unavailable. Device sync and ChatGPT task scheduling can delay responses.

The bridge runs [one foreground device job at a time](docs/tools.md#concurrent-requests). Routine reads can wait up to four seconds for a free slot. Waiting for a reply leaves the slot available for sending.

## Get started

You need a Mac signed in to Messages, Python 3.11+, Xcode Command Line Tools, Node.js 24+, and access to a private ChatGPT Site with MCP, D1, runtime secrets and service access. Each installation has its own Site, account and credentials. The source here contains no hosted service or shared account.

Run the offline checks from the repository root.

```sh
./scripts/test.sh
```

Follow the [installation guide](docs/setup.md) to publish your own private relay, enroll the Mac and connect the ChatGPT plugin. The first check can verify permissions without retrieving any messages.

## Optional sending

Sending is off by default. Enable it on both the Mac and relay. Use `prepare_message` with an explicit transport, one destination and either text or a [selected upload](docs/tools.md#attachments).

By default, show the resolved recipients, transport and full text or file details and wait for approval of each draft. The user can [explicitly waive individual review](docs/tools.md#authorization-and-immutable-drafts) in this conversation for one verified destination, transport, purpose and bounded period or stopping condition. Monitoring alone never authorizes sending.

The Mac rechecks the account, route and recipients. For iMessage, confirm each group member. For [SMS](docs/setup.md#optional-sms), use a verified direct SMS chat, saved contact, full international number or four- to six-digit short code. SMS needs a verified account in Messages and an active paired iPhone with forwarding enabled. You can restrict sending to one five-digit code.

The immutable draft expires after three minutes. Call `send_message` with only its `draft_id`. Use `get_send_status` with that ID as `correlation_id` to [check the asynchronous receipt](docs/tools.md#submission-receipts). A status check can wait up to 20 seconds. Hosts can also register `send.status_changed` for linked chat replies. A queued job does not prove delivery. Never retry an uncertain send automatically. The bridge cannot verify what the person saw or approved in ChatGPT. Leave sending disabled if you need an independent approval step.

## Scope

- One active macOS user, one private relay and one enrolled Mac. The Mac must be awake, online and logged in.
- Reads include iMessage and SMS/MMS attachments. [File sends](docs/tools.md#attachments) support one file per draft, up to 8 MiB for iMessage or 1 MiB for MMS. Carrier support and lower limits may apply. Plain SMS carries text only.
- SMS verification can add a message ID to a receipt after the initial call. Keep the same chat subscription active across sends.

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
