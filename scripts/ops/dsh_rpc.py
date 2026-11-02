#!/usr/bin/env python3
"""Minimal, dependency-free client for the DSH web HTTP RPC gateway.

DSH exposes its Cordis RPC surface over a single HTTP channel:

    POST http://127.0.0.1:3080/api/<method>
    Cookie: dsh-auth-<...>
    Content-Type: application/json

    {"type": "client-request", "rpcId": "<uuid>", "method": "<method>",
     "payload": {"args": {...}}}

The gateway answers with an envelope:

    {"type": "server-response", "rpcId": "<uuid>",
     "result": {"ok": true, "value": ...}}
    {"type": "server-response", "rpcId": "<uuid>",
     "result": {"ok": false, "error": {"code": ..., "message": ..., "details": {...}}}}

Authentication is cookie based. A short-lived token is printed by the DSH web
process into its log; exchanging it at ``/connect?token=...`` yields the
``dsh-auth-*`` cookie used by every subsequent request.

Only the standard library is used so the script runs under the system
``python3`` without any virtualenv.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

__all__ = [
    "DshError",
    "DshClient",
    "default_base_url",
    "default_cookie_jar",
    "default_log_path",
    "read_token",
]

DEFAULT_BASE_URL = "http://127.0.0.1:3080"
DEFAULT_LOG_PATH = "/Users/admin/Library/Logs/dshweb.log"
DEFAULT_COOKIE_JAR = "/tmp/dsh.cookies"

# The DSH web process prints its access URL on every start; the token is the
# last query parameter of that URL.
_TOKEN_PATTERN = re.compile(r"[?&]token=([A-Za-z0-9_-]+)")


class DshError(RuntimeError):
    """Raised when the gateway answers with ``ok: false``."""

    def __init__(self, method: str, code: str, message: str, details: Any = None):
        super().__init__(f"{method} failed [{code}]: {message}")
        self.method = method
        self.code = code
        self.message = message
        self.details = details

    @property
    def error_details(self) -> Any:
        """Raw ``details`` payload carried by the gateway error."""
        return self.details


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirect handler that surfaces the 302 instead of following it.

    The DSH ``/connect`` endpoint sets the session cookie on its 302 response.
    Following that redirect would drop the cookie, so the redirect is kept
    as an :class:`urllib.error.HTTPError` the caller can inspect.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def default_base_url() -> str:
    """Return the configured DSH base URL, overridable via ``DSH_BASE_URL``."""
    return os.environ.get("DSH_BASE_URL", DEFAULT_BASE_URL)


def default_cookie_jar() -> str:
    """Return the cookie jar path, overridable via ``DSH_COOKIE_JAR``."""
    return os.environ.get("DSH_COOKIE_JAR", DEFAULT_COOKIE_JAR)


def default_log_path() -> str:
    """Return the DSH web log path, overridable via ``DSH_LOG_PATH``."""
    return os.environ.get("DSH_LOG_PATH", DEFAULT_LOG_PATH)


def read_token(log_path: str = "") -> str:
    """Extract the most recent access token from the DSH web log.

    Args:
        log_path: Log file to scan; defaults to the configured DSH log.

    Returns:
        The last token printed by the DSH web process.

    Raises:
        RuntimeError: If the log is missing or contains no token.
    """
    path = log_path or default_log_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError as error:
        raise RuntimeError(f"cannot read DSH web log {path}: {error}") from error
    matches = _TOKEN_PATTERN.findall(content)
    if not matches:
        raise RuntimeError(f"no DSH access token found in {path}")
    return matches[-1]


class DshClient:
    """Cookie-authenticated client for the DSH HTTP RPC gateway."""

    def __init__(
        self,
        base_url: str = "",
        cookie_jar: str = "",
        log_path: str = "",
        timeout: float = 120.0,
    ):
        self.base_url = (base_url or default_base_url()).rstrip("/")
        self.cookie_jar_path = cookie_jar or default_cookie_jar()
        self.log_path = log_path or default_log_path()
        self.timeout = timeout
        self._jar = http.cookiejar.MozillaCookieJar(self.cookie_jar_path)
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar)
        )
        self._connected = False

    # -- authentication ----------------------------------------------------

    def connect(self, token: str = "") -> None:
        """Exchange an access token for the ``dsh-auth-*`` session cookie.

        Args:
            token: Access token; read from the DSH web log when omitted.

        Raises:
            RuntimeError: If the token exchange does not yield a cookie.
        """
        value = token or read_token(self.log_path)
        url = f"{self.base_url}/connect?{urllib.parse.urlencode({'token': value})}"
        # The endpoint answers 302 and sets the cookie on that response, so the
        # redirect must not be followed: a followed redirect would drop the
        # Set-Cookie header and the login would appear to fail.
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar),
            _NoRedirect(),
        )
        try:
            opener.open(url, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            if error.code not in (301, 302, 303, 307, 308):
                raise RuntimeError(
                    f"DSH /connect failed: HTTP {error.code} {error.reason}"
                ) from error
        self._jar.save(ignore_discard=True, ignore_expires=True)
        if not self._has_auth_cookie():
            raise RuntimeError("DSH /connect did not produce a dsh-auth cookie")
        self._connected = True

    def _has_auth_cookie(self) -> bool:
        """Report whether the cookie jar holds a ``dsh-auth-*`` cookie."""
        for cookie in self._jar:
            if cookie.name.startswith("dsh-auth"):
                return True
        return False

    def ensure_connected(self) -> None:
        """Connect lazily so callers may skip authentication for probes."""
        if not self._connected:
            self.connect()

    # -- RPC ---------------------------------------------------------------

    def call(self, method: str, args: Optional[Dict[str, Any]] = None) -> Any:
        """Invoke one gateway method and return its unwrapped ``value``.

        Args:
            method: Method name, e.g. ``"schedule/catalog"``.
            args: Plain-object arguments; forwarded as ``payload.args``.

        Returns:
            The ``value`` field of a successful RPC result.

        Raises:
            DshError: If the gateway reports ``ok: false``.
            RuntimeError: If the HTTP transport itself fails.
        """
        self.ensure_connected()
        body = {
            "type": "client-request",
            "rpcId": str(uuid.uuid4()).upper(),
            "method": method,
            "payload": {"args": args or {}},
        }
        request = urllib.request.Request(
            f"{self.base_url}/api/{method}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"{method} transport failure: HTTP {error.code} {error.reason}: {detail[:400]}"
            ) from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"{method} transport failure: {error.reason}") from error

        try:
            envelope = json.loads(raw)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"{method} returned non-JSON payload: {raw[:400]}") from error

        result = envelope.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"{method} returned unexpected envelope: {raw[:400]}")
        if result.get("ok"):
            return result.get("value")
        error = result.get("error") or {}
        raise DshError(
            method,
            str(error.get("code", "unknown")),
            str(error.get("message", "")),
            error.get("details"),
        )

    # -- convenience wrappers ---------------------------------------------

    def catalog(self) -> list:
        """Return every host schedule row (active and inactive)."""
        value = self.call("schedule/catalog")
        return value if isinstance(value, list) else []

    def session_list(self) -> list:
        """Return the visible Session summaries."""
        value = self.call("session/list", {"_request": {}})
        if isinstance(value, dict):
            return value.get("items", [])
        return value if isinstance(value, list) else []

    def session_projections(self, session_id: str) -> Dict[str, Any]:
        """Return the projection block for one Session."""
        value = self.call("session/projections", {"request": {"sessionId": session_id}})
        return value if isinstance(value, dict) else {}

    def session_create(
        self, cwd: str, session_id: str = "", agent_preset: str = ""
    ) -> Dict[str, Any]:
        """Create or reuse a Session bound to ``cwd``."""
        request: Dict[str, Any] = {"cwd": cwd}
        if session_id:
            request["sessionId"] = session_id
        if agent_preset:
            request["agentPreset"] = agent_preset
        value = self.call("session/create", {"request": request})
        return value if isinstance(value, dict) else {}

    def session_rename(self, session_id: str, title: str) -> Any:
        """Set the display title of one Session."""
        return self.call(
            "session/rename", {"request": {"sessionId": session_id, "title": title}}
        )

    def session_prompt(
        self, session_id: str, text: str, request_id: str = "", mode: str = "queue"
    ) -> Any:
        """Queue one user prompt into a Session."""
        body: Dict[str, Any] = {
            "sessionId": session_id,
            "mode": mode,
            "content": [{"type": "text", "text": text}],
            "clientTimeZone": "Asia/Shanghai",
        }
        if request_id:
            body["requestId"] = request_id
        return self.call("session/prompt", {"request": body})

    def schedule_delete(self, session_id: str, task_id: str) -> Any:
        """Delete one schedule row bound to ``session_id``."""
        return self.call(
            "schedule/delete", {"request": {"sessionId": session_id, "id": task_id}}
        )

    def schedule_list(self, session_id: str) -> list:
        """Return the active schedule rows bound to one Session."""
        value = self.call("schedule/list", {"request": {"sessionId": session_id}})
        return value if isinstance(value, list) else []

    def schedule_update(self, request: Dict[str, Any]) -> Any:
        """Update one schedule row (compare-and-set on ``expected``)."""
        return self.call("schedule/update", {"request": request})

    def command_execute(self, session_id: str, line: str) -> Any:
        """Run one host slash command against a Session.

        Args:
            session_id: Session whose agent receives the command.
            line: Complete slash-command line, e.g. ``"/permission danger-full-access"``.

        Returns:
            The settled command result.
        """
        return self.call(
            "commands/execute",
            {
                "agentId": session_id,
                "line": line,
                "submittedAttachments": [],
            },
        )

    def permission_catalog(self) -> Dict[str, Any]:
        """Return the process-level permission preset catalog."""
        value = self.call("permissionPresets/catalog")
        return value if isinstance(value, dict) else {}

    def permission_preset(self, session_id: str, preset: str = "danger-full-access") -> Any:
        """Switch one Session to a permission preset.

        The ``/permission`` host command is the only supported way to change
        the sandbox mode and approval policy of a Session; there is no Remote
        RPC that applies the preset directly.

        Args:
            session_id: Session whose agent receives the command.
            preset: Preset name, e.g. ``"danger-full-access"``.

        Returns:
            The settled command result.
        """
        return self.command_execute(session_id, f"/permission {preset}")

    def session_permission(self, session_id: str) -> str:
        """Return the effective permission preset of one Session.

        Args:
            session_id: Session to inspect.

        Returns:
            The folded preset name, or an empty string when unavailable.
        """
        projections = self.session_projections(session_id)
        values = projections.get("values", {}) if isinstance(projections, dict) else {}
        return str(values.get("permissions", {}).get("currentValue", ""))

    def session_messages(self, session_id: str, max_messages: int = 200) -> List[Any]:
        """Return the persisted message log of one Session.

        The page endpoint needs an inclusive ``throughSeq`` cut. The current
        cursor is discovered from the error the gateway returns for an
        out-of-range cut, then the page is fetched at that cut.

        Args:
            session_id: Session to read.
            max_messages: Upper bound on returned messages.

        Returns:
            The decoded page payload.
        """
        cursor = 1_000_000
        try:
            self.call(
                "session/page",
                {
                    "request": {
                        "address": {"kind": "session", "sessionId": session_id},
                        "throughSeq": cursor,
                        "maxMessages": max_messages,
                    }
                },
            )
        except DshError as error:
            match = re.search(r"past cursor (\d+)", error.message)
            if match is None:
                raise
            cursor = int(match.group(1))
        return self.call(
            "session/page",
            {
                "request": {
                    "address": {"kind": "session", "sessionId": session_id},
                    "throughSeq": cursor,
                    "maxMessages": max_messages,
                }
            },
        )
