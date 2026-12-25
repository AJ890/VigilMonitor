"""Stored secrets never leave the server: they are shown as MASK, and MASK sent back means "keep the old one".

An old secret is only reused for the same destination. Otherwise anyone holding an admin session could
point a camera or a target at their own machine and have the stored password delivered to it.
"""
from __future__ import annotations

import re
from typing import Any, Iterable
from urllib.parse import urlsplit

from ..models import MASK, SECRET_KEYS

# The password in rtsp://user:password@host (the last '@' counts, the user may be an e-mail address), or in the
# .../user=admin&password=x style some cameras use. Such a value goes on until the next parameter (a second "?" starts
# none): what else it may contain is up to the camera, and hiding too much is the safe side.
_URL_SECRET = re.compile(r"(?P<user>(?<=://)[^/?#:]*:)(?P<a>[^/?#]*)(?=@)"
                         r"|(?P<key>(?P<sep>[?&/_;])"
                         r"(?P<name>password|passwd|pass|pwd|psw|loginpas|token|secret|auth)=)"
                         r"(?P<b>(?:(?!(?P=sep)(?<!\?)[a-z]+=)[^&])*)", re.I)
# Where a secret goes and how well it is protected on the way there.
_DESTINATION = ("kind", "host", "endpoint", "server", "url", "port", "security", "tls", "secure")
_URL_MOVED = "The address changed, so its password has to be entered again."


class SecretError(ValueError):
    """A masked secret came back but there is no stored value it may stand for."""


def mask_url(url: str) -> str:
    return _URL_SECRET.sub(lambda m: (m["user"] or m["key"]) + (MASK if (m["a"] or m["b"]) else ""), url)


def mask(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: MASK if k in SECRET_KEYS and v else mask(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask(v) for v in value]
    if isinstance(value, str) and "://" in value:
        return mask_url(value)
    return value


def _host(url: str) -> str | None:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _url_secrets(url: str) -> list[tuple[str, str]]:
    """The name and value of every secret in the URL; the password of the login has the name ''."""
    return [((m["name"] or "").lower(), m["a"] or m["b"]) for m in _URL_SECRET.finditer(url) if m["a"] or m["b"]]


def unmask_url(new: str, stored: Iterable[str]) -> str:
    """Put the secrets back, taken from the first stored URL that points at the same host."""
    masked = {name: value for name, value in _url_secrets(new) if MASK in value}
    if not masked:
        return new
    host = _host(new)
    stored = list(stored)
    for old in stored:
        if mask_url(old) == new:
            return old
    if set(masked.values()) != {MASK}:  # something was typed next to the stars
        raise SecretError("Enter the whole password again, without the stars.")
    for old in stored:
        if host is None or _host(old) != host:
            continue
        found = dict(_url_secrets(old))
        if masked.keys() <= found.keys():
            return _URL_SECRET.sub(
                lambda m: (m["user"] or m["key"]) + (found[(m["name"] or "").lower()] if MASK in (m["a"], m["b"])
                                                     else m["a"] or m["b"] or ""), new)
    raise SecretError(_URL_MOVED)


def unmask(new: Any, old: Any) -> Any:
    """Replace every MASK in `new` with the value at the same place in `old`. List items are matched by id."""
    if isinstance(new, dict):
        old = old if isinstance(old, dict) else {}
        moved = any(new.get(k) != old.get(k) and mask(old.get(k)) != new.get(k)
                    for k in _DESTINATION if k in new or k in old)  # one left out would fall back to a default
        out = {}
        for k, v in new.items():
            if k in SECRET_KEYS and v == MASK:
                if moved or not old.get(k):
                    raise SecretError(f"Enter the {k.replace('_', ' ')} again. "
                                      "The stored one is only used with the address and security it was saved with.")
                v = old[k]
            else:
                v = unmask(v, old.get(k))
            out[k] = v
        # A channel or target that became another kind keeps nothing, even where option names match. Options that were
        # left out mean the stored ones.
        if new.get("kind", old.get("kind")) != old.get("kind") and _has_mask(new.get("options", mask(old.get("options")))):
            raise SecretError("Enter the passwords and keys again: the type changed.")
        return out
    if isinstance(new, (list, tuple)):
        by_id = {x["id"]: x for x in old or [] if isinstance(x, dict) and "id" in x} if isinstance(old, (list, tuple)) else {}
        return [unmask(x, by_id.get(x.get("id")) if isinstance(x, dict) and isinstance(x.get("id"), str) else None)
                for x in new]
    if isinstance(new, str) and "://" in new and MASK in new:
        if isinstance(old, str) and mask_url(old) == new:
            return old
        # Stricter than for cameras: another port or plain http counts as another address.
        if any(MASK in value for _, value in _url_secrets(new)):
            raise SecretError(_URL_MOVED)
    return new


def _has_mask(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_has_mask(v) for v in value.values())
    return value == MASK
