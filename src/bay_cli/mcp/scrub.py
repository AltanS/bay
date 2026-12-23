"""Secret redaction for tool output, logs and structured data.

Two rules work together. Known token shapes (PEM, vault blocks, provider tokens, URL
credentials) are redacted wherever they appear. Everything else is redacted by the
*name* next to it: ``is_sensitive_key`` decides, for a JSON key and for ``KEY=value``
text alike, so both paths agree.

When in doubt the scrubber redacts too much. Static Bay docs, which are full of
example keys, skip it through ``scrub_exempt`` on their spec.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Callable, Iterable, Mapping
from itertools import pairwise
from typing import Any, Final
from urllib.parse import quote

REDACTED: Final = "[REDACTED]"
_MIN_LITERAL_CHARS: Final = 4

# ── which names hide a secret ───────────────────────────────────────────────

#: Distinctive enough to match inside a longer name, with separators removed.
_SENSITIVE_FRAGMENTS: Final = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "token",
    "credential",
    "apikey",
    "privatekey",
    "accesskey",
    "encryptionkey",
    "authkey",
)
#: Only as a whole word: ``pass`` is also in "bypass", ``auth`` in "author".
_SENSITIVE_WORDS: Final = frozenset(
    {"pass", "pwd", "auth", "authorization", "cookie", "cookies", "creds", "htpasswd"}
)
#: ``<word>_key`` names that hold key material.
_KEY_PREFIXES: Final = frozenset(
    {"app", "cookie", "hmac", "jwt", "master", "session", "shared", "signing"}
)
_SAFE_KEYS: Final = frozenset(
    {
        "approval_digest",
        "auth_mode",
        "author",
        "bayd_token_env_set",
        "config_hash",
        "has_token",
        "manifest_id",
        "oldpwd",
        "plan_id",
        "plan_sha256",
        "pwd",
        "sha256",
        "signing_key_id",
        "token_count",
        "vault_pass_present",
    }
)
#: Last words that turn the name into a fact *about* a secret: where it is, how many.
_SAFE_LAST_WORDS: Final = frozenset(
    {
        "at",
        "count",
        "env",
        "expires",
        "expiry",
        "file",
        "mode",
        "name",
        "names",
        "path",
        "present",
        "ref",
        "source",
        "ttl",
        "type",
    }
)
_CAMEL_RE: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORD_SPLIT_RE: Final = re.compile(r"[^a-z0-9]+")
#: ``DB_PASSWORD`` in a list of secrets is the name of one, not its value.
_ENV_NAME_RE: Final = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")


def is_sensitive_key(name: str) -> bool:
    """True when a value stored under ``name`` must not leave this machine."""
    words = [w for w in _WORD_SPLIT_RE.split(_CAMEL_RE.sub("_", name).lower()) if w]
    if not words or "_".join(words) in _SAFE_KEYS or words[-1] in _SAFE_LAST_WORDS:
        return False
    if not _SENSITIVE_WORDS.isdisjoint(words):
        return True
    joined = "".join(words)
    if any(fragment in joined for fragment in _SENSITIVE_FRAGMENTS):
        return True
    return any(word == "key" and before in _KEY_PREFIXES for before, word in pairwise(words))


# ── token shapes ────────────────────────────────────────────────────────────
#
# Repeats that can start again at many places have an upper bound, so hostile log
# text cannot make a pattern take quadratic time.

_NL: Final = r"(?:\r?\n|\\r|\\n)"  # a real line end, or one escaped inside JSON
_PEM_BEGIN: Final = r"-----BEGIN (?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)?-----"
_PEM_END: Final = r"-----END (?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)?-----"
#: No END line means the text was cut inside the key, so everything after BEGIN goes.
_PEM_RE: Final = re.compile(rf"{_PEM_BEGIN}[\s\S]*?(?:{_PEM_END}|\Z)")
#: The other half: a log tail that starts inside a key.
_PEM_TAIL_RE: Final = re.compile(
    rf"(?m)^(?:[ \t]*[A-Za-z0-9+/=]+[ \t]*\r?\n){{0,128}}[ \t]*{_PEM_END}"
)
_VAULT_RE: Final = re.compile(
    rf"\$ANSIBLE_VAULT;[^\s\\\"']+(?:(?:{_NL}|[ \t])+[0-9a-f]{{2,}}(?![^\s\\\"']))*"
)
#: One line of a vault block without its header. Not 64 or 128, which are digests.
_VAULT_BODY_RE: Final = re.compile(r"(?m)^([ \t]*)[0-9a-f]{80}(?=[ \t]*\r?$)")

_TOKEN_RES: Final = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?<![A-Za-z0-9])eyJ[\w-]{1,4096}+\.eyJ[\w-]{1,65536}+\.[\w-]+",  # JWT
        r"(?<!\d)\d{8,12}:[A-Za-z0-9_-]{30,}",  # Telegram bot
        r"(?<![A-Za-z0-9])gh[opsur]_[A-Za-z0-9]{16,}",
        r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{16,}",
        r"(?<![A-Za-z0-9])gl(?:pat|dt|rt|rtr|cbt|ptt|ft|oas|soat|agent)-[A-Za-z0-9_.-]{16,}",
        r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}",
        r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{30,}",
        r"(?<![A-Za-z0-9])ya29\.[0-9A-Za-z_-]{16,}",
        r"(?<![A-Za-z0-9])GOCSPX-[0-9A-Za-z_-]{16,}",
        r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}",  # OpenAI, Anthropic, OpenRouter
        r"(?<![A-Za-z0-9])[rs]k_(?:live|test)_[A-Za-z0-9]{16,}",  # Stripe
        r"(?<![A-Za-z0-9])xox[a-z]-[A-Za-z0-9-]{10,}",
        r"(?<![A-Za-z0-9])xapp-[A-Za-z0-9-]{10,}",
        r"(?<![A-Za-z0-9])[th]skey-[A-Za-z0-9_-]{10,}",  # Tailscale, Headscale
        r"(?<![A-Za-z0-9])dckr_[a-z]{2,4}_[A-Za-z0-9_-]{16,}",
        r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{30,}",
        r"(?<![A-Za-z0-9])AGE-SECRET-KEY-1[0-9A-Z]{20,}",
        r"\$\$?2[abxy]\$\$?\d{2}\$\$?[./A-Za-z0-9]{53}",  # bcrypt, also with Compose `$$`
    )
)
_WEBHOOK_RES: Final = (
    re.compile(r"(?i)(https?://hooks\.slack(?:-gov)?\.com/)[^\s\"'<>\\]+"),
    re.compile(r"(?i)(https?://(?:\w+\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/)[^\s\"'<>\\]+"),
    re.compile(r"(?i)(https?://api\.telegram\.org/(?:file/)?bot)[^\s\"'<>\\/]+"),
)
#: ``scheme://user:password@``, user optional. A greedy match to the last ``@`` of the
#: word keeps a password with an ``@`` whole; ``host:8080/path@x`` is a port, not one.
_URL_CREDENTIALS_RE: Final = re.compile(
    r"(?i)(?<![a-z0-9])([a-z][a-z0-9+.-]{0,31}://[^\s/@:\"'<>\\]*:)"
    r"(?!\d{1,5}[/?#])[^\s\"'<>\\]{1,1024}@"
)
#: ``https://<token>@host``: long enough not to be a login name.
_URL_TOKEN_RE: Final = re.compile(r"(?i)(https?://)[^\s/@:\"'<>\\]{16,1024}@")
_URL_QUERY_RE: Final = re.compile(
    r"(?i)([?&](?:key|sig|signature|x-amz-signature|x-amz-credential)=)[^&\s\"'<>\\#]+"
)
_BEARER_RE: Final = re.compile(r"(?i)\b(bearer[ \t]+)[A-Za-z0-9._~+/=-]{6,}")
_BASIC_RE: Final = re.compile(r"(?i)\b(basic[ \t]+)([A-Za-z0-9+/_-]{4,}={0,2})")


def _redact_basic(match: re.Match[str]) -> str:
    """Basic credentials decode to ``user:password``; "basic settings" does not."""
    raw = match[2].rstrip("=").replace("-", "+").replace("_", "/")
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True)
    except (binascii.Error, ValueError):
        return match[0]
    return f"{match[1]}{REDACTED}" if b":" in decoded else match[0]


# ── KEY=value, KEY: value, "key": "value" ───────────────────────────────────

_KEY_RE: Final = re.compile(
    r"(?<![\w.-])-{0,2}(?P<key>[A-Za-z_][\w.-]*)"
    r"(?P<close>\\*[\"'])?\]?[ \t]*(?:=>|:=|={1,3}|:(?!:))[ \t]*"
)
#: What may stand before a key that starts its line: indentation, a list dash, a verb, and
#: the quote of a quoted key.
_LINE_PREFIX_RE: Final = re.compile(
    r"[ \t]*(?:-[ \t]+)?(?:(?:export|set|env|arg)[ \t]+)?[\"']?", re.I
)
_BLOCK_SCALAR_RE: Final = re.compile(r"(?:![\w-]+[ \t]+)?[|>][0-9+-]{0,2}[ \t]*(?:#.*)?\r?$")
_NOTHING_RE: Final = re.compile(r"(?i)(?:null|none|true|false|~|\"\"|'')(?=[\s,;)}\]]|$)")
#: One word. A backslash ends it only as an escape (``\\n`` or ``\\"`` inside JSON).
_WORD_RE: Final = re.compile(r"(?:[^\s\"'`\\]|\\(?![\"'nrt]))+")
#: A single-quoted string that ends and starts again: YAML ``it''s``, and the two ways a
#: shell writes a quote, ``it'\\''s`` and ``it'"'"'s`` (that is ``shlex.quote``).
_REOPENED_QUOTE_RE: Final = re.compile(r"""''|'\\''|'"'"'""")
_QUOTE_RE: Final = re.compile(r"\\*[\"']")
#: Python, TOML and dotenv: the value goes on to the next three quotes, over any number of
#: lines. The letters are Python prefixes, as in ``r"""``.
_TRIPLE_QUOTE_RE: Final = re.compile(r"[rRbBuUfF]{0,2}(?P<one>\\*[\"'])(?P=one){2}")
_ENCLOSING_RE: Final = re.compile(r"\\*[\"'`]\Z")
_QUERY_VALUE_RE: Final = re.compile(r"[^\s\"'`\\&#]+")
_HEADER_KEYS: Final = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})
_MAX_MULTILINE_CHARS: Final = 16_384
#: A quoted secret with more lines than this has no closing quote. The log goes on.
_MAX_QUOTED_LINES: Final = 64


