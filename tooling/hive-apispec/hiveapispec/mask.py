"""Secret values inside text, found by code. No model and no network.

hive-apispec uses these rules for API records. hive-ingest uses them for document records and for
the text that it shows to a judge. A rule names the span of a value only. The label, the user name
and the host stay. `MASK` replaces the span, and the finding names its label and its detector,
never the value.

Three sets of rules exist, because the same words mean different things in different places:

- `TEXT`, for documents: every form below.
- `API_PROSE`, for the descriptions and scripts of API sources: the same forms, but a value must be
  plainly a secret. API documentation shows example values, and a record that lacks one lacks a
  fact.
- `API_FIELD`, for the other fields of API sources: the name of a field decides nothing. A value
  goes only where its own shape shows it: a known format, a header, a password in a URL, or a long
  random string near a secret word.
"""
from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass

MASK = "[masked]"

KNOWN_FORMAT = "known key format"
AUTH_HEADER = "auth header"
URL_CREDENTIAL = "URL credential"
CONNECTION_STRING = "connection string"
LABELLED = "labelled secret"
LOGIN_NOTE = "login note"
NEAR_WORD = "random string near a secret word"
COPY = "copy of a secret value"

# -- known formats and headers ------------------------------------------------------------------

_BREAK = r"(?:\s|\\[rn])"  # white space, also as a string writes it
# A private key block holds key material. Its first line alone, as prose names it, is none.
_PEM = re.compile(
    rf"-----BEGIN [A-Z ]*PRIVATE KEY-----{_BREAK}*(?:[A-Za-z-]+:[^\r\n\\]*{_BREAK}+)*"
    r"[A-Za-z0-9+/]{32,}(?:.*?-----END [A-Z ]*PRIVATE KEY-----|"
    rf"={{0,2}}(?:{_BREAK}+[A-Za-z0-9+/]{{16,}}={{0,2}})*)", re.DOTALL)
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]*")
_AWS = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
# Keys of Google, GitHub, GitLab, Slack and Stripe, which their prefix gives away
_PREFIXED = re.compile(
    r"(?<![A-Za-z0-9_-])(?:AIza[A-Za-z0-9_-]{35}|gh[pousr]_[A-Za-z0-9]{36,}"
    r"|github_pat_[A-Za-z0-9_]{22,}|glpat-[A-Za-z0-9_-]{20,}|xox[abeoprs]-[A-Za-z0-9-]{10,}"
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,})(?![A-Za-z0-9_-])")
_ISSUERS = (("AIza", "Google API key"), ("gh", "GitHub token"), ("glpat", "GitLab token"),
            ("xox", "Slack token"), ("sk_", "Stripe key"), ("rk_", "Stripe key"))
# A key or token of one of these formats is a secret wherever it stands.
KNOWN_FORMATS = (_PEM, _JWT, _AWS, _PREFIXED)

BEARER = re.compile(r"(?i)\bbearer\s+(?=[A-Za-z0-9._~+/=-]*[0-9])([A-Za-z0-9._~+/=-]{12,})")
BASIC = re.compile(r"(?i)\bbasic\s+([A-Za-z0-9+/]{8,}={0,2})")
# a header written as text
HEADER = re.compile(
    r"(?i)(?<![\w-])((?:proxy-)?authorization|x-api-key|api-key)[ \t]*:[ \t]*"
    r"(?:(?:bearer|basic|token|apikey)[ \t]+|(?=[^\s\"',;<>{}]{12}))"
    r"([^\s\"',;<>{}]*[0-9][^\s\"',;<>{}]*)")
# The name and the value may stand in quotes, as in a request that a log holds as JSON.
COOKIE = re.compile(
    r"(?i)(?<![\w-])((?:set-)?cookie)[\"']?[ \t]*:[ \t]*[\"']?([^\s\"';=<>{}]+=[^\r\n\"'<>{}]+)")
# A bare `$NAME` counts as a value, so a header that writes one holds one.
_HEADER_VARIABLE = re.compile(
    r"(?i)(?<![\w-])((?:(?:proxy-)?authorization|x-api-key|api-key)[ \t]*:[ \t]*"
    r"(?:(?:bearer|basic|token|apikey)[ \t]+)?|bearer[ \t]+)(\$[A-Za-z_]\w*)")


def format_name(key: str) -> str:
    """What a key of a known format is."""
    for pattern, name in ((_PEM, "private key block"), (_JWT, "JSON Web Token"),
                          (_AWS, "AWS access key id")):
        if pattern.match(key):
            return name
    return next((name for prefix, name in _ISSUERS if key.startswith(prefix)), "key or token")


def basic_credential(value: str) -> str | None:
    """`user:password` when `value` is the base64 of one, else None."""
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
        text = decoded.decode("utf-8")
    except (binascii.Error, ValueError):
        return None
    return text if ":" in text and text.isprintable() else None


# -- what a value is -----------------------------------------------------------------------------

