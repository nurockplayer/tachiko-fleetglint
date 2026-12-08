"""Redact secrets from text before it is shown or copied (docs/spec.md §9).

Ported from tachiko-harness share/redact.py (same author): credential-named environment
values, token shapes and whole PEM private-key blocks become "[redacted]".
"""
import hmac
import json
import os
import re
from functools import lru_cache
from threading import Lock

REPLACEMENT = "[redacted]"
NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|_KEY$|CREDENTIAL|AUTH", re.I)
BEGIN_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
END_KEY = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
_JSON_ESCAPE = re.compile(
    r"\\u(?i:d[89ab][0-9a-f]{2})\\u(?i:d[c-f][0-9a-f]{2})"
    r'|\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])'
)
_INCOMPLETE_ESCAPE = re.compile(r"[\ud800-\udbff]?(?:\\(?:u[0-9a-fA-F]{0,3})?|\ufffd)\Z|[\ud800-\udbff]\Z")
# Header whitespace may fold onto an indented continuation line, never onto the next header.
_HEADER_SPACE = r"(?:[ \t]|\r?\n[ \t])"
# The value is never the next Authorization field name; that header is matched on its own.
_AUTHORIZATION_PREFIX = rf"(?i)(authorization:{_HEADER_SPACE}*(?:bearer|basic){_HEADER_SPACE}+)(?!authorization:)"
_EXCERPT_AUTHORIZATION = re.compile(_AUTHORIZATION_PREFIX + r'([^\s"]+)')
_EXCERPT_PEM = re.compile(
    rf"{BEGIN_KEY.pattern}.*?(?:{END_KEY.pattern}|\Z)"
    rf"|\A(?:(?!{BEGIN_KEY.pattern}).)*?{END_KEY.pattern}", re.S,
)
_TOKEN_PARTS = (
    (*"sk-ant-", r"[A-Za-z0-9_-]{20,}"),
    (*"gh", "[pousr]", "_", r"[A-Za-z0-9]{20,}"),
    (*"github_pat_", r"[A-Za-z0-9_]{20,}"),
    (*"sk-", r"[A-Za-z0-9_-]{20,}"),
    (*"AIza", r"[0-9A-Za-z_-]{35}"),
    (*"npm_", r"[A-Za-z0-9]{36}"),
    (*"AKIA", r"[0-9A-Z]{16}"),
    (*"xox", "[abprs]", "-", r"[A-Za-z0-9-]{10,}"),
    (*"glpat-", r"[A-Za-z0-9_-]{20,}"),
    (*"eyJ", r"[A-Za-z0-9_-]{8,}", r"\.", *"eyJ", r"[A-Za-z0-9_-]{8,}",
     r"\.", r"[A-Za-z0-9_-]{8,}"),
)
_TOKEN_SHAPES = tuple(re.compile("".join(parts)) for parts in _TOKEN_PARTS)
SHAPES = tuple((pattern, REPLACEMENT) for pattern in _TOKEN_SHAPES) + (
    (re.compile(_AUTHORIZATION_PREFIX + r"\S+"), r"\1" + REPLACEMENT),
)


def _cutoff_shape(parts):
    # The cut can fall between regex atoms or inside a repeated character class.
    suffix = ""
    for part in reversed(parts):
        part = re.sub(r"\{(\d+)\}", r"{0,\1}", part)
        part = re.sub(r"\{\d+,\}", "{0,}", part)
        suffix = f"(?:{part}{suffix})?"
    return suffix


_CUTOFF_TOKEN = re.compile(r"(?=.{4})(?:" + "|".join(map(_cutoff_shape, _TOKEN_PARTS)) + r")\Z")


def redact(text, env=None):
    """Return (redacted text, number of secret occurrences replaced)."""
    return with_credentials(text, credential_values(env))


def with_credentials(text, values):
    text, pem_count = _redact_pem(text)
    text, count = _redact_text(text, values, SHAPES)
    return text, pem_count + count


def _redact_text(text, values, shapes):
    count = 0
    for value in values:
        text, replaced = re.subn(re.escape(value), REPLACEMENT, text)
        count += replaced
    for pattern, replacement in shapes:
        text, replaced = pattern.subn(replacement, text)
        count += replaced
    return text, count


