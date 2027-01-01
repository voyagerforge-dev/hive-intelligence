"""What counts as bloat in a document record.

Code removes four sorts of line, which start from the default rules of hive-prep
(`hiveprep/stripper_rules/default.yaml`) and take a notice only where it stands alone. It also
removes the entries of a table of contents that a Word file styles as such, and a picture that
repeats. The rest of the grey zone is only nominated here: a judge decides it (`judge`). Nothing
here reads or writes a file.
"""
from __future__ import annotations

import re

from hive.ingest.document.text import collapse

# The rules that code applies by itself.
PAGE_NUMBER, COPYRIGHT, RIGHTS = "page-number", "copyright", "all-rights-reserved"
DOT_LEADER, CONTENTS_ENTRY, REPEATED_PICTURE = "dot-leader", "contents-entry", "repeated-picture"
ATTACHMENT_PREVIEW, VIDEO_CONTROLS, GLYPH_ARTIFACT = (
    "attachment-preview", "video-controls", "glyph-artifact")
# The grey zone: template text, legal notices, sign-off blocks and empty placeholder sections.
TEMPLATE, LEGAL, SIGN_OFF, EMPTY_SECTION = (
    "template-text", "legal-notice", "sign-off", "empty-section")

_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_CARD_TS = rf"\d{{1,2}}\s+{_MONTH}\s+(?:19|20)\d{{2}},\s*\d{{1,2}}:\d{{2}}(?:\s*[ap]m)?"
_ATTACH_EXT = (
    r"(?:pptx?|pdf|docx?|xlsx?|xlsb|csv|png|jpe?g|gif|webp|svg|mp4|mov|webm|mkv|avi|"
    r"zip|vsdx?|txt|json|xml|ya?ml|msg|drawio)"
)
_ATTACHMENT_CARD_RE = re.compile(
    rf"^\s*(?:"
    rf"(?:\.{{3}}|…)\s*{_CARD_TS}(?:\s+[^\s/\\]{{0,80}}\.{_ATTACH_EXT})?"
    rf"|(?:[^\n]{{1,120}}(?:\.{{3}}|…)\s*)?{_CARD_TS}\s+[^\s/\\]{{0,80}}\.{_ATTACH_EXT}"
    rf"|[^\n]{{1,120}}\.{_ATTACH_EXT}\s+{_CARD_TS}"
    rf")\s*$",
    re.IGNORECASE,
)

_TIMECODE = r"(?:\d{1,2}:)?\d{1,2}:\d{2}"
_PLAYBACK_SPEED = r"(?:0\.(?:25|5|50|75)|1(?:\.(?:0|00|25|5|50|75))?|2(?:\.(?:0|00))?)x"
_PLAYER_CTRL = (
    r"(?:Play|Pause|Mute|Unmute|Volume|Captions|Subtitles|CC|HD|SD|Settings|"
    r"Fullscreen|Exit\s+fullscreen|Picture[- ]in[- ]Picture|PiP|Download|More\s+options|"
    r"Playback\s+speed)"
)
_TIMECODES = rf"{_TIMECODE}\s*/\s*{_TIMECODE}"
_BAR_TOKEN = rf"(?:{_PLAYBACK_SPEED}|{_PLAYER_CTRL})"
_VIDEO_BAR_RE = re.compile(
    rf"^\s*(?:"
    rf"(?:{_PLAYER_CTRL}\s+)+{_TIMECODES}(?:\s+{_BAR_TOKEN})*"
    rf"|{_TIMECODES}(?:\s+{_BAR_TOKEN})+"
    rf"|(?:Playback\s+speed\s*:?\s*)?{_PLAYBACK_SPEED}(?:[\s/|·,]+{_PLAYBACK_SPEED}){{2,}}"
    rf"|Playback\s+speed\s*:?\s*{_PLAYBACK_SPEED}"
    rf")\s*$",
    re.IGNORECASE,
)

# Ported from hive-prep plus deterministic browser-PDF export chrome rules. Each matches a whole line.
_LINES = (
    (PAGE_NUMBER, re.compile(r"^\s*Page \d+ of \d+\s*$"), "a line 'Page N of M'"),
    (COPYRIGHT, re.compile(r"^\s*((©|Copyright\b).*\d{4}|\(c\)\s*(19|20)\d{2}).*$", re.IGNORECASE),
     "a standalone copyright notice with a year"),
    (RIGHTS, re.compile(r"^.*All Rights Reserved.*$", re.IGNORECASE),
     "a standalone 'All Rights Reserved' notice"),
    (DOT_LEADER, re.compile(r"^\.{3,}\d+$"), "a dot leader of a table of contents"),
    (ATTACHMENT_PREVIEW, _ATTACHMENT_CARD_RE, "an exported attachment preview card timestamp"),
    (VIDEO_CONTROLS, _VIDEO_BAR_RE, "an HTML5 video player control bar"),
    (GLYPH_ARTIFACT, re.compile(r"^\s*(?:/g0\s*)+$"), "a standalone browser-PDF glyph artifact"),
)
# A notice stands alone when its line holds, beside these marks, only an owner name, years and
# punctuation.
_PDF_ONLY = frozenset({ATTACHMENT_PREVIEW, VIDEO_CONTROLS, GLYPH_ARTIFACT})
_NOTICES = frozenset({COPYRIGHT, RIGHTS})
_MARKS = re.compile(r"\bcopyright\b|\(c\)|\ball rights reserved\b", re.IGNORECASE)
_WORD = re.compile(r"[^\W\d_][\w'’]*")
# The words of an owner name that need no capital.
_OWNER_WORDS = frozenset(
    {"and", "by", "of", "the", "its", "affiliates", "subsidiaries", "inc", "ltd", "llc", "plc"})
