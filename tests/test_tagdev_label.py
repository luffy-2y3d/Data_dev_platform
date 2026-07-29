from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tagdev.errors import ValidationError
from tagdev.label import (
    build_from_files,
    build_label_manifest,
    load_lesson_rules,
    load_label_spec,
    validate_label_spec,
    validate_lesson_rules,
)
from tagdev.manifest import validate_manifest


def base_spec():
    return {
        "group": "B0229-B0234",
        "labels": [{"label_id": "b0229", "name": "数字经济产业小类", "value_expr": "industry_name"}],
        "entity": {"table": "ads_special.t_ent_digital_merged", "key": "entid"},
        "strategy": "incremental_list",
        "watermark": {"column": "udt", "window_days": 7},
        "engine": "oceanbase",
        "data_source": "数仓应用-ads-portrait-mysql",
        "result_table": "x_process_tmp.tmp_t_label_value_week_inc_B0229",
        "master_table": "ads_ent_portrait.t_label_value_week_all",
        "v_date_param": "${v_date}",
        "downstream": {
            "update_main": {"job_name": "更新主表作业", "version": "latest"},
            "to_appdb": {"job_name": "上应用库作业", "version": "latest"},
            "cleanup": {"job_name": "删临时表作业", "version": "latest"},
        },
    }


def full_compare_spec():
    spec = base_spec()
    spec["strategy"] = "full_compare"
    spec.pop("watermark", None)
    spec["depends_on_labels"] = ["j0327", "j0269"]
    spec["delta_table"] = "x_process_tmp.tmp_t_label_value_week_inc_to_main_D0283"
    return spec


class LabelSpecValidationTests(unittest.TestCase):
    def test_valid_incremental_list(self):
        result = validate_label_spec(base_spec())
        self.assertEqual(result["strategy"], "incremental_list")
        self.assertEqual(result["engine"], "oceanbase")
        self.assertTrue(result["mutations_expected"])

    def test_valid_full_compare(self):
        result = validate_label_spec(full_compare_spec())
        self.assertEqual(result["strategy"], "full_compare")
        self.assertEqual(result["delta_table"], "x_process_tmp.tmp_t_label_value_week_inc_to_main_D0283")

    def test_unknown_field_rejected(self):
        spec = base_spec()
        spec["typo"] = 1
        with self.assertRaises(ValidationError):
            validate_label_spec(spec)

    def test_empty_or_missing_labels(self):
        for bad in ([], None):
            spec = base_spec()
            spec["labels"] = bad
            with self.assertRaises(ValidationError):
                validate_label_spec(spec)

    def test_duplicate_label_id_rejected(self):
        spec = base_spec()
        spec["labels"].append({"label_id": "b0229", "name": "dup", "value_expr": "x"})
        with self.assertRaises(ValidationError):
            validate_label_spec(spec)

    def test_bad_strategy_rejected(self):
        spec = base_spec()
        spec["strategy"] = "bogus"
        with self.assertRaises(ValidationError):
            validate_label_spec(spec)

    def test_incremental_list_requires_watermark(self):
        spec = base_spec()
        spec.pop("watermark", None)
        with self.assertRaises(ValidationError):
            validate_label_spec(spec)

    def test_full_compare_requires_delta_table(self):
        spec = full_compare_spec()
        spec["delta_table"] = None
        with self.assertRaises(ValidationError):
            validate_label_spec(spec)

    def test_bad_engine_rejected(self):
        spec = base_spec()
        spec["engine"] = "oracle"
        with self.assertRaises(ValidationError):
            validate_label_spec(spec)

    def test_missing_downstream_slot_rejected(self):
        spec = base_spec()
        spec["downstream"].pop("cleanup")
        with self.assertRaises(ValidationError):
            validate_label_spec(spec)

    def test_bad_downstream_version_rejected(self):
        spec = base_spec()
        spec["downstream"]["to_appdb"]["version"] = 0
        with self.assertRaises(ValidationError):
            validate_label_spec(spec)

    def test_load_label_spec_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "spec.json"
            path.write_text(json.dumps(base_spec(), ensure_ascii=False), encoding="utf-8")
            loaded = load_label_spec(path)
            self.assertEqual(loaded["group"], "B0229-B0234")


MUTATION_SQL = (
    "DROP TABLE IF EXISTS x_process_tmp.tmp_b0229;\n"
    "CREATE TABLE x_process_tmp.tmp_b0229 (entid VARCHAR(100));\n"
    "INSERT INTO x_process_tmp.tmp_b0229 (entid) SELECT entid FROM ads_special.t;\n"
)
READ_ONLY_SQL = "SELECT entid, industry_name FROM ads_special.t_ent_digital_merged LIMIT 10"


