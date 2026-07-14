import io
import json
import tempfile
import unittest
from pathlib import Path
from wsgiref.util import setup_testing_defaults

from messaging.api import MessagingApi
from messaging.service import MessageStore


class MessagingApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.api = MessagingApi(
            MessageStore(Path(self.tempdir.name) / "messages.sqlite3"),
            cursor_secret=b"test-cursor-secret",
        )

    def tearDown(self):
        self.tempdir.cleanup()

    def request(self, method, path, user_id=None, payload=None):
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        environ = {}
        setup_testing_defaults(environ)
        environ.update(
            {
                "REQUEST_METHOD": method,
                "PATH_INFO": path.split("?", 1)[0],
                "QUERY_STRING": path.partition("?")[2],
                "CONTENT_LENGTH": str(len(body)),
                "wsgi.input": io.BytesIO(body),
            }
        )
        if user_id is not None:
            environ["HTTP_X_USER_ID"] = user_id
        captured = {}

        def start_response(status, headers):
            captured["status"] = int(status.split()[0])
            captured["headers"] = headers

        response = b"".join(self.api(environ, start_response))
        return captured["status"], json.loads(response)

    def send(self, sender, recipient, body):
        status, response = self.request(
            "POST", "/messages", sender, {"sender_id": sender, "recipient_id": recipient, "body": body}
        )
        self.assertEqual(status, 201, response)
        return response["message"]

    def test_send_creates_a_direct_conversation_and_requires_sender_authentication(self):
        status, response = self.request(
            "POST", "/messages", "mallory", {"sender_id": "alice", "recipient_id": "bob", "body": "hello"}
        )
        self.assertEqual(status, 403)
        self.assertIn("sender_id", response["error"])

        first = self.send("alice", "bob", "hello")
        second = self.send("bob", "alice", "hi")
        self.assertEqual(first["conversation_id"], second["conversation_id"])
        self.assertLess(first["id"], second["id"])

    def test_history_cursor_is_stable_when_a_new_message_arrives(self):
        sent = [self.send("alice", "bob", f"message {number}") for number in range(1, 6)]
        conversation_id = sent[0]["conversation_id"]

        status, first_page = self.request("GET", f"/conversations/{conversation_id}/messages?limit=2", "alice")
        self.assertEqual(status, 200)
        self.assertEqual([message["body"] for message in first_page["messages"]], ["message 5", "message 4"])

        self.send("bob", "alice", "message 6")
        status, second_page = self.request(
            "GET", f"/conversations/{conversation_id}/messages?limit=2&cursor={first_page['next_cursor']}", "alice"
        )
        status_last, last_page = self.request(
            "GET", f"/conversations/{conversation_id}/messages?limit=2&cursor={second_page['next_cursor']}", "alice"
        )
        self.assertEqual(status, 200)
        self.assertEqual(status_last, 200)
        all_bodies = [message["body"] for page in (first_page, second_page, last_page) for message in page["messages"]]
        self.assertEqual(all_bodies, ["message 5", "message 4", "message 3", "message 2", "message 1"])
        self.assertIsNone(last_page["next_cursor"])

        _, fresh_page = self.request("GET", f"/conversations/{conversation_id}/messages?limit=1", "alice")
        self.assertEqual(fresh_page["messages"][0]["body"], "message 6")

    def test_non_participant_cannot_read_conversation_history(self):
        message = self.send("alice", "bob", "private")
        status, response = self.request("GET", f"/conversations/{message['conversation_id']}/messages", "charlie")
        self.assertEqual(status, 403)
        self.assertEqual(response["error"], "you are not a participant in this conversation")

    def test_list_conversations_is_scoped_and_ordered_by_latest_message(self):
        alice_bob = self.send("alice", "bob", "first")
        self.send("alice", "carol", "second")
        self.send("bob", "alice", "third")

        status, response = self.request("GET", "/conversations", "alice")
        self.assertEqual(status, 200)
        self.assertEqual([conversation["id"] for conversation in response["conversations"]], [alice_bob["conversation_id"], 2])
        self.assertEqual(response["conversations"][0]["last_message"]["body"], "third")

        _, bob_conversations = self.request("GET", "/conversations", "bob")
        self.assertEqual([conversation["id"] for conversation in bob_conversations["conversations"]], [alice_bob["conversation_id"]])

    def test_bad_cursor_and_invalid_message_are_rejected(self):
        message = self.send("alice", "bob", "valid")
        status, _ = self.request("GET", f"/conversations/{message['conversation_id']}/messages?cursor=not-a-cursor", "alice")
        self.assertEqual(status, 400)

        status, response = self.request(
            "POST", "/messages", "alice", {"sender_id": "alice", "recipient_id": "alice", "body": "self message"}
        )
        self.assertEqual(status, 400)
        self.assertIn("different", response["error"])
