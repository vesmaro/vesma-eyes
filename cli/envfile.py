"""Env-file loading with set-a semantics for ``cli serve``.

The unit profile sources board.env with ``set -a; . file; set +a``, so the
CLI's parser must agree with the shell on every construct the file uses:
KEY=value lines, comments, blank lines, an optional ``export `` prefix,
and single- or double-quoted values. Anything else (``$`` expansions,
backticks, inline substitution) is shell territory — the parser FAILS
CLOSED instead of guessing a value the shell would compute differently,
because the unit sources the SAME file: a divergence here would start the
server against a different configuration than the CLI reports.

Values are taken LITERALLY: no expansion, no escapes, no truncation.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .errors import EnvFileError

_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")


def parse_env_file(text: str, *, source: str = "<env-file>") -> list[tuple[str, str]]:
    """Parse set-a-compatible KEY=value lines into ordered pairs.

    Accepted per line: blank, ``# comment``, optional ``export `` prefix,
    then ``KEY=value`` where KEY matches ``[A-Z_][A-Z0-9_]*`` and value is
    a bare token (no whitespace, no shell metacharacters) or a fully
    quoted string. A double-quoted value must not contain ``$`` or
    backtick (the shell would expand them); a single-quoted value is
    literal, as in the shell.
    """
    pairs: list[tuple[str, str]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        if not sep:
            raise EnvFileError(
                f"{source}:{lineno}: not a KEY=value line: {line[:60]!r}")
        key = key.strip()
        if not _KEY_RE.match(key):
            raise EnvFileError(f"{source}:{lineno}: invalid variable name {key!r}")
        value = value.strip()
        if not value:
            raise EnvFileError(f"{source}:{lineno}: {key}: empty values are not accepted")
        if value[0] in "\"'":
            quote = value[0]
            inner = value[1:-1]
            if len(value) < 2 or not value.endswith(quote) or not inner:
                raise EnvFileError(
                    f"{source}:{lineno}: {key}: unterminated {quote}-quoted value")
            if quote == '"' and any(ch in inner for ch in "$`"):
                raise EnvFileError(
                    f"{source}:{lineno}: {key}: double-quoted value contains "
                    "$/backtick — the shell would expand it; fail-closed")
            value = inner
        elif any(ch in value for ch in " \t$`#\"'"):
            # Shell would expand/split/comment any of these on a bare
            # value — refuse to guess a different assignment than the
            # unit's `set -a` source would produce.
            raise EnvFileError(
                f"{source}:{lineno}: {key}: unquoted value contains shell "
                "metacharacters; quote the value in the env file")
        pairs.append((key, value))
    return pairs


def load_env_file(path: Path, *,
                  environ: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """Read + parse + APPLY an env file into ``environ`` (default
    ``os.environ``) and return the parsed pairs.

    set-a semantics: file values OVERRIDE variables already present in
    the environment — exactly what the unit's ``set -a; . file; set +a``
    does on top of whatever systemd exported.
    """
    target = os.environ if environ is None else environ
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise EnvFileError(f"env file not found: {path}") from exc
    except OSError as exc:
        raise EnvFileError(f"env file unreadable: {path}: {exc}") from exc
    pairs = parse_env_file(text, source=str(path))
    for key, value in pairs:
        target[key] = value
    return pairs
