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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from itertools import pairwise
from typing import Any, Final
from urllib.parse import quote

REDACTED: Final = "[REDACTED]"
_MIN_LITERAL_CHARS: Final = 4

_ANSI_RE: Final = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)


def strip_ansi(text: str) -> str:
    """``text`` without colour codes. A code next to a key or a value would hide both."""
    return _ANSI_RE.sub("", text) if "\x1b" in text else text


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
        "plan_id",
        "plan_sha256",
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
        "scope",
        "scopes",
        "source",
        "stdin",
        "ttl",
        "type",
    }
)
#: ``STRIPE_KEY``, ``openai-key``, ``dbKey``, ``DEPLOY_KEY_2``: a name that ends in "key"
#: holds a secret, unless the word before it is one of ``_SAFE_KEY_KINDS``. No dot before
#: "key", because ``server.key: not found`` is about a file.
_ANY_KEY_RE: Final = re.compile(r"([a-z0-9]+)[_-]+key[0-9]*(?:[_-]+[0-9]+)?\Z")
#: Public keys, and keys that only identify something.
_SAFE_KEY_KINDS: Final = frozenset(
    {
        "authorized",
        "cache",
        "column",
        "composite",
        "config",
        "dedup",
        "dedupe",
        "dict",
        "env",
        "foreign",
        "group",
        "idempotency",
        "index",
        "json",
        "lock",
        "lookup",
        "map",
        "object",
        "partition",
        "primary",
        "pub",
        "public",
        "publishable",
        "route",
        "routing",
        "row",
        "sort",
        "toml",
        "unique",
        "yaml",
        "yml",
    }
)
_CAMEL_RE: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORD_SPLIT_RE: Final = re.compile(r"[^a-z0-9]+")
#: ``DB_PASSWORD`` in a list of secrets is the name of one, not its value.
_ENV_NAME_RE: Final = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")


def is_sensitive_key(name: str) -> bool:
    """True when a value stored under ``name`` must not leave this machine."""
    name = _CAMEL_RE.sub("_", name).lower()
    words = [w for w in _WORD_SPLIT_RE.split(name) if w]
    if not words or "_".join(words) in _SAFE_KEYS or words[-1] in _SAFE_LAST_WORDS:
        return False
    if not _SENSITIVE_WORDS.isdisjoint(words):
        return True
    joined = "".join(words)
    if any(fragment in joined for fragment in _SENSITIVE_FRAGMENTS):
        return True
    if any(word == "key" and before in _KEY_PREFIXES for before, word in pairwise(words)):
        return True
    ends_in_key = _ANY_KEY_RE.search(name[-80:])  # a hostile name can be very long
    return ends_in_key is not None and ends_in_key[1] not in _SAFE_KEY_KINDS


