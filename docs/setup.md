# Install the ChatGPT iMessage plugin

This installation has two parts. A private ChatGPT Site hosts the plugin and relay. One app runs under the macOS account that owns the Messages history. Keep the deployed Site and its source private even if you use a public fork of this repository.

## 1. Check prerequisites

- A Mac signed into Messages. Confirm the conversations you expect are visible there. Add any address books you want to use to the Mac’s Contacts app.
- Xcode Command Line Tools, Python 3.11 or newer at a stable path, and Node.js 24 or newer. Use a trusted Python installation outside any temporary virtual environment. There are no external Python or JavaScript packages to install.
- ChatGPT Sites access that supports a private Worker, MCP, a D1 database, runtime secrets and the Site’s service credential. You also need a way to transfer those values privately to the Mac. Without these features, you can still run the offline suite. Do not expose this Worker directly to the internet.

Run `./scripts/test.sh` from the repository root. On macOS this includes Swift interoperability tests and a disposable signed build. It never launches the installed app.

## 2. Create the private Site

Use the Sites publishing workflow with a new **owner-only** project. Choose **iMessage** as the plugin name. A suggested description is “Sync iMessage and SMS/MMS, open attachments and watch for replies. Check recent messages, search threads and review outgoing iMessages or SMS when enabled.”

1. Use the contents of [relay/](../relay) as the Site source root. Copy the hidden `.openai` directory too. Preserve the project ID assigned by Sites.
2. In the private project, use `.openai/hosting.example.json` as a guide for `.openai/hosting.json`. Set `project_id` to the assigned value, `capabilities` to `["mcp"]`, `d1` to `"DB"` and `r2` to `null`. Omit `static`. Keep the actual manifest in the private Site source only. If copying ignore rules, check that Sites can track this manifest.
3. Run the following from that private project root.

```sh
npm test
npm run build
```

4. Publish the Worker from `dist/server/index.js` with the hosting manifest and all D1 migrations in `dist/drizzle/`. Confirm the `DB` binding has `bridge_mailbox`, `bridge_poll_guard`, `bridge_watches`, `reply_subscriptions`, `conversation_streams`, `reply_batches`, `sms_receipts`, `message_drafts`, `observed_replies`, `receipt_listeners` and `receipt_notifications`. Sites supplies the authentication layer and creates the private plugin from the MCP capability.
5. Leave the relay secrets unset for this first publication. Sign in as the owner and visit `/setup` on the published origin. Save the returned `owner` value privately. It is scoped to this Site. The unconfigured relay advertises no tools. If the route is unavailable, check the audience and login before proceeding.

## 3. Pair the relay and Mac

Give every installation a new key. Keep the following values in a trusted password or secret manager. Never put them in a prompt, CLI arguments, source files, URLs or issue reports.

