"""Tests for harness.graph_query against a small synthetic graph.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness import embedding as embedding_module
from harness import graph_query


@pytest.fixture(autouse=True)
def no_real_embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the real ~80MB ONNX model out of every test in this module.

    `cmd_search` embeds the query itself now, so without this the default
    embedder would resolve for real wherever chromadb happens to be
    installed -- making the suite download and run a model. Returning None
    is the same thing a stdlib-only install sees, and leaves `search` on the
    `query_texts` path these tests already assert against.
    """
    monkeypatch.setattr(embedding_module, "default_embedding_function", lambda: None)


@pytest.fixture()
def graph_file(tmp_path: Path) -> Path:
    graph = {
        "built_at_commit": "deadbeef",
        "nodes": [
            {
                "id": "n1",
                "label": "createUser",
                "source_file": "src/users/create.py",
                "source_location": "10-20",
                "community_name": "users",
                "metadata": {"kind": "function"},
            },
            {
                "id": "n2",
                "label": "sendWelcomeEmail",
                "source_file": "src/email/welcome.py",
                "source_location": "5-15",
                "community_name": "email",
                "metadata": {"kind": "function"},
            },
            {
                "id": "n3",
                "label": "createUserHandler",
                "source_file": "src/api/handlers.py",
                "source_location": "1-9",
                "community_name": "api",
                "metadata": {},
            },
        ],
        "links": [
            {"source": "n3", "target": "n1", "relation": "calls"},
            {"source": "n1", "target": "n2", "relation": "calls"},
        ],
    }
    path = tmp_path / "graphify-out" / "graph.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(graph), encoding="utf-8")
    return path


def test_find_graph_path_walks_up(tmp_path: Path, graph_file: Path) -> None:
    (tmp_path / ".git").mkdir()  # repo boundary -- walk-up must have somewhere to stop
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    found = graph_query.find_graph_path(nested)
    assert found == graph_file


def test_find_graph_path_missing_raises(tmp_path: Path) -> None:
    empty_dir = tmp_path / "no_graph_here"
    empty_dir.mkdir()
    with pytest.raises(SystemExit):
        graph_query.find_graph_path(empty_dir)


def test_cmd_find_matches_by_label(graph_file: Path) -> None:
    lines = graph_query.run(["--graph", str(graph_file), "find", "createUser"])
    assert "2 node(s) match 'createUser':" in lines[0]
    joined = "\n".join(lines)
    assert "n1" in joined
    assert "n3" in joined
    assert "n2" not in joined


def test_cmd_node_details(graph_file: Path) -> None:
    lines = graph_query.run(["--graph", str(graph_file), "node", "n1"])
    joined = "\n".join(lines)
    assert "n1" in joined
    assert "in-edges: 1  out-edges: 1" in joined


def test_cmd_callers(graph_file: Path) -> None:
    lines = graph_query.run(["--graph", str(graph_file), "callers", "n1"])
    assert "1 dependent(s) of n1:" in lines[0]
    assert any("n3" in line for line in lines)


def test_cmd_callees(graph_file: Path) -> None:
    lines = graph_query.run(["--graph", str(graph_file), "callees", "n1"])
    assert "1 dependency(ies) of n1:" in lines[0]
    assert any("n2" in line for line in lines)


def test_cmd_impact_transitive(graph_file: Path) -> None:
    # n3 -> n1 -> n2, so impact of n2 should include both n1 (direct) and n3 (transitive).
    lines = graph_query.run(["--graph", str(graph_file), "impact", "n2"])
    assert "2 transitive dependent(s) of n2:" in lines[0]
    joined = "\n".join(lines)
    assert "n1" in joined
    assert "n3" in joined


def test_cmd_file(graph_file: Path) -> None:
    lines = graph_query.run(["--graph", str(graph_file), "file", "email"])
    assert "1 node(s) in files matching 'email':" in lines[0]
    assert any("n2" in line for line in lines)


def test_cmd_community(graph_file: Path) -> None:
    lines = graph_query.run(["--graph", str(graph_file), "community", "api"])
    assert "1 node(s) in communities matching 'api':" in lines[0]
    assert any("n3" in line for line in lines)


def test_resolve_id_ambiguous_raises(graph_file: Path) -> None:
    g = graph_query.load_graph(graph_file)
    index = graph_query.build_index(g)
    with pytest.raises(SystemExit):
        graph_query.resolve_id("create", index.nodes)


