"""Query a graphify graph.json without loading it whole into an agent context.

Usage:
    python graph_query.py find <term>            # search node labels/files
    python graph_query.py node <id>               # node details + direct edges
    python graph_query.py callers <id> [depth]    # who depends on this (default 1)
    python graph_query.py callees <id> [depth]    # what this depends on (default 1)
    python graph_query.py impact <id>             # transitive dependents (blast radius)
    python graph_query.py file <path-fragment>    # nodes defined in matching files
    python graph_query.py community <name-frag>   # nodes in matching communities
    python graph_query.py search <text>            # semantic search (needs [semantic] extra)

Options:
    --graph PATH   explicit path to graph.json (skips auto-discovery)

By default the graph is located by walking up from the current working
directory looking for a `graphify-out/graph.json`. Complements graphify's
own CLI: `python -m graphify explain "X"` and `python -m graphify path "A" "B"`.
Refresh the graph with graph_refresh.py.

`search` is a ChromaDB-backed semantic query over node text and requires the
optional `[semantic]` extra (`python -m pip install -e ".[semantic]"` from this
checkout) plus an
explicit index build/refresh via graph_refresh.py -- it never builds an
index implicitly on first use.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

from harness.graph_location import find_graph_in_repo

MAX_ROWS = 60
# Lookups are ranked best-first, so fewer rows answer them; a traversal is a
# set with no best row and keeps MAX_ROWS.
FIND_ROWS = 25

# Commands accepted by both the CLI (`argparse` choices) and the library-safe
# `query()` entry point -- kept as one tuple so the two surfaces can never
# drift apart.
VALID_COMMANDS = ("find", "node", "callers", "callees", "impact", "file", "community", "search")


class GraphIndex(NamedTuple):
    nodes: dict[str, dict]
    out_edges: dict[str, list[dict]]
    in_edges: dict[str, list[dict]]


_NO_SYMBOL_INDEX = object()

def _no_graph_message(current: Path) -> str:
    """Shared "graph.json not found" text for both `find_graph_path` (CLI,
    SystemExit) and `query` (library, FileNotFoundError) -- one copy so the
    two surfaces can never drift apart on wording."""
    refresh = Path(__file__).resolve().parent / "graph_refresh.py"
    return (
        f"graph.json not found under {current} or any parent directory.\n"
        f'Build one:  python "{refresh}" "{current}" --full\n'
        "Or pass --graph PATH to an existing graph.json."
    )


def find_graph_path(start: Path | None = None) -> Path:
    """Repo-bound discovery of graphify-out/graph.json (default start: cwd).

    Thin CLI-facing wrapper around `harness.graph_location.find_graph_in_repo`
    -- raises SystemExit with build guidance when nothing is found, instead
    of returning None, to match this module's existing CLI error contract.
    """
    current = (start or Path.cwd()).resolve()
    graph_path = find_graph_in_repo(current)
    if graph_path is not None:
        return graph_path
    raise SystemExit(_no_graph_message(current))


# A real graph for a large repository is tens of MB. json.load reads the whole
# file into memory, and this runs inside the long-lived MCP server, so an
# oversized or planted graph.json must be refused rather than loaded.
MAX_GRAPH_BYTES = 200 * 1024 * 1024


def load_graph(graph_path: Path) -> dict:
    if not graph_path.exists():
        raise SystemExit(f"graph.json not found at {graph_path}")
    size = graph_path.stat().st_size
    if size > MAX_GRAPH_BYTES:
        raise SystemExit(
            f"graph.json at {graph_path} is {size // (1024 * 1024)} MiB, over the "
            f"{MAX_GRAPH_BYTES // (1024 * 1024)} MiB limit; refusing to load it"
        )
    from harness import graph_sql  # imported here: graph_sql imports this module

    with graph_path.open(encoding="utf-8") as fh:
        return graph_sql.fold_references(json.load(fh))


def node_line(n: dict, at: str | None = None) -> str:
    """One result row: what it is, where it is, then the id to pass back.

    Label and location lead because they are what an agent acts on; the id is
    only for a follow-up call. `at` overrides the location -- a caller row
    shows the call site rather than where the caller is defined. The
    community name is deliberately absent: it is a cluster label, and next to
    a symbol it reads as that symbol's class or file.
    """
    loc = at or n.get("named_in") or f"{n.get('source_file', '?')}:{n.get('source_location', '?')}"
    return f"{n.get('label', '') or n['id']}  {loc}  [{n['id']}]"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


_SECONDARY_DIRS = frozenset(
    ("test", "tests", "testing", "__tests__", "__mocks__", "vendor", "vendored", "node_modules",
     "third_party", "site-packages")
)
# `invoice.test.ts`, `page.spec.tsx`: the JavaScript and TypeScript spelling of a test file.
_TEST_FILE = re.compile(r"\.(?:test|spec)\.[a-z]+$")
_PROSE_SUFFIXES = (".md", ".mdx", ".rst", ".txt", ".adoc")


def _is_secondary_path(path: str) -> bool:
    """Tests and vendored code: they define the same names as the library
    (a test double's `filter`, a bundled JS `Query`) and rank after it."""
    parts = path.replace("\\", "/").lower().split("/")
    name = parts[-1] if parts else ""
    return (any(p in _SECONDARY_DIRS for p in parts[:-1])
            or name.startswith("test_") or name.endswith(("_test.py", ".min.js"))
            or _TEST_FILE.search(name) is not None)


def _path_rank(path: str) -> int:
    """Where a hit's file stands among equal matches: library code, then tests
    and vendored code, then prose -- a document heading that happens to start
    with the term is the least likely thing a symbol lookup wants."""
    if path.lower().endswith(_PROSE_SUFFIXES):
        return 2
    return int(_is_secondary_path(path))


# `_match_tier` value for a `Class.method` hit; tiers at or below it name the
# term itself rather than something containing it.
_QUALIFIED_TIER = 2


def _match_tier(n: dict, term: str) -> int | None:
    """How well node `n` answers a lookup of `term`; lower is better, None is
    no match. The exact name as typed (`QuerySet` is the class, not the
    `.queryset()` methods), then the exact name in any case, then
    `Class.method`, then a name starting with the term, then a name
    containing it, then an id or file path containing it. A SQL table or
    function also answers to its name with or without schema and quotes."""
    if "sql_name" in n or "named_in" in n:
        from harness import graph_sql

        name = n.get("label") or ""
        if graph_sql.sql_name(term) == graph_sql.sql_name(name):
            # Another case is the weaker match here too: `ORDERS` may be a constant.
            return int(graph_sql.bare_name(term) != graph_sql.bare_name(name))
    raw = _bare_name(n.get("label") or "")
    label = raw.lower()
    # A term copied from a row (`.filter()`, `filter()`) names the same thing.
    term = _bare_name(term)
    low = term.lower()
    if not low:
        return None
    if raw == term:
        return 0
    if label == low:
        return 1
    if "." in low:
        owner, _, member = low.rpartition(".")
        # Best effort: graphify ids are slugged module_class_member paths.
        if member and label == member:
            suffix = f"{_slug(owner.rpartition('.')[2])}_{_slug(member)}"
            nid = n["id"].lower()
            if nid == suffix or nid.endswith("_" + suffix):
                return _QUALIFIED_TIER
    if label.startswith(low):
        return 3
    if low in label:
        return 4
    if low in n["id"].lower() or low in (n.get("source_file") or "").lower():
        return 5
    return None


def _bare_name(text: str) -> str:
    """A label or a typed term without the decoration graphify gives method
    and function labels (`.filter()` -> `filter`)."""
    return text.strip().lstrip(".").removesuffix("()")


def _rank_key(n: dict, tier: int, evidence=None) -> tuple:
    """Shared ordering for find hits and ambiguity lists: match quality, then
    memory evidence, then nodes with a source location (a bare `filter` with
    none is a name the graph saw, not a definition), then library code before
    tests and vendored code and those before prose, then id for stability."""
    score = evidence[n["id"]].score if evidence and n["id"] in evidence else 0
    path = n.get("source_file") or ""
    return (tier, -score, not (path and n.get("source_location")), n.get("superseded", False),
            _path_rank(path), n["id"])


# Edge-list container key: canonical graphify graphs use "links" (matching
# the node/link convention shared with d3 and networkx exports). Older
# graphify graphs used "edges" instead. Both are accepted; if a graph somehow
# has both, canonical "links" wins.
EDGE_LIST_KEYS = ("links", "edges")

# Per-edge field names: canonical is source/target/relation.
#
# PROVISIONAL/UNVERIFIED: from/to/type and src/dst/kind are this module's
# best guess at prior graphify edge schemas -- no real legacy graphify
# export was available to verify against (per this program's constraint on
# using real company data in fixtures/tests). If a real legacy sample
# surfaces a different schema, add its field names here. Any edge whose
# fields match NONE of these aliases is deliberately dropped rather than
# guessed at -- see `normalize_edge`.
_SOURCE_KEYS = ("source", "from", "src")
_TARGET_KEYS = ("target", "to", "dst")
_RELATION_KEYS = ("relation", "type", "kind")

_UNSET = object()


def _first_present(edge: dict, keys: tuple[str, ...], default=_UNSET):
    for key in keys:
        if key in edge:
            return edge[key]
    return default


def get_raw_edges(g: dict) -> list[dict]:
    """Return this graph's edge list, whichever container key it uses."""
    for key in EDGE_LIST_KEYS:
        if key in g:
            return g[key]
    return []


def normalize_edge(e: dict) -> dict | None:
    """Normalize one edge (canonical or legacy field names) into the
    canonical source/target/relation shape used internally by every query.

    Returns None when `e` has no recognizable source AND/OR target field --
    such an edge is dropped by the caller rather than silently coerced into
    a phantom ""-keyed edge, which would make callers/callees/impact
    under-report with no indication anything went wrong. `relation` is not
    load-bearing for graph topology, so it may still default to "".
    """
    source = _first_present(e, _SOURCE_KEYS)
    target = _first_present(e, _TARGET_KEYS)
    if source is _UNSET or target is _UNSET:
        return None
    relation = _first_present(e, _RELATION_KEYS, default="")
    edge = {"source": source, "target": target, "relation": relation}
    # Where the relation happens (the call site of a `calls` edge), when the
    # graph records it: the line a caller row should point at.
    if e.get("source_file") and e.get("source_location"):
        edge["at"] = f"{e['source_file']}:{e['source_location']}"
    return edge


def build_index(g: dict) -> GraphIndex:
    raw_nodes = g.get("nodes")
    if not isinstance(raw_nodes, list):
        got = "nothing" if raw_nodes is None else type(raw_nodes).__name__
        raise SystemExit(
            f"graph.json malformed: expected a top-level 'nodes' list, got {got}"
        )
    try:
        nodes = {n["id"]: n for n in raw_nodes}
    except (TypeError, KeyError) as exc:
        raise SystemExit(
            f"graph.json malformed: every entry in 'nodes' must be an object with an 'id' field ({exc})"
        ) from exc
    out_edges: dict[str, list[dict]] = defaultdict(list)
    in_edges: dict[str, list[dict]] = defaultdict(list)
    dropped = 0
    for raw in get_raw_edges(g):
        e = normalize_edge(raw)
        if e is None:
            dropped += 1
            continue
        out_edges[e["source"]].append(e)
        in_edges[e["target"]].append(e)
    if dropped:
        print(
            f"[graph_query] WARNING: {dropped} edge(s) skipped -- unrecognized "
            f"source/target field names (expected one of {_SOURCE_KEYS} or "
            f"{_TARGET_KEYS}); traversal results may be incomplete.",
            file=sys.stderr,
        )
    return GraphIndex(nodes, out_edges, in_edges)


def resolve_id(term: str, nodes: dict[str, dict]) -> str:
    """The one node `term` names: an id, else the best match tier if exactly
    one node holds it (an exact name beats any number of names merely
    containing it), else an ambiguity error listing the best candidates."""
    if term in nodes:
        return term
    for i, n in nodes.items():
        if term in n.get("folded", ()):
            return i
    tiers: dict[int, list[str]] = defaultdict(list)
    for i, n in nodes.items():
        tier = _match_tier(n, term)
        if tier is not None:
            tiers[tier].append(i)
    if not tiers:
        raise SystemExit(f"no node matches '{term}' -- try: find {term}")
    best = min(tiers)
    # An older migration's or a test's copy of a table is not a second answer.
    matches = [i for i in tiers[best] if not nodes[i].get("superseded")] or tiers[best]
    matches = [i for i in matches if "named_in" not in nodes[i]] or matches
    if len(matches) == 1:
        return matches[0]
    matches.sort(key=lambda i: _rank_key(nodes[i], best))
    lines = [f"'{term}' is ambiguous ({len(matches)} matches) -- pass the [id] or Class.method:"]
    lines.extend(f"  {node_line(nodes[i])}" for i in matches[:FIND_ROWS])
    if len(matches) > FIND_ROWS:
        lines.append(f"  ... {len(matches) - FIND_ROWS} more")
    raise SystemExit("\n".join(lines))


def traverse(
    start: str, edges: dict[str, list[dict]], key: str, depth: int | None,
    skip: frozenset[str] = frozenset(),
) -> dict[str, int]:
    """Breadth-first, visited-set traversal from `start`.

    Edges whose relation is in `skip` are not followed.

    `depth` bounds how many hops to follow; `depth=None` means unbounded --
    walk until the frontier is exhausted, which is what a true transitive
    closure (`impact`) requires instead of an arbitrary hard depth cap.

    Cycle-safe and complete: `seen` is a dict keyed by node id, so a node
    already visited (including `start` reappearing via a cycle) is never
    re-added and never re-expanded, guaranteeing termination on cyclic
    graphs with no double-counting.
    """
    seen: dict[str, int] = {}
    frontier = [start]
    d = 0
    while frontier and (depth is None or d < depth):
        d += 1
        nxt: list[str] = []
        for nid in frontier:
            for e in edges.get(nid, []):
                if e["relation"] in skip:
                    continue
                other = e[key]
                if other not in seen and other != start:
                    seen[other] = d
                    nxt.append(other)
        frontier = nxt
    return seen


def format_rows(rows: list[str], limit: int = MAX_ROWS) -> list[str]:
    if len(rows) <= limit:
        return rows
    return [*rows[:limit], f"... {len(rows) - limit} more (narrow your query)"]


def cmd_find(g: dict, term: str, evidence=None) -> list[str]:
    """Nodes matching `term`, best first (see `_match_tier`), so a lookup of a
    common name puts its definition on the first row instead of somewhere in
    hundreds of substring hits."""
    ranked = []
    for n in g["nodes"]:
        tier = _match_tier(n, term)
        if tier is not None:
            # A name the graph has no definition for comes after every hit that has a place.
            ranked.append((("named_in" in n, *_rank_key(n, tier, evidence)), n))
    ranked.sort(key=lambda kn: kn[0])
    rows: list[str] = []
    for _, node in ranked:
        rows.append(node_line(node))
        if evidence and node["id"] in evidence:
            rows.extend(evidence[node["id"]].lines())
    return [f"{len(ranked)} node(s) match '{term}':", *format_rows(rows, FIND_ROWS)]


def definitions(g: dict, term: str) -> list[dict]:
    """Nodes that define `term` itself -- its exact name, or `Class.method` --
    with a source location, best first, and only at the best match tier found
    (`QuerySet` the class, not also every `.queryset()` method). Empty when
    the graph only knows names merely containing the term: a caller wanting
    "where is X defined" should get nothing rather than a guess."""
    hits = []
    for n in g["nodes"]:
        tier = _match_tier(n, term)
        if tier is not None and tier <= _QUALIFIED_TIER and n.get("source_file") and n.get("source_location"):
            hits.append((_rank_key(n, tier), n))
    if not hits:
        return []
    best = min(key[0] for key, _ in hits)
    hits.sort(key=lambda kn: kn[0])
    return [n for key, n in hits if key[0] == best]


def call_sites(g: dict, node_id: str) -> list[str]:
    """`path:Lnn` of every resolved call to `node_id`, in graph order. One pass
    over the edge list, so a caller holding a parsed graph but no index (a
    hook) pays no index build."""
    return call_sites_of(g, (node_id,))[node_id]


def call_sites_of(g: dict, node_ids) -> dict[str, list[str]]:
    """`call_sites` for several nodes in the same single pass. A node's call
    to itself is left out: recursion, or a `super().m()` the extractor
    resolved back onto `m`, is not somewhere else that depends on it."""
    sites: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for raw in get_raw_edges(g):
        e = normalize_edge(raw)
        if (e and e["target"] in sites and e["source"] != e["target"]
                and e["relation"] in _CALL_RELATIONS and e.get("at")):
            sites[e["target"]].append(e["at"])
    return sites


def owners(g: dict, node_ids) -> dict[str, str]:
    """The label of the class each method in `node_ids` belongs to (its
    `method` edge's source), for naming it `Class.method`. Methods with no
    owner in the graph are absent."""
    wanted = set(node_ids)
    owner_ids = {}
    for raw in get_raw_edges(g):
        e = normalize_edge(raw)
        if e and e["relation"] == "method" and e["target"] in wanted:
            owner_ids.setdefault(e["target"], e["source"])
    owner_set = set(owner_ids.values())
    labels = {n["id"]: n.get("label") for n in g["nodes"] if n["id"] in owner_set}
    return {nid: labels[oid] for nid, oid in owner_ids.items() if labels.get(oid)}


def cmd_file(g: dict, term: str) -> list[str]:
    low = term.lower().replace("\\", "/")
    hits = [n for n in g["nodes"] if low in n.get("source_file", "").lower()]
    return [
        f"{len(hits)} node(s) in files matching '{term}':",
        *format_rows([node_line(n) for n in hits]),
    ]


def cmd_community(g: dict, term: str) -> list[str]:
    low = term.lower()
    hits = [n for n in g["nodes"] if low in (n.get("community_name") or "").lower()]
    # The community is what was asked about, so here -- and only here -- a row
    # names it: a fragment can match several.
    return [
        f"{len(hits)} node(s) in communities matching '{term}':",
        *format_rows([node_line(n) + (f"  ({n['community_name']})" if n.get("community_name") else "")
                      for n in hits]),
    ]


def cmd_node(index: GraphIndex, nid: str, evidence=None) -> list[str]:
    n = index.nodes[nid]
    lines = [
        node_line(n),
        f"  metadata: {n.get('metadata', '')}",
        f"  in-edges: {len(index.in_edges.get(nid, []))}  out-edges: {len(index.out_edges.get(nid, []))}",
    ]
    for e in (index.in_edges.get(nid, []) + index.out_edges.get(nid, []))[:MAX_ROWS]:
        arrow = "<-" if e["target"] == nid else "->"
        other = e["source"] if e["target"] == nid else e["target"]
        lines.append(f"  {arrow} {e['relation']:<12} {other}")
    if evidence and nid in evidence:
        lines.extend(evidence[nid].lines())
    return lines


def cmd_traverse(index: GraphIndex, nid: str, mode: str, depth: int, evidence=None) -> list[str]:
    edges, key = (
        (index.in_edges, "source") if mode in ("callers", "impact") else (index.out_edges, "target")
    )
    eff_depth = None if mode == "impact" else depth
    found = traverse(nid, edges, key, eff_depth, _NOT_DEPENDENCIES)
    label = {
        "callers": "dependent(s)",
        "callees": "dependency(ies)",
        "impact": "transitive dependent(s)",
    }[mode]
    # The direct edge to each depth-1 neighbour: its relation says how the two
    # are linked, and for callers its location is the call site itself.
    # A neighbour linked twice (a class that owns the method and also calls
    # it) is shown by its most telling edge: the call, not the containment.
    direct: dict[str, dict] = {}
    for e in edges.get(nid, []):
        if e["relation"] in _NOT_DEPENDENCIES or e[key] == nid:
            continue
        held = direct.get(e[key])
        if held is None or _edge_order(e) < _edge_order(held):
            direct[e[key]] = e
    ordered = sorted(
        found.items(),
        key=lambda kv: (
            kv[1],
            _RELATION_RANK.get(direct[kv[0]]["relation"], 1) if kv[1] == 1 and kv[0] in direct else 1,
            -(evidence[kv[0]].score if evidence and mode in ("callers", "impact") and kv[0] in evidence else 0),
            _is_secondary_path(index.nodes.get(kv[0], {}).get("source_file") or ""),
            kv[0],
        ),
    )
    rows = []
    for i, d in ordered:
        if i not in index.nodes:
            continue
        e = direct.get(i) if d == 1 else None
        relation = f"{e['relation']}  " if e and e["relation"] else ""
        at = e.get("at") if e and mode == "callers" else None
        rows.append(f"d{d}  {relation}{node_line(index.nodes[i], at)}")
    lines = [f"{len(found)} {label} of {nid}:", *format_rows(rows)]
    if mode == "callers" and not any(e["relation"] in _CALL_RELATIONS for e in direct.values()):
        # An empty answer here reads as "nothing calls this", which for a
        # method is usually false: `obj.method()` through an instance is not
        # resolved statically, so the graph has no edge for it.
        lines.append("note: no call sites resolved -- calls through an instance "
                     "(obj.method()) are not in the graph; Grep the name for those")
    return lines


# Callers/callees order at equal depth: real use first, then type and import
# links, then structure (a class "depends on" each of its own methods).
_RELATION_RANK = {
    "calls": 0, "indirect_call": 0, "uses": 0, "inherits": 0,
    "references": 1, "imports": 1, "imports_from": 1, "re_exports": 1,
    "method": 2, "contains": 2,
}
_CALL_RELATIONS = frozenset(("calls", "indirect_call"))


def _edge_order(e: dict) -> tuple[int, bool]:
    """Which of two edges to the same neighbour stands for it: the better
    relation rank, and among equals the call, because only a call carries the
    call site a caller row shows -- whichever the graph happens to list first."""
    return (_RELATION_RANK.get(e["relation"], 1), e["relation"] not in _CALL_RELATIONS)
# A docstring node is linked to the symbol it documents; it is not a
# dependent, and following it would count every docstring in an impact.
_NOT_DEPENDENCIES = frozenset(("rationale_for",))


def _no_semantic_index_message(index_dir: Path) -> str:
    """Actionable SystemExit text for "there's no usable semantic index at
    index_dir yet" -- shared by both ways `cmd_search` can discover that:
    `index_dir` doesn't exist at all, or it exists but a prior index build
    failed partway through and left its collection missing/unpopulated
    (see `harness.graph_index._get_existing_collection`)."""
    refresh = Path(__file__).resolve().parent / "graph_refresh.py"
    return (
        f"no semantic index found at {index_dir}.\n"
        f'Build one first:  python "{refresh}" <repo-root>\n'
        "(graph_refresh.py updates the semantic index automatically as "
        "part of a normal graph refresh)."
    )


def cmd_search(g: dict, graph_path: Path, term: str) -> list[str]:
    """Semantic search over node text via the optional ChromaDB-backed
    index (see harness.graph_index). Degrades with an actionable SystemExit
    message -- never a traceback -- when the [semantic] extra isn't
    installed, or when the index hasn't been built yet (including a
    partially-built index: the directory exists but its collection doesn't,
    e.g. because a prior build failed after `index_dir.mkdir()`).

    Output mirrors cmd_find(): a count header + node_line() rows (capped by
    MAX_ROWS via format_rows), each row prefixed with a 2-decimal relevance
    score (1 / (1 + distance) -- higher is more relevant).
    """
    from harness import embedding as embedding_module  # lazy: search-only
    from harness import graph_index  # lazy: only this command needs it

    if not graph_index.chromadb_available():
        raise SystemExit(
            "chromadb is not installed -- the `search` subcommand needs the "
            'optional [semantic] extra: from this checkout run '
            '`python -m pip install -e ".[semantic]"`'
        )
    index_dir = graph_index.index_path_for(graph_path)
    if not index_dir.exists():
        raise SystemExit(_no_semantic_index_message(index_dir))

    nodes = {n["id"]: n for n in g["nodes"]}
    # Embed here rather than letting the collection do it: Chroma's default
    # embedding function rebuilds its ONNX session on every call, which is
    # most of what a one-shot `search` spends. None means no embedder is
    # available, and `query_index` falls back to embedding from text.
    embedding = embedding_module.embed_query(term)
    try:
        results = graph_index.query_index(
            index_dir, term, MAX_ROWS + 1, embedding=embedding
        )
    except FileNotFoundError:
        # index_dir exists but its collection doesn't -- a prior build
        # failed partway through. Same guidance as the missing-dir case.
        raise SystemExit(_no_semantic_index_message(index_dir))
    rows = []
    for nid, distance in results:
        node = nodes.get(nid)
        if node is None:
            continue
        score = 1.0 / (1.0 + distance)
        rows.append(f"{score:.2f}  {node_line(node)}")
    return [f"{len(rows)} node(s) match '{term}' (semantic):", *format_rows(rows)]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--graph", type=Path, default=None, help="explicit path to graph.json")
    parser.add_argument(
        "--memory", choices=("auto", "on", "off"), default="auto",
        help="attach deterministic project-memory evidence (default: auto)",
    )
    parser.add_argument("command", choices=list(VALID_COMMANDS))
    parser.add_argument("term", help="node id, label fragment, file fragment, community fragment, or search text")
    parser.add_argument("depth", nargs="?", type=int, default=1, help="traversal depth for callers/callees")
    return parser


def query(
    command: str, term: str, depth: int = 1, graph: Path | None = None,
    memory: str = "auto",
    *,
    loaded_graph: dict | None = None,
    prebuilt_index: GraphIndex | None = None,
    symbol_index: object = _NO_SYMBOL_INDEX,
) -> list[str]:
    """Library-safe query entry point.

    Same behavior as the CLI (`run`/`main`), but raises plain `ValueError`
    (bad command, no match, ambiguous match, malformed graph) or
    `FileNotFoundError` (no graph.json discoverable/readable) instead of
    `SystemExit` -- so non-CLI callers (e.g. `harness.mcp_server`) can catch
    ordinary exceptions instead of intercepting process-exit signals.

    `run()` delegates to this function so CLI and library behavior never
    drift apart; the exact `SystemExit` message text callers see from the
    CLI path is preserved because this function reuses the same
    `find_graph_path`-adjacent discovery (`find_graph_in_repo`) and the same
    `load_graph`/`build_index`/`resolve_id`/`cmd_*` functions the CLI always
    used, wrapping their `SystemExit`s rather than reimplementing them.

    Long-lived callers may provide a previously loaded `loaded_graph` and
    corresponding `prebuilt_index`.  This is an opt-in injection seam for
    process-local caching; the CLI and ordinary library calls retain their
    existing load-and-index behavior.
    """
    if command not in VALID_COMMANDS:
        raise ValueError(f"unknown command '{command}' -- choose from {', '.join(VALID_COMMANDS)}")

    if graph is not None:
        graph_path = graph
    else:
        current = Path.cwd().resolve()
        found = find_graph_in_repo(current)
        if found is None:
            raise FileNotFoundError(_no_graph_message(current))
        graph_path = found

    if memory not in ("auto", "on", "off"):
        raise ValueError("memory must be one of auto, on, off")
    if prebuilt_index is not None and loaded_graph is None:
        raise ValueError("prebuilt_index requires loaded_graph")

    try:
        g = loaded_graph if loaded_graph is not None else load_graph(graph_path)
        index = prebuilt_index if prebuilt_index is not None else build_index(g)
        evidence = None
        memory_note = None
        if memory != "off":
            from harness import graph_location, graph_evidence, memory_store

            root = graph_path.parent.parent
            project_entries = list(memory_store.iter_entries(memory_store.project_memory_dir(root)))
            has_memory = bool(project_entries)
            if memory == "auto" and not has_memory:
                pass
            else:
                health = graph_location.report_health(graph_path)
                if health != graph_location.GraphHealth.FRESH:
                    memory_note = f"memory evidence disabled: code graph is {health.value}, not fresh"
                else:
                    if symbol_index is _NO_SYMBOL_INDEX:
                        evidence = graph_evidence.project_evidence(root, g)
                    elif symbol_index is None:
                        evidence = {}
                    else:
                        evidence = graph_evidence.collect_evidence(project_entries, symbol_index)
                    if memory == "on" and not evidence:
                        memory_note = "memory evidence unavailable: no matching project-memory evidence"

        if command == "find":
            lines = cmd_find(g, term, evidence)
        elif command == "file":
            lines = cmd_file(g, term)
        elif command == "community":
            lines = cmd_community(g, term)
        elif command == "search":
            lines = cmd_search(g, graph_path, term)
        else:
            nid = resolve_id(term, index.nodes)
            if command == "node":
                lines = cmd_node(index, nid, evidence)
            else:
                lines = cmd_traverse(index, nid, command, depth, evidence)
        if memory_note is not None:
            lines.append(f"[memory] {memory_note}")
        return lines
    except SystemExit as exc:
        message = exc.code if isinstance(exc.code, str) else str(exc.code)
        if message.startswith("graph.json not found at"):
            raise FileNotFoundError(message) from exc
        raise ValueError(message) from exc
    except json.JSONDecodeError as exc:
        # json.load() in load_graph() raises this directly (not via
        # SystemExit) when graph.json exists but isn't valid JSON. It IS a
        # ValueError subclass in the stdlib, but that's an implementation
        # detail this module shouldn't lean on -- convert explicitly so the
        # documented ValueError/FileNotFoundError contract holds for every
        # malformed-graph case, not just the SystemExit ones.
        raise ValueError(f"graph.json malformed: invalid JSON ({exc})") from exc


def run(argv: list[str]) -> list[str]:
    """Execute a query and return the output lines (used directly by tests).

    Delegates to `query()` so CLI and library behavior share one
    implementation; `FileNotFoundError`/`ValueError` from `query()` are
    re-raised as `SystemExit` here to preserve this module's long-standing
    CLI error contract (message text is unchanged either way).
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return query(args.command, args.term, args.depth, args.graph, args.memory)
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc


def main(argv: list[str] | None = None) -> int:
    try:
        lines = run(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        # argparse already printed its own usage/error text for arg-parsing
        # failures (exc.code is an int); only echo our own string messages.
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
            return 1
        return exc.code if isinstance(exc.code, int) else 1
    _utf8_stdout()
    for line in lines:
        print(line)
    return 0


def _utf8_stdout() -> None:
    """Labels come from source and documents and may hold any character; a
    piped stdout on Windows defaults to the ANSI code page, where `print`
    raises on the first one outside it. Graph rows are read by agents, so
    they are written as UTF-8 whatever the pipe's default is."""
    encoding = (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "")
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if encoding != "utf8" and reconfigure is not None:
        try:
            reconfigure(encoding="utf-8")
        except (ValueError, OSError):
            pass  # a detached or closed stream: print as it is rather than not at all


if __name__ == "__main__":
    raise SystemExit(main())
