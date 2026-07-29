from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents import tools_tagdev
from agents.tag_dev_agent import _find_submit_draft, _looks_confirmed
from agents.tools_tagdev import (
    artifact_tools,
    persist_draft,
    submit_draft_func,
    validate_compute_sql_func,
)
from langchain_core.messages import AIMessage, HumanMessage
from repository import Repository


VALID_SPEC = {
    "group": "TEST0001",
    "labels": [{"label_id": "test0001", "name": "企业主体类型", "value_expr": "entity_type"}],
    "entity": {"table": "dwd_base.t_dwd_entinfo_ent_baseinfo", "key": "entid"},
    "strategy": "incremental_list",
    "watermark": {"column": "insert_timestamp", "window_days": 7},
    "engine": "oceanbase",
    "data_source": "数仓应用-ads-portrait-mysql",
    "result_table": "x_process_tmp.tmp_t_label_value_week_inc_TEST0001",
    "master_table": "ads_ent_portrait.t_label_value_week_all",
    "v_date_param": "${v_date}",
    "downstream": {
        "update_main": {"job_name": "更新主表作业", "version": "latest"},
        "to_appdb": {"job_name": "上应用库作业", "version": "latest"},
        "cleanup": {"job_name": "删临时表作业", "version": "latest"},
    },
}

COMPUTE_SQL = (
    "DROP TABLE IF EXISTS x_process_tmp.tmp_test0001;\n"
    "CREATE TABLE x_process_tmp.tmp_test0001 (entid VARCHAR(100)) "
    "PARTITION BY KEY(entid) PARTITIONS 60;\n"
    "DELETE FROM x_process_tmp.tmp_t_label_value_week_inc_TEST0001 "
    "/*+ ENABLE_PARALLEL_DML PARALLEL(32) */ WHERE label_id='test0001';\n"
    "INSERT /*+ ENABLE_PARALLEL_DML PARALLEL(32) */ INTO x_process_tmp.tmp_t_label_value_week_inc_TEST0001"
    "(entid,label_id) SELECT entid,'test0001' FROM dwd_base.t_dwd_entinfo_ent_baseinfo;\n"
)


class SafetyWhitelistTests(unittest.TestCase):
    """Data-isolation hard rule: the agent tool set must never include a data tool."""

    FORBIDDEN = ("run_sql", "execute", "fetch", "query_data", "select_data", "raw_data", "dump")

    def test_artifact_tools_have_no_data_tool(self):
        names = {t.name for t in artifact_tools()}
        self.assertEqual(names, {"validate_compute_sql", "submit_draft"})
        for name in names:
            for pat in self.FORBIDDEN:
                self.assertNotIn(pat, name.lower())

    def test_no_save_persists_without_confirmation(self):
        # Saving is NOT a tool — persist_draft lives outside the tool whitelist and is only
        # callable from the post-confirm graph node.
        names = {t.name for t in artifact_tools()}
        self.assertNotIn("save_script", names)
        self.assertNotIn("create_job", names)


class ValidateComputeSqlToolTests(unittest.TestCase):
    def test_mutation_sql_classified(self):
        out = validate_compute_sql_func(COMPUTE_SQL)
        self.assertIn("mutation", out)

    def test_read_only_sql_classified(self):
        out = validate_compute_sql_func("SELECT entid FROM dwd_base.t LIMIT 10")
        self.assertIn("read_only", out)

    def test_empty_sql(self):
        self.assertIn("empty", validate_compute_sql_func("   ").lower())


class SubmitDraftToolTests(unittest.TestCase):
    def test_valid_draft_ready(self):
        out = submit_draft_func(json.dumps(VALID_SPEC, ensure_ascii=False), COMPUTE_SQL)
        self.assertIn("Draft ready", out)
        self.assertIn("TEST0001", out)

    def test_invalid_spec_rejected(self):
        bad_spec = dict(VALID_SPEC)
        bad_spec["labels"] = [{"label_id": "test0001", "label_name": "x", "value_expr": "y"}]
        out = submit_draft_func(json.dumps(bad_spec, ensure_ascii=False), COMPUTE_SQL)
        self.assertIn("FAILED", out)

    def test_persist_draft_creates_tag_script_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repository(Path(tmp) / "t.db")
            repo.init_db()
            with patch.object(tools_tagdev, "get_repo", return_value=repo):
                draft = {
                    "spec_json": json.dumps(VALID_SPEC, ensure_ascii=False),
                    "sql": COMPUTE_SQL,
                    "engine": "oceanbase",
                    "target_db": "数仓应用-ads-portrait-mysql",
                    "target_table": "x_process_tmp.tmp_t_label_value_week_inc_TEST0001",
                }
                result = persist_draft(draft)
            self.assertIn("tag_id", result)
            self.assertIn("script_id", result)
            self.assertIn("job_id", result)
            self.assertEqual(result["topological_order"], ["compute", "update_main", "to_appdb", "cleanup"])
            self.assertTrue(result["has_mutation"])
            self.assertEqual(len(repo.list_tags()), 1)
            self.assertEqual(len(repo.list_scripts()), 1)
            self.assertEqual(len(repo.list_jobs()), 1)


class RoutingHelperTests(unittest.TestCase):
    def test_find_submit_draft_extracts_args(self):
        msg = AIMessage(
            content="",
            tool_calls=[{"name": "submit_draft", "args": {"spec_json": "{}"}, "id": "1", "type": "tool_call"}],
        )
        self.assertEqual(_find_submit_draft([msg]), {"spec_json": "{}"})

    def test_find_submit_draft_returns_none_when_absent(self):
        self.assertIsNone(_find_submit_draft([AIMessage(content="hi"), HumanMessage(content="x")]))

    def test_looks_confirmed(self):
        self.assertTrue(_looks_confirmed("确认"))
        self.assertTrue(_looks_confirmed("ok 落地"))
        self.assertFalse(_looks_confirmed("再改一下水位"))
        self.assertFalse(_looks_confirmed(""))


if __name__ == "__main__":
    unittest.main()