class LabelManifestBuilderTests(unittest.TestCase):
    def _manifest(self, spec, sql=MUTATION_SQL):
        return build_label_manifest(spec, sql)

    def test_mutation_compute_produces_valid_manifest(self):
        manifest = validate_manifest(self._manifest(base_spec()))
        self.assertTrue(manifest["has_mutation"])
        self.assertTrue(manifest["allow_mutation"])
        self.assertEqual(manifest["name"], "B0229-B0234标签跑数")
        self.assertEqual(len(manifest["nodes"]), 4)
        self.assertEqual(
            manifest["topological_order"],
            ["compute", "update_main", "to_appdb", "cleanup"],
        )

    def test_compute_node_uses_spec_engine_and_source(self):
        manifest = validate_manifest(self._manifest(base_spec()))
        compute = next(n for n in manifest["nodes"] if n["id"] == "compute")
        self.assertEqual(compute["engine"], "oceanbase")
        self.assertEqual(compute["data_source"], "数仓应用-ads-portrait-mysql")
        self.assertIn("INSERT", compute["sql"])

    def test_downstream_chain_dependencies(self):
        manifest = validate_manifest(self._manifest(base_spec()))
        by_id = {n["id"]: n for n in manifest["nodes"]}
        self.assertEqual(by_id["compute"]["depends_on"], [])
        self.assertEqual(by_id["update_main"]["depends_on"], ["compute"])
        self.assertEqual(by_id["to_appdb"]["depends_on"], ["update_main"])
        self.assertEqual(by_id["cleanup"]["depends_on"], ["to_appdb"])
        for slot in ("update_main", "to_appdb", "cleanup"):
            self.assertEqual(by_id[slot]["type"], "integration_ref")

    def test_allow_mutation_forced_true_even_for_read_only_compute(self):
        manifest = validate_manifest(self._manifest(base_spec(), READ_ONLY_SQL))
        self.assertFalse(manifest["has_mutation"])
        self.assertTrue(manifest["allow_mutation"])

    def test_empty_compute_sql_rejected(self):
        with self.assertRaises(ValidationError):
            build_label_manifest(base_spec(), "   ")

    def test_build_from_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "spec.json"
            sql_path = Path(tmp) / "compute.sql"
            spec_path.write_text(json.dumps(base_spec(), ensure_ascii=False), encoding="utf-8")
            sql_path.write_text(MUTATION_SQL, encoding="utf-8")
            manifest = validate_manifest(build_from_files(spec_path, sql_path))
            self.assertEqual(len(manifest["nodes"]), 4)


class LessonRulesTests(unittest.TestCase):
    """self-improving loop: 经验沉淀成 rules.json,label.py 据此硬校验。"""

    def _rules(self, deny):
        return [{
            "id": "datasource-not-fictional",
            "field": "data_source",
            "kind": "blacklist",
            "deny": deny,
            "severity": "error",
            "message": "data_source '{value}' 平台不存在(虚构占位)",
        }]

    def test_blacklist_violation_returned(self):
        spec = base_spec()
        spec["data_source"] = "OceanBase生产库"
        v = validate_lesson_rules(spec, self._rules(["OceanBase生产库"]))
        self.assertEqual(len(v), 1)
        self.assertIn("OceanBase生产库", v[0])

    def test_real_source_passes(self):
        v = validate_lesson_rules(base_spec(), self._rules(["OceanBase生产库"]))
        self.assertEqual(v, [])

    def test_empty_or_missing_rules_noop(self):
        self.assertEqual(validate_lesson_rules(base_spec(), []), [])
        self.assertEqual(validate_lesson_rules(base_spec(), None), [])

    def test_load_lesson_rules_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rules.json"
            p.write_text(json.dumps({"rules": self._rules(["OceanBase生产库"])}), encoding="utf-8")
            self.assertEqual(len(load_lesson_rules(p)), 1)

    def test_load_lesson_rules_missing_returns_empty(self):
        self.assertEqual(load_lesson_rules(Path("/nonexistent/rules.json")), [])

    def test_build_from_files_rejects_blacklisted_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "spec.json"
            sql_path = Path(tmp) / "compute.sql"
            rules_path = Path(tmp) / "rules.json"
            spec = base_spec()
            spec["data_source"] = "OceanBase生产库"
            spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
            sql_path.write_text(MUTATION_SQL, encoding="utf-8")
            rules_path.write_text(json.dumps({"rules": self._rules(["OceanBase生产库"])}), encoding="utf-8")
            with self.assertRaises(ValidationError):
                build_from_files(spec_path, sql_path, rules_path=rules_path)

    def test_build_from_files_passes_with_real_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "spec.json"
            sql_path = Path(tmp) / "compute.sql"
            rules_path = Path(tmp) / "rules.json"
            spec_path.write_text(json.dumps(base_spec(), ensure_ascii=False), encoding="utf-8")
            sql_path.write_text(MUTATION_SQL, encoding="utf-8")
            rules_path.write_text(json.dumps({"rules": self._rules(["OceanBase生产库"])}), encoding="utf-8")
            manifest = build_from_files(spec_path, sql_path, rules_path=rules_path)
            self.assertEqual(len(manifest["nodes"]), 4)


if __name__ == "__main__":
    unittest.main()
