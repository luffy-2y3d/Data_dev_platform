"""Plane A artifact + validation tools (wrap tagdev domain core + repository).

All local / no DB execution / no data flow. The agent uses these to validate SQL statically,
submit a draft for human confirmation, and (after confirmation) the graph persists artifacts.
Saving never happens inside a tool — it happens in the post-confirm node, behind the HITL gate.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.tools import BaseTool, tool

from repository import get_repo
from tagdev.label import build_label_manifest, validate_label_spec
from tagdev.manifest import classify_sql, validate_manifest
from tagdev.sql_review import review_sql

logger = logging.getLogger(__name__)


def validate_compute_sql_func(sql: str) -> str:
    """Statically validate 跑数 SQL: classify read/mutation + run the production rule checks.

    Parse-only — never executes, never touches a DB. Returns a human-readable summary of
    statement classification (mutation vs read_only) and any production anti-patterns found.
    """
    sql_clean = (sql or "").strip()
    if not sql_clean:
        return "SQL is empty."
    try:
        classification = classify_sql(sql_clean, "oceanbase")
    except Exception as e:
        return f"SQL parse failed (cannot classify): {e}"
    findings = review_sql(sql_clean)
    by_sev = {"error": [], "warn": [], "info": []}
    for f in findings:
        by_sev[f["severity"]].append(f)
    lines = [
        f"分类: {classification['classification']} (statements: {', '.join(classification['statements'])}).",
        f"静态检查: error {len(by_sev['error'])} / warn {len(by_sev['warn'])} / info {len(by_sev['info'])}.",
    ]
    for sev in ("error", "warn", "info"):
        for f in by_sev[sev]:
            lines.append(f"  [{sev}] {f['rule_id']}: {f['message']}")
    return "\n".join(lines)


validate_compute_sql: BaseTool = tool(validate_compute_sql_func)
validate_compute_sql.name = "validate_compute_sql"


def submit_draft_func(
    spec_json: str,
    sql: str,
    engine: str = "oceanbase",
    target_db: str = "",
    target_table: str = "",
) -> str:
    """Submit a drafted label-spec + 跑数 SQL for human confirmation before saving.

    Validates the label-spec and classifies the SQL. Does NOT persist — the graph will
    interrupt to ask the user to confirm (or edit) before anything is saved.
    Pass spec_json as the full label-spec.json content; sql as the compute.sql text.
    """
    try:
        spec = validate_label_spec(json.loads(spec_json))
    except Exception as e:
        return f"label-spec validation FAILED — fix and re-submit: {e}"
    try:
        safety = classify_sql((sql or "").strip(), spec["engine"])
    except Exception as e:
        return f"SQL classification FAILED: {e}"
    labels = ", ".join(l["label_id"] for l in spec["labels"])
    return (
        f"Draft ready for confirmation.\n"
        f"group={spec['group']} labels=[{labels}] strategy={spec['strategy']} engine={spec['engine']}\n"
        f"sql classification={safety['classification']} target_db={target_db} target_table={target_table}\n"
        f"(Not saved yet — awaiting user confirmation.)"
    )


submit_draft: BaseTool = tool(submit_draft_func)
submit_draft.name = "submit_draft"


def artifact_tools() -> list[BaseTool]:
    """The fixed Plane-A artifact/validation tool whitelist (no data tools, no run tools)."""
    return [validate_compute_sql, submit_draft]


def persist_draft(draft: dict[str, Any]) -> dict[str, Any]:
    """Persist a confirmed draft (called only from the post-confirm graph node).

    Creates tag (label-spec) → script (compute.sql) → job (manifest). Returns ids + summary.
    """
    repo = get_repo()
    spec = validate_label_spec(json.loads(draft["spec_json"]))
    sql = (draft.get("sql") or "").strip()
    engine = draft.get("engine") or spec["engine"]
    target_db = draft.get("target_db") or spec.get("data_source", "")
    target_table = draft.get("target_table") or spec.get("result_table", "")

    tag_id = repo.create_tag(spec["group"], spec, owner=None)
    script_id = repo.create_script(tag_id, f"{spec['group']}跑数", sql, engine, target_db, target_table)
    manifest = build_label_manifest(spec, sql, default_project="167")
    validated = validate_manifest(manifest)
    job_id = repo.create_job(tag_id, validated["name"], manifest, script_id=script_id)

    return {
        "tag_id": tag_id,
        "script_id": script_id,
        "job_id": job_id,
        "job_name": validated["name"],
        "topological_order": validated["topological_order"],
        "has_mutation": validated["has_mutation"],
    }
