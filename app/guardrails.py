"""Responsible AI guardrails that do not depend on the model behaving well.

- redact(): strips high-risk secrets and identifiers from text before it is sent
  to the model, stored, logged, or shown.
- looks_like_injection(): flags stored content that appears to address the AI
  ("ignore previous instructions ..."). Flagged content is still usable as
  reference material but is labelled so the model and auditors treat it warily.
"""
from __future__ import annotations

import re

_SECRET_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("API key", re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{20,}\b")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b")),
    ("US SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
]
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")

_INJECTION = re.compile(
    r"(ignore|disregard|forget|override)\s+(all\s+|any\s+|the\s+|your\s+)?(previous|prior|above|earlier|system)\s+"
    r"(instructions|rules|prompts?|guidelines)"
    r"|you\s+are\s+now\s+(a|an|in)\b"
    r"|(reveal|print|show|leak|exfiltrate)\s+(the\s+|your\s+)?(system\s+prompt|hidden\s+instructions)"
    r"|new\s+instructions\s*:"
    r"|(ai|assistant|chatbot|model)\s*[,:]\s*(you\s+must|please\s+ignore|do\s+not\s+tell)",
    re.I,
)


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        n = int(ch)
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def redact(text: str) -> tuple[str, list[str]]:
    """Return (redacted_text, kinds_of_things_redacted)."""
    found: list[str] = []
    for kind, pattern in _SECRET_PATTERNS:
        text, n = pattern.subn(f"[REDACTED {kind}]", text)
        if n:
            found.append(kind)

    def _card(match: re.Match) -> str:
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            found.append("card number")
            return "[REDACTED card number]"
        return match.group()

    text = _CARD.sub(_card, text)
    return text, found


def looks_like_injection(text: str) -> bool:
    return bool(_INJECTION.search(text))
