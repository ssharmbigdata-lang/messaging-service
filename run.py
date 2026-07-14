"""Run the messaging API locally with Python's standard library server."""

import os
from pathlib import Path
from wsgiref.simple_server import make_server

from messaging.api import MessagingApi
from messaging.service import MessageStore


if __name__ == "__main__":
    database = os.environ.get("MESSAGING_DATABASE", "data/messages.sqlite3")
    secret = os.environ.get("CURSOR_SECRET", "development-only-change-me").encode()
    app = MessagingApi(MessageStore(Path(database)), secret)
    port = int(os.environ.get("PORT", "8000"))
    print(f"Listening on http://127.0.0.1:{port}")
    make_server("127.0.0.1", port, app).serve_forever()
