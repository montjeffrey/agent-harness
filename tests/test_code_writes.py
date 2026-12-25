"""Which files a program given on the command line would change; it is never run."""

from __future__ import annotations

import time

import pytest

from harness.code_writes import Step, steps
from harness.shell_writes import LISTED, UNKNOWN


def _python(code: str, *argv: str) -> list[tuple[str, ...]]:
    return [tuple(step.args) for step in steps(code, True, ["-c", *argv])]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("open('a.txt', 'w').write('x')", ("truncate", "a.txt")),
        ("open('a.txt', mode='a')", ("truncate", "a.txt")),
        ("open('a.txt', 'r+')", ("truncate", "a.txt")),
        ("import io\nio.open('a.txt', 'wb')", ("truncate", "a.txt")),
        ("with open('a.txt', 'w') as f:\n    f.write('x')", ("truncate", "a.txt")),
        ("from pathlib import Path\nPath('a.txt').write_text('x')", ("truncate", "a.txt")),
        ("import pathlib\npathlib.Path('src', 'a.txt').write_bytes(b'')", ("truncate", "src/a.txt")),
        ("import pathlib as p\np.Path('src').joinpath('a.txt').touch()", ("touch", "src/a.txt")),
        ("from pathlib import Path as P\n(P('src') / 'a.txt').unlink()", ("rm", "src/a.txt")),
        ("Path('a.txt').open('w')", ("truncate", "a.txt")),
        ("p = 'a.txt'\ns = open(p).read()\nopen(p, 'w').write(s)", ("truncate", "a.txt")),
        ("base = 'src'\nopen(f'{base}/a.txt', 'w')", ("truncate", "src/a.txt")),
        ("base = 'src/'\nbase += 'a.txt'\nopen(base, 'w')", ("truncate", "src/a.txt")),
        ("import os\nopen(os.path.join('src', 'a.txt'), 'w')", ("truncate", "src/a.txt")),
        ("import os\nos.remove('a.txt')", ("rm", "a.txt")),
        ("import os as o\no.replace('a.txt', 'b.txt')", ("mv", "a.txt", "b.txt")),
        ("from shutil import copy\ncopy('a.txt', 'src')", ("cp", "a.txt", "src")),
        ("import shutil\nshutil.rmtree('src', ignore_errors=True)", ("rm", "-r", "src")),
        ("import shutil\nshutil.copytree('src', 'new', dirs_exist_ok=True)", ("cp", "-T", "src", "new")),
        ("Path('a.txt').rename('b.txt')", ("mv", "a.txt", "b.txt")),
        ("import sys\nopen(sys.argv[1], 'w')", ("truncate", "given.txt")),
        ("import sys\nfor name in sys.argv[1:]:\n    open(name, 'w')", ("truncate", "given.txt")),
        ("import subprocess\nsubprocess.run(['rm', 'a.txt'], check=True)", ("rm", "a.txt")),
        ("import os\nos.system('rm a.txt')", ("sh", "-c", "rm a.txt")),
        ("def save(p, text='x'):\n    with open(p, 'w') as f:\n        f.write(text)\nsave('a.txt')", ("truncate", "a.txt")),
        ("def name():\n    return 'a.txt'\nopen(name(), 'w')", ("truncate", "a.txt")),
        ("def again(n):\n    return again(n)\nagain(1)\nopen('a.txt', 'w')", ("truncate", "a.txt")),
        ("p = 'a.txt'\ndef use(p):\n    q = p\nuse('b.txt')\nopen(p, 'w')", ("truncate", "a.txt")),
        ("if input():\n    pass\nelse:\n    open('a.txt', 'w')", ("truncate", "a.txt")),
        ("try:\n    pass\nfinally:\n    open('a.txt', 'w')", ("truncate", "a.txt")),
        ("[open(n, 'w') for n in ('a.txt',)]", ("truncate", "a.txt")),
        ("if (p := 'a.txt'):\n    open(p, 'w')", ("truncate", "a.txt")),
        ("open('src/' + str(1 + 1) + '.txt', 'w')", ("truncate", f"src/{UNKNOWN}.txt")),
    ],
)
def test_python_that_changes_a_file_names_it(code: str, expected: tuple[str, ...]) -> None:
    assert _python(code, "given.txt") == [expected]


