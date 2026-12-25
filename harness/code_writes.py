"""What program text on a command line writes: `python3 -c`, `node -e` or a heredoc.

The text is not run. Python is followed through its syntax tree, in order and
with the values it states itself. In Node, Ruby and PHP only the usual calls
are found, with a name written out or held by a variable. Each write is given
back as the shell command that does the same, so that `shell_writes` judges
both by one set of rules.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Callable
from typing import NamedTuple

from harness.shell_writes import LISTED, OF_LIST, UNKNOWN

_MAX_DEPTH = 6
_MAX_STEPS = 20_000  # expressions looked at, loops included
_MAX_TEXT = 200_000

Value = str | list | dict


class Step(NamedTuple):
    args: list[str]  # a command and its words
    cwd: str | None = None  # where it runs, if not where the program does


# Functions that change files, by what does the same in a shell.
_FUNCTIONS = {
    "os.remove": "rm", "os.unlink": "rm", "os.rmdir": "rm", "shutil.rmtree": "rm -r", "os.rename": "mv",
    "os.replace": "mv", "shutil.move": "mv", "shutil.copy": "cp", "shutil.copy2": "cp", "shutil.copyfile": "cp",
    "shutil.copytree": "cp -T", "os.symlink": "ln", "os.link": "ln", "os.truncate": "truncate", "os.chdir": "cd",
}
_METHODS = {"write_text": "truncate", "write_bytes": "truncate", "touch": "touch", "unlink": "rm", "rmdir": "rm",
            "rename": "mv", "replace": "mv"}
_SAME_PATH = frozenset({"str", "os.fspath", "os.path.abspath", "os.path.realpath", "os.path.normpath", "sorted", "list",
                        "tuple", "set", "reversed", "iter"})
# Methods of text or of an object that hand on the names in it as they are.
_SAME_NAMES = frozenset({"split", "splitlines", "strip", "rstrip", "lstrip", "decode", "read", "readlines", "communicate",
                         "relative_to"})
_RUNS = frozenset({"subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output",
                   "subprocess.Popen", "subprocess.getoutput", "os.system", "os.popen"})


def steps(code: str, python: bool, argv: list[str], listed: Callable[[str], str] = lambda pattern: LISTED) -> list[Step]:
    """What the text writes, in the order in which it would.

    ``listed`` gives the word that stands for a file which fits a pattern; `**` in that stands for any folders.
    """
    if not python:
        return _calls(code)
    program = _Program(argv, listed)
    try:
        program.run(ast.parse(code).body)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        pass  # not Python, or nested too deep: what was found up to there counts
    return program.steps


def _join(first: str, *rest: Value) -> str:
    for part in map(_name, rest):
        first = part if os.path.isabs(part) or first in ("", ".") else first.rstrip("/") + "/" + part
    return first


def _name(value: Value) -> str:
    return value if isinstance(value, str) else UNKNOWN


class _Program:
    def __init__(self, argv: list[str], listed: Callable[[str], str]) -> None:
        self.steps: list[Step] = []
        self.listed, self.folder = listed, "."
        self.names: dict[str, Value] = {}
        self.imported = {"pathlib": "pathlib", "sys": "sys", "Path": "pathlib.Path"}
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self.argv, self.returned = argv, UNKNOWN
        self.depth, self.left = 0, _MAX_STEPS

    def run(self, body: list[ast.stmt]) -> None:
        for node in body:
            match node:
                case ast.Import(names=names):
                    for one in names:
                        top = one.name.partition(".")[0]
                        self.imported[one.asname or top] = one.name if one.asname else top
                case ast.ImportFrom(module=module, names=names):
                    for one in names:
                        self.imported[one.asname or one.name] = f"{module}.{one.name}"
                case ast.FunctionDef() | ast.AsyncFunctionDef():
                    self.functions[node.name] = node
                case ast.Assign(targets=targets, value=value):
                    found = self.value(value)
                    for target in targets:
                        self.bind(target, found)
                case ast.AnnAssign(target=target, value=ast.expr() as value):
                    self.bind(target, self.value(value))
                case ast.AugAssign(target=target, op=op, value=value):
                    self.bind(target, self.value(ast.BinOp(target, op, value)))
                case ast.For(target=target, iter=several) | ast.AsyncFor(target=target, iter=several):
                    for one in self.each(self.value(several)):
                        self.bind(target, one)
                        self.run(node.body)
                    self.run(node.orelse)
                case ast.If(test=test) | ast.While(test=test):
                    self.value(test)
                    self.run(node.body)
                    self.run(node.orelse)
                case ast.With(items=items) | ast.AsyncWith(items=items):
                    for item in items:
                        found = self.value(item.context_expr)
                        if item.optional_vars is not None:
                            self.bind(item.optional_vars, found)
                    self.run(node.body)
                case ast.Try():
                    self.run([*node.body, *(line for one in node.handlers for line in one.body), *node.orelse, *node.finalbody])
                case ast.Return(value=ast.expr() as value):
                    self.returned = self.value(value)
                case ast.Expr(value=value):
                    self.value(value)

    def bind(self, target: ast.expr, value: Value) -> None:
        if isinstance(target, ast.Name):
            self.names[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            parts = value if isinstance(value, list) and len(value) == len(target.elts) else [UNKNOWN] * len(target.elts)
            for one, part in zip(target.elts, parts):
                self.bind(one, part)

    def each(self, value: Value) -> list[Value]:
        if isinstance(value, str):
            return [value if OF_LIST.search(value) else UNKNOWN]
        return list(value)

    def value(self, node: ast.expr) -> Value:
        """What an expression stands for, with the writes in it noted."""
        self.left -= 1
        if self.left < 0:
            raise ValueError("more text than is worth following")
        match node:
            case ast.Constant(value=value):
                return str(value)
            case ast.Name(id=name):
                return self.names.get(name, UNKNOWN)
            case ast.List(elts=parts) | ast.Tuple(elts=parts) | ast.Set(elts=parts):
                return [self.value(part) for part in parts]
            case ast.Dict(keys=keys, values=values):
                return {_name(self.value(key)): self.value(value) for key, value in zip(keys, values) if key is not None}
            case ast.JoinedStr(values=parts):
                return "".join(_name(self.value(part)) for part in parts)
            case ast.FormattedValue(value=inner) | ast.Await(value=inner) | ast.Starred(value=inner):
                return self.value(inner)
            case ast.NamedExpr(target=target, value=inner):
                self.bind(target, found := self.value(inner))
                return found
            case ast.BinOp(left=left, op=op, right=right):
                first, second = self.value(left), self.value(right)
                if isinstance(op, ast.Add) and isinstance(first, list) and isinstance(second, list):
                    self.left -= len(first) + len(second)
                    return first + second
                number = any(isinstance(side, ast.Constant) and not isinstance(side.value, str) for side in (left, right))
                if isinstance(op, ast.Add) and not number:
                    text = _name(first) + _name(second)
                    return text if len(text) <= _MAX_TEXT else UNKNOWN
                return _join(_name(first), second) if isinstance(op, ast.Div) else UNKNOWN
            case ast.BoolOp(values=parts) | ast.Compare(comparators=parts):
                return [self.value(part) for part in parts][0]
            case ast.IfExp(body=body, orelse=orelse):
                self.value(orelse)
                return self.value(body)
            case ast.ListComp(elt=one) | ast.SetComp(elt=one) | ast.GeneratorExp(elt=one):
                return self.several(one, node.generators)
            case ast.Subscript(value=whole, slice=at):
                return self.part(self.value(whole), at)
            case ast.Attribute():
                return self.attribute(node)
            case ast.Call():
                return self.call(node)
        return UNKNOWN

    def several(self, one: ast.expr, loops: list[ast.comprehension]) -> list[Value]:
        if not loops:
            return [self.value(one)]
        found = []
        for value in self.each(self.value(loops[0].iter)):
            self.bind(loops[0].target, value)
            for test in loops[0].ifs:
                self.value(test)
            found += self.several(one, loops[1:])
        return found

    def part(self, whole: Value, at: ast.expr) -> Value:
        try:
            if isinstance(whole, list):
                return _picked(whole, at)
            if isinstance(whole, dict):
                return whole[_name(self.value(at))]
        except (IndexError, KeyError, TypeError, ValueError):
            pass
        return whole if isinstance(whole, str) and OF_LIST.fullmatch(whole) else UNKNOWN

    def attribute(self, node: ast.Attribute) -> Value:
        if self.dotted(node) == "sys.argv":
            return list(self.argv)
        whole = self.value(node.value)
        if not isinstance(whole, str) or whole == UNKNOWN:
            return UNKNOWN
        folder, slash, last = whole.rpartition("/")
        stem = last.rpartition(".")[0] or last
        known = {"parent": folder or (slash or "."), "name": last, "stem": stem, "suffix": last[len(stem):], "path": whole}
        if OF_LIST.fullmatch(whole):  # one of the files in a list, or what holds it
            return UNKNOWN if node.attr in known and node.attr != "path" else whole
        return known.get(node.attr, UNKNOWN)

    def dotted(self, node: ast.expr) -> str:
        """The full name of an imported or built-in function; empty for anything else."""
        if isinstance(node, ast.Name):
            return "" if node.id in self.names else self.imported.get(node.id, node.id)
        if isinstance(node, ast.Attribute) and (owner := self.dotted(node.value)):
            return f"{owner}.{node.attr}"
        return ""

    def call(self, node: ast.Call) -> Value:
        name = self.dotted(node.func)
        owner = self.value(node.func.value) if isinstance(node.func, ast.Attribute) else UNKNOWN
        args = [self.value(arg) for arg in node.args]
        named = {one.arg: self.value(one.value) for one in node.keywords if one.arg}
        if name in self.functions:
            return self.follow(self.functions[name], args, named)
        if name in _FUNCTIONS:
            command = _FUNCTIONS[name].split()
            if command == ["cd"] and args:
                self.folder = _join(self.folder, args[0])
            self.steps.append(Step([*command, *map(_name, args[:2 if command[0] in ("mv", "cp", "ln") else 1])]))
        elif name in _RUNS and args:
            return self.command(args[0], named)
        elif name.rpartition(".")[2] == "open" and args and owner == UNKNOWN:
            return self.opened(args[0], named.get("mode", args[1] if len(args) > 1 else "r"))
        elif name in ("pathlib.Path", "pathlib.PurePath", "os.path.join"):
            return _join(_name(args[0]), *args[1:]) if args else "."
        elif name in ("os.path.expanduser", "os.path.dirname") and args:
            text = _name(args[0])
            return os.path.expanduser(text) if name.endswith("user") else os.path.dirname(text)
        elif name in ("os.getcwd", "pathlib.Path.cwd"):
            return "."
        elif name in _SAME_PATH and args:
            return args[0]
        elif name == "enumerate" and args:
            return [[UNKNOWN, one] for one in self.each(args[0])]
        elif name in ("map", "filter") and len(args) > 1:
            return args[1]
        elif name in ("glob.glob", "glob.iglob") and args:
            pattern = _name(args[0])
            return self.picked(pattern if named.get("recursive") == "True" else re.sub(r"\*\*+", "*", pattern))
        elif name == "os.walk" and args:
            return [[_name(args[0]), LISTED, LISTED]]
        elif name in ("os.listdir", "os.scandir"):
            return _join(_name(args[0]) if args else ".", LISTED) if name.endswith("scandir") else LISTED
        elif isinstance(node.func, ast.Attribute):
            return self.method(node.func.attr, owner, args, named)
        return UNKNOWN

    def method(self, name: str, owner: Value, args: list[Value], named: dict[str, Value]) -> Value:
        if isinstance(owner, dict):
            return {"items": [[key, value] for key, value in owner.items()], "values": list(owner.values())}.get(name, owner)
        if not isinstance(owner, str) or owner == UNKNOWN:
            return UNKNOWN
        if name in _METHODS and not (name == "replace" and len(args) != 1):
            self.steps.append(Step([_METHODS[name], owner, *(map(_name, args[:1]) if _METHODS[name] == "mv" else ())]))
        elif name == "open":
            return self.opened(owner, named.get("mode", args[0] if args else "r"))
        elif name in ("joinpath", "with_name"):
            folder = UNKNOWN if OF_LIST.fullmatch(owner) else owner.rpartition("/")[0]
            return _join(owner if name == "joinpath" else folder, *args)
        elif name in ("resolve", "absolute", "expanduser", "as_posix"):
            return os.path.expanduser(owner) if name == "expanduser" else owner
        elif name in ("glob", "rglob", "iterdir"):
            pattern = _name(args[0]) if args and name != "iterdir" else "*"
            return self.picked(_join(owner, "**/" + pattern if name == "rglob" else pattern))
        elif name == "with_suffix":
            return UNKNOWN
        elif name in ("split", "splitlines") and UNKNOWN not in owner and not OF_LIST.search(owner):
            separator = _name(args[0]) if args and name == "split" else "None"
            found = owner.splitlines() if name == "splitlines" else owner.split(None if separator in ("None", "") else separator)
            self.left -= len(found)
            return found
        return owner if name in _SAME_NAMES and OF_LIST.fullmatch(owner) else UNKNOWN

    def picked(self, pattern: str) -> str:
        return self.listed(_join(self.folder, pattern))

    def opened(self, path: Value, mode: Value) -> Value:
        if re.fullmatch(r"[rbtU]*[wax+][wax+rbt]*(:\w+)?", _name(mode)):
            self.steps.append(Step(["truncate", _name(path)]))
        return UNKNOWN

    def command(self, args: Value, named: dict[str, Value]) -> Value:
        words = [_name(one) for one in args] if isinstance(args, list) else ["sh", "-c", _name(args)]
        where = named.get("cwd")
        self.steps.append(Step(words, None if where is None or where == "None" else _name(where)))
        return LISTED

    def follow(self, function: ast.FunctionDef | ast.AsyncFunctionDef, args: list[Value], named: dict[str, Value]) -> Value:
        """A function of the program itself, with the values of this call."""
        if self.depth >= _MAX_DEPTH:
            return UNKNOWN
        spec = function.args
        params = [one.arg for one in (*spec.posonlyargs, *spec.args)]
        defaults = zip(params[len(params) - len(spec.defaults):], map(self.value, spec.defaults))
        outer, self.returned = self.names, UNKNOWN
        self.names = {**outer, **dict.fromkeys(params, UNKNOWN), **dict(defaults), **dict(zip(params, args)), **named}
        self.depth += 1
        self.run(function.body)
        self.depth -= 1
        self.names = outer
        return self.returned


def _picked(whole: list[Value], at: ast.expr) -> Value:
    """What `[1]` or `[1:]` takes from a list; a place that is not written out raises."""
    if isinstance(at, ast.Slice):
        ends = [None if end is None else int(ast.literal_eval(end)) for end in (at.lower, at.upper)]
        return whole[slice(*ends)]
    return whole[int(ast.literal_eval(at))]


# The usual calls elsewhere: Node, Ruby and PHP, with a name written out or held by a variable. The last group says
# that it goes on, as in `folder + name` or `name.replace(...)`.
_ARGUMENT = r"""(?:'([^'\n]*)'|"([^"\n]*)"|`([^`]*)`|(\$?\w+))[ \t]*([+.\[(?])?"""
_CALL = re.compile(
    r"\b(write(?:Text)?File|appendFile|createWriteStream|unlink|rm|rmdir|rename|copyFile|truncate|file_put_contents"
    r"|(?:File|IO)\.(?:write|delete|rename)|FileUtils\.(?:rm|rm_rf|rm_r|mv|cp)|exec)(?:Sync)?"
    rf"\(\s*{_ARGUMENT}(?:\s*,\s*{_ARGUMENT})?"
)
_VARIABLE = re.compile(r"(?<![\w$])(\$?\w++)\s*=\s*" + _ARGUMENT)


def _calls(code: str) -> list[Step]:
    names: dict[str, str] = {}

    def named(groups: tuple[str | None, ...]) -> str:
        single, double, template, variable, more = groups
        text = names.get(variable, UNKNOWN) if variable else single or double or template or ""
        if more:  # the start of a name, or what a method makes of it
            text = text + UNKNOWN if more == "+" or (more == "." and not variable) else UNKNOWN
        return re.sub(r"\$\{[^}]*\}", UNKNOWN, text)

    found = []
    for match in sorted([*_VARIABLE.finditer(code), *_CALL.finditer(code)], key=lambda match: match.start()):
        if match.re is _VARIABLE:
            names[match[1]] = named(match.groups()[1:])
            continue
        name = match[1].rpartition(".")[2].lower()
        first, second = named(match.groups()[1:6]), named(match.groups()[6:])
        if name == "exec":
            found.append(Step(["sh", "-c", first]))
        elif name in ("rename", "mv", "copyfile", "cp"):
            found.append(Step(["cp" if name.startswith("c") else "mv", first, second]))
        else:
            command = ["rm", "-r"] if name.startswith("rm") else ["rm"] if name.startswith(("unlink", "delete")) else ["truncate"]
            found.append(Step([*command, first]))
    return found
