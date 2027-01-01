"""Secrets never reach a record, and nothing else is taken from one.

A record goes into git and is served to a model, and an API fact that it lacks is a fact the model
does not have. So a value is left out only where it really is a secret. This module leaves out in
place: a key or token of a known format, the value of an Authorization, cookie or API key header,
a credential of a Postman `auth` block, and a variable of a Postman environment that is marked as a
secret. `sweep` then masks the secrets inside the text, and the copies of the values left out. A
name such as `password` on a documentation value decides nothing. Every value that goes is listed,
with its place, its label and the detector, and without the value. A `{{variable}}` is a name, not
a secret, so it stays. In XSD and WSDL files only documentation and values are cleaned.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from xml.sax.saxutils import escape

from hive.apispec import mask
from hive.apispec.mask import AUTH_HEADER, BASIC, BEARER, COOKIE, HEADER, KNOWN_FORMAT
from hive.apispec.mask import KNOWN_FORMATS as _KNOWN_FORMATS
from hive.apispec.model import Redaction, SourceDocument, SpecError
from hive.apispec.readers.refs import NAME_MAPS, Files, at
from hive.apispec.readers.xmltree import Document, text_of
from hive.apispec.sweep import sweep

REASON = "possible credential"
AUTH_BLOCK, SECRET_VARIABLE = "auth block", "secret variable"
REDACTED = f"<left out: {REASON}>"

# Keys whose value points somewhere. It is never rewritten.
_POINTERS = frozenset({"$ref", "$id", "$schema", "$anchor", "operationRef"})
# Keywords whose value is a value of the thing they describe
_VALUES = frozenset({"example", "default", "const"})
# The members of an OpenAPI Example Object that hold its value
_EXAMPLE_VALUES = frozenset({"value", "dataValue", "serializedValue"})
_SECRET_KEY = re.compile(
    r"passw|passphrase|pwd|(?:^|[_-])pass$|secret|token|api[-_ ]?key|access[-_ ]?key|"
    r"private[-_ ]?key|credential|authorization|cookie|session[-_ ]?id|signature|"
    r"(?:^|[-_.])auth$|basic[-_ ]?auth$|auth[-_ ]?(?:key|header)$", re.IGNORECASE)
# A setting of an `auth` block under one of these names holds the secret itself, so a copy of its
# value is a copy of the secret. A user name is left out in place, and looked for nowhere.
_SECRET_SETTING = re.compile(r"(?i)pass|secret|token|key$|^value$|credential|signature")
_SCHEME = re.compile(r"(?i)^\s*(?:bearer|basic|token|apikey|api-key|oauth)\s+")
_COOKIE_ATTRIBUTES = frozenset({"path", "domain", "expires", "max-age", "samesite", "version",
                                "comment", "priority"})
_NAMES_NO_SECRET = re.compile(
    r"(?:url|uri|type|name|endpoint|expiry|expires\w*|expiration|ttl|prefix|location|policy)$",
    re.IGNORECASE)
_CREDENTIAL_HEADER = re.compile(r"^(?:proxy-)?authorization$|^(?:set-)?cookie$|api[-_]?key",
                                re.IGNORECASE)
_PLACEHOLDER = re.compile(r"\{\{[^{}]*\}\}|<[^<>]*>")
_ONLY_SCHEME = re.compile(r"^[\s:]*(?:(?:bearer|basic|token|apikey|api-key|oauth)\b)?[\s:]*$",
                          re.IGNORECASE)
# Settings of an `auth` block that describe the method and hold no credential.
_AUTH_PUBLIC = frozenset({
    "in", "addtokento", "headerprefix", "grant_type", "granttype", "client_authentication",
    "accesstokenurl", "authurl", "refreshtokenurl", "redirect_uri", "redirecturi", "scope",
    "tokenname", "tokentype", "algorithm", "challengealgorithm", "region", "service",
    "usebrowser", "qop", "audience", "resource", "useridentityprovider", "signaturemethod",
    "version", "callback", "realm", "addparamstoheader", "addemptyparamstosign", "includebodyhash",
    "baseurl", "headerstosign", "domain", "workstation", "queryparamkey", "issecretbase64encoded",
})

_CDATA = re.compile(r"(<!\[CDATA\[.*?\]\]>)", re.DOTALL)  # where `<` is text as it is written
def secret_key(name: str) -> bool:
    return bool(_SECRET_KEY.search(name)) and not _NAMES_NO_SECRET.search(name)


def harmless(value: str) -> bool:
    """True when nothing but variables and a scheme word is left of a value."""
    return bool(_ONLY_SCHEME.match(_PLACEHOLDER.sub("", value)))


def _secrets_of(value: str) -> Iterator[str]:
    """The secrets that a removed value holds: a header value without its scheme word, the value
    of each cookie, and the password of a basic credential."""
    bare = _SCHEME.sub("", value).strip()
    yield bare
    decoded = mask.basic_credential(bare)
    if decoded:
        yield decoded.partition(":")[2]
    for pair in bare.split(";"):
        name, found, held = pair.partition("=")
        if found and name.strip().lower() not in _COOKIE_ATTRIBUTES and held.strip("= "):
            yield held.strip()


def holds_known_key(text: str) -> bool:
    return any(pattern.search(text) for pattern in _KNOWN_FORMATS)


class Redactor:
    def __init__(self, key_names: frozenset[str]) -> None:
        """`key_names` are the names of the API key headers that the input declares."""
        self.found: list[Redaction] = []
        # (file, `$ref`) that stands where a credential is described
        self.referred: list[tuple[str, str]] = []
        # The values left out, in memory only, so that their copies are masked too.
        self.copies = mask.Copies(mask.API_PROSE)
        self.key_names = key_names
        self.file = ""
        # Documents of one corpus layout may share one schema set, and must go on sharing it.
        self._shared: dict[tuple[str, int], tuple[Any, Any]] = {}

    def credential_header(self, name: str) -> bool:
        return bool(_CREDENTIAL_HEADER.search(name)) or name.lower() in self.key_names

    def _remove(self, value: object, location: str, label: str, detector: str) -> str:
        self.found.append(Redaction(self.file, location, label[:60], detector))
        if detector != AUTH_BLOCK or _SECRET_SETTING.search(label):
            for secret in _secrets_of(str(value)):
                self.copies.learn(secret, label[:60])
        return REDACTED

    def _once(self, use: str, node: Any, make: Callable[[], Any]) -> Any:
        if (use, id(node)) not in self._shared:
            self._shared[(use, id(node))] = (node, make())  # holding `node` keeps its id its own
        return self._shared[(use, id(node))][1]

    def keys(self, value: str, location: str) -> str:
        """Leave out each key or token of a known format."""
        def cut(match: re.Match[str]) -> str:
            key = match.group(0)
            return self._remove(key, location, mask.format_name(key), KNOWN_FORMAT)

        for pattern in _KNOWN_FORMATS:
            value = pattern.sub(cut, value)
        return value

    def xml(self, data: bytes) -> bytes:
        """An XSD or WSDL file without the known keys and tokens in its documentation and its
        default, fixed and enumeration values."""
        def clean(value: str, line: int) -> str:
            return "".join(
                piece if _CDATA.fullmatch(piece) else piece.replace(REDACTED, escape(REDACTED))
                for piece in _CDATA.split(self.keys(value, f"line {line}")))

        try:
            return Document(data).cleaned(clean) if holds_known_key(text_of(data)) else data
        except SpecError:
            return data  # the readers report it

    def text(self, value: str, location: str) -> str:
        """Leave out the known keys and tokens, and each header value that is written as text."""
        def group(number: int, label: str = "") -> Any:
            def cut(match: re.Match[str]) -> str:
                start = match.start(number) - match.start(0)
                end = match.end(number) - match.start(0)
                found = match.group(0)
                named = label or match.group(1)
                removed = self._remove(match.group(number), location, named, AUTH_HEADER)
                return found[:start] + removed + found[end:]
            return cut

        value = self.keys(value, location)
        value = BEARER.sub(group(1, "Bearer"), value)
        value = BASIC.sub(lambda m: group(1, "Basic")(m) if mask.basic_credential(m.group(1))
                          else m.group(0), value)
        value = HEADER.sub(lambda m: group(2)(m) if not harmless(m.group(2)) else m.group(0),
                           value)
        return COOKIE.sub(group(2), value)

    def _value(self, value: Any, location: str, label: str, detector: str) -> Any:
        """A value that stands where a credential belongs."""
        if isinstance(value, str):
            return (self.text(value, location) if harmless(value)
                    else self._remove(value, location, label, detector))
        if isinstance(value, bool) or value is None:
            return value
        if isinstance(value, int | float):
            return self._remove(value, location, label, detector)
        if isinstance(value, list):
            return [self._value(v, f"{location}[{n}]", label, detector)
                    for n, v in enumerate(value)]
        return {k: self._value(v, f"{location}.{k}", label, detector) for k, v in value.items()}

    def _auth(self, auth: Any, location: str) -> Any:
        if not isinstance(auth, dict):
            return self.walk(auth, location, True)
        out: dict[str, Any] = {}
        for method, settings in auth.items():
            here = f"{location}.{method}"
            if method == "type":
                out[method] = settings
                continue
            if isinstance(settings, list):
                entries = []
                for number, entry in enumerate(settings):
                    at_entry = f"{here}[{number}]"
                    if not isinstance(entry, dict):
                        entries.append(self._value(entry, at_entry, method, AUTH_BLOCK))
                        continue
                    name = str(entry.get("key", ""))
                    public = name.lower() in _AUTH_PUBLIC or (method == "apikey" and name == "key")
                    entries.append(self._entry(entry, at_entry, not public, True, AUTH_BLOCK))
                out[method] = entries
            elif isinstance(settings, dict):
                out[method] = {
                    k: self.walk(v, f"{here}.{k}", True)
                    if k.lower() in _AUTH_PUBLIC or (method == "apikey" and k == "key")
                    else self._value(v, f"{here}.{k}", k, AUTH_BLOCK)
                    for k, v in settings.items()}
            else:
                out[method] = self._value(settings, here, method, AUTH_BLOCK)
        return out

    def _entry(self, entry: Any, location: str, secret: bool, postman: bool,
               detector: str) -> Any:
        """An auth setting, header or cookie written as an object. `secret` leaves its value out."""
        if not isinstance(entry, dict):
            return self.walk(entry, location, postman)
        label = str(entry.get("key", entry.get("name", "")))
        return {k: self._value(v, f"{location}.{k}", label, detector) if secret and k == "value"
                else self.walk(v, f"{location}.{k}", postman) for k, v in entry.items()}

    def _headers(self, headers: Any, location: str, postman: bool) -> Any:
        """Headers as a list of entries or a map by name. The value of an Authorization, cookie or
        API key header is left out."""
        if isinstance(headers, list):
            return [self._entry(
                header, f"{location}[{n}]", isinstance(header, dict) and self.credential_header(
                    str(header.get("key", header.get("name", "")))), postman, AUTH_HEADER)
                for n, header in enumerate(headers)]
        if isinstance(headers, dict):
            return {name: self._value(value, f"{location}.{name}", name, AUTH_HEADER)
                    if self.credential_header(name) and not isinstance(value, dict)
                    else self.walk(value, f"{location}.{name}", postman)
                    for name, value in headers.items()}
        return self.walk(headers, location, postman)

    def walk(self, node: Any, location: str, postman: bool = False) -> Any:
        """A collection, or the data of an example. Only a collection has `auth` blocks, `header`
        lists and saved cookies."""
        if isinstance(node, str):
            return self.text(node, location)
        if isinstance(node, list):
            return [self.walk(v, f"{location}[{n}]", postman) for n, v in enumerate(node)]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for key, value in node.items():
            here = f"{location}.{key}"
            if postman and key == "auth":
                out[key] = self._auth(value, here)
            elif postman and key == "cookie" and isinstance(value, list):
                out[key] = [self._entry(c, f"{here}[{n}]", True, postman, AUTH_HEADER)
                            for n, c in enumerate(value)]
            elif key == "headers" or (postman and key == "header"):
                out[key] = self._headers(value, here, postman)
            else:
                out[key] = self.walk(value, here, postman)
        return out

    def _data(self, value: Any, location: str, secret: bool) -> Any:
        return (self._value(value, location, "credential parameter", AUTH_HEADER) if secret
                else self.walk(value, location))

    def _examples(self, node: Any, location: str, secret: bool) -> Any:
        if not isinstance(node, dict):  # JSON Schema: a list of values
            return self._data(node, location, secret)
        out: dict[str, Any] = {}
        for name, example in node.items():
            here = f"{location}.{name}"
            if not isinstance(example, dict):
                out[name] = self._data(example, here, secret)
                continue
            if secret and isinstance(example.get("$ref"), str):
                self.referred.append((self.file, example["$ref"]))
            out[name] = {
                k: self._data(v, f"{here}.{k}", secret) if k in _EXAMPLE_VALUES
                else v if k in _POINTERS else self.walk(v, f"{here}.{k}")
                for k, v in example.items()}
        return out

    def _named(self, holder: str, node: dict[str, Any], location: str, secret: bool) -> Any:
        def make() -> dict[str, Any]:
            return {name: self.specification(
                value, f"{location}.{name}",
                secret or (holder == "headers" and self.credential_header(name)))
                for name, value in node.items()}

        return self._once(f"named {secret}", node, make) if holder == "schemas" else make()

    def specification(self, node: Any, location: str, secret: bool = False) -> Any:
        """A JSON or YAML specification, or a part of one. Its structure stays. Where it describes
        an Authorization, cookie or API key header, every value it gives is left out."""
        if isinstance(node, str):
            return self.text(node, location)
        if isinstance(node, list):
            return [self.specification(v, f"{location}[{n}]", secret) for n, v in enumerate(node)]
        if not isinstance(node, dict):
            return node
        name, place = node.get("name"), node.get("in")
        if isinstance(name, str) and isinstance(place, str):  # a parameter or an API key
            secret = secret or place == "cookie" \
                or (place == "header" and self.credential_header(name))
        out: dict[str, Any] = {}
        for key, value in node.items():
            here = f"{location}.{key}"
            if key in _POINTERS and isinstance(value, str):
                if secret and key == "$ref":
                    self.referred.append((self.file, value))
                out[key] = value
            elif key in _VALUES or (secret and key in _EXAMPLE_VALUES):
                out[key] = self._data(value, here, secret)
            elif key == "examples":
                out[key] = self._examples(value, here, secret)
            elif key.startswith("x-"):
                out[key] = self._value(value, here, "credential parameter", AUTH_HEADER) \
                    if secret and "example" in key else self.walk({key: value}, location)[key]
            elif key in NAME_MAPS and isinstance(value, dict):
                out[key] = self._named(key, value, here, secret)
            else:
                out[key] = self.specification(value, here, secret)
        return out

    def environment(self, content: dict[str, Any]) -> dict[str, Any]:
        """A Postman environment or globals file. A variable keeps its value unless Postman or its
        key marks it as a secret."""
        return {key: [self._variable(v, f"$.values[{n}]") for n, v in enumerate(value)]
                if key == "values" and isinstance(value, list) else self.walk(value, f"$.{key}")
                for key, value in content.items()}

    def _variable(self, entry: Any, location: str) -> Any:
        if not isinstance(entry, dict):
            return self.walk(entry, location)
        name = str(entry.get("key", ""))
        marked = entry.get("type") == "secret" or secret_key(name)
        out: dict[str, Any] = {}
        for key, value in entry.items():
            here = f"{location}.{key}"
            if key == "value" and marked:
                out[key] = self._value(value, here, name, SECRET_VARIABLE)
            elif key == "value" and isinstance(value, str):
                out[key] = self.keys(value, here)
            else:
                out[key] = self.walk(value, here)
        return out


def _survey(node: Any, key_names: set[str], seen: set[int]) -> None:
    """The names of the API key headers that `node` declares."""
    if isinstance(node, list):
        for item in node:
            _survey(item, key_names, seen)
    if not isinstance(node, dict) or id(node) in seen:
        return
    seen.add(id(node))
    if node.get("type") == "apiKey" and node.get("in") == "header" \
            and isinstance(node.get("name"), str):
        key_names.add(node["name"].lower())
    for value in node.values():
        _survey(value, key_names, seen)


def omit_keys(text: str, file: str, location: str) -> tuple[str, list[Redaction]]:
    """`text` without its known keys and tokens, and what was left out."""
    redactor = Redactor(frozenset())
    redactor.file = file
    return redactor.keys(text, location), redactor.found


def omit_secrets(text: str, file: str, location: str,
                 copies: mask.Copies | None) -> tuple[str, list[Redaction]]:
    """Text of a plug-in without its secrets, and what was left out."""
    text, omitted = omit_keys(text, file, location)
    spans = mask.find(text, mask.API_PROSE)
    if copies:
        spans = mask.join(spans, copies.find(text))
    if not spans:
        return text, omitted
    masked = mask.apply(text, spans)
    return masked, omitted + [Redaction(file, location, s.label, s.detector) for s in spans]


def remaining_keys(documents: Sequence[SourceDocument],
                   others: Mapping[str, Any]) -> Iterator[tuple[str, str, str]]:
    """(file, location, key) for each known key or token of the input that stands where nothing
    removes it. A line of XML is a line of the file as given. The location never shows a key."""
    def below(node: Any, location: str) -> Iterator[tuple[str, str]]:
        if isinstance(node, str):
            yield from ((location, m.group(0)) for p in _KNOWN_FORMATS for m in p.finditer(node))
        elif isinstance(node, list):
            for number, value in enumerate(node):
                yield from below(value, f"{location}[{number}]")
        elif isinstance(node, dict):
            for key, value in node.items():
                yield from below(str(key), f"{location}.{key}")
                yield from below(value, f"{location}.{key}")

    def written(data: bytes) -> Iterator[tuple[str, str]]:
        text = text_of(Document(data).cleaned(lambda value, _: "\n" * value.count("\n")))
        for pattern in _KNOWN_FORMATS:
            for match in pattern.finditer(text):
                yield f"line {text.count(chr(10), 0, match.start()) + 1}", match.group(0)

    cleaned = omit_credentials(documents, others)
    contents = [(d.name, d.content if isinstance(d.content, bytes) else c.content)
                for d, c in zip(documents, cleaned.documents, strict=True)]
    for file, content in [*contents, *cleaned.others.items()]:
        found = written(content) if isinstance(content, bytes) else below(content, "$")
        for location, key in found:
            yield file, omit_keys(location, file, "")[0], key


@dataclass
class Cleaned:
    """The input without its secrets."""

    documents: list[SourceDocument]
    others: dict[str, Any]
    omitted: list[Redaction]
    copies: mask.Copies


def omit_credentials(documents: Sequence[SourceDocument], others: Mapping[str, Any]) -> Cleaned:
    """The one place that leaves secrets out, for the readers and for the check."""
    parsed = [d for d in documents if not isinstance(d.content, bytes)]
    key_names: set[str] = set()
    seen: set[int] = set()
    for content in [*(d.content for d in parsed), *others.values()]:
        _survey(content, key_names, seen)
    redactor = Redactor(frozenset(key_names))

    def clean(document: SourceDocument) -> Any:
        redactor.file = document.name
        if isinstance(document.content, bytes):
            return redactor.xml(document.content)
        if document.format == "postman-environment":
            return redactor.environment(document.content)
        if document.format == "postman":
            return redactor.walk(document.content, "$", True)
        return redactor.specification(document.content, "$")

    contents = [clean(d) for d in documents]
    rest: dict[str, Any] = {}
    for name, value in sorted(others.items()):
        redactor.file = name
        # A file of schemas that other files refer to: its top keys name what they hold.
        rest[name] = redactor._named("schemas", value, "$", False) if isinstance(value, dict) \
            else redactor.specification(value, "$")

    # What a credential refers to describes that credential too.
    if redactor.referred:
        described = {d.name: (d.content, content) for d, content in zip(documents, contents,
                                                                         strict=True)
                     if d.format in ("openapi", "json-schema")}
        described.update({name: (others[name], rest[name]) for name in rest})
        files = Files({name: raw for name, (raw, _) in described.items()})
        done: set[tuple[str, str]] = set()
        while redactor.referred:
            source, ref = redactor.referred.pop()
            try:
                target, pointer = files.resolve(source, ref)
            except ValueError:
                continue  # the readers report it
            if (target, pointer) in done:
                continue
            done.add((target, pointer))
            node = at(described[target][1], pointer)
            if isinstance(node, dict):
                redactor.file = target
                changed = redactor.specification(node, f"${pointer.replace('/', '.')}", True)
                node.clear()
                node.update(changed)

    cleaned = [replace(d, content=c) for d, c in zip(documents, contents, strict=True)]
    contents, rest, masked = sweep(cleaned, rest, redactor.copies)
    return Cleaned([replace(d, content=c) for d, c in zip(cleaned, contents, strict=True)],
                   rest, redactor.found + masked, redactor.copies)
