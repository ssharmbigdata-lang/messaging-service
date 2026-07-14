# One-to-one messaging service

A small REST API for direct messages. It uses Python's standard library and SQLite, so a fresh clone needs no package installation or services to run.

## Run

Requires Python 3.9 or newer.

```sh
git clone <repository-url> messaging-service
cd messaging-service
python3 run.py
```

The server listens on `http://127.0.0.1:8000` and creates `data/messages.sqlite3` by default. Set `MESSAGING_DATABASE` to use another SQLite file, `CURSOR_SECRET` to set the HMAC secret used for pagination cursors, and `PORT` to change the port.

This exercise uses `X-User-Id` as a deliberately small authentication boundary. In production, an authentication gateway would validate a session/JWT and inject this identity; clients must not be able to choose it themselves.

## Test

```sh
PYTHONPYCACHEPREFIX=/tmp/codex-pycache python3 -m unittest discover -v
```

`PYTHONPYCACHEPREFIX` only avoids a macOS system-Python cache-permission quirk and is not otherwise required.

## API

All endpoints return JSON. User IDs are opaque strings. A direct conversation is created automatically on the first message between a pair; the pair is canonicalized, so Alice/Bob and Bob/Alice are the same conversation.

### Send a message

`POST /messages`

```sh
curl -X POST http://127.0.0.1:8000/messages \
  -H 'Content-Type: application/json' -H 'X-User-Id: alice' \
  -d '{"sender_id":"alice","recipient_id":"bob","body":"Hello Bob"}'
```

The authenticated user must equal `sender_id`. Successful requests return `201` and the persisted message, including its `conversation_id`.

### Read history

`GET /conversations/{conversation_id}/messages?limit=50&cursor=...`

```sh
curl -H 'X-User-Id: alice' \
  'http://127.0.0.1:8000/conversations/1/messages?limit=20'
```

Results are newest first. `limit` is 1–100 (default 50). A response contains `messages` and `next_cursor`; pass the latter unchanged to request the next page. Only the two conversation participants can read it; other users receive `403`.

Pagination is snapshot-based: the first request records the highest message ID visible in that conversation. Every later cursor carries that signed snapshot boundary and an exclusive `before_id`. Messages sent after the first page are outside the snapshot, so paging has no duplicate or skipped pre-existing messages even while new messages arrive. The HMAC also prevents clients from editing cursors to switch conversations or alter the boundary.

### List a user's conversations

`GET /conversations`

```sh
curl -H 'X-User-Id: alice' http://127.0.0.1:8000/conversations
```

Returns only conversations containing the authenticated user, ordered by most recent message, with participants and a last-message summary.

## Data and ordering notes

SQLite persists users, conversations, and messages. A unique sorted participant pair guarantees one conversation per pair. Message IDs are monotonically allocated SQLite row IDs and are the canonical ordering key; timestamps are informational. Sending runs in an immediate transaction, making conversation creation and last-message updates atomic for this single-process SQLite deployment.

## Scope

This is intentionally compact. It has no user registration, deletion, file attachments, rate limiting, or production authentication provider. See [WRITEUP.md](WRITEUP.md) for the design decisions and next steps.
