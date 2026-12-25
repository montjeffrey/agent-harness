"""Which files a shell command names as its output.

Used by the claim guard, which has to know what a command would write before
it runs. Only what the command line says can be known: a program that decides
for itself where to write is out of reach, and so is a script it runs.

The line is followed the way the shell would run it, without running any of
it: assignments, `cd`, subshells, substitutions, heredocs, functions, loops
over a written list and a script that the line itself writes. What it changes
is sorted by how much the line says about it (see `Writes`), because a caller
can only be sure about a name it can read.
"""

from __future__ import annotations

import glob
import os
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from itertools import islice
from pathlib import Path
from typing import NamedTuple

from harness.found_files import Found, either, left_out

# A hook must not hold up the command: what lies beyond these is not read.
_MAX_STEPS = 40_000  # words, targets and file names looked at, loops included
_MAX_TEXT = 200_000  # characters in a command, or in the value of one name
_MAX_DEPTH = 8
_MAX_MATCHES = 2000
_MAX_BRACES = 200
_MAX_PATCH = 1_000_000
_MAX_PATH = 4096


class _Enough(Exception):
    """One of the limits is reached; what was found up to here counts."""


class Dropped(NamedTuple):
    """What a Git command drops or puts away although it is not committed."""

    cwd: Path
    paths: tuple[str, ...]  # as Git is given them; none for the whole checkout
    lost: frozenset[str]  # which of it: see `work.uncommitted`


@dataclass
class Writes:
    """What a command changes, by how much its text says about it."""

    paths: set[Path] = field(default_factory=set)  # named in full
    within: set[Path] = field(default_factory=set)  # folders that get a file with a name worked out as it runs
    found: set[Found] = field(default_factory=set)  # picked by a pattern, or out of a list
    dropped: set[Dropped] = field(default_factory=set)
    # What the line itself puts into a file, because it may run that or take names from it later on.
    texts: dict[Path, str] = field(default_factory=dict, compare=False, repr=False)


# A word is plain text in which these characters stand for what is not.
UNKNOWN = "\ue000"  # a part that only the running command knows
LISTED = "\ue001"  # such a part that is a name out of another command's output
_LISTS = range(0xE100, 0xE500)  # the same for a list of which more is known, see `_Shared.lists`
_GIVEN = chr(_LISTS[0])  # the file that `find` hands to the command it runs
_GAP = "\ue002"  # where an expansion ends one word and starts the next
_LIVE = dict(zip("{},*?[~", "\ue010\ue011\ue012\ue013\ue014\ue015\ue016"))  # not quoted, so the shell acts on them
_AS_TEXT = str.maketrans({live: ch for ch, live in _LIVE.items()})
_AS_PATTERN = str.maketrans({"*": "[*]", "?": "[?]", "[": "[[]"} | {live: ch for ch, live in _LIVE.items()})
_WAKE = str.maketrans({ch: _LIVE[ch] for ch in "*?["})
# Those that a command may not bring along, and half a character, of which the shell gets a replacement.
_RESERVED = dict.fromkeys([0, *range(0xE000, _LISTS.stop)]) | dict.fromkeys(range(0xD800, 0xE000), "\ufffd")
_HOLE = re.compile(f"[{UNKNOWN}{LISTED}{chr(_LISTS[0])}-{chr(_LISTS[-1])}]")
OF_LIST = re.compile(f"[{LISTED}{chr(_LISTS[0])}-{chr(_LISTS[-1])}]")
_WILD = re.compile("[" + "".join(_LIVE[ch] for ch in "*?[") + "]")
_DEEP = _LIVE["*"] * 2  # stands for folders where the shell says so; also the name under which that is kept
_CHOICE = re.compile("{0}(?=[^{0}{1}{2}]*{1})([^{0}{2}]*){2}".format(*(_LIVE[ch] for ch in "{,}")))

_NAME = re.compile(r"[A-Za-z_]\w*")
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)(\+?)=(.*)", re.S)
_PARAMETER = re.compile(r"([A-Za-z_]\w*|[0-9@*])(?:\[([@*]|[0-9]{1,6})\])?(.*)", re.S)
_FUNCTION_NAME = r"[^\s;|&()<>{}'\"$`\\=*?\[#~]+"
_FUNCTION = re.compile(rf"(?:function[ \t]+({_FUNCTION_NAME})[ \t]*(?:\([ \t]*\))?|({_FUNCTION_NAME})[ \t]*\([ \t]*\))\s*(?=[{{(])")
_ESCAPED = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.S)
_REDIRECT = re.compile(r"[\d*]?(&>>|&>|<<<|<<-|<<|<>|<&|>>|>\||>&|[<>])")
_BLANK = re.compile(r"[ \t]*")
_SEPARATOR = re.compile(r";;&|;;|;&|&&|\|\||\|&|[;|&]")
_PS_NAME = re.compile(r"(?:(env|global|local|private|script|using):)?(\w+)", re.I)
_PS_MEMBER = re.compile(r"(?:\.[A-Za-z_]\w*)+")
_PS_ASSIGNMENT = re.compile(r"\$(?:\w+:)?(\w+)\s*=(?!=)\s*")
_PS_METHOD = re.compile(r"\[(?:system\.)?io\.file\]::(write|append|create|delete|copy|move)", re.I)
_PS_METHODS = {"write": "set-content", "append": "add-content", "create": "set-content", "delete": "remove-item",
               "copy": "copy-item", "move": "move-item"}
_PARENS = re.compile(r"[()]")
# PowerShell ends a word at a comma and at a brace, Bash gives those a meaning inside one.
_BREAKS = {False: " \t\r\n;|&()<>", True: " \t\r\n;|&()<>,{}"}
_PLAIN = re.compile(r"[^\s;|&()<>'\"$`\\{},*?\[~]+")
_KEYWORDS = frozenset({"if", "then", "elif", "else", "fi", "do", "done", "while", "until", "esac", "{", "}", "!", "time"})
_ENDS = {"{": "}", "if": "fi", "case": "esac", "for": "done", "select": "done", "while": "done", "until": "done"}
_EACH = Found(Path(_GIVEN))


@dataclass
class _Block:
    """A loop, a choice or a group in braces, from its first word to its last."""

    end: str  # the word that ends it
    cwd: Path | None  # where it starts, from which a redirect behind it is seen
    began: Path | None  # see `_Line.began`
    behind: bool  # whether it stands behind a pipe, and so runs in a shell of its own
    base: Path | None  # where each branch of a choice starts
    left: list[Path | None] = field(default_factory=list)  # where the branches before this one went
    certain: bool = False  # whether one of the branches runs in any case
    at: int = 0  # where the text of a loop starts, which goes on with these values of its names
    resume: int = 0  # `_Line.resume` at that place
    names: str = ""
    values: list[str] = field(default_factory=list)


@dataclass
class _Shared:
    """What a command line and the shells inside it have in common."""

    left: int = _MAX_STEPS
    # The files behind each character that stands for a list.
    lists: dict[str, tuple[Found, ...]] = field(default_factory=lambda: {_GIVEN: (_EACH,)})


def _text(word: str) -> str:
    return word.translate(_AS_TEXT)


def _choices(word: str) -> list[str]:
    """The words that `{a,b}` in this one stands for."""
    done, waiting = [], [word]
    while waiting:
        one = waiting.pop()
        match = _CHOICE.search(one)
        if match is None:
            done.append(one)
        elif len(done) + len(waiting) > _MAX_BRACES:
            return [_text(word[: match.start()]) + UNKNOWN]
        else:
            waiting += [one[: match.start()] + part + one[match.end():] for part in match[1].split(_LIVE[","])]
    return done[::-1]


def _native(text: str, windows: bool) -> str:
    """A path as this system writes it: Git Bash on Windows calls `C:/x` `/c/x`."""
    drive = re.match(r"/([A-Za-z])(/|$)", text) if windows else None
    return f"{drive[1]}:/{text[drive.end():]}" if drive else text


