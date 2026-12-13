"""
api_platform/groq_key.py — a user's own Groq key (Phase 29)
===========================================================

Bring your own key: every user supplies a Groq key, and their builds spend
only that key. The operator's pool (`GROQ_API_KEY*` in .env) is for admin and
development builds and is never lent to a stranger.

Three jobs live here:

  * **Encryption at rest.** Keys are stored Fernet-encrypted under
    `KEY_ENCRYPTION_SECRET` (a comma-separated list is read as a MultiFernet,
    newest first, so the secret can be rotated). Unset, a development key is
    generated in `.secrets/` — but a process that sets `AUTH_SECRET_KEY` (the
    codebase's "this is a real deployment" signal) must set this too, and
    refuses to start otherwise.
  * **Validation with small calls.** `GET /models` costs nothing and proves the
    key authenticates and serves both models; one tiny completion per model
    proves it can actually generate. A daily-limit 429 means "valid, but out
    of quota today", which is not "invalid".
  * **The build's key context**, for the runner.

It talks to Groq directly and never through `llm_client._call_groq`: that path
records what it learns in shared state, and a daily 429 there would mark the
model dead for whoever owns that state.

Nothing here ever logs, returns or raises with the key in it. Messages name
the key by its last four characters at most.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import httpx
from cryptography.fernet import Fernet, InvalidToken, MultiFernet

logger = logging.getLogger(__name__)

GROQ_API_BASE = "https://api.groq.com/openai/v1"
KEY_PREFIX = "gsk_"
KEY_MIN_CHARS = 20
KEY_MAX_CHARS = 200
MODELS_TIMEOUT_SECONDS = 10
CHAT_TIMEOUT_SECONDS = 30
#: The probe's output cap. gpt-oss may spend it all on reasoning and return an
#: empty message with finish_reason=length; that still proves the key works.
PROBE_MAX_TOKENS = 16


class KeyEncryptionError(RuntimeError):
    """The key-encryption secret is missing where required, or malformed."""


class GroqKeyMissing(RuntimeError):
    """A user's build has no usable stored key."""


# ── Encryption at rest ────────────────────────────────────────────────────────

_fernet_cache: Optional[MultiFernet] = None


def _secret_file() -> Path:
    # Beside the auth secret, and for the same reason: not under OUTPUT_DIR,
    # where the corpus verifier would take a folder for a saved build.
    return Path(__file__).resolve().parent.parent / ".secrets" / "key_encryption.key"


def _fernet() -> MultiFernet:
    global _fernet_cache
    if _fernet_cache is not None:
        return _fernet_cache

    explicit = os.getenv("KEY_ENCRYPTION_SECRET", "").strip()
    if explicit:
        try:
            fernets = [Fernet(k.strip().encode()) for k in explicit.split(",") if k.strip()]
            if not fernets:
                raise ValueError("empty")
        except (ValueError, TypeError):
            raise KeyEncryptionError(
                "KEY_ENCRYPTION_SECRET is not a valid Fernet key (or comma-separated "
                "list of them). Generate one with: python -c \"from cryptography."
                "fernet import Fernet; print(Fernet.generate_key().decode())\""
            ) from None
        _fernet_cache = MultiFernet(fernets)
        return _fernet_cache

    if os.getenv("AUTH_SECRET_KEY", "").strip():
        raise KeyEncryptionError(
            "AUTH_SECRET_KEY is set, so this is a deployment, but "
            "KEY_ENCRYPTION_SECRET is not. Users' Groq keys would be encrypted "
            "under a file on this machine's disk; set KEY_ENCRYPTION_SECRET."
        )

    path = _secret_file()
    try:
        value = path.read_text(encoding="utf-8").strip().encode()
        Fernet(value)
    except (FileNotFoundError, ValueError):
        path.parent.mkdir(parents=True, exist_ok=True)
        value = Fernet.generate_key()
        path.write_bytes(value)
        logger.warning(
            "🔐 KEY_ENCRYPTION_SECRET is not set; generated a development key at "
            f"{path}. Set KEY_ENCRYPTION_SECRET for any deployment others can reach "
            "— losing this file makes every stored Groq key unreadable."
        )
    _fernet_cache = MultiFernet([Fernet(value)])
    return _fernet_cache


