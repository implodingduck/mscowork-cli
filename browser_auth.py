"""Discover the Cowork runtime through the Microsoft web application."""

from __future__ import annotations

import base64
import binascii
import json
import math
import threading
import time
import urllib.parse

from cowork_client import CoworkError, RuntimeContext, runtime_base


_RUNTIME_PATHS = {
    "/v1/settings", "/v1/tasks/live", "/v1/mru/subscribe", "/v1/models",
    "/v1/prewarm", "/v1/subscribe", "/v1/messages",
}
_CONTEXT_HEADERS = {
    "x-aether-remote-browser-state", "x-connectors-config", "x-container-config",
    "x-copilot-timezone", "x-cowork-cti-version", "x-cowork-host-instance-id",
    "x-cowork-host-type", "x-cowork-instance-id",
}


def validate_token(token: str, tenant_id: str | None = None,
                   user_id: str | None = None) -> tuple[str, str]:
    """Read identity metadata from a token captured on a successful gateway request.

    The claims are not signature-verified and are not used as authentication
    evidence; the Cowork gateway validates the token.
    """
    try:
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError("not a JWT")
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
        if (not isinstance(claims, dict) or type(claims.get("exp")) not in (int, float)
            or not math.isfinite(claims["exp"])
            or not isinstance(claims.get("tid"), str) or not claims["tid"]
            or not isinstance(claims.get("oid"), str) or not claims["oid"]):
            raise ValueError("missing identity or expiry")
    except (ValueError, TypeError, binascii.Error, UnicodeError) as exc:
        raise CoworkError("The browser provided an invalid Cowork token.") from exc

    if ((tenant_id and claims["tid"].lower() != tenant_id.lower())
        or (user_id and claims["oid"].lower() != user_id.lower())):
        raise CoworkError("The signed-in account does not match the expected Cowork account.")
    if claims["exp"] <= time.time() + 30:
        raise CoworkError("The browser provided an expired Cowork token.")
    return claims["tid"], claims["oid"]


def _connectors_config(value: str) -> dict:
    try:
        encoded = value + "=" * (-len(value) % 4)
        config = json.loads(base64.b64decode(encoded, altchars=b"-_", validate=True))
    except (ValueError, TypeError, binascii.Error, UnicodeError) as exc:
        raise CoworkError("Cowork provided invalid connector settings.") from exc
    if not isinstance(config, dict):
        raise CoworkError("Cowork provided invalid connector settings.")
    return config


def browser_sign_in(client, stopping: threading.Event, timeout: float = 300,
                    settle_timeout: float = 4) -> RuntimeContext:
    """Open Cowork and capture its authenticated runtime context in memory."""
    from playwright.sync_api import Error, sync_playwright

    tenant_id = client.message_headers.get("x-tenant-id") if client else None
    user_id = client.message_headers.get("x-user-id") if client else None
    if client and (not tenant_id or not user_id):
        raise CoworkError("The HAR message is missing the account or tenant identifier.")

    captured = None
    captured_at = None
    ready = False
    capture_error = None

    def on_response(response):
        nonlocal captured, captured_at, ready, capture_error
        url = urllib.parse.urlsplit(response.url)
        if url.path not in _RUNTIME_PATHS or response.request.method not in {"GET", "POST"}:
            return
        try:
            base_url = runtime_base(response.url)
        except CoworkError:
            return
        if client and base_url != client.base_url:
            return
        if not 200 <= response.status < 300:
            return
        try:
            headers = response.request.all_headers()
            scheme, _, token = headers.get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not token:
                return
            tid, oid = validate_token(token, tenant_id, user_id)
            validate_token(token, headers.get("x-tenant-id"), headers.get("x-user-id"))
            same_account = (captured is not None and captured.base_url == base_url
                            and captured.tenant_id.lower() == tid.lower()
                            and captured.user_id.lower() == oid.lower())
            if not same_account:
                captured_at = time.monotonic()
                ready = False
            context_headers = dict(captured.headers) if same_account else {}
            context_headers.update({k: v for k, v in headers.items()
                                    if k in _CONTEXT_HEADERS and v})
            connectors = captured.connectors_config if same_account else None
            if headers.get("x-connectors-config"):
                connectors = _connectors_config(headers["x-connectors-config"])
            captured = RuntimeContext(base_url, token, tid, oid, context_headers, connectors)
            ready = ready or bool(client or url.path == "/v1/prewarm"
                                  or (url.path == "/v1/subscribe" and connectors is not None))
        except (Error, CoworkError) as exc:
            capture_error = CoworkError(f"Could not capture Cowork sign-in: {exc}")

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                context = browser.new_context()
                page = context.new_page()
                context.on("response", on_response)
                page.goto("https://copilot.cloud.microsoft/cowork/", wait_until="domcontentloaded", timeout=60000)
                deadline = time.monotonic() + timeout
                while not stopping.is_set():
                    if capture_error:
                        raise capture_error
                    if captured and (ready or time.monotonic() - captured_at >= settle_timeout):
                        return captured
                    if page.is_closed():
                        raise CoworkError("The sign-in browser was closed before authentication completed.")
                    if time.monotonic() >= deadline:
                        raise CoworkError("Browser sign-in timed out before Cowork loaded.")
                    page.wait_for_timeout(250)
                raise CoworkError("Browser sign-in cancelled.")
            finally:
                browser.close()
    except Error as exc:
        raise CoworkError(f"Browser sign-in failed: {exc}") from exc
