from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from repository import Repository


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repository(Path(self.tmp.name) / "t.db")
        self.repo.init_db()

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_db_is_idempotent(self):
        self.repo.init_db()  # second call must not error
        self.repo.create_tag("G1", {"group": "G1"})

    def test_create_and_get_tag(self):
        spec = {"group": "B0229-B0234", "labels": [{"label_id": "b0229"}]}
        tid = self.repo.create_tag("B0229-B0234", spec, owner="liufanyuan")
        tag = self.repo.get_tag(tid)
        self.assertIsNotNone(tag)
        self.assertEqual(tag["group_name"], "B0229-B0234")
        self.assertEqual(json.loads(tag["spec_json"])["group"], "B0229-B0234")
        self.assertEqual(tag["status"], "draft")
        self.assertEqual(tag["owner"], "liufanyuan")

    def test_list_tags_newest_first(self):
        a = self.repo.create_tag("G1", {"group": "G1"})
        b = self.repo.create_tag("G2", {"group": "G2"})
        names = [t["group_name"] for t in self.repo.list_tags()]
        self.assertEqual(names, ["G2", "G1"])

    def test_update_tag_status_and_spec(self):
        tid = self.repo.create_tag("G1", {"group": "G1"})
        self.repo.update_tag_status(tid, "confirmed")
        self.repo.update_tag_spec(tid, {"group": "G1", "labels": [{"label_id": "b0001"}]})
        tag = self.repo.get_tag(tid)
        self.assertEqual(tag["status"], "confirmed")
        self.assertEqual(json.loads(tag["spec_json"])["labels"][0]["label_id"], "b0001")

    def test_create_and_get_script(self):
        tid = self.repo.create_tag("G1", {"group": "G1"})
        sid = self.repo.create_script(
            tid, "G1跑数", "SELECT 1", "oceanbase",
            "数仓应用-ads-portrait-mysql", "x_process_tmp.tmp_g1",
        )
        s = self.repo.get_script(sid)
        self.assertEqual(s["engine"], "oceanbase")
        self.assertIn("SELECT 1", s["sql_text"])
        self.assertEqual(s["version"], 1)
        self.assertEqual(s["tag_id"], tid)

    def test_update_script_bumps_version(self):
        tid = self.repo.create_tag("G1", {"group": "G1"})
        sid = self.repo.create_script(tid, "G1跑数", "SELECT 1", "oceanbase", "ds", "t")
        self.repo.update_script_sql(sid, "SELECT 2")
        s = self.repo.get_script(sid)
        self.assertEqual(s["version"], 2)
        self.assertIn("SELECT 2", s["sql_text"])

    def test_list_scripts_by_tag(self):
        t1 = self.repo.create_tag("G1", {"group": "G1"})
        t2 = self.repo.create_tag("G2", {"group": "G2"})
        self.repo.create_script(t1, "s1", "SELECT 1", "oceanbase", "ds", "t")
        self.repo.create_script(t2, "s2", "SELECT 2", "oceanbase", "ds", "t")
        self.assertEqual(len(self.repo.list_scripts(tag_id=t1)), 1)
        self.assertEqual(len(self.repo.list_scripts()), 2)

    def test_create_and_get_job(self):
        tid = self.repo.create_tag("G1", {"group": "G1"})
        sid = self.repo.create_script(tid, "s", "SELECT 1", "oceanbase", "ds", "t")
        manifest = {"apiVersion": "dayu-job/v1", "name": "G1标签跑数", "nodes": []}
        jid = self.repo.create_job(tid, "G1标签跑数", manifest, script_id=sid)
        j = self.repo.get_job(jid)
        self.assertEqual(j["name"], "G1标签跑数")
        self.assertEqual(j["status"], "draft")
        self.assertEqual(j["script_id"], sid)
        self.assertEqual(json.loads(j["manifest_json"])["apiVersion"], "dayu-job/v1")

    def test_update_job_plan_and_status(self):
        tid = self.repo.create_tag("G1", {"group": "G1"})
        jid = self.repo.create_job(tid, "G1标签跑数", {"apiVersion": "dayu-job/v1", "nodes": []})
        self.repo.update_job_plan(jid, {"plan_hash": "abc"})
        self.repo.update_job_status(jid, "planned")
        j = self.repo.get_job(jid)
        self.assertEqual(json.loads(j["plan_json"])["plan_hash"], "abc")
        self.assertEqual(j["status"], "planned")


if __name__ == "__main__":
    unittest.main()
