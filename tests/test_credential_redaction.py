"""Regression guard: credentials must never become user-facing output."""

from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_FILES = (
    ROOT / "credentials/auth.py",
    ROOT / "bot.py",
    ROOT / "execution/executor.py",
    ROOT / "storage/evaluation_store.py",
    ROOT / "credentials/key_store.py",
    ROOT / "scheduler/symbol_control.py",
    # The Mini App HTTP surface is where a user's key ENTERS the system: the
    # router, the readers it serves and the static/asset server must be covered
    # by the same guard as the bot itself.
    ROOT / "api/server.py",
    ROOT / "api/readers.py",
)


def test_no_credential_interpolation_in_user_output_or_logs():
    """A future reply/log must not accidentally contain decrypted credentials."""
    forbidden = re.compile(
        r"(?:reply_text|reply_document|send_message|caption\s*=|print\s*\(|logger\.)[^\n]*"
        r"(?:\{\s*(?:api_key|secret|api_secret|keys)\b|\b(?:api_key|secret|api_secret)\s*[,)]|"
        r"get_api_keys\s*\()",
        re.IGNORECASE,
    )
    violations = []
    for path in PRODUCTION_FILES:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if forbidden.search(line):
                violations.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not violations, "credential may leak through output: " + " | ".join(violations)


def test_export_code_removes_credential_table_before_delivery():
    source = (ROOT / "storage/evaluation_store.py").read_text(encoding="utf-8")
    assert 'DELETE FROM user_api_keys' in source


# ── Mini App specific guards ──────────────────────────────────────────────


def test_miniapp_never_returns_a_stored_key_in_a_response():
    """No ``_send`` payload may be built from the decrypted key."""
    source = (ROOT / "api/server.py").read_text(encoding="utf-8")
    offenders = [
        line.strip()
        for line in source.splitlines()
        if "self._send(" in line and re.search(r"api_key|secret", line)
    ]
    assert not offenders, "response body built from credentials: " + " | ".join(offenders)


def test_miniapp_never_logs_the_init_data_bearer_token():
    """initData authenticates every call — it must never be printed."""
    source = (ROOT / "api/server.py").read_text(encoding="utf-8")
    offenders = [
        line.strip()
        for line in source.splitlines()
        if re.search(r"print\s*\(|logger\.", line)
        and re.search(r"init[_ ]?data|X-Telegram-Init-Data", line, re.IGNORECASE)
    ]
    assert not offenders, "initData may leak into the log: " + " | ".join(offenders)


def test_key_post_route_does_not_print_the_exception_text():
    """A crashing /api/key request must log its TYPE only (the body is a secret)."""
    source = (ROOT / "api/server.py").read_text(encoding="utf-8")
    assert 'detail = (type(exc).__name__ if parsed.path == "/api/key"' in source
    assert 'f"[MINIAPP] POST {parsed.path} failed: {detail}"' in source