# The two forms that only point at a value. A bare `$NAME` is a value.
REFERENCE = re.compile(r"\$\{\w+\}|<[^>]*>")
# An API source also writes templates: `{{name}}` of Postman and `{name}` of a path.
_API_REFERENCE = re.compile(r"\$\{\w+\}|<[^>]*>|\{\{[^{}]*\}\}|\{[^{}]*\}")
# The password of `scheme://user:password@host`. A password may hold `@`.
URL_PASSWORD = re.compile(
    r"://[^\s/?#:@]*:([^\s/\"'<>]*(?:<[^<>\s]*>)?[^\s/\"'<>]*)@"
    r"(?=[^\s/?#@\"']*(?:[/?#\s\"'`<>)\]]|$))")

# `pw` is short, so it counts only where no letter or digit stands before it: a part number such
# as `X70PW` is a code.
_PASSWORD_NOUN = (
    r"pass[ _-]?words?|passwd|pwds?|passcode|pass[ _-]?phrase|(?<=[_.-])pass|(?<![A-Za-z0-9])pw")
_OTHER_NOUN = (
    r"secret(?:[ _-]?access)?(?:[ _-]?key)?|api[ _-]?key|access[ _-]?key|private[ _-]?key|"
    r"subscription[ _-]?key|account[ _-]?key|auth[ _-]?key|token|credentials?|(?<=[?&;])sig")
_NOUN = re.compile(rf"(?i)(?:(?P<password>{_PASSWORD_NOUN})|(?P<other>{_OTHER_NOUN}))")
# What may stand between the noun of a label and its separator. Any other word, as in
# `Password policy` or `token_url`, makes it a label of something else.
_QUALIFIER = r"(?:value|prod|production|uat|test|dev|qa|stage|staging)"
_TAIL = re.compile(
    rf"(?i)(?:[_-]?(?:{_QUALIFIER}|\d{{1,2}}))*(?:[ \t]+{_QUALIFIER})?"
    r"(?:[ \t]*\([^()\n]{0,40}\))?"
    r"(?:[ \t]+(?:for|of|to|on|in)(?:[ \t]+[^\s:=|,;()\"'<>]{1,40}){1,5}?)??"
    r"(?:[ \t]*\([^()\n]{0,40}\))?"
    r"(?P<sep>[ \t]*(?:\*\*|__|[\"'`])?[ \t]*(?:=>|:=|:|=|[ \t][-\u2013\u2014](?=[ \t]))"
    r"(?:\*\*|__)?[ \t]*)")
# A `token` is also a part of a screen or of a permission, as in `First token`. Before a value
# that is only a word, one of these words, or none, makes it a credential.
_TOKEN_KIND = re.compile(r"(?i)(?:api|access|auth|bearer|session|refresh|secret|security|bot)\Z")
_BEFORE_LABEL = re.compile(r"(?:(?<![\w.-])[A-Za-z]{1,20}[ \t]){0,3}\Z")
_USER_PAIR_BEFORE = re.compile(r"(?i)(?:user(?:[ _-]?(?:name|id))?|login|logon|\bid)[ \t]*/[ \t]*\Z")
_VALUE = re.compile(
    r"\"(?P<double>[^\"\n]{1,200})\"|'(?P<single>[^'\n]{1,200})'|`(?P<tick>[^`\n]{1,200})`|"
    r"(?P<bare>(?:\$\{\w+\}|<[^<>\n]{0,80}>|\{\{[^{}\n]{0,80}\}\})\S{0,200}|\S{1,500})")
# What follows a value that is all there is to say: nothing, a delimiter or the next field.
_ENDS = re.compile(
    r"[ \t\r.\"'`*_]*(?:\Z|\n|[,;|/(\[<}\])&]|[A-Za-z][\w ]{0,30}[:=])")

_EMPTY = re.compile(r"[*xX\u2022\u00b7#._?\u2026=+-]*")
# A value that the source already hides, in whole or in part.
_HIDDEN = re.compile(r"\*{5,}|\u2022{5,}")
# Words that stand where a value would, and hold none.
_STOP = frozenset("""
    required optional mandatory string text yes no true false n/a na none null nil empty blank
    tbd todo tba hidden encrypted masked redacted removed secret password passwd pwd token key
    value field type description varchar char number integer int boolean bool date datetime same
    above below see refer ask contact change reset enter provided unknown default username user
    name login email confidential protected generated configured stored hashed auto automatic
    sso saml ldap oauth oauth2 kerberos basic bearer mfa otp apikey credentials the this that
    your a an of is not new old current existing valid invalid and or
""".split())  # noqa: SIM905 - the words read best as text
_TYPE = re.compile(
    r"(?i)(?:n?var)?char2?(?:\(\d+(?:[ ,]\w+)?\))?|(?:string|text|number|decimal)\(\d+(?:,\d+)?\)")