class _Line:
    """One command line, followed from left to right."""

    def __init__(self, out: Writes, text: str, cwd: Path | None, names: dict[str, str], powershell: bool,
                 depth: int = 0, at: int = 0, shared: _Shared | None = None) -> None:
        if depth > _MAX_DEPTH:
            raise _Enough
        self.out, self.text, self.cwd, self.names = out, text, cwd, names
        self.powershell, self.depth, self.at = powershell, depth, at
        self.shared = shared or _Shared()
        self.escape, self.breaks = "`" if powershell else "\\", _BREAKS[powershell]
        self.words: list[str] = []
        self.body: str | None = None  # what the command is given to read, as a heredoc
        self.stdin: str | None = None  # ... or as a file
        self.input: str | None = None  # ... or from the command before the pipe
        self.behind = False  # whether there is such a command
        self.output = LISTED  # what the last command printed
        self.into: list[tuple[Path, bool]] = []  # the files that get what this one prints, and whether at their end
        self.resume = 0  # where the text goes on after the heredocs of this line
        self.assigned = ""  # the PowerShell variable that gets the result
        self.open: list[_Block] = []
        self.closed: _Block | None = None  # the one that ended just before this place
        self.turns: tuple[str, list[str]] | None = None  # the values of a loop that has not come to its `do`
        self.pattern = False  # whether a pattern of a `case` comes next
        self.back: list[Path | None] = []
        self.began = cwd  # where the list of commands started that a `&` puts into a shell of its own
        self.goes_on = False  # whether that list goes on after a line break
        self.at_exit: list[str] = []
        self.local: dict[str, str | None] = {}  # names that a function has for itself, with their values outside
        self.blocks: list[str] = []  # what comes out behind a PowerShell block: what went in

    def _shell(self, text: str, cwd: Path | None, at: int = 0) -> _Line:
        """A shell inside this one: what it sets is gone when it ends."""
        self._spend(1)
        return _Line(self.out, text, cwd, dict(self.names), self.powershell, self.depth + 1, at, self.shared)

    def _spend(self, steps: int) -> None:
        self.shared.left -= steps
        if self.shared.left < 0:
            raise _Enough

    def _list(self, found: Iterable[Found]) -> str:
        """The character that stands for a list of these files."""
        lists = self.shared.lists
        if len(lists) >= len(_LISTS):
            return LISTED
        lists[mark := chr(_LISTS[len(lists)])] = tuple(found)
        return mark

    def _one_of(self, word: str) -> str:
        """The turns of a loop take names that are there, also when nothing is known of the list."""
        return self._list([Found(self.cwd)]) if word == LISTED and self.cwd is not None else word

    def _set(self, name: str, value: str) -> None:
        self.names[name] = value if len(value) <= _MAX_TEXT else UNKNOWN

    # -- words

    def _word(self) -> list[str]:
        """The word that starts here, or the words it stands for."""
        text, word = self.text, ""
        while self.at < len(text):
            if run := _PLAIN.match(text, self.at):
                word += run[0]
                self.at = run.end()
                continue
            ch = text[self.at]
            if ch in self.breaks:
                break
            if ch == self.escape:
                word += text[self.at + 1:self.at + 2].replace("\n", "")
                self.at += 2
            elif ch in "'\"":
                word += self._quoted(ch)
            elif ch == "$" and not self.powershell and (match := _ESCAPED.match(text, self.at)):
                word += match[1]
                self.at = match.end()
            elif ch == "$" and text[self.at + 1:self.at + 2] in ("'", '"'):
                self.at += 1
            elif ch in "$`":
                value = self._value()
                if not _ASSIGNMENT.match(word):
                    value = _GAP.join(value.split()).translate(_WAKE)
                word += value
            else:
                word += _LIVE.get(ch, ch)
                self.at += 1
        return [one for part in word.split(_GAP) for one in _choices(part)]

    def _quoted(self, quote: str) -> str:
        self.at += 1
        if quote == '"':
            found = self._until('"')
        else:
            end = self.text.find("'", self.at)
            while self.powershell and end >= 0 and self.text.startswith("''", end):
                end = self.text.find("'", end + 2)
            end = len(self.text) if end < 0 else end
            found, self.at = self.text[self.at:end], end
            found = found.replace("''", "'") if self.powershell else found
        self.at += 1
        return found

    def _until(self, end: str) -> str:
        """Text up to `end`, in which only `$`, the escape character and backticks mean something."""
        text, parts = self.text, []
        stops = re.compile(r"[\"$`\\]")
        while self.at < len(text):
            stop = stops.search(text, self.at)
            parts.append(text[self.at:stop.start() if stop else len(text)])
            self.at = stop.start() if stop else len(text)
            if stop is None:
                break
            ch, following = stop[0], text[self.at + 1:self.at + 2]
            if ch == end and not (self.powershell and following == end):
                break
            if ch == self.escape or ch == end:
                kept = following in tuple('"\\$`\n') or self.powershell
                parts.append(following.replace("\n", "") if kept else ch + following)
                self.at += 2
            elif ch == "$" or (ch == "`" and not self.powershell):
                parts.append(self._value())
            else:
                parts.append(ch)
                self.at += 1
        return "".join(parts)

    def _value(self) -> str:
        """What the expansion that starts here stands for."""
        text, start = self.text, self.at
        if text[start] == "`":
            end = start + 1
            while end < len(text) and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            self.at = end + 1
            inner = self._shell(text[start + 1:end].replace("\\`", "`"), self.cwd)
            inner.run()
            return inner.output.strip()
        if text.startswith("$((", start) and (end := self._arithmetic(start + 1)):
            self.at = end
            return UNKNOWN
        if text.startswith("$(", start):
            return self._nested(start + 2)
        if text.startswith("${", start):
            depth, end = 1, start + 2
            while end < len(text) and depth:
                depth += {"{": 1, "}": -1}.get(text[end], 0)
                end += 1
            self.at = end
            return self._parameter(text[start + 2:end - 1])
        if self.powershell and (match := _PS_NAME.match(text, start + 1)):
            self.at = match.end()
            value = self._variable(*match.groups())
            if member := _PS_MEMBER.match(text, self.at):
                self.at = member.end()
                return value if OF_LIST.fullmatch(value) else UNKNOWN
            return value
        if match := _NAME.match(text, start + 1):
            self.at = match.end()
            return self.names.get(match[0], UNKNOWN).split(_GAP)[0]
        special = text[start + 1:start + 2]
        self.at = start + (2 if special and special in "@*#?$!-0123456789" else 1)
        return self.names.get(special, UNKNOWN) if self.at == start + 2 else "$"

    def _variable(self, space: str | None, name: str) -> str:
        if (space or "").lower() == "env":
            found = next((v for n, v in os.environ.items() if n.lower() == name.lower()), None)
            return UNKNOWN if found is None else found
        return self.names.get(name.lower(), UNKNOWN)

    def _parameter(self, expression: str) -> str:
        if self.powershell:
            match = _PS_NAME.fullmatch(expression)
            return self._variable(*match.groups()) if match else UNKNOWN
        match = _PARAMETER.fullmatch(expression)
        if match is None:
            return UNKNOWN
        name, which, rest = match.groups()
        value = self.names.get(name)
        if value is not None and name not in "@*" and not (which in ("@", "*") and not rest):  # one of a list
            value = next(islice(value.split(_GAP), int(which or 0) if (which or "0").isdigit() else 0, None), "")
        if other := re.match(r":?([-=?+])(.*)", rest, re.S):
            if value or other[1] in "?+":
                return value if value and other[1] != "+" else UNKNOWN
            return self._shell(other[2], self.cwd)._until("")
        if value is None or not rest:
            return UNKNOWN if value is None else value
        cut = re.fullmatch(r"(##?|%%?)([^$`]+)", rest)
        if cut is None or len(value) > _MAX_PATH or OF_LIST.search(value):
            return UNKNOWN
        self._spend(1 + len(value) // 50)
        places = range(len(value) + 1) if cut[1] in ("#", "%%") else range(len(value), -1, -1)
        if cut[1][0] == "#":
            return next((value[n:] for n in places if fnmatchcase(value[:n], cut[2])), value)
        return next((value[:n] for n in places if fnmatchcase(value[n:], cut[2])), value)

    def _nested(self, at: int, words: Iterable[str] = ()) -> str:
        """Follow the commands from here to the `)` that ends them; what they print."""
        inner = self._shell(self.text, self.cwd, at)
        inner.words += words
        inner.input = self.input
        inner.run(nested=True)
        self.at, self.resume = inner.at, inner.resume or self.resume
        return inner.output.strip()

    def _arithmetic(self, at: int) -> int:
        """Where the `((` at this place ends, or 0 when it only starts two subshells."""
        depth, last = 0, -1
        for match in _PARENS.finditer(self.text, at):
            depth += 1 if match[0] == "(" else -1
            if not depth:
                return match.end() if last == match.start() - 1 else 0
            last = match.start() if match[0] == ")" else -1
        return 0

    # -- the line

    def run(self, nested: bool = False, once: bool = False) -> None:
        """Follow the text to its end, with `nested` to the `)` that ends this shell, or with `once` to the end of the
        group that starts here."""
        text = self.text
        while self.at < len(text) and not (once and self.closed and not self.open):
            ch = text[self.at]
            if ch in " \t\r" or (ch == "," and self.powershell):
                self.at += 1
            elif ch == "\n":
                self.finish()
                self.began = self.began if self.goes_on else self.cwd
                self.at, self.resume = self.resume or self.at + 1, 0
            elif ch == self.escape and text.startswith("\n", self.at + 1):
                self.at += 2
            elif ch == "#":
                end = text.find("\n", self.at)
                self.at = len(text) if end < 0 else end
            elif ch == "(":
                self._group()
            elif ch == ")":
                self.at += 1
                if self.pattern or (self.words and self.words[0] == "case"):
                    self.words, self.pattern = [], False
                elif nested:
                    break
            elif self.powershell and text.startswith("<#", self.at):
                end = text.find("#>", self.at)
                self.at = end + 2 if end >= 0 else len(text)
            elif ch in "<>" and text.startswith("(", self.at + 1):
                self._nested(self.at + 2)
                self.words.append(UNKNOWN)
            elif match := _REDIRECT.match(text, self.at):
                self.at = match.end()
                self._redirect(match[1], printed=match[0][0] in ">&1")
            elif ch == "|" and (self.pattern or self.words[:1] == ["case"]):
                self.at += 1  # between two patterns
            elif match := _SEPARATOR.match(text, self.at):
                self.at = match.end()
                self.finish(piped=match[0] in ("|", "|&"))
                self.goes_on = match[0] in ("&&", "||", "|", "|&")
                if match[0] == "&" and not self.powershell:
                    self._enter(self.began)
                elif match[0] == ";":
                    self.began = self.cwd
                elif match[0][:2] in (";;", ";&") and self.open and self.open[-1].end == "esac":
                    self._branch(self.open[-1])
                    self.pattern = True
            elif self.powershell and ch in "{}":
                self.at += 1
                self.finish()
                if ch == "{":
                    self.blocks.append(self.output)
                elif self.blocks:
                    self.output = self.blocks.pop()
            elif self.powershell and text[self.at:self.at + 3] in ("@'\n", '@"\n'):
                end = text.find("\n" + text[self.at + 1] + "@", self.at + 2)
                self.words.append(text[self.at + 3:end] if end >= 0 else "")
                self.at = end + 3 if end >= 0 else len(text)
            elif self.powershell and not self.words and (match := _PS_ASSIGNMENT.match(text, self.at)):
                self.at, self.assigned = match.end(), match[1].lower()
            elif not (self.powershell or self.words or self.pattern) and (match := _FUNCTION.match(text, self.at)):
                self._define(match[1] or match[2], match.end())
            else:
                self._add(self._word())
        self.finish()
        for script in self.at_exit:
            self._shell(script, self.cwd).run()

    def _add(self, words: list[str]) -> None:
        self._spend(len(words))
        self.goes_on = False
        first = _text(words[0]) if words and not self.words else ""
        if self.pattern and first != "esac":
            first = ""
        if not self.powershell and (first in _ENDS or first in _KEYWORDS):
            self._keyword(first)
        elif first == "[[":  # `<`, `>` and `(` compare and group in there
            while self.at < len(self.text) and not self.text.startswith("]]", self.at):
                if self.text[self.at] in self.breaks or not self._word():
                    self.at += 1
            self.at += 2
        if first not in _KEYWORDS:
            self.words += words

    def _keyword(self, word: str) -> None:
        """Follow a loop, a choice or a group in braces: what runs again, and in which folder."""
        block = self.open[-1] if self.open else None
        if word in _ENDS:
            self.open.append(_Block(_ENDS[word], self.cwd, self.began, self.behind, self.cwd))
            self.began, self.behind = self.cwd, False
        elif block is None:
            return
        elif word == "then":
            block.base = self.cwd
        elif word in ("elif", "else"):
            self._branch(block)
            block.certain = word == "else"
        elif word == "do":
            names, values = self.turns or ("", [])
            self._turn(names, values[0] if values else UNKNOWN)
            block.at, block.resume, block.names, block.values = self.at, self.resume, names, values[1:]
            self.turns = None
        elif word == block.end and block.values:
            self._turn(block.names, block.values.pop(0))
            self.at, self.resume = block.at, block.resume
        elif word == block.end:
            self.open.pop()
            folders = {*block.left, self.cwd, *(() if block.certain else (block.base,))}
            if block.end in ("fi", "esac") and len(folders) > 1:
                self._enter(None)  # it depends on the branch
            if block.behind:
                self._enter(block.cwd)
            self.closed, self.began, self.pattern = block, block.began, False
            self.input, self.behind = None, False

    def _turn(self, names: str, value: str) -> None:
        """Give the names of a loop what they hold in one turn."""
        several = names.split()
        self.names.update(zip(several, [*value.split(_GAP), *[""] * len(several)]))

    def _branch(self, block: _Block) -> None:
        """One branch of a choice ends here, and the next one starts where it did."""
        block.left.append(self.cwd)
        self._enter(block.base)

    def _define(self, name: str, at: int) -> None:
        """Keep the text of a function, which runs where it is called and not here."""
        inner = self._shell(self.text, self.cwd, at)
        inner.out = Writes()
        inner.run(once=True)
        self._set(f"{name}()", self.text[at:inner.at])
        self.at, self.resume = inner.at, inner.resume or self.resume

    def _call(self, text: str, args: list[str], body: str | None) -> None:
        """Text that this same shell runs, as it does a function, with these as `$0`, `$1` and so on."""
        if self.depth > _MAX_DEPTH // 2:  # one that calls itself; its own substitutions need the rest
            return
        self._spend(1)
        outside = {name: self.names.get(name) for name in _positional([])}
        self.names.update(_positional(args))
        inner = _Line(self.out, text, self.cwd, self.names, self.powershell, self.depth + 1, 0, self.shared)
        inner.input = body
        inner.run()
        self.output, self.cwd = inner.output, inner.cwd
        for name, value in (outside | inner.local).items():
            if value is None:
                self.names.pop(name, None)
            else:
                self.names[name] = value

    def _group(self) -> None:
        if self.pattern or self.words[:1] == ["case"]:
            self.at += 1  # a pattern may stand in parentheses
        elif not self.powershell and self.text.startswith("((", self.at) and (end := self._arithmetic(self.at)):
            self.at, self.closed = end, _Block(")", self.cwd, self.began, False, self.cwd)
        elif self.words and self.words[-1].endswith("=") and self.text[self.at - 1] == "=":
            self.at += 1  # an array
            values = []
            while self.at < len(self.text) and self.text[self.at] != ")":
                if self.text[self.at] in self.breaks:
                    self.at += 1
                else:
                    values += self._all_named(self._word())
            if self.words[-1].endswith("+=") and self.names.get(self.words[-1][:-2]):
                values.insert(0, "")  # after what it holds already
            self.words[-1] += _GAP.join(values)
            self.at += 1
        elif self.powershell:  # there it is a value
            method = _PS_METHOD.match(_text(self.words[-1])) if self.words else None
            value = self._nested(self.at + 1, [_PS_METHODS[method[1].lower()]] if method else [])
            if member := _PS_MEMBER.match(self.text, self.at):
                self.at = member.end()
                value = value if OF_LIST.fullmatch(value) else UNKNOWN
            self.words.append(UNKNOWN if method or value == LISTED else value)
        else:
            self.output = self._nested(self.at + 1)
            self.closed = _Block(")", self.cwd, self.began, False, self.cwd)
            self.words, self.input, self.behind = [], None, False

    def _redirect(self, kind: str, printed: bool) -> None:
        while self.text[self.at:self.at + 1] in (" ", "\t"):
            self.at += 1
        if kind == "<" and self.text.startswith("<(", self.at):
            self.body = self._nested(self.at + 2)
            return
        start, cwd = self.at, self.closed.cwd if self.closed else self.cwd
        words = self._word()
        if kind in ("<<", "<<-"):
            literal = any(ch in self.text[start:self.at] for ch in "'\"\\")
            self._heredoc(_text(words[0]), kind == "<<-", literal)
        elif kind == "<<<":
            self.body = _text(words[0])
        elif kind == "<":
            self.stdin = words[0]
        elif kind != "<&" and not (kind == ">&" and re.fullmatch(r"\d+-?|-", words[0])):
            for word in words:
                self._target(word, cwd)
                if printed and not _WILD.search(word) and (place := self._move(cwd, word)):
                    self.into.append((place, ">>" in kind))

    def _heredoc(self, delimiter: str, tabs: bool, literal: bool) -> None:
        begin = self.resume or self.text.find("\n", self.at) + 1
        if not begin:
            return
        end = re.compile(("^\t*" if tabs else "^") + re.escape(delimiter) + r"\r?$", re.M).search(self.text, begin)
        body = self.text[begin:end.start() if end else len(self.text)]
        self.resume = min(end.end() + 1, len(self.text)) if end else len(self.text)
        self.body = body if literal else self._shell(body, self.cwd)._until("")

    def finish(self, piped: bool = False) -> None:
        """Judge the command that ends here."""
        words, body, stdin, assigned, into = self.words, self.body, self.stdin, self.assigned, self.into
        cwd = self.closed.cwd if self.closed else self.cwd
        self.words, self.body, self.stdin, self.assigned, self.into, self.closed = [], None, None, "", [], None
        if words:
            self.output = LISTED
            if body is None:
                body = self._written(stdin, cwd) if stdin else self.input
            self._simple(words, body, stdin)
            if self.powershell and len(words) == 1 and body is None and self.output == LISTED:
                self.output = words[0]  # a value by itself
        if assigned:
            self._set(assigned, self.output if words and self.output != LISTED else UNKNOWN)
        for place, more in into:
            text = self.out.texts.get(place) if more else ""
            text = None if text is None or not words or self.output == LISTED else f"{text}{self.output}\n"
            if text is None or len(text) > _MAX_TEXT:
                self.out.texts.pop(place, None)
            else:
                self.out.texts[place] = text
        if words or piped:  # a line that ends in `|` goes on after the line break
            if (piped or self.behind) and not self.powershell and self.cwd != cwd:
                self._enter(cwd)  # each part of a pipe runs in a shell of its own
            self.input, self.behind = self.output if piped else None, piped

    def _simple(self, words: list[str], body: str | None, stdin: str | None) -> None:
        count = 0
        while count < len(words) and _ASSIGNMENT.match(words[count]):
            count += 1
        if count == len(words):
            self._assign(words)
            return
        separators = "".join(_text(word[4:]) for word in words[:count] if word.startswith("IFS="))
        words = words[count:]
        name, args = _text(words[0]), words[1:]
        lower = name.lower()
        if function := self.names.get(f"{name}()"):
            self._call(function, [name, *self._all_named(args)], body)
        elif name in ("source", ".") and args and (script := self._written(args[0], self.cwd)):
            self._call(script, args, body)
        elif name in ("export", "local", "declare", "typeset", "readonly"):
            if name in ("local", "declare", "typeset"):
                names = (_text(word).partition("=")[0] for word in args)
                self.local = {one: self.names.get(one) for one in names} | self.local
            self._assign(args)
        elif name in ("read", "mapfile", "readarray"):
            self._read(name, args, body, separators.replace("\\t", "\t"))
        elif name == "set" and "--" in args:
            self.names.update(_positional([self.names.get("0", ""), *self._all_named(args[args.index("--") + 1:])]))
        elif name == "shift":
            by = int(_text(args[0])) if args and _text(args[0]).isdigit() else 1
            self.names.update(_positional([self.names.get("0", ""), *self.names.get("@", "").split(_GAP)[by:]]))
        elif name == "trap" and not self.powershell:
            self.at_exit += [_text(word) for word in _operands(args, set())[:-1][:1]]
        elif name == "shopt" and {"-s", "globstar"} <= set(map(_text, args)):
            self.names[_DEEP] = "on"
        elif name == "for" and args:
            several = self._all_named(args[2:]) if len(args) > 1 else self.names.get("@", "").split(_GAP)
            self.turns = (_text(args[0]), [self._one_of(word) for word in several])
        elif name == "case":
            self.pattern = True
        elif lower in ("cd", "pushd", "chdir", "set-location", "sl", "push-location"):
            if lower in ("pushd", "push-location"):
                self.back.append(self.cwd)
            word = (_operands(args, set()) or [_LIVE["~"]])[0]
            self._enter(self._move(self.cwd, self.names.get("OLDPWD", UNKNOWN) if word == "-" else word))
        elif lower in ("popd", "pop-location"):
            self._enter(self.back.pop() if self.back else None)
        else:
            self.command(words, self.cwd, body, stdin)

    def _read(self, name: str, args: list[str], body: str | None, separators: str) -> None:
        """`read`, which takes the next line, and `mapfile`, which takes all of them."""
        turns = bool(self.open) and self.open[-1].end == "done" and not self.open[-1].at  # `while read`
        if turns and body is None:
            body = self._behind_loop()
        lines = [line for line in (body or "").splitlines() if line] or [LISTED]
        if name != "read":
            for word in _operands(args, {"-d", "-n", "-O", "-s", "-u", "-c", "-C"}):
                self._set(_text(word), _GAP.join(lines))
            return
        names = [_text(word) for word in _operands(args, {"-d", "-n", "-N", "-p", "-t", "-u", "-i", "-a"}) if word]
        lines = [self._one_of(line) for line in (lines if turns else lines[:1])]
        if len(names) > 1:  # a part of the line for each
            between = re.compile(f"[{re.escape(separators)}]" if separators else r"\s+")
            lines = [_GAP.join([line] * len(names) if OF_LIST.fullmatch(line) else between.split(line.strip(), len(names) - 1))
                     for line in lines]
        if turns:
            self.turns = (" ".join(names), lines)
        else:
            self._turn(" ".join(names), lines[0])

    def _behind_loop(self) -> str | None:
        """What the loop whose condition is read here is given behind its `done`, as in `done < <(git ls-files)`."""
        ahead = self._shell(self.text, self.cwd, self.at)
        ahead.out, ahead.resume, ahead.open = Writes(), self.resume, [_Block("done", self.cwd, self.cwd, False, self.cwd)]
        ahead.run(once=True)
        while match := _REDIRECT.match(self.text, _BLANK.match(self.text, ahead.at).end()):
            ahead.at = match.end()
            ahead._redirect(match[1], printed=False)
        return self._written(ahead.stdin, self.cwd) if ahead.body is None else ahead.body

    def _written(self, word: str | None, cwd: Path | None) -> str | None:
        """What this same line has put into a file; None when it did not, or when that is not known."""
        place = self._move(cwd, word) if word and self.out.texts else None
        return self.out.texts.get(place) if place else None

    def _enter(self, folder: Path | None) -> None:
        if folder == self.cwd:
            return
        name = "pwd" if self.powershell else "PWD"
        self.names["OLDPWD"] = self.names.get(name, UNKNOWN)
        self.names[name] = UNKNOWN if folder is None else str(folder)
        self.cwd = folder

    def _assign(self, words: list[str]) -> None:
        for word in words:
            if match := _ASSIGNMENT.match(word):
                name, more, value = match.groups()
                self._set(name, self.names.get(name, "") + value if more else value)

    # -- paths

    def _move(self, cwd: Path | None, word: str) -> Path | None:
        """The folder `word` names, seen from `cwd`; None when that cannot be known."""
        text = _text(word)
        if _HOLE.search(text):
            return None
        if self.powershell:
            text = text.replace("\\", "/")
        if word.startswith(_LIVE["~"]):
            text = os.path.expanduser(text)
        if len(text) + len(str(cwd)) > _MAX_PATH:
            return None
        path = Path(_native(text, os.name == "nt" and not self.powershell))
        if path.is_absolute():
            return Path(os.path.normpath(path))
        return None if cwd is None else Path(os.path.normpath(cwd / path))

    def _named(self, word: str, cwd: Path | None) -> list[Path]:
        """The paths a word without unknown parts stands for: what is there now, if it is a pattern."""
        path = self._move(cwd, word)
        if path is None or not _WILD.search(word):
            return [] if path is None else [path]
        return self._there(word, cwd) or [path]

    def _there(self, word: str, cwd: Path | None) -> list[Path]:
        """The files that fit a pattern now."""
        folder, pattern = self._pattern(word, cwd)
        found = [] if folder is None else [
            Path(match) for match in islice(glob.iglob(f"{glob.escape(str(folder))}/{pattern}"), _MAX_MATCHES)]
        self._spend(20 + len(found))
        return found

    def _deep(self, word: str) -> bool:
        """Whether the shell takes `**` in this word for any folders in between."""
        return _DEEP in word and _DEEP in self.names

    def _pattern(self, word: str, cwd: Path | None) -> tuple[Path | None, str]:
        """The folder before the first wildcard of a word, and the pattern for what is in it."""
        folder, slash, _ = word[: _WILD.search(word).start()].rpartition("/")
        return self._move(cwd, folder or slash or "."), word[len(folder + slash):].translate(_AS_PATTERN)

    def _as_found(self, place: Path, word: str, cwd: Path | None) -> str:
        """How the shell writes a file that this word stands for."""
        text = _text(word)
        if not _WILD.search(word) or cwd is None or text.startswith("~") or os.path.isabs(text):
            return str(place) if _WILD.search(word) else text
        return ("./" if text.startswith("./") else "") + Path(os.path.relpath(place, cwd)).as_posix()

    def _all_named(self, words: list[str]) -> list[str]:
        """The same for a list, as text."""
        found = []
        for word in words:
            if self.cwd is None or not _WILD.search(word) or _HOLE.search(word):
                found.append(word)
            elif self._deep(word):
                found.append(self._list(one._replace(sure=True) for one in self._below([word], self.cwd)))
            else:
                found += [self._as_found(path, word, self.cwd) for path in self._named(word, self.cwd)]
        return found

    def _target(self, word: str, cwd: Path | None, existing: bool = False, names: tuple[str, ...] = (),
                whole: bool = False) -> None:
        """A file that is written or, with `existing`, one that is there already and changes.

        With `names` only such files change out of a list, and with `whole` a folder changes with all that is in it.
        """
        self._spend(1)
        word = word.replace("\\", "/") if self.powershell else word
        text = _text(word)
        if text in ("", "-") or text.startswith("/dev/"):
            return
        hole = _HOLE.search(text)
        if hole is None and self._deep(word):
            self._picks(one._replace(names=names, whole=whole, sure=True) for one in self._below([word], cwd))
            return
        if hole is None:
            self.out.paths.update(path for path in self._named(word, cwd) if whole or not os.path.isdir(path))
            return
        if (listed := self.shared.lists.get(text.removeprefix("./"))) is not None:
            self._picks(one._replace(names=one.names or names, whole=whole) for one in listed)
            return
        before = word[:hole.start()]
        folder, slash, _ = before.rpartition("/")
        place = self._move(cwd, folder or slash or ".")
        if place is not None and before:  # without it the unknown part may name any folder
            self.out.within.add(place)
        # A name as a whole out of a list, not one made up around a date or a number.
        if place is not None and existing and (text == LISTED or (slash and OF_LIST.search(text))):
            name = _HOLE.sub("*", text.rpartition("/")[2])
            self._picks([Found(place, names=names if name == "*" else (name,), whole=whole)])

    def _picks(self, found: Iterable[Found]) -> None:
        """Files that it changes, to be looked for on the disk later on."""
        for one in found:
            if one not in self.out.found:
                self._spend(_SEARCH)
                self.out.found.add(one)

    def _into(self, sources: list[str], target: str, cwd: Path | None, contents: bool = False) -> None:
        """A copy: into a folder it writes one file for each source, or what the source holds."""
        folder = self._move(cwd, target)
        if folder is None or not (_text(target).endswith(("/", "\\")) or os.path.isdir(folder)):
            self._target(target, cwd)
            return
        for source in sources:
            text, place = _text(source), self._move(cwd, source)
            if text.endswith("/.") or (contents and place is not None and os.path.isdir(place)):
                names = _names_in(place)
            elif _HOLE.search(text) or not text.strip("./"):
                names = [""]
            else:
                names = [path.name for path in self._named(source, cwd) or [Path(text)]]
            for name in names:
                if name and not set(name) & set("*?"):
                    self.out.paths.add(folder / name)
                else:
                    self.out.within.add(folder)

    # -- one command

    def command(self, words: list[str], cwd: Path | None, body: str | None = None, stdin: str | None = None) -> None:
        if not words or (self.powershell and any(word.lower() == "-whatif" for word in words)):
            return
        self._spend(len(words))
        if "/" in words[0] and not self.powershell and (script := self._written(words[0], cwd)):
            words = [_runs(script), *words]  # it writes the script that it starts here
        name = _text(words[0]).replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
        args = words[1:]
        texts = [_text(word) for word in args]
        if name in _WRAPPERS or name in _RUNNERS:
            self._wrapped(name, args, texts, cwd, body, stdin)
        elif name in _SHELLS or name in ("eval", "iex", "invoke-expression"):
            self._script(name, args, texts, cwd, body)
        elif _INTERPRETERS.match(name):
            self._interpreter(name, args, texts, cwd, body, stdin)
        elif name == "git":
            self._git(args, cwd, body, stdin)
        elif name == "find":
            self._find(args, texts, cwd)
        elif name in _COPIES:
            self._copy(name, args, texts, cwd, body)
        elif name in _ALL_OPERANDS:
            whole = self.powershell or any(re.match(r"-[a-zA-Z]*[rR]|--recursive", text) for text in texts)
            for word in _operands(args, self._valued(name)) or ([body] if self.powershell and body else []):
                self._target(word, cwd, existing=name in _REMOVALS, whole=whole)
                if name == "tee" and body and "-a" not in texts and (place := self._move(cwd, word)):
                    self.out.texts[place] = body
            self.output = body or LISTED if name == "tee" else LISTED
        elif name in ("chmod", "chown", "chgrp"):
            whole = any(re.match(r"-[a-zA-Z]*R|--recursive", text) for text in texts)
            mode = not any(re.fullmatch(r"-[rwxXst]+", text) for text in texts)  # `-x` looks like an option
            for word in _operands(args, set())[mode:]:
                self._target(word, cwd, existing=True, whole=whole)
        elif name in ("sed", "gsed"):
            if any(re.match(r"-[nErsuz]*i|--in-place", text) for text in texts):
                scripted = any(re.match(r"-[nErsuzi]*[ef]|--expression|--file", text) for text in texts)
                for word in _operands(args, {"-e", "-f", "--expression", "--file", "-l"})[0 if scripted else 1:]:
                    self._target(word, cwd, existing=True)
        elif name in ("awk", "gawk") and "inplace" in map(_text, _option(args, "-i", "--include")):
            for word in _operands(args, _AWK_VALUES)[not {"-f", "--file"} & set(texts):]:
                self._target(word, cwd, existing=True)
        elif name == "yq" and {"-i", "--inplace"} & set(texts):
            operands = [word for word in _operands(args, _YQ_VALUES) if _text(word) not in ("e", "eval", "ea", "eval-all")]
            for word in operands[1:] or operands:
                self._target(word, cwd, existing=True)
        elif name == "sd" and not {"-p", "--preview"} & set(texts):
            for word in _operands(args, {"-f", "--flags", "-n", "--max-replacements"})[2:]:
                self._target(word, cwd, existing=True)
        elif name == "dd":
            for word, text in zip(args, texts):
                if text.startswith("of="):
                    self._target(word[3:], cwd)
        elif name in _FORMATTERS:
            self._formatter(name, args, texts, cwd)
        elif name in _POWERSHELL_WRITERS:
            self._powershell_writer(name, args, cwd)
        elif name in ("tar", "bsdtar", "unzip", "expand-archive"):
            self._unpack(name, args, texts, cwd)
        elif name == "patch":
            self._patch(args, texts, cwd, body, stdin)
        elif name in _DOWNLOADS:
            self._download(name, args, texts, cwd)
        elif self.powershell and name in _POWERSHELL_EACH:
            self.names["_"] = self.names["psitem"] = self.output = body or LISTED
        else:
            self._prints(name, args, texts, cwd, body)
        for word in _option(args, *_OUTPUT_OPTIONS.get(name, ())):
            self._target(word, cwd)

    def _wrapped(self, name: str, args: list[str], texts: list[str], cwd: Path | None,
                 body: str | None, stdin: str | None) -> None:
        if name in ("command", "exec") and texts[:1] in (["-v"], ["-V"]):
            return
        at, valued = 0, _WRAPPERS.get(name, _RUNNER_VALUES)
        verbs, needed = _RUNNERS.get(name, ((), False))
        mark = ""
        while at < len(args):
            text = texts[at]
            if name == "xargs" and re.match(r"-(I|i|-replace)", text):
                mark = text[2:] if text[:2] in ("-I", "-i") else text.partition("=")[2]
                at += text == "-I"
                mark = mark or (texts[at] if text == "-I" and at < len(texts) else "{}")
            elif text in valued:
                at += 1
            elif text in verbs:
                verbs, needed = (), False
            elif not text.startswith("-") and not _ASSIGNMENT.match(text) and not (
                name == "timeout" and re.match(r"[\d.]+[smhd]?$", text)
            ):
                break
            at += 1
        rest = args[at:]
        for word in _option(args[:at], *_FOLDERS.get(name, ())):
            cwd = self._move(cwd, word)
        if name in _RUNNERS:
            if needed and (name != "uv" or texts[at:at + 2] != ["pip", "compile"]):
                return
            rest = ["pip-compile", *rest[2:]] if needed else rest
            rest = [re.sub(r"(?<=.)@.*", "", word) for word in rest[:1]] + rest[1:]  # prettier@3
        if name == "xargs" and rest:
            if files := _option(args[:at], "-a", "--arg-file"):
                body = self._written(files[0], cwd)
            whole_lines = mark or {"-0", "-d"} & set(texts[:at])
            names = ((body or LISTED).splitlines() if whole_lines else (body or LISTED).split())[:_MAX_MATCHES]
            if mark:
                for one in names:
                    self.command([word.replace(mark, one) if mark in word else word for word in map(_text, rest)], cwd)
                return
            rest, body = [*rest, *names], None
        self.command(rest, cwd, body, stdin)

    def _script(self, name: str, args: list[str], texts: list[str], cwd: Path | None, body: str | None) -> None:
        given: list[str] = []
        if name in _SHELLS:
            flag = re.compile(r"-[a-z]*c(ommand)?$", re.I)
            at = next((n + 1 for n, text in enumerate(texts[:-1]) if flag.match(text)), None)
            operands = _operands(args, {"-o", "-O"})
            if at is not None:
                script, given = texts[at], args[at + 1:]
            elif operands and "-s" not in texts:
                script, given = self._written(operands[0], cwd), operands
            else:
                script, body = body, None
        else:
            script = " ".join(texts)
        if script:
            powershell = name in ("pwsh", "powershell") if name in _SHELLS else self.powershell
            names = dict(self.names) if powershell == self.powershell else _known_names(cwd, powershell)
            if name in _SHELLS:
                names |= _positional(self._all_named(given))
                names = names if name == "zsh" else {one: value for one, value in names.items() if one != _DEEP}
            inner = _Line(self.out, script, cwd, names, powershell, self.depth + 1, 0, self.shared)
            inner.input = body
            inner.run()
            self.output = inner.output

    def _interpreter(self, name: str, args: list[str], texts: list[str], cwd: Path | None,
                     body: str | None, stdin: str | None) -> None:
        if "-m" in texts and not _operands(args[:texts.index("-m")], {"-W", "-X"}):  # python -m black src
            self.command(args[texts.index("-m") + 1:], cwd, body, stdin)
            return
        python = name.startswith(("python", "pypy"))
        flags = ("-c",) if python else ("-e", "-p", "--eval", "-r", "-pe", "-ne")
        codes = [texts[n + 1] for n, text in enumerate(texts[:-1]) if text in flags]
        operands = _operands(args, {*flags, "-W", "-X"})
        if name in ("perl", "ruby") and any(re.match(r"-(?![MIeE])[a-zA-Z0-9]*i", text) for text in texts):
            scripted = any(re.match(r"-(?!-|[MI])[a-zA-Z0-9]*[eE]$", text) for text in texts)
            files = _operands(args, {text for text in texts if re.match(r"-[a-zA-Z0-9]*[eE]$", text)})
            for word in files[0 if scripted else 1:]:
                self._target(word, cwd, existing=True)
            return
        argv = [_text(word) for word in self._all_named(operands)]
        if codes:
            argv = ["-c", *argv]
        elif script := body if argv[:1] in ([], ["-"]) else self._written(operands[0], cwd):
            codes = [script]
        for code in codes:
            self._code(code, python, argv, cwd)

    def _code(self, code: str, python: bool, argv: list[str], cwd: Path | None) -> None:
        # Imported here because few commands carry code, and the parser it needs is not free to load.
        from harness import code_writes

        for step in code_writes.steps(code, python, argv, lambda text: self._list(self._below([text.translate(_WAKE)], cwd))):
            where = cwd if step.cwd is None else self._move(cwd, step.cwd)
            if step.args[:1] == ["cd"]:
                cwd = self._move(cwd, "".join(step.args[1:]))
            else:
                self.command(step.args, where)

    def _find(self, args: list[str], texts: list[str], cwd: Path | None) -> None:
        while texts and re.fullmatch(r"-[HLPEXdsx]+|-O\d", texts[0]):
            args, texts = args[1:], texts[1:]
        split = next((n for n, text in enumerate(texts) if text.startswith(("-", "(", "!"))), len(args))
        tests = self._expression(texts[split:], cwd)
        if "-print" in tests:
            printed = tuple({"-print": "-act", "-act": "-true"}.get(test, test) for test in tests)
        else:
            printed = () if "-act" in tests else ("(", *tests, ")", "-act")
        listed = []
        for root in args[:split] or ["."]:
            # It does not follow a link that is given by its own name.
            named = not _text(root).endswith(("/", "."))
            roots = [(place, self._as_found(place, root, cwd)) for place in self._named(root, cwd)
                     if not (named and os.path.islink(place))]
            if "-act" in tests:
                self._picks(Found(place, shown, tests, sure=True) for place, shown in roots)
                if _HOLE.search(root):
                    self._target(root, cwd, whole=True)
            listed += [Found(place, shown, printed) for place, shown in roots]
        if printed and listed:
            self.output = self._list(listed)

    def _expression(self, tests: list[str], cwd: Path | None) -> tuple[str, ...]:
        """The tests of a `find` in the words of `Found`, with `-print` for what hands a name on."""
        found, at = [], 0
        while at < len(tests):
            test, following = _FIND_NAMES.get(tests[at], tests[at]), tests[at + 1:at + 2]
            at += 1
            if test in ("-exec", "-execdir", "-ok", "-okdir"):
                end = next((n for n in range(at, len(tests)) if tests[n] in (";", "+")), len(tests))
                changed = self._changes(tests[at:end], None if test.endswith("dir") else cwd)
                found += changed or ["-print", *(["-perhaps"] if tests[end:end + 1] == [";"] else [])]
                at = end + 1
            elif test in ("-name", "-iname", "-path", "-ipath", "-type") or (
                test in ("-maxdepth", "-mindepth") and re.fullmatch("[0-9]{1,6}", "".join(following))
            ):
                found += [test, *(value.replace("[^", "[!") for value in following)]
                at += 1
            elif test in ("(", ")", "!", "-o", "-prune", "-act", "-print"):
                found.append(test)
            elif test == "-empty":
                found += ["!", "-true"]  # what somebody works on holds something
            elif test in _FIND_ALWAYS:
                found.append("-true")
            elif test not in ("-a", "-and"):
                found.append("-perhaps")
                at += test not in _FIND_BARE
        return tuple(found)

    def _changes(self, words: list[str], cwd: Path | None) -> tuple[str, ...]:
        """The part of the expression for the files that the command which `find` runs changes when it is given
        them; nothing when it only reads them. What else it writes is noted."""
        inner = _Line(Writes(), "", cwd, dict(self.names), self.powershell, self.depth + 1, 0, self.shared)
        inner.command([word.replace("{}", _GIVEN) for word in words], cwd)
        given = {one for one in inner.out.found if one.root == _EACH.root}
        names = [] if any(not one.names for one in given) else sorted({name for one in given for name in one.names})
        whole = any(one.whole for one in given)
        self.out.paths |= inner.out.paths
        self.out.within |= inner.out.within
        self.out.found |= inner.out.found - given
        return (*either("-name", names), *(() if whole else _FILES), "-act") if given else ()

    def _below(self, words: list[str], cwd: Path | None, tests: tuple[str, ...] = ()) -> list[Found]:
        """The files in these folders and those that fit these patterns, as far as it is clear where they are."""
        found: list[Found] = []
        patterns: dict[Path, list[str]] = {}  # those for one folder are one search
        for word in words:
            wild = _WILD.search(word)
            folder, pattern = self._pattern(word, cwd) if wild else (self._move(cwd, word), "")
            if folder is not None and wild:
                patterns.setdefault(folder, []).append(pattern.rstrip("/"))
            elif folder is not None:
                found.append(Found(folder, _shown(word), (*tests, "-act")))
        return found + [Found(folder, tests=(*tests, *either("-glob", fits), "-act")) for folder, fits in patterns.items()]

    def _prints(self, name: str, args: list[str], texts: list[str], cwd: Path | None, body: str | None) -> None:
        """What a command that only reads prints, where the next one could take it for names or text."""
        if name == "pwd" and cwd is not None:
            self.output = str(cwd)
        elif name == "echo":
            words = self._all_named(args)
            while words and re.fullmatch("-[neE]+", _text(words[0])):
                words = words[1:]
            self.output = " ".join(map(_text, words))
        elif name == "printf" and texts and texts[0].count("%") < 2:
            lines = texts[0].replace("\\n", "\n").replace("\\0", "\n")
            self.output = "\n".join(lines.replace("%s", _text(value)) for value in self._all_named(args[1:]) or [""])
        elif name == "cat" and (files := _operands(args, set())):
            parts = [body if _text(word) == "-" else self._written(word, cwd) for word in files]
            self.output = LISTED if None in parts else "\n".join(parts)
        elif name == "mktemp":
            self.output = _new_file(args, texts)
        elif name in ("basename", "dirname") and args:
            folder, _, last = texts[0].rstrip("/").rpartition("/")
            last = last.removesuffix(texts[1]) if len(texts) > 1 else last
            folder = folder or (UNKNOWN if _HOLE.search(last) else ".")
            self.output = UNKNOWN if OF_LIST.search(texts[0]) else last if name == "basename" else folder
        elif name in ("grep", "egrep", "fgrep", "rg") and any(_GREP_NAMES.match(text) for text in texts):
            self._grep(name, args, texts, cwd)
        elif name in ("get-childitem", "gci") or (self.powershell and name in ("ls", "dir")):
            named, operands = _cmdlet(args)
            where = (named.get("-path") or named.get("-literalpath") or (operands or ["."])[0]).replace("\\", "/")
            picked = [_text(named[option]) for option in ("-filter", "-include") if option in named]
            depth = ("-mindepth", "1") if os.path.isdir(self._move(cwd, where) or "") else ()
            depth += () if "-recurse" in named else ("-maxdepth", "1")
            self.output = self._list(self._below([where], cwd, (*depth, *either("-name", picked))))
        elif name == "ls" and any(_WILD.search(word) for word in args):
            self.output = self._list(self._below([word for word in args if _WILD.search(word)], cwd))
        elif name == "join-path":
            named, operands = _cmdlet(args)
            parts = [named[option] for option in ("-path", "-childpath") if option in named] + operands
            self.output = "/".join(part.replace("\\", "/").rstrip("/") for part in parts)
        elif name in ("resolve-path", "convert-path"):
            named, operands = _cmdlet(args)
            self.output = (named.get("-path") or named.get("-literalpath") or (operands or [LISTED])[0])
        elif name in ("cat", "grep", "egrep", "fgrep", "rg", "head", "tail", "sort", "uniq") and body is not None:
            self.output = body  # nothing, or fewer lines, but none that were not there
        elif name in ("awk", "gawk", "cut", "sed", "gsed", "tr") and body and OF_LIST.fullmatch(body):
            self.output = body  # a part of each line, as a rule the name in it
        elif name == "sponge":
            for word in _operands(args, set()):
                self._target(word, cwd)

    def _grep(self, name: str, args: list[str], texts: list[str], cwd: Path | None) -> None:
        """The names of the files in which something is found."""
        files = _operands(args, _GREP_VALUES)
        if not {"-e", "-f", "--files"} & set(texts):
            files = files[1:]
        globs = [_text(word) for word in _option(args, "--include")]
        for word in _option(args, "-g", "--glob"):
            globs += map(_text, _choices(word.translate(_BRACES)))
        for word in _option(args, "-t", "--type") if name == "rg" else []:
            globs += [f"*.{ending}" for ending in _RG_TYPES.get(_text(word), (_text(word) + "*",))]
        without = [_text(word) for word in _option(args, "--exclude", "--exclude-dir")]
        without += [text[1:] for text in globs if text.startswith("!")]
        picked = ["*/" + text.lstrip("./").replace("**/", "*") for text in globs if not text.startswith("!")]
        if not files and (name == "rg" or any(re.match(r"-[a-zA-Z]*[rR]|--recursive", text) for text in texts)):
            files = ["."]
        if files:
            self.output = self._list(self._below(files, cwd, (*left_out(without), *either("-path", picked), *_FILES)))

    def _valued(self, name: str) -> set[str]:
        return _VALUE_OPTIONS.get(name, set()) | (_POWERSHELL_VALUES if self.powershell else set())

    def _copy(self, name: str, args: list[str], texts: list[str], cwd: Path | None, body: str | None = None) -> None:
        into = {"-destination", *(("-t", "--target-directory") if name in ("cp", "mv", "ln", "install") else ())}
        valued = self._valued(name) | into
        letters, bundled = _letters(texts, "".join(option[1] for option in valued if len(option) == 2))  # -vt FOLDER
        if name == "rsync" and ("n" in letters or {"--dry-run", "--list-only"} & set(texts)):
            return
        operands = _operands(args, valued | bundled)
        named = _option(args, *into, *(text for text in bundled if text.endswith("t") and "-t" in into))
        sources = operands if named else operands[:-1]
        if self.powershell and body and named and not sources:
            sources = [body]
        target = named[0] if named else (operands[-1] if len(operands) > 1 else None)
        if target is not None and not (name in ("rsync", "scp") and re.match(r"[\w.@-]{2,}:", _text(target))):
            if name == "rsync" and any(text.startswith("--delete") for text in texts):
                self._target(target, cwd, whole=True)
            elif name == "rsync":
                for source in sources:
                    self._into([source], target, cwd, contents=_text(source).endswith("/"))
            elif {"-T", "--no-target-directory"} & set(texts) or any(re.match(r"-[a-zA-Z]*T", t) for t in texts):
                self._into(sources, target, cwd, contents=True)
            elif name in ("rename-item", "ren", "rni") and sources:
                self._target(_text(sources[0]).replace("\\", "/").rpartition("/")[0] + "/" + target, cwd)
            else:
                self._into(sources, target, cwd)
        if name in _MOVES:
            for word in sources:
                self._target(word, cwd, existing=True, whole=True)

    def _formatter(self, name: str, args: list[str], texts: list[str], cwd: Path | None) -> None:
        tool, given = _FORMATTERS[name], set(texts)
        if given & _ONLY_LOOKS or (name == "isort" and given & {"-c", "-d"}) or (tool.needed and not given & set(tool.needed)):
            return
        words = _operands(args, _FORMATTER_VALUES | {"-" + letter for letter in tool.valued})
        if tool.verbs:
            verb = _text(words[0]) if words else ""
            if verb not in tool.verbs or (name == "ruff" and verb == "check" and not given & {"--fix", "--fix-only", "--add-noqa"}):
                return
            words = words[1:]
        without = [one for word in _option(args, *_FORMATTER_LEAVES) for one in _text(word).split(",")]
        without += [_text(word)[1:] for word in words if _text(word).startswith("!")]
        words = [word for word in words if not _text(word).startswith("!")]
        if not words and (tool.verbs or name == "eslint"):
            words = ["."]
        for word in words:
            # These programs expand a pattern themselves when it is quoted, or when the shell finds nothing for it.
            deep = "**" in _text(word) and (_DEEP not in word or self._deep(word) or not self._there(word, cwd))
            folders = []
            for one in _choices(word.translate(_WAKE | _BRACES)):
                if deep or os.path.isdir(self._move(cwd, one) or ""):
                    folders.append(one)
                else:
                    self._target(one, cwd, existing=True, names=tool.names, whole=True)
            if not (name == "black" and without):  # black takes an expression, and that is not read here
                self._picks(found._replace(names=tool.names, sure=True)
                            for found in self._below(folders, cwd, left_out(without)))

    def _powershell_writer(self, name: str, args: list[str], cwd: Path | None) -> None:
        named, operands = _cmdlet(args)
        if name in ("new-item", "ni") and _text(named.get("-itemtype") or named.get("-type") or "").lower() == "directory":
            return
        for option in ("-path", "-literalpath", "-filepath", "-outfile"):
            if option in named:
                operands = [named[option]]
        if "-variable" not in named or operands:
            for word in operands[:1]:
                self._target(word + ("/" + named["-name"] if "-name" in named else ""), cwd)

    def _unpack(self, name: str, args: list[str], texts: list[str], cwd: Path | None) -> None:
        if name in ("unzip", "expand-archive"):
            if not {"-l", "-t", "-p", "-Z"} & set(texts):
                self._target(_text((_option(args, "-d", "-destinationpath") or ["."])[0]).rstrip("/") + "/" + UNKNOWN, cwd)
            return
        mode = "".join(text for n, text in enumerate(texts) if re.match(r"-[a-zA-Z]", text) or not n and text[:2] != "--")
        if "x" in mode or {"--extract", "--get"} & set(texts):
            where = _text((_option(args, "-C", "--directory") or ["."])[0])
            self._target(where.rstrip("/") + "/" + UNKNOWN, cwd)
        elif {"c", "r", "u"} & set(mode) or "--create" in texts:
            files = _option(args, "--file") or [args[n + 1] for n, text in enumerate(texts[:-1])
                                                if re.match(r"-?[a-zA-Z]*f$", text)]
            for word in files[:1]:
                self._target(word, cwd)

    def _download(self, name: str, args: list[str], texts: list[str], cwd: Path | None) -> None:
        flags, letter = _DOWNLOADS[name]
        named = _option(args, "--output" if name == "curl" else "--output-document")
        for n, text in enumerate(texts):
            if match := re.fullmatch(f"-[{flags}]*{letter}(.*)", text):  # -sSLo FILE, -oFILE
                named += [args[n][-len(match[1]):]] if match[1] else args[n + 1:n + 2]
        for word in named:
            self._target(word, cwd)
        remote = any(re.match(f"-[{flags}]*O|--remote-name", text) for text in texts) if name == "curl" else (
            not named and "--spider" not in texts)
        if not remote:
            return
        # The file is called what the address ends in.
        folder = (_option(args, "-P", "--directory-prefix", "--output-dir") or ["."])[0]
        for text in texts:
            if "://" in text and (last := text.partition("://")[2].partition("?")[0].partition("/")[2].rpartition("/")[2]):
                self._target(folder + "/" + last, cwd)

    def _patch(self, args: list[str], texts: list[str], cwd: Path | None, body: str | None, stdin: str | None) -> None:
        if "--dry-run" in texts or _option(args, "-o", "--output"):
            return
        operands = _operands(args, {"-p", "-i", "-d", "--input", "--strip", "--directory", "-F", "-D", "-B", "-Y", "-z", "-V"})
        where = (_option(args, "-d", "--directory") or [None])[0]
        cwd = self._move(cwd, where) if where else cwd
        if operands:
            self._target(operands[0], cwd, existing=True)
            return
        self._patched(_option(args, "-i", "--input") or [stdin], body, _option(args, "-p", "--strip"), cwd)

    def _patched(self, files: list[str | None], body: str | None, strip: list[str], cwd: Path | None) -> None:
        """The files a patch names, or some file here when its text is not at hand."""
        for word in files:
            text, place = (body, None) if word is None else ("", self._move(cwd, word))
            # A file this same command writes will hold something else by then.
            if place in self.out.paths:
                text = self.out.texts.get(place)
            elif place is not None and os.path.isfile(place):
                text = _start_of(place)
            if text and OF_LIST.fullmatch(text.strip()):  # the changes to files that Git was asked for
                self._target(text.strip(), cwd, existing=True)
                continue
            names = re.findall(r"^(?:---|\+\+\+|rename (?:from|to)) (?!/dev/null)([^\t\r\n]+)", text or "", re.M)
            if not names:
                self._target(LISTED, cwd, existing=True)
            for name in names:
                parts = name.split("/")
                if strip and _text(strip[0]).isdigit():
                    self._target("/".join(parts[int(_text(strip[0])):]) or name, cwd)
                else:  # `patch` takes the part of the name that is there
                    tries = ("/".join(parts[n:]) for n in range(min(len(parts), 20)))
                    self._target(next((one for one in tries if cwd and os.path.exists(cwd / one)), name), cwd)

    # -- git

    def _git(self, args: list[str], cwd: Path | None, body: str | None, stdin: str | None) -> None:
        at = 0
        while at < len(args) and args[at].startswith("-"):
            text = _text(args[at])
            if text in ("-C", "--work-tree") and at + 1 < len(args):
                cwd = self._move(cwd, args[at + 1])
                at += 1
            elif text.startswith("--work-tree="):
                cwd = self._move(cwd, args[at].partition("=")[2])
            elif text in ("-c", "--git-dir", "--namespace", "--exec-path"):
                at += 1
            at += 1
        if at >= len(args) or cwd is None:
            return
        verb, rest = _text(args[at]), args[at + 1:]
        texts = [_text(word) for word in rest]
        split = texts.index("--") if "--" in texts else len(texts)
        letters, valued = _letters(texts[:split], _GIT_VALUES.get(verb, ""))
        operands, after = _operands(rest[:split], valued | _GIT_LONG_VALUES), rest[split + 1:]
        options = {text.partition("=")[0] for text in texts[:split]} | {"-" + letter for letter in letters}
        if verb in ("checkout", "restore", "stash") and {"-p", "--patch"} & options:
            return  # it asks about each change
        if verb in ("checkout", "switch"):
            self._switch(verb, operands, after, options, cwd)
        elif verb == "restore":
            staged = bool({"-S", "--staged"} & options)
            if not staged or {"-W", "--worktree"} & options:
                tree = (_option(rest[:split], "-s", "--source") or ["HEAD" if staged else ""])[0]
                self._restore(operands + after, tree, cwd)
        elif verb == "reset" and {"--hard", "--merge"} & options:
            self._drop([], cwd, {"staged"} if "--merge" in options else {"staged", "unstaged"})
        elif verb == "stash":
            action = _text(operands[0]) if operands else "push"
            if action in ("push", "save"):
                lost = {"staged"} if {"-S", "--staged"} & options else {"unstaged"}
                lost |= set() if {"-S", "--staged", "-k", "--keep-index"} & options else {"staged"}
                lost |= {"new", "folders"} if {"-u", "--include-untracked", "-a", "--all"} & options else set()
                lost |= {"ignored"} if {"-a", "--all"} & options else set()
                self._drop([*(operands[1:] if action == "push" else []), *after], cwd, lost)
        elif verb == "clean" and {"-f", "--force"} & options and not {"-n", "--dry-run", "-e", "--exclude"} & options:
            words = operands + after
            lost = {"ignored"} if "-X" in options else {"new", "ignored"} if "-x" in options else {"new"}
            self._drop(words or ["."], cwd, lost | ({"folders"} if words or "-d" in options else set()))
        elif verb == "rm" and not {"--cached", "-n", "--dry-run"} & options:
            for word in operands + after:
                if _PATHSPEC.search(word):
                    self._picks(found._replace(sure=True) for found in self._pathspecs([word], cwd))
                else:
                    self._target(word, cwd, existing=True, whole="-r" in options)
        elif verb == "mv" and not {"-n", "--dry-run"} & options:
            self._copy("mv", rest, texts, cwd)
        elif verb == "worktree" and operands and _text(operands[0]) == "remove":
            for word in operands[1:]:
                self._target(word, cwd, existing=True, whole=True)
        elif verb == "apply" and not {"--check", "--stat", "--cached", "--numstat", "--summary"} & options:
            files = [None if word == "-" else word for word in operands + after] or [stdin]
            self._patched(files, body, _option(rest, "-p") or ["1"], _checkout(cwd))
        elif verb == "rev-parse" and "--show-toplevel" in options:
            self.output = str(_checkout(cwd))
        elif verb in ("ls-files", "status", "diff", "show") or (
            verb == "grep" and {"-l", "--files-with-matches", "--name-only"} & options
        ):
            self._shows(verb, operands, after, options, cwd)

    def _shows(self, verb: str, operands: list[str], after: list[str], options: set[str], cwd: Path) -> None:
        """The files that Git names, or whose changes it prints."""
        words = after or [word for word in operands[verb == "grep":] if _PATHSPEC.search(word) or _WILD.search(word)
                          or os.path.exists(self._move(cwd, word) or "")]
        commits = {_text(word) for word in operands if after or word not in words}
        if verb == "show" and any(":" in commit for commit in commits):
            return  # what is in a file
        states: tuple[str, ...] = ()
        if verb == "status":
            states = ("staged", "unstaged", "new", "folders")
        elif verb == "diff" and commits <= {"HEAD", "@"}:
            cached = bool({"--cached", "--staged"} & options)
            states = ("staged",) if cached else ("staged", "unstaged") if commits else ("unstaged",)
        elif verb == "ls-files" and not {"-c", "--cached"} & options:
            ignored = ("ignored",) if "--exclude-standard" not in options else ()
            states = (*(("unstaged",) if {"-m", "--modified"} & options else ()),
                      *(("new", "folders", *ignored) if {"-o", "--others"} & options else ()))
        place = _checkout(cwd) if verb in ("diff", "show", "status") and not words else cwd
        self.output = self._list(found._replace(states=states) for found in self._pathspecs(words, place))

    def _switch(self, verb: str, operands: list[str], after: list[str], options: set[str], cwd: Path) -> None:
        """`git switch`, and `git checkout`, which switches branches and restores files."""
        there = bool(operands) and os.path.exists(self._move(cwd, operands[0]) or "")
        new = bool({"-b", "-B", "-c", "-C", "--orphan"} & options)
        branch = new or verb == "switch" or bool({"-d", "--detach"} & options)
        if branch or (not after and len(operands) < 2 and not there):
            if {"-f", "--force", "--discard-changes"} & options:
                if operands or not new:  # a new branch that starts here changes no file
                    self._drop([], cwd, {"staged", "unstaged"})
            elif operands and not branch and not _HOLE.search(operands[0]):
                self._restore(operands, "", cwd)  # a branch, or a file that is gone: Git is asked about it later
            return
        of_a_commit = bool(operands) and (bool(after) or not there) and len(operands + after) > 1
        self._restore((operands + after)[of_a_commit:], operands[0] if of_a_commit else "", cwd)

    def _restore(self, words: list[str], tree: str, cwd: Path) -> None:
        """Files that get the version from another commit or, without one, lose what is not staged."""
        if tree not in ("", "HEAD", "@"):
            for word in words:
                folder, name = _pathspec(word, cwd)
                place = self._move(folder, name)
                if _LEFT_OUT.match(word):
                    continue
                if _PATHSPEC.search(name):
                    self._picks(self._pathspecs([word], cwd))
                elif place is not None and not _WILD.search(name) and os.path.isdir(place):
                    self.out.within.add(place)
                else:
                    self._target(name, folder, existing=True, whole=True)
        self._drop(words, cwd, {"staged", "unstaged"} if tree else {"unstaged"})

    def _drop(self, words: list[str], cwd: Path, lost: set[str]) -> None:
        self._spend(_SEARCH)  # Git is asked about it later
        paths = tuple("." if _HOLE.search(word) else _text(word) for word in words)
        self.out.dropped.add(Dropped(cwd, paths, frozenset(lost)))

    def _pathspecs(self, words: list[str], cwd: Path) -> list[Found]:
        """The files that Git takes for these; its `*` stands for folders as well."""
        texts = [_text(word) for word in words]
        without = (*left_out(text[len(match[0]):] for text in texts if (match := _LEFT_OUT.match(text))), *_FILES)
        found = []
        for word, text in zip(words, texts):
            if _LEFT_OUT.match(text):
                continue
            if _WILD.search(word) or not _PATHSPEC.search(word):
                found += self._below([word], cwd, without)
                continue
            place, name = _pathspec(word, cwd)
            fits = either("-path", [f"./{name}", f"./{name.rstrip('/')}/*"]) if name else ()
            found.append(Found(place, tests=(*without, *fits, "-act")))
        return found or [Found(cwd, tests=(*without, "-act"))]


# Commands that run the command after them, and their options that take a value.
_WRAPPERS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D"}, "doas": {"-u", "-C"}, "nohup": set(), "command": set(),
    "builtin": set(), "exec": {"-a"}, "nice": {"-n"}, "ionice": {"-c", "-n"}, "setsid": set(),
    "stdbuf": {"-i", "-o", "-e"}, "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "env": {"-u", "--unset", "-C", "--chdir"}, "busybox": set(), "xargs": {"-n", "-P", "-L", "-d", "-s", "-a", "-E"},
}
# The same for programs out of a project: the words that may stand before the command, and whether one has to.
_RUNNERS = {
    "npx": (("exec",), False), "bunx": ((), False), "uvx": ((), False), "pnpm": (("exec", "dlx", "run"), False),
    "yarn": (("exec", "dlx", "run"), False), "npm": (("exec", "x"), True), "uv": (("run",), True),
    "poetry": (("run",), True), "pipx": (("run",), True), "pipenv": (("run",), True),
}
# Their options that take a value, and those that name the folder in which the command runs.
_RUNNER_VALUES = {"-p", "--package", "--python", "--with", "--with-requirements", "--with-editable", "--group", "--extra",
                  "--env-file", "--directory", "--project", "--spec", "--from", "-C", "--dir", "--cwd"}
