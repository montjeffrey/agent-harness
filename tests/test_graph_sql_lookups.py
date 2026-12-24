"""A SQL file that names a table it does not create gives graphify a second
node for that table, with no source file. Lookups must answer with the table."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from harness import graph_query, graph_sql, mcp_server, memory_graph

CREATE = "db/migrations/001_create.sql"


class _Graph:
    """Builds a graph in the shape graphify writes for SQL."""

    def __init__(self) -> None:
        self.nodes: list[dict[str, Any]] = []
        self.links: list[dict[str, Any]] = []

    def node(self, nid: str, label: str, path: str = "", line: int | None = None, **more: Any) -> str:
        self.nodes.append({
            "id": nid, "label": label, "source_file": path,
            "source_location": f"L{line}" if line else "", **more,
        })
        return nid

    def link(self, source: str, target: str, relation: str, path: str, line: int) -> None:
        self.links.append({
            "source": source, "target": target, "relation": relation,
            "source_file": path, "source_location": f"L{line}",
        })

    def use(self, label: str, path: str, line: int = 9) -> str:
        """A view in ``path`` that reads ``label``, which ``path`` does not create."""
        stem = path.replace("/", "_").replace(".", "_")
        view = self.node(f"{stem}_view", f"{Path(path).stem}_view", path, line)
        stub = self.node(f"{stem}_{label.replace('.', '_')}", label)
        self.link(view, stub, "reads_from", path, line)
        return stub

    def data(self) -> dict[str, Any]:
        return {"nodes": self.nodes, "links": self.links}

    def ask(self, tmp_path: Path, command: str, term: str) -> list[str]:
        path = tmp_path / "graph.json"
        path.write_text(json.dumps(self.data()), encoding="utf-8")
        return graph_query.query(command, term, graph=path, memory="off")


@pytest.fixture
def orders() -> _Graph:
    g = _Graph()
    g.node("create_orders", "orders", CREATE, 3)
    g.use("public.orders", "db/migrations/002_report.sql")
    g.use("orders", "db/migrations/003_audit.sql")
    g.use('"public"."Orders"', "db/migrations/004_quoted.sql")
    return g


@pytest.mark.parametrize("term", ["orders", "public.orders", "PUBLIC.Orders", '"public"."orders"'])
def test_callers_of_a_table_are_every_file_that_uses_it(orders: _Graph, tmp_path: Path, term: str) -> None:
    lines = orders.ask(tmp_path, "callers", term)

    assert lines[0] == "3 dependent(s) of create_orders:"
    assert all(any(f"00{n}_" in line and ":L9" in line for line in lines) for n in (2, 3, 4))


@pytest.mark.parametrize("command, needle", [("impact", "3 transitive"), ("node", "in-edges: 3")])
def test_impact_and_node_use_the_same_table(orders: _Graph, tmp_path: Path, command: str, needle: str) -> None:
    assert any(needle in line for line in orders.ask(tmp_path, command, "public.orders"))


def test_find_shows_the_table_and_no_empty_rows(orders: _Graph, tmp_path: Path) -> None:
    orders.node("page", "ordersPage", "web/orders.ts", 4)

    lines = orders.ask(tmp_path, "find", "orders")

    assert lines[1] == f"orders  {CREATE}:L3  [create_orders]"
    assert any("ordersPage" in line for line in lines)
    assert not any("  :  " in line for line in lines)


def test_tables_with_one_name_in_two_schemas_stay_apart(orders: _Graph, tmp_path: Path) -> None:
    orders.node("create_raw", "raw_import.orders", "db/migrations/005_raw.sql", 7)
    orders.use("raw_import.orders", "db/migrations/006_load.sql")

    assert orders.ask(tmp_path, "callers", "orders")[0] == "3 dependent(s) of create_orders:"
    assert orders.ask(tmp_path, "callers", "raw_import.orders")[0] == "1 dependent(s) of create_raw:"


def test_a_table_created_again_in_a_test_resolves_to_the_migration(orders: _Graph, tmp_path: Path) -> None:
    orders.node("test_orders", "orders", "db/tests/access.test.sql", 12)

    assert orders.ask(tmp_path, "callers", "orders")[0] == "3 dependent(s) of create_orders:"
    found = orders.ask(tmp_path, "find", "orders")
    assert "create_orders" in found[1] and any("access.test.sql:L12" in line for line in found)


def test_a_table_rebuilt_by_a_later_migration_resolves_to_the_newest(orders: _Graph, tmp_path: Path) -> None:
    orders.node("rebuild_orders", "public.orders", "db/migrations/009_rebuild.sql", 5)

    for term in ("orders", "public.orders"):
        assert orders.ask(tmp_path, "callers", term)[0] == "3 dependent(s) of rebuild_orders:"


def test_uses_of_the_older_definition_count_for_the_newest(orders: _Graph, tmp_path: Path) -> None:
    orders.node("first_view", "first_view", CREATE, 20)
    orders.link("first_view", "create_orders", "reads_from", CREATE, 20)
    orders.link("file", "create_orders", "contains", CREATE, 3)
    orders.node("rebuild_orders", "public.orders", "db/migrations/009_rebuild.sql", 5)
    orders.node("test_orders", "orders", "db/tests/access.test.sql", 12)
    orders.node("test_view", "test_view", "db/tests/access.test.sql", 14)
    orders.link("test_view", "test_orders", "reads_from", "db/tests/access.test.sql", 14)

    lines = orders.ask(tmp_path, "callers", "orders")

    assert lines[0] == "4 dependent(s) of rebuild_orders:"
    assert any(f"{CREATE}:L20" in line for line in lines)
    assert not any("test_view" in line for line in lines)


def test_a_use_that_lost_its_link_is_not_a_blank_row(orders: _Graph, tmp_path: Path) -> None:
    orders.node("unlinked", "public.orders")
    orders.node("other", "somewhere_else")

    found = orders.ask(tmp_path, "find", "orders")

    assert not any("unlinked" in line for line in found)
    assert "1 node(s)" in orders.ask(tmp_path, "find", "somewhere_else")[0]


def test_a_table_created_by_two_unrelated_files_is_not_guessed(tmp_path: Path) -> None:
    g = _Graph()
    g.node("shop_items", "items", "shop/schema.sql", 1)
    g.node("stock_items", "items", "stock/schema.sql", 1)
    g.use("items", "reports/a.sql")
    g.use("items", "reports/b.sql")

    found = g.ask(tmp_path, "find", "items")

    assert [line.split("  ")[1] for line in found[1:3]] == ["shop/schema.sql:L1", "stock/schema.sql:L1"]
    assert sum("named in reports/a.sql:L9 and 1 more file" in line for line in found) == 1
    with pytest.raises(ValueError, match="ambiguous"):
        g.ask(tmp_path, "callers", "items")


def test_a_name_created_nowhere_is_one_row_after_every_real_result(tmp_path: Path) -> None:
    g = _Graph()
    for n in range(3):
        g.use("new_rows", f"db/migrations/01{n}_trigger.sql")
    g.node("helper", "new_rows_helper", "web/rows.ts", 2)

    found = g.ask(tmp_path, "find", "new_rows")

    assert found[0].startswith("2 node(s)")
    assert "web/rows.ts:L2" in found[1]
    assert "named in db/migrations/010_trigger.sql:L9 and 2 more files" in found[2]
    assert g.ask(tmp_path, "callers", "new_rows")[0].startswith("3 dependent(s)")


def test_a_temporary_table_is_not_the_real_one(orders: _Graph, tmp_path: Path) -> None:
    orders.use("pg_temp.orders", "db/migrations/007_scratch.sql")

    assert orders.ask(tmp_path, "callers", "orders")[0] == "3 dependent(s) of create_orders:"


def test_an_index_or_trigger_with_the_tables_name_is_not_the_table(orders: _Graph, tmp_path: Path) -> None:
    orders.node("orders_index", "orders", "db/migrations/008_index.sql", 2)
    orders.link("orders_index", "create_orders", "indexes", "db/migrations/008_index.sql", 2)

    lines = orders.ask(tmp_path, "callers", "public.orders")

    assert lines[0] == "4 dependent(s) of create_orders:"


def test_a_symbol_in_code_with_the_same_name_is_still_offered(orders: _Graph, tmp_path: Path) -> None:
    orders.node("code", "orders", "web/store.ts", 8)

    with pytest.raises(ValueError, match="ambiguous") as stopped:
        orders.ask(tmp_path, "callers", "orders")

    assert "web/store.ts:L8" in str(stopped.value) and f"{CREATE}:L3" in str(stopped.value)
    assert orders.ask(tmp_path, "callers", "public.orders")[0] == "3 dependent(s) of create_orders:"


def test_a_function_keeps_its_own_answer(tmp_path: Path) -> None:
    g = _Graph()
    g.node("fn", "public.close_order()", "db/migrations/002_fn.sql", 6)

    assert "db/migrations/002_fn.sql:L6" in g.ask(tmp_path, "find", "close_order")[1]
    assert "db/migrations/002_fn.sql:L6" in g.ask(tmp_path, "node", "close_order")[0]


def test_a_graph_without_sql_is_returned_as_it_is() -> None:
    g = _Graph()
    g.node("app", "App", "web/app.ts", 1)
    g.node("react", "react", external=True, type="module")
    g.link("app", "react", "imports_from", "web/app.ts", 1)
    data = g.data()

    assert graph_sql.fold_references(data) is data


def test_the_loaded_graph_is_not_changed_in_place(orders: _Graph) -> None:
    data = orders.data()
    before = copy.deepcopy(data)

    folded = graph_sql.fold_references(data)

    assert data == before and len(folded["nodes"]) == len(before["nodes"]) - 3


@pytest.mark.parametrize("broken", [
    {"nodes": "x"}, {}, {"nodes": [{"id": "a"}, "x"], "links": [1, {"source": []}]},
    {"nodes": [{"id": "a", "label": None, "source_file": 5}], "links": [{"source": "a", "source_file": "x.sql"}]},
])
def test_a_malformed_graph_passes_through_for_the_loader_to_report(broken: dict[str, Any]) -> None:
    assert graph_sql.fold_references(broken) is broken


def test_the_mcp_tools_give_the_same_answers(
    orders: _Graph, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "graph.json"
    path.write_text(json.dumps(orders.data()), encoding="utf-8")
    monkeypatch.setattr(mcp_server, "_GRAPH_OVERRIDE", None)
    monkeypatch.setattr(mcp_server, "_discover_graph_path", lambda: path)

    def ask(tool: str) -> str:
        return mcp_server.dispatch(tool, {"term": "public.orders", "memory": "off"})

    assert ask("graph_callers").startswith("3 dependent(s) of create_orders:")
    assert ask("graph_impact").startswith("3 transitive dependent(s) of create_orders:")
    assert ask("graph_node").startswith(f"orders  {CREATE}:L3")
    assert f"orders  {CREATE}:L3" in ask("graph_find").splitlines()[1]


# ------------------------------------------------------ beside other symbols


def test_a_code_name_typed_exactly_is_not_the_table_in_another_case(orders: _Graph, tmp_path: Path) -> None:
    orders.node("const", "ORDERS", "web/constants.ts", 8)
    orders.node("page", "page", "web/page.ts", 2)
    orders.link("page", "const", "references", "web/page.ts", 2)

    assert orders.ask(tmp_path, "callers", "ORDERS")[0] == "1 dependent(s) of const:"
    assert "web/constants.ts:L8" in orders.ask(tmp_path, "find", "ORDERS")[1]
    assert orders.ask(tmp_path, "callers", "orders")[0] == "3 dependent(s) of create_orders:"


def test_a_node_other_code_uses_is_not_taken_for_a_table(orders: _Graph, tmp_path: Path) -> None:
    orders.node("app", "app", "svc/app.py", 1)
    orders.node("sourceless", "orders")
    orders.link("app", "sourceless", "calls", "svc/app.py", 1)
    orders.link("app", "sourceless", "references", "db/migrations/010_x.sql", 4)

    assert orders.ask(tmp_path, "callers", "public.orders")[0] == "3 dependent(s) of create_orders:"


def test_a_function_is_not_the_table_a_file_reads(tmp_path: Path) -> None:
    g = _Graph()
    g.node("fn", "public.audit_log()", "db/migrations/001_fn.sql", 6)
    g.use("audit_log", "db/migrations/002_report.sql")

    found = g.ask(tmp_path, "find", "audit_log")

    assert any("named in db/migrations/002_report.sql:L9" in line for line in found)
    assert g.ask(tmp_path, "callers", "fn")[0] == "0 dependent(s) of fn:"


def test_an_id_from_an_earlier_answer_still_works(orders: _Graph, tmp_path: Path) -> None:
    assert orders.ask(tmp_path, "callers", "db_migrations_002_report_sql_public_orders")[0] == (
        "3 dependent(s) of create_orders:")


def test_one_use_named_two_ways_counts_once(orders: _Graph, tmp_path: Path) -> None:
    view = "db_migrations_002_report_sql_view"
    orders.node("bare", "orders")
    orders.link(view, "bare", "reads_from", "db/migrations/002_report.sql", 9)

    assert any("in-edges: 3 " in line for line in orders.ask(tmp_path, "node", "orders"))


@pytest.mark.parametrize("older, newer", [
    ("db/migration/V2__create.sql", "db/migration/V10__rebuild.sql"),
    ("prisma/migrations/20250101_init/migration.sql", "prisma/migrations/20250301_rebuild/migration.sql"),
])
def test_migration_order_follows_the_tool_that_wrote_them(tmp_path: Path, older: str, newer: str) -> None:
    g = _Graph()
    g.node("old", "orders", older, 1)
    g.node("new", "orders", newer, 1)
    g.use("orders", "reports/a.sql")

    assert g.ask(tmp_path, "callers", "orders")[0] == "1 dependent(s) of new:"


def test_two_databases_under_one_migrations_folder_are_not_one(tmp_path: Path) -> None:
    g = _Graph()
    g.node("shop", "items", "db/migrations/shop/001.sql", 1)
    g.node("stock", "items", "db/migrations/stock/001.sql", 1)

    with pytest.raises(ValueError, match="ambiguous"):
        g.ask(tmp_path, "callers", "items")


@pytest.mark.parametrize("term", ["orders_total", "public.orders_total"])
def test_memory_notes_count_the_same_dependents(tmp_path: Path, term: str) -> None:
    g = _Graph()
    g.node("create", "orders_total", CREATE, 3)
    g.node("rebuild", "public.orders_total", "db/migrations/009_rebuild.sql", 5)
    g.node("copy", "orders_total", "db/tests/access.test.sql", 2)
    g.use("public.orders_total", "db/migrations/002_report.sql")
    g.use("orders_total", "db/migrations/003_audit.sql")
    path = tmp_path / "graph.json"
    path.write_text(json.dumps(g.data()), encoding="utf-8")
    annotate, _ = memory_graph.build_annotator(tmp_path, graph_path=path, check_health=False)
    assert annotate is not None

    (note,) = annotate({"summary": f"Never rename `{term}`."})

    assert note["node_id"] == "rebuild" and note["dependents"] == 2
    assert g.ask(tmp_path, "impact", term)[0] == "2 transitive dependent(s) of rebuild:"


def test_a_memory_note_does_not_take_a_code_name_for_a_table(tmp_path: Path) -> None:
    g = _Graph()
    g.node("fn", "run_report()", "svc/report.py", 4)
    path = tmp_path / "graph.json"
    path.write_text(json.dumps(g.data()), encoding="utf-8")
    annotate, _ = memory_graph.build_annotator(tmp_path, graph_path=path, check_health=False)
    assert annotate is not None

    assert annotate({"summary": "Call `main.run_report` first."}) == ()
