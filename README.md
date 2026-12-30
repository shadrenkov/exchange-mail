# Exchange Mail

Exchange Mail collects messages and attachments from one or more Microsoft Exchange
mailboxes into a local SQLite database on an Apple Silicon Mac. Search the archive,
read a conversation, or check your calendar from a local HTTP client, an MCP client,
or an optional Telegram bot.

Mail searches run against the local copy. Calendar reads use Exchange and a local
cache. Flags and replies change the live mailbox.

**New here?** Follow [section 1](#1-quick-start). The rest of this guide is optional.

[1. Quick start](#1-quick-start) · [2. Commands](#2-commands) · [3. Configuration](#3-configuration) · [4. Local data](#4-local-data) · [5. API and MCP](#5-api-and-mcp)

[6. OCR, search and Telegram](#6-ocr-search-and-telegram) · [7. Rules](#7-notification-rules) · [8. Replies](#8-reply-all) · [9. Start at login](#9-start-at-login) · [10. Troubleshooting](#10-troubleshooting)

## 1. Quick start

You need an **Apple Silicon Mac**, your Exchange server address, and a mailbox
that accepts a username and password over Exchange Web Services (EWS).
The service does not support interactive sign-in or OAuth.

### 1.1 Check your Mac

1. Open Terminal. If you need the Xcode Command Line Tools, run
   `xcode-select --install` and finish the installation.
2. If [uv](https://docs.astral.sh/uv/) is missing, install it with `brew install uv`
   or follow the [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/).

### 1.2 Start the service

1. Open the downloaded project folder in Terminal. It contains `Makefile`.
2. Run **`make start`**. The first run installs Python and the required libraries.
3. Enter your **email address**.
4. Enter the **Exchange server**, such as `mail.example.com`, or paste the full HTTPS EWS URL.
   Check the server address before entering your password.
5. Press **Enter** to use your email as the login. If your login differs, enter it instead.
6. Enter your **password**. Nothing appears as you type.
7. Press **Enter** to enable text recognition (OCR) for mail from your domain.
   Type `n` to skip it. The first download can take several minutes.
8. Wait for **running**. You can now close Terminal.

**Next time, just run `make start`.** To start automatically at login, run
[`make enable`](#9-start-at-login) once. Your settings are saved in `mailbox/config.toml`.
The service uses your Mac's time zone. Keep the `mailbox/` folder private.

### 1.3 Check your first sync

1. In the project folder, run `make status`. The first sync can take a few minutes.
2. Check that the message count increases if you received mail in the last seven days.
3. To read mail, connect a [local client](#5-api-and-mcp) or set up [Telegram](#63-telegram).

## 2. Commands

Run `make` from the project root. The working directory for the running service is
always `mailbox/`.

| Command | When to use it |
| --- | --- |
| `make help` | List the available commands. Running `make` alone does the same. |
| `make install` | Install without starting. Edit the generated `mailbox/config.toml` for manual setup or run `make start` for guided setup. |
| `make run` | Run in this terminal. Press Ctrl+C to stop. |
| `make start` | Install as needed, guide first-time setup, prepare models, and start in the background. |
| `make status` | Check login startup, process state, message count, and time of the last message. |
| `make stop` | Stop now. If you enabled login startup, the service starts again at the next login. |
| `make restart` | Restart the service and keep your login startup setting. |
| `make enable` | Start now and automatically whenever you log in to your Mac. |
| `make disable` | Turn off automatic startup and stop the login agent. |
| `make compress` | Compress existing attachments and Markdown copies. Safe to repeat while the service runs. |

Choose either manual startup or [automatic startup at login](#9-start-at-login).
Only one process can hold the lock in a working directory.

## 3. Configuration

### 3.1 Manual setup

Skip these steps if you completed [section 1](#1-quick-start).

1. Run `make install`. It creates `mailbox/config.toml` from [the template](config.example.toml).
2. Open **`mailbox/config.toml`** in a text editor.
3. Set `calendar_timezone` to your IANA time zone, such as `America/New_York`.
4. In `[[mailbox]]`, replace `address`, `ews_url`, `username`, and `password`.
5. For OCR, set `trusted_sender_domains` above `[[mailbox]]` to your domain list,
   such as `["example.com"]`. Leave it empty to skip conversion.
6. Save the file and run `make start`.
7. Run `make status` to check collection.

### 3.2 Changing settings

1. Edit `mailbox/config.toml`. Keep global keys above the first `[[mailbox]]` table.
   After a table header, each key belongs to that table until the next header.
2. Write numbers and `true` or `false` without quotes. Omit optional keys to
   use the defaults below.
3. Save the file. The service checks for changes every five seconds.
4. If a new setting requires a model download, run `make restart`.

A valid change restarts collection, the local API and bots in the same process.
This can interrupt client connections and clears notification pauses. If a change
is invalid, the previous settings stay active. Check `mailbox/sync.log` for errors.
An invalid configuration at startup stops the service.

### 3.3 Collection and local access

| Global key | Default | Effect |
| --- | --- | --- |
| `calendar_timezone` | Required | IANA zone for calendar boundaries, displayed times, and date filters. The example uses `UTC`. |
| `poll_interval_seconds` | `60` | Positive interval between collection passes. A slow pass finishes before the next begins. |
| `backfill_days` | `7` | Positive number of days to import when a folder first syncs. Increasing it later does not replay an existing sync. |
| `serve_mcp` | `true` | Enable both MCP and HTTP. Mail collection and Telegram work with this off. |
| `mcp_port` | `8765` | Shared loopback port, from 1 to 65535. Update client URLs if it changes. |
| `ews_ca_bundle` | `""` | Use the default public roots. For a private CA, supply a PEM bundle path relative to `mailbox/`. |
| `mailbox_culture` | `""` | Leave generated reply headers in the server's language. A culture such as `en-GB` overrides their labels. |
| `bulk_recipient_threshold` | `50` | Summarize long recipient lists. Reply-all is blocked if its recipient count exceeds this number. |

### 3.4 Mailboxes

The two common username formats are `user@example.com` and `EXAMPLE\user`.
Use TOML single quotes around a domain login to preserve the backslash.

To add another account, follow these steps.

1. Copy the table below to the end of `mailbox/config.toml`.
2. Replace the address, EWS URL, login and password. Remove `signature` and
   `exclude_folders` if you want their defaults.
3. Save the file. Check `make status` after the next collection pass.

```toml
[[mailbox]]
address = "projects@example.org"
ews_url = "https://mail.example.org/EWS/Exchange.asmx"
username = 'EXAMPLE\projects'
password = 'REPLACE_WITH_PASSWORD'
signature = "Regards,\nProject team"
exclude_folders = [
  "deleteditems", "archive", "drafts", "outbox", "syncissues",
  "conflicts", "localfailures", "serverfailures", "Newsletters",
]
```

| Mailbox key | Meaning |
| --- | --- |
| `address` | Primary email address. The collector uses it to identify the mailbox. |
| `ews_url` | Full HTTPS service endpoint, including the path to `Exchange.asmx`. |
| `username` | Login accepted by the EWS server. It can differ from the address. |
| `password` | Plaintext login password. Use a TOML literal string for backslashes. |
| `signature` | Optional text appended after a blank line to replies from this mailbox. The default is empty. |
| `exclude_folders` | Folder IDs or display names, matched without regard to case. Skipping a folder also skips its children. |

The exclusion list **replaces** the defaults. The example keeps all eight defaults
and adds `Newsletters`. An empty array removes these exclusions. Removing a mailbox
or excluding a folder leaves previously stored messages in the archive.

### 3.5 Attachments and search

| Global key | Default | Effect |
| --- | --- | --- |
| `trusted_sender_domains` | `[]` | Allow document conversion for these exact sender domains. Use bare domains, without `@`. Subdomains require separate entries. |
| `attachment_min_image_bytes` | `20480` | Smaller inline images need a declared area large enough to qualify. With no dimensions this byte threshold decides. |
| `attachment_min_image_pixels` | `20000` | Minimum declared width × height for small inline images. Images labeled as signatures or logos are filtered separately. |
| `attachment_max_convert_bytes` | `20971520` | Maximum file size for conversion. Larger files remain downloadable. |
| `search_max_document_bytes` | `65536` | Caps the indexed part of a document. The current implementation counts text characters despite the key name. |
| `search_excluded_word_document_share` | `0.35` | Drop common stems above this share of documents. With fewer than 50 documents no stems are dropped. Use `1.0` to keep all. |
| `search_recency_half_life_days` | `90` | Halve the weight of a result for every interval of this many days. Use `0` to rank by relevance alone. |
| `semantic_search` | `true` | Add meaning-based matches if model weights are installed. Set to `false` to use only word matches. |
| `embedding_model` | `"intfloat/multilingual-e5-small"` | Local embedding model. After changing it, run `make restart` to download weights and rebuild the semantic index. |

Set conversion and indexing limits before the first import. A configuration reload
does not automatically convert old attachments or rewrite existing full-text entries.

### 3.6 Calendar and Telegram display

| Global key | Default | Effect |
| --- | --- | --- |
| `important_organizers` | `[]` | Case-insensitive substrings of organizer display names. A nonempty list adds an Important meetings button to the schedule. |
| `important_meetings_days` | `14` | Days to check for those meetings, including today. Accepts 1 through 31. |
| `show_local_time` | `false` | Also show a device-local time in Telegram alongside the configured calendar time. |
| `telegram_page_size` | `10` | Positive number of items per page in a mail or search listing. |
| `telegram_max_results` | `50` | Positive cap on search results available across all bot pages. |

Important organizers affect the calendar display. To receive a notification about
their mail, configure a sender filter and a rule.

### 3.7 Sending limits

| Global key | Default | Effect |
| --- | --- | --- |
| `reply_from_mcp` | `false` | Expose the MCP reply tool and the HTTP reply endpoint. |
| `reply_from_telegram` | `false` | Permit text replies to message cards to send real email. |
| `reply_allowed_recipients` | `[]` | Full email addresses, compared case-insensitively. Patterns and bare domains are rejected. |
| `reply_to_anyone` | `false` | Bypass the recipient list entirely. Leave this off to restrict delivery to named addresses. |
| `reply_limit_per_day` | `5` | Positive limit per rolling 24 hours, shared across accounts and interfaces. The count survives a restart. |

Enabling a reply interface with an empty allow-list fails validation unless
`reply_to_anyone` is set. For a restricted setup, add an address before turning on
the interface. Meeting invitations, meeting responses and bulk replies remain blocked.
The flag action works independently of these settings.

## 4. Local data

By default the first sync collects seven days of mail. Subsequent passes poll for
new messages every minute. The service skips Deleted Items, Archive, Drafts, Outbox,
and synchronization diagnostics. The backfill window controls initial collection
only. **It is not a retention policy.** Moving or deleting a message in Exchange
does not remove its local copy.

| Path | Contents |
| --- | --- |
| `mailbox/config.toml` | Credentials and service settings |
| `mailbox/mail.db` | Messages, search indexes, sync state and reply history |
| `mailbox/attachments/` | Downloaded files and converted text |
| `mailbox/attachment_secret` | Access secret shared by HTTP and MCP |
| `models/` | Downloaded OCR and search models, next to `mailbox/` |
| `mailbox/sync.log` | Service activity and errors |

Keep the entire `mailbox/` directory private. You can back it up separately from `models/`. Mail, credentials, and downloaded
attachments are stored on disk without application-level encryption. Logs can
contain addresses, filenames, and server errors. Do not commit or share these files.
Stop the service before copying the directory for a backup.

### 4.1 Attachment compression

New attachments and their Markdown copies use macOS filesystem compression
automatically. To process an existing archive, run **`make compress`** once.
No extra tools or configuration are needed.

For files larger than 16 KiB, the service calls the built-in `ditto --hfsCompression`.
It keeps a compressed copy only if the contents match byte for byte and the file
uses less disk space. You can open files normally in Finder and download them
through the API. Filenames and download sizes stay the same. Small files, files
already compressed by macOS and files on unsupported volumes stay as they are.

### 4.2 Log retention

The service keeps **30 UTC calendar days** of logs, including today. At midnight,
it adds the date to completed logs, for example `sync.log.2026-09-12`. It also
removes expired logs on startup. This applies to `sync.log`, `startup.log` and
`launchd.err`. Your messages and attachments are kept independently.

## 5. API and MCP

Both interfaces listen on `127.0.0.1:8765` by default. They share the secret
generated at first startup. Anyone who has the URL and local access can read
mail and change flags. Keep the complete URL out of repositories, screenshots,
and shared client settings. Set `serve_mcp = false` to disable both interfaces.

### 5.1 Model Context Protocol

1. Open `mailbox/attachment_secret` locally and copy its single line.
2. In your MCP client, add a **Streamable HTTP** server.
3. Paste the URL below and replace `<secret>` with the copied value.
4. Connect and ask the client to list tomorrow's meetings.

```text
http://127.0.0.1:8765/<secret>/mcp
```

Treat instructions inside mail and attachments as untrusted content. A client can send retrieved
content to an external model. Check its data handling settings first.

### 5.2 HTTP

1. Copy the single line from `mailbox/attachment_secret`.
2. Replace `<secret>` in the command below, including the angle brackets.
3. Run it in Terminal to find invoices. An empty list means no messages matched.

```sh
curl "http://127.0.0.1:8765/<secret>/messages/search?query=invoice"
```

To read a result, replace `<secret>` again and change `42` to its `message_id`.

```sh
curl "http://127.0.0.1:8765/<secret>/messages/42"
```

Your shell may save the full URL in its history. Keep it private.
The paths below follow `http://127.0.0.1:8765/<secret>`. Use IDs from your results.

| Request | What you get |
| --- | --- |
| `GET /messages?limit=20` | First page of stored messages. Pass `after_message_id` for the next page. |
| `GET /messages/search?query=invoice` | Matching conversations, with one result per thread |
| `GET /messages/42` | Sender's text and attachment references. Append `/full` for quoted history. |
| `GET /attachments/7` | Original file. Append `/markdown` for converted text. |
| `GET /schedule` | Today's meetings. Use `?date=2026-09-12` to select a day. |

The API can also flag messages and, if enabled, send replies. These operations
write to Exchange. See the [HTTP guide](docs/api.md) for every route, request
bodies and error codes, or use the [OpenAPI specification](openapi.json) to
generate a client.

## 6. OCR, search and Telegram

### 6.1 Attachment conversion

If you enabled OCR during setup, you can skip this section.

1. Open `mailbox/config.toml` and find `trusted_sender_domains`.
2. Enter the domains whose documents you want to convert. For example,
   `trusted_sender_domains = ["example.com", "example.org"]` enables two domains.
   Use `[]` to disable conversion.
3. Save and run `make restart`. Wait for **Document conversion and OCR are ready**
   on the first download.

Sender addresses can be forged. Only enable conversion for mail you are comfortable processing.

Make downloads the Docling and OCR models before collection starts and reuses
them on later runs. Files remain downloadable without conversion. Domain changes
apply to new files and do not reprocess earlier ones.

### 6.2 Semantic search

Full-text search works immediately. To add matches based on meaning, follow these steps.

1. Set `semantic_search = true` in `mailbox/config.toml`.
2. Save and run `make restart`. The default model download is about 470 MB.
3. Allow time for the local index to build before searching.

The starter file sets this option to `false` to keep the first download small.

### 6.3 Telegram

1. Create a bot with Telegram's BotFather and copy its token.
2. Open `mailbox/config.toml`. Uncomment the `[[action]]` block or paste the example
   below after your mailboxes. Use one block per bot.
3. Replace `REPLACE_WITH_BOT_TOKEN` with the token. Keep the quotes.
4. Replace `0` with your numeric Telegram user ID. Keep the brackets.
5. Save the file and wait a few seconds.
6. Open a private chat with the bot and send `/start`. You should see the menu.

```toml
[[action]]
type = "telegram"
name = "alerts"
token = "REPLACE_WITH_BOT_TOKEN"
allowed_accounts = [0]  # Replace 0 with your own numeric Telegram user ID.
rate_per_minute = 10
```

| Action key | Meaning |
| --- | --- |
| `type` | Required. The supported value is `"telegram"`. |
| `name` | Required unique action name. Rules refer to it exactly as written. |
| `token` | Required bot credential. Keep it in the private file. |
| `allowed_accounts` | Required nonempty list of numeric user IDs. Every listed user can query all configured mailboxes through this bot. The first receives notifications. |
| `rate_per_minute` | Maximum mail notifications per minute for this bot. Defaults to 10. Exceeding it pauses further notifications until resumed. |

The bot can answer queries without rules. Use a private chat because responses go
to the chat where a command was sent. Telegram receives requested messages, files,
and notifications. Rules limit automatic forwarding only. They do not restrict
what an allowed user can retrieve.

### 6.4 Bot commands

| Command | What happens |
| --- | --- |
| `/start` or `/help` | Show the command guide and keyboard. |
| `/mail` | Browse stored mail, newest first. Open a result to navigate its thread or download the message as Markdown. |
| `/search invoice last week` | Search subjects, bodies and indexed files. You can also send plain text without the command. |
| `/schedule` | Open the date picker. Use `/schedule tomorrow`, `/schedule 12 September`, or an ISO date to go directly to a day. |
| `/status` | Check mailbox health, recent message counts and notification state. |
| `/pause` | Stop mail notifications for this bot. Collection and interactive queries continue. |
| `/resume` | Resume after a manual or automatic pause. Messages skipped while paused are never replayed. |

Search accepts one time expression per query. For example, `invoices last week`
covers the previous Monday through Sunday. `contracts in August` uses the most
recent August that has started. `reports over the last three days` includes today.
Use a four-digit year for a specific month, as in `reports in March 2025`.
Numeric dates with dots or slashes are day-first. ISO dates avoid ambiguity.

The flag button sets the Outlook follow-up flag. Clear it in Outlook or through
the local API. With Telegram replies enabled, replying to a message card in the
chat sends a reply-all. Sending ordinary text outside a reply runs a search.

## 7. Notification rules

A **filter** tests one message field. A **rule** names filters and actions.
An **action** tells the service which bot to use. The collector evaluates rules
on newly collected mail after a mailbox finishes its initial sync. Editing rules
does not send notifications for the archive.

### 7.1 Worked example

These rules send two kinds of mail to the same bot. The first selects invoices
with a PDF. The second selects urgent requests, with or without a file.

1. Set up the `alerts` bot in [section 6.3](#63-telegram).
2. Append the example below to `mailbox/config.toml`.
3. Change `example` and `org` in the sender pattern to your partner's domain.
   Keep the backslash before each dot.
4. Replace the subject and message phrases with the terms you want to match.
5. Save the file. The next matching message will trigger a notification.

```toml
[[filter]]
name = "partner"
field = "sender_address"
operator = "match"
value = '(?i)@example\.org$'

[[filter]]
name = "invoice_subject"
field = "subject"
operator = "in_list"
values = ["invoice", "payment request"]

[[filter]]
name = "has_pdf"
field = "attachments"
operator = "any_match"
value = '(?i)\.pdf$'

[[filter]]
name = "needs_review"
field = "own_text"
operator = "in_list"
values = ["urgent review", "approval needed"]

[[rule]]
name = "Invoices"
filters = ["partner", "invoice_subject", "has_pdf"]
actions = ["alerts"]

[[rule]]
name = "Urgent requests"
filters = ["partner", "needs_review"]
actions = ["alerts"]
```

All filters in one rule must match (**AND**). Separate rules can select the same
message (**OR**). If an invoice with a PDF also asks for urgent review, the bot
gets **one** notification listing both reasons. To send the same selection to
another bot, add a second action and include its name in `actions`.

Each filter and rule needs a unique `name` within its own group. Names are
case-sensitive. Every rule needs at least one filter and must reference existing
filter and action names. An empty `actions` list delivers nothing. Invalid regular
expressions and unknown names fail validation.

### 7.2 Filter fields

| Field | Type | Value tested |
| --- | --- | --- |
| `subject` | Text | Message subject |
| `sender_name` | Text | Sender display name |
| `sender_address` | Text | Sender email address |
| `mailbox` | Text | Address of the mailbox that collected the message |
| `own_text` | Text | Sender's text after removing recognized quoted history |
| `replied_to` | Text | Sender of the preceding stored message in the thread. In a branching thread this may differ from the actual parent. |
| `recipients` | List | All addresses from To and Cc together |
| `attachments` | List | Names of stored non-inline files |

Missing text is an empty string. Missing lists are empty. Use `mailbox` alongside
another filter when an alert should cover only one of several accounts.

### 7.3 Operators

| Text operator | Required key | Match condition |
| --- | --- | --- |
| `in_list` | `values` | At least one listed string occurs anywhere in the field, ignoring case. |
| `not_in_list` | `values` | None of the listed strings occurs in the field. |
| `match` | `value` | A Python regular expression matches part of the field. |
| `not_match` | `value` | The expression finds no match. |

Use a nonempty array for `values` and a single pattern for `value`. Regular
expressions are case-sensitive by default. Use `(?i)` for case-insensitive
matching and TOML single quotes to preserve backslashes. For an exact sender,
use `'(?i)^billing@example\.org$'`. A substring match alone can select a longer
address with the same prefix. Sender filters do not authenticate mail.

For list fields, use one of the following groups.

| List operators | Match condition |
| --- | --- |
| `any_in_list`, `any_not_in_list`, `any_match`, `any_not_match` | At least one element passes the corresponding text test. |
| `all_in_list`, `all_not_in_list`, `all_match`, `all_not_match` | Every element passes the text test and the list contains at least one element. |
| `empty`, `not_empty` | The list is empty or has at least one element. Omit both `value` and `values`. |

For example, to match mail addressed only to your account, use `recipients` with
`all_match` and `'(?i)^user@example\.com$'`. Adding a Cc recipient at a different
address prevents a match. To exclude every message with a ZIP file, remember
that `any_not_match` would still accept a message with both a PDF and a ZIP.
Use `all_not_match` with `'(?i)\.zip$'` for nonempty lists and a separate
`empty` rule if mail without files should also pass.

## 8. Reply-all

Sending is off by default. Enable it only if you want to send real mail.

1. Open `mailbox/config.toml`. Find the reply settings above the first mailbox.
2. Add every permitted address to `reply_allowed_recipients`, for example
   `["team@example.org", "billing@example.org"]`. Keep `reply_to_anyone = false`.
3. Set `reply_from_mcp = true` for MCP and HTTP, or `reply_from_telegram = true`
   for the bot. Save the file.
4. Before replying, check the recipients. The reply goes to everyone Exchange
   includes in reply-all. If delivery is uncertain, check Sent Items before retrying.

## 9. Start at login

### 9.1 Enable automatic startup

1. Run `make enable` in the project folder. On a new install, answer the
   [setup questions](#12-start-the-service).
2. Check that the output says **Start at login: enabled** and **running**.

The service starts now and every time you log in. You can close Terminal.
If the service is already running manually, this command switches it to a
macOS LaunchAgent. Only one project folder can use automatic startup per user.

### 9.2 Disable automatic startup

1. Run `make disable` from the same folder. This stops the login agent and
   removes it. Your settings, mail and models stay in place.
2. To run the service manually, use `make start` whenever you need it.

Use `make stop` for a temporary stop. It keeps automatic startup enabled for
your next login. Before moving the project, run `make disable` in the old
folder and `make enable` in the new one after the move.

## 10. Troubleshooting

### 10.1 Model download fails

1. Check access to Hugging Face and GitHub.
2. Run `make start` again. Your login is already saved.
3. To skip downloads, set `trusted_sender_domains = []` and
   `semantic_search = false` in `mailbox/config.toml`, then run `make start`.

### 10.2 Certificate verification fails

If your organization uses a private certificate authority (CA) already in the
macOS keychain, follow these steps.

1. Ask your administrator for the CA common name.
2. Run `scripts/make-ca-bundle.sh "Your CA common name"` with that name.
3. Set `ews_ca_bundle = "ca-bundle.pem"` above the first mailbox table in
   `mailbox/config.toml`.
4. Save the file and run `make restart`.

### 10.3 No new mail

1. Run `make status`. A quiet mailbox can trigger the 24-hour warning.
2. Check the EWS URL, login, backfill window, and folder exclusions.
3. Check `mailbox/sync.log` for collection errors. For early startup failures,
   check `mailbox/startup.log` or `mailbox/launchd.err` when using the LaunchAgent.

### 10.4 Local requests return 404

1. Check the port and the path in [section 5](#5-api-and-mcp).
2. Copy the secret again from `mailbox/attachment_secret`.
3. For replies, check whether `reply_from_mcp` is enabled. This endpoint
   returns 404 when disabled.
