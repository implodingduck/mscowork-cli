"""Interactive Cowork chat using a captured browser session."""

from __future__ import annotations

import argparse
import base64
import binascii
import gzip
import io
import json
import socket
import threading

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Header, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from browser_auth import browser_sign_in
from card_renderer import render_card
from cowork_client import CoworkClient, CoworkError, RuntimeContext, client_from_environment, read_events


def decode_event(data: str) -> dict:
    try:
        payload = json.loads(data)
        if isinstance(payload, dict) and payload.get("compressed") is True:
            compressed = base64.b64decode(payload["data"], validate=True)
            with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
                decompressed = stream.read(2_000_001)
            if len(decompressed) > 2_000_000:
                raise ValueError("event exceeds size limit")
            payload = json.loads(decompressed)
    except (ValueError, KeyError, TypeError, OSError, EOFError, binascii.Error) as exc:
        raise CoworkError("Invalid Cowork event data.") from exc
    if not isinstance(payload, dict):
        raise CoworkError("Unexpected Cowork event payload.")
    return payload


class HistoryScreen(ModalScreen):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, tasks):
        super().__init__()
        self.tasks = tasks

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Conversations — select one to resume", markup=False)
            yield OptionList(*(Option(Text(f"{task['title']}  ({task['state']})"), id=str(i))
                               for i, task in enumerate(self.tasks)), id="history-options")
            yield Static("Esc: cancel", markup=False)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.tasks[int(event.option.id)]["id"])

    def action_cancel(self) -> None:
        self.dismiss(None)


