import hashlib
import json
import logging
import os
import re
from collections import defaultdict
from typing import Any, Dict, List, LiteralString, Optional, Sequence, cast

from dotenv import load_dotenv
from neo4j import GraphDatabase, Query

from blarify.repositories.graph_db_manager.adapters.node_search_result_adapter import Neo4jNodeSearchResultAdapter
from blarify.repositories.graph_db_manager.db_manager import AbstractDbManager, ENVIRONMENT
from blarify.repositories.graph_db_manager.dtos.node_found_by_name_type import NodeFoundByNameTypeDto
from blarify.repositories.graph_db_manager.dtos.node_search_result_dto import ReferenceSearchResultDTO

logger = logging.getLogger(__name__)

neo4j_logger = logging.getLogger("neo4j")
neo4j_logger.setLevel(logging.ERROR)

load_dotenv()

_IDENTIFIER_RE = re.compile(r"[^A-Za-z0-9_]")
_MAX_BATCH_SIZE = 1000
_VERTEX_ID_MASK = (1 << 60) - 1
_RESERVED_NODE_KEYS = {"id", "vertex_id"}
_EDGE_STRUCTURAL_KEYS = {"sourceId", "targetId", "type"}


def hydradb_vertex_id(node_key: str, repo_id: str, entity_id: str, environment: str) -> int:
    """Map a Blarify string node key to a deterministic 60-bit HydraDB vertex id."""
    material = f"{entity_id}|{repo_id}|{environment}|{node_key}"
    digest = hashlib.blake2b(material.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & _VERTEX_ID_MASK


def hydradb_relationship_id(
    source_key: str,
    rel_type: str,
    target_key: str,
    repo_id: str,
    entity_id: str,
    environment: str,
    discriminator: str = "",
) -> int:
    """Map an edge identity to a deterministic 60-bit HydraDB relationship id."""
    material = f"{entity_id}|{repo_id}|{environment}|{source_key}|{rel_type}|{target_key}|{discriminator}"
    digest = hashlib.blake2b(material.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & _VERTEX_ID_MASK


def sanitize_cypher_identifier(value: str, fallback: str = "VALUE") -> str:
    """Turn a label, relationship type, or property key into a safe Cypher identifier."""
    cleaned = _IDENTIFIER_RE.sub("_", value.strip())
    cleaned = cleaned.strip("_") or fallback
    if cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    return cleaned


def _chunked(items: Sequence[Any], size: int) -> List[Sequence[Any]]:
    return [items[index : index + size] for index in range(0, len(items), size)]


class HydraDBManager(AbstractDbManager):
    """Graph database manager for HydraDB over the Bolt protocol."""

    entity_id: str
    repo_ids: Optional[list[str]]
    driver: Any
    database: str
    scope: Optional[str]
    batch_size: int

    def __init__(
        self,
        repo_id: Optional[str | list[str]] = None,
        entity_id: Optional[str] = None,
        environment: Optional[ENVIRONMENT] = None,
        uri: Optional[str] = None,
        user: Optional[str] = None,
        password: Optional[str] = None,
        database: Optional[str] = None,
        scope: Optional[str] = None,
        max_connections: int = 50,
        batch_size: int = 1000,
        driver: Optional[Any] = None,
    ) -> None:
        resolved_uri = uri if uri is not None else os.getenv("HYDRADB_URI", "bolt://127.0.0.1:7687")
        if not resolved_uri:
            raise ValueError("Missing required HydraDB connection parameter: uri")

        resolved_user = user if user is not None else os.getenv("HYDRADB_USERNAME", "neo4j")
        if password is not None:
            resolved_password = password
        else:
            env_password = os.getenv("HYDRADB_PASSWORD")
            resolved_password = "" if env_password is None else env_password

        self.uri = resolved_uri
        self.user = resolved_user
        self.password = resolved_password
        self.database = database if database is not None else os.getenv("HYDRADB_DATABASE", "default") or "default"

        resolved_scope = scope if scope is not None else os.getenv("HYDRADB_SCOPE")
        self.scope = resolved_scope if resolved_scope else None
        self.batch_size = min(_MAX_BATCH_SIZE, max(1, batch_size))

        if driver is not None:
            self.driver = driver
        else:
            self.driver = GraphDatabase.driver(
                resolved_uri,
                auth=(resolved_user, resolved_password),
                max_connection_pool_size=max_connections,
            )

        if isinstance(repo_id, str):
            self.repo_ids = [repo_id]
        elif isinstance(repo_id, list):
            self.repo_ids = repo_id
        else:
            self.repo_ids = None

        self.entity_id = entity_id or "default_user"
        self.environment = environment or ENVIRONMENT.MAIN

    @property
    def repo_id(self) -> Optional[str]:
        """Backward compatibility property - returns first repo_id or None."""
        return self.repo_ids[0] if self.repo_ids and len(self.repo_ids) > 0 else None

    def __enter__(self) -> "HydraDBManager":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def close(self) -> None:
        self.driver.close()

    def save_graph(self, nodes: List[Any], edges: List[Any]) -> None:
        self.create_nodes(nodes)
        self.create_edges(edges)

    def vertex_id_for_node(self, node_id: str) -> int:
        if self.repo_id is None:
            raise ValueError("repo_id is required to compute a HydraDB vertex id.")
        return hydradb_vertex_id(node_id, self.repo_id, self.entity_id, self.environment.value)

    def create_nodes(self, nodeList: List[Any]) -> None:
        if self.repo_id is None:
            raise ValueError("repo_id is required for creating nodes. Cannot create nodes with entity-wide scope.")

        grouped: dict[tuple[tuple[str, ...], tuple[str, ...]], list[dict[str, Any]]] = defaultdict(list)
        for node in nodeList:
            row, labels = self._node_row(node)
            property_keys = tuple(sorted(key for key in row.keys() if key != "vertex_id"))
            grouped[(labels, property_keys)].append(row)

        total_nodes = len(nodeList)
        logger.info(f"Creating {total_nodes} HydraDB nodes in batches of {self.batch_size}")
        for (labels, property_keys), rows in grouped.items():
            query = self._node_upsert_query(labels, property_keys)
            for chunk in _chunked(rows, self.batch_size):
                self._run(query, {"rows": list(chunk)})

    def create_edges(self, edgesList: List[Any]) -> None:
        if self.repo_id is None:
            raise ValueError("repo_id is required for creating edges. Cannot create edges with entity-wide scope.")

        grouped: dict[tuple[str, tuple[str, ...]], list[dict[str, Any]]] = defaultdict(list)
        for edge in edgesList:
            row, rel_type = self._edge_row(edge)
            property_keys = tuple(
                sorted(
                    key
                    for key in row.keys()
                    if key not in {"source_vertex", "destination_vertex", "relationship_vertex"}
                )
            )
            grouped[(rel_type, property_keys)].append(row)

        total_edges = len(edgesList)
        logger.info(f"Creating {total_edges} HydraDB edges in batches of {self.batch_size}")
        for (rel_type, property_keys), rows in grouped.items():
            query = self._edge_upsert_query(rel_type, property_keys)
            for chunk in _chunked(rows, self.batch_size):
                self._run(query, {"rows": list(chunk)})

    def detatch_delete_nodes_with_path(self, path: str) -> None:
        if self.repo_id is None:
            raise ValueError("repo_id is required for deleting nodes. Cannot delete nodes with entity-wide scope.")

        records = self._run(
            """
            MATCH (n:NODE {path: $path, repoId: $repo_id, entityId: $entity_id})
            RETURN n.id AS vertex_id
            """,
            {"path": path, "repo_id": self.repo_id, "entity_id": self.entity_id},
        )
        rows = [{"vertex_id": record["vertex_id"]} for record in records if record.get("vertex_id") is not None]
        for chunk in _chunked(rows, self.batch_size):
            self._run(
                """
                UNWIND $rows AS row
                MATCH (n {id: row.vertex_id})
                DETACH DELETE n
                """,
                {"rows": list(chunk)},
            )

    def query(
        self, cypher_query: LiteralString, parameters: Optional[Dict[str, Any]] = None, transaction: bool = False
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = dict(parameters) if parameters is not None else {}

        if "repo_ids" not in params:
            params["repo_ids"] = self.repo_ids
        if "repo_id" not in params:
            params["repo_id"] = self.repo_id
        if "entity_id" not in params:
            params["entity_id"] = self.entity_id

        try:
            return self._run(cypher_query, params, transaction=transaction)
        except Exception as e:
            logger.exception(f"Error executing HydraDB query: {e}")
            logger.exception(f"Query: {cypher_query}")
            logger.exception(f"Parameters: {params}")
            raise

    def get_node_by_id(self, node_id: str) -> ReferenceSearchResultDTO:
        node_records = self.query(
            """
            MATCH (n:NODE {node_id: $node_id, entityId: $entity_id})
            WHERE ($repo_ids IS NULL OR n.repoId IN $repo_ids)
            RETURN n.node_id AS node_id,
                   n.name AS node_name,
                   n.path AS file_path,
                   n.node_path AS node_path,
                   n.start_line AS start_line,
                   n.end_line AS end_line,
                   n.text AS text,
                   n.file_node_id AS file_node_id,
                   n.node_labels AS node_labels
            LIMIT 1
            """,
            parameters={"node_id": node_id},
        )
        if not node_records:
            raise ValueError(f"Node with id {node_id} not found")

        node = node_records[0]
        outbound = self.query(
            """
            MATCH (n:NODE {node_id: $node_id, entityId: $entity_id})-[r]->(out_node)
            WHERE ($repo_ids IS NULL OR n.repoId IN $repo_ids)
            RETURN out_node.node_id AS node_id,
                   out_node.name AS node_name,
                   out_node.node_labels AS node_type,
                   type(r) AS relationship_type
            LIMIT 100
            """,
            parameters={"node_id": node_id},
        )
        inbound = self.query(
            """
            MATCH (in_node)-[r]->(n:NODE {node_id: $node_id, entityId: $entity_id})
            WHERE ($repo_ids IS NULL OR n.repoId IN $repo_ids)
            RETURN in_node.node_id AS node_id,
                   in_node.name AS node_name,
                   in_node.node_labels AS node_type,
                   type(r) AS relationship_type
            LIMIT 100
            """,
            parameters={"node_id": node_id},
        )
        documentation_records = self.query(
            """
            MATCH (doc_node)-[r:DESCRIBES]->(n:NODE {node_id: $node_id, entityId: $entity_id})
            WHERE ($repo_ids IS NULL OR n.repoId IN $repo_ids)
            RETURN doc_node.content AS documentation
            LIMIT 1
            """,
            parameters={"node_id": node_id},
        )

        outbound_relations = [
            {
                "node_id": record.get("node_id"),
                "node_name": record.get("node_name"),
                "node_type": record.get("node_type") or [],
                "relationship_type": record.get("relationship_type") or "",
            }
            for record in outbound
            if record.get("node_id")
        ]
        inbound_relations = [
            {
                "node_id": record.get("node_id"),
                "node_name": record.get("node_name"),
                "node_type": record.get("node_type") or [],
                "relationship_type": record.get("relationship_type") or "",
            }
            for record in inbound
            if record.get("node_id")
        ]
        documentation = documentation_records[0].get("documentation") if documentation_records else None
        labels = node.get("node_labels") or []

        node_info = {
            "node_id": node.get("node_id"),
            "node_name": node.get("node_name"),
            "file_path": node.get("file_path"),
            "node_path": node.get("node_path"),
            "start_line": node.get("start_line"),
            "end_line": node.get("end_line"),
            "text": node.get("text"),
            "file_node_id": node.get("file_node_id"),
            "labels": labels,
            "documentation": documentation,
        }
        return Neo4jNodeSearchResultAdapter.adapt(node_data=(node_info, outbound_relations, inbound_relations, []))

    def get_node_by_name_and_type(self, name: str, node_type: str) -> list[NodeFoundByNameTypeDto]:
        records = self.query(
            """
            MATCH (n:NODE {entityId: $entity_id})
            WHERE ($repo_ids IS NULL OR n.repoId IN $repo_ids)
              AND n.name = $name
              AND $node_type IN n.node_labels
            RETURN n.node_id AS node_id,
                   n.name AS node_name,
                   n.node_labels AS node_type,
                   n.path AS file_path,
                   n.text AS code
            """,
            parameters={"name": name, "node_type": node_type},
        )
        return [self._to_name_type_dto(record) for record in records]

    def get_nodes_by_name_type_and_path(
        self,
        node_type: str,
        name: Optional[str] = None,
        path_contains: Optional[str] = None,
    ) -> list[NodeFoundByNameTypeDto]:
        if name is None:
            records = self.query(
                """
                MATCH (n:NODE {entityId: $entity_id})
                WHERE ($repo_ids IS NULL OR n.repoId IN $repo_ids)
                  AND $node_type IN n.node_labels
                RETURN n.node_id AS node_id,
                       n.name AS node_name,
                       n.node_labels AS node_type,
                       n.path AS file_path,
                       n.text AS code
                """,
                parameters={"node_type": node_type},
            )
        else:
            records = self.query(
                """
                MATCH (n:NODE {entityId: $entity_id})
                WHERE ($repo_ids IS NULL OR n.repoId IN $repo_ids)
                  AND $node_type IN n.node_labels
                  AND n.name = $name
                RETURN n.node_id AS node_id,
                       n.name AS node_name,
                       n.node_labels AS node_type,
                       n.path AS file_path,
                       n.text AS code
                """,
                parameters={"node_type": node_type, "name": name},
            )
        nodes = [self._to_name_type_dto(record) for record in records]
        if path_contains:
            nodes = [node for node in nodes if path_contains in (node.file_path or "")]
        return nodes

    def _to_name_type_dto(self, record: Dict[str, Any]) -> NodeFoundByNameTypeDto:
        node_type = record.get("node_type") or []
        if isinstance(node_type, str):
            node_type = [node_type]
        return NodeFoundByNameTypeDto(
            node_id=record.get("node_id", "") or "",
            node_name=record.get("node_name", "") or "",
            node_type=list(node_type),
            file_path=record.get("file_path", "") or "",
            code=record.get("code"),
        )

    def _node_row(self, node: Dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
        attributes = dict(node.get("attributes") or {})
        node_id = str(attributes.get("node_id") or attributes.get("hashed_id") or "")
        if not node_id:
            raise ValueError("HydraDB node upsert requires attributes.node_id")

        labels = self._node_labels(node)
        row: dict[str, Any] = {
            "vertex_id": self.vertex_id_for_node(node_id),
            "node_id": node_id,
            "repoId": self.repo_id,
            "entityId": self.entity_id,
            "environment": self.environment.value,
            "node_labels": list(labels),
        }

        for key, value in attributes.items():
            if key in _RESERVED_NODE_KEYS or value is None:
                continue
            converted = self._convert_property_value(value)
            if converted is None:
                continue
            row[sanitize_cypher_identifier(str(key), fallback="property")] = converted

        row["node_type"] = labels[1] if len(labels) > 1 else "NODE"
        return row, labels

    def _node_labels(self, node: Dict[str, Any]) -> tuple[str, ...]:
        labels: list[str] = ["NODE"]
        primary = node.get("type") or (node.get("attributes") or {}).get("label")
        if primary:
            labels.append(sanitize_cypher_identifier(str(primary), fallback="NODE"))
        for extra in node.get("extra_labels") or []:
            sanitized = sanitize_cypher_identifier(str(extra), fallback="LABEL")
            if sanitized not in labels:
                labels.append(sanitized)
        # Keep NODE first, then a stable unique order for grouping and SET clauses.
        unique: list[str] = []
        for label in labels:
            if label not in unique:
                unique.append(label)
        return tuple(unique)

    def _edge_row(self, edge: Dict[str, Any]) -> tuple[dict[str, Any], str]:
        source_id = str(edge["sourceId"])
        target_id = str(edge["targetId"])
        rel_type = sanitize_cypher_identifier(str(edge.get("type") or "RELATED_TO"), fallback="RELATED_TO")
        extras: dict[str, Any] = {}
        discriminator_parts: list[str] = []
        for key, value in edge.items():
            if key in _EDGE_STRUCTURAL_KEYS or value is None:
                continue
            converted = self._convert_property_value(value)
            if converted is None:
                continue
            safe_key = sanitize_cypher_identifier(str(key), fallback="property")
            extras[safe_key] = converted
            discriminator_parts.append(f"{safe_key}={converted}")

        if self.repo_id is None:
            raise ValueError("repo_id is required for creating edges. Cannot create edges with entity-wide scope.")

        row = {
            "source_vertex": self.vertex_id_for_node(source_id),
            "destination_vertex": self.vertex_id_for_node(target_id),
            "relationship_vertex": hydradb_relationship_id(
                source_id,
                rel_type,
                target_id,
                self.repo_id,
                self.entity_id,
                self.environment.value,
                discriminator="|".join(sorted(discriminator_parts)),
            ),
            **extras,
        }
        return row, rel_type

    def _node_upsert_query(self, labels: tuple[str, ...], property_keys: tuple[str, ...]) -> str:
        set_labels = ", ".join(f"n:{label}" for label in labels)
        set_properties = ", ".join(f"n.{key} = row.{key}" for key in property_keys)
        set_clause = set_labels if not set_properties else f"{set_labels}, {set_properties}"
        return f"UNWIND $rows AS row\nMERGE (n {{id: row.vertex_id}})\nSET {set_clause}"

    def _edge_upsert_query(self, rel_type: str, property_keys: tuple[str, ...]) -> str:
        query = (
            "UNWIND $rows AS row\n"
            "MATCH (s {id: row.source_vertex}), (d {id: row.destination_vertex})\n"
            f"MERGE (s)-[r:{rel_type} {{id: row.relationship_vertex}}]->(d)"
        )
        if property_keys:
            set_parts = ", ".join(f"r.{key} = row.{key}" for key in property_keys)
            query += f"\nSET {set_parts}"
        return query

    def _convert_property_value(self, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool) or isinstance(value, (int, float, str)):
            return value
        if isinstance(value, list):
            converted_items = []
            for item in value:
                if item is None:
                    continue
                converted = self._convert_property_value(item)
                if isinstance(converted, (str, int, float, bool)):
                    converted_items.append(converted)
                else:
                    converted_items.append(json.dumps(converted, default=str))
            return converted_items
        if isinstance(value, dict):
            return json.dumps(value, default=str, sort_keys=True)
        return json.dumps(value, default=str)

    def _run(
        self,
        cypher_query: str,
        parameters: Optional[Dict[str, Any]] = None,
        transaction: bool = False,
    ) -> List[Dict[str, Any]]:
        metadata = {"hydradb.scope": self.scope} if self.scope else None
        query: Any = Query(cast(LiteralString, cypher_query), metadata=metadata) if metadata else cypher_query
        params = parameters or {}
        with self.driver.session(database=self.database) as session:
            if transaction:
                records = session.execute_write(self._run_transaction, query, params)
                return records
            result = session.run(query, params)
            return [record.data() for record in result]

    @staticmethod
    def _run_transaction(tx: Any, query: Any, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        result = tx.run(query, params)
        return [record.data() for record in result]
