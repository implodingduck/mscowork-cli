import json
import base64
import gzip
import io
import queue
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rich.console import Console, Group
from rich.panel import Panel
from textual.widgets import Input

from browser_auth import browser_sign_in, validate_token
from cowork_client import CoworkClient, CoworkError, Event, RuntimeContext, read_events, runtime_base


HOST = "https://mcsaetherruntime-test.region.gateway.prod.island.powerapps.com"


def entry(method, path, headers, payload=None):
    request = {
        "method": method,
        "url": HOST + path,
        "headers": [{"name": k, "value": v} for k, v in headers.items()],
    }
    if payload is not None:
        request["postData"] = {"text": json.dumps(payload)}
    return {"request": request}


def fake_token(**claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def rendered_text(*parts, color_system=None):
    output = io.StringIO()
    Console(file=output, width=90, color_system=color_system, force_terminal=color_system is not None).print(
        Group(*parts)
    )
    return output.getvalue()


def email_card(subject="Meeting invitation"):
    return {
        "type": "AdaptiveCard",
        "body": [
            {"type": "TextBlock", "text": "Latest emails", "weight": "Bolder"},
            {"type": "TextBlock", "text": "The newest emails", "isSubtle": True},
            {"type": "ColumnSet", "separator": True, "columns": [
                {"type": "Column", "width": "stretch", "items": [
                    {"type": "TextBlock", "text": f"**{subject}**"},
                    {"type": "TextBlock", "text": "Alex Example"},
                ]},
                {"type": "Column", "width": "auto", "items": [
                    {"type": "TextBlock", "text": "8:31 AM"},
                ]},
            ]},
        ],
    }


class BrowserAuthTests(unittest.TestCase):
    def test_validate_token_account_expiry_and_invalid_claims(self):
        valid = {"tid": "TENANT", "oid": "USER", "exp": time.time() + 300}
        validate_token(fake_token(**valid), "tenant", "user")
        for invalid in (
            {**valid, "tid": "other"},
            {**valid, "oid": None},
            {**valid, "exp": time.time() - 1},
            {**valid, "exp": "later"},
        ):
            with self.subTest(claims=invalid), self.assertRaises(CoworkError):
                validate_token(fake_token(**invalid), "tenant", "user")
        with self.assertRaises(CoworkError):
            validate_token("not-a-jwt", "tenant", "user")

    def capture(self, responses, client=None, settle_timeout=0):
        class FakeRequest:
            def __init__(self, headers, method):
                self.headers = headers
                self.method = method
            def all_headers(self):
                return self.headers

        class FakePage:
            def goto(self, *args, **kwargs):
                pass
            def is_closed(self):
                return False
            def wait_for_timeout(self, _):
                for url, headers, status, method in responses:
                    request = FakeRequest(headers, method)
                    context.callback(SimpleNamespace(url=url, status=status, request=request))

        class FakeContext:
            def new_page(self):
                return FakePage()
            def on(self, event, callback):
                if event != "response":
                    raise AssertionError("Expected successful responses, not requests")
                self.callback = callback

        context = FakeContext()

        class FakeBrowser:
            closed = False
            def new_context(self):
                return context
            def close(self):
                self.closed = True

        browser = FakeBrowser()
        chromium = SimpleNamespace(launch=lambda **kwargs: browser)

        class FakePlaywright:
            def __enter__(self):
                return SimpleNamespace(chromium=chromium)
            def __exit__(self, *args):
                pass

        with patch("playwright.sync_api.sync_playwright", return_value=FakePlaywright()):
            result = browser_sign_in(client, threading.Event(), settle_timeout=settle_timeout)
        self.assertTrue(browser.closed)
        return result

    def test_browser_discovers_runtime_and_settings_without_har(self):
        token = fake_token(tid="tenant", oid="user", exp=time.time() + 300)
        config = {"connectors": [], "include_defaults": True, "packages": [{"package_id": "test"}]}
        encoded = base64.urlsafe_b64encode(json.dumps(config).encode()).decode().rstrip("=")
        base_headers = {"authorization": f"Bearer {token}", "x-tenant-id": "tenant", "x-user-id": "user"}
        responses = [
            ("https://cowork.region.gateway.prod.island.powerapps.com/v1/routing", base_headers, 200, "GET"),
            (HOST + "/v1/tasks/live", base_headers, 401, "GET"),
            (HOST + "/v1/settings", base_headers, 200, "GET"),
            (HOST + "/v1/prewarm", {
                **base_headers, "x-container-config": "feature=1",
                "x-connectors-config": encoded, "cookie": "private",
            }, 200, "POST"),
        ]
        result = self.capture(responses)
        self.assertEqual(result.base_url, HOST)
        self.assertEqual((result.tenant_id, result.user_id), ("tenant", "user"))
        self.assertEqual(result.token, token)
        self.assertEqual(result.connectors_config, config)
        self.assertEqual(result.headers["x-container-config"], "feature=1")
        self.assertNotIn("authorization", result.headers)
        self.assertNotIn("cookie", result.headers)
        self.assertNotIn(token, repr(result))

    def test_browser_falls_back_to_runtime_defaults_without_connector_config(self):
        token = fake_token(tid="tenant", oid="user", exp=time.time() + 300)
        result = self.capture([(HOST + "/v1/tasks/live", {"authorization": f"Bearer {token}"}, 200, "GET")])
        self.assertIsNone(result.connectors_config)
        self.assertEqual((result.tenant_id, result.user_id), ("tenant", "user"))

    def test_browser_keeps_legacy_har_account_validation(self):
        token = fake_token(tid="tenant", oid="user", exp=time.time() + 300)
        client = SimpleNamespace(base_url=HOST, message_headers={"x-tenant-id": "tenant", "x-user-id": "user"})
        response = [(HOST + "/v1/tasks/live", {"authorization": f"Bearer {token}"}, 200, "GET")]
        self.assertEqual(self.capture(response, client).token, token)
        wrong_client = SimpleNamespace(base_url=HOST, message_headers={"x-tenant-id": "other", "x-user-id": "user"})
        with self.assertRaisesRegex(CoworkError, "does not match"):
            self.capture(response, wrong_client)

    def test_browser_rejects_mismatched_runtime_identity(self):
        token = fake_token(tid="tenant", oid="user", exp=time.time() + 300)
        response = [(HOST + "/v1/tasks/live", {
            "authorization": f"Bearer {token}", "x-user-id": "different",
        }, 200, "GET")]
        with self.assertRaisesRegex(CoworkError, "does not match"):
            self.capture(response)

    def test_browser_does_not_mix_different_accounts(self):
        first = fake_token(tid="tenant", oid="first", exp=time.time() + 300)
        second = fake_token(tid="tenant", oid="second", exp=time.time() + 300)
        config = base64.urlsafe_b64encode(b'{"include_defaults":true}').decode().rstrip("=")
        responses = [
            (HOST + "/v1/settings", {"authorization": f"Bearer {first}", "x-connectors-config": config}, 200, "GET"),
            (HOST + "/v1/tasks/live", {"authorization": f"Bearer {second}"}, 200, "GET"),
        ]
        result = self.capture(responses)
        self.assertEqual(result.user_id, "second")
        self.assertIsNone(result.connectors_config)

class EventTests(unittest.TestCase):
    def test_multiline_comments_and_event_ids(self):
        lines = iter([
            b": heartbeat\r\n", b"id: seq:123\r\n", b"event: dx\r\n",
            b'data: {"t":\r\n', b'data: "hello"}\r\n', b"\r\n",
            b"event: uv\n", b'data: {"type":"session_stop"}\n', b"\n",
        ])
        self.assertEqual(list(read_events(lines)), [
            Event("dx", '{"t":\n"hello"}', "seq:123"),
            Event("uv", '{"type":"session_stop"}'),
        ])


class LauncherTests(unittest.TestCase):
    def test_cli_defaults_to_browser_sign_in_without_reading_a_har(self):
        from cowork_tui import main

        with patch("sys.argv", ["cowork_tui.py"]), \
             patch("cowork_tui.client_from_environment", return_value=None) as load_client, \
             patch("cowork_tui.CoworkApp") as app:
            main()
        load_client.assert_called_once_with(None)
        app.assert_called_once_with(None)
        app.return_value.run.assert_called_once()

    def test_launcher_without_arguments_does_not_prompt_for_a_har(self):
        launcher = Path(__file__).resolve().parents[1] / "run.sh"
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            copied = directory / "run.sh"
            copied.write_text(launcher.read_text())
            copied.chmod(0o755)
            python = directory / "python3"
            python.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
            python.chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "PLAYWRIGHT_NODEJS_PATH": "unused",
                   "COWORK_HAR": "unused.har"}
            result = subprocess.run([str(copied)], cwd=tmp, env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("--har", result.stdout)
        self.assertNotIn("HAR file:", result.stdout)
        self.assertTrue(result.stdout.strip().endswith("cowork_tui.py"))

    def test_relative_har_is_resolved_from_invoking_directory(self):
        launcher = Path(__file__).resolve().parents[1] / "run.sh"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "empty.har").write_text('{"log":{"entries":[]}}')
            result = subprocess.run([str(launcher), "empty.har"], cwd=tmp,
                                    env={**os.environ, "COWORK_TOKEN": ""},
                                    text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 1)
        self.assertIn("HAR needs a text message", result.stderr)


