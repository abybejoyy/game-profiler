"""Secret redaction for logs and output files."""
from __future__ import annotations

import logging
import re

R = "[REDACTED]"
_KEY = r"[\w.\-]*(?:password|passwd|pwd|passphrase|secret|token|api[_\-]?key|access[_\-]?key|credential)[\w.\-]*"

_RULES = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), R),
    (re.compile(r"@(?:pv|rv|dv|mv)@ \d+ @db\.(?:user|password|ticket)@[^\n]*"), "@db.secret@ " + R),
    (re.compile(r"\bdvk_[A-Za-z0-9_\-]{4,}"), R),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}"), R),
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"), R),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), R),
    (re.compile(r"(?i)(\bauthorization\s*[\"']?\s*[:=]\s*[\"']?)(?:(?:bearer|basic|token|negotiate)\s+)?[^\s,;\"']+"),
     r"\1" + R),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]{6,}"), r"\1 " + R),
    (re.compile(r"(?i)((?:X-Amz-(?:Signature|Credential|Security-Token)|AWSAccessKeyId|Signature|"
                r"sig|sv-token)=)[^&\s\"']+"), r"\1" + R),
    (re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s:@\"']+:[^/\s@\"']+@"), r"\1" + R + "@"),
    (re.compile(r"(?i)(\bP4PASSWD\b\s*[=:]\s*)[^\s]+"), r"\1" + R),
    (re.compile(r"(?i)(\s-P\s+)[^\s]+"), r"\1" + R),
    (re.compile(r"(?i)(" + _KEY + r")([\"']?\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&\"']+)"),
     r"\1\2" + R),
]


def redact_text(s) -> str:
    if s is None:
        return s
    if not isinstance(s, str):
        s = str(s)
    for rx, repl in _RULES:
        s = rx.sub(repl, s)
    return s


class _RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        record.msg = redact_text(msg)
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = redact_text(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True


_installed = None


def install_logging_filter() -> logging.Filter:
    """Attach the redaction filter to the root logger and its handlers (idempotent), and
    wrap the log-record factory so every logger is covered."""
    global _installed
    if _installed is not None:
        for h in logging.getLogger().handlers:
            if _installed not in h.filters:
                h.addFilter(_installed)
        return _installed
    flt = _RedactFilter()
    root = logging.getLogger()
    root.addFilter(flt)
    for h in root.handlers:
        h.addFilter(flt)
    old = logging.getLogRecordFactory()

    def factory(*a, **k):
        rec = old(*a, **k)
        flt.filter(rec)
        return rec

    logging.setLogRecordFactory(factory)
    _installed = flt
    return flt
