"""Offline unit tests for HydraDBManager."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from unittest.mock import patch

import pytest

from blarify.mcp_server.config import MCPServerConfig
from blarify.mcp_server.server import BlarifyMCPServer
from blarify.repositories.graph_db_manager.dtos.node_found_by_name_type import NodeFoundByNameTypeDto
from blarify.repositories.graph_db_manager.dtos.node_search_result_dto import ReferenceSearchResultDTO
from blarify.repositories.graph_db_manager.hydradb_manager import HydraDBManager, hydradb_vertex_id


def _expected_vertex_id(node_id: str, repo_id: str, entity_id: str, environment: str) -> int:
    key = f"{entity_id}|{repo_id}|{environment}|{node_id}"
    return int.from_bytes(hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest(), "big") & ((1 << 60) - 1)


class FakeRecord:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def data(self) -> dict[str, Any]:
        return dict(self._data)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]


class FakeResult:
    def __init__(self, records: list[FakeRecord] | None = None) -> None:
        self._records = records or []

    def __iter__(self):
        return iter(self._records)

    def data(self) -> list[dict[str, Any]]:
        return [record.data() for record in self._records]


class FakeTransaction:
    def __init__(self, session: FakeSession) -> None:
        self._session = session

    def run(self, query: Any, parameters: dict[str, Any] | None = None, **kwargs: Any) -> FakeResult:
        return self._session.run(query, parameters, **kwargs)


class FakeSession:
    def __init__(self, driver: FakeDriver) -> None:
        self._driver = driver

    def __enter__(self) -> FakeSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def run(self, query: Any, parameters: dict[str, Any] | None = None, **kwargs: Any) -> FakeResult:
        text = str(query)
        metadata = getattr(query, "metadata", None)
        bound = dict(parameters or {})
        bound.update(kwargs)
        self._driver.calls.append(
            {
                "query": text,
                "parameters": bound,
                "metadata": metadata,
                "database": self._driver.last_database,
            }
        )
        records = self._driver.queued_records.pop(0) if self._driver.queued_records else []
        return FakeResult(records)

    def execute_write(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(FakeTransaction(self), *args, **kwargs)

    def execute_read(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(FakeTransaction(self), *args, **kwargs)


class FakeDriver:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.queued_records: list[list[FakeRecord]] = []
        self.closed = False
        self.last_database: str | None = None
        self.session_databases: list[str | None] = []

    def session(self, database: str | None = None, **kwargs: Any) -> FakeSession:
        self.last_database = database
        self.session_databases.append(database)
        return FakeSession(self)

    def close(self) -> None:
        self.closed = True

    def queue(self, records: list[dict[str, Any]]) -> None:
        self.queued_records.append([FakeRecord(record) for record in records])


def _node(
    node_id: str,
    node_type: str = "FUNCTION",
    extra_labels: list[str] | None = None,
    **attributes: Any,
) -> dict[str, Any]:
    attrs = {
        "node_id": node_id,
        "hashed_id": node_id,
        "name": attributes.pop("name", node_id),
        "path": attributes.pop("path", f"file:///{node_id}.py"),
        "node_path": attributes.pop("node_path", node_id),
        "start_line": attributes.pop("start_line", 1),
        "end_line": attributes.pop("end_line", 2),
        "text": attributes.pop("text", "pass"),
        "file_node_id": attributes.pop("file_node_id", "file-1"),
        "diff_identifier": attributes.pop("diff_identifier", "0"),
        "label": node_type,
    }
    attrs.update(attributes)
    return {"type": node_type, "extra_labels": extra_labels or [], "attributes": attrs}


def _manager(driver: FakeDriver | None = None, **kwargs: Any) -> tuple[HydraDBManager, FakeDriver]:
    fake = driver or FakeDriver()
    defaults: dict[str, Any] = {
        "repo_id": "repo-1",
        "entity_id": "entity-1",
        "uri": "bolt://127.0.0.1:7687",
        "user": "neo4j",
        "password": "",
        "database": "default",
        "driver": fake,
    }
    defaults.update(kwargs)
    return HydraDBManager(**defaults), fake


class TestHydraDBManagerInit:
    def test_init_from_explicit_args_allows_empty_password(self) -> None:
        manager, driver = _manager(password="")
        assert manager.uri == "bolt://127.0.0.1:7687"
        assert manager.user == "neo4j"
        assert manager.password == ""
        assert manager.database == "default"
        assert manager.repo_id == "repo-1"
        assert manager.entity_id == "entity-1"
        manager.close()
        assert driver.closed is True

    def test_init_from_env_vars(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HYDRADB_URI", "bolt://hydradb.example:7687")
        monkeypatch.setenv("HYDRADB_USERNAME", "hydra-user")
        monkeypatch.setenv("HYDRADB_PASSWORD", "secret")
        monkeypatch.setenv("HYDRADB_DATABASE", "graphs")
        monkeypatch.setenv("HYDRADB_SCOPE", "tenant-a")
        fake = FakeDriver()
        with patch("blarify.repositories.graph_db_manager.hydradb_manager.GraphDatabase.driver", return_value=fake) as ctor:
            manager = HydraDBManager(repo_id="repo-1", entity_id="entity-1")
        ctor.assert_called_once()
        assert ctor.call_args.args[0] == "bolt://hydradb.example:7687"
        assert ctor.call_args.kwargs["auth"] == ("hydra-user", "secret")
        assert manager.database == "graphs"
        assert manager.scope == "tenant-a"
        manager.close()

    def test_init_defaults_when_env_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("HYDRADB_URI", raising=False)
        monkeypatch.delenv("HYDRADB_USERNAME", raising=False)
        monkeypatch.delenv("HYDRADB_PASSWORD", raising=False)
        monkeypatch.delenv("HYDRADB_DATABASE", raising=False)
        monkeypatch.delenv("HYDRADB_SCOPE", raising=False)
        fake = FakeDriver()
        with patch("blarify.repositories.graph_db_manager.hydradb_manager.GraphDatabase.driver", return_value=fake) as ctor:
            manager = HydraDBManager(repo_id="repo-1")
        assert ctor.call_args.args[0] == "bolt://127.0.0.1:7687"
        assert ctor.call_args.kwargs["auth"] == ("neo4j", "")
        assert manager.database == "default"
        assert manager.scope is None
        manager.close()

    def test_missing_uri_raises(self) -> None:
        with pytest.raises(ValueError, match="uri"):
            HydraDBManager(uri="", driver=FakeDriver())

    def test_context_manager_closes_driver(self) -> None:
        fake = FakeDriver()
        with HydraDBManager(repo_id="repo-1", driver=fake, uri="bolt://127.0.0.1:7687", password=""):
            assert fake.closed is False
        assert fake.closed is True

    def test_batch_size_is_clamped(self) -> None:
        manager, _ = _manager(batch_size=5000)
        assert manager.batch_size == 1000
        manager, _ = _manager(batch_size=0)
        assert manager.batch_size == 1


class TestHydraDBVertexIds:
    def test_vertex_id_is_deterministic_60_bit_integer(self) -> None:
        first = hydradb_vertex_id("abc", repo_id="repo-1", entity_id="entity-1", environment="main")
        second = hydradb_vertex_id("abc", repo_id="repo-1", entity_id="entity-1", environment="main")
        assert first == second
        assert first == _expected_vertex_id("abc", "repo-1", "entity-1", "main")
        assert 0 <= first < (1 << 60)

    def test_create_nodes_and_create_edges_share_vertex_ids(self) -> None:
        manager, driver = _manager()
        manager.create_nodes([_node("node-a"), _node("node-b", node_type="CLASS")])
        manager.create_edges([{"sourceId": "node-a", "targetId": "node-b", "type": "CALLS", "scopeText": ""}])

        node_rows = []
        edge_rows = []
        for call in driver.calls:
            rows = call["parameters"].get("rows", [])
            if "MERGE (n {id: row.vertex_id})" in call["query"]:
                node_rows.extend(rows)
            if "source_vertex" in call["query"]:
                edge_rows.extend(rows)

        node_ids = {row["node_id"]: row["vertex_id"] for row in node_rows}
        assert node_ids["node-a"] == manager.vertex_id_for_node("node-a")
        assert node_ids["node-b"] == manager.vertex_id_for_node("node-b")
        assert edge_rows[0]["source_vertex"] == node_ids["node-a"]
        assert edge_rows[0]["destination_vertex"] == node_ids["node-b"]


class TestHydraDBCreateNodes:
    def test_create_nodes_requires_repo_id(self) -> None:
        manager, _ = _manager(repo_id=None)
        with pytest.raises(ValueError, match="repo_id"):
            manager.create_nodes([_node("node-a")])

    def test_create_nodes_uses_unwind_merge_without_label_or_apoc(self) -> None:
        manager, driver = _manager()
        manager.create_nodes([_node("node-a")])
        assert driver.calls
        query = driver.calls[0]["query"]
        assert "UNWIND $rows AS row" in query
        assert "MERGE (n {id: row.vertex_id})" in query
        assert "MERGE (n:" not in query
        assert "apoc" not in query.lower()
        assert "SET n:NODE" in query
        row = driver.calls[0]["parameters"]["rows"][0]
        assert row["node_id"] == "node-a"
        assert row["hashed_id"] == "node-a"
        assert row["repoId"] == "repo-1"
        assert row["entityId"] == "entity-1"
        assert row["environment"] == "main"
        assert "FUNCTION" in row["node_labels"]
        assert "NODE" in row["node_labels"]

    def test_create_nodes_groups_by_label_set(self) -> None:
        manager, driver = _manager()
        manager.create_nodes(
            [
                _node("fn-1", node_type="FUNCTION"),
                _node("cls-1", node_type="CLASS"),
                _node("fn-2", node_type="FUNCTION"),
            ]
        )
        queries = [call["query"] for call in driver.calls]
        assert len(queries) == 2
        function_call = next(call for call in driver.calls if "SET n:FUNCTION" in call["query"] or "n:FUNCTION" in call["query"])
        class_call = next(call for call in driver.calls if "n:CLASS" in call["query"])
        assert len(function_call["parameters"]["rows"]) == 2
        assert len(class_call["parameters"]["rows"]) == 1

    def test_create_nodes_chunks_at_batch_size(self) -> None:
        manager, driver = _manager(batch_size=1000)
        nodes = [_node(f"node-{i}") for i in range(1001)]
        manager.create_nodes(nodes)
        assert len(driver.calls) == 2
        assert len(driver.calls[0]["parameters"]["rows"]) == 1000
        assert len(driver.calls[1]["parameters"]["rows"]) == 1

    def test_create_nodes_sanitizes_values_and_omits_none(self) -> None:
        manager, driver = _manager()
        manager.create_nodes(
            [
                _node(
                    "node-a",
                    extra_labels=["needs-sanitize"],
                    metadata={"k": "v"},
                    missing=None,
                    flag=True,
                    count=3,
                )
            ]
        )
        row = driver.calls[0]["parameters"]["rows"][0]
        assert "missing" not in row
        assert row["flag"] is True
        assert row["count"] == 3
        assert row["metadata"] == json.dumps({"k": "v"})
        assert "needs_sanitize" in driver.calls[0]["query"] or "NEEDS_SANITIZE" in "".join(row["node_labels"])

    def test_create_nodes_forwards_scope_metadata(self) -> None:
        manager, driver = _manager(scope="tenant-a")
        manager.create_nodes([_node("node-a")])
        assert driver.calls[0]["metadata"] == {"hydradb.scope": "tenant-a"}
        assert driver.session_databases[0] == "default"


class TestHydraDBCreateEdges:
    def test_create_edges_requires_repo_id(self) -> None:
        manager, _ = _manager(repo_id=None)
        with pytest.raises(ValueError, match="repo_id"):
            manager.create_edges([{"sourceId": "a", "targetId": "b", "type": "CALLS"}])

    def test_create_edges_uses_matched_endpoint_merge(self) -> None:
        manager, driver = _manager()
        manager.create_edges(
            [
                {
                    "sourceId": "node-a",
                    "targetId": "node-b",
                    "type": "CALLS",
                    "scopeText": "mod.fn",
                    "startLine": 10,
                }
            ]
        )
        query = driver.calls[0]["query"]
        assert "UNWIND $rows AS row" in query
        assert "MATCH (s {id: row.source_vertex}), (d {id: row.destination_vertex})" in query
        assert "MERGE (s)-[r:CALLS {id: row.relationship_vertex}]->(d)" in query
        assert "apoc" not in query.lower()
        row = driver.calls[0]["parameters"]["rows"][0]
        assert row["source_vertex"] == manager.vertex_id_for_node("node-a")
        assert row["destination_vertex"] == manager.vertex_id_for_node("node-b")
        assert isinstance(row["relationship_vertex"], int)
        assert 0 <= row["relationship_vertex"] < (1 << 60)
        assert row["scopeText"] == "mod.fn"
        assert row["startLine"] == 10

    def test_create_edges_groups_by_relationship_type(self) -> None:
        manager, driver = _manager()
        manager.create_edges(
            [
                {"sourceId": "a", "targetId": "b", "type": "CALLS"},
                {"sourceId": "a", "targetId": "c", "type": "IMPORTS"},
                {"sourceId": "b", "targetId": "c", "type": "CALLS"},
            ]
        )
        assert len(driver.calls) == 2
        calls_query = next(call for call in driver.calls if "r:CALLS" in call["query"])
        imports_query = next(call for call in driver.calls if "r:IMPORTS" in call["query"])
        assert len(calls_query["parameters"]["rows"]) == 2
        assert len(imports_query["parameters"]["rows"]) == 1

    def test_create_edges_chunks_at_batch_size(self) -> None:
        manager, driver = _manager(batch_size=1000)
        edges = [{"sourceId": f"s{i}", "targetId": f"t{i}", "type": "CALLS"} for i in range(1001)]
        manager.create_edges(edges)
        assert len(driver.calls) == 2
        assert len(driver.calls[0]["parameters"]["rows"]) == 1000
        assert len(driver.calls[1]["parameters"]["rows"]) == 1

    def test_create_edges_omits_set_when_no_extra_properties(self) -> None:
        manager, driver = _manager()
        manager.create_edges([{"sourceId": "a", "targetId": "b", "type": "CONTAINS"}])
        query = driver.calls[0]["query"]
        assert "SET r." not in query


class TestHydraDBReadsAndDeletes:
    def test_detatch_delete_nodes_with_path(self) -> None:
        manager, driver = _manager()
        driver.queue([{"vertex_id": 11}, {"vertex_id": 12}])
        manager.detatch_delete_nodes_with_path("file:///src/a.py")
        match_call = driver.calls[0]
        assert "path" in match_call["query"]
        assert match_call["parameters"]["path"] == "file:///src/a.py"
        assert match_call["parameters"]["repo_id"] == "repo-1"
        assert match_call["parameters"]["entity_id"] == "entity-1"
        delete_calls = [call for call in driver.calls if "DETACH DELETE" in call["query"]]
        assert delete_calls
        assert "UNWIND $rows AS row" in delete_calls[0]["query"]
        assert delete_calls[0]["parameters"]["rows"] == [{"vertex_id": 11}, {"vertex_id": 12}]

    def test_query_injects_repo_and_entity_and_scope(self) -> None:
        manager, driver = _manager(scope="tenant-a")
        driver.queue([{"ok": True}])
        result = manager.query("MATCH (n:NODE {entityId: $entity_id}) RETURN n.node_id AS node_id")
        assert result == [{"ok": True}]
        call = driver.calls[0]
        assert call["parameters"]["repo_ids"] == ["repo-1"]
        assert call["parameters"]["repo_id"] == "repo-1"
        assert call["parameters"]["entity_id"] == "entity-1"
        assert call["metadata"] == {"hydradb.scope": "tenant-a"}

    def test_query_does_not_override_explicit_parameters(self) -> None:
        manager, driver = _manager()
        driver.queue([])
        manager.query(
            "MATCH (n:NODE) RETURN n.node_id AS node_id",
            parameters={"repo_id": "other", "entity_id": "other-entity", "repo_ids": ["other"]},
        )
        params = driver.calls[0]["parameters"]
        assert params["repo_id"] == "other"
        assert params["entity_id"] == "other-entity"
        assert params["repo_ids"] == ["other"]

    def test_get_node_by_id_returns_reference_dto(self) -> None:
        manager, driver = _manager()
        driver.queue(
            [
                {
                    "node_id": "node-a",
                    "node_name": "alpha",
                    "file_path": "file:///a.py",
                    "node_path": "a.py/alpha",
                    "start_line": 1,
                    "end_line": 4,
                    "text": "def alpha(): pass",
                    "file_node_id": "file-1",
                    "node_labels": ["NODE", "FUNCTION"],
                }
            ]
        )
        driver.queue(
            [
                {
                    "node_id": "node-b",
                    "node_name": "beta",
                    "node_type": ["NODE", "FUNCTION"],
                    "relationship_type": "CALLS",
                }
            ]
        )
        driver.queue(
            [
                {
                    "node_id": "node-c",
                    "node_name": "gamma",
                    "node_type": ["NODE", "CLASS"],
                    "relationship_type": "CONTAINS",
                }
            ]
        )
        driver.queue([{"documentation": "does alpha"}])
        result = manager.get_node_by_id("node-a")
        assert isinstance(result, ReferenceSearchResultDTO)
        assert result.node_id == "node-a"
        assert result.node_name == "alpha"
        assert result.node_labels == ["NODE", "FUNCTION"]
        assert result.outbound_relations is not None
        assert result.outbound_relations[0].node_id == "node-b"
        assert result.inbound_relations is not None
        assert result.inbound_relations[0].relationship_type == "CONTAINS"
        queries = " ".join(call["query"] for call in driver.calls)
        assert "RETURN *" not in queries
        assert "]->(" in queries or ")-[" in queries
        assert "-[" in queries and "]->" in queries

    def test_get_node_by_id_missing_raises(self) -> None:
        manager, driver = _manager()
        driver.queue([])
        with pytest.raises(ValueError, match="node-missing"):
            manager.get_node_by_id("node-missing")

    def test_get_node_by_name_and_type(self) -> None:
        manager, driver = _manager()
        driver.queue(
            [
                {
                    "node_id": "node-a",
                    "node_name": "alpha",
                    "node_type": ["NODE", "FUNCTION"],
                    "file_path": "file:///a.py",
                    "code": "def alpha(): pass",
                }
            ]
        )
        result = manager.get_node_by_name_and_type("alpha", "FUNCTION")
        assert result == [
            NodeFoundByNameTypeDto(
                node_id="node-a",
                node_name="alpha",
                node_type=["NODE", "FUNCTION"],
                file_path="file:///a.py",
                code="def alpha(): pass",
            )
        ]
        params = driver.calls[0]["parameters"]
        assert params["name"] == "alpha"
        assert params["node_type"] == "FUNCTION"

    def test_get_nodes_by_name_type_and_path_filters_path_in_python(self) -> None:
        manager, driver = _manager()
        driver.queue(
            [
                {
                    "node_id": "node-a",
                    "node_name": "alpha",
                    "node_type": ["NODE", "FUNCTION"],
                    "file_path": "file:///src/a.py",
                    "code": "a",
                },
                {
                    "node_id": "node-b",
                    "node_name": "beta",
                    "node_type": ["NODE", "FUNCTION"],
                    "file_path": "file:///lib/b.py",
                    "code": "b",
                },
            ]
        )
        result = manager.get_nodes_by_name_type_and_path("FUNCTION", path_contains="src/")
        assert [node.node_id for node in result] == ["node-a"]
        assert "CONTAINS" not in driver.calls[0]["query"]


class TestHydraDBMCPWiring:
    def test_mcp_config_accepts_hydradb(self) -> None:
        config = MCPServerConfig(
            root_path="/tmp/repo",
            db_type="hydradb",
            hydradb_uri="bolt://127.0.0.1:7687",
            hydradb_username="neo4j",
            hydradb_password="",
            hydradb_database="default",
            hydradb_scope="tenant-a",
        )
        config.validate_for_db_type()
        assert config.db_type == "hydradb"
        assert config.hydradb_scope == "tenant-a"

    def test_mcp_initialize_db_manager_returns_hydradb_manager(self) -> None:
        config = MCPServerConfig(
            root_path="/tmp/repo",
            entity_id="entity-1",
            db_type="hydradb",
            hydradb_uri="bolt://127.0.0.1:7687",
            hydradb_username="neo4j",
            hydradb_password="",
        )
        server = BlarifyMCPServer(config)
        fake = FakeDriver()
        with patch("blarify.repositories.graph_db_manager.hydradb_manager.GraphDatabase.driver", return_value=fake):
            manager = server._initialize_db_manager()  # pyright: ignore[reportPrivateUsage]
        assert isinstance(manager, HydraDBManager)
        assert manager.repo_id == "/tmp/repo"
        assert manager.entity_id == "entity-1"
        manager.close()