class ApprovalScreen(ModalScreen):
    BINDINGS = [("escape", "cancel", "Later")]

    def __init__(self, approval):
        super().__init__()
        self.approval = approval

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(f"Approve tool: {self.approval.get('dn') or self.approval.get('tn') or 'Unknown'}",
                         markup=False)
            with VerticalScroll():
                yield Static(json.dumps(self.approval.get("params", {}), indent=2, ensure_ascii=False),
                             markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Approve once", id="approve", variant="success")
                yield Button("Deny", id="deny", variant="error")
                yield Button("Later", id="later")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss({"approve": True, "deny": False, "later": None}[event.button.id])

    def action_cancel(self) -> None:
        self.dismiss(None)


class QuestionScreen(ModalScreen):
    BINDINGS = [("escape", "cancel", "Later")]

    def __init__(self, questions):
        super().__init__()
        self.questions = questions

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Cowork needs your input", markup=False)
            with VerticalScroll():
                for i, question in enumerate(self.questions):
                    options = question.get("options", [])
                    lines = [str(question.get("question") or question.get("header") or f"Question {i + 1}")]
                    for j, option in enumerate(options):
                        lines.append(f"{j + 1}. {option.get('label', '')} — {option.get('description', '')}")
                    if options:
                        lines.append("Enter option number(s), or your own answer.")
                    yield Static("\n".join(lines), markup=False)
                    yield Input(id=f"answer-{i}")
            yield Static("", id="question-error", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Submit", id="submit", variant="primary")
                yield Button("Later", id="later")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "later":
            self.dismiss(None)
            return
        answers = {}
        for i, question in enumerate(self.questions):
            value = self.query_one(f"#answer-{i}", Input).value.strip()
            if not value:
                self.query_one("#question-error", Static).update("Answer every question before submitting.")
                return
            options = question.get("options", [])
            numbers = [part.strip() for part in value.split(",")]
            if options and all(part.isdigit() for part in numbers):
                indices = [int(part) - 1 for part in numbers]
                if (any(index < 0 or index >= len(options) for index in indices)
                    or (len(indices) > 1 and not question.get("multiSelect"))):
                    self.query_one("#question-error", Static).update("Choose valid option numbers.")
                    return
                value = "\n".join(str(options[index]["label"]) for index in indices)
            answers[str(i)] = value
        self.dismiss(answers)

    def action_cancel(self) -> None:
        self.dismiss(None)


class CoworkApp(App):
    TITLE = "Microsoft Cowork"
    CSS = """
    #conversation { height: 1fr; padding: 1 2; }
    #transcript { width: 100%; }
    #status { height: auto; padding: 0 1; }
    #prompt { height: 5; dock: bottom; }
    ModalScreen { align: center middle; }
    .dialog { width: 80%; height: auto; max-height: 85%; border: round $accent;
              background: $surface; padding: 1 2; }
    .dialog VerticalScroll { height: auto; max-height: 1fr; }
    #history-options { height: 20; }
    .buttons { height: auto; }
    """
    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit"),
        Binding("ctrl+s", "send", "Send", priority=True),
        Binding("ctrl+n", "new", "New", priority=True),
        Binding("ctrl+h", "history", "History", priority=True),
        Binding("ctrl+r", "respond", "Respond", priority=True),
    ]

    def __init__(self, client=None):
        super().__init__()
        self.client = client
        self.transcript = ""
        self.transcript_parts = []
        self.dirty_markdown = set()
        self.transcript_timer = None
        self.card_positions = {}
        self.card_contents = set()
        self.final_card_positions = {}
        self.last_event_id = None
        self.connected = False
        self.replaying = True
        self.new_session = False
        self.first_prompt = None
        self.awaiting_reply = False
        self.delta_active = False
        self.pending = {}
        self.showing_pending = False
        self.current_pending_key = None
        self.generation = 0
        self.stopping = threading.Event()

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id="conversation"):
            yield Static("", id="transcript", markup=False)
        yield Static("Connecting...", id="status", markup=False)
        yield TextArea(id="prompt", placeholder="Type a message. Enter: newline; Ctrl+S: send.", disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        if self.client and self.client.token:
            self.stream(self.client, self.generation)
        else:
            self.set_status("Opening browser for Cowork sign-in...")
            self.sign_in()

    def on_unmount(self) -> None:
        self.stopping.set()

    def set_status(self, text: str) -> None:
        self.query_one("#status", Static).update(text)

    def refresh_transcript(self) -> None:
        if self.transcript_timer is not None:
            self.transcript_timer.stop()
            self.transcript_timer = None
        for position in self.dirty_markdown:
            part = self.transcript_parts[position]
            self.transcript_parts[position] = Markdown(part.markup)
        self.dirty_markdown.clear()
        self.query_one("#transcript", Static).update(Group(*self.transcript_parts))
        self.query_one("#conversation", VerticalScroll).scroll_end(animate=False)

    def append(self, text: str, *, markdown: bool = False) -> None:
        self.transcript += text
        if markdown:
            if self.transcript_parts and isinstance(self.transcript_parts[-1], Markdown):
                self.transcript_parts[-1].markup += text
                self.dirty_markdown.add(len(self.transcript_parts) - 1)
            else:
                self.transcript_parts.append(Markdown(text))
            if self.transcript_timer is None:
                self.transcript_timer = self.set_timer(0.03, self.refresh_transcript)
            return
        elif self.transcript_parts and isinstance(self.transcript_parts[-1], Text):
            self.transcript_parts[-1].append(text)
        else:
            self.transcript_parts.append(Text(text))
        self.refresh_transcript()

    def append_card(self, card: object, card_id: object = None, *, final: bool = False) -> None:
        content = json.dumps(card, sort_keys=True, ensure_ascii=False)
        if final and content in self.card_contents:
            return
        position = self.card_positions.get(card_id) if isinstance(card_id, str) and card_id else None
        if not final and position is None and content in self.final_card_positions:
            position = self.final_card_positions.pop(content)
            if isinstance(card_id, str) and card_id:
                self.card_positions[card_id] = position
            return
        if position is not None:
            self.transcript_parts[position] = render_card(card)
        elif not card_id and content in self.card_contents:
            return
        else:
            if isinstance(card_id, str) and card_id:
                self.card_positions[card_id] = len(self.transcript_parts)
            if final:
                self.final_card_positions[content] = len(self.transcript_parts)
            self.transcript_parts.append(render_card(card))
            self.transcript += "\n[Card]\n"
        self.card_contents.add(content)
        self.refresh_transcript()

    def set_connected(self, connected: bool, message: str) -> None:
        self.connected = connected
        prompt = self.query_one("#prompt", TextArea)
        prompt.disabled = not connected or self.awaiting_reply or self.replaying or bool(self.pending)
        self.set_status(message)
        if not prompt.disabled:
            prompt.focus()

    @work(thread=True)
    def sign_in(self) -> None:
        try:
            context = browser_sign_in(self.client, self.stopping)
            if not self.stopping.is_set():
                self.call_from_thread(self.signed_in, context)
        except CoworkError as exc:
            if not self.stopping.is_set():
                self.call_from_thread(self.set_connected, False, f"Sign-in failed: {exc}")

    def signed_in(self, context: RuntimeContext) -> None:
        if self.client:
            self.client.token = context.token
            self.set_status("Signed in; connecting...")
            self.stream(self.client, self.generation)
            return
        try:
            self.client = CoworkClient.from_browser(context)
        except CoworkError as exc:
            self.set_connected(False, f"Sign-in failed: {exc}")
            return
        self.new_session = True
        self.replaying = False
        if context.connectors_config is None:
            self.set_connected(True, "New task ready; using runtime connector defaults. Ctrl+S to send.")
        else:
            self.set_connected(True, "Signed in. New task ready — Ctrl+S to send.")

    def receive(self, event_type: str, data: str, event_id: str | None) -> None:
        if event_id:
            self.last_event_id = event_id
        try:
            payload = decode_event(data)
        except CoworkError as exc:
            self.set_status(str(exc))
            return
        event_type = payload.get("e", event_type)
        if event_type == "u" and self.replaying and isinstance(payload.get("t"), str):
            self.card_positions.clear()
            self.card_contents.clear()
            self.final_card_positions.clear()
            if self.first_prompt == payload["t"]:
                self.first_prompt = None
            else:
                self.append(f"\nYou: {payload['t']}\n\nCowork: ")
            self.delta_active = False
        elif event_type == "dx" and isinstance(payload.get("t"), str):
            self.append(payload["t"], markdown=True)
            self.delta_active = True
        elif event_type in {"a", "fr"}:
            text = payload.get("t") if event_type == "a" else payload.get("content")
            if not self.delta_active and isinstance(text, str):
                self.append(text, markdown=True)
                self.delta_active = True
            if event_type == "fr" and payload.get("card") is not None:
                self.append_card(payload["card"], final=True)
        elif event_type == "rc":
            self.append_card(payload.get("card"), payload.get("id"))
        elif event_type in {"mw", "dil"}:
            self.append("\n[Interactive Cowork content is unsupported; open it in the browser.]\n")
            self.set_status("Interactive Cowork content requires the browser.")
        elif event_type == "rpc":
            self.replaying = False
            self.first_prompt = None
            self.set_connected(self.connected, "Connected")
            self.show_pending()
        elif event_type == "uv" and payload.get("type") == "session_stop":
            self.append("\n\n")
            self.delta_active = False
            self.awaiting_reply = False
            self.set_connected(self.connected, f"Turn ended: {payload.get('reason', 'unknown')}")
        elif event_type in {"ta", "aq"}:
            key = payload.get("aid" if event_type == "ta" else "iid")
            if not isinstance(key, str) or not key:
                self.set_status("Cowork sent an interactive request without an ID.")
                return
            self.pending[(event_type, key)] = payload
            self.set_connected(self.connected, "Cowork needs your input. Ctrl+R to respond.")
            if not self.replaying:
                self.show_pending()
        elif event_type in {"taa", "aa"}:
            key = payload.get("aid" if event_type == "taa" else "iid")
            pending_key = ("ta" if event_type == "taa" else "aq", key)
            self.pending.pop(pending_key, None)
            if self.current_pending_key == pending_key and isinstance(self.screen, (ApprovalScreen, QuestionScreen)):
                self.screen.dismiss(None)
            self.set_connected(self.connected, "Connected")
        elif event_type in {"eq", "ca", "cr", "bmi"}:
            self.set_status("Cowork requires an unsupported interactive action; handle it in the browser.")
        elif event_type == "rl" and payload.get("st") in {"fail", "cancel"}:
            self.awaiting_reply = False
            self.set_connected(self.connected, f"Turn {payload['st']}: {payload.get('err') or ''}")
        elif event_type in {"ts", "tx", "pg", "ps"}:
            name = payload.get("tn") or payload.get("d") or payload.get("msg") or "Tool"
            action = {"ts": "Running", "tx": "Finished", "pg": "Progress", "ps": "Progress"}[event_type]
            self.set_status(f"{action}: {name}")
            if event_type in {"ts", "tx"}:
                self.append(f"\n[{action}: {name}]\n")
        elif event_type in {"err", "error"}:
            self.set_status(f"Cowork reported an error: {payload.get('msg') or payload.get('err') or 'unknown error'}")

    def show_pending(self) -> None:
        if self.replaying or self.showing_pending or not self.pending:
            return
        key, payload = next(iter(self.pending.items()))
        if key[0] == "aq":
            questions = payload.get("q")
            if (not isinstance(questions, list) or not questions
                or not all(isinstance(q, dict) and isinstance(q.get("options", []), list)
                           and all(isinstance(o, dict) and isinstance(o.get("label"), str)
                                   for o in q.get("options", [])) for q in questions)):
                self.set_status("Unsupported Cowork question format; respond in the browser.")
                return
            screen = QuestionScreen(questions)
        else:
            screen = ApprovalScreen(payload)
        self.showing_pending = True
        self.current_pending_key = key
        self.push_screen(screen, lambda result: self.pending_result(key, result))

    def pending_result(self, key, result) -> None:
        self.showing_pending = False
        self.current_pending_key = None
        if key not in self.pending:
            self.show_pending()
            return
        if result is None:
            return
        self.set_status("Submitting response...")
        self.submit_interaction(self.client, self.generation, key, self.pending[key], result, self.last_event_id)

    @work(thread=True)
    def submit_interaction(self, client, generation, key, payload, result, cursor) -> None:
        try:
            if key[0] == "ta":
                client.approve(payload, result, cursor)
            else:
                client.answer(key[1], result, cursor)
            self.call_from_thread(self.interaction_sent, generation, key)
        except CoworkError as exc:
            self.call_from_thread(self.stream_status, generation, self.connected, f"Response failed: {exc}")

    def interaction_sent(self, generation, key) -> None:
        if generation != self.generation:
            return
        self.pending.pop(key, None)
        self.set_connected(self.connected, "Response sent; waiting for Cowork...")
        self.show_pending()

    def action_respond(self) -> None:
        self.show_pending()

    @work(thread=True)
    def stream(self, client, generation) -> None:
        try:
            with client.subscribe() as response:
                self.call_from_thread(self.stream_status, generation, True, "Loading conversation history...")
                for event in read_events(response):
                    if self.stopping.is_set() or generation != self.generation:
                        return
                    self.call_from_thread(self.stream_event, generation, event)
            if not self.stopping.is_set():
                self.call_from_thread(self.stream_status, generation, False, "Stream closed. Restart to reconnect.")
        except (CoworkError, OSError, UnicodeError, socket.timeout) as exc:
            if not self.stopping.is_set():
                self.call_from_thread(self.stream_status, generation, False, f"Stream error: {exc}")

    def stream_status(self, generation, connected, message) -> None:
        if generation == self.generation:
            self.set_connected(connected, message)

    def stream_event(self, generation, event) -> None:
        if generation == self.generation:
            self.receive(event.event, event.data, event.id)

    def action_send(self) -> None:
        prompt = self.query_one("#prompt", TextArea)
        text = prompt.text.strip()
        if not text or not self.connected or self.awaiting_reply or self.replaying or self.pending:
            return
        prompt.clear()
        self.awaiting_reply = True
        prompt.disabled = True
        self.card_positions.clear()
        self.card_contents.clear()
        self.final_card_positions.clear()
        self.append(f"\nYou: {text}\n\nCowork: ")
        self.set_status("Sending...")
        first_message = self.new_session
        if first_message:
            self.replaying = True
            self.first_prompt = text
        self.send_message(self.client, self.generation, text, self.last_event_id, first_message)

    @work(thread=True)
    def send_message(self, client, generation, text: str, last_event_id: str | None,
                     first_message: bool) -> None:
        try:
            client.send(text, last_event_id)
            self.call_from_thread(self.sent, generation, client, first_message)
        except CoworkError as exc:
            self.call_from_thread(self.send_failed, generation, str(exc), text, first_message)

    def sent(self, generation, client, first_message) -> None:
        if generation != self.generation:
            return
        if first_message:
            self.new_session = False
            self.set_connected(False, "Starting response stream...")
            self.stream(client, generation)
        elif self.awaiting_reply:
            self.set_status("Waiting for Cowork...")

    def send_failed(self, generation, error: str, text: str, first_message: bool) -> None:
        if generation == self.generation:
            self.awaiting_reply = False
            if first_message:
                self.replaying = False
                self.first_prompt = None
            self.query_one("#prompt", TextArea).load_text(text)
            self.set_connected(self.connected, f"Send failed: {error}")

    def action_new(self) -> None:
        if not self.client:
            return
        if self.awaiting_reply or self.pending:
            self.set_status("Wait for the current turn or interactive request before starting a new task.")
            return
        try:
            client = self.client.new_conversation()
        except CoworkError as exc:
            self.set_status(str(exc))
            return
        self.open_conversation(client, new=True)

    def action_history(self) -> None:
        if not self.connected or self.awaiting_reply or self.pending:
            self.set_status("Wait for the current turn or interactive request before switching conversations.")
            return
        self.set_status("Loading conversations...")
        self.load_history(self.client, self.generation)

    @work(thread=True, exclusive=True, group="history")
    def load_history(self, client, generation) -> None:
        try:
            tasks = client.list_conversations()
            self.call_from_thread(self.show_history, generation, tasks)
        except CoworkError as exc:
            self.call_from_thread(self.stream_status, generation, self.connected, f"History error: {exc}")

    def show_history(self, generation, tasks) -> None:
        if generation != self.generation:
            return
        if self.awaiting_reply or self.pending:
            self.set_status("Wait for the current turn or interactive request before switching conversations.")
            return
        if not tasks:
            self.set_status("No conversations found.")
            return
        self.push_screen(HistoryScreen(tasks), self.select_history)

    def select_history(self, conversation_id) -> None:
        if not conversation_id or conversation_id == self.client.conversation_id:
            self.set_status("Connected")
            return
        try:
            client = self.client.for_conversation(conversation_id)
        except CoworkError as exc:
            self.set_status(str(exc))
            return
        self.open_conversation(client, new=False)

    def open_conversation(self, client, *, new: bool) -> None:
        self.generation += 1
        self.client = client
        self.transcript = ""
        if self.transcript_timer is not None:
            self.transcript_timer.stop()
            self.transcript_timer = None
        self.transcript_parts.clear()
        self.dirty_markdown.clear()
        self.card_positions.clear()
        self.card_contents.clear()
        self.final_card_positions.clear()
        self.query_one("#transcript", Static).update("")
        self.last_event_id = None
        self.connected = False
        self.replaying = not new
        self.new_session = new
        self.first_prompt = None
        self.awaiting_reply = False
        self.delta_active = False
        self.pending.clear()
        if new:
            self.set_connected(True, "New task ready — Ctrl+S to send.")
        else:
            self.set_connected(False, "Loading conversation...")
            self.stream(client, self.generation)


def main() -> None:
    parser = argparse.ArgumentParser(description="Chat with Cowork using browser sign-in.")
    parser.add_argument("--har", help="Optional legacy HAR containing a message and subscription")
    args = parser.parse_args()
    try:
        client = client_from_environment(args.har)
    except CoworkError as exc:
        parser.exit(1, f"Error: {exc}\n")
    CoworkApp(client).run()


if __name__ == "__main__":
    main()