def _line_end(text: str, pos: int) -> int:
    end = text.find("\n", pos)
    end = len(text) if end < 0 else end
    return end - 1 if end > pos and text[end - 1] == "\r" else end


def _lines_below(text: str, pos: int, count: int) -> int:
    """End of the line that is ``count`` lines below the one at ``pos``."""
    for _ in range(count):
        newline = text.find("\n", pos)
        if newline < 0:
            return len(text)
        pos = newline + 1
    return _line_end(text, pos)


def _find_quote(text: str, start: int, limit: int, mark: str) -> int:
    """Index of the ``mark`` that closes a string, or -1.

    ``mark`` is the quote with the backslashes that escape it (``\\"`` for JSON inside
    a JSON string). A quote with more backslashes belongs to the value.
    """
    depth = len(mark) - 1
    pos = start
    while (at := text.find(mark[-1], pos, limit)) >= 0:
        slashes = 0
        while at - slashes > start and text[at - slashes - 1] == "\\":
            slashes += 1
        if slashes <= depth or (depth == 0 and slashes % 2 == 0):
            return at - min(slashes, depth)
        pos = at + 1
    return -1


def _after_triple_quote(text: str, start: int, limit: int, one: str) -> int:
    """Index after the three ``one`` that close a string open at ``start``, or -1.

    When the string *around* it ends first, that is the end: its quote stays.
    """
    pos = start
    while (at := _find_quote(text, pos, limit, one)) >= 0:
        if not text.startswith(one, at):
            return at
        if text.startswith(one * 3, at):
            return at + 3 * len(one)
        pos = at + len(one)
    return -1


