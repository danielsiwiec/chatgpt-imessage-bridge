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

## Optional sending

Both the relay and Mac must opt in. Messages automation uses a fixed script with arguments and checks that the account, route, recipients and draft still match. This limits changes and repeat attempts. It cannot prove that ChatGPT showed the draft to a person. Leave the feature disabled if you require independent human authorization.

SMS requires the same five-digit short code in the signed Mac app and the relay. The code is visible in the install arguments, app resources and draft. Use only a destination you trust. The bridge requires a verified SMS account in Messages and an active paired iPhone with forwarding. It does not read SMS or send SMS to contacts or groups. Review the SMS label, every digit and the exact text before confirming. Never retry an uncertain send.

## Responding to an exposure

1. Run `./scripts/bridge stop` on the Mac and disable access to the private Site.
2. Remove the relay credentials and revoke the Site service token through the hosting platform. If the host cannot revoke that token independently, retire the compromised Site.
3. Run `./scripts/bridge forget` before removing the app. Generate a fresh device record before enrolling again.
4. Review Messages and relevant account activity for unexpected actions. Check any uncertain send manually.

Please report vulnerabilities privately to the repository owner. Do not attach real message bodies, contact details, database files, Site identifiers, app bundles, credentials, logs or screenshots to public issues. Use synthetic data to demonstrate the problem.
