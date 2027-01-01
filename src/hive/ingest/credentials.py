"""Is this file a credential or a secret? Decided before anything else reads it.

A file this module names is `excluded`: no handler takes it and nothing sends it anywhere. The
only thing that leaves here is the kind. No byte of a value is returned, logged or stored.

It looks for files that are secrets: private keys, keystores, the JSON files that carry a key
or a token for a cloud account, the login files of tools, and settings files that give a value to
a secret name. A file is a settings file only when each of its lines is a `name=value`
assignment, a section name, a comment or empty. It does not search the text of a document for
passwords.

The ladder asks a second, wider question of what it would send to a model: does it look like a
key or a password (`named_like_keys`, `holds_credentials`)? That check errs on the side of
keeping content back: a file that the routing decision holds back still gets decided, by a person,
and a credential that was sent cannot be taken back.
"""
from __future__ import annotations

import codecs
import json
import mmap
import re
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePath, PurePosixPath

import yaml

from hive.ingest.detect import MARKDOWN_EXTENSIONS

# A key file is small. JSON larger than this is still searched for a private key block.
_JSON_BYTES = 8 * 1024 * 1024
_SETTINGS_BYTES = 1024 * 1024
# UTF-16 text has to be decoded before it can be searched.
_UTF16_BYTES = 64 * 1024 * 1024
_UTF16 = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)

# A marker alone is documentation. A key is a marker followed by base64. The separators allow
# for armour headers, indentation and the written-out line breaks of a JSON string.
_BREAK = rb"(?:\s|\\r|\\n)"
_PRIVATE_KEY = re.compile(
    rb"-----BEGIN ((?:[A-Z0-9]{1,16} ){0,3})PRIVATE KEY(?: BLOCK)?-----" + _BREAK + rb"{0,64}"
    rb"(?:(?:Proc-Type|DEK-Info|Version|Comment|Charset|Hash|MessageID):[^\r\n\\]{0,200}"
    + _BREAK + rb"{1,64}){0,10}"
    rb"(?:[A-Za-z0-9+=]|\\?/){40}"
)

_MAGIC = (
    (b"\xfe\xed\xfe\xed\x00\x00\x00", "Java keystore"),
    (b"\xce\xce\xce\xce\x00\x00\x00", "Java keystore"),
    (b"\x03\xd9\xa2\x9a\x67\xfb\x4b\xb5", "KeePass database"),
    (b"\x03\xd9\xa2\x9a\x65\xfb\x4b\xb5", "KeePass database"),
)

# -- DER ----------------------------------------------------------------------------------------

_SEQUENCE, _INTEGER, _OCTETS, _OID = 0x30, 0x02, 0x04, 0x06
_PKCS7 = frozenset(map(bytes.fromhex, ("2a864886f70d010701", "2a864886f70d010702")))
_KEY_ALGORITHMS = frozenset(map(bytes.fromhex, (
    "2a864886f70d010101", "2a864886f70d01010a", "2a8648ce3d0201", "2a8648ce380401",
    "2b656e", "2b656f", "2b6570", "2b6571",
)))
# PBES2 and the older PKCS#5 and PKCS#12 password schemes.
_PASSWORD_SCHEMES = (bytes.fromhex("2a864886f70d0105"), bytes.fromhex("2a864886f70d010c01"))


def _tlv(data: bytes | mmap.mmap, at: int) -> tuple[int, int, int | None]:
    """(tag, where the value starts, its length). The length is None when it is indefinite."""
    tag, first = data[at], data[at + 1]
    if first < 0x80:
        return tag, at + 2, first
    if first == 0x80:
        return tag, at + 2, None
    count = first & 0x7F
    if count > 4 or at + 2 + count > len(data):
        raise IndexError("not a DER length")
    return tag, at + 2 + count, int.from_bytes(data[at + 2: at + 2 + count], "big")


def _elements(data: bytes | mmap.mmap, at: int, count: int) -> Iterator[tuple[int, int, int]]:
    """Up to `count` elements of definite length, read one after another."""
    for _ in range(count):
        if at >= len(data):
            return
        tag, start, size = _tlv(data, at)
        if size is None:
            yield tag, start, 0
            return
        yield tag, start, size
        at = start + size