def _names_secret(name: str, value: object) -> bool:
    """:func:`is_sensitive_key`, but not for the working directory that a shell keeps in
    ``PWD``. In a connection string ``PWD=`` is a password, so the value decides."""
    if name == "PWD" and isinstance(value, str) and value.lstrip("\\\"'").startswith("/"):
        return False
    return is_sensitive_key(name)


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
_KEY_LINES_RE: Final = re.compile(
    rf"(?:[ \t]*[A-Za-z0-9+/=]*[ \t]*\r?\n){{0,128}}[ \t]*{_PEM_END}"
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


# ── --password value, -u user:password ──────────────────────────────────────

#: Between an option and its value: a space, or the quotes and comma of a printed list.
_ARG_GAP: Final = r"(?:\\*[\"'],)?[ \t]+"
#: An option with its value in the next word. ``--password=x`` is a ``_KEY_RE`` match. The
#: next word can also be another option, or a placeholder such as ``<value>``.
_OPTION_RE: Final = re.compile(
    rf"(?<![\w-])--?(?P<name>[A-Za-z][\w-]+){_ARG_GAP}(?![-\s]|<[\w .-]+>)"
)
_OPTION_NAME_RE: Final = re.compile(r"--?(?P<name>[A-Za-z][\w-]+)")
#: ``curl -u user:password``, also as ``-su``. ``-u http://host`` has no password there.
_USER_OPTION_NAME: Final = r"(?:-[A-Za-z]{0,8}u|--(?:proxy-)?user)"
_USER_NAME: Final = r"[^\s:\"'\\]{0,256}:(?!//)(?=[^\s\"'])"
_USER_OPTION_RE: Final = re.compile(
    rf"(?<![\w-]){_USER_OPTION_NAME}(?:{_ARG_GAP}|=)(?P<quote>\\*[\"'])?{_USER_NAME}"
)
#: The two of them as separate items of a list.
_USER_OPTION_NAME_RE: Final = re.compile(_USER_OPTION_NAME)
_USER_NAME_RE: Final = re.compile(_USER_NAME)

# ── KEY=value, KEY: value, "key": "value" ───────────────────────────────────

_KEY_RE: Final = re.compile(
    r"(?<![\w.-])-{0,2}(?P<key>[A-Za-z_][\w.-]*)"
    r"(?P<close>\\*[\"'])?\]?[ \t]*(?:=>|:=|={1,3}|:(?!:))[ \t]*"
)
#: What may stand before a key that starts its line: indentation, list dashes, a verb, and
#: the quote of a quoted key.
_LINE_PREFIX_RE: Final = re.compile(
    r"[ \t]*(?:-[ \t]+)*(?:(?:export|set|env|arg)[ \t]+)?[\"']?", re.I
)
_BLOCK_SCALAR_RE: Final = re.compile(r"(?:![\w-]+[ \t]+)?[|>][0-9+-]{0,2}[ \t]*(?:#.*)?\r?$")
#: The key is all there is on its line, except a YAML comment.
_NO_VALUE_RE: Final = re.compile(r"(?:#[^\r\n]*)?\r?(?:\n|\Z)")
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
#: After this many lines the closing bracket is not coming, and only the indentation can
#: say that a line still belongs to the block.
_MAX_BLOCK_LINES: Final = 64
#: A bracket, or a quote with its backslashes. The quote in "don't" opens no string.
_STRUCTURE_RE: Final = re.compile(
    r"[{}\[\]]|(?!(?<=[A-Za-z]{2})'[A-Za-z])(?<!\\)\\*[\"']"
)
_LIST_ITEM_RE: Final = re.compile(r"-(?:\s|\Z)")
_KEY_COLUMN_RE: Final = re.compile(r"[ \t]*(?:-[ \t]+)*")
#: A line of a block that only has the *name* of a secret, as in a list of missing ones.
_NAME_LINE_RE: Final = re.compile(
    rf"[ \t]*(?:-[ \t]+)?(?P<quote>[\"']?){_ENV_NAME_RE.pattern}(?P=quote),?[ \t]*"
)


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


class _BracketBlock:
    """A secret in brackets that go on below their line. It ends at the matching bracket.

    Both blocks get one line at a time, from the text as well as from the stream, so the
    two agree.
    """

    def __init__(self, column: int = 0) -> None:
        self.open = True
        self.lines_left = _MAX_BLOCK_LINES
        self._column = column
        self._depth = 0
        #: The quote that ends the string this block is inside of.
        self._quote: str | None = None

    def close(self, text: str, pos: int, limit: int) -> int:
        """Index after the bracket that ends the block, or -1. Skips strings."""
        while pos < limit:
            if self._quote is not None:
                end = _find_quote(text, pos, limit, self._quote)
                if end < 0:
                    return -1
                if not text.startswith(self._quote, end):
                    self.open = False  # the string around the block ended first
                    return end
                pos = end + len(self._quote)
                self._quote = None
            found = _STRUCTURE_RE.search(text, pos, limit)
            if found is None:
                return -1
            pos = found.end()
            if found[0] in ("{", "["):
                self._depth += 1
            elif found[0] in ("}", "]"):
                self._depth -= 1
                if self._depth <= 0:
                    self.open = False
                    return pos
            else:
                self._quote = found[0]
        return -1

    def feed(self, line: str) -> tuple[str, int] | None:
        """What to show for the part of ``line`` in the block, and where that part ends.
        None when the block ended before this line."""
        if not line.strip():
            return line, len(line)
        self.lines_left -= 1
        over = self.lines_left < 0 and _indent(line) <= self._column
        if over and line.lstrip()[0] not in "}]":
            self.open = False
            return None
        end = self.close(line, 0, len(line))
        return (REDACTED, end) if end >= 0 else (_block_line(line), len(line))


class _NestedBlock:
    """The YAML below a secret key that has no value on its own line: a map, a list, or one
    value. It ends at the first line that is not deeper than the key."""

    def __init__(self, column: int) -> None:
        self.open = True
        self._column = column
        self._lines_left = _MAX_BLOCK_LINES
        self._first_indent: int | None = None

    def close(self, text: str, pos: int, limit: int) -> int:
        return -1  # nothing in a line ends it

    def feed(self, line: str) -> tuple[str, int] | None:
        """As :meth:`_BracketBlock.feed`."""
        if not line.strip():
            return line, len(line)
        self._lines_left -= 1
        indent, item = _indent(line), line.lstrip()
        # YAML allows a list in the column of its key, and a comment in any column.
        # In the full text a private key is already one marker, which can stand anywhere too.
        in_list = indent == self._column and _LIST_ITEM_RE.match(item) is not None
        anywhere = item.startswith(("#", REDACTED))
        inside = indent > self._column or in_list or anywhere
        if not inside or (self._lines_left < 0 and indent < (self._first_indent or 0)):
            self.open = False
            return None
        if self._first_indent is None and not anywhere:
            self._first_indent = indent
        return _block_line(line), len(line)


def _block_line(line: str) -> str:
    return line if _NAME_LINE_RE.fullmatch(line) else REDACTED


def _open_block(text: str, key: re.Match[str]) -> _BracketBlock | _NestedBlock | None:
    """The block that starts after ``key`` and goes on below its line."""
    pos = key.end()
    eol = _line_end(text, pos)
    line_start = text.rfind("\n", 0, key.start()) + 1
    start = _KEY_COLUMN_RE.match(text, line_start)
    column = start.end() - line_start if start else 0
    if text.startswith(("{", "["), pos) and not text.startswith("[REDACTED", pos):
        block = _BracketBlock(column)
        if block.close(text, pos, eol) >= 0:
            return None
        if text[pos:eol].rstrip()[-1] not in "{[,:":
            # `password={abc` is a value with a bracket in it. The next line belongs to it
            # only when it is deeper, or starts with a closing bracket.
            block.lines_left = 0
        return block
    if (
        key[0].rstrip().endswith(":")
        and _NO_VALUE_RE.match(text, pos)
        and _LINE_PREFIX_RE.fullmatch(text, line_start, key.start())
    ):
        return _NestedBlock(column)
    return None


def _follow_block(
    text: str, eol: int, block: _BracketBlock | _NestedBlock
) -> tuple[str, int]:
    """What replaces the lines of ``block`` after the one that ends at ``eol``, and their end."""
    out: list[str] = []
    end = eol
    while block.open and (newline := text.find("\n", end)) >= 0:
        start = newline + 1
        fed = block.feed(text[start : _line_end(text, start)])
        if fed is None:
            break
        out += [text[end:start], fed[0]]
        end = start + fed[1]
    return "".join(out), end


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
        limit = min(len(text), body + _MAX_MULTILINE_CHARS)
        end = _closing_quote(text, body, limit, quoting)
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
    close = key["close"] or ""
    marker = close + REDACTED + close  # a quoted key means JSON, which stays valid
    block = _open_block(text, key)
    if block is not None:
        if text.startswith("[", pos):
            limit = min(len(text), pos + _MAX_MULTILINE_CHARS)
            end = _BracketBlock().close(text, pos, limit)
            if _is_name_list(text[pos : max(pos, end)]):
                return text[pos:end], end
        below, end = _follow_block(text, eol, block)
        return (marker if pos < eol else "") + below, end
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
    if text[pos] in "{[" and not text.startswith("[REDACTED", pos):
        end = _BracketBlock().close(text, pos, eol)  # on this line, else it is a block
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


def _hides_secret(text: str, key: re.Match[str]) -> bool:
    return _names_secret(key["key"], text[key.end() : key.end() + 8])


def _secret_keys(text: str, pos: int = 0) -> Iterator[re.Match[str]]:
    """Every sensitive key from ``pos`` on, without those in the value of another one."""
    while (key := _KEY_RE.search(text, pos)) is not None:
        pos = key.end()
        if _hides_secret(text, key):
            yield key
            pos = _redacted_value(text, key)[1]


def _secret_key_at_start(line: str) -> re.Match[str] | None:
    """The sensitive key that ``line`` starts with. Only its value can go on below."""
    key = _KEY_RE.search(line)
    if key is None or not _hides_secret(line, key):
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
    for key in _secret_keys(line):
        triple = _TRIPLE_QUOTE_RE.match(line, key.end())
        if triple and _after_triple_quote(line, triple.end(), len(line), triple["one"]) < 0:
            return triple["one"] * 3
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


def _block_below(line: str, start: int) -> _BracketBlock | _NestedBlock | None:
    """The block of a secret that starts on ``line``, at ``start`` or later."""
    blocks = (_open_block(line, key) for key in _secret_keys(line, start))
    return next((block for block in blocks if block is not None), None)


def _replace_values(
    text: str,
    pattern: re.Pattern[str],
    value: Callable[[str, re.Match[str]], tuple[str, int]],
) -> str:
    """``text`` with something else after the matches of ``pattern``. ``value`` says what
    comes there, and where the old value ends."""
    out: list[str] = []
    done = 0
    pos = 0
    while (found := pattern.search(text, pos)) is not None:
        pos = found.end()
        replacement, end = value(text, found)
        if end > pos:
            out += [text[done:pos], replacement]
            done = pos = end
    return "".join([*out, text[done:]])


def _option_value(text: str, option: re.Match[str]) -> tuple[str, int]:
    """The word after ``--password`` and the like."""
    pos = option.end()
    eol = _line_end(text, pos)
    if not is_sensitive_key(option["name"]):
        return "", pos
    mark = _QUOTE_RE.match(text, pos)
    if mark is not None:
        return _quoted_value(text, mark, eol, multiline=False)
    end = _word_end(text, pos, eol)
    return REDACTED, eol if end < 0 else end


def _user_password(text: str, option: re.Match[str]) -> tuple[str, int]:
    """The password after ``-u user:``."""
    pos = option.end()
    eol = _line_end(text, pos)
    mark = option["quote"]
    end = _closing_quote(text, pos, eol, mark) if mark else _word_end(text, pos, eol)
    return REDACTED, eol if end < 0 else end


def _key_value(text: str, key: re.Match[str]) -> tuple[str, int]:
    return _redacted_value(text, key) if _hides_secret(text, key) else ("", key.end())


def _scrub_assignments(text: str) -> str:
    text = _replace_values(text, _USER_OPTION_RE, _user_password)
    text = _replace_values(text, _OPTION_RE, _option_value)
    return _replace_values(text, _KEY_RE, _key_value)


# ── public API ──────────────────────────────────────────────────────────────


def _literal_forms(secret: str) -> set[str]:
    """A secret as written, inside JSON, and inside a URL."""
    return {
        secret,
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        quote(secret, safe=""),
    }


def leading_key_end(text: str) -> int:
    """Where the private key ends that ``text`` starts inside of. 0 when there is none."""
    key = _KEY_LINES_RE.match(text)
    return key.end() if key else 0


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
        """``text`` with every secret replaced by ``[REDACTED]``, and without colour codes."""
        text = strip_ansi(text)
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
        if isinstance(obj, list | tuple):
            return self._scrub_list(obj)
        if isinstance(obj, set | frozenset):
            return [self.scrub_payload(item) for item in obj]
        if isinstance(obj, bytes | bytearray):
            return self.scrub_text(bytes(obj).decode("utf-8", errors="replace"))
        return obj

    def _scrub_list(self, items: Sequence[Any]) -> list[Any]:
        """A list can be a command line: ``["--password", "x"]``, ``["-u", "user:x"]``."""
        out: list[Any] = []
        option = ""
        for item in items:
            text = strip_ansi(item) if isinstance(item, str) else ""
            named = _OPTION_NAME_RE.fullmatch(option)
            user = _USER_NAME_RE.match(text) if _USER_OPTION_NAME_RE.fullmatch(option) else None
            if user is not None:
                out.append(user[0] + REDACTED)
            elif named and is_sensitive_key(named["name"]) and text and text[0] != "-":
                out.append(REDACTED)
            else:
                out.append(self.scrub_payload(item))
            option = text
        return out

    def _scrub_mapping(self, obj: Mapping[Any, Any]) -> dict[Any, Any]:
        # {"name": "DB_PASSWORD", "value": "x"}: the name is data, not the key.
        label = obj.get("name", obj.get("key"))
        label = strip_ansi(label) if isinstance(label, str) else ""
        out: dict[Any, Any] = {}
        for key, value in obj.items():
            clean = strip_ansi(key) if isinstance(key, str) else key
            name = str(clean)
            if _names_secret(name, value) or (name == "value" and _names_secret(label, value)):
                out[clean] = _redact_leaves(value)
            else:
                clean = self.scrub_text(clean) if isinstance(clean, str) else clean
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

    One line of a private key, a vault block, a YAML block, a JSON object or a quoted value
    looks harmless by itself, so the stream remembers that it is inside one. Use one
    instance per stream.
    """

    def __init__(self, scrub_text: Callable[[str], str]) -> None:
        self._scrub_text = scrub_text
        self._pem_lines_left = 0
        self._in_vault = False
        self._block_indent: int | None = None
        #: The brackets or the nested map of the secret this stream is inside of.
        self._block: _BracketBlock | _NestedBlock | None = None
        #: The quote that ends the secret this stream is inside of.
        self._in_quoted_secret: str | None = None
        self._quoted_lines_left = 0

    def feed(self, line: str) -> str:
        """The clean form of ``line``, with its line ending."""
        body = line.rstrip("\r\n")
        ending = line[len(body) :]
        body = strip_ansi(body)
        # Both look at every line: a private key can be the quoted value.
        quote = self._in_quoted_secret
        after_quote = self._leave_quoted_secret(body)
        in_secret = self._continues_secret(body)
        if not self._pem_lines_left:
            begin = _BEGIN_LINE_RE.search(body)
            if begin and not _END_LINE_RE.search(body, begin.end()):
                self._pem_lines_left = _MAX_PEM_LINES
        if in_secret or after_quote < 0:
            return REDACTED + ending
        head, start = "", 0
        if quote is not None and after_quote:
            head, start = REDACTED + quote, after_quote
        if self._block is not None:
            head, start = self._block.feed(body) or ("", 0)
            if self._block.open:
                return head + ending
        self._in_vault = "$ANSIBLE_VAULT;" in body
        self._block = _block_below(body, start)
        body = body[start:]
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
            end = _END_LINE_RE.search(body)
            self._pem_lines_left = 0 if end else self._pem_lines_left - 1
            if end and self._block and self._block.close(body, end.end(), len(body)) >= 0:
                self._block = None  # `-----"}`: the key was the last value in the brackets
            return True
        if self._in_vault and _VAULT_LINE_RE.fullmatch(body):
            return True
        if self._block_indent is None:
            return False
        return not body.strip() or _indent(body) > self._block_indent
