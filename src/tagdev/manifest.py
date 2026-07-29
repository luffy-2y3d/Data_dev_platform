from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .errors import SafetyError, ValidationError

DEFAULT_DIRECTORY = ["项目类开发", "数字员工@rpa", "Codex作业"]
NODE_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
NAME_FORBIDDEN = re.compile(r"[/\x00-\x1f\x7f]")
TOP_FIELDS = {
    "apiVersion", "name", "project_code", "directory", "mode",
    "allow_mutation", "nodes",
}
COMMON_NODE_FIELDS = {"id", "name", "type", "depends_on"}
NODE_FIELDS = {
    "sql": COMMON_NODE_FIELDS | {"sql", "data_source", "engine"},
    "integration_ref": COMMON_NODE_FIELDS | {"job_name", "version"},
}
ENGINE_ALIASES = {
    "mysql": "mysql", "oceanbase": "oceanbase",
    "greenplum": "greenplum", "postgresql": "greenplum",
}


def _unknown(obj: dict[str, Any], allowed: set[str], context: str) -> None:
    extra = sorted(set(obj) - allowed)
    if extra:
        raise ValidationError(f"{context} has unknown fields: {', '.join(extra)}")


def _name(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{context} must be a non-empty string")
    result = value.strip()
    if len(result) > 100 or NAME_FORBIDDEN.search(result):
        raise ValidationError(f"{context} contains a forbidden character or exceeds 100 characters")
    return result


def classify_sql(sql: str, dialect: str) -> dict[str, Any]:
    try:
        from sqlglot import exp, parse
        from sqlglot.errors import ParseError
    except ImportError as exc:
        raise RuntimeError("sqlglot is required; install requirements.txt") from exc

    sql = sql.strip()
    if not sql:
        raise ValidationError("SQL must not be empty")
    read_dialect = "postgres" if dialect == "greenplum" else "mysql"
    try:
        expressions = parse(sql, read=read_dialect)
    except ParseError as exc:
        raise ValidationError(f"SQL parse failed: {exc}") from exc
    if not expressions or any(item is None for item in expressions):
        raise ValidationError("SQL parse returned no statement")

    readonly_names = {"Select", "Show", "Describe", "Explain"}
    mutation_names: list[str] = []
    statement_names: list[str] = []
    for expression in expressions:
        name = type(expression).__name__
        statement_names.append(name)
        is_readonly = isinstance(expression, exp.Select) or name in readonly_names
        # WITH queries parse as Select; commands such as SET/CALL remain mutations.
        if not is_readonly:
            mutation_names.append(name)
    return {
        "classification": "mutation" if mutation_names else "read_only",
        "statements": statement_names,
        "mutation_statements": mutation_names,
    }


def _topological_order(nodes: list[dict[str, Any]]) -> list[str]:
    ids = {node["id"] for node in nodes}
    indegree = {node_id: 0 for node_id in ids}
    children = {node_id: [] for node_id in ids}
    for node in nodes:
        for dependency in node["depends_on"]:
            if dependency not in ids:
                raise ValidationError(f"node {node['id']} depends on missing node {dependency}")
            if dependency == node["id"]:
                raise ValidationError(f"node {node['id']} cannot depend on itself")
            indegree[node["id"]] += 1
            children[dependency].append(node["id"])
    ready = sorted(node_id for node_id, degree in indegree.items() if degree == 0)
    ordered: list[str] = []
    while ready:
        current = ready.pop(0)
        ordered.append(current)
        for child in sorted(children[current]):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
                ready.sort()
    if len(ordered) != len(nodes):
        raise ValidationError("node dependency graph contains a cycle")
    return ordered


def validate_manifest(raw: dict[str, Any], default_project: str = "167") -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError("manifest root must be an object")
    _unknown(raw, TOP_FIELDS, "manifest")
    if raw.get("apiVersion") != "dayu-job/v1":
        raise ValidationError("apiVersion must be dayu-job/v1")
    mode = raw.get("mode", "create")
    if mode not in {"create", "update"}:
        raise ValidationError("mode must be create or update")
    directory = raw.get("directory", DEFAULT_DIRECTORY)
    if not isinstance(directory, list) or not directory:
        raise ValidationError("directory must be a non-empty array")
    directory = [_name(segment, "directory segment") for segment in directory]
    nodes = raw.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise ValidationError("nodes must be a non-empty array")

    normalized_nodes: list[dict[str, Any]] = []
    seen: set[str] = set()
    has_mutation = False
    for index, raw_node in enumerate(nodes):
        if not isinstance(raw_node, dict):
            raise ValidationError(f"node {index} must be an object")
        node_type = raw_node.get("type")
        if node_type not in NODE_FIELDS:
            raise ValidationError(f"node {index} type must be sql or integration_ref")
        _unknown(raw_node, NODE_FIELDS[node_type], f"node {index}")
        node_id = raw_node.get("id")
        if not isinstance(node_id, str) or not NODE_ID.fullmatch(node_id):
            raise ValidationError(f"node {index} has invalid id")
        if node_id in seen:
            raise ValidationError(f"duplicate node id: {node_id}")
        seen.add(node_id)
        depends = raw_node.get("depends_on", [])
        if not isinstance(depends, list) or any(not isinstance(item, str) for item in depends):
            raise ValidationError(f"node {node_id} depends_on must be a string array")
        if len(depends) != len(set(depends)):
            raise ValidationError(f"node {node_id} has duplicate dependencies")
        node: dict[str, Any] = {
            "id": node_id,
            "name": _name(raw_node.get("name", node_id), f"node {node_id} name"),
            "type": node_type,
            "depends_on": sorted(depends),
        }
        if node_type == "sql":
            engine_raw = str(raw_node.get("engine", "")).lower()
            if engine_raw not in ENGINE_ALIASES:
                raise ValidationError(f"node {node_id} has unsupported engine")
            engine = ENGINE_ALIASES[engine_raw]
            source = _name(raw_node.get("data_source"), f"node {node_id} data_source")
            sql = raw_node.get("sql")
            if not isinstance(sql, str):
                raise ValidationError(f"node {node_id} sql must be a string")
            safety = classify_sql(sql, engine)
            has_mutation = has_mutation or safety["classification"] == "mutation"
            node.update({"engine": engine, "data_source": source, "sql": sql.strip(), "safety": safety})
        else:
            version = raw_node.get("version", "latest")
            if version != "latest" and (not isinstance(version, int) or isinstance(version, bool) or version < 1):
                raise ValidationError(f"node {node_id} version must be latest or a positive integer")
            node.update({
                "job_name": _name(raw_node.get("job_name"), f"node {node_id} job_name"),
                "version": version,
            })
        normalized_nodes.append(node)

    order = _topological_order(normalized_nodes)
    allow_mutation = raw.get("allow_mutation", False)
    if not isinstance(allow_mutation, bool):
        raise ValidationError("allow_mutation must be a boolean")
    if has_mutation and not allow_mutation:
        raise SafetyError("DDL/DML SQL requires allow_mutation=true")
    by_id = {node["id"]: node for node in normalized_nodes}
    return {
        "apiVersion": "dayu-job/v1",
        "name": _name(raw.get("name"), "name"),
        "project_code": str(raw.get("project_code", default_project)),
        "directory": directory,
        "mode": mode,
        "allow_mutation": allow_mutation,
        "has_mutation": has_mutation,
        "nodes": [by_id[node_id] for node_id in order],
        "topological_order": order,
    }


def load_manifest(path: Path, default_project: str = "167") -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot read manifest {path}: {exc}") from exc
    return validate_manifest(raw, default_project)


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