def _first_oid(data: bytes | mmap.mmap, start: int) -> bytes:
    tag, value, size = _tlv(data, start)
    return bytes(data[value: value + (size or 0)]) if tag == _OID else b""


def _der(data: bytes | mmap.mmap) -> str | None:
    if len(data) < 8 or data[0] != _SEQUENCE:
        return None
    _, start, size = _tlv(data, 0)
    if size is not None and start + size != len(data):
        return None
    parts = list(_elements(data, start, 4))
    if len(parts) < 2:
        return None
    (first, at, length), (second, then, extent) = parts[0], parts[1]
    if first == _INTEGER and length == 1:
        version = data[at]
        if version == 3 and second == _SEQUENCE and _first_oid(data, then) in _PKCS7:
            return "PKCS#12 keystore"
        if version in (0, 1) and second == _SEQUENCE and _first_oid(data, then) in _KEY_ALGORITHMS:
            return "private key (DER)"
        # PKCS#1: version 0, then a modulus, a public exponent and a private exponent.
        if (version == 0 and size is not None and len(parts) == 4
                and [p[0] for p in parts[1:]] == [_INTEGER] * 3 and extent >= 64
                and parts[3][2] >= 64):
            return "private key (DER)"
        # SEC1: version 1, the private value, then the curve or the public point.
        if (version == 1 and second == _OCTETS and 20 <= extent <= 66 and len(parts) > 2
                and parts[2][0] in (0xA0, 0xA1)):
            return "private key (DER)"
    # Encrypted PKCS#8: the password scheme, then the sealed key.
    if (first == _SEQUENCE and second == _OCTETS
            and _first_oid(data, at).startswith(_PASSWORD_SCHEMES)):
        return "private key (DER)"
    return None


# -- text ---------------------------------------------------------------------------------------

def _objects(document: object) -> Iterator[dict[str, object]]:
    pending = [document]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            yield value
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