_FOLDERS = {"env": ("-C", "--chdir"), "sudo": ("-D", "--chdir"), "uv": ("--directory",), "poetry": ("-C", "--directory"),
            "pnpm": ("-C", "--dir"), "yarn": ("--cwd",)}
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "pwsh", "powershell"})
_INTERPRETERS = re.compile(r"(python|pypy|node|deno|bun|ruby|perl|php|lua)[\d.]*$")
_REMOVALS = frozenset({"rm", "rmdir", "unlink", "shred", "truncate", "remove-item", "ri", "del", "erase", "rd",
                       "clear-content", "clc", "dos2unix", "unix2dos", "ed", "ex"})
# Every operand is written, removed or changed.
_ALL_OPERANDS = _REMOVALS | {"tee", "touch"}
_COPIES = frozenset({"cp", "mv", "install", "ln", "rsync", "scp", "copy-item", "copy", "cpi", "move-item", "move", "mi",
                     "rename-item", "ren", "rni"})
_MOVES = frozenset({"mv", "move-item", "move", "mi", "rename-item", "ren", "rni"})
_VALUE_OPTIONS = {
    "truncate": {"-s", "--size", "-r", "--reference"}, "touch": {"-d", "-t", "-r", "--date", "--reference"},
    "shred": {"-n", "-s"}, "install": {"-m", "-o", "-g"}, "cp": {"-S"}, "mv": {"-S"}, "ln": {"-S"},
    "rsync": {"-e", "--exclude", "--include", "--rsh", "--filter"}, "scp": {"-i", "-P", "-o", "-F"},
}
_AWK_VALUES = {"-i", "--include", "-F", "-v", "-f", "--file", "--field-separator", "--assign"}
_YQ_VALUES = {"-I", "--indent", "-o", "--output-format", "-p", "--input-format"}
_BRACES = {ord(ch): _LIVE[ch] for ch in "{,}"}
# The endings that ripgrep knows by a name that is not one of them, or by one of several.
_RG_TYPES = {
    "python": ("py", "pyi"), "py": ("py", "pyi"), "typescript": ("ts", "tsx", "cts", "mts"), "ts": ("ts", "tsx", "cts", "mts"),
    "js": ("js", "jsx", "cjs", "mjs", "vue"), "markdown": ("md", "mdx", "markdown"), "md": ("md", "mdx", "markdown"),
    "rust": ("rs",), "ruby": ("rb", "gemspec"), "kotlin": ("kt", "kts"), "csharp": ("cs",), "yaml": ("yaml", "yml"),
    "sh": ("sh", "bash", "zsh"), "css": ("css", "scss"), "html": ("html", "htm", "ejs"), "perl": ("pl", "pm"),
    "cpp": ("cpp", "cc", "cxx", "hpp", "hh", "h"), "c": ("c", "h"),
}
_GREP_NAMES = re.compile(r"-[a-zA-Z]*[lL]|--files|--name-only")  # it prints names, not lines
_GREP_VALUES = {"-e", "-f", "-m", "-A", "-B", "-C", "-g", "-t", "--include", "--exclude", "--exclude-dir", "--glob", "--type"}
# The option that names the output, for commands that otherwise only read.
_OUTPUT_OPTIONS = {
    "sort": ("-o", "--output"), "gcc": ("-o",), "cc": ("-o",), "clang": ("-o",), "pandoc": ("-o", "--output"),
    "openssl": ("-out",), "patch": ("-o", "--output"), "go": ("-o",), "rustc": ("-o",), "esbuild": ("--outfile",),
    "pip-compile": ("-o", "--output-file"), "openapi-typescript": ("-o", "--output"),
}
# Its short options without a value, which may stand in one word with the one that names the output, and that one.
_DOWNLOADS = {"curl": ("aBfgGijJkKlLnNOpqRsSvZ#0-9", "o"), "wget": ("bcdEFHkKLmnNpqrSvx46", "O")}
_POWERSHELL_WRITERS = frozenset({"set-content", "sc", "add-content", "ac", "out-file", "new-item", "ni", "export-csv",
                                 "export-clixml", "tee-object", "invoke-webrequest", "iwr"})