def test_python_loops_name_every_file() -> None:
    edits = "edits = {'a.txt': 'x', 'b.txt': 'y'}\nfor name, text in edits.items():\n    open(name, 'w').write(text)"
    pairs = "for name, text in [('a.txt', 1), ('b.txt', 2)]:\n    open(name, 'w')"
    words = "for name in 'a.txt b.txt'.split():\n    open(name, 'w')"
    lines = "for name in '''a.txt\nb.txt'''.splitlines():\n    open(name, 'w')"
    parts = "for name in 'a.txt,b.txt'.split(','):\n    open(name, 'w')"
    expected = [("truncate", "a.txt"), ("truncate", "b.txt")]
    for code in (edits, pairs, words, lines, parts):
        assert _python(code) == expected, code


def test_python_that_takes_names_from_another_command_says_so() -> None:
    code = "import subprocess\nfor p in subprocess.check_output(['git', 'ls-files'], text=True).split():\n    open(p, 'w')"
    assert _python(code) == [("git", "ls-files"), ("truncate", LISTED)]


@pytest.mark.parametrize(
    ("code", "pattern"),
    [
        ("import glob\nfor p in glob.glob('src/*.py'):\n    open(p, 'w')", "src/*.py"),
        ("import glob\nfor p in glob.glob('src/**/*.py'):\n    open(p, 'w')", "src/*/*.py"),
        ("import glob\nfor p in glob.iglob('src/**/*.py', recursive=True):\n    open(p, 'w')", "src/**/*.py"),
        ("for p in Path('src').glob('*.py'):\n    p.write_text('x')", "src/*.py"),
        ("for p in sorted(Path('src').rglob('*.py')):\n    p.write_text('x')", "src/**/*.py"),
        ("for p in Path('.').iterdir():\n    p.write_text('x')", "*"),
    ],
)
def test_python_that_takes_names_from_a_pattern_says_which(code: str, pattern: str) -> None:
    asked: list[str] = []
    assert [step.args for step in steps(code, True, [], lambda one: asked.append(one) or LISTED)] == [["truncate", LISTED]]
    assert asked == [pattern]


def test_what_python_makes_of_such_a_name_is_not_known() -> None:
    code = "import shutil\nfor p in Path('src').glob('*'):\n    shutil.copy(p, Path('old') / p.name)\n    (p.parent / 'x').touch()"
    mark = "\ue101"
    assert [step.args for step in steps(code, True, [], lambda _: mark)] == [["cp", mark, f"old/{UNKNOWN}"], ["touch", f"{UNKNOWN}/x"]]


def test_python_that_changes_folder_is_followed() -> None:
    assert steps("import os\nos.chdir('src')\nopen('a.txt', 'w')", True, []) == [
        Step(["cd", "src"]), Step(["truncate", "a.txt"])
    ]
    assert steps("import subprocess\nsubprocess.run(['rm', 'a.txt'], cwd='src')", True, []) == [Step(["rm", "a.txt"], "src")]


@pytest.mark.parametrize(
    "code",
    [
        "print(open('a.txt').read())",
        "open('a.txt', 'rb')",
        "open('a.txt', encoding='utf-8')",
        "print('a.txt', 'w')",
        "'a.txt'.replace('a', 'b')",
        "from pathlib import Path\nprint(Path('a.txt').read_text().replace('a', 'b'))",
        "import webbrowser\nwebbrowser.open('https://example.test')",
        "import json, sys\nprint(json.load(sys.stdin)['a'])",
        "print(\"open('a.txt', 'w')\")",
        "# open('a.txt', 'w')",
        "def save(p):\n    open(p, 'w')",
        "",
        "this is not Python (",
        "x = 1\n\0",
        "import os, subprocess\nos.chdir\nsubprocess.run\nPath",
    ],
)
def test_python_that_only_reads_names_nothing(code: str) -> None:
    assert _python(code) == []