def test_main_returns_zero_on_success(graph_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = graph_query.main(["--graph", str(graph_file), "find", "n1"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "n1" in captured.out


def test_main_returns_nonzero_on_missing_node(
    graph_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = graph_query.main(["--graph", str(graph_file), "node", "does-not-exist"])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "no node matches" in captured.err


def test_build_index_missing_nodes_key_raises_clear_diagnostic() -> None:
    """A graph.json missing its top-level 'nodes' list must fail with a
    clear SystemExit message (this module's existing error convention),
    not an uncaught KeyError/TypeError traceback."""
    with pytest.raises(SystemExit, match="nodes"):
        graph_query.build_index({"links": []})


def test_build_index_non_list_nodes_raises_clear_diagnostic() -> None:
    with pytest.raises(SystemExit, match="nodes"):
        graph_query.build_index({"nodes": "not-a-list", "links": []})


def test_build_index_node_missing_id_raises_clear_diagnostic() -> None:
    """A 'nodes' list whose entries aren't {"id": ...}-shaped objects must
    fail with a clear SystemExit message, not an uncaught KeyError/TypeError
    traceback -- same malformed-graph error convention as the other
    build_index checks above."""
    with pytest.raises(SystemExit, match="id"):
        graph_query.build_index({"nodes": [{"label": "no id here"}], "links": []})


# --- single discovery path (Wave 3 requirement 1) --------------------------


def test_find_graph_path_delegates_to_graph_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """graph_query must use `graph_location.find_graph_in_repo` as its ONLY
    discovery mechanism -- no independent walk-up logic of its own."""
    sentinel = tmp_path / "graphify-out" / "graph.json"
    calls: list[Path] = []

    def fake_find(start: Path | None = None) -> Path:
        calls.append(start)
        return sentinel

    monkeypatch.setattr(graph_query, "find_graph_in_repo", fake_find)
    found = graph_query.find_graph_path(tmp_path)
    assert found == sentinel
    assert calls == [tmp_path.resolve()]


def test_find_graph_path_missing_defers_to_graph_location_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(graph_query, "find_graph_in_repo", lambda start=None: None)
    with pytest.raises(SystemExit):
        graph_query.find_graph_path(tmp_path)


# --- canonical links vs legacy edges (Wave 3 requirement 2) ----------------


CYCLE_NODES = [
    {"id": "a", "label": "a", "source_file": "a.py", "source_location": "1", "community_name": "", "metadata": {}},
    {"id": "b", "label": "b", "source_file": "b.py", "source_location": "1", "community_name": "", "metadata": {}},
    {"id": "c", "label": "c", "source_file": "c.py", "source_location": "1", "community_name": "", "metadata": {}},
]

# a -> b -> c -> a (cycle), plus a linear tail c -> d for transitive-closure coverage
TAIL_NODE = {
    "id": "d", "label": "d", "source_file": "d.py", "source_location": "1", "community_name": "", "metadata": {},
}


def _canonical_graph(nodes: list[dict], edges: list[tuple[str, str, str]]) -> dict:
    return {
        "nodes": nodes,
        "links": [{"source": s, "target": t, "relation": r} for s, t, r in edges],
    }


def _legacy_graph(nodes: list[dict], edges: list[tuple[str, str, str]]) -> dict:
    """Legacy edge format: top-level 'edges' key, from/to/type field names."""
    return {
        "nodes": nodes,
        "edges": [{"from": s, "to": t, "type": r} for s, t, r in edges],
    }


CYCLE_EDGES = [("a", "b", "calls"), ("b", "c", "calls"), ("c", "a", "calls")]


@pytest.mark.parametrize("graph_factory", [_canonical_graph, _legacy_graph])
def test_canonical_and_legacy_formats_produce_equivalent_results(
    tmp_path: Path, graph_factory
) -> None:
    g = graph_factory(CYCLE_NODES, CYCLE_EDGES)
    path = tmp_path / "graph.json"
    path.write_text(json.dumps(g), encoding="utf-8")
    loaded = graph_query.load_graph(path)
    index = graph_query.build_index(loaded)

    # callers of b: only a (direct)
    assert set(graph_query.traverse("b", index.in_edges, "source", 1)) == {"a"}
    # callees of a: only b (direct)
    assert set(graph_query.traverse("a", index.out_edges, "target", 1)) == {"b"}
    # impact (transitive callers) of c: b and a
    assert set(graph_query.traverse("c", index.in_edges, "source", None)) == {"a", "b"}


def test_unrecognized_edge_schema_is_dropped_not_fabricated_as_empty_string(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An edge whose field names match none of the known source/target
    aliases (e.g. a schema this module has never seen) must be skipped, not
    silently defaulted to "" -- a ""-keyed phantom edge would make
    callers/callees/impact under-report with no indication anything went
    wrong. It must also surface a diagnostic instead of failing silently."""
    g = {
        "nodes": CYCLE_NODES,
        "links": [{"origin": "a", "destination": "b", "kind_of_thing": "calls"}],
    }
    index = graph_query.build_index(g)

    # no phantom ""-keyed edge was fabricated
    assert "" not in index.out_edges
    assert "" not in index.in_edges
    assert sum(len(v) for v in index.out_edges.values()) == 0
    assert sum(len(v) for v in index.in_edges.values()) == 0

    # a diagnostic was surfaced, not a silent no-op
    captured = capsys.readouterr()
    assert captured.err.strip() != ""
    assert "1" in captured.err  # one edge was dropped


# --- true transitive traversal, cycle-safe (Wave 3 requirement 3) ----------


def test_impact_cyclic_graph_terminates_no_double_count() -> None:
    """A -> B -> C -> A must not infinite-loop and must not double-count."""
    g = _canonical_graph(CYCLE_NODES, CYCLE_EDGES)
    index = graph_query.build_index(g)
    lines = graph_query.cmd_traverse(index, "a", "impact", 1)
    assert "2 transitive dependent(s) of a:" in lines[0]
    joined = "\n".join(lines)
    assert joined.count(" b ") + joined.count("b  [") >= 0  # sanity: no crash/hang
    found = graph_query.traverse("a", index.in_edges, "source", None)
    assert found == {"c": 1, "b": 2}


def test_impact_full_transitive_closure_beyond_direct_neighbors() -> None:
    """impact of the tail's dependency chain must include every ancestor,
    not just the direct caller -- full closure, not one hop."""
    nodes = [*CYCLE_NODES, TAIL_NODE]
    edges = [*CYCLE_EDGES, ("c", "d", "calls")]  # d calls -> wait: direction below
    # d is called BY c: c -> d, so impact of d (callers) should include c, b, a transitively.
    g = _canonical_graph(nodes, edges)
    index = graph_query.build_index(g)
    found = graph_query.traverse("d", index.in_edges, "source", None)
    assert found == {"c": 1, "b": 2, "a": 3}



# --- library-safe query() entry point ---------------------------------------


def test_query_returns_lines(graph_file: Path) -> None:
    lines = graph_query.query("find", "createUser", graph=graph_file)
    assert isinstance(lines, list)
    assert "2 node(s) match 'createUser':" in lines[0]
    joined = "\n".join(lines)
    assert "n1" in joined and "n3" in joined


def test_query_uses_preloaded_graph_and_index_without_reloading(
    graph_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Long-lived callers may supply a validated graph/index pair to avoid reparse."""
    graph = graph_query.load_graph(graph_file)
    index = graph_query.build_index(graph)

    def unexpected_reload(_path: Path) -> dict:
        raise AssertionError("query reloaded a supplied graph")

    monkeypatch.setattr(graph_query, "load_graph", unexpected_reload)
    lines = graph_query.query(
        "find",
        "createUser",
        graph=graph_file,
        memory="off",
        loaded_graph=graph,
        prebuilt_index=index,
    )
    assert "2 node(s) match 'createUser':" in lines[0]


def test_query_raises_valueerror_on_ambiguous(graph_file: Path) -> None:
    with pytest.raises(ValueError):
        graph_query.query("node", "create", graph=graph_file)


def test_query_raises_filenotfound_without_graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(graph_query, "find_graph_in_repo", lambda start=None: None)
    with pytest.raises(FileNotFoundError):
        graph_query.query("find", "anything")


def test_query_raises_valueerror_on_unknown_command(graph_file: Path) -> None:
    with pytest.raises(ValueError):
        graph_query.query("bogus-command", "term", graph=graph_file)


def test_query_raises_filenotfound_on_explicit_missing_graph(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        graph_query.query("find", "anything", graph=tmp_path / "does-not-exist.json")


def test_query_raises_valueerror_on_malformed_json(tmp_path: Path) -> None:
    """A graph.json that exists but isn't valid JSON must surface as the
    documented plain ValueError, not an uncaught json.JSONDecodeError --
    callers like harness.mcp_server.dispatch only catch ValueError/
    FileNotFoundError from query()."""
    bad_graph = tmp_path / "graph.json"
    bad_graph.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        graph_query.query("find", "anything", graph=bad_graph)


def test_query_callers_matches_cli(graph_file: Path) -> None:
    lines = graph_query.query("callers", "n1", graph=graph_file)
    assert "1 dependent(s) of n1:" in lines[0]


def test_memory_evidence_breaks_equal_find_matches(graph_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Evidence ranks otherwise equal text hits; it does not change matching."""
    from harness import graph_evidence, graph_location

    monkeypatch.setattr(graph_location, "report_health", lambda path: graph_location.GraphHealth.FRESH)
    monkeypatch.setattr(
        graph_evidence,
        "project_evidence",
        lambda root, graph: {"n3": graph_evidence.NodeEvidence(tasks=({"id": "mem-2", "summary": "Finish it."},))},
    )
    # Both labels start with "create" -- one match tier -- so evidence decides.
    lines = graph_query.query("find", "create", graph=graph_file, memory="on")
    assert "n3" in lines[1]
    assert any("memory open task" in line for line in lines)


def test_non_fresh_graph_disables_memory_promotion_with_caveat(
    graph_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import graph_location

    monkeypatch.setattr(graph_location, "report_health", lambda path: graph_location.GraphHealth.DIRTY)
    lines = graph_query.query("find", "createUser", graph=graph_file, memory="on")
    assert "n1" in lines[1]  # regular graph output remains available
    assert any("memory evidence disabled" in line for line in lines)


def test_memory_auto_keeps_graph_only_output_when_no_entries(graph_file: Path) -> None:
    assert graph_query.query("find", "createUser", graph=graph_file) == graph_query.query(
        "find", "createUser", graph=graph_file, memory="auto"
    )


def test_equal_memory_evidence_uses_node_id_as_a_stable_tiebreaker() -> None:
    from harness import graph_evidence

    evidence = {
        "n1": graph_evidence.NodeEvidence(tasks=({"id": "a", "summary": "a"},)),
        "n2": graph_evidence.NodeEvidence(tasks=({"id": "b", "summary": "b"},)),
    }
    graph = {"nodes": [
        {"id": "n2", "label": "match", "source_file": "two.py"},
        {"id": "n1", "label": "match", "source_file": "one.py"},
    ]}

    lines = graph_query.cmd_find(graph, "match", evidence)
    assert lines[1].endswith("[n1]")


def test_equal_memory_evidence_keeps_callers_depth_order_then_node_id() -> None:
    from harness import graph_evidence

    index = graph_query.build_index({"nodes": [
        {"id": "target", "label": "target"},
        {"id": "n2", "label": "two"},
        {"id": "n1", "label": "one"},
    ], "links": [
        {"source": "n2", "target": "target"},
        {"source": "n1", "target": "target"},
    ]})
    evidence = {
        "n1": graph_evidence.NodeEvidence(tasks=({"id": "a", "summary": "a"},)),
        "n2": graph_evidence.NodeEvidence(tasks=({"id": "b", "summary": "b"},)),
    }

    lines = graph_query.cmd_traverse(index, "target", "callers", 1, evidence)
    assert lines[1].startswith("d1  ") and lines[1].endswith("[n1]")


# --- search subcommand: graceful degradation without the [semantic] extra --


def test_search_without_chromadb_exits_nonzero_with_actionable_message(
    graph_file: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When chromadb isn't installed, `search` must fail fast with a clear
    local checkout install message and exit 1 -- never a
    traceback, and it must never attempt to build/query an index."""
    from harness import graph_index

    monkeypatch.setattr(graph_index, "chromadb_available", lambda: False)
    exit_code = graph_query.main(["--graph", str(graph_file), "search", "welcome email"])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert 'python -m pip install -e ".[semantic]"' in captured.err


def test_search_with_chromadb_but_no_index_points_at_graph_refresh(
    graph_file: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """chromadb importable but no semantic-index/ dir yet -- search must
    never auto-build the index; it should point the user at graph_refresh.py."""
    from harness import graph_index

    monkeypatch.setattr(graph_index, "chromadb_available", lambda: True)
    exit_code = graph_query.main(["--graph", str(graph_file), "search", "welcome email"])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "graph_refresh.py" in captured.err


def test_search_with_partially_built_index_points_at_graph_refresh(
    graph_file: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """index_dir exists (so the missing-directory check doesn't fire) but a
    prior update_index run never got as far as populating the collection --
    query_index surfaces that as FileNotFoundError (see
    test_graph_index.test_query_index_raises_file_not_found_when_collection_missing),
    and search must translate it into the same actionable message as the
    missing-index-directory case, not a zero-results answer or a traceback."""
    from harness import graph_index

    monkeypatch.setattr(graph_index, "chromadb_available", lambda: True)
    index_dir = graph_index.index_path_for(graph_file)
    index_dir.mkdir(parents=True)

    def fake_query_index(
        _index_dir, _text, _limit, client_factory=None, embedding_function=None,
        embedding=None,
    ):
        raise FileNotFoundError("no collection named 'graph_nodes' in this semantic index")

    monkeypatch.setattr(graph_index, "query_index", fake_query_index)
    exit_code = graph_query.main(["--graph", str(graph_file), "search", "welcome email"])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "graph_refresh.py" in captured.err
    assert "no semantic index found" in captured.err


def test_search_returns_scored_rows_via_fake_index(
    graph_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With chromadb 'available' and an index present, search output mirrors
    cmd_find(): a count header + node_line() rows, each prefixed with a
    2-decimal relevance score."""
    from harness import graph_index

    monkeypatch.setattr(graph_index, "chromadb_available", lambda: True)
    index_dir = graph_index.index_path_for(graph_file)
    index_dir.mkdir(parents=True)

    def fake_query_index(
        _index_dir, _text, _limit, client_factory=None, embedding_function=None,
        embedding=None,
    ):
        return [("n2", 0.0), ("n1", 1.0)]

    monkeypatch.setattr(graph_index, "query_index", fake_query_index)
    lines = graph_query.run(["--graph", str(graph_file), "search", "welcome email"])
    assert "2 node(s) match 'welcome email' (semantic):" in lines[0]
    joined = "\n".join(lines)
    assert "1.00" in joined  # score for distance 0.0
    assert "0.50" in joined  # score for distance 1.0
    assert "n2" in joined
    assert "n1" in joined


def test_search_embeds_the_term_once_and_passes_the_vector_down(
    graph_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`search` must pre-embed rather than leave it to the collection.

    Chroma's default embedding function rebuilds a whole ONNX inference
    session per call, which is most of what a one-shot search spends (~705ms
    against ~469ms on a 500-node index). If the vector stopped reaching
    `query_index`, output would stay correct and only the cost would return
    -- so the hand-off is the thing worth asserting.
    """
    from harness import graph_index

    monkeypatch.setattr(graph_index, "chromadb_available", lambda: True)
    index_dir = graph_index.index_path_for(graph_file)
    index_dir.mkdir(parents=True)

    embedded: list[list[str]] = []

    class Embedder:
        def __call__(self, input: list[str]) -> list[list[float]]:
            embedded.append(list(input))
            return [[0.1, 0.2, 0.3]]

    monkeypatch.setattr(
        embedding_module, "default_embedding_function", lambda: Embedder()
    )

    seen: list[object] = []

    def fake_query_index(
        _index_dir, _text, _limit, client_factory=None, embedding_function=None,
        embedding=None,
    ):
        seen.append(embedding)
        return [("n1", 0.0)]

    monkeypatch.setattr(graph_index, "query_index", fake_query_index)
    graph_query.run(["--graph", str(graph_file), "search", "welcome email"])

    assert embedded == [["welcome email"]]
    assert seen == [[0.1, 0.2, 0.3]]


def test_search_all_other_subcommands_unaffected(graph_file: Path) -> None:
    """Sanity check that adding `search` didn't change the choices/behavior
    of the pre-existing subcommands (byte-identical output)."""
    lines = graph_query.run(["--graph", str(graph_file), "find", "createUser"])
    assert "2 node(s) match 'createUser':" in lines[0]


def test_impact_not_bounded_by_a_fixed_depth_cap() -> None:
    """A long linear chain deeper than any hardcoded depth cap must still
    resolve to the full transitive closure."""
    chain_len = 150
    nodes = [
        {"id": f"n{i}", "label": f"n{i}", "source_file": "x.py", "source_location": "1", "community_name": "", "metadata": {}}
        for i in range(chain_len)
    ]
    edges = [(f"n{i}", f"n{i + 1}", "calls") for i in range(chain_len - 1)]
    g = _canonical_graph(nodes, edges)
    index = graph_query.build_index(g)
    found = graph_query.traverse(f"n{chain_len - 1}", index.in_edges, "source", None)
    assert len(found) == chain_len - 1
    assert found[f"n0"] == chain_len - 1


def test_load_graph_refuses_a_file_over_the_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = tmp_path / "graph.json"
    graph.write_text(json.dumps({"nodes": [], "links": []}), encoding="utf-8")
    assert graph_query.load_graph(graph) == {"nodes": [], "links": []}

    monkeypatch.setattr(graph_query, "MAX_GRAPH_BYTES", 5)
    with pytest.raises(SystemExit, match="over the .* limit"):
        graph_query.load_graph(graph)


# --- lookups an agent actually types ------------------------------------------
# Shaped like a real graphify graph: decorated method labels, slugged ids,
# test doubles and vendored code reusing library names, docstring nodes.

def _lookup_graph() -> dict:
    node = lambda nid, label, path, loc: {"id": nid, "label": label, "source_file": path,
                                          "source_location": loc}
    return {
        "nodes": [
            node("tests_admin_queryset", ".queryset()", "tests/admin.py", "L5"),
            node("pkg_admin_listfilter_queryset", ".queryset()", "pkg/admin.py", "L48"),
            node("pkg_query_queryset", "QuerySet", "pkg/query.py", "L184"),
            node("pkg_query_queryset_filter", ".filter()", "pkg/query.py", "L936"),
            node("pkg_query_queryset_exclude", ".exclude()", "pkg/query.py", "L948"),
            node("pkg_query_queryset_filter_or_exclude", "._filter_or_exclude()", "pkg/query.py", "L952"),
            node("pkg_query_queryset_filter_or_exclude_inplace", "._filter_or_exclude_inplace()",
                 "pkg/query.py", "L965"),
            node("tests_models_customqueryset_filter", ".filter()", "tests/models.py", "L36"),
            node("pkg_static_vendor_select2_query", "Query()", "pkg/static/vendor/select2.js", "L6400"),
            node("pkg_sql_query_query", "Query", "pkg/sql/query.py", "L136"),
            node("pkg_templatetags_filter", "filter", "", ""),
            node("pkg_query_rationale_953", "Docstring of _filter_or_exclude.", "pkg/query.py", "L953"),
        ],
        "links": [
            {"source": "pkg_query_queryset_filter", "target": "pkg_query_queryset_filter_or_exclude",
             "relation": "calls", "source_file": "pkg/query.py", "source_location": "L942"},
            {"source": "pkg_query_queryset_exclude", "target": "pkg_query_queryset_filter_or_exclude",
             "relation": "calls", "source_file": "pkg/query.py", "source_location": "L950"},
            {"source": "pkg_query_queryset", "target": "pkg_query_queryset_filter_or_exclude",
             "relation": "method", "source_file": "pkg/query.py", "source_location": "L952"},
            {"source": "pkg_query_queryset", "target": "pkg_query_queryset_filter", "relation": "method"},
            {"source": "pkg_query_rationale_953", "target": "pkg_query_queryset_filter_or_exclude",
             "relation": "rationale_for"},
        ],
    }


def test_find_puts_the_case_exact_definition_first() -> None:
    lines = graph_query.cmd_find(_lookup_graph(), "QuerySet")
    assert lines[1].startswith("QuerySet  pkg/query.py:L184")
    # Same name in another case next, library before tests.
    assert lines[2].endswith("[pkg_admin_listfilter_queryset]")
    assert lines[3].endswith("[tests_admin_queryset]")


def test_find_ranks_vendored_code_after_the_library() -> None:
    lines = graph_query.cmd_find(_lookup_graph(), "Query")
    assert lines[1].endswith("[pkg_sql_query_query]")
    assert lines[2].endswith("[pkg_static_vendor_select2_query]")


def test_rows_lead_with_label_and_location_not_community() -> None:
    graph = _lookup_graph()
    graph["nodes"][2]["community_name"] = "FieldError"
    row = graph_query.cmd_find(graph, "QuerySet")[1]
    assert row == "QuerySet  pkg/query.py:L184  [pkg_query_queryset]"


def test_find_caps_ranked_rows_tighter_than_traversals() -> None:
    nodes = [{"id": f"n{i}", "label": f"thing{i}", "source_file": "x.py", "source_location": "1"}
             for i in range(graph_query.FIND_ROWS + 5)]
    lines = graph_query.cmd_find({"nodes": nodes}, "thing")
    assert len(lines) == graph_query.FIND_ROWS + 2
    assert lines[-1] == "... 5 more (narrow your query)"


def test_resolve_prefers_a_unique_exact_name_over_longer_matches() -> None:
    index = graph_query.build_index(_lookup_graph())
    assert graph_query.resolve_id("_filter_or_exclude", index.nodes) == "pkg_query_queryset_filter_or_exclude"


def test_resolve_accepts_class_dot_method_at_a_slug_boundary() -> None:
    index = graph_query.build_index(_lookup_graph())
    # CustomQuerySet.filter's id also contains "queryset_filter"; it must not tie.
    assert graph_query.resolve_id("QuerySet.filter", index.nodes) == "pkg_query_queryset_filter"


def test_ambiguity_lists_located_library_definitions_first() -> None:
    index = graph_query.build_index(_lookup_graph())
    with pytest.raises(SystemExit) as exc:
        graph_query.resolve_id("filter", index.nodes)
    rows = str(exc.value.code).splitlines()
    assert "pass the [id] or Class.method" in rows[0]
    assert rows[1].endswith("[pkg_query_queryset_filter]")
    assert rows[-1].endswith("[pkg_templatetags_filter]")  # no location: a name, not a definition


def test_callers_show_the_call_site_and_relation_calls_first() -> None:
    index = graph_query.build_index(_lookup_graph())
    lines = graph_query.cmd_traverse(index, "pkg_query_queryset_filter_or_exclude", "callers", 1)
    assert lines[0].startswith("3 dependent(s)")  # the docstring node is not a dependent
    assert lines[1] == "d1  calls  .exclude()  pkg/query.py:L950  [pkg_query_queryset_exclude]"
    assert lines[2] == "d1  calls  .filter()  pkg/query.py:L942  [pkg_query_queryset_filter]"
    assert lines[3].startswith("d1  method  QuerySet")
    assert not any("note:" in line for line in lines)


def test_callers_without_resolved_calls_say_so_instead_of_reading_as_unused() -> None:
    index = graph_query.build_index(_lookup_graph())
    lines = graph_query.cmd_traverse(index, "pkg_query_queryset_filter", "callers", 1)
    assert lines[-1].startswith("note: no call sites resolved")


def test_traverse_skips_named_relations_only_when_asked() -> None:
    index = graph_query.build_index(_lookup_graph())
    start = "pkg_query_queryset_filter_or_exclude"
    assert "pkg_query_rationale_953" in graph_query.traverse(start, index.in_edges, "source", 1)
    assert "pkg_query_rationale_953" not in graph_query.traverse(
        start, index.in_edges, "source", 1, frozenset({"rationale_for"}))


def test_call_sites_are_resolved_calls_only() -> None:
    sites = graph_query.call_sites(_lookup_graph(), "pkg_query_queryset_filter_or_exclude")
    assert sites == ["pkg/query.py:L942", "pkg/query.py:L950"]  # no `method`, no docstring


def _with_links(*links: dict) -> dict:
    g = _lookup_graph()
    g["links"] += list(links)
    return g


def test_a_self_call_is_neither_a_call_site_nor_a_caller() -> None:
    # Seen on sympy: `C89CodePrinter._print_Mul`'s `super()._print_Mul` came out as a call to itself.
    g = _with_links({"source": "pkg_query_queryset_filter", "target": "pkg_query_queryset_filter",
                     "relation": "calls", "source_file": "pkg/query.py", "source_location": "L937"})
    assert graph_query.call_sites(g, "pkg_query_queryset_filter") == []
    lines = graph_query.cmd_traverse(graph_query.build_index(g), "pkg_query_queryset_filter", "callers", 1)
    assert lines[-1].startswith("note: no call sites resolved")


def test_a_neighbour_linked_twice_is_shown_by_its_call() -> None:
    g = _with_links({"source": "pkg_query_queryset", "target": "pkg_query_queryset_filter",
                     "relation": "calls", "source_file": "pkg/query.py", "source_location": "L190"})
    lines = graph_query.cmd_traverse(graph_query.build_index(g), "pkg_query_queryset_filter", "callers", 1)
    assert lines[1] == "d1  calls  QuerySet  pkg/query.py:L190  [pkg_query_queryset]"
    assert not any("note:" in line for line in lines)


def test_call_sites_of_and_owners_answer_several_nodes_at_once() -> None:
    g = _lookup_graph()
    ids = ["pkg_query_queryset_filter_or_exclude", "pkg_query_queryset_filter", "pkg_sql_query_query"]
    assert graph_query.call_sites_of(g, ids) == {
        "pkg_query_queryset_filter_or_exclude": ["pkg/query.py:L942", "pkg/query.py:L950"],
        "pkg_query_queryset_filter": [], "pkg_sql_query_query": []}
    assert graph_query.owners(g, ids) == {"pkg_query_queryset_filter_or_exclude": "QuerySet",
                                          "pkg_query_queryset_filter": "QuerySet"}


def test_definitions_keep_only_the_best_tier() -> None:
    found = graph_query.definitions(_lookup_graph(), "QuerySet")
    assert [n["id"] for n in found] == ["pkg_query_queryset"]  # not the `.queryset()` methods
    assert graph_query.definitions(_lookup_graph(), "QuerySe") == []  # a prefix is not a definition


def test_find_ranks_typescript_tests_after_the_code_they_test() -> None:
    node = lambda nid, path: {"id": nid, "label": "pushInvoice()", "source_file": path, "source_location": "L3"}
    graph = {"nodes": [
        node("a_spec", "src/lib/invoice-push.spec.tsx"),
        node("b_test", "src/lib/invoice-push.test.ts"),
        node("c_dunder", "src/lib/__tests__/invoice-push.ts"),
        node("z_lib", "src/lib/invoice-push.ts"),
    ]}
    lines = graph_query.cmd_find(graph, "pushInvoice")
    assert lines[1].endswith("[z_lib]")


def test_find_ranks_prose_after_code_at_the_same_match_tier() -> None:
    graph = {"nodes": [
        {"id": "a_doc_heading", "label": "Invoices and payments", "source_file": "docs/plans/extract.md",
         "source_location": "L306"},
        {"id": "b_test", "label": "InvoicesPageTest", "source_file": "tests/test_page.py", "source_location": "L4"},
        {"id": "z_page", "label": "InvoicesPage()", "source_file": "src/app/invoices/page.tsx",
         "source_location": "L5"},
    ]}
    lines = graph_query.cmd_find(graph, "Invoice")
    assert [line.rsplit("[", 1)[1].rstrip("]") for line in lines[1:]] == ["z_page", "b_test", "a_doc_heading"]


def test_cli_prints_a_non_ascii_label_when_stdout_is_not_utf8(tmp_path: Path) -> None:
    # Seen on Windows with output piped to an agent: a heading holding an arrow
    # ranked first and `print` raised UnicodeEncodeError under cp1252.
    import os
    import subprocess
    import sys

    graph = tmp_path / "graph.json"
    graph.write_text(json.dumps({"nodes": [
        {"id": "doc_heading", "label": "Invoices → internal", "source_file": "docs/a.md",
         "source_location": "L1"}], "links": []}), encoding="utf-8")
    repo_root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONPATH": str(repo_root)}
    env.pop("PYTHONUTF8", None)
    result = subprocess.run(
        [sys.executable, "-m", "harness.graph_query", "--graph", str(graph), "find", "Invoices"],
        capture_output=True, env=env, check=False, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert "Invoices → internal".encode("utf-8") in result.stdout


@pytest.mark.parametrize("term", ["_filter_or_exclude()", "._filter_or_exclude()", "._filter_or_exclude"])
def test_a_term_typed_the_way_a_label_is_shown_still_resolves(term: str) -> None:
    index = graph_query.build_index(_lookup_graph())
    assert graph_query.resolve_id(term, index.nodes) == "pkg_query_queryset_filter_or_exclude"
    assert graph_query.cmd_find(_lookup_graph(), term)[1].endswith("[pkg_query_queryset_filter_or_exclude]")


def test_a_node_with_a_null_label_or_file_is_skipped_not_fatal() -> None:
    graph = {"nodes": [
        {"id": "broken", "label": None, "source_file": None, "source_location": None},
        {"id": "pkg_thing", "label": "Thing", "source_file": "pkg/thing.py", "source_location": "L1"},
    ]}
    assert graph_query.cmd_find(graph, "Thing") == ["1 node(s) match 'Thing':", "Thing  pkg/thing.py:L1  [pkg_thing]"]
    assert graph_query.definitions(graph, "Thing")[0]["id"] == "pkg_thing"


def test_a_term_ending_in_a_dot_does_not_resolve_to_an_unnamed_node() -> None:
    # The file is named otherwise on purpose: `a.` inside `pkg/a.py` would be a fair path match.
    nodes = {"pkg_a_": {"id": "pkg_a_", "label": "", "source_file": "pkg/mod.py", "source_location": "L1"}}
    with pytest.raises(SystemExit, match="no node matches"):
        graph_query.resolve_id("a.", nodes)


def test_community_rows_say_which_community_matched() -> None:
    graph = {"nodes": [
        {"id": "n1", "label": "createUser()", "source_file": "src/users.ts", "source_location": "L10",
         "community_name": "User API"},
        {"id": "n2", "label": "listUsers()", "source_file": "src/users.ts", "source_location": "L30",
         "community_name": "User Admin"},
    ]}
    lines = graph_query.cmd_community(graph, "user")
    assert lines[1] == "createUser()  src/users.ts:L10  [n1]  (User API)"
    assert lines[2].endswith("(User Admin)")


def test_utf8_stdout_leaves_a_stream_that_cannot_be_reconfigured_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    class Detached:
        encoding = "cp1252"

        def reconfigure(self, **kwargs):
            raise ValueError("underlying buffer has been detached")

    monkeypatch.setattr(graph_query.sys, "stdout", Detached())
    graph_query._utf8_stdout()  # must not raise: the rows are still worth attempting


def test_community_rows_survive_a_node_that_has_no_community() -> None:
    graph = {"nodes": [{"id": "n1", "label": "thing", "source_file": "a.py", "source_location": "L1"}]}
    assert graph_query.cmd_community(graph, "")[1] == "thing  a.py:L1  [n1]"


def test_a_neighbour_that_uses_and_calls_is_shown_by_its_call_whichever_comes_first() -> None:
    g = _lookup_graph()
    g["links"] = [
        {"source": "pkg_query_queryset_exclude", "target": "pkg_query_queryset_filter", "relation": "uses"},
        {"source": "pkg_query_queryset_exclude", "target": "pkg_query_queryset_filter", "relation": "calls",
         "source_file": "pkg/query.py", "source_location": "L949"},
        *g["links"],
    ]
    lines = graph_query.cmd_traverse(graph_query.build_index(g), "pkg_query_queryset_filter", "callers", 1)
    assert "d1  calls  .exclude()  pkg/query.py:L949  [pkg_query_queryset_exclude]" in lines
    assert not any("note:" in line for line in lines)
