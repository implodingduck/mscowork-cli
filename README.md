# Microsoft Cowork TUI

An experimental Textual chat client for Microsoft Cowork. It uses undocumented
runtime requests and is not an official Microsoft API.

## Setup

Requires Python 3.10+ and a Cowork account. Install dependencies:

```sh
python -m pip install -r requirements.txt
python -m playwright install chromium
```

Start the app and sign in to Cowork in the browser window:

```sh
./run.sh
```

The browser uses a temporary session and closes when sign-in completes; the
runtime configuration and token are kept in memory. The TUI starts a new task
when you send your first message. If the web app doesn't expose connector
settings during sign-in, runtime defaults are used.

Enter inserts a newline; Ctrl+S sends, Ctrl+N starts a new task, Ctrl+H lists
conversations, Ctrl+R reopens a pending question or approval, and Ctrl+Q quits.
Conversation history is replayed from Cowork when a session opens. Approvals
are for one action only; questions can be answered with option numbers or custom
text. Tokens expire; restart and sign in again if authentication fails.

## Limitations

Assistant responses use Markdown, and Adaptive Cards are displayed inline with
their text, columns, facts, tables, and links. Images are represented by their
descriptions. An orange `!` marks card content or actions that may require
the browser.
Standard Cowork questions and tool approvals are supported, but other
interactive event types may also require the browser. Attachments, automatic
token refresh, and stream reconnection are not implemented. If the stream
closes, restart the app. A successful submission is not proof that the turn
completed; watch the status line.
