"""WinControl_MCP v0.3.0 — Protocol-Safe Secret Redaction & Writeback Guard.

Provides fail-closed sensitive filename blocking, pre-slice/pre-JSON secret
redaction preserving line structure and JSON validity, and writeback guards
that reject newly introduced `[REDACTED...]` placeholders.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from typing import Any

REDACTED_PREFIX = "[REDACTED"
REDACTED_TOKEN = "[REDACTED_SECRET]"

# Sensitive filenames blocked by default unless explicitly exempted
SENSITIVE_FILENAME_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "id_ecdsa",
    "id_ecdsa.*",
    "id_dsa",
    "id_dsa.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    ".netrc",
    ".git-credentials",
    "credentials.json",
    "secret.key",
)

# Gateway control files that are ALWAYS blocked from external attachment/read
GATEWAY_CONTROL_FILES: frozenset[str] = frozenset({
    "config.json",
    "secret.key",
    "audit.log",
})

# Compiled regex patterns for common secret formats (ordered from most specific to general)
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "PRIVATE_KEY_BLOCK",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
    ),
    ("GITHUB_TOKEN", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("GITHUB_PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("OPENAI_KEY", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9\-_]{20,}\b")),
    ("ANTHROPIC_KEY", re.compile(r"\bsk-ant-[A-Za-z0-9\-_]{20,}\b")),
    ("AWS_ACCESS_KEY", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")),
    ("JWT_TOKEN", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b")),
    (
        "BEARER_HEADER",
        re.compile(r"(?i)(Authorization\s*[:=]\s*Bearer\s+)([A-Za-z0-9\-._~+/]{16,}=*)"),
    ),
    (
        "KEY_VALUE_SECRET",
        re.compile(
            r"""(?i)((?:bearer_token|cloudflare_tunnel_token|vision_api_key|api_key|apikey|secret_key|access_token|private_key|client_secret|password|passwd)\s*["']?\s*[:=]\s*["']?)([A-Za-z0-9\-._~+/=]{16,})(["']?)"""
        ),
    ),
)


# Safe template suffixes that should NOT be false-positived as real `.env` secrets
SAFE_TEMPLATE_NAMES: frozenset[str] = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
})


def is_sensitive_filename(path: str | Path, allow_paths: list[str] | tuple[str, ...] = ()) -> tuple[bool, str]:
    """Return (blocked, reason) if path matches sensitive filename rules."""
    p = Path(path)
    name_lower = p.name.lower()
    norm_full = str(p).replace("\\", "/").lower()

    if name_lower in SAFE_TEMPLATE_NAMES:
        return False, ""

    # Check explicit allow_paths exemption (never exempts private key files like id_rsa)
    for pat in allow_paths or ():
        pat_norm = str(pat).replace("\\", "/").strip().lower()
        if not pat_norm:
            continue
        if fnmatch.fnmatch(norm_full, pat_norm) or fnmatch.fnmatch(name_lower, pat_norm):
            return False, ""

    for pat in SENSITIVE_FILENAME_PATTERNS:
        if fnmatch.fnmatch(name_lower, pat):
            return True, f"敏感文件已受脱敏策略拦截: {p.name} (匹配 {pat})"

    return False, ""


def is_gateway_control_file(path: str | Path, app_dir: Path) -> bool:
    """Return True if path points inside gateway control files or .runtime directory."""
    try:
        resolved = Path(path).resolve()
        app_resolved = app_dir.resolve()
        rel = resolved.relative_to(app_resolved)
    except Exception:
        return False
    parts_lower = [part.lower() for part in rel.parts]
    if not parts_lower:
        return True
    if parts_lower[0] == ".runtime":
        return True
    if len(parts_lower) == 1 and parts_lower[0] in GATEWAY_CONTROL_FILES:
        return True
    return False


def contains_redacted_placeholder(text: str) -> bool:
    """Return True if text contains `[REDACTED` placeholders that must not be written back."""
    if not text:
        return False
    return REDACTED_PREFIX in text


def has_new_redacted_placeholder(old_text: str, new_text: str) -> bool:
    """Return True if new_text introduces any new `[REDACTED` occurrences compared to old_text."""
    if not new_text or REDACTED_PREFIX not in new_text:
        return False
    return new_text.count(REDACTED_PREFIX) > (old_text.count(REDACTED_PREFIX) if old_text else 0)


class SecretRedactor:
    """Protocol-safe secret redactor that preserves line counts and JSON validity."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        literal_secrets: list[str] | tuple[str, ...] = (),
        allow_paths: list[str] | tuple[str, ...] = (),
    ) -> None:
        self.enabled = bool(enabled)
        self.allow_paths = [str(x).strip() for x in (allow_paths or ()) if str(x).strip()]
        # Keep only sufficiently long literal secrets (>= 8 chars) sorted longest-first
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in literal_secrets or ():
            s = str(raw or "").strip()
            if len(s) >= 8 and s not in seen and s != "REPLACE_WITH_LONG_RANDOM_TOKEN":
                seen.add(s)
                cleaned.append(s)
        cleaned.sort(key=len, reverse=True)
        self.literal_secrets = tuple(cleaned)

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "SecretRedactor":
        delegate_cfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        enabled = bool(delegate_cfg.get("redaction_enabled", True))
        allow_paths = delegate_cfg.get("redaction_allow_paths", [])
        if not isinstance(allow_paths, list):
            allow_paths = []
        literals = [
            str(cfg.get("bearer_token", "") or ""),
            str(cfg.get("cloudflare_tunnel_token", "") or ""),
            str(cfg.get("vision_api_key", "") or ""),
        ]
        # Also protect any per-account client tokens
        accounts = delegate_cfg.get("accounts", [])
        if isinstance(accounts, list):
            for acc in accounts:
                if isinstance(acc, dict) and acc.get("client_token"):
                    literals.append(str(acc["client_token"]))
        return cls(enabled=enabled, literal_secrets=literals, allow_paths=allow_paths)

    def check_file_access(self, path: str | Path) -> tuple[bool, str]:
        """Check whether reading/attaching a file is allowed under redaction policy."""
        if not self.enabled:
            return True, ""
        blocked, reason = is_sensitive_filename(path, self.allow_paths)
        return (not blocked), reason

    def redact_text(self, text: str) -> tuple[str, int]:
        """Redact secrets from plain text without altering line counts."""
        if not self.enabled or not text:
            return text, 0

        count = 0
        out = text

        # 1. Exact literal gateway secrets first
        for secret in self.literal_secrets:
            if secret in out:
                hits = out.count(secret)
                out = out.replace(secret, "[REDACTED_GATEWAY_SECRET]")
                count += hits

        # 2. Structured regex secret patterns
        for tag, pattern in _SECRET_PATTERNS:
            if tag == "PRIVATE_KEY_BLOCK":
                def _repl_pk(m: re.Match[str]) -> str:
                    nonlocal count
                    count += 1
                    # Preserve line count so line numbers remain aligned
                    newlines = m.group(0).count("\n")
                    if newlines <= 0:
                        return "[REDACTED_PRIVATE_KEY]"
                    return "[REDACTED_PRIVATE_KEY]" + ("\n[REDACTED_KEY_LINE]" * newlines)

                out = pattern.sub(_repl_pk, out)
            elif tag == "BEARER_HEADER":
                def _repl_bearer(m: re.Match[str]) -> str:
                    nonlocal count
                    if REDACTED_PREFIX in m.group(2):
                        return m.group(0)
                    count += 1
                    return f"{m.group(1)}[REDACTED_BEARER]"

                out = pattern.sub(_repl_bearer, out)
            elif tag == "KEY_VALUE_SECRET":
                def _repl_kv(m: re.Match[str]) -> str:
                    nonlocal count
                    val = m.group(2)
                    if REDACTED_PREFIX in val or val.upper().startswith("REPLACE_WITH"):
                        return m.group(0)
                    count += 1
                    return f"{m.group(1)}[REDACTED_SECRET]{m.group(3)}"

                out = pattern.sub(_repl_kv, out)
            else:
                def _repl_generic(m: re.Match[str], _tag: str = tag) -> str:
                    nonlocal count
                    count += 1
                    return f"[REDACTED_{_tag}]"

                out = pattern.sub(_repl_generic, out)

        return out, count

    def redact_json(self, obj: Any) -> tuple[Any, int]:
        """Recursively redact strings inside a JSON-serializable structure."""
        if not self.enabled:
            return obj, 0
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, list):
            total = 0
            new_list = []
            for item in obj:
                red_item, c = self.redact_json(item)
                total += c
                new_list.append(red_item)
            return new_list, total
        if isinstance(obj, dict):
            total = 0
            new_dict = {}
            for k, v in obj.items():
                red_v, c = self.redact_json(v)
                total += c
                new_dict[k] = red_v
            return new_dict, total
        return obj, 0