def _word_end(text: str, pos: int, limit: int) -> int:
    """End of the word at ``pos``, without the commas and brackets behind it, or -1.

    No regex for the second part: one that looks ahead takes quadratic time on ``)))))``.
    """
    word = _WORD_RE.match(text, pos, limit)
    if word is None:
        return -1
    end = pos + max(1, len(word[0].rstrip(",;)}]")))
    return end + text.startswith(REDACTED, end + 1 - len(REDACTED))


def _closing_quote(text: str, start: int, limit: int, mark: str) -> int:
    """Index of the ``mark`` that ends a string which is open at ``start``, or -1.

    When the string *around* it ends first, this is the index of that other quote.
    """
    end = _find_quote(text, start, limit, mark)
    while end >= 0 and mark == "'" and (reopened := _REOPENED_QUOTE_RE.match(text, end, limit)):
        end = _find_quote(text, reopened.end(), limit, mark)
    return end


def _after_quote(text: str, end: int, mark: str) -> int:
    """Index after the ``mark`` at ``end`` and the rest of its word, as in ``"a"b``."""
    if not text.startswith(mark, end):
        return end
    end += len(mark)
    if text[end : end + 1].isalnum() or text[end : end + 1] in ("_", "$"):
        return _word_end(text, end, _line_end(text, end))
    return end