REASONS = {rule: reason for rule, _, reason in _LINES}
REASONS[CONTENTS_ENTRY] = "an entry or the title of the table of contents, as the source styles it"

# Elements that no rule and no judge takes: they are not passages of the body.
_KEPT_KINDS = frozenset({"section", "table", "column row", "table row", "figure", "code",
                         "comment", "speaker note", "formula", "masked value", "tracked change"})
_PASSAGE = re.compile(r"#p\d+$")
# Only these can lose single lines: their text in the record is their own lines.
SPLITTABLE = frozenset({"text", "paragraph"})

# A name with an underscore, such as a topic or a queue name.
IDENTIFIER = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]+(?:_+\{?:?[A-Za-z0-9]+\}?)+")

_LEGAL = re.compile(
    r"\b(confidential(ity)?|proprietary|copyright|trade ?marks?|all rights|disclaimer|"
    r"terms (and|&) conditions|pursuant to|intellectual property|non-disclosure|liabilit\w*|"
    r"warrant(y|ies)|without (the |our )?(prior )?(written )?(consent|permission)|"
    r"may not be (copied|reproduced|disclosed|distributed))\b|©|\(c\) ?(19|20)\d{2}",
    re.IGNORECASE)
# A bare "acknowledgment" is not one of these words: in a design it is mostly that of a message.
_SIGN_OFF = re.compile(
    r"\b(sign[- ]?off|signatures?|signed( by)?|signatory|approvers?|approved by|reviewed by|"
    r"prepared by|authori[sz]ed by|proof of acceptance|"
    r"acknowledge?ment(?=\s*(:|(and|&|of) acceptance\b)))", re.IGNORECASE)
_TEMPLATE = re.compile(
    r"^\s*(<[^<>]{3,}>|\[(?!masked\])[^\[\]]{3,}\])\s*$|"
    r"\bclick (or tap )?here to (enter|add|type)\b|"
    r"\b(insert|enter|add|type|describe|provide|list)\b[^.]{0,60}\bhere\b|"
    r"\bto be (completed|filled( in)?|populated) by\b|\blorem ipsum\b|"
    r"\b(delete|remove) (this|these) (section|text|note|instructions?)\b", re.IGNORECASE)
# What stands where content is missing.
_PLACEHOLDER = re.compile(
    r"[\s\-*•.]*(n\s*/?\s*a|none|nil|tbd|tbc|tba|not applicable|(currently )?not (yet )?"
    r"(provided|defined|available)|to be (determined|confirmed|completed|defined|decided|added)|"
    r"x{2,}|-+|\.{2,})?[\s.\-]*", re.IGNORECASE)

_DELETION = re.compile(r"\{--.*?--\}", re.DOTALL)


def accepted(text: str) -> str:
    """Record text as it reads with every tracked change accepted."""
    return _DELETION.sub("", text).replace("{++", "").replace("++}", "")


def changed(text: str) -> bool:
    """Whether record text holds a tracked change. Such a passage is never touched: its
    removal would take the change out of the record."""
    return "{++" in text or "{--" in text


def identifiers(text: str) -> set[str]:
    return set(IDENTIFIER.findall(collapse(accepted(text))))


def is_passage(entry: dict) -> bool:
    """A paragraph of the body: text, a list item or a note."""
    return bool(_PASSAGE.search(str(entry["id"]))) and entry["kind"] not in _KEPT_KINDS


def _standalone(line: str) -> bool:
    return all(word[0].isupper() or word in _OWNER_WORDS
               for word in _WORD.findall(_MARKS.sub(" ", line)))


def line_rule(line: str, fmt: str) -> str | None:
    """The rule by which code takes a line of a record of the format `fmt`, or None."""
    rule = next((rule for rule, pattern, _ in _LINES
                 if (fmt == "pdf" or rule not in _PDF_ONLY) and pattern.match(line)), None)
    return None if rule in _NOTICES and not _standalone(line) else rule


def placeholder(text: str) -> bool:
    """Text that holds nothing: empty, or only a word such as `N/A` or `TBD`."""
    return all(_PLACEHOLDER.fullmatch(line) for line in text.split("\n"))


def signal(passage: str) -> str | None:
    """The sort of grey-zone content that a passage reads like, or None."""
    text = collapse(passage)
    if _SIGN_OFF.search(text):
        return SIGN_OFF
    if _LEGAL.search(text):
        return LEGAL
    if _TEMPLATE.search(text):
        return TEMPLATE
    return None