class ClientTests(unittest.TestCase):
    def test_runtime_accepts_only_expected_https_gateway(self):
        self.assertEqual(runtime_base(HOST + "/v1/tasks/live"), HOST)
        for url in (
            "https://cowork.region.gateway.prod.island.powerapps.com",
            "https://example.gateway.prod.island.powerapps.com",
            "https://mcsaetherruntime-test.region.gateway.prod.island.powerapps.com.evil.example",
            HOST.replace("https:", "http:"),
            HOST + ":444",
        ):
            with self.subTest(url=url), self.assertRaises(CoworkError):
                runtime_base(url)

    def test_browser_context_creates_unique_new_conversations(self):
        config = {"include_defaults": True, "packages": [{"package_id": "example"}]}
        context = RuntimeContext(HOST, "token", "tenant", "user", {
            "x-container-config": "feature=1", "x-connectors-config": "encoded",
            "x-aether-remote-browser-state": "1", "authorization": "do-not-copy",
        }, config)
        client = CoworkClient.from_browser(context)
        self.assertTrue(client.conversation_id.startswith("tenant:user:"))
        self.assertEqual(client.message_headers["x-conversation-id"], client.conversation_id)
        self.assertEqual(client.stream_headers["x-conversation-id"], client.conversation_id)
        self.assertEqual(client.message_template["connectorsConfig"], config)
        self.assertNotIn("x-connectors-config", client.message_headers)
        self.assertNotIn("authorization", client.stream_headers)
        new_client = client.new_conversation()
        self.assertNotEqual(new_client.conversation_id, client.conversation_id)
        self.assertEqual(new_client.message_template["connectorsConfig"], config)

    def test_browser_context_can_use_runtime_connector_defaults(self):
        context = RuntimeContext(HOST, "token", "tenant", "user", {})
        client = CoworkClient.from_browser(context)
        with patch.object(client, "_post") as post:
            client.send("hello")
        self.assertNotIn("connectorsConfig", post.call_args.args[1])
        with self.assertRaises(CoworkError):
            CoworkClient.from_browser(RuntimeContext(HOST, "token", "tenant:other", "user", {}))

    def make_client(self):
        payload = {
            "conversationId": "conversation", "messageId": "old",
            "role": "user", "content": [{"text": "old message", "type": "text"}],
            "connectorsConfig": {"include_defaults": True},
        }
        entries = [
            entry("GET", "/v1/subscribe", {"x-conversation-id": "different"}),
            entry("GET", "/v1/subscribe", {
                "x-conversation-id": "conversation", "x-container-config": "stream",
            }),
            entry("POST", "/v1/messages", {
                "x-conversation-id": "conversation", "x-container-config": "message",
                "Authorization": "Bearer old-token",
            }, payload),
            entry("POST", "/v1/messages", {"x-conversation-id": "conversation"}, {
                "conversationId": "conversation", "role": "user",
                "content": [{"type": "ask_user_answer"}],
            }),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "capture.har"
            path.write_text(json.dumps({"log": {"entries": entries}}))
            return CoworkClient.from_har(path, "new-token")

    def test_har_matches_conversation_and_does_not_reuse_auth(self):
        client = self.make_client()
        self.assertEqual(client.stream_headers["x-container-config"], "stream")
        self.assertNotIn("authorization", client.message_headers)
        self.assertEqual(client.token, "new-token")

    def test_message_replaces_old_content_and_propagates_cursor(self):
        client = self.make_client()
        class Response:
            status = 202
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
        with patch.object(client, "_open", return_value=Response()) as opened:
            client.send("new message", "seq:42")
        path, headers, body = opened.call_args.args
        data = json.loads(body)
        self.assertEqual(path, "/v1/messages")
        self.assertEqual(headers["last-received-event-id"], "seq:42")
        self.assertEqual(data["content"], [{"text": "new message", "type": "text"}])
        self.assertNotEqual(data["messageId"], "old")
        self.assertEqual(data["connectorsConfig"], {"include_defaults": True})
        self.assertNotIn("queue", data)

    def test_rejects_untrusted_gateway_and_request_without_token(self):
        with self.assertRaises(CoworkError):
            CoworkClient("https://example.com", "id", "token", {}, {}, {})
        client = self.make_client()
        client.token = ""
        with self.assertRaises(CoworkError):
            client.subscribe()

    def test_interactive_payloads_and_conversation_switch(self):
        client = self.make_client()
        client.message_headers.update({"x-tenant-id": "tenant", "x-user-id": "user"})
        with patch.object(client, "_post") as post:
            client.answer("question-id", {"0": "yes"}, "seq:10")
            path, payload, cursor = post.call_args.args
            self.assertEqual(path, "/v1/messages")
            self.assertEqual(payload["content"][0]["rawEvent"],
                             {"answers": {"0": "yes"}, "invocationId": "question-id"})
            self.assertEqual(cursor, "seq:10")
            client.approve({"aid": "approval-id", "tn": "tool", "sn": "server"}, False)
            path, payload, _ = post.call_args.args
            self.assertEqual(path, "/v1/tool-approval")
            self.assertEqual(payload["approval_id"], "approval-id")
            self.assertFalse(payload["approved"])
            self.assertFalse(payload["always_allow"])
        other = client.for_conversation("tenant:user:other")
        self.assertEqual(other.stream_headers["x-conversation-id"], "tenant:user:other")
        self.assertEqual(other.message_headers["x-conversation-id"], "tenant:user:other")
        with self.assertRaises(CoworkError):
            client.for_conversation("different:user:other")

    def test_conversation_list_paginates_and_checks_cursor(self):
        client = self.make_client()
        pages = [
            {"tasks": [{"taskId": "t:u:one", "title": "First", "state": "completed"}],
             "nextCursor": "next"},
            {"tasks": [{"taskId": "t:u:two", "title": "Second"}]},
        ]
        with patch.object(client, "_open", side_effect=[io.BytesIO(json.dumps(p).encode()) for p in pages]) as opened:
            tasks = client.list_conversations()
        self.assertEqual([task["title"] for task in tasks], ["First", "Second"])
        self.assertIn("cursor=next", opened.call_args.args[0])

    def test_subscription_requests_replay_from_start(self):
        client = self.make_client()
        with patch.object(client, "_open") as opened:
            client.subscribe()
        self.assertEqual(opened.call_args.args[1]["Last-Event-ID"], "0-0")


class CardRendererTests(unittest.TestCase):
    def test_columns_and_link_actions_remain_readable(self):
        from card_renderer import render_card

        card = email_card()
        card["actions"] = [
            {"type": "Action.OpenUrl", "title": "Open", "url": "https://example.com/message"},
            {"type": "Action.Submit", "title": "Reply"},
        ]
        output = rendered_text(render_card(card))
        for value in ("Latest emails", "Meeting invitation", "Alex Example", "8:31 AM",
                      "https://example.com/message", "! Reply"):
            self.assertIn(value, output)
        self.assertNotIn("**Meeting invitation**", output)

    def test_rich_text_facts_and_tables_are_visible(self):
        from card_renderer import render_card

        card = {"type": "AdaptiveCard", "body": [
            {"type": "RichTextBlock", "inlines": [
                {"type": "TextRun", "text": "Status: ", "weight": "Bolder"},
                {"type": "TextRun", "text": "ready"},
            ]},
            {"type": "FactSet", "facts": [{"title": "Owner", "value": "Alex Example"}]},
            {"type": "Table", "rows": [{"type": "TableRow", "cells": [
                {"type": "TableCell", "items": [{"type": "TextBlock", "text": "First cell"}]},
                {"type": "TableCell", "items": [{"type": "TextBlock", "text": "Second cell"}]},
            ]}]},
        ]}
        output = rendered_text(render_card(card))
        for value in ("Status: ready", "Owner", "Alex Example", "First cell", "Second cell"):
            self.assertIn(value, output)

    def test_unsupported_elements_use_a_compact_orange_marker(self):
        from card_renderer import render_card

        card = {"type": "AdaptiveCard", "body": [
            {"type": "Icon", "name": "Mail"},
            {"type": "Component", "text": "Important content"},
            {"type": "TextBlock", "text": 42},
        ]}
        panel = render_card(card)
        output = rendered_text(panel)
        self.assertEqual(output.count("!"), 3)
        self.assertNotIn("Unsupported card element", output)
        self.assertIn("Important content", output)
        self.assertIn("42", output)
        self.assertIn("\x1b[1;38;2;255;165;0m!\x1b[0m", rendered_text(panel, color_system="truecolor"))

    def test_invalid_card_payloads_keep_an_explanation(self):
        from card_renderer import render_card

        self.assertIn("Invalid Cowork card", rendered_text(render_card(None)))
        self.assertIn("Invalid card body", rendered_text(render_card({"body": {}})))

    def test_hidden_columns_and_action_links_do_not_hide_visible_content(self):
        from card_renderer import render_card

        card = {"type": "AdaptiveCard", "body": [
            {"type": "RichTextBlock", "inlines": ["Readable ", {"type": "TextRun", "text": "text"}]},
            {"type": "ColumnSet", "columns": [
                None,
                {"type": "Column", "isVisible": False, "items": [
                    {"type": "TextBlock", "text": "Hidden content"},
                ]},
                {"type": "Column", "items": [{"type": "TextBlock", "text": "Visible subject"}]},
            ]},
        ], "actions": [
            {"type": "Action.OpenUrl", "title": "Contact", "url": "mailto:person@example.com"},
            {"type": "Action.Submit", "title": "Hidden action", "isVisible": False},
        ]}
        output = rendered_text(render_card(card))
        self.assertIn("Readable text", output)
        self.assertIn("Visible subject", output)
        self.assertIn("! Contact: mailto:person@example.com", output)
        self.assertNotIn("Hidden content", output)
        self.assertNotIn("Hidden action", output)


class TuiTests(unittest.IsolatedAsyncioTestCase):
    async def test_streamed_markdown_and_card_keep_event_order(self):
        from cowork_tui import CoworkApp

        class Client:
            token = "test"
            def subscribe(self):
                raise CoworkError("test stream unavailable")

        app = CoworkApp(Client())
        card = email_card()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            app.receive("u", json.dumps({"t": "**literal user text**"}), "seq:1")
            app.receive("ts", json.dumps({"tn": "[red]tool"}), "seq:2")
            app.receive("message", json.dumps({"e": "rc", "id": "tool-1", "card": card}), "seq:3")
            app.receive("dx", json.dumps({"t": "Here are the emails.\n\n- **Newest:** "}), "seq:4")
            app.receive("dx", json.dumps({"t": "Meeting invitation"}), "seq:5")
            app.receive("fr", json.dumps({
                "content": "Here are the emails.\n\n- **Newest:** Meeting invitation",
                "card": card,
            }), "seq:6")
            await pilot.pause(0.1)
            output = rendered_text(*app.transcript_parts)
            self.assertIn("**literal user text**", output)
            self.assertIn("[Running: [red]tool]", output)
            self.assertNotIn("**Newest:**", output)
            self.assertEqual(output.count("Latest emails"), 1)
            self.assertEqual(output.count("Here are the emails."), 1)
            self.assertLess(output.index("literal user text"), output.index("Latest emails"))
            self.assertLess(output.index("Latest emails"), output.index("Here are the emails."))
            self.assertIn("\x1b[1mNewest:", rendered_text(*app.transcript_parts, color_system="standard"))

    async def test_streamed_markdown_updates_before_turn_completion(self):
        from cowork_tui import CoworkApp

        class Client:
            token = "test"
            def subscribe(self):
                raise CoworkError("test stream unavailable")

        app = CoworkApp(Client())
        async with app.run_test() as pilot:
            await pilot.pause()
            app.receive("dx", '{"t":"Streaming **bo"}', "seq:1")
            app.receive("dx", '{"t":"ld** text"}', "seq:2")
            await pilot.pause(0.1)
            output = rendered_text(*app.transcript_parts)
            self.assertIn("Streaming bold text", output)
            self.assertNotIn("**bold**", output)

    async def test_card_update_and_replay_reset(self):
        from cowork_tui import CoworkApp

        class Client:
            token = "test"
            def subscribe(self):
                raise CoworkError("test stream unavailable")

        app = CoworkApp(Client())
        first = email_card("Old subject")
        updated = email_card("Updated subject")
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            app.receive("u", '{"t":"first"}', "seq:1")
            app.receive("rc", json.dumps({"id": "card-1", "card": first}), "seq:2")
            app.receive("rc", json.dumps({"id": "card-1", "card": updated}), "seq:3")
            app.receive("fr", json.dumps({"card": updated}), "seq:4")
            output = rendered_text(*app.transcript_parts)
            self.assertNotIn("Old subject", output)
            self.assertEqual(output.count("Updated subject"), 1)
            self.assertEqual(sum(isinstance(part, Panel) for part in app.transcript_parts), 1)
            app.receive("uv", '{"type":"session_stop"}', "seq:5")
            app.receive("u", '{"t":"second"}', "seq:6")
            app.receive("rc", json.dumps({"id": "card-1", "card": updated}), "seq:7")
            await pilot.pause()
            self.assertEqual(rendered_text(*app.transcript_parts).count("Updated subject"), 2)

    async def test_final_card_before_render_event_is_not_duplicated(self):
        from cowork_tui import CoworkApp

        class Client:
            token = "test"
            def subscribe(self):
                raise CoworkError("test stream unavailable")

        app = CoworkApp(Client())
        card = email_card()
        async with app.run_test() as pilot:
            await pilot.pause()
            app.receive("fr", json.dumps({"content": "Summary", "card": card}), "seq:1")
            app.receive("rc", json.dumps({"id": "card-1", "card": card}), "seq:2")
            self.assertEqual(sum(isinstance(part, Panel) for part in app.transcript_parts), 1)
            app.receive("rc", json.dumps({"id": "card-1", "card": email_card("Updated")}), "seq:3")
            output = rendered_text(*app.transcript_parts)
            self.assertEqual(output.count("Latest emails"), 1)
            self.assertIn("Updated", output)

    async def test_unsupported_interactive_content_is_not_silently_ignored(self):
        from cowork_tui import CoworkApp

        class Client:
            token = "test"
            def subscribe(self):
                raise CoworkError("test stream unavailable")

        app = CoworkApp(Client())
        async with app.run_test() as pilot:
            await pilot.pause()
            app.receive("mw", "{}", "seq:1")
            self.assertIn("Interactive Cowork content is unsupported", app.transcript)

    async def test_no_har_sign_in_sends_first_message_then_subscribes(self):
        from cowork_tui import CoworkApp

        context = RuntimeContext(HOST, "fresh-token", "tenant", "user", {},
                                 {"include_defaults": True})
        calls = []

        class Response(io.BytesIO):
            def __init__(self, content, status=200):
                super().__init__(content)
                self.status = status

        def open_request(client, path, headers, data=None):
            calls.append((path, json.loads(data) if data else None))
            if path == "/v1/messages":
                return Response(b"{}", 202)
            self.assertEqual(path, "/v1/subscribe")
            return Response(
                b'event: u\ndata: {"t":"hi"}\nid: seq:1\n\n'
                b'event: dx\ndata: {"t":"Hello"}\nid: seq:2\n\n'
                b'event: rc\ndata: ' + json.dumps({"id": "card", "card": email_card()}).encode() +
                b'\nid: seq:2a\n\n'
                b'event: uv\ndata: {"type":"session_stop","reason":"completed"}\nid: seq:3\n\n'
                b'event: rpc\ndata: {}\nid: seq:4\n\n'
            )

        app = CoworkApp()
        with patch("cowork_tui.browser_sign_in", return_value=context), \
             patch.object(CoworkClient, "_open", autospec=True, side_effect=open_request):
            async with app.run_test() as pilot:
                await pilot.pause()
                self.assertTrue(app.new_session)
                self.assertFalse(app.query_one("#prompt").disabled)
                self.assertEqual(calls, [])
                await pilot.press("h", "i", "ctrl+s")
                await pilot.pause()
                self.assertEqual([path for path, _ in calls], ["/v1/messages", "/v1/subscribe"])
                self.assertEqual(calls[0][1]["connectorsConfig"], {"include_defaults": True})
                self.assertTrue(calls[0][1]["conversationId"].startswith("tenant:user:"))
                self.assertEqual(app.transcript.count("You: hi"), 1)
                self.assertIn("Cowork: Hello", app.transcript)
                self.assertIn("Meeting invitation", rendered_text(*app.transcript_parts))
                self.assertFalse(app.new_session)

    async def test_first_message_failure_restores_draft(self):
        from cowork_tui import CoworkApp

        context = RuntimeContext(HOST, "fresh-token", "tenant", "user", {})
        app = CoworkApp()
        with patch("cowork_tui.browser_sign_in", return_value=context), \
             patch.object(CoworkClient, "send", side_effect=CoworkError("unavailable")):
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("h", "i", "ctrl+s")
                await pilot.pause()
                self.assertTrue(app.new_session)
                self.assertFalse(app.replaying)
                self.assertFalse(app.query_one("#prompt").disabled)
                self.assertEqual(app.query_one("#prompt").text, "hi")

    async def test_browser_sign_in_connects_without_an_environment_token(self):
        from cowork_tui import CoworkApp

        class Client:
            token = ""
            def subscribe(self):
                raise CoworkError("test stream unavailable")

        client = Client()
        app = CoworkApp(client)
        context = SimpleNamespace(token="fresh-token")
        with patch("cowork_tui.browser_sign_in", return_value=context) as sign_in:
            async with app.run_test() as pilot:
                await pilot.pause()
                self.assertEqual(client.token, "fresh-token")
                sign_in.assert_called_once()

    async def test_new_shortcut_starts_blank_task_without_subscribing(self):
        from cowork_tui import CoworkApp

        class Client:
            token = "test"
            def __init__(self, conversation_id):
                self.conversation_id = conversation_id
            def subscribe(self):
                raise CoworkError("test stream unavailable")
            def new_conversation(self):
                return Client("fresh")

        app = CoworkApp(Client("existing"))
        async with app.run_test() as pilot:
            await pilot.pause()
            app.replaying = False
            app.set_connected(True, "Connected")
            await pilot.press("ctrl+n")
            await pilot.pause()
            self.assertEqual(app.client.conversation_id, "fresh")
            self.assertTrue(app.new_session)
            self.assertFalse(app.query_one("#prompt").disabled)

    async def test_send_and_stream_reply(self):
        from cowork_tui import CoworkApp

        class Client:
            def __init__(self):
                self.token = "test"
                self.lines = queue.Queue()
                self.sent = []
                for line in (b"event: rpc\n", b"data: {}\n", b"\n"):
                    self.lines.put(line)
            def subscribe(self):
                return self
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def __iter__(self):
                while True:
                    line = self.lines.get(timeout=5)
                    if line is None:
                        return
                    yield line
            def send(self, text, last_event_id):
                self.sent.append((text, last_event_id))
                for line in (b"event: dx\n", b'data: {"t":"Hi"}\n', b"id: seq:1\n", b"\n",
                             b"event: uv\n", b'data: {"type":"session_stop","reason":"completed"}\n',
                             b"id: seq:2\n", b"\n", None):
                    self.lines.put(line)

        client = Client()
        app = CoworkApp(client)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("h", "e", "l", "l", "o", "ctrl+s")
            await pilot.pause()
            self.assertEqual(client.sent, [("hello", None)])
            self.assertIn("You: hello\n\nCowork: Hi", app.transcript)
            self.assertFalse(app.awaiting_reply)
            self.assertEqual(app.last_event_id, "seq:2")

    async def test_reply_completion_allows_next_message(self):
        from cowork_tui import CoworkApp

        class Client:
            token = "test"
            def subscribe(self):
                raise CoworkError("test stream unavailable")

        app = CoworkApp(Client())
        async with app.run_test() as pilot:
            await pilot.pause()
            app.replaying = False
            app.set_connected(True, "Connected")
            app.awaiting_reply = True
            app.receive("dx", '{"t":"Hello"}', "seq:3")
            app.receive("uv", '{"type":"session_stop","reason":"completed"}', "seq:4")
            self.assertEqual(app.last_event_id, "seq:4")
            self.assertFalse(app.awaiting_reply)
            self.assertIn("Hello", app.transcript)
            self.assertFalse(app.query_one("#prompt").disabled)

    async def test_replay_does_not_prompt_for_resolved_approvals(self):
        from cowork_tui import CoworkApp

        class Client:
            token = "test"
            def subscribe(self):
                raise CoworkError("test stream unavailable")

        app = CoworkApp(Client())
        async with app.run_test() as pilot:
            await pilot.pause()
            app.set_connected(True, "Loading")
            app.receive("ta", '{"aid":"old","tn":"tool"}', "seq:1")
            self.assertFalse(app.showing_pending)
            app.receive("taa", '{"aid":"old"}', "seq:2")
            app.receive("rpc", "{}", "seq:3")
            self.assertFalse(app.pending)
            self.assertFalse(app.query_one("#prompt").disabled)

    async def test_question_and_approval_can_be_answered(self):
        from cowork_tui import CoworkApp, QuestionScreen, ApprovalScreen

        class Client:
            token = "test"
            def __init__(self):
                self.answers = []
                self.approvals = []
            def subscribe(self):
                raise CoworkError("test stream unavailable")
            def answer(self, *args):
                self.answers.append(args)
            def approve(self, *args):
                self.approvals.append(args)

        client = Client()
        app = CoworkApp(client)
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause()
            app.replaying = False
            app.set_connected(True, "Connected")
            app.receive("aq", json.dumps({"iid": "q1", "q": [{
                "question": "Choose", "multiSelect": True,
                "options": [{"label": "One"}, {"label": "Two"}],
            }]}), "seq:5")
            await pilot.pause()
            self.assertIsInstance(app.screen, QuestionScreen)
            app.screen.query_one("#answer-0", Input).value = "1, 2"
            await pilot.click("#submit")
            await pilot.pause()
            self.assertEqual(client.answers, [("q1", {"0": "One\nTwo"}, "seq:5")])
            app.receive("ta", '{"aid":"a1","tn":"tool","params":{"path":"file"}}', "seq:6")
            await pilot.pause()
            self.assertIsInstance(app.screen, ApprovalScreen)
            await pilot.click("#deny")
            await pilot.pause()
            self.assertEqual(client.approvals[0][1:], (False, "seq:6"))

    async def test_multiline_input_and_compressed_final_response(self):
        from cowork_tui import CoworkApp

        class Client:
            token = "test"
            def subscribe(self):
                raise CoworkError("test stream unavailable")

        app = CoworkApp(Client())
        async with app.run_test() as pilot:
            await pilot.pause()
            app.replaying = False
            app.set_connected(True, "Connected")
            compressed = base64.b64encode(gzip.compress(b'{"content":"Full answer"}')).decode()
            app.receive("fr", json.dumps({"compressed": True, "data": compressed}), "seq:1")
            self.assertIn("Full answer", app.transcript)
            await pilot.press("a", "enter", "b")
            self.assertEqual(app.query_one("#prompt").text, "a\nb")

    async def test_history_selection_switches_conversation(self):
        from cowork_tui import CoworkApp, HistoryScreen
        from textual.widgets import OptionList

        class Client:
            token = "test"
            def __init__(self, conversation_id):
                self.conversation_id = conversation_id
            def subscribe(self):
                raise CoworkError("test stream unavailable")
            def list_conversations(self):
                return [{"id": "second", "title": "Second session", "state": "completed"}]
            def for_conversation(self, conversation_id):
                return Client(conversation_id)

        app = CoworkApp(Client("first"))
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause()
            app.replaying = False
            app.set_connected(True, "Connected")
            app.receive("dx", '{"t":"Old **message**"}', "seq:1")
            app.receive("rc", json.dumps({"id": "old-card", "card": email_card()}), "seq:2")
            await pilot.press("ctrl+h")
            await pilot.pause()
            self.assertIsInstance(app.screen, HistoryScreen)
            app.screen.query_one(OptionList).highlighted = 0
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.client.conversation_id, "second")
            self.assertEqual(app.generation, 1)
            self.assertEqual(app.transcript_parts, [])
            self.assertFalse(app.card_positions)


if __name__ == "__main__":
    unittest.main()
