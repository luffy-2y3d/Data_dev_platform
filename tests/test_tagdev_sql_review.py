from __future__ import annotations

import unittest

from tagdev.sql_review import review_sql


class SqlReviewTests(unittest.TestCase):
    CLEAN = (
        "DROP TABLE IF EXISTS x_process_tmp.tmp_x;\n"
        "CREATE TABLE x_process_tmp.tmp_x (entid VARCHAR(100), label_id VARCHAR(20))\n"
        "PARTITION BY KEY(entid) PARTITIONS 60;\n"
        "CREATE INDEX idx_label_id ON x_process_tmp.tmp_x(label_id);\n"
        "DELETE FROM x_process_tmp.tmp_x /*+ ENABLE_PARALLEL_DML PARALLEL(32) */ WHERE label_id='b0229';\n"
        "INSERT /*+ ENABLE_PARALLEL_DML PARALLEL(32) */ INTO x_process_tmp.tmp_x(entid,label_id)"
        " VALUES ('e1','b0229');\n"
    )

    def _errors(self, sql):
        return [f for f in review_sql(sql) if f["severity"] == "error"]

    def test_clean_ob_script_has_no_errors(self):
        self.assertEqual(self._errors(self.CLEAN), [])

    def test_create_without_drop_is_non_idempotent(self):
        sql = "CREATE TABLE x_process_tmp.tmp_x (entid VARCHAR(100)) PARTITION BY KEY(entid) PARTITIONS 60;"
        self.assertIn("non-idempotent-temp", {f["rule_id"] for f in self._errors(sql)})

    def test_create_without_partition_key(self):
        sql = "DROP TABLE IF EXISTS x_process_tmp.tmp_x;\nCREATE TABLE x_process_tmp.tmp_x (entid VARCHAR(100));"
        self.assertIn("missing-partition-key-60", {f["rule_id"] for f in self._errors(sql)})

    def test_delete_hint_wrong_position(self):
        sql = "DELETE /*+ ENABLE_PARALLEL_DML */ FROM x_process_tmp.tmp_x WHERE label_id='b0229';"
        self.assertIn("delete-hint-position", {f["rule_id"] for f in review_sql(sql)})

    def test_gp_head_flagged_as_info(self):
        sql = "-- GP sql\nSELECT 1;"
        infos = {f["rule_id"] for f in review_sql(sql) if f["severity"] == "info"}
        self.assertIn("misleading-gp-head", infos)


if __name__ == "__main__":
    unittest.main()
