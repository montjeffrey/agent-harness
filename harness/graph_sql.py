"""One node per SQL table, whichever file names it.

graphify reads SQL one file at a time. A file that uses a table it does not
create gets its own node for that table, with no source file, so one table can
be dozens of nodes: a lookup is ambiguous, or lists rows with no location.
`fold_references` puts those uses back on the node of the file that creates the
table. It works on the loaded graph and never writes to graph.json.

Two tables are the same only when schema and name both agree, with an
unqualified name taken as the default schema. Where the place a table is
created is not clear, nothing is guessed: the uses become one row that says
where the name appears.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from harness import graph_query

Node = dict[str, Any]

# PostgreSQL, SQL Server and SQLite put an unqualified name here.
_DEFAULT_SCHEMAS = frozenset(("public", "dbo", "main"))
# Sources of these edges sit on a table and often share its name.
_ATTACHED = frozenset(("indexes", "triggers"))
_QUOTES = str.maketrans("", "", "\"`[]")


def sql_name(text: str) -> str:
    """``text`` as `name` or `schema.name`: no quotes, lower case, default schema dropped."""
    parts = [p.strip() for p in text.strip().removesuffix("()").translate(_QUOTES).lower().split(".")]
    schema, name = (parts[-2] if len(parts) > 1 else ""), parts[-1]
    return name if not schema or schema in _DEFAULT_SCHEMAS else f"{schema}.{name}"


def bare_name(text: str) -> str:
    """The last part of a SQL name as typed: no schema, quotes or `()`, letter case kept."""
    return text.strip().removesuffix("()").translate(_QUOTES).rpartition(".")[2].strip()


def _is_sql(path: object) -> bool:
    return isinstance(path, str) and path.lower().endswith(".sql")


def _well_formed(nodes: object, edges: object) -> bool:
    return (
        isinstance(nodes, list) and isinstance(edges, list)
        and all(isinstance(n, dict) and isinstance(n.get("id"), str) for n in nodes)
        and all(isinstance(e, dict) and isinstance(e.get("source"), str) and isinstance(e.get("target"), str)
                for e in edges)
    )


def _series(path: str) -> str | None:
    """The folder whose files are one ordered run of migrations, or None.

    That is the file's own folder, or the one above it for tools that give
    each migration a numbered folder (`migrations/20250101_init/migration.sql`).
    """
    folder = path.replace("\\", "/").rpartition("/")[0]
    above, _, own = folder.rpartition("/")
    if above and own[:1].isdigit():
        folder = above
    return folder if any("migrat" in part for part in folder.lower().split("/")) else None


def _order(path: str) -> list[tuple[int, int | str]]:
    """Sorts `V2__x.sql` before `V10__x.sql`, and timestamps as they are."""
    return [(0, int(p)) if p.isdecimal() else (1, p) for p in re.split(r"([0-9]+)", path) if p]


def _current(created: list[Node]) -> Node | None:
    """The definition that stands for a table created more than once, or None when that is a guess.

    A test's copy gives way to the real one. A series of migrations in one
    folder is one database, where the newest file has the last word.
    """
    live = [n for n in created if not graph_query._is_secondary_path(n["source_file"])] or created
    if len(live) == 1:
        return live[0]
    series = {_series(n["source_file"]) for n in live}
    if len(series) == 1 and None not in series:
        return max(live, key=lambda n: (_order(n["source_file"]), n["id"]))
    return None


def _definitions(nodes: list[Node], edges: list[dict]) -> dict[tuple[str, bool], list[Node]]:
    """Tables and functions by name; the flag keeps a function apart from a table of that name."""
    attached = {e["source"] for e in edges if e.get("relation") in _ATTACHED}
    found: dict[tuple[str, bool], list[Node]] = defaultdict(list)
    for n in nodes:
        label, path = n.get("label"), n.get("source_file")
        if (_is_sql(path) and isinstance(label, str) and n.get("source_location")
                and n["id"] not in attached and not _is_sql(label)):
            found[sql_name(label), label.endswith("()")].append(n)
    return found


def _uses(nodes: list[Node], edges: list[dict]) -> dict[str, list[str]]:
    """Where each node without a source file is named, for those only SQL files name."""
    stubs = {
        n["id"] for n in nodes
        if not n.get("source_file") and not n.get("external") and isinstance(n.get("label"), str)
    }
    if not stubs:
        return {}
    places: dict[str, list[str]] = defaultdict(list)
    elsewhere: set[str] = set()
    for e in edges:
        for end in (e["source"], e["target"]):
            if end not in stubs:
                continue
            if _is_sql(e.get("source_file")):
                places[end].append(f"{e['source_file']}:{e.get('source_location') or '?'}")
            else:
                elsewhere.add(end)
    return {nid: found for nid, found in places.items() if nid not in elsewhere}


def _unlinked(nodes: list[Node], edges: list[dict], names: set[str]) -> set[str]:
    """Nodes with no place and no edge whose name another node already answers for."""
    linked = {e[end] for e in edges for end in ("source", "target")}
    return {
        n["id"] for n in nodes
        if n["id"] not in linked and not n.get("source_file") and not n.get("external")
        and isinstance(n.get("label"), str) and sql_name(n["label"]) in names
    }


def _distinct(edges: Iterable[dict]) -> list[dict]:
    """One edge per use: a file naming a table two ways now has the same edge twice."""
    kept: list[dict] = []
    seen: set[tuple] = set()
    for e in edges:
        if _is_sql(e.get("source_file")):
            use = (e["source"], e["target"], e.get("relation"), e["source_file"], e.get("source_location"))
            if use in seen:
                continue
            seen.add(use)
        kept.append(e)
    return kept


def _moved_edge(e: dict, moved: dict[str, str], older: dict[str, str]) -> dict:
    source, target = moved.get(e["source"], e["source"]), moved.get(e["target"], e["target"])
    if e.get("relation") != "contains":
        target = older.get(target, target)
    if source == e["source"] and target == e["target"]:
        return e
    return {**e, "source": source, "target": target}


def _named_in(places: Iterable[str]) -> str:
    first_by_file: dict[str, str] = {}
    for place in places:
        first_by_file.setdefault(place.rpartition(":")[0], place)
    first = first_by_file[min(first_by_file)]
    more = len(first_by_file) - 1
    return f"named in {first}" + (f" and {more} more file{'s' if more > 1 else ''}" if more else "")


def fold_references(g: Any) -> Any:
    """``g`` with every use of a SQL table on that table's own node; ``g`` itself when it has none.

    Adds to the nodes it keeps: `sql_name` on a table or function to look up,
    `superseded` on an older or test copy of one, `named_in` on the one row
    left for a name whose creation is not known, and `folded` with the ids a
    node now answers for.
    """
    edge_key = next((k for k in graph_query.EDGE_LIST_KEYS if isinstance(g, dict) and k in g), None)
    if edge_key is None or not _well_formed(g.get("nodes"), g[edge_key]):
        return g
    nodes, edges = g["nodes"], g[edge_key]
    created = _definitions(nodes, edges)
    uses = _uses(nodes, edges)
    if not created and not uses:
        return g

    notes: dict[str, dict[str, Any]] = {}
    moved: dict[str, str] = {}
    older: dict[str, str] = {}  # an earlier migration's definition: its uses move, the node stays
    current: dict[str, str] = {}  # tables only: no use is ever of a function
    for key, group in created.items():
        chosen = _current(group)
        for n in group:
            notes[n["id"]] = {"sql_name": key[0]} if chosen in (None, n) else {"superseded": True}
        if chosen is not None:
            if not key[1]:
                current[key[0]] = chosen["id"]
            older.update({
                n["id"]: chosen["id"] for n in group
                if n is not chosen and not graph_query._is_secondary_path(n["source_file"])
            })

    unresolved: dict[str, list[str]] = defaultdict(list)
    for n in nodes:
        if n["id"] in uses:
            name = sql_name(n["label"])
            if name in current:
                moved[n["id"]] = current[name]
            else:
                unresolved[name].append(n["id"])
    for ids in unresolved.values():
        moved.update(dict.fromkeys(ids[1:], ids[0]))
        notes[ids[0]] = {"named_in": _named_in(place for i in ids for place in uses[i])}

    dropped = moved.keys() | _unlinked(nodes, edges, {name for name, _ in created} | unresolved.keys())
    for old, new in moved.items():
        notes.setdefault(new, {}).setdefault("folded", []).append(old)
    return {
        **g,
        "nodes": [{**n, **notes[n["id"]]} if n["id"] in notes else n for n in nodes if n["id"] not in dropped],
        edge_key: _distinct(_moved_edge(e, moved, older) for e in edges),
    }