def check_configuration() -> None:
    """Fail at startup, not at the first key a user saves."""
    _fernet()


def reset_cache() -> None:
    """Forget the cached secret (tests that switch KEY_ENCRYPTION_SECRET)."""
    global _fernet_cache
    _fernet_cache = None


def encrypt(key: str) -> str:
    return _fernet().encrypt(key.encode("utf-8")).decode("ascii")


def decrypt(ciphertext: str) -> Optional[str]:
    """The key, or None when it cannot be read (wrong or rotated-out secret)."""
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


def last4(key: str) -> str:
    return key[-4:]


# ── Validation ────────────────────────────────────────────────────────────────

@dataclass
class KeyCheck:
    ok: bool
    code: str                     # "ok", or a groq_key_* / groq_unreachable code
    message: str                  # safe to show the user; never contains the key
    missing_models: list = field(default_factory=list)
    warning: str = ""             # set when ok, but e.g. out of quota today


def required_models() -> list[str]:
    import llm_client
    return sorted({llm_client._HEAVY_MODEL, llm_client._FAST_MODEL})


def check_format(key: str) -> Optional[KeyCheck]:
    """A cheap local refusal before anything is sent to Groq."""
    if (not isinstance(key, str) or not key.startswith(KEY_PREFIX)
            or not (KEY_MIN_CHARS <= len(key) <= KEY_MAX_CHARS)
            or any(c.isspace() for c in key)):
        return KeyCheck(False, "groq_key_malformed",
                        "That does not look like a Groq API key. Groq keys start "
                        f"with “{KEY_PREFIX}”; copy it from console.groq.com/keys.")
    return None


def _headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def check_models(key: str) -> KeyCheck:
    """`GET /models`: authenticates the key and lists what it serves. 0 tokens."""
    try:
        with httpx.Client(timeout=MODELS_TIMEOUT_SECONDS) as client:
            resp = client.get(f"{GROQ_API_BASE}/models", headers=_headers(key))
    except httpx.HTTPError as exc:
        logger.warning(f"Groq /models unreachable while checking a key: {type(exc).__name__}")
        return KeyCheck(False, "groq_unreachable",
                        "Could not reach Groq to check the key. Try again in a minute.")
    if resp.status_code in (401, 403):
        return KeyCheck(False, "groq_key_invalid",
                        "Groq rejected this key. Check that it was copied whole and "
                        "has not been deleted.")
    if resp.status_code == 429:
        return KeyCheck(False, "groq_key_rate_limited",
                        "Groq is rate-limiting this key right now. Try again in a minute.")
    if resp.status_code >= 400:
        return KeyCheck(False, "groq_unreachable",
                        f"Groq answered HTTP {resp.status_code} while checking the key. "
                        "Try again in a minute.")
    try:
        served = {m.get("id") for m in (resp.json().get("data") or []) if isinstance(m, dict)}
    except Exception:
        served = set()
    missing = [m for m in required_models() if m not in served]
    if missing:
        return KeyCheck(False, "groq_key_models_missing",
                        "This key works, but Groq does not serve it the model(s) the "
                        f"builder needs: {', '.join(missing)}.", missing_models=missing)
    return KeyCheck(True, "ok", "The key authenticates and serves both models.")