_POWERSHELL_SWITCHES = frozenset({"-append", "-asbytestream", "-confirm", "-directory", "-file", "-force", "-noclobber",
                                  "-nonewline", "-notypeinformation", "-passthru", "-recurse", "-relative", "-resolve",
                                  "-usebasicparsing", "-verbose", "-whatif"})
# Options that the commands which take files have in common.
_POWERSHELL_VALUES = {"-erroraction", "-ea", "-warningaction", "-wa", "-errorvariable", "-ev", "-outvariable", "-ov",
                      "-filter", "-include", "-exclude", "-credential", "-stream"}
_POWERSHELL_EACH = frozenset({"foreach-object", "foreach", "%", "where-object", "where", "?"})  # what comes in is `$_`
# How `find` writes what `Found` knows by one name, the tests that are always true and those without a value.
_FIND_NAMES = {"-wholename": "-path", "-iwholename": "-ipath", "-not": "!", "-or": "-o", "-delete": "-act", "-print0": "-print",
               "-ls": "-print"}
_FIND_ALWAYS = frozenset({"-true", "-depth", "-d", "-daystart", "-follow", "-mount", "-xdev", "-noleaf", "-warn", "-nowarn",
                          "-quit"})
_FIND_BARE = frozenset({"-readable", "-writable", "-executable", "-nouser", "-nogroup", "-false", ","})
_SEARCH = 1000  # what a question to the disk or to Git later on costs, in the steps of `_MAX_STEPS`