| Value | How to obtain it | Where it goes |
| --- | --- | --- |
| `BRIDGE_OWNER` | Exact owner string from `/setup` | Site runtime secret and Mac enrollment |
| `BRIDGE_DEVICE` | Fresh JSON object with a lowercase UUID in `device` and 32 random bytes encoded as standard padded Base64 in `key` | Site runtime secret as a single JSON string, and the same two fields on the Mac |
| Site service token | Private Site management result `get_site` → `siwc_bypass_bearer_token` for this exact Site | Mac Keychain only |
| `BRIDGE_ALLOW_SEND` | Leave unset initially | Optional Site runtime setting |
| `BRIDGE_ALLOW_SMS` or `BRIDGE_SMS_SHORT_CODE` | Leave both unset initially | Optional Site runtime settings for [SMS](#optional-sms) |

`./scripts/bridge generate-device` writes a fresh device record only to a pipe. A trusted provisioning process can capture it in memory with the following Python code, store the record in a secret manager and use it for both steps. Avoid printing the returned object.

```python
import json
import subprocess

device = json.loads(subprocess.check_output(["./scripts/bridge", "generate-device"]))
```

Use the native Sites secret controls to set `BRIDGE_OWNER` and `BRIDGE_DEVICE`. Publish again to refresh the tool list. The `/setup` route now rejects requests. The relay exposes reading, attachments and conversation monitoring without sending. Keep access restricted to the owner. If your Site does not provide the service credential, stop at this step. The Mac cannot poll using your browser login.

## 4. Install the app

Run these commands on the Mac with your Messages account, from the repository root, without `sudo`. Substitute the exact published HTTPS origin, including any workspace subdomain. Omit a trailing slash, port or path.

```sh
./scripts/bridge install https://your-site.your-workspace.chatgpt.site
```

Use the actual lowercase host name. The installer compiles and signs `~/Applications/ChatGPT iMessage Bridge.app` locally. It binds the app to this Mac, user, origin and Python path. The signature is ad hoc. Do not distribute the installed bundle.

1. In **System Settings → Privacy & Security → Full Disk Access**, add the installed app. This broad macOS permission allows the bridge to open Messages history. Grant it only after reviewing the code.
2. Run `./scripts/bridge permissions`. Allow access to Contacts for name resolution. If you enabled sending, open Messages and approve the additional Automation prompt.
3. Run `./scripts/bridge enroll`. Verify the displayed origin, then enter the device JSON, owner string and service token in the hidden local prompts. This creates a Keychain item for the origin. It refuses to overwrite an existing item.

A private provisioning process running locally can instead pass a single record through a pipe. In this example `origin`, `owner` and `service_token` come from the trusted Site management session and `device` is the object from step 3.

```python
record = dict(device, origin=origin, owner=owner, token=service_token)
subprocess.run(["./scripts/bridge", "enroll", "--stdin"],
               input=json.dumps(record).encode(), check=True)
```

## 5. Start and verify

```sh
./scripts/bridge status
./scripts/bridge start
```

The local check reports enrollment, login job state and permission flags. Expect `read_access` to be true, `contacts_access` to be true for names and `writes_enabled` to be false for read-only mode. The login job starts now and after subsequent sign-ins. It keeps the system from idle sleep while running. A restart still requires login. Explicit sleep, logout, account switching or loss of network can interrupt access.

In ChatGPT, connect the private iMessage plugin created for the Site. Check **Plugins → Personal → Created by you** if you need to install it. Start a fresh conversation with the same account on your phone or computer.

- Ask “Check the iMessage connection without reading my messages.” This runs `connection_status` against the Mac and checks the database schema without selecting messages.
- When ready to share a result with ChatGPT, ask “Check my last iMessage.” If ChatGPT does not select the plugin automatically, select it in the tools menu.
- For a conversation, try “Show the last five texts with Alex, including my replies.”

## Upgrading an existing installation

Run `./scripts/test.sh` from this checkout. Finish any pending send or review before stopping the bridge. Preserve the private project ID, hosting manifest, secrets, D1 database and Keychain enrollment.

1. Update the private Site source from `relay/`. Run `npm test` and `npm run build`. Publish with **all** migrations in `dist/drizzle/` in order, keeping earlier applied migrations intact. After `0003_conversations.sql`, apply `0004_unified.sql` and then `0005_support.sql`. Check for `message_drafts`, `observed_replies`, `receipt_listeners` and `receipt_notifications` in `DB` and the new monitoring and timing columns on `conversation_streams` and `reply_batches`. Preserve the original receipt table and queued replies.

2. If the Mac already runs the previous release with persistent chat monitoring and SMS verification, keep the signed app and its enrollment. This release changes the relay interface and database. Rebuilding the same Mac app can invalidate privacy grants.
3. For an older reader, stop the job with `./scripts/bridge stop`. Keep a private backup of the previous app outside `~/Applications/ChatGPT iMessage Bridge.app`. Repeat the [install command](#4-install-the-app) with the same origin and [sending options](#optional-sms). Recheck Full Disk Access, run `./scripts/bridge permissions` and renew any Contacts, Automation and Keychain approvals. Check `./scripts/bridge status` before `./scripts/bridge start`.

4. Open a fresh ChatGPT session. Verify `connection_status`, the [shared tool list](tools.md) and the `reply.received` event. With sending enabled, also check for `send.status_changed`. Expect eight tools in read-only mode and 11 with sending enabled. No send or live subscription is needed for this check.

Update existing notification tasks to use `reply.received`. Register the selected chat and transport directly if the host supports this. Otherwise pass `data.event.arguments` from `subscribe` unchanged. It contains the stable `subscription_id`. Preserve each existing chat position, verify registration and retire duplicate tasks. Replace temporary watches only after checking for unhandled replies. See [monitoring and migration](tools.md#monitoring-an-ongoing-conversation).

## Enable replies later

Read [the review rules](tools.md#reviewing-a-send) first. Open Messages and use one connected iMessage account. Stop the job, move the existing app to Trash, then repeat the install command with `--allow-send`. Keep the same origin and Keychain enrollment. Recheck Full Disk Access, run `./scripts/bridge permissions` and allow Automation for Messages. Recheck status and start the job. Set `BRIDGE_ALLOW_SEND` to the exact string `1` and republish the private Site. The plugin should now expose `prepare_message`, `send_message` and `get_send_status`.

For a safe check, ask ChatGPT to prepare a draft for a known contact and **leave it unsent**. Try a partial first name. For a unique match, expect the saved name from Contacts and the complete message in the confirmation. The tool result still contains the exact address. The draft expires automatically after three minutes. To turn sending off, remove the relay setting, republish, and reinstall locally without `--allow-send`.

## Optional SMS

The read tools support SMS synced to Messages even when sending is off. Ask for SMS explicitly. To send SMS, use an active paired iPhone with Text Message Forwarding enabled for this Mac. Messages must have one connected SMS account that the bridge can verify.

Choose one mode. Follow the reply installation steps above, using the flags below. Keep `BRIDGE_ALLOW_SEND` set to the string `1` and set only the corresponding SMS setting on the private Site. Republish after making changes.

| Destinations | Mac install flags | Additional Site setting |
| --- | --- | --- |
| Direct SMS chat, saved contact, full international number or four- to six-digit short code | `--allow-send --allow-sms` | `BRIDGE_ALLOW_SMS` set to `1` |
| One five-digit short code only | `--allow-send --sms-short-code CODE` | `BRIDGE_SMS_SHORT_CODE` set to the same five ASCII digits as a string, including any leading zeros |
| Send iMessages only | `--allow-send` | Both SMS settings unset |

For SMS by `chat_id`, update both the relay and Mac reader. Only direct chats with verifiable SMS history qualify.

To upgrade from one code to general SMS, update both the app and relay source, reinstall with `--allow-send --allow-sms` and replace `BRIDGE_SMS_SHORT_CODE` with `BRIDGE_ALLOW_SMS=1`. If the host retains a removed binding, set `BRIDGE_SMS_SHORT_CODE` to the literal string `off` to clear the old restriction. This setting alone never enables SMS. Combining active modes disables SMS. Each side checks the destination independently. Never edit the signed bundle in place.

In a fresh chat, ask ChatGPT to [prepare an SMS](tools.md#reviewing-an-sms) and leave it unsent. For example, “Draft an SMS to Alex saying I’ll be there at six. Leave it unsent.” For a restricted installation, supply the configured code instead. Verify the message type, destination and complete text. A draft cannot verify carrier delivery.

## Upgrade, revoke or remove

| Task | Steps |
| --- | --- |
| Pause | `./scripts/bridge stop` unloads the job and removes its login entry. Run `./scripts/bridge start` to resume. |
| Upgrade | Follow the [relay migration and signed app renewal steps](#upgrading-an-existing-installation). |
| Rotate credentials or change Site | Stop the old job and run `./scripts/bridge forget` while the old app is present. Revoke the old secrets on the Site. Create fresh credentials and enroll again. Reinstall before enrollment if the origin changed. |
| Remove | Stop and forget, disconnect the plugin, remove the private Site or its credentials, revoke macOS privacy grants and move the app to Trash. This leaves Messages history alone. |

## Troubleshooting

- **No tools** — Verify both runtime secrets, `DB`, all migrations, private access and the `mcp` capability. Republish after configuration changes.
- **Missing reply notifications** — Check [conversation timing and registration](tools.md#troubleshooting-conversation-notifications) for both persistent and one-shot monitoring. The relay accepts the [ChatGPT connector callback host](https://github.com/modelcontextprotocol/ext-events/issues/8) `connectors.api.openai.com` and the existing hosts `chatgpt.com` and `api.openai.com`. Each host must match exactly over HTTPS on port 443. Never paste a callback URL or signing secret into a chat or issue.
- **Messages unavailable** — Check `./scripts/bridge status`, the active desktop account, network, clock and exact Site origin. One foreground device request can be active at a time. Repeat a read after the previous request ends.
- **Names missing** — Check the contact in the Mac’s Contacts app and grant full Contacts access. Ambiguous or incomplete matches can remain masked.
- **Sending blocked** — Check both opt-ins, Messages, Automation and the conversation’s participants. A changed route requires a new draft and review. After a timeout or uncertain outcome, inspect Messages before taking further action.
