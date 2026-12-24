"""graphify parses `.sql` files only when `tree_sitter_sql` is installed, and
otherwise leaves them out of the graph with one line in its own output. The
`graph` extra therefore has to bring the parser, the install advice has to name
it, and the doctor has to say when it is missing.
"""

from __future__ import annotations

import re
import tomllib
import types
from pathlib import Path

import pytest

from harness import doctor, graph_refresh

REPO_ROOT = Path(__file__).resolve().parent.parent

# An install command that names graphify without the parser.
_BARE_INSTALL = re.compile(
    r"(?:pip install|inject agent-harness-kit)(?:\s+-\S+)*\s+\\?[\"']?graphifyy(?!\[sql\])"
)


def _importable(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    monkeypatch.setattr(
        doctor.importlib.util, "find_spec",
        lambda name, *_: types.SimpleNamespace() if name in names else None,
    )


def test_the_graph_extra_brings_the_sql_parser() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    (requirement,) = data["project"]["optional-dependencies"]["graph"]
    assert requirement.startswith("graphifyy[sql]")


def test_doctor_passes_when_graphify_and_the_sql_parser_are_installed(monkeypatch) -> None:
    _importable(monkeypatch, "graphify", "tree_sitter_sql")

    result = doctor.check_graphify()

    assert (result.level, result.name) == ("PASS", "graphify")
    assert "SQL parser" in result.detail


def test_doctor_warns_when_only_the_sql_parser_is_missing(monkeypatch) -> None:
    _importable(monkeypatch, "graphify")

    result = doctor.check_graphify()

    assert (result.level, result.name) == ("WARN", "graphify")
    assert ".sql files are left out of the graph" in result.detail
    assert "pip install tree-sitter-sql" in result.detail
    # Not `graphifyy[sql]`: pipx inject does nothing for a package the
    # environment already has, and here graphify is already there.
    assert "pipx inject agent-harness-kit tree-sitter-sql" in result.detail
    assert "graph extra" in result.detail


def test_doctor_advice_for_a_missing_graphify_includes_the_sql_parser(monkeypatch) -> None:
    _importable(monkeypatch)

    result = doctor.check_graphify()

    assert (result.level, result.name) == ("WARN", "graphify")
    assert 'pip install "graphifyy[sql]"' in result.detail


def test_a_broken_sql_parser_lookup_is_a_warning_not_a_crash(monkeypatch) -> None:
    def find_spec(name, *_):
        if name == "graphify":
            return types.SimpleNamespace()
        raise ValueError("tree_sitter_sql.__spec__ is None")

    monkeypatch.setattr(doctor.importlib.util, "find_spec", find_spec)

    assert doctor.check_graphify().level == "WARN"


def test_refresh_without_graphify_names_the_sql_parser(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        graph_refresh, "detect_graphify",
        lambda: graph_refresh.GraphifyStatus(available=False, version=None, error="missing"),
    )

    with pytest.raises(SystemExit) as stopped:
        graph_refresh.refresh(tmp_path, graph_refresh.AUTO_BACKEND, full=False)

    message = str(stopped.value)
    assert 'pip install "graphifyy[sql]"' in message
    assert 'pipx inject agent-harness-kit "graphifyy[sql]"' in message


@pytest.mark.parametrize("line", [
    "pip install graphifyy",
    'pip install \\"graphifyy\\"',
    "pip install -U graphifyy",
    "pipx inject agent-harness-kit graphifyy",
])
def test_the_advice_scan_recognises_a_bare_install(line: str) -> None:
    assert _BARE_INSTALL.search(line)
    assert not _BARE_INSTALL.search(line.replace("graphifyy", "graphifyy[sql]"))


def test_no_install_advice_leaves_the_sql_parser_out() -> None:
    sources = [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "harness").rglob("*.py"))]

    bare = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{number}"
        for path in sources
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _BARE_INSTALL.search(line)
    ]

    assert bare == []