class _Formatter(NamedTuple):
    """A program that rewrites the files it is pointed at."""

    names: tuple[str, ...]  # of the files that it picks in a folder
    needed: tuple[str, ...] = ()  # the options of which one makes it write
    verbs: tuple[str, ...] = ()  # the words that say so where the program has more to offer
    valued: str = ""  # its short options that take a value


_PYTHON = ("*.py", "*.pyi", "*.ipynb")
_SCRIPTS = ("*.js", "*.jsx", "*.cjs", "*.mjs", "*.ts", "*.tsx", "*.cts", "*.mts", "*.vue", "*.svelte")
_STYLES = ("*.json", "*.json5", "*.jsonc", "*.css", "*.graphql")
_FORMATTERS = {
    "black": _Formatter(_PYTHON, valued="cltW"),
    "ruff": _Formatter(_PYTHON, verbs=("format", "check"), valued="o"),
    "isort": _Formatter(("*.py", "*.pyi"), valued="abfjlmopstw"),
    "autopep8": _Formatter(("*.py",), ("-i", "--in-place"), valued="jp"),
    "yapf": _Formatter(("*.py",), ("-i", "--in-place"), valued="el"),
    "gofmt": _Formatter(("*.go",), ("-w",), valued="r"),
    "rustfmt": _Formatter(("*.rs",)),
    "shfmt": _Formatter(("*.sh", "*.bash"), ("-w", "--write"), valued="i"),
    "clang-format": _Formatter(("*.c", "*.cc", "*.cpp", "*.h", "*.hpp"), ("-i",)),
    "eslint": _Formatter(_SCRIPTS, ("--fix",), valued="cfo"),
    "biome": _Formatter((*_SCRIPTS, *_STYLES), ("--write", "--fix", "--apply"), ("format", "check", "lint")),
    "prettier": _Formatter((*_SCRIPTS, *_STYLES, "*.scss", "*.less", "*.html", "*.md", "*.mdx", "*.yml", "*.yaml"),
                           ("--write", "-w")),
}
_ONLY_LOOKS = {"--check", "--diff", "--check-only", "--stdout", "--dry-run", "--emit", "--version", "-V", "--help", "-h", "-"}
_FORMATTER_LEAVES = ("--exclude", "--extend-exclude", "--force-exclude", "--skip", "--skip-glob", "--extend-skip",
                     "--extend-skip-glob", "--ignore-pattern")