@pytest.mark.parametrize("code", ["subprocess.run([])", "os.remove()", "Path().unlink()", "os.rename('a')", "open()", "''[0]", "[][3]", "{}['x']"])
def test_a_call_without_its_arguments_does_not_raise(code: str) -> None:
    _python("import os, subprocess\n" + code)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("require('fs').writeFileSync('a.txt', 'x')", ("truncate", "a.txt")),
        ("const p = 'a.txt'; fs.writeFileSync(p, s)", ("truncate", "a.txt")),
        ("await fs.promises.appendFile(`a.txt`, s)", ("truncate", "a.txt")),
        ("fs.writeFileSync(`src/${name}.txt`, s)", ("truncate", f"src/{UNKNOWN}.txt")),
        ("fs.writeFileSync('src/' + name, s)", ("truncate", f"src/{UNKNOWN}")),
        ("const p = 'a.txt'; fs.writeFileSync(p + '.bak', s)", ("truncate", f"a.txt{UNKNOWN}")),
        ("const p = 'a.txt'; fs.writeFileSync(p.replace('a', 'b'), s)", ("truncate", UNKNOWN)),
        ("$d = 'src/'; file_put_contents('src/' . $name, $s);", ("truncate", f"src/{UNKNOWN}")),
        ("fs.renameSync('a.txt', \"b.txt\")", ("mv", "a.txt", "b.txt")),
        ("fs.unlink('a.txt', () => {})", ("rm", "a.txt")),
        ("require('child_process').execSync('rm a.txt')", ("sh", "-c", "rm a.txt")),
        ("File.write('a.txt', s)", ("truncate", "a.txt")),
        ("FileUtils.rm_rf('src')", ("rm", "-r", "src")),
        ("file_put_contents('a.txt', $s);", ("truncate", "a.txt")),
    ],
)
def test_the_usual_calls_of_other_languages_are_found(code: str, expected: tuple[str, ...]) -> None:
    assert [tuple(step.args) for step in steps(code, False, [])] == [expected]


def test_a_variable_holds_what_was_put_in_it_last() -> None:
    code = "let p = 'a.txt'; fs.unlinkSync(p); p = 'b.txt'; fs.unlinkSync(p); p = q; fs.unlinkSync(p)"
    assert [step.args for step in steps(code, False, [])] == [["rm", "a.txt"], ["rm", "b.txt"], ["rm", UNKNOWN]]


@pytest.mark.parametrize("code", ["console.log(require('fs').readFileSync('a.txt'))", "/a/.exec(s)", "x = 'write'", ""])
def test_other_languages_that_only_read_name_no_file(code: str) -> None:
    assert not [step for step in steps(code, False, []) if step.args[0] != "sh"]


@pytest.mark.parametrize(
    "code",
    [
        "x = 'a' * 10\n" + "x = x + x\n" * 200 + "open(x, 'w')",
        "x = [1]\n" + "x = x + x\n" * 200,
        "for a in range(9):\n for b in range(9):\n  pass\n" * 2000,
        "x = " + "[" * 500 + "]" * 500,
        "x = " + "(" * 90 + "1" + ")" * 90,
        "def f(n):\n    return f(n) + f(n)\nf(1)",
        "x = [[1, 2, 3, 4, 5, 6, 7, 8, 9]] * 1\n" + "".join(f"for a{i} in [1, 2, 3, 4, 5, 6, 7, 8]:\n" + " " * (i + 1) for i in range(12)) + "pass",
        "+".join(["1"] * 20_000),
    ],
)
def test_no_program_text_takes_long(code: str) -> None:
    began = time.monotonic()
    steps(code, True, [])
    assert time.monotonic() - began < 5
