"""Client for the Cowork runtime observed in the web application."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator


class CoworkError(Exception):
    pass


@dataclass(frozen=True)
class Event:
    event: str
    data: str
    id: str | None = None


@dataclass(frozen=True)
class RuntimeContext:
    base_url: str
    token: str = field(repr=False)
    tenant_id: str = field(repr=False)
    user_id: str = field(repr=False)
    headers: dict[str, str] = field(repr=False)
    connectors_config: dict | None = field(default=None, repr=False)


def read_events(lines: Iterator[bytes]) -> Iterator[Event]:
    event = "message"
    data: list[str] = []
    event_id = None
    for raw in lines:
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if data:
                yield Event(event, "\n".join(data), event_id)
            event, data, event_id = "message", [], None
        elif not line.startswith(":"):
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "event":
                event = value
            elif field == "data":
                data.append(value)
            elif field == "id" and "\x00" not in value:
                event_id = value


_HEADERS = {
    "x-aether-remote-browser-state",
    "x-connectors-config",
    "x-container-config",
    "x-conversation-id",
    "x-copilot-timezone",
    "x-cowork-cti-version",
    "x-cowork-host-instance-id",
    "x-cowork-host-type",
    "x-cowork-instance-id",
    "x-tenant-id",
    "x-user-id",
}


def _headers(request: dict) -> dict[str, str]:
    return {
        h["name"].lower(): h["value"]
        for h in request.get("headers", [])
        if h["name"].lower() in _HEADERS
    }


def runtime_base(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise CoworkError("The runtime URL is not a trusted Cowork gateway.") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not re.fullmatch(
            r"mcsaetherruntime(?:[-.][a-z0-9-]+)*\.gateway\.prod\.island\.powerapps\.com",
            parsed.hostname,
        )
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise CoworkError("The runtime URL is not a trusted Cowork gateway.")
    return f"https://{parsed.hostname}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CoworkClient:
    def __init__(
        self, base_url: str, conversation_id: str, token: str,
        message_headers: dict[str, str], stream_headers: dict[str, str],
        message_template: dict,
    ) -> None:
        self.base_url = runtime_base(base_url)
        self.conversation_id = conversation_id
        self.token = token
        self.message_headers = message_headers
        self.stream_headers = stream_headers
        self.message_template = message_template
        self.opener = urllib.request.build_opener(_NoRedirect())

    @classmethod
    def from_browser(cls, context: RuntimeContext) -> CoworkClient:
        identifiers = (context.tenant_id, context.user_id)
        if (not context.token or any(not isinstance(value, str) or not value or ":" in value
                                     or any(ord(char) < 33 or ord(char) > 126 for char in value)
                                     for value in identifiers)):
            raise CoworkError("Browser sign-in did not provide a complete Cowork identity.")
        headers = {k.lower(): v for k, v in context.headers.items()
                   if k.lower() in _HEADERS and k.lower() != "x-conversation-id"}
        headers.update({"x-tenant-id": context.tenant_id, "x-user-id": context.user_id})
        conversation_id = f"{context.tenant_id}:{context.user_id}:{uuid.uuid4()}"
        headers["x-conversation-id"] = conversation_id
        message_headers = {k: v for k, v in headers.items()
                           if k not in {"x-aether-remote-browser-state", "x-connectors-config"}}
        template = ({"connectorsConfig": context.connectors_config}
                    if context.connectors_config is not None else {})
        return cls(context.base_url, conversation_id, context.token,
                   message_headers, headers, template)

    @classmethod
    def from_har(cls, path: str | Path, token: str = "") -> CoworkClient:
        try:
            with open(path, encoding="utf-8") as file:
                entries = json.load(file)["log"]["entries"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CoworkError(f"Cannot read HAR: {exc}") from exc

        for entry in reversed(entries):
            request = entry.get("request", {})
            url = request.get("url", "")
            if request.get("method") != "POST" or urllib.parse.urlsplit(url).path != "/v1/messages":
                continue
            try:
                payload = json.loads(request["postData"]["text"])
                conversation = payload["conversationId"]
                content = payload.get("content")
                if (not isinstance(conversation, str) or not conversation
                    or payload.get("role") != "user"
                    or not isinstance(content, list)
                    or not any(isinstance(item, dict) and item.get("type") == "text" for item in content)):
                    continue
                base_url = runtime_base(url)
            except (KeyError, ValueError, TypeError):
                continue
            for candidate in reversed(entries):
                sub = candidate.get("request", {})
                sub_url = sub.get("url", "")
                if (sub.get("method") == "GET"
                    and urllib.parse.urlsplit(sub_url).path == "/v1/subscribe"
                    and runtime_base(sub_url) == base_url
                    and _headers(sub).get("x-conversation-id") == conversation):
                    return cls(base_url, conversation, token.strip(), _headers(request),
                               _headers(sub), payload)
        raise CoworkError("HAR needs a text message and /v1/subscribe for the same conversation.")

    def _open(self, path: str, headers: dict[str, str], data: bytes | None = None):
        if not self.token:
            raise CoworkError("Sign in before connecting to Cowork.")
        headers = {
            **headers,
            "Authorization": f"Bearer {self.token}",
            "Origin": "https://copilot.cloud.microsoft",
        }
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers)
        try:
            return self.opener.open(request, timeout=120)
        except urllib.error.HTTPError as exc:
            raise CoworkError(f"Cowork returned HTTP {exc.code} ({exc.reason}).") from exc
        except urllib.error.URLError as exc:
            raise CoworkError(f"Cannot connect to Cowork: {exc.reason}") from exc

    def subscribe(self, last_event_id: str | None = None):
        headers = {**self.stream_headers, "Accept": "text/event-stream",
                   "Last-Event-ID": last_event_id or "0-0"}
        return self._open("/v1/subscribe", headers)

    def _post(self, path: str, payload: dict, last_event_id: str | None = None) -> None:
        headers = {**self.message_headers, "Content-Type": "application/json", "Accept": "application/json"}
        if last_event_id:
            headers["last-received-event-id"] = last_event_id
        with self._open(path, headers, json.dumps(payload).encode()) as response:
            if not 200 <= response.status < 300:
                raise CoworkError(f"Unexpected response: HTTP {response.status}.")

    def send(self, text: str, last_event_id: str | None = None) -> None:
        payload = {
            **{key: self.message_template[key] for key in ("connectorsConfig", "queue")
               if key in self.message_template},
            "content": [{"text": text, "type": "text"}],
            "conversationId": self.conversation_id,
            "messageId": str(uuid.uuid4()),
            "role": "user",
        }
        self._post("/v1/messages", payload, last_event_id)

    def answer(self, invocation_id: str, answers: dict[str, str], last_event_id: str | None = None) -> None:
        self._post("/v1/messages", {
            "content": [{"rawEvent": {"answers": answers, "invocationId": invocation_id},
                         "type": "ask_user_answer"}],
            "conversationId": self.conversation_id,
            "role": "user",
        }, last_event_id)

    def approve(self, approval: dict, approved: bool, last_event_id: str | None = None) -> None:
        self._post("/v1/tool-approval", {
            "always_allow": False,
            "approval_id": approval["aid"],
            "approved": approved,
            "conversation_id": self.conversation_id,
            "edited_input": None,
            "scope": None,
            "server_name": approval.get("sn") or "",
            "session_id": self.conversation_id,
            "tool_name": approval.get("tn") or "",
        }, last_event_id)

    def list_conversations(self) -> list[dict[str, str]]:
        headers = {k: v for k, v in self.message_headers.items()
                   if k in {"x-user-id", "x-tenant-id", "x-container-config",
                            "x-copilot-timezone", "x-cowork-host-type"}}
        headers["Accept"] = "application/json"
        items = []
        cursor = None
        seen_cursors = set()
        while True:
            query = {"pageSize": "150", "sessionType": "interactive"}
            if cursor:
                query["cursor"] = cursor
            with self._open("/v1/tasks/live?" + urllib.parse.urlencode(query), headers) as response:
                try:
                    payload = json.load(response)
                except (ValueError, UnicodeError) as exc:
                    raise CoworkError("Cowork returned invalid conversation history.") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
                raise CoworkError("Cowork returned an unexpected conversation history response.")
            for task in payload["tasks"]:
                if isinstance(task, dict) and isinstance(task.get("taskId"), str) and task["taskId"]:
                    items.append({"id": task["taskId"], "title": str(task.get("title") or "Untitled"),
                                  "state": str(task.get("state") or "unknown")})
            cursor = payload.get("nextCursor")
            if cursor is None or cursor == "":
                return items
            if not isinstance(cursor, str) or cursor in seen_cursors:
                raise CoworkError("Cowork returned an invalid conversation history cursor.")
            seen_cursors.add(cursor)

    def for_conversation(self, conversation_id: str) -> CoworkClient:
        parts = conversation_id.split(":")
        if (len(parts) != 3 or parts[0] != self.message_headers.get("x-tenant-id")
            or parts[1] != self.message_headers.get("x-user-id") or not parts[2]):
            raise CoworkError("The conversation does not belong to the signed-in account.")
        return CoworkClient(
            self.base_url, conversation_id, self.token,
            {**self.message_headers, "x-conversation-id": conversation_id},
            {**self.stream_headers, "x-conversation-id": conversation_id},
            self.message_template,
        )

    def new_conversation(self) -> CoworkClient:
        tenant_id = self.message_headers.get("x-tenant-id")
        user_id = self.message_headers.get("x-user-id")
        if not tenant_id or not user_id:
            raise CoworkError("The signed-in account is missing its tenant or user ID.")
        return self.for_conversation(f"{tenant_id}:{user_id}:{uuid.uuid4()}")


def client_from_environment(path: str | None) -> CoworkClient | None:
    return CoworkClient.from_har(path, os.environ.get("COWORK_TOKEN", "")) if path else None