def _find_bracket(text: str, pos: int, limit: int) -> int:
    """Index after the bracket that closes the one at ``pos``, or -1. Skips strings."""
    depth = 0
    while pos < limit:
        char = text[pos]
        if char in "\"'":
            pos = _find_quote(text, pos + 1, limit, char)
            if pos < 0:
                return -1
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                return pos + 1
        pos += 1
    return -1


def _is_name_list(segment: str) -> bool:
    try:
        items = json.loads(segment)
    except (ValueError, RecursionError):
        return False
    return isinstance(items, list) and all(
        isinstance(item, str) and _ENV_NAME_RE.fullmatch(item) for item in items
    )


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _block_end(text: str, pos: int, indent: int) -> int:
    """End of the lines after ``pos`` that are blank or deeper than ``indent``."""
    end = pos
    while pos < len(text):
        stop = text.find("\n", pos + 1)
        stop = len(text) if stop < 0 else stop
        line = text[pos + 1 : stop]
        if line.strip():
            if _indent(line) <= indent:
                break
            end = stop
        pos = stop
    return end


def _triple_quoted_value(text: str, opening: re.Match[str]) -> tuple[str, int]:
    """As the stream does it: without closing quotes, the next lines go as well."""
    one, body = opening["one"], opening.end()
    last_line = _lines_below(text, body, _MAX_QUOTED_LINES)
    limit = max(last_line, min(len(text), body + _MAX_MULTILINE_CHARS))
    end = _after_triple_quote(text, body, limit, one)
    # Always closed, so that a second pass does not take the text after it for the value.
    return one * 3 + REDACTED + one * 3, last_line if end < 0 else end