def _filled(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _json(data: bytes | mmap.mmap) -> str | None:
    head = bytes(data[:4096]).removeprefix(codecs.BOM_UTF8).lstrip()
    if not head.startswith((b"{", b"[")) or len(data) > _JSON_BYTES:
        return None
    try:
        document = json.loads(bytes(data).decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return None
    for found in _objects(document):
        if found.get("type") == "service_account" and _filled(found.get("private_key")):
            return "service account key"
        if found.get("type") == "authorized_user" and _filled(found.get("refresh_token")):
            return "OAuth refresh token"
        for key in ("installed", "web"):
            client = found.get(key)
            if (isinstance(client, dict) and _filled(client.get("client_id"))
                    and _filled(client.get("client_secret"))):
                return "OAuth client secret"
    return None


def _private_key_block(data: bytes | mmap.mmap) -> str | None:
    match = _PRIVATE_KEY.search(data)
    if match is None:
        return None
    label = match.group(1)
    if label == b"OPENSSH ":
        return "OpenSSH private key"
    if label == b"PGP ":
        return "PGP private key"
    return "private key block"


# -- settings files -----------------------------------------------------------------------------

# One line of an `.env` or INI file. A quoted value may run over several lines.
_BLANK = re.compile(r"[ \t\r]*(?:[#;][^\n]*)?")
_SECTION = re.compile(r"[ \t]*\[[^\]\r\n]*\][ \t\r]*(?:[#;][^\n]*)?")
_ASSIGNMENT = re.compile(
    r"[ \t]*(?:export[ \t]+)?([A-Za-z_][\w.-]*)[ \t]*="
    r"([ \t]*(?:\"[^\"\\]*(?:\\.[^\"\\]*)*\"|'[^']*')|[^\n]*)[^\n]*")
_MARKDOWN_HEADING = re.compile(r"^ {0,3}#{1,6}(?=\s|\Z)", re.MULTILINE)
_WORDS = re.compile(r"[_.-]+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_URL_WORDS = frozenset({"url", "uri"})
# Short enough that only a whole word counts: a `bypass` is not a pass.
_SECRET_WORDS = frozenset({"key", "keys", "pass", "pw", "creds"})
_SECRET_ENDINGS = (
    "secret", "secrets", "token", "password", "passwd", "pwd", "passphrase", "credential",
    "credentials", "apikey", "accesskey", "secretkey", "privatekey", "authkey",
)
# A value that only points at another one, or asks for one to be written in.
_PLACEHOLDER = re.compile(r"\$\{\w+\}|<[^>]*>")
# The password of `scheme://user:password@host`.
_URL_PASSWORD = re.compile(r"://[^\s/?#:@]*:([^\s/?#@]+)@")
_AWS_KEYS = frozenset({"aws_access_key_id", "aws_secret_access_key", "aws_session_token"})
_PGPASS_FIELD = r"(?:[^:\\\r\n]|\\.)+"
_PGPASS = re.compile(
    rf"(?:[^:\\\s]|\\.)+:(?:\d{{1,5}}|\*):{_PGPASS_FIELD}:{_PGPASS_FIELD}:{_PGPASS_FIELD}")
_NETRC_VALUED = frozenset({"machine", "login", "user", "password", "account"})
_KUBE_SECRETS = ("client-key-data", "client-certificate-data", "token")


def _value(written: str) -> str:
    quoted = written.strip()
    if quoted[:1] in ('"', "'") and quoted[-1:] == quoted[:1]:
        return quoted[1:-1].strip()
    return re.split(r"\s#", written, maxsplit=1)[0].strip()


def _settings(text: str) -> list[tuple[str, str]]:
    """The filled assignments of a settings file, in which every line is an assignment, a
    section name, a comment or empty. Any other text has none."""
    at = 0
    filled: list[tuple[str, str]] = []
    while at < len(text):
        for pattern in (_BLANK, _SECTION, _ASSIGNMENT):
            line = pattern.match(text, at)
            if line and text[line.end(): line.end() + 1] in ("", "\n"):
                break
        else:
            return []
        if pattern is _ASSIGNMENT:
            value = _value(line.group(2))
            if value and not _PLACEHOLDER.fullmatch(value):
                filled.append((line.group(1), value))
        at = line.end() + 1
    return filled


def _secret_name(name: str) -> bool:
    words = [w.lower() for w in _WORDS.split(name)]
    return words[-1] not in _URL_WORDS and any(
        word in _SECRET_WORDS or word.endswith(_SECRET_ENDINGS) for word in words)


def _url_with_password(value: str) -> bool:
    return any(not _PLACEHOLDER.fullmatch(password) for password in _URL_PASSWORD.findall(value))


def _assigned_secret(text: str, judge_names: bool) -> str | None:
    assigned = _settings(text)
    if any(name.lower() in _AWS_KEYS for name, _ in assigned):
        return "AWS access keys"
    if judge_names and any(
            _secret_name(name) or _url_with_password(value) for name, value in assigned):
        return "settings file with secrets"
    return None


def _netrc(lines: list[str]) -> bool:
    words = iter(" ".join(lines).split())
    first, password = True, False
    for word in words:
        if first and word not in ("machine", "default"):
            return False
        first = False
        if word == "macdef":
            break
        if word == "default":
            continue
        if word not in _NETRC_VALUED or next(words, None) is None:
            return False
        password = password or word == "password"
    return password


def _login_file(text: str) -> str | None:
    lines = [line.strip() for line in text.split("\n")]
    lines = [line for line in lines if line and not line.startswith("#")]
    if lines and all(_PGPASS.fullmatch(line) for line in lines):
        return "PostgreSQL password file"
    return "netrc password file" if _netrc(lines) else None


def _kubeconfig(text: str) -> str | None:
    if "users" not in text:
        return None
    try:
        documents = list(yaml.safe_load_all(text))
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
    for document in documents:
        users = document.get("users") if isinstance(document, dict) else None
        for named in users if isinstance(users, list) else []:
            user = named.get("user") if isinstance(named, dict) else None
            if isinstance(user, dict) and any(_filled(user.get(k)) for k in _KUBE_SECRETS):
                return "kubeconfig credentials"
    return None


def _settings_file(data: bytes | mmap.mmap, name: str) -> str | None:
    if len(data) > _SETTINGS_BYTES or data.find(b"\0") >= 0:
        return None
    text = bytes(data).decode("utf-8-sig", "replace")
    markdown = PurePath(name).suffix.lower() in MARKDOWN_EXTENSIONS
    document = markdown and _MARKDOWN_HEADING.search(text)
    return _login_file(text) or _kubeconfig(text) or _assigned_secret(text, not document)


def find_credential(data: bytes | mmap.mmap, name: str) -> str | None:
    """The kind of credential the content is, or None. `name` is the name of the file."""
    head = bytes(data[:64])
    for magic, kind in _MAGIC:
        if head.startswith(magic):
            return kind
    try:
        found = _der(data)
    except IndexError:
        found = None
    if found:
        return found
    if head.startswith(_UTF16):
        data = bytes(data[:_UTF16_BYTES]).decode("utf-16", "replace").encode("utf-8")
        head = data[:64]
    if head.startswith(b"PuTTY-User-Key-File-") and data.find(b"Private-Lines:") >= 0:
        return "PuTTY private key"
    return _json(data) or _private_key_block(data) or _settings_file(data, name)


def credential_in(path: Path) -> str | None:
    """`find_credential` over a file, without reading a large one into memory."""
    with path.open("rb") as handle:
        if not handle.seek(0, 2):
            return None
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            return find_credential(data, path.name)



# -- held back from a model ---------------------------------------------------------------------

_KEY_SUFFIXES = frozenset({
    ".pem", ".key", ".pfx", ".p12", ".ppk", ".jks", ".keystore", ".kdbx", ".gpg", ".asc", ".env",
})
_KEY_NAME = re.compile(
    r"(?<![a-z])(?:passwords?|passwd|pwd|secrets?|credentials?|creds|api[ _\-]?keys?|"
    r"private[ _\-]?keys?|tokens?|id_(?:rsa|dsa|ecdsa|ed25519)|netrc|htpasswd|\.env)(?![a-z])")
# A cell that only names a credential: the value sits beside it or below it.
_LABEL = re.compile(
    r"(?:[a-z0-9]+[ _\-.]){0,3}(?:pass ?word|passwd|pwd|passphrase|(?:client[ _\-]?)?secret"
    r"(?:[ _\-]?key)?|api[ _\-]?key|access[ _\-]?key|(?:(?:access|auth|refresh)[ _\-]?)?token|"
    r"private[ _\-]?key)s?\s*[:#]?")
_VALUES = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.",
    r"[a-z][a-z0-9+.\-]*://[^/\s:@]+:[^/\s@]+@",
    (r"(?:pass ?word|passwd|pwd|passphrase|secret|api[_\-]?key|access[_\-]?key|token)"
     r"[\"']?\s*[:=]\s*[\"']?[^\s\"'{}<>$]{4,}"),
    r"\b(?:bearer|basic)\s+(?=[A-Za-z0-9._~+/\-]*\d)[A-Za-z0-9._~+/=\-]{16,}",
    r"<(?:[\w\-]+:)?(?:password|passwd|pwd|secret|api[_\-]?key|token)\b[^<>]*>[^<\s]{4,}<",
    r"\bidentified\s+by\s+\S{4,}",
))


def named_like_keys(relative: str) -> bool:
    """Whether a path reads like a file of keys or passwords. Such a file is not opened."""
    lowered = relative.casefold()
    return (PurePosixPath(lowered).suffix in _KEY_SUFFIXES
            or _KEY_NAME.search(lowered) is not None)


def holds_credentials(texts: Iterable[str]) -> bool:
    """Whether any cell or line reads like a credential, or names one."""
    return any(
        _LABEL.fullmatch(text.strip().casefold()) or any(p.search(text) for p in _VALUES)
        for text in texts)
