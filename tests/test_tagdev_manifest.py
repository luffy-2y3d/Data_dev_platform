from __future__ import annotations

import unittest

from tagdev.errors import SafetyError, ValidationError
from tagdev.manifest import classify_sql, validate_manifest


def manifest(nodes, **overrides):
    value = {"apiVersion": "dayu-job/v1", "name": "测试作业", "nodes": nodes}
    value.update(overrides)
    return value


class SqlPolicyTests(unittest.TestCase):
    def test_read_only_statements(self):
        self.assertEqual(classify_sql("SELECT 1", "mysql")["classification"], "read_only")
        self.assertEqual(
            classify_sql("WITH x AS (SELECT 1) SELECT * FROM x", "greenplum")["classification"],
            "read_only",
        )

    def test_comments_do_not_hide_mutation(self):
        result = classify_sql("/* SELECT only */ DELETE FROM t WHERE id = 1", "mysql")
        self.assertEqual(result["classification"], "mutation")

    def test_mutation_requires_flag(self):
        node = {
            "id": "write", "type": "sql", "name": "写入", "engine": "mysql",
            "data_source": "OB", "sql": "INSERT INTO t VALUES (1)",
        }
        with self.assertRaises(SafetyError):
            validate_manifest(manifest([node]))
        normalized = validate_manifest(manifest([node], allow_mutation=True))
        self.assertTrue(normalized["has_mutation"])


class ManifestTests(unittest.TestCase):
    def test_invalid_identifier_and_unknown_field(self):
        node = {"id": "1bad", "type": "integration_ref", "name": "x", "job_name": "j"}
        with self.assertRaises(ValidationError):
            validate_manifest(manifest([node]))
        node["id"] = "good"
        node["typo"] = True
        with self.assertRaises(ValidationError):
            validate_manifest(manifest([node]))

    def test_cycle_and_missing_dependency(self):
        a = {"id": "a", "type": "integration_ref", "name": "A", "job_name": "A", "depends_on": ["b"]}
        b = {"id": "b", "type": "integration_ref", "name": "B", "job_name": "B", "depends_on": ["a"]}
        with self.assertRaisesRegex(ValidationError, "cycle"):
            validate_manifest(manifest([a, b]))
        a["depends_on"] = ["missing"]
        b["depends_on"] = []
        with self.assertRaisesRegex(ValidationError, "missing"):
            validate_manifest(manifest([a, b]))

    def test_stable_topological_order(self):
        nodes = [
            {"id": "z", "type": "integration_ref", "name": "Z", "job_name": "Z"},
            {"id": "a", "type": "integration_ref", "name": "A", "job_name": "A"},
            {"id": "end", "type": "integration_ref", "name": "E", "job_name": "E", "depends_on": ["z", "a"]},
        ]
        self.assertEqual(
            validate_manifest(manifest(nodes))["topological_order"], ["a", "z", "end"]
        )


if __name__ == "__main__":
    unittest.main()