def _quoted_value(text: str, mark: re.Match[str], eol: int, *, multiline: bool) -> tuple[str, int]:
    quoting, body = mark[0], mark.end()
    end = _closing_quote(text, body, eol, quoting)
    if end < 0 and multiline:
        end = _closing_quote(text, body, body + _MAX_MULTILINE_CHARS, quoting)
    if end < 0:
        return quoting + REDACTED, eol
    if not text.startswith(quoting, end):  # the string around this one ended first
        return quoting + REDACTED, end
    after = _after_quote(text, end, quoting)
    if end == body and after > end + len(quoting):  # ""a b"" in CSV
        doubled = text.find(quoting * 2, end + len(quoting), eol)
        after = max(after, doubled + 2 * len(quoting))
    return quoting + REDACTED + quoting, after


def _redacted_value(text: str, key: re.Match[str]) -> tuple[str, int]:
    """What replaces the value after ``key``, and where that value ends."""
    pos = key.end()
    eol = _line_end(text, pos)
    if pos >= eol or _NOTHING_RE.match(text, pos, eol):
        return "", pos
    line_start = text.rfind("\n", 0, key.start()) + 1
    starts_line = _LINE_PREFIX_RE.fullmatch(text, line_start, key.start()) is not None

    # Three quotes are clear anywhere. One can be an apostrophe, so it must start its line
    # to go on below it.
    triple = _TRIPLE_QUOTE_RE.match(text, pos)
    if triple is not None:
        return _triple_quoted_value(text, triple)
    mark = _QUOTE_RE.match(text, pos)
    if mark is not None:
        return _quoted_value(text, mark, eol, multiline=starts_line)
    close = key["close"] or ""
    marker = close + REDACTED + close  # a quoted key means JSON, which stays valid
    if text[pos] in "{[" and not text.startswith("[REDACTED", pos):
        end = _find_bracket(text, pos, pos + _MAX_MULTILINE_CHARS)
        if end < 0:
            return REDACTED, eol
        return (text[pos:end] if _is_name_list(text[pos:end]) else marker), end

    if not close:
        around = _ENCLOSING_RE.search(text, max(line_start, key.start() - 8), key.start())
        if around is not None:  # "KEY=a b" as one quoted word
            end = _find_quote(text, pos, eol, around[0])
            return REDACTED, eol if end < 0 else end
    if starts_line and _BLOCK_SCALAR_RE.match(text[pos:eol]):
        return marker, _block_end(text, eol, _indent(text[line_start : key.end()]))
    if not close:
        if starts_line:
            return REDACTED, eol
        if key["key"].lower() in _HEADER_KEYS:
            return REDACTED, eol
        if text[key.start() - 1] in "?&":
            query = _QUERY_VALUE_RE.match(text, pos, eol)
            return (REDACTED, query.end()) if query else ("", pos)
    end = _word_end(text, pos, eol)
    return marker, eol if end < 0 else end


def _secret_key_at_start(line: str) -> re.Match[str] | None:
    """The sensitive key that ``line`` starts with. Only its value can go on below."""
    key = _KEY_RE.search(line)
    if key is None or not is_sensitive_key(key["key"]):
        return None
    return key if _LINE_PREFIX_RE.fullmatch(line, 0, key.start()) else None


def _secret_block_indent(line: str) -> int | None:
    """Indentation of a line such as ``password: |``, whose value is the lines below it."""
    key = _secret_key_at_start(line)
    if key is None:
        return None
    return _indent(line) if _BLOCK_SCALAR_RE.match(line[key.end() :]) else None


def _after_closing_quote(line: str, start: int, mark: str) -> int:
    """Index after the ``mark`` that ends a string which is open at ``start``, or -1."""
    triple = _TRIPLE_QUOTE_RE.fullmatch(mark)
    if triple is not None:
        return _after_triple_quote(line, start, len(line), triple["one"])
    end = _closing_quote(line, start, len(line), mark)
    return end if end < 0 else _after_quote(line, end, mark)


