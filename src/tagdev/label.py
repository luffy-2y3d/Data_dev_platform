from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .errors import ValidationError
from .manifest import DEFAULT_DIRECTORY, ENGINE_ALIASES, NODE_ID, _name, _unknown

LABEL_SPEC_FIELDS = {
    "group", "labels", "entity", "strategy", "watermark", "depends_on_labels",
    "engine", "data_source", "result_table", "delta_table", "master_table",
    "v_date_param", "mutations_expected", "downstream",
}
LABEL_FIELDS = {"label_id", "name", "value_expr"}
ENTITY_FIELDS = {"table", "key"}
WATERMARK_FIELDS = {"column", "window_days"}
DOWNSTREAM_FIELDS = {"update_main", "to_appdb", "cleanup"}
DOWNSTREAM_REF_FIELDS = {"job_name", "version"}
STRATEGIES = {"incremental_list", "full_compare"}


def _require_str(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{context} must be a non-empty string")
    return value.strip()


def _version(value: Any, context: str):
    if value == "latest":
        return "latest"
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError(f"{context} version must be 'latest' or a positive integer")
    return value


def validate_label_spec(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError("label-spec root must be an object")
    _unknown(raw, LABEL_SPEC_FIELDS, "label-spec")

    group = _name(raw.get("group"), "group")

    labels = raw.get("labels")
    if not isinstance(labels, list) or not labels:
        raise ValidationError("labels must be a non-empty array")
    seen: set[str] = set()
    for index, item in enumerate(labels):
        if not isinstance(item, dict):
            raise ValidationError(f"label {index} must be an object")
        _unknown(item, LABEL_FIELDS, f"label {index}")
        label_id = item.get("label_id")
        if not isinstance(label_id, str) or not NODE_ID.fullmatch(label_id):
            raise ValidationError(f"label {index} label_id must match {NODE_ID.pattern}")
        if label_id in seen:
            raise ValidationError(f"duplicate label_id: {label_id}")
        seen.add(label_id)
        _name(item.get("name"), f"label {label_id} name")
        _require_str(item.get("value_expr"), f"label {label_id} value_expr")

    entity = raw.get("entity")
    if not isinstance(entity, dict):
        raise ValidationError("entity must be an object")
    _unknown(entity, ENTITY_FIELDS, "entity")
    _name(entity.get("table"), "entity.table")
    _require_str(entity.get("key"), "entity.key")

    strategy = raw.get("strategy")
    if strategy not in STRATEGIES:
        raise ValidationError("strategy must be incremental_list or full_compare")

    if strategy == "incremental_list":
        watermark = raw.get("watermark")
        if not isinstance(watermark, dict):
            raise ValidationError("watermark must be an object for incremental_list")
        _unknown(watermark, WATERMARK_FIELDS, "watermark")
        _require_str(watermark.get("column"), "watermark.column")
        window = watermark.get("window_days")
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise ValidationError("watermark.window_days must be a positive integer")

    depends_on_labels = raw.get("depends_on_labels", [])
    if not isinstance(depends_on_labels, list) or any(
        not isinstance(x, str) for x in depends_on_labels
    ):
        raise ValidationError("depends_on_labels must be a string array")

    engine = str(raw.get("engine", "")).lower()
    if engine not in ENGINE_ALIASES:
        raise ValidationError("engine must be mysql, oceanbase, greenplum or postgresql")

    data_source = _name(raw.get("data_source"), "data_source")
    result_table = _require_str(raw.get("result_table"), "result_table")
    master_table = _require_str(raw.get("master_table"), "master_table")
    v_date_param = _require_str(raw.get("v_date_param"), "v_date_param")

    delta_table = raw.get("delta_table")
    if strategy == "full_compare":
        if not isinstance(delta_table, str) or not delta_table.strip():
            raise ValidationError("delta_table is required for full_compare")
    elif delta_table is not None and not (isinstance(delta_table, str) and delta_table.strip()):
        raise ValidationError("delta_table must be a non-empty string when present")

    mutations_expected = raw.get("mutations_expected", True)
    if not isinstance(mutations_expected, bool):
        raise ValidationError("mutations_expected must be a boolean")

    downstream = raw.get("downstream")
    if not isinstance(downstream, dict):
        raise ValidationError("downstream must be an object")
    _unknown(downstream, DOWNSTREAM_FIELDS, "downstream")
    for slot in DOWNSTREAM_FIELDS:
        ref = downstream.get(slot)
        if not isinstance(ref, dict):
            raise ValidationError(f"downstream.{slot} must be an object")
        _unknown(ref, DOWNSTREAM_REF_FIELDS, f"downstream.{slot}")
        _name(ref.get("job_name"), f"downstream.{slot}.job_name")
        _version(ref.get("version", "latest"), f"downstream.{slot}")

    return {
        "group": group,
        "labels": labels,
        "entity": entity,
        "strategy": strategy,
        "watermark": raw.get("watermark"),
        "depends_on_labels": depends_on_labels,
        "engine": ENGINE_ALIASES[engine],
        "data_source": data_source,
        "result_table": result_table,
        "delta_table": delta_table if isinstance(delta_table, str) else None,
        "master_table": master_table,
        "v_date_param": v_date_param,
        "mutations_expected": mutations_expected,
        "downstream": downstream,
    }


def load_label_spec(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot read label-spec {path}: {exc}") from exc
    return validate_label_spec(raw)


def build_label_manifest(
    spec: dict[str, Any], compute_sql: str, default_project: str = "167",
) -> dict[str, Any]:
    """Assemble a 4-node dayu-job/v1 manifest for one label-group's weekly run.

    Nodes (实读总作业 ``22025385057504`` 校准, 2026-07-21):
      compute      — 跑数 SQL (mutation: DROP/CREATE/DELETE/INSERT), agent ② 产, 落 result_table / delta_table.
      update_main  — integration_ref 引用共享子流程「更新主表+加工应用库结构」.
      to_appdb     — integration_ref 引用共享子流程「周更标签上应用库」.
      cleanup      — integration_ref 引用「删除临时表」.

    agent 只引用共享下游、不生成其内容; 新 label_id 上线还需人工改共享作业(见 label-spec.md).
    """
    if not isinstance(compute_sql, str) or not compute_sql.strip():
        raise ValidationError("compute_sql must be a non-empty string")
    downstream = spec["downstream"]
    nodes = [
        {
            "id": "compute",
            "name": f"{spec['group']}跑数",
            "type": "sql",
            "engine": spec["engine"],
            "data_source": spec["data_source"],
            "sql": compute_sql.strip(),
            "depends_on": [],
        },
        {
            "id": "update_main",
            "name": "更新主表",
            "type": "integration_ref",
            "job_name": downstream["update_main"]["job_name"],
            "version": downstream["update_main"].get("version", "latest"),
            "depends_on": ["compute"],
        },
        {
            "id": "to_appdb",
            "name": "周更标签上应用库",
            "type": "integration_ref",
            "job_name": downstream["to_appdb"]["job_name"],
            "version": downstream["to_appdb"].get("version", "latest"),
            "depends_on": ["update_main"],
        },
        {
            "id": "cleanup",
            "name": "删除临时表",
            "type": "integration_ref",
            "job_name": downstream["cleanup"]["job_name"],
            "version": downstream["cleanup"].get("version", "latest"),
            "depends_on": ["to_appdb"],
        },
    ]
    return {
        "apiVersion": "dayu-job/v1",
        "name": f"{spec['group']}标签跑数",
        "project_code": str(default_project),
        "directory": list(DEFAULT_DIRECTORY),
        "mode": "create",
        "allow_mutation": True,
        "nodes": nodes,
    }


def load_lesson_rules(path: Any) -> list[dict[str, Any]]:
    """Load promoted hard rules from a rules.json (self-improving loop).

    Returns the ``rules`` list; empty if the file is missing/unreadable —
    graceful so validation proceeds without lesson checks when no memory exists.
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rules = raw.get("rules") if isinstance(raw, dict) else None
    return rules if isinstance(rules, list) else []


def validate_lesson_rules(
    spec: dict[str, Any], rules: "list[dict[str, Any]] | None",
) -> list[str]:
    """Apply lesson-driven hard rules to a validated spec; return violation messages.

    Pure (no file IO). Each rule drives a check by ``kind``:
      - ``blacklist``: ``spec[field]`` must not be in ``deny``.
    Empty/None rules → no violations (no-op).
    """
    violations: list[str] = []
    for rule in rules or []:
        field = rule.get("field")
        kind = rule.get("kind")
        value = spec.get(field) if isinstance(field, str) else None
        if kind == "blacklist":
            deny = rule.get("deny") or []
            if value in deny:
                template = rule.get("message") or "lesson rule {id}: {field}={value!r} blocked"
                violations.append(template.format(id=rule.get("id"), field=field, value=value))
    return violations


def build_from_files(
    spec_path: Path, sql_path: Path, default_project: str = "167",
    rules_path: Any = None,
) -> dict[str, Any]:
    spec = load_label_spec(Path(spec_path))
    if rules_path is not None:
        violations = validate_lesson_rules(spec, load_lesson_rules(rules_path))
        if violations:
            raise ValidationError("lesson rules violated: " + "; ".join(violations))
    compute_sql = Path(sql_path).read_text(encoding="utf-8")
    return build_label_manifest(spec, compute_sql, default_project)