def json_excerpt(text, values, limit):
    """Redact credentials in a possibly incomplete JSON excerpt, preserving its spelling."""
    at_cutoff = len(text.encode("utf-8", "surrogatepass")) >= limit
    pattern = re.compile("|".join(re.escape(value) for value in values)) if values else None
    decoded = text
    offsets = list(range(len(text) + 1))
    spans = []
    while True:
        # An environment value can itself contain literal JSON escape sequences.
        if pattern is not None:
            spans.extend((offsets[m.start()], offsets[m.end()]) for m in pattern.finditer(decoded))
        # Another decoding pass can consume the first character of a token.
        for detector in _TOKEN_SHAPES:
            spans.extend((offsets[m.start()], offsets[m.end()]) for m in detector.finditer(decoded))
        if at_cutoff:
            # The byte cutoff can leave an incomplete UTF-8 character or JSON escape.
            incomplete = _INCOMPLETE_ESCAPE.search(decoded)
            cutoff_ends = (len(decoded), incomplete.start()) if incomplete else (len(decoded),)
            for end in cutoff_ends:
                spans.extend((offsets[start], len(text)) for start in _credential_prefix_starts(decoded, values, end))
                if match := _CUTOFF_TOKEN.search(decoded, 0, end):
                    spans.append((offsets[match.start()], len(text)))
        parts = []
        next_offsets = [0]
        end = 0
        # Map each layer's character boundaries back to the original excerpt.
        for escape in _JSON_ESCAPE.finditer(decoded):
            parts.append(decoded[end:escape.start()])
            next_offsets.extend(offsets[end + 1:escape.start() + 1])
            parts.append(json.loads(f'"{escape[0]}"'))
            end = escape.end()
            next_offsets.append(offsets[end])
        if end == 0:
            break
        parts.append(decoded[end:])
        next_offsets.extend(offsets[end + 1:])
        decoded = "".join(parts)
        offsets = next_offsets

    spans.extend((offsets[m.start()], offsets[m.end()]) for m in _EXCERPT_PEM.finditer(decoded))
    # Decoded separators determine where the Authorization value ends.
    spans.extend((offsets[m.start(2)], offsets[m.end(2)]) for m in _EXCERPT_AUTHORIZATION.finditer(decoded))

    parts = []
    end = 0
    for start, stop in sorted(spans):
        if start >= end:
            parts.extend((text[end:start], REPLACEMENT))
        end = max(end, stop)
    parts.append(text[end:])
    return "".join(parts)


def _credential_prefix_starts(text, values, end):
    for value in values:
        for length in range(min(end, len(value) - 1), 3, -1):
            if text.endswith(value[:length], 0, end):
                yield end - length
                break


def credential_values(env=None):
    env = os.environ if env is None else env
    found = (value for name, value in env.items() if len(value) >= 8 and NAME.search(name))
    return tuple(sorted(found, key=len, reverse=True))


@lru_cache(maxsize=4096)
def contains_secret(text, values):
    return with_credentials(text, values)[1] > 0


class OpaqueTokens:
    """Process-local aliases for secret-bearing names and lookup IDs."""

    def __init__(self):
        self._key = os.urandom(32)
        self._tokens = {}
        self._originals = {}
        self._lock = Lock()

    def encode(self, original, reserved=()):
        with self._lock:
            token = self._tokens.get(original)
            if token is not None and token not in reserved:
                return token
            digest = hmac.digest(self._key, original.encode("utf-8", "surrogatepass"), "sha256").hex()
            for length in range(12, len(digest) + 1):
                token = f"[redacted:{digest[:length]}]"
                if token not in reserved and self._originals.get(token, original) == original:
                    self._originals[token] = original
                    self._tokens.setdefault(original, token)
                    return token
        raise RuntimeError("exhausted opaque redaction token")

    def resolve(self, value):
        return self._originals.get(value, value)


def _redact_pem(text):
    """Collapse each private-key block to one replacement, including an unterminated block."""
    lines = text.splitlines(keepends=True)
    first_begin = next((i for i, line in enumerate(lines) if BEGIN_KEY.search(line)), len(lines))
    in_key = any(END_KEY.search(line) for line in lines[:first_begin])
    out = [REPLACEMENT] if in_key else []
    count = 1 if in_key else 0
    for line in lines:
        if in_key:
            if END_KEY.search(line):
                out.append(_line_ending(line))
                in_key = False
            continue
        if BEGIN_KEY.search(line):
            out.append(REPLACEMENT)
            count += 1
            if END_KEY.search(line):
                out.append(_line_ending(line))
            else:
                in_key = True
            continue
        out.append(line)
    return "".join(out), count


def _line_ending(line):
    return line[len(line.rstrip("\r\n")):]
