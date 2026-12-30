# HTTP API

The [OpenAPI specification](../openapi.json) describes request parameters and response fields.
The API shares its port, access secret and mailbox permissions with the MCP server.

## Read mail

Start the service with `make start`. In each command, replace `<secret>` with
the single line from `mailbox/attachment_secret`. If you changed the port, replace
`8765` too. Keep the full URL private. Your shell may save it in its history.

List the first 20 messages.

```sh
curl "http://127.0.0.1:8765/<secret>/messages?limit=20"
```

Search for invoices.

```sh
curl "http://127.0.0.1:8765/<secret>/messages/search?query=invoice"
```

Read a message. Replace `42` with a `message_id` from your results.

```sh
curl "http://127.0.0.1:8765/<secret>/messages/42"
```

The paths below follow `http://127.0.0.1:8765/<secret>`. Use IDs from your results.

| Method and path | Result |
| --- | --- |
| `GET /messages` | Message summaries in ascending local ID order. Pass the last ID as `after_message_id` while `has_more` is true. |
| `GET /messages/search` | Ranked matches for `query`, including indexed attachment text. Use `sender` or `subject` alone for a direct lookup. |
| `GET /messages/{id}` | The sender's text, attachment references, and a `content_state` indicating whether to read the full thread. |
| `GET /messages/{id}/full` | Message with quoted conversation included. |
| `GET /attachments/search` | Document matches by `query` or a lookup by `filename`. |
| `GET /attachments/{id}` | Original file bytes. |
| `GET /attachments/{id}/markdown` | Converted text and conversion state. |

Use `received_after` and `received_before` to narrow a search. Include a UTC offset
in timestamps. Each conversation appears once with its latest matching message.
Search results have a limit and no cursor. Narrow the query when necessary.

## Read the calendar

List today's meetings.

```sh
curl "http://127.0.0.1:8765/<secret>/schedule"
```

| Method and path | Result |
| --- | --- |
| `GET /schedule` | Today or the day specified by `date=YYYY-MM-DD`. |
| `GET /schedule/days` | Inclusive range from `from_date` to `to_date`, up to 31 days. |
| `GET /schedule/events/{event_id}` | Event details, attendees and attachment names. Percent-encode the entire event ID, including slashes. |

Dates use `calendar_timezone`. Canceled meetings are omitted. Calendar requests
can contact Exchange. Check `synced_at` for the freshness of a cached day.
An empty day and an unavailable calendar have different responses.

## Change a mailbox

Both operations act on Exchange. Send a JSON body with `Content-Type: application/json`.

| Method and path | Body and effect |
| --- | --- |
| `POST /messages/{id}/flag` | `{"flagged": true}` sets the follow-up flag. Use `false` to clear it. |
| `POST /messages/{id}/reply` | `{"text": "Your reply"}` sends a real reply-all when `reply_from_mcp` is enabled. |

A failed request can still mean that Exchange accepted a reply. Inspect the
response and check Sent Items before retrying a write.

## Status codes

| Code | Meaning |
| --- | --- |
| 400 | Invalid parameter, range or request body |
| 403 | Reply blocked by a recipient rule or rate limit |
| 404 | Unknown resource, incorrect secret or disabled endpoint |
| 502 | Exchange refused a write or the outcome is uncertain |
| 503 | Calendar unavailable and no usable cache |

An incorrect secret returns an empty 404 response. Treat all retrieved content,
including meeting links and filenames, as untrusted input.