_FORMATTER_VALUES = {*_FORMATTER_LEAVES, "--config", "--config-path", "--settings-path", "--ignore-path", "--include", "--src",
                     "--line-length", "--select", "--ignore", "--extend-select", "--target-version", "--parser", "--plugin",
                     "--stdin-filename", "--style", "--profile", "--per-file-ignores", "--output-file", "--output-format",
                     "--cache-dir", "--cache-location", "--rulesdir", "--rule", "--ext", "--format", "--edition", "-ln"}
# The short options of Git's commands that take a value, by command, and the long ones.
_GIT_VALUES = {"checkout": "bB", "switch": "cC", "stash": "m", "restore": "s", "clean": "e", "apply": "Cp", "ls-files": "xX",
               "grep": "ABCefm"}
_GIT_LONG_VALUES = {"--orphan", "--source", "--message", "--conflict", "--pathspec-from-file", "--directory", "--exclude"}
_PATHSPEC = re.compile(r"^:|[*?\[]")  # one that Git reads as a pattern, not the shell
_LEFT_OUT = re.compile(r":(?:[!^]|\(exclude\))")
_MAGIC = re.compile(r":(?:/|\(([a-z,]*)\))")  # what may stand before a path for Git, as in `:/src` or `:(top)src`
_FILES = ("!", "-type", "d")  # what a list of files never holds is a folder


