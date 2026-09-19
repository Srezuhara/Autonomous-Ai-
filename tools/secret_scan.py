"""
tools/secret_scan.py — does this project carry a secret it should not publish?
=============================================================================
Phase 32. Publishing a build puts its prompt, title and description in front of
strangers, and a remix hands its files to another account. A key that was
pasted into a prompt, or hard-coded into `config.py`, goes with it.

**This is a checker, so it is a hypothesis** (see the memory note of that
name): four of six verifiers this project added reported defects that did not
exist. Its patterns were measured against every corpus build and each hit was
checked by hand before it was wired into publishing — the hit table is in
`docs/PLAN_31F_32_27.md` §32.2.

Three kinds of finding:

  * **A token with a known shape** — Groq, OpenAI, AWS, GitHub, Slack, Stripe
    and PEM private keys. Matched anywhere, in any text file, tests included:
    a real key in a test fixture is still a real key.
  * **A `.env` file** that is not an example. Its presence is the finding.
  * **A secret-named variable assigned a literal** (`SECRET_KEY = "dev-secret"`,
    or `os.getenv("SECRET_KEY", "dev-secret")`). A hard-coded development
    secret IS a finding for publishing: every remix, and every deploy of the
    download that forgets the environment variable, signs with it. Placeholders
    (`your-key-here`, `changeme`, `xxx`, empty) pass.

A finding NEVER carries the secret. `preview` holds at most the first four
characters and a mask, so the 422 that reports a leak cannot be the leak.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, asdict
from pathlib import Path

#: Directories that are never the project's own source.
_SKIP_DIRS = frozenset({
    "node_modules", "venv", ".venv", "env", "__pycache__", ".git",
    ".pytest_cache", ".mypy_cache", "dist", "build", ".next", "site-packages",
})
#: Larger than any source file the pipeline writes; a file this size is data.
_MAX_BYTES = 1_000_000

#: `.env` variants that exist to be copied, not to be read.
_ENV_EXAMPLES = frozenset({".env.example", ".env.sample", ".env.template",
                           ".env.dist"})

# ── Known token shapes ────────────────────────────────────────────────────────
# Each needs a long enough body that ordinary prose and identifiers cannot
# match: "sk-" alone appears in CSS class names and in words.
_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("groq_key",       re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("openai_key",     re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}")),
    ("stripe_key",     re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token",   re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}")),
    ("github_token",   re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("slack_token",    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("private_key",    re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
)

# ── Secret-named assignments ──────────────────────────────────────────────────
# Word components that name a secret. Matched against the identifier split on
# `_`/`-`/camelCase — NOT as a substring. `tools/sandbox.py`'s `_SECRET_NAME`
# is a substring regex, which is right for scrubbing an environment (a false
# positive there costs one variable) and wrong here: "AUTH" is in `author` and
# "KEY" is in `monkey`, and a false positive here refuses to publish.
_SECRET_WORDS = frozenset({
    "key", "apikey", "secret", "token", "password", "passwd", "pwd", "pass",
    "credential", "credentials", "dsn",
})
#: Components that turn a secret word into something that is not a secret:
#: `TOKEN_URL`, `SECRET_KEY_NAME`, `PASSWORD_MIN_LENGTH`, `sort_key`.
_BENIGN_WORDS = frozenset({
    "url", "uri", "endpoint", "path", "name", "names", "header", "prefix",
    "field", "fields", "type", "types", "length", "len", "min", "max", "env",
    "var", "label", "placeholder", "hint", "sort", "primary", "foreign",
    "cache", "storage", "lookup", "expire", "expires", "expiry", "ttl",
    "algorithm", "alg", "file", "id", "hash", "hashed", "regex", "pattern",
    "input", "confirm", "reset", "new", "old", "current", "column", "param",
    "message", "error", "minutes", "seconds", "hours", "days", "count", "limit",
    "scheme", "location", "format", "encoding", "mode", "policy", "version",
    "form", "text", "button", "icon", "class", "style", "selector",
})

_ASSIGN = re.compile(
    r"""(?P<name>[A-Za-z_][A-Za-z0-9_\-]*)["']?      # NAME, or "name" in JSON
        \s*(?::\s*[A-Za-z_][\w\[\],\s\.]*?)?         # optional `: str` annotation
        \s*(?:=|:)\s*                                # = or :
        (?P<q>["'`])(?P<val>[^"'`\n]*)(?P=q)          # a quoted literal
    """,
    re.VERBOSE,
)
# `KEY=value` in a dotenv-shaped file: unquoted, whole line.
_DOTENV = re.compile(r"^\s*(?:export\s+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<val>[^\s#]+)")
# os.getenv("SECRET_KEY", "dev-secret") / os.environ.get(...) / process.env.X || "..."
_ENV_DEFAULT = re.compile(
    r"""(?:getenv|environ\.get)\(\s*["'](?P<name>[A-Za-z_][A-Za-z0-9_]*)["']\s*,\s*
        (?P<q>["'])(?P<val>[^"'\n]*)(?P=q)""",
    re.VERBOSE,
)
_JS_ENV_DEFAULT = re.compile(
    r"""process\.env\.(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:\|\||\?\?)\s*
        (?P<q>["'`])(?P<val>[^"'`\n]*)(?P=q)""",
    re.VERBOSE,
)

_PLACEHOLDER = re.compile(
    r"""^(?:
        |your[-_ ].*|.*[-_ ]here|<.*>|\{\{.*\}\}|\$\{.*\}|\$[A-Z_]+
        |change[-_ ]?me.*|replace[-_ ]?me.*|x{3,}|\*{3,}|\.{3,}|-+
        |todo|tbd|none|null|undefined|placeholder|example|sample|dummy|test
        |secret|password|token|key|api[-_]?key|redacted
        |os\.environ.*|os\.getenv.*|settings\..*|process\.env.*|env\(.*
    )$""",
    re.VERBOSE | re.IGNORECASE,
)

_MIN_LITERAL = 8


@dataclass(frozen=True)
class Finding:
    #: A path relative to the scanned root, or `prompt`/`title`/`description`.
    where: str
    line: int
    kind: str
    #: At most the first four characters and a mask. Never the value.
    preview: str

    def as_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        return f"{self.where}:{self.line}: {self.kind} ({self.preview})"


def mask(value: str) -> str:
    """
    At most four characters of `value`, then a mask. Shorter values show fewer:
    four characters of an eight-character password is half the password.
    """
    value = value or ""
    shown = min(4, len(value) // 4)
    return value[:shown] + "…" + "*" * 4


def _words(identifier: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", identifier)
    return [w.lower() for w in re.split(r"[_\-\s]+", spaced) if w]


def secret_name(identifier: str) -> bool:
    """Whether an identifier names a secret: `SECRET_KEY` yes, `TOKEN_URL` no."""
    words = _words(identifier)
    if not words or not (set(words) & _SECRET_WORDS):
        return False
    return not (set(words) & _BENIGN_WORDS)


def is_placeholder(value: str) -> bool:
    v = (value or "").strip()
    if len(v) < _MIN_LITERAL:
        return True
    if _PLACEHOLDER.match(v):
        return True
    # A value that is itself an environment-variable NAME (`API_KEY_ENV =
    # "GROQ_API_KEY"`) or a path/URL route (`TOKEN_URL`-ish values that slipped
    # past the name check) says where a secret lives, not what it is.
    if re.fullmatch(r"[A-Z][A-Z0-9_]+", v):
        return True
    if v.startswith(("/", "http://localhost", "http://127.0.0.1")):
        return True
    # Prose: an error message ("Invalid token provided") is not a credential.
    if " " in v:
        return True
    return False


def _is_test_path(rel: str) -> bool:
    parts = Path(rel).parts
    name = parts[-1] if parts else rel
    return (
        any(p in ("tests", "test", "__tests__", "spec") for p in parts[:-1])
        or name.startswith("test_") or name.endswith(("_test.py", ".test.js",
                                                      ".test.ts", ".spec.js",
                                                      ".spec.ts"))
        or name == "conftest.py"
    )


def scan_text(text: str, where: str, *, assignments: bool = True,
              dotenv: bool = False) -> list[Finding]:
    """
    Every finding in one text. `assignments=False` limits it to known token
    shapes — used for test files, where `password = "correct-horse-1"` is a
    fixture for a fake user, not a credential.
    """
    out: list[Finding] = []
    seen: set[tuple[int, str]] = set()

    def add(line: int, kind: str, value: str):
        if (line, kind) in seen:
            return
        seen.add((line, kind))
        out.append(Finding(where, line, kind, mask(value)))

    for lineno, line in enumerate((text or "").splitlines(), start=1):
        token_hit = False
        for kind, pattern in _TOKEN_PATTERNS:
            m = pattern.search(line)
            if m:
                add(lineno, kind, m.group(0))
                token_hit = True
        if token_hit or not assignments:
            continue

        for pattern, kind in ((_ENV_DEFAULT, "secret_default"),
                              (_JS_ENV_DEFAULT, "secret_default")):
            for m in pattern.finditer(line):
                if secret_name(m.group("name")) and not is_placeholder(m.group("val")):
                    add(lineno, kind, m.group("val"))
        for m in _ASSIGN.finditer(line):
            if secret_name(m.group("name")) and not is_placeholder(m.group("val")):
                add(lineno, "hardcoded_secret", m.group("val"))
        if dotenv:
            m = _DOTENV.match(line)
            if m and secret_name(m.group("name")):
                val = m.group("val").strip("\"'")
                if not is_placeholder(val):
                    add(lineno, "hardcoded_secret", val)
    return out


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > _MAX_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None     # binary: a SQLite file, an image
    return raw.decode("utf-8", errors="replace")


def scan_tree(root: str | os.PathLike) -> list[Finding]:
    """Every finding under `root`, with paths relative to it, sorted."""
    root = Path(root)
    out: list[Finding] = []
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            is_env = name == ".env" or (name.startswith(".env.")
                                        and name not in _ENV_EXAMPLES)
            if is_env:
                out.append(Finding(rel, 1, "env_file", mask("")))
            text = _read_text(path)
            if text is None:
                continue
            out.extend(scan_text(
                text, rel,
                assignments=not _is_test_path(rel),
                dotenv=is_env or name in _ENV_EXAMPLES,
            ))
    return sorted(out, key=lambda f: (f.where, f.line, f.kind))


def scan_publication(
    root: str | os.PathLike | None, *, prompt: str = "", title: str = "",
    description: str = "",
) -> list[Finding]:
    """
    Everything a publish would expose: the files a remix copies, plus the
    prompt, title and description a visitor reads. The three texts are scanned
    for token shapes only — a prompt that SAYS "store the api_key = 'abc...'"
    describes an app, and refusing it would refuse the app's own spec.
    """
    out: list[Finding] = []
    for where, text in (("prompt", prompt), ("title", title),
                        ("description", description)):
        out.extend(scan_text(text or "", where, assignments=False))
    if root is not None:
        out.extend(scan_tree(root))
    return out