def _open_triple_quote(line: str) -> str | None:
    """The three quotes of a secret, anywhere on ``line``, that do not close there."""
    pos = 0
    while (key := _KEY_RE.search(line, pos)) is not None:
        pos = key.end()
        if not is_sensitive_key(key["key"]):
            continue
        triple = _TRIPLE_QUOTE_RE.match(line, pos)
        if triple and _after_triple_quote(line, triple.end(), len(line), triple["one"]) < 0:
            return triple["one"] * 3
        pos = _redacted_value(line, key)[1]
    return None


def _open_secret_quote(line: str) -> str | None:
    """The quotes of a secret that starts on ``line`` and does not end there."""
    triple = _open_triple_quote(line)
    if triple is not None:
        return triple
    key = _secret_key_at_start(line)
    if key is None or _NOTHING_RE.match(line, key.end()):
        return None
    mark = _QUOTE_RE.match(line, key.end())
    if mark is None or _after_closing_quote(line, mark.end(), mark[0]) >= 0:
        return None
    return mark[0]


def _scrub_assignments(text: str) -> str:
    out: list[str] = []
    done = 0
    pos = 0
    while (key := _KEY_RE.search(text, pos)) is not None:
        pos = key.end()
        if not is_sensitive_key(key["key"]):
            continue
        replacement, end = _redacted_value(text, key)
        out += [text[done : key.end()], replacement]
        done = pos = end
    return "".join([*out, text[done:]])


# ── public API ──────────────────────────────────────────────────────────────


def _literal_forms(secret: str) -> set[str]:
    """A secret as written, inside JSON, and inside a URL."""
    return {
        secret,
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        quote(secret, safe=""),
    }


class SecretScrubber:
    """Redacts secrets in text and in JSON-like data. Safe to share between threads."""

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        forms = {
            form
            for secret in extra_secrets
            if len(secret) >= _MIN_LITERAL_CHARS
            for form in _literal_forms(secret)
        }
        # Longest first, so a secret that contains another one goes whole.
        ordered = sorted(forms, key=lambda form: (-len(form), form))
        self._literals = re.compile("|".join(map(re.escape, ordered))) if ordered else None

    def scrub_text(self, text: str) -> str:
        """``text`` with every secret replaced by ``[REDACTED]``."""
        if self._literals is not None:
            text = self._literals.sub(REDACTED, text)
        if "$ANSIBLE_VAULT" in text:
            text = _VAULT_RE.sub(REDACTED, text)
        text = _VAULT_BODY_RE.sub(rf"\1{REDACTED}", text)
        if "PRIVATE KEY" in text:
            text = _PEM_RE.sub(REDACTED, text)
            text = _PEM_TAIL_RE.sub(REDACTED, text)
        for pattern in _WEBHOOK_RES:
            text = pattern.sub(rf"\1{REDACTED}", text)
        text = _URL_CREDENTIALS_RE.sub(rf"\1{REDACTED}@", text)
        text = _URL_TOKEN_RE.sub(rf"\1{REDACTED}@", text)
        text = _URL_QUERY_RE.sub(rf"\1{REDACTED}", text)
        for pattern in _TOKEN_RES:
            text = pattern.sub(REDACTED, text)
        text = _BEARER_RE.sub(rf"\1{REDACTED}", text)
        text = _BASIC_RE.sub(_redact_basic, text)
        return _scrub_assignments(text)

    def scrub_payload(self, obj: Any) -> Any:
        """A copy of ``obj``: values under a sensitive key redacted, other text scrubbed."""
        if isinstance(obj, str):
            return self.scrub_text(obj)
        if isinstance(obj, Mapping):
            return self._scrub_mapping(obj)
        if isinstance(obj, list | tuple | set | frozenset):
            return [self.scrub_payload(item) for item in obj]
        if isinstance(obj, bytes | bytearray):
            return self.scrub_text(bytes(obj).decode("utf-8", errors="replace"))
        return obj

    def _scrub_mapping(self, obj: Mapping[Any, Any]) -> dict[Any, Any]:
        # {"name": "DB_PASSWORD", "value": "x"}: the name is data, not the key.
        label = obj.get("name", obj.get("key"))
        named_secret = isinstance(label, str) and is_sensitive_key(label)
        out: dict[Any, Any] = {}
        for key, value in obj.items():
            name = key if isinstance(key, str) else str(key)
            if is_sensitive_key(name) or (named_secret and name == "value"):
                out[key] = _redact_leaves(value)
            else:
                clean = self.scrub_text(key) if isinstance(key, str) else key
                out[clean] = self.scrub_payload(value)
        return out

    def stream(self) -> StreamScrubber:
        """A scrubber for one log that arrives line by line."""
        return StreamScrubber(self.scrub_text)