# A word that names a field of credentials, such as `userPassword`, and holds none.
_FIELD_NAME = re.compile(
    r"(?i)[a-z_.]*(?:password|passwd|pwd|secret|token|credential|api_?key)s?[a-z_.]*(?:\(\))?")
_PLACE = re.compile(r"(?i)https?://|\.{0,2}/|~/|[a-z]:\\|\$[.\[]|[a-z_][\w.]*\(")
_NUMERIC = re.compile(
    r"(?i)v?\d+(?:[.,]\d+)*|\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}(?:[T ]?[\d:.+Z-]*)?|\d{1,2}(?::\d\d)+")
_ALGORITHM = re.compile(
    r"(?i)(?:aes|sha|md|rsa|utf|base|oauth|tls|ssl|ipv|hs|rs|es|ps|pbkdf|x|http|saml|ec)[-_]?"
    r"\d+(?:[-_.]?[a-z0-9]{1,6})?")
_CONSTANT = re.compile(r"[A-Z0-9]+(?:_[A-Z0-9]+)+")
_UUID = re.compile(r"(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SYMBOLS = frozenset("!@#$%^&*+=?~")
# The last word of a question, as in `save the password Always?`.
_QUESTION = re.compile(r"[A-Za-z]+\?+")
# A value that documentation writes to stand for a credential.
_EXAMPLE = re.compile(
    r"(?i)passw|p@ss|secret|token|example|sample|test|dummy|your|xxx|change[ _-]?me|123456|"
    r"abc|foo|welcome|qwerty|[<{]")


@dataclass(frozen=True)
class Rules:
    """`labelled`: read labels, login notes and prose. `strict`: take only what is plainly a
    secret."""

    reference: re.Pattern[str]
    labelled: bool
    strict: bool


TEXT = Rules(REFERENCE, labelled=True, strict=False)
API_PROSE = Rules(_API_REFERENCE, labelled=True, strict=True)
API_FIELD = Rules(_API_REFERENCE, labelled=False, strict=True)


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    label: str
    detector: str


def _candidate(value: str, rules: Rules) -> bool:
    """Whether `value` can be a secret at all: not empty, a reference, a type or a name."""
    return not (
        _EMPTY.fullmatch(value)
        or _HIDDEN.search(value)
        or rules.reference.fullmatch(value)
        or value.startswith((MASK, "<left out", "[masked"))
        or value.casefold().strip("()[]{}<>!?") in _STOP
        or _TYPE.fullmatch(value)
        or _FIELD_NAME.fullmatch(value)
        or _PLACE.match(value))


def _random(value: str) -> bool:
    """A long string that no person made up: its letters and digits change kind all the time."""
    core = value.rstrip("=")
    if len(core) < 20 or _UUID.fullmatch(core):
        return False
    if re.fullmatch(r"[0-9a-fA-F]{32,}", core):
        return bool(re.search(r"\d", core) and re.search(r"[a-fA-F]", core))
    if "/" in core and any(re.fullmatch(r"[A-Za-z]{3,}|[a-z]+[A-Z]?[a-z]*\d*", part)
                           for part in core.split("/")):
        return False  # a path
    lower, upper, digit = (re.search(kind, core) for kind in ("[a-z]", "[A-Z]", r"\d"))
    if not digit or not (lower or upper) or re.search(r"[a-z]{9,}", core):
        return False
    chunks = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", core)
    mean = sum(map(len, chunks)) / len(chunks)
    if lower and upper:
        return mean <= 2.4
    return len(core) >= 24 and mean <= 2.0


def _strong(value: str) -> bool:
    """A value that reads like a secret without any label."""
    if (len(value) < 4 or _NUMERIC.fullmatch(value) or _ALGORITHM.fullmatch(value)
            or _QUESTION.fullmatch(value)):
        return False
    letter = any(c.isalpha() for c in value)
    if len(value) >= 6 and letter:
        if _SYMBOLS.intersection(value):
            return True
        if any(c.isdigit() for c in value) and not _CONSTANT.fullmatch(value):
            return True
    return _random(value)


def _plainly(value: str) -> bool:
    """A secret that documentation would not write as an example."""
    if _random(value):
        return True
    mixed = re.search("[a-z]", value) and re.search("[A-Z]", value)
    return (len(value) >= 8 and _strong(value) and not _EXAMPLE.search(value)
            and bool(re.search(r"\d", value)) and bool(mixed or _SYMBOLS.intersection(value)))


def _trimmed(value: str) -> str:
    """`value` without the punctuation of the sentence around it, or the markup that closes it."""
    value = value.partition("</")[0].partition("](")[0]  # the end of the title of a link
    while value:
        last = value[-1]
        pair = {")": "(", "]": "[", "}": "{"}.get(last)
        if last in ".,;:\"'`*" or (pair and value.count(pair) < value.count(last)):
            value = value[:-1]
        else:
            break
    return value


def _label(text: str) -> str:
    return " ".join(text.strip(" \t*_\"'`:=-").split())[:60]


# -- the detectors -------------------------------------------------------------------------------

def _known(text: str, rules: Rules) -> Iterator[Span]:
    for pattern in KNOWN_FORMATS:
        for match in pattern.finditer(text):
            yield Span(match.start(), match.end(), format_name(match.group()), KNOWN_FORMAT)


def _headers(text: str, rules: Rules) -> Iterator[Span]:
    for match in _HEADER_VARIABLE.finditer(text):
        yield Span(match.start(2), match.end(2), _label(match.group(1)), AUTH_HEADER)
    for pattern, group, named in ((HEADER, 2, 1), (COOKIE, 2, 1), (BEARER, 1, 0), (BASIC, 1, 0)):
        for match in pattern.finditer(text):
            value = match.group(group)
            if pattern is BASIC and basic_credential(value) is None:
                continue
            if rules.reference.fullmatch(value) or (
                    value.endswith(("$", "=")) and text[match.end():][:1] in ("{", "<")):
                continue
            label = match.group(named) if named else match.group().split()[0]
            yield Span(match.start(group), match.end(group), _label(label), AUTH_HEADER)


_ORACLE = (
    re.compile(r"(?i)jdbc:oracle:\w+:[^\s/@:]+/([^\s@]+)@"),
    re.compile(r"(?<![\w/.:])[A-Za-z][\w$#]{0,30}/([^\s/@]{3,60})@(?://)?[A-Za-z0-9.-]+:\d{2,5}"),
)


def _urls(text: str, rules: Rules) -> Iterator[Span]:
    if "@" not in text:
        return
    for pattern in (URL_PASSWORD, *_ORACLE):
        for match in pattern.finditer(text):
            value = match.group(1)
            if re.match(r"\d{1,5}[?#]", value) or not _candidate(value, rules):
                continue
            if rules.strict and rules.labelled and _EXAMPLE.search(value):
                continue
            yield Span(match.start(1), match.end(1), "URL user info", URL_CREDENTIAL)


def _value_at(text: str, at: int) -> tuple[int, str, int, bool] | None:
    """(where the value starts, the value, where reading goes on, whether it was quoted)."""
    match = _VALUE.match(text, at)
    if match is None:
        return None
    for group in ("double", "single", "tick"):
        if match.group(group) is not None:
            return match.start(group), match.group(group), match.end(), True
    value = _trimmed(match.group("bare"))
    return match.start("bare"), value, match.start("bare") + len(value), False


def _accepted(value: str, password: bool, sole: bool, dash: bool, rules: Rules) -> bool:
    if not _candidate(value, rules):
        return False
    if rules.strict:
        return _plainly(value)
    if dash:
        return _strong(value)
    if password:
        return sole or _strong(value)
    if value.isdigit() or "/" in value and not _random(value):
        return False
    if _strong(value):
        return True
    plain_word = value.isalpha() and value[:1].isupper() and value[1:].islower()
    return sole and not plain_word and (len(value) >= 8 or any(c.isdigit() for c in value))


def _labelled(text: str, rules: Rules) -> Iterator[Span]:
    for noun in _NOUN.finditer(text):
        tail = _TAIL.match(text, noun.end())
        if tail is None:
            continue
        start = noun.start()
        while start and noun.start() - start < 60 and (
                text[start - 1].isalnum() or text[start - 1] in "_.-"):
            start -= 1
        if _USER_PAIR_BEFORE.search(text, max(0, noun.start() - 20), noun.start()):
            continue  # a login pair, which keeps the user name
        before = _BEFORE_LABEL.search(text, max(0, start - 70), start)
        first = before.start() if before else start
        separator = tail.group("sep")
        read = _value_at(text, tail.end())
        if read is None:
            continue
        at, value, after, quoted = read
        connection = separator == "=" and (
            text[max(0, start - 1):start] in (";", "&", "?")
            or re.search(r"[&;][\w .%-]{0,40}=|;\Z", text[at:at + 600].split("\n")[0].split(" ")[0]))
        if connection and not quoted:
            value = re.split(r"[&;]", value)[0]
            after = at + len(value)
        sole = quoted or bool(connection) or _ENDS.match(text, after) is not None
        dash = separator.strip(" \t*_\"'`") in ("-", "\u2013", "\u2014")
        if noun.group().casefold() == "token" and value.isalpha():
            kind = text[first:noun.start()].strip(" \t*_.-+\"'`([{")
            if kind and not _TOKEN_KIND.search(kind):
                continue  # a word, and no credential
        if _accepted(value, noun.lastgroup == "password", sole, dash, rules):
            yield Span(at, at + len(value), _label(noun.group()),
                       CONNECTION_STRING if connection else LABELLED)


_XML_VALUE = re.compile(
    r"(?i)<(?P<tag>(?:[\w-]+:)?[\w.-]*?"
    r"(?P<noun>(?P<password>password|passwd|pwd|passphrase)|secret|api[_-]?key|token))"
    r"(?:\s[^<>]*)?>(?P<value>[^<\n]{1,500})</(?P=tag)>")
# A call that sets a name to a quoted value, such as `pm.environment.set("password", "...")`.
_SET_CALL = re.compile(
    r"(?i)(?<![A-Za-z])set\w{0,40}\([ \t]*([\"'`])(?P<name>[^\"'`\n]{1,80})\1"
    r"[ \t]*,[ \t]*(?=[\"'`])")
_ARGUMENT_ENDS = re.compile(r"[ \t]*[,)]")  # the value is the whole argument
# An element that pairs a name with a value, such as `<add key="password" value="..."/>`.
_ELEMENT = re.compile(r"<[A-Za-z_][\w.:-]*(?:\s+[\w.:-]+\s*=\s*(?:\"[^\"<]*\"|'[^'<]*'))+\s*/?>")
_ATTRIBUTE = re.compile(r"([\w.:-]+)\s*=\s*(?:\"([^\"<]*)\"|'([^'<]*)')")
# A label that ends its line, with the value on the next one.
_NEXT_LINE = re.compile(
    r"(?im)(?P<label>(?:password|passwd|pwd|passphrase|secret|api[ _-]?key|token))"
    r"[ \t]*:[ \t]*\r?\n[ \t>*-]*(?P<value>\S{4,200})[ \t\r]*$")


def _named_values(text: str) -> Iterator[tuple[str, int, str]]:
    """(the name, where its value starts, the value) as a call or an element pairs them."""
    for match in _SET_CALL.finditer(text):
        read = _value_at(text, match.end())
        if read is not None and read[3] and _ARGUMENT_ENDS.match(text, read[2]):
            yield match.group("name"), read[0], read[1]
    for element in _ELEMENT.finditer(text):
        held = {}
        for attribute in _ATTRIBUTE.finditer(text, element.start(), element.end()):
            group = 2 if attribute.group(2) is not None else 3
            held[attribute.group(1).casefold()] = attribute.start(group), attribute.group(group)
        name = held.get("key") or held.get("name")
        if name and "value" in held:
            yield name[1], *held["value"]


def _marked(text: str, rules: Rules) -> Iterator[Span]:
    """Values that the markup, a call or the line break after a label marks."""
    for name, at, value in _named_values(text):
        named = _LABEL_CELL.fullmatch(name)
        if named and _accepted(value, bool(named.group("password")), True, False, rules):
            yield Span(at, at + len(value),
                       _label(named.group("password") or named.group("other")), LABELLED)
    if "</" in text:
        for match in _XML_VALUE.finditer(text):
            value = match.group("value").strip()
            if _accepted(value, bool(match.group("password")), True, False, rules):
                at = match.start("value") + match.group("value").index(value)
                yield Span(at, at + len(value), _label(match.group("noun")), LABELLED)
    for match in _NEXT_LINE.finditer(text):
        value = _trimmed(match.group("value"))
        if _candidate(value, rules) and (_plainly(value) if rules.strict else _strong(value)):
            yield Span(match.start("value"), match.start("value") + len(value),
                       _label(match.group("label")), LABELLED)


_USER = r"(?:user(?:[ _-]?(?:name|id))?|login|logon|id)"
# `user/password: name / value`
_PAIR = re.compile(
    rf"(?i)(?<![A-Za-z])(?P<label>{_USER}[ \t]*/[ \t]*(?:password|passwd|pwd|pass|pw))"
    r"(?P<link>[ \t]*(?:[:=]|[ \t][-\u2013](?=[ \t])|[ \t]is[ \t])?[ \t]*)"
    r"[^\s/,;|]{1,80}[ \t]*/[ \t]*(?P<value>[^\s,;|]{1,200})")
# `login: name/value`, `log in with name/value`
_CREDENTIALS = re.compile(
    r"(?i)(?<![A-Za-z])(?P<label>credentials?|log[ -]?in|logon|sign[ -]?in)"
    r"(?P<link>(?:[ \t]+(?:with|as|using|is|are|details|info))*"
    r"[ \t]*(?:[:=]|[ \t][-\u2013](?=[ \t]))?[ \t]*)"
    r"(?<![\w/])[A-Za-z0-9_.@\\-]{1,80}[ \t]*/[ \t]*(?P<value>[^\s,;|/]{1,200})(?![\w/])")
_USER_PASS = re.compile(
    rf"(?i)(?<![A-Za-z]){_USER}[ \t]*[:=][ \t]*[^\s,;|]{{1,80}}[ \t]*[,;/|]?[ \t]*(?:and[ \t]+)?"
    r"(?P<label>pass|pw)(?P<link>[ \t]*[:=][ \t]*)(?P<value>\S{1,200})")
_CURL = re.compile(
    r"(?<!\S)(?P<label>-u|--user)(?P<link>[ \t]+[\"']?)[^\s:\"']{1,80}:(?P<value>[^\s\"']{1,200})")
_OPTION = re.compile(
    r"(?<!\S)(?P<label>--(?:password|passwd|pwd|passphrase|token|secret|client-secret|api-key))"
    r"(?P<link>[ \t]+[\"']?)(?P<value>[^\s\"'-][^\s\"']{0,200})")
# `the password is value`, `with password value`
_VERB = r"(?:is|was|has|been|will|be|should|set|changed|reset|updated|to|now|currently|then)(?![\w-])"
_PROSE = re.compile(
    r"(?i)(?<![A-Za-z])(?P<label>password|passwd|pwd|passcode|passphrase)"
    # `for the admin user`, only where a verb or a quoted value follows
    r"(?:[ \t]+(?:for|of)(?:[ \t]+(?:the|this))?(?:[ \t]+[\w@.\\-]{1,40}){1,3}?"
    rf"(?=[ \t]+(?:{_VERB}|[\"'`])))?"
    rf"(?P<verbs>(?:[ \t]+{_VERB})*)"
    r"[ \t]+(?:[\"'`](?P<quoted>[^\"'`\n]{3,100})[\"'`]|(?P<value>\S{3,200}))")
_AS_PASSWORD = re.compile(
    r"(?i)(?<!\S)(?P<value>\S{3,200})[ \t]+as[ \t]+(?:(?:the|a|your)[ \t]+)?"
    r"(?P<label>password|passcode|passphrase)(?![A-Za-z])")


def _logins(text: str, rules: Rules) -> Iterator[Span]:
    lowered = text.casefold()
    for pattern in (_PAIR, _CREDENTIALS, _USER_PASS, _CURL, _OPTION):
        if pattern is _CURL and "curl" not in lowered:
            continue
        for match in pattern.finditer(text):
            value = _trimmed(match.group("value"))
            if not _candidate(value, rules):
                continue
            if rules.strict:
                if not _plainly(value):
                    continue
            elif pattern is _CREDENTIALS and not (
                    _strong(value) or re.search(r"[:=]|[-\u2013]", match.group("link"))):
                continue
            at = match.start("value")
            yield Span(at, at + len(value), _label(match.group("label")), LOGIN_NOTE)
    if "pass" not in lowered and "pwd" not in lowered:
        return
    for match in _PROSE.finditer(text):
        quoted = match.group("quoted")
        group = "quoted" if quoted is not None else "value"
        value = quoted if quoted is not None else _trimmed(match.group("value"))
        if not _candidate(value, rules):
            continue
        if rules.strict:
            sure = _plainly(value)
        elif match.group("verbs"):
            sure = quoted is not None or _strong(value)
        else:
            sure = _strong(value) and bool(
                _SYMBOLS.intersection(value) or _random(value)
                or (len(value) >= 8 and re.search("[a-z]", value) and re.search("[A-Z]", value)
                    and re.search(r"\d", value)))
        if sure:
            at = match.start(group)
            yield Span(at, at + len(value), _label(match.group("label")), LOGIN_NOTE)
    for match in _AS_PASSWORD.finditer(text):
        value = match.group("value").strip("\"'`")
        if _candidate(value, rules) and (_plainly(value) if rules.strict else _strong(value)):
            at = match.start("value") + match.group("value").index(value)
            yield Span(at, at + len(value), _label(match.group("label")), LOGIN_NOTE)


_SECRET_WORD = re.compile(
    r"(?i)pass ?word|passwd|pwd|passphrase|secret|token|api[ _-]?key|access[ _-]?key|"
    r"private[ _-]?key|credential|authorization|bearer|(?<![a-z])auth(?![a-z])|"
    r"signature|(?<![a-z])(?:sig(?==)|sas(?![a-z]))")
# A UUID is also how an identifier looks, so only the plainest words make it a secret.
_UUID_WORD = re.compile(r"(?i)pass ?word|passwd|pwd|passphrase|secret|api[ _-]?key")
# What stands right before a string that is an identifier or a digest.
_IDENTIFIER = re.compile(
    r"(?:(?<![A-Za-z])(?i:id|identifier|uuid|guid|hash|checksum|digest|sha-?\d*|commit)|"
    r"_(?i:id)|Id)[\"']?[ \t]*(?:[:=]|is[ \t])?[ \t]*[\"']?\Z")
_LONG = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{20,}={0,2}(?![A-Za-z0-9+/_-])")


def _near(text: str, rules: Rules, context: str) -> Iterator[Span]:
    for match in _LONG.finditer(text):
        value, at = match.group(), match.start()
        # `name=value`: the long run may start with the end of a name.
        words = _UUID_WORD if _UUID.fullmatch(value) else _SECRET_WORD
        if not (_random(value) or _UUID.fullmatch(value)):
            continue
        before = text[max(0, at - 80):at].rpartition("\n")[2]
        if _IDENTIFIER.search(before):
            continue
        found = (list(words.finditer(before))[-1:]
                 or list(words.finditer(text[match.end():match.end() + 40].partition("\n")[0]))[:1]
                 or list(words.finditer(context))[-1:])
        if found:
            yield Span(at, match.end(), found[0].group(), NEAR_WORD)


# No detector finds anything in a text that holds none of these. Most texts hold none.
_HINT = re.compile(
    r"(?i)pass|pwd|pw|secret|token|key|credential|log|sign|auth|bearer|basic|cookie|sig|sas|@|"
    r"eyJ|akia|aiza|gh[pousr]_|github_pat|glpat|xox|sk_|rk_|curl")


def _merged(spans: Iterable[Span]) -> list[Span]:
    """The spans in text order. Of two that overlap, the one found first stays."""
    kept: list[Span] = []
    for span in spans:
        if span.end > span.start and all(
                span.end <= other.start or span.start >= other.end for other in kept):
            kept.append(span)
    return sorted(kept, key=lambda s: s.start)


def find(text: str, rules: Rules = TEXT, context: str = "") -> list[Span]:
    """The secret values of `text`. `context` holds words outside it that name what it is, such
    as the key beside a value."""
    if len(text) < 4 or not (_HINT.search(text) or context):
        return []
    detectors: list[Callable[[str, Rules], Iterator[Span]]] = [_known, _headers, _urls]
    if rules.labelled:
        detectors += [_logins, _labelled, _marked]
    return _merged([*(s for detector in detectors for s in detector(text, rules)),
                    *_near(text, rules, context)])


def apply(text: str, spans: Sequence[Span]) -> str:
    """`text` with `MASK` in place of each span."""
    pieces, done = [], 0
    for span in _merged(spans):
        pieces += [text[done:span.start], MASK]
        done = span.end
    return "".join([*pieces, text[done:]])


def join(first: Sequence[Span], then: Sequence[Span]) -> list[Span]:
    """Both lists of spans. A span of `then` that overlaps one of `first` gives way."""
    return _merged([*first, *then])


class Copies:
    """The values already found, so that they are also masked where nothing marks them.

    Only a value that reads like a token is looked for: a password that is a plain word would
    take that word out of every sentence. `every` looks for all of them, for a short quote of the
    source that may be nothing but the value.
    """

    def __init__(self, rules: Rules = TEXT):
        self.rules = rules
        self.values: dict[str, str] = {}
        self._patterns: dict[bool, re.Pattern[str] | None] = {}

    def _token(self, value: str) -> bool:
        if self.rules.strict:
            return _random(value) or (
                len(value) >= 8 and _strong(value) and not _EXAMPLE.search(value))
        return (len(value) >= 8 and _strong(value)) or (
            len(value) >= 6 and bool(_SYMBOLS.intersection(value))
            and any(c.isalpha() for c in value) and any(c.isdigit() for c in value))

    def learn(self, value: str, label: str) -> None:
        if len(value) >= 4 and value not in self.values and _candidate(value, self.rules):
            self.values[value] = label
            self._patterns.clear()

    def learn_spans(self, text: str, spans: Iterable[Span]) -> None:
        for span in spans:
            self.learn(text[span.start:span.end], span.label)

    def _pattern(self, every: bool) -> re.Pattern[str] | None:
        if every not in self._patterns:
            wanted = sorted((v for v in self.values if every or self._token(v)),
                            key=lambda v: (-len(v), v))
            # A copy stands alone: `value-suffix` is another value.
            alternatives = (
                (r"(?<![A-Za-z0-9_-])" if v[0].isalnum() else "") + re.escape(v)
                + (r"(?![A-Za-z0-9_-])" if v[-1].isalnum() else "") for v in wanted)
            self._patterns[every] = re.compile("|".join(alternatives)) if wanted else None
        return self._patterns[every]

    def find(self, text: str, every: bool = False) -> list[Span]:
        pattern = self._pattern(every)
        if pattern is None:
            return []
        return [Span(m.start(), m.end(), self.values[m.group()], COPY)
                for m in pattern.finditer(text)]


# -- tables --------------------------------------------------------------------------------------

# A cell or a name that is nothing but the label of a secret.
_LABEL_CELL = re.compile(
    r"(?i)[ \t]*(?P<label>(?:[A-Za-z][\w.]{0,20}[ _-]){0,3}?[\w.-]{0,30}?"
    rf"(?:(?P<password>{_PASSWORD_NOUN})|(?P<other>{_OTHER_NOUN}))"
    rf"(?:[ _-]?{_QUALIFIER})?(?:[ \t]*\([^()\n]{{0,40}}\))?)[ \t]*[:#]?[ \t]*")
_PAIR_CELL = re.compile(
    rf"(?i)[ \t]*(?P<label>{_USER}[ \t]*/[ \t]*(?:password|passwd|pwd|pass|pw))[ \t]*:?[ \t]*")
# A cell that names a field, as a mapping sheet writes it.
_IDENTIFIER_CELL = re.compile(r"[A-Za-z]*[a-z][A-Z][A-Za-z]*|[A-Za-z]+(?:_[A-Za-z]+)+")


def _cell(text: str) -> tuple[int, str] | None:
    """(where it starts, the value) when a cell holds one token."""
    value = text.strip().strip("\"'`")
    if not value or any(c.isspace() for c in value):
        return None
    return text.index(value), value


def _words(cell: str, label: str) -> bool:
    """Whether a cell holds only words, with a first letter in the case of that of `label`."""
    held, like = cell.strip(" \t\"'`*_:"), label.strip(" \t\"'`*_:")
    return (held[:1].isalpha() and held[:1].isupper() == like[:1].isupper()
            and all(c.isalpha() or c in " /&()._-" for c in held))


def _no_title(cell: str, rules: Rules) -> bool:
    """Whether a cell is clearly a value and no column title: a reference, a random string, or
    one token that reads like a secret and has a digit and a symbol."""
    if rules.reference.fullmatch(cell.strip(" \t\"'`")):
        return True
    held = _cell(cell)
    if held is None:
        return False
    value = held[1]
    return _random(value) or (
        _strong(value) and bool(_SYMBOLS.intersection(value)) and any(c.isdigit() for c in value))


def _shape(rows: Sequence[Sequence[str]], rules: Rules) -> tuple[bool, bool]:
    """(whether the first row is a label and its value, whether it names columns) of a table of two
    columns that a secret label starts. Both are false when nothing tells, and for other tables:
    then both readings hold."""
    if not rows or len(rows[0]) != 2 or not _LABEL_CELL.fullmatch(rows[0][0]):
        return False, False
    label, beside = rows[0]
    if _no_title(beside, rules):
        return True, False
    if beside.strip() and not _words(beside, label):
        return False, False  # a title or a plain value
    keys = all(_words(row[0], label) for row in rows[1:] if row and row[0].strip())
    return False, not keys


def names_secrets(cell: str) -> bool:
    """Whether a cell is nothing but the label of a secret. A table without such a cell has no
    secret that its shape marks (`grid`)."""
    return bool(_LABEL_CELL.fullmatch(cell) or _PAIR_CELL.fullmatch(cell))


def screen_token(cell: str) -> bool:
    """Whether a label cell is a `token` that its name alone makes no credential, such as
    `First token`: only its value can."""
    named = re.fullmatch(r"(?i)(.*?)[ _.-]?tokens?[ \t]*[:#]?", cell.strip())
    kind = named.group(1).strip(" \t*_.-+\"'`([{") if named else ""
    return bool(kind) and not _TOKEN_KIND.search(kind)


def grid(rows: Sequence[Sequence[str]], rules: Rules = TEXT) -> dict[tuple[int, int], list[Span]]:
    """The secret values that the shape of a table marks: under a column that a secret labels,
    and beside a cell that is such a label. {(row, column): spans}. The text of each cell has
    rules of its own: `find`."""
    found: dict[tuple[int, int], list[Span]] = {}

    def mark(row: int, column: int, at: int, value: str, label: str) -> None:
        found.setdefault((row, column), [Span(at, at + len(value), _label(label), LABELLED)])

    header = list(rows[0]) if rows else []
    pairs, columns = _shape(rows, rules)
    for column, title in enumerate(header):
        named, pair = _LABEL_CELL.fullmatch(title), _PAIR_CELL.fullmatch(title)
        for number, row in enumerate(rows[1:], 1):
            held = _cell(row[column]) if column < len(row) else None
            if held is None:
                continue
            at, value = held
            if pair and "/" in value:
                user, _, password = value.partition("/")
                if _candidate(password, rules):
                    mark(number, column, at + len(user) + 1, password, pair.group("label"))
            elif named and _candidate(value, rules):
                label = named.group("label")
                if label.casefold() in ("token", "tokens"):
                    sure = _random(value)  # a template also has tokens
                elif rules.strict:
                    sure = _plainly(value)
                else:
                    sure = bool(named.group("password")) or _strong(value)
                if pairs and column == 0:  # the cells below are keys, unless one reads as a secret
                    sure = sure and _strong(value)
                if sure:
                    mark(number, column, at, value, named.group("password") or named.group("other"))
    for number, row in enumerate(rows):
        if number == 0 and (len(row) > 2 or columns):
            continue  # a column row names columns
        for column in range(len(row) - 1):
            named = _LABEL_CELL.fullmatch(row[column])
            held = _cell(row[column + 1])
            if named is None or held is None:
                continue
            at, value = held
            if not _candidate(value, rules) or _IDENTIFIER_CELL.fullmatch(value):
                continue
            if rules.strict:
                sure = _plainly(value)
            else:
                sure = _strong(value) or (len(row) == 2 and bool(named.group("password")))
            if sure:
                mark(number, column + 1, at, value, named.group("password") or named.group("other"))
    return found
