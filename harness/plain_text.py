"""Text as a person would see it: nothing in it that is drawn as nothing.

An invisible character can carry words that a model reads and a reviewer
cannot see. The rule matches `harness.packets`, which refuses such text;
memory drops the characters instead, because it stores what a document or a
commit already says and one odd character should not cost the entry.

The letters stay, but what such a character did to them is lost. Without the
selector that follows it, the variant form of a Japanese character (U+845B in
some names) becomes the usual form, and so does that of a Mongolian letter.
Marks for the direction of writing and for a possible line break go as well.

Three flag emoji, those of England, Scotland and Wales, are a black flag with
the region spelled after it in such characters. They become the plain black
flag, since the same characters could spell anything.
"""

from __future__ import annotations

import re
import unicodedata

# Emoji and some scripts need these: after a visible character, at most one
# variation selector, then at most one joiner.
_JOINED = re.compile("(?<=[^\\s\ufe0e\ufe0f\u200c\u200d])([\ufe0e\ufe0f]?[\u200c\u200d]?)[\ufe0e\ufe0f\u200c\u200d]*")
_LEADING = re.compile("(^|\\s)[\ufe0e\ufe0f\u200c\u200d]+")
# Arabic, Syriac and Kaithi signs that are drawn with the digits or letters after
# them, although Unicode puts them in the category of the invisible characters.
DRAWN_FORMATS = frozenset(
    "\u0600\u0601\u0602\u0603\u0604\u0605\u06dd\u070f\u0890\u0891\u08e2\U000110bd\U000110cd"
)
_KEPT = DRAWN_FORMATS | frozenset("\ufe0e\ufe0f\u200c\u200d")
# Drawn as nothing, whatever category Unicode gives them.
_BLANKS = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\ufe00-\ufe0d\ufff0-\ufff8\U000e0000-\U000e0fff]"
)
# An empty braille cell and two Hangul fillers, drawn as a gap the way a space is.
_EMPTY_CELLS = frozenset("\u2800\u3164\uffa0")
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f]")
# Without any of these, text that Python calls printable stays as it is, and so do the blanks in it.
_ALTERED = re.compile(f"{_CONTROLS.pattern}|{_BLANKS.pattern}|[\x85\u2028\u2029{''.join(_EMPTY_CELLS | _KEPT)}]")


def _replacement(ch: str) -> str:
    category = unicodedata.category(ch)
    if category in ("Cc", "Zl", "Zp") or ch in _EMPTY_CELLS:
        return ch if ch in "\n\t" else " "
    if category in ("Cf", "Cs") and ch not in _KEPT or _BLANKS.fullmatch(ch):
        return ""
    return ch


def visible(text: str) -> str:
    """`text` without invisible characters; line feeds and tabs are kept."""
    if text.isascii():
        return _CONTROLS.sub(" ", text)
    if "".join(text.split()).isprintable() and not _ALTERED.search(text):
        return text
    text = "".join(ch if " " <= ch <= "~" else _replacement(ch) for ch in text)
    return _LEADING.sub(r"\1", _JOINED.sub(r"\1", text))