def _positional(args: list[str]) -> dict[str, str]:
    """`$0` to `$9`, `$@` and `$*` for a script or a function that is given these."""
    all_of_them = _GAP.join(map(_text, args[1:]))
    return dict.fromkeys("0123456789", "") | dict(zip("0123456789", map(_text, args))) | {"@": all_of_them, "*": all_of_them}


def _runs(script: str) -> str:
    """The program that the first line of a script asks for."""
    words = script.partition("\n")[0][2:].split() if script.startswith("#!") else []
    names = [word.rpartition("/")[2] for word in words if not word.startswith("-")]
    return next((name for name in names if name != "env"), "sh")


def _pathspec(word: str, cwd: Path) -> tuple[Path, str]:
    """The folder from which Git sees a path, and the path."""
    match = _MAGIC.match(word)
    if match is None:
        return cwd, word
    return _checkout(cwd) if match[1] is None or "top" in match[1] else cwd, word[match.end():]


def _shown(word: str) -> str:
    """How a command that is given this folder names it, always with a folder in front."""
    text = _text(word)
    return text if text.startswith(("./", "/")) or text == "." else "./" + text


def _letters(texts: list[str], valued: str) -> tuple[str, set[str]]:
    """The letters of the short options, and those among their words that take the next word as a value."""
    letters, open_ended = "", set()
    for text in texts:
        if re.match("-[a-zA-Z]", text):
            for at, letter in enumerate(text[1:], 2):
                letters += letter
                if letter in valued:
                    open_ended |= {text} if at == len(text) else set()
                    break
    return letters, open_ended