def _redact_leaves(value: Any) -> Any:
    """Every value below a sensitive key. Flags, nulls and secret *names* stay."""
    if value is None or isinstance(value, bool) or value == "":
        return value
    if isinstance(value, Mapping):
        return {key: _redact_leaves(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [
            item
            if isinstance(item, str) and _ENV_NAME_RE.fullmatch(item)
            else _redact_leaves(item)
            for item in value
        ]
    return REDACTED


_BEGIN_LINE_RE: Final = re.compile(_PEM_BEGIN)
_END_LINE_RE: Final = re.compile(_PEM_END)
_VAULT_LINE_RE: Final = re.compile(r"\s*[0-9a-f]{2,}\s*")
#: More than a 8192-bit key needs. After that the END line is not coming.
_MAX_PEM_LINES: Final = 128


class StreamScrubber:
    """Scrubs a log one line at a time and keeps the line count.

    One line of a private key, a vault block, a YAML block or a quoted value looks
    harmless by itself, so the stream remembers that it is inside one. Use one instance
    per stream.
    """

    def __init__(self, scrub_text: Callable[[str], str]) -> None:
        self._scrub_text = scrub_text
        self._pem_lines_left = 0
        self._in_vault = False
        self._block_indent: int | None = None
        #: The quote that ends the secret this stream is inside of.
        self._in_quoted_secret: str | None = None
        self._quoted_lines_left = 0

    def feed(self, line: str) -> str:
        """The clean form of ``line``, with its line ending."""
        body = line.rstrip("\r\n")
        ending = line[len(body) :]
        # Both look at every line: a private key can be the quoted value.
        quote = self._in_quoted_secret
        after_quote = self._leave_quoted_secret(body)
        if self._continues_secret(body) or after_quote < 0:
            return REDACTED + ending
        head = ""
        if quote is not None and after_quote:
            head, body = REDACTED + quote, body[after_quote:]
        begin = _BEGIN_LINE_RE.search(body)
        if begin and not _END_LINE_RE.search(body, begin.end()):
            self._pem_lines_left = _MAX_PEM_LINES
        self._in_vault = "$ANSIBLE_VAULT;" in body
        self._block_indent = _secret_block_indent(body)
        self._in_quoted_secret = _open_secret_quote(body)
        self._quoted_lines_left = _MAX_QUOTED_LINES
        return head + self._scrub_text(body) + ending

    def _leave_quoted_secret(self, body: str) -> int:
        """Where ``body`` stops being part of a quoted secret: 0 when it is not in one,
        -1 when all of it is."""
        if self._in_quoted_secret is None:
            return 0
        after = _after_closing_quote(body, 0, self._in_quoted_secret)
        self._quoted_lines_left -= 1
        if after >= 0 or not self._quoted_lines_left:
            self._in_quoted_secret = None
        return after

    def _continues_secret(self, body: str) -> bool:
        if self._pem_lines_left:
            ended = _END_LINE_RE.search(body) is not None
            self._pem_lines_left = 0 if ended else self._pem_lines_left - 1
            return True
        if self._in_vault and _VAULT_LINE_RE.fullmatch(body):
            return True
        if self._block_indent is None:
            return False
        return not body.strip() or _indent(body) > self._block_indent