def _probe_model(key: str, model: str) -> KeyCheck:
    """One minimal completion. Tens of tokens, charged to the key it proves."""
    import llm_client

    payload = llm_client._build_groq_payload(
        model, [{"role": "user", "content": "Reply with OK."}], PROBE_MAX_TOKENS)
    for attempt in (1, 2):
        try:
            with httpx.Client(timeout=CHAT_TIMEOUT_SECONDS) as client:
                resp = client.post(f"{GROQ_API_BASE}/chat/completions",
                                   headers=_headers(key), json=payload)
        except httpx.HTTPError as exc:
            logger.warning(f"Groq chat unreachable while checking a key: {type(exc).__name__}")
            return KeyCheck(False, "groq_unreachable",
                            "Could not reach Groq to check the key. Try again in a minute.")
        if resp.status_code == 200:
            try:
                usage = resp.json().get("usage") or {}
                spent = int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
                llm_client._ledger_record(model, spent, key_id=llm_client.key_fingerprint(key))
            except Exception:
                pass
            return KeyCheck(True, "ok", f"{model} answered.")
        if resp.status_code in (401, 403):
            return KeyCheck(False, "groq_key_invalid",
                            "Groq rejected this key. Check that it was copied whole and "
                            "has not been deleted.")
        if resp.status_code == 429:
            info = llm_client._classify_429(resp)
            if info.kind == "daily_limit":
                return KeyCheck(True, "ok", "The key is valid.",
                                warning="groq_key_out_of_quota")
            if attempt == 1:
                time.sleep(min(max(info.wait_seconds, 0.5), 3.0))
                continue
            return KeyCheck(False, "groq_key_rate_limited",
                            "Groq is rate-limiting this key right now. Try again in a minute.")
        return KeyCheck(False, "groq_unreachable",
                        f"Groq answered HTTP {resp.status_code} while checking the key. "
                        "Try again in a minute.")
    return KeyCheck(False, "groq_key_rate_limited",
                    "Groq is rate-limiting this key right now. Try again in a minute.")


def validate_key(key: str) -> KeyCheck:
    """
    The full check a key must pass before it is saved.

    Format, then `GET /models`, then one tiny completion per model. The first
    failure is returned. A key that is valid but out of today's quota passes
    with `warning="groq_key_out_of_quota"` — it refills continuously, and
    refusing it would tell the user their working key is broken.
    """
    bad = check_format(key)
    if bad:
        return bad
    models = check_models(key)
    if not models.ok:
        return models
    warning = ""
    for model in required_models():
        result = _probe_model(key, model)
        if not result.ok:
            return result
        warning = warning or result.warning
    if warning:
        return KeyCheck(True, "ok",
                        "The key is valid, but Groq says it is out of quota for today. "
                        "Its budget refills at about 8,333 tokens an hour.", warning=warning)
    return KeyCheck(True, "ok", "The key works with both models.")


# ── The build's key context ───────────────────────────────────────────────────

def key_context_for_owner(owner_id: Optional[str]):
    """
    Which organisation a build spends: the operator's pool for an unowned or
    admin build, otherwise the owner's own stored key.

    A user with several saved keys gets all their verified keys, in their
    fallback order: the build spends the first and moves to the next when Groq
    refuses one or it is out of today's quota.

    Raises GroqKeyMissing when a user's build has no readable, verified key.
    """
    import llm_client
    from api_platform import database as db

    if not owner_id:
        return llm_client.operator_key_context()
    user = db.get_user(owner_id)
    if user is None:
        raise GroqKeyMissing("the build's owner no longer exists")
    if user.get("role") == "admin":
        return llm_client.operator_key_context()
    stored = db.list_groq_key_ciphertexts(owner_id)
    if not stored:
        raise GroqKeyMissing("no verified Groq key is saved for this account")
    keys = []
    for row in stored:
        key = decrypt(row["ciphertext"])
        if key:
            keys.append(key)
        else:
            db.mark_groq_key_unverified(owner_id, row["key_id"])
    if not keys:
        raise GroqKeyMissing("the saved Groq key could not be decrypted; add it again")
    return llm_client.user_keys_context(keys, owner_id=owner_id)