def _cmdlet(args: list[str]) -> tuple[dict[str, str], list[str]]:
    """The options of a PowerShell command with their values, and its other words."""
    named, operands, at = {}, [], 0
    while at < len(args):
        option = _text(args[at]).lower()
        if not option.startswith("-") or option[1:2].isdigit():
            operands.append(args[at])
        elif option in _POWERSHELL_SWITCHES or at + 1 == len(args):
            named[option] = ""
        else:
            at += 1
            named[option] = args[at]
        at += 1
    return named, operands


def _is_option(text: str, names: Collection[str]) -> bool:
    """Whether this is one of them; the long ones of PowerShell are the same in upper and lower case."""
    return text in names or (len(text) > 2 and text.lower() in names)


def _operands(args: list[str], with_value: set[str]) -> list[str]:
    found, at, plain = [], 0, False
    while at < len(args):
        text = _text(args[at])
        if plain or text == "-" or not text.startswith("-"):
            found.append(args[at])
        elif text == "--":
            plain = True
        elif _is_option(text, with_value):
            at += 1
        at += 1
    return found


def _option(args: list[str], *names: str) -> list[str]:
    """The values given to an option, in any of the ways to write it."""
    found = []
    for at, word in enumerate(args):
        text = _text(word)
        head, has_value, value = word.partition("=")
        if _is_option(text, names):
            found += args[at + 1:at + 2]
        elif has_value and head in names:
            found.append(value)
        elif text[:2] in names:  # -ofile
            found.append(word[2:])
    return found


def _new_file(args: list[str], texts: list[str]) -> str:
    """Where `mktemp` puts its new file: in the temporary folder, or where a template says."""
    folder = os.environ.get("TMPDIR") or os.environ.get("TEMP") or "/tmp"
    template = _operands(args, {"-p", "--suffix"})
    folder = _text((_option(args, "-p", "--tmpdir") or [folder])[0])
    if template and not any(re.match(r"-[a-z]*[pt]|--tmpdir", text) for text in texts):
        return _text(template[0])
    return folder.rstrip("/") + "/" + (_text(template[0]) if template else "tmp.new")


def _names_in(folder: Path | None) -> list[str]:
    """What a folder holds now; one name that is not known where that cannot be read."""
    try:
        with os.scandir(folder or "") as entries:
            return [entry.name for entry in islice(entries, _MAX_MATCHES)]
    except OSError:
        return [""]


def _start_of(file: Path) -> str:
    try:
        with open(file, encoding="utf-8", errors="replace") as text:
            return text.read(_MAX_PATCH)
    except OSError:
        return ""


def _checkout(folder: Path) -> Path:
    """The top of the checkout that holds this folder."""
    return next((place for place in (folder, *folder.parents) if os.path.exists(place / ".git")), folder)


def _known_names(cwd: Path | None, powershell: bool) -> dict[str, str]:
    names = {name: os.environ[name] for name in ("HOME", "TMPDIR", "USER") if name in os.environ}
    if cwd is not None:
        names["PWD"] = str(cwd)
    if os.environ.get("SHELL", "").endswith("zsh"):
        names[_DEEP] = "on"
    if powershell:
        names = {name.lower(): value for name, value in names.items()} | {"null": "", "_": LISTED, "psitem": LISTED}
    return names


def writes(command: str, cwd: Path | None, *, powershell: bool = False) -> Writes:
    """What `command`, run in `cwd`, names as files it changes."""
    found = Writes()
    try:
        _Line(found, command[:_MAX_TEXT].translate(_RESERVED), cwd, _known_names(cwd, powershell), powershell).run()
    except (_Enough, RecursionError):
        pass
    return found
