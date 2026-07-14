"""A compact WSGI REST API for the direct-message store."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from http import HTTPStatus
from typing import Callable, Iterable
from urllib.parse import parse_qs

from .service import ForbiddenError, MessageStore, NotFoundError, ValidationError


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        self.status = status
        self.message = message


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class CursorCodec:
    """Signs cursors so their conversation and snapshot cannot be altered by clients."""

    def __init__(self, secret: bytes):
        self.secret = secret

    def encode(self, payload: dict[str, object]) -> str:
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        signature = hmac.new(self.secret, raw, hashlib.sha256).digest()
        return f"{_b64encode(raw)}.{_b64encode(signature)}"

    def decode(self, token: str) -> dict[str, object]:
        try:
            encoded_payload, encoded_signature = token.split(".", 1)
            raw = _b64decode(encoded_payload)
            signature = _b64decode(encoded_signature)
            expected = hmac.new(self.secret, raw, hashlib.sha256).digest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ApiError(HTTPStatus.BAD_REQUEST, "cursor is invalid") from error
        if not isinstance(payload, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "cursor is invalid")
        return payload


class MessagingApi:
    def __init__(self, store: MessageStore, cursor_secret: bytes = b"development-only-change-me"):
        self.store = store
        self.cursors = CursorCodec(cursor_secret)

    def __call__(self, environ: dict, start_response: Callable) -> Iterable[bytes]:
        try:
            response_status, body = self._dispatch(environ)
        except ApiError as error:
            response_status, body = error.status, {"error": error.message}
        except ValidationError as error:
            response_status, body = HTTPStatus.BAD_REQUEST, {"error": str(error)}
        except ForbiddenError as error:
            response_status, body = HTTPStatus.FORBIDDEN, {"error": str(error)}
        except NotFoundError as error:
            response_status, body = HTTPStatus.NOT_FOUND, {"error": str(error)}

        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        start_response(
            f"{response_status.value} {response_status.phrase}",
            [("Content-Type", "application/json"), ("Content-Length", str(len(encoded)))],
        )
        return [encoded]

    def _current_user(self, environ: dict) -> str:
        user_id = environ.get("HTTP_X_USER_ID")
        if not isinstance(user_id, str) or not user_id.strip():
            raise ApiError(HTTPStatus.UNAUTHORIZED, "X-User-Id header is required")
        if len(user_id.strip()) > 128:
            raise ApiError(HTTPStatus.UNAUTHORIZED, "X-User-Id header is invalid")
        return user_id.strip()

    def _json_body(self, environ: dict) -> dict[str, object]:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
            if length > 10_000:
                raise ValueError
            decoded = environ["wsgi.input"].read(length).decode("utf-8")
            value = json.loads(decoded)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ApiError(HTTPStatus.BAD_REQUEST, "request body must be a JSON object") from error
        if not isinstance(value, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "request body must be a JSON object")
        return value

    def _limit(self, query: dict[str, list[str]]) -> int:
        raw = query.get("limit", ["50"])[0]
        try:
            limit = int(raw)
        except ValueError as error:
            raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be an integer from 1 to 100") from error
        if not 1 <= limit <= 100:
            raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be an integer from 1 to 100")
        return limit

    def _dispatch(self, environ: dict) -> tuple[HTTPStatus, dict[str, object]]:
        method = environ["REQUEST_METHOD"]
        path = environ.get("PATH_INFO", "")
        query = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)

        if method == "POST" and path == "/messages":
            user_id = self._current_user(environ)
            payload = self._json_body(environ)
            if payload.get("sender_id") != user_id:
                raise ApiError(HTTPStatus.FORBIDDEN, "sender_id must match the authenticated user")
            message = self.store.send_message(payload.get("sender_id"), payload.get("recipient_id"), payload.get("body"))
            return HTTPStatus.CREATED, {"message": message}

        if method == "GET" and path == "/conversations":
            user_id = self._current_user(environ)
            return HTTPStatus.OK, {"conversations": self.store.list_conversations(user_id)}

        parts = path.strip("/").split("/")
        if method == "GET" and len(parts) == 3 and parts[0] == "conversations" and parts[2] == "messages":
            try:
                conversation_id = int(parts[1])
                if conversation_id < 1:
                    raise ValueError
            except ValueError as error:
                raise ApiError(HTTPStatus.BAD_REQUEST, "conversation id must be a positive integer") from error
            user_id = self._current_user(environ)
            self.store.require_participant(conversation_id, user_id)
            limit = self._limit(query)
            cursor = query.get("cursor", [None])[0]
            snapshot_max_id: int | None = None
            before_id: int | None = None
            if cursor:
                payload = self.cursors.decode(cursor)
                expected = {"conversation_id": conversation_id, "user_id": user_id}
                if any(payload.get(key) != value for key, value in expected.items()):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "cursor does not belong to this request")
                snapshot_max_id = payload.get("snapshot_max_id")
                before_id = payload.get("before_id")
                if not isinstance(snapshot_max_id, int) or not isinstance(before_id, int):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "cursor is invalid")
            messages, next_before_id, has_more = self.store.message_page(
                conversation_id, snapshot_max_id, before_id, limit
            )
            next_cursor = None
            if has_more:
                next_cursor = self.cursors.encode(
                    {
                        "conversation_id": conversation_id,
                        "user_id": user_id,
                        "snapshot_max_id": snapshot_max_id if snapshot_max_id is not None else messages[0]["id"],
                        "before_id": next_before_id,
                    }
                )
            return HTTPStatus.OK, {"messages": messages, "next_cursor": next_cursor}

        raise ApiError(HTTPStatus.NOT_FOUND, "route not found")
