"""控制台接口、模板、导入导出。"""
import json
import pathlib
import re
import unittest
from unittest.mock import patch

import fakes
from fakes import E, G
from moto import mock_aws

import api
import awsx
import configio
import reservations
import store


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        self.aws = fakes.FakeAWS()
        fakes.install(self.aws)
        fakes.seed(regions=("us-east-1", "us-west-2", "eu-south-2"))
        store.update("REGION#eu-south-2", "CONFIG", {"quotas": {"L-DB2E81BA": 0}})
        api.invalidate()
        api._session.update(connected=True, mode="local")

    def tearDown(self):
        fakes.uninstall()
        self.mock.stop()

    def call(self, method, path, body=None, query=None, expect=None):
        status, result = api.handle(method, path.split("/"), query or {}, body or {}, "tester")
        result = json.loads(api.dumps(result))
        if expect:
            self.assertEqual(status, expect, result)
            return result
        self.assertLess(status, 300, result)
        return result

    def submit(self, **extra):
        body = {"owner": "alice", "items": {E: 2}}
        body.update(extra)
        return self.call("POST", "requests", body)

    def kicks(self):
        return [i["action"] for i in store.query("KICK")]

    def test_preflight_explains_unusable_regions(self):
        result = self.call("POST", "preflight", {"items": {E: 2}})
        by_name = {r["region"]: r for r in result["regions"]}
        self.assertTrue(by_name["us-east-1"]["ok"])
        self.assertEqual(by_name["eu-south-2"]["types"][E]["why"], "配额不足")
        self.assertEqual(result["price"][E], [33.14, 33.14])
        capped = self.call("POST", "preflight", {"items": {E: 1}, "max_price": 10})
        self.assertEqual(capped["uncovered"], [E])

    def test_create_validates_and_kicks_the_controller(self):
        out = self.submit(priority=1, tags={"team": "ai"}, expire_hours=2)
        meta = store.get_request(out["request_id"])
        self.assertEqual((meta["priority"], meta["gsi1pk"], meta["regions"]), (1, "ACTIVE", ["*"]))
        self.assertIn("dispatch", self.kicks())
        self.assertIn("error", self.call("POST", "requests", {"owner": "a", "items": {E: 1}, "max_price": 1}, expect=409))
        self.call("POST", "requests", {"owner": "a", "items": {E: 99}}, expect=400)
        self.call("POST", "requests", {"owner": "a", "items": {"x.large": 1}}, expect=400)
        self.call("POST", "requests", {"owner": "", "items": {E: 1}}, expect=400)

    def test_pause_resume_cancel_and_need_changes(self):
        rid = self.submit()["request_id"]
        self.call("POST", f"requests/{rid}/pause")
        self.assertEqual(store.get_request(rid)["gsi1pk"], "REQ")
        self.call("POST", f"requests/{rid}/resume")
        store.claim_launched(store.claim(rid, "us-east-1", E, 2, "t"), ["i-0aaaaaaaaaaaaaaa1", "i-0aaaaaaaaaaaaaaa2"])
        self.call("PATCH", f"requests/{rid}", {"need": {E: 1}}, expect=409)  # 启动中的不能减
        updated = self.call("PATCH", f"requests/{rid}", {"need": {E: 3, G: 1}, "priority": 1})
        self.assertEqual((updated["request"]["need"], updated["request"]["remaining"]), ({E: 3, G: 1}, {E: 1, G: 1}))
        self.call("POST", f"requests/{rid}/cancel")
        self.call("POST", f"requests/{rid}/resume", expect=409)

    def test_increasing_a_satisfied_request_reopens_it(self):
        rid = self.submit(items={E: 1})["request_id"]
        claim = store.claim(rid, "us-east-1", E, 1, "t")
        store.claim_commit(claim, [{"instance_id": "i-0123456789abcdef0", "instance_type": E, "region": "us-east-1",
                                    "launched_at": store.iso(), "state": "running", "request_id": rid}])
        store.try_satisfy(rid)
        out = self.call("PATCH", f"requests/{rid}", {"need": {E: 2}})
        self.assertTrue(out["reopened"])
        self.assertEqual(out["request"]["status"], "running")
        detail = self.call("GET", f"requests/{rid}")
        self.assertEqual([n["instance_id"] for n in detail["nodes"]], ["i-0123456789abcdef0"])

    def test_queue_position_counts_requests_ahead(self):
        first = self.submit()["request_id"]
        second = self.submit()["request_id"]
        listed = {r["request_id"]: r for r in self.call("GET", "requests")["requests"]}
        self.assertEqual((listed[first]["ahead"], listed[second]["ahead"]), ({E: 0}, {E: 1}))

    def node(self, iid="i-0123456789abcdef0", region="us-east-1"):
        ec2 = self.aws.region(region)
        ec2.instances[iid] = {"InstanceId": iid, "State": {"Name": "running"}, "Tags": []}
        store.put(store.node_item({"instance_id": iid, "instance_type": E, "region": region, "state": "running",
                                   "private_ip": "10.200.0.5", "launched_at": "2026-12-28T00:00:00Z",
                                   "price_hour": store.num(33.14), "owner": "alice", "request_id": ""}))
        api.invalidate()
        return iid

    def surplus(self, rid, iid, region="us-east-1"):
        """任务需要 1 台却已开出 2 台里被列为超额的那台。"""
        self.node(iid, region)
        store.update_node(iid, {"request_id": rid, "overflow": {"state": "pending", "deadline": store.now() + 300,
                                                                  "reason": "超出需求"}})
        store.update(store.req_pk(rid), "META", {"held": {E: 2}, "remaining": {E: -1}})
        api.invalidate()
        return iid

    def test_surplus_nodes_can_be_confirmed_or_released(self):
        rid = self.submit(items={E: 1})["request_id"]
        kept = self.surplus(rid, "i-0aaaaaaaaaaaaaaa1")
        problems = self.call("GET", "overview")["problems"]
        self.assertTrue(any("超出需求" in p["text"] and p["href"] == "#/nodes/extra" for p in problems), problems)
        self.assertEqual(self.call("GET", f"requests/{rid}")["request"]["extra"], {E: 1})
        out = self.call("POST", "nodes/confirm", {"ids": [kept]})
        self.assertEqual((out["confirmed"], store.get_node(kept)["overflow"]["by"]), ([kept], "tester"))
        self.assertEqual(self.call("POST", "nodes/confirm", {"ids": [kept]})["skipped"], [kept])
        dropped = self.surplus(rid, "i-0aaaaaaaaaaaaaaa2", "us-west-2")
        self.call("POST", "nodes/release", {"ids": [dropped], "confirm": 1})
        self.assertEqual(store.get_node(dropped)["overflow"]["state"], "released")
        self.assertEqual((store.get_request(rid)["held"][E], store.get_request(rid)["remaining"][E]), (1, 0))

    def test_reserving_a_surplus_node_keeps_it(self):
        rid = self.submit(items={E: 1})["request_id"]
        iid = self.surplus(rid, "i-0aaaaaaaaaaaaaaa1")
        self.assertEqual(self.call("POST", "nodes/reserve", {"ids": [iid], "days": 0})["queued"], [iid])
        self.assertEqual(store.get_node(iid)["overflow"]["state"], "kept")

    def test_nodes_release_needs_confirmation(self):
        iid = self.node()
        listed = self.call("GET", "nodes")
        self.assertGreater(listed["nodes"][0]["cost"], 0)
        self.call("POST", "nodes/release", {"ids": [iid]}, expect=400)
        self.call("POST", "nodes/release", {"ids": ["i-0ffffffffffffffff"], "confirm": 1}, expect=400)
        out = self.call("POST", "nodes/release", {"ids": [iid], "confirm": 1})
        self.assertEqual(out["released"], [iid])
        self.assertEqual(self.aws.region("us-east-1").instances[iid]["State"]["Name"], "terminated")
        self.assertEqual(store.get_node(iid)["released_by"], "tester")
        self.call("PATCH", f"nodes/{iid}", {"assignee": "bob"})
        self.assertEqual(store.get_node(iid)["assignee"], "bob")

    def test_reserve_cancel_and_release_with_reservation(self):
        iid = self.node()
        self.aws.region("us-east-1").instances[iid].update(
            {"InstanceType": E, "Placement": {"AvailabilityZone": "us-east-1a"},
             "CapacityReservationSpecification": {"CapacityReservationPreference": "none"}})
        listed = self.call("GET", "nodes")["nodes"][0]
        self.assertEqual((listed["reservation"], listed["reserve_quota_ok"]), (None, True))
        self.call("POST", "nodes/reserve", {"ids": [iid], "days": 400}, expect=400)
        out = self.call("POST", "nodes/reserve", {"ids": [iid, iid], "days": 1})
        self.assertEqual((out["queued"], out["skipped"]), ([iid], {}))
        self.assertIn("reserve", self.kicks())
        again = self.call("POST", "nodes/reserve", {"ids": [iid]})
        self.assertEqual(again["skipped"], {iid: "已经有进行中或生效的预留"})
        reservations.process(sleep=lambda s: None)
        api.invalidate()
        item = self.call("GET", "nodes")["nodes"][0]["reservation"]
        self.assertEqual((item["state"], item["days"], item["price_hour"]), ("active", 1, 33.14))
        kpi = self.call("GET", "overview")["kpi"]
        self.assertEqual((kpi["reserved"], kpi["reserved_unused"]), (1, 0))
        out = self.call("POST", "nodes/release", {"ids": [iid], "confirm": 1, "cancel_reservation": True})
        self.assertEqual(out["cancelled_reservations"], [iid])
        reservations.process(sleep=lambda s: None)
        self.assertEqual(store.reservation(iid)["state"], "cancelled")
        self.assertEqual([c["State"] for c in self.aws.region("us-east-1").reservations.values()], ["cancelled"])
        self.assertEqual(self.call("POST", "nodes/unreserve", {"ids": [iid]})["cancelled"], [])

    def test_quota_room_counts_one_extra_machine(self):
        store.update("REGION#us-east-1", "CONFIG", {"quotas": {"L-DB2E81BA": 192}})
        api.invalidate()
        iid = self.node()
        listed = {n["instance_id"]: n for n in self.call("GET", "nodes")["nodes"]}
        self.assertFalse(listed[iid]["reserve_quota_ok"])

    def test_idle_nodes_show_on_overview_and_settings_are_editable(self):
        iid = self.node()
        store.update_node(iid, {"probe": {"state": "idle", "idle_since": 1, "sample_at": 7200}})
        api.invalidate()
        overview = self.call("GET", "overview")
        self.assertEqual((overview["kpi"]["idle"], overview["kpi"]["idle_hourly"]), (1, 33.14))
        self.assertTrue(any("GPU 闲置" in p["text"] and p["href"] == "#/nodes/idle" for p in overview["problems"]))
        out = self.call("PATCH", "settings", {"idle": {"minutes": 30, "threshold": 10}})
        self.assertEqual(out["idle"], {"enabled": True, "threshold": 10, "minutes": 30})
        self.call("PATCH", "settings", {"idle": {"minutes": 1}}, expect=400)
        self.call("PATCH", "settings", {"idle": {"enabled": False}})
        self.assertIsNone(self.call("GET", "overview")["kpi"]["idle"])
        self.assertIn("gpu-hunter-probe", self.call("GET", "probe")["script"])

    def test_template_probe_survives_user_script_edits(self):
        region, template = "us-east-1", f"lt-{fakes.region_hash('us-east-1')}"
        path = f"templates/{region}/{template}"
        first = self.call("GET", path)["versions"][0]["data"]
        self.assertEqual((first["gpu_probe"], first["user_data"], first["reservation_preference"]), (True, "", "none"))
        self.call("POST", f"{path}/versions", {"source_version": 1, "changes": {"user_data": "#!/bin/bash\necho hi\n"}})
        data = self.call("GET", path)["versions"][0]["data"]
        self.assertEqual((data["gpu_probe"], data["user_data"], data["reservation_preference"]),
                         (True, "#!/bin/bash\necho hi\n", "none"))
        self.call("POST", f"{path}/versions", {"source_version": 2, "changes": {"gpu_probe": False}})
        data = self.call("GET", path)["versions"][0]["data"]
        self.assertEqual((data["gpu_probe"], data["user_data"]), (False, "#!/bin/bash\necho hi\n"))
        self.call("POST", f"{path}/versions", {"source_version": 3, "changes": {"reservation_preference": "open"}})
        self.assertEqual(self.call("GET", path)["versions"][0]["data"]["reservation_preference"], "open")
        self.call("POST", f"{path}/versions", {"changes": {"reservation_preference": "both"}}, expect=400)
        self.call("POST", f"{path}/versions", {"source_version": 3, "changes": {"user_data": ""}})
        data = self.call("GET", path)["versions"][0]["data"]
        self.assertEqual((data["gpu_probe"], data["user_data"], data["key_name"]), (False, "", "gpu-hunter"))

    def test_refreshing_types_only_fills_in_missing_weights(self):
        self.call("PATCH", "regions/us-east-1", {"weights": {E: 0.11}})
        store.update("REGION#us-west-2", "CONFIG", {"weights": {}})
        out = self.call("POST", "catalog", {"types": [E, "p5.48xlarge"]})
        self.assertTrue(all(t["ok"] for t in out["types"].values()), out)
        self.assertEqual(float(store.region("us-east-1")["weights"][E]), 0.11)
        self.assertGreater(float(store.region("us-west-2")["weights"][E]), 0)

    def test_export_still_imports_after_a_type_is_deleted(self):
        self.call("DELETE", f"catalog/{fakes.G}")
        exported = self.call("GET", "export")
        self.assertNotIn(fakes.G, exported["regions"]["us-east-1"]["weights"])
        self.assertEqual(self.call("POST", "import", {"config": exported})["errors"], [])

    def test_add_instance_type_discovers_offerings_and_prices(self):
        out = self.call("POST", "catalog", {"types": ["p5.48xlarge"]})
        self.assertEqual(out["types"]["p5.48xlarge"]["regions"], 2)
        item = store.catalog()["p5.48xlarge"]
        self.assertEqual((item["quota_code"], float(item["prices"]["us-east-1"])), ("L-417A185B", 55.04))
        self.assertGreater(float(store.region("us-east-1")["weights"]["p5.48xlarge"]), 0)
        self.assertIn("error", self.call("POST", "catalog", {"types": ["m5.large"]}, expect=400))

    def test_type_in_use_cannot_be_deleted(self):
        self.submit()
        self.call("DELETE", f"catalog/{E}", expect=409)
        self.call("DELETE", f"catalog/{G}")
        self.assertNotIn(G, store.catalog())

    def test_region_weights_and_template_choice(self):
        self.call("PATCH", "regions/us-east-1", {"weights": {E: 0.2}, "key_name": "team-a"})
        region = store.region("us-east-1")
        self.assertEqual((float(region["weights"][E]), region["key_name"]), (0.2, "team-a"))
        self.call("PATCH", "regions/us-east-1", {"weights": {E: 2}}, expect=400)
        self.call("PATCH", "regions/us-east-1", {"state_machine_arn": "x"}, expect=400)

    def test_template_versions_edit_and_bulk(self):
        listed = self.call("GET", "templates")["regions"]
        template = listed[0]["templates"][0]["id"]
        region = listed[0]["region"]
        out = self.call("POST", f"templates/{region}/{template}/versions",
                        {"source_version": "$Default", "changes": {"root_gb": 500, "user_data": "#!/bin/bash\necho hi"},
                         "set_default": True, "use": True})
        self.assertEqual(out["version"], 2)
        detail = self.call("GET", f"templates/{region}/{template}")
        latest = detail["versions"][0]["data"]
        self.assertEqual((latest["root_gb"], latest["user_data"], latest["key_name"]), (500, "#!/bin/bash\necho hi", "gpu-hunter"))
        self.call("POST", f"templates/{region}/{template}/versions", {"changes": {"root_gb": 20}}, expect=400)
        bulk = self.call("POST", "templates/bulk", {"regions": ["us-east-1", "us-west-2"], "changes": {"key_name": "team-a"}})
        self.assertEqual(bulk["failed"], {})
        self.call("POST", "templates/bulk", {"regions": ["us-east-1"], "changes": {"image_id": "ami-0123456789"}}, expect=400)

    def test_export_round_trip_and_import_changes(self):
        exported = self.call("GET", "export")
        same = self.call("POST", "import", {"config": json.dumps(exported)})
        self.assertEqual((same["valid"], same["changes"]), (True, []), same)
        exported["settings"]["interval_seconds"] = 20
        exported["regions"]["us-east-1"]["weights"][E] = 0.11
        exported["instance_types"]["p5.48xlarge"] = {"enabled": True}
        preview = self.call("POST", "import", {"config": exported})
        self.assertEqual(sorted(c["path"] for c in preview["changes"]),
                         ["instance_types.p5.48xlarge", "regions.us-east-1.weights." + E, "settings.interval_seconds"])
        self.assertEqual(int(store.settings()["interval_seconds"]), 30)  # 预览不写入
        self.call("POST", "import", {"config": exported, "apply": True})
        self.assertEqual(int(store.settings()["interval_seconds"]), 20)
        self.assertEqual(float(store.region("us-east-1")["weights"][E]), 0.11)
        self.assertIn("p5.48xlarge", store.catalog())

    def test_import_skips_regions_that_are_not_deployed(self):
        deployed = {c["region"] for c in store.regions()}
        missing = sorted(configio.REGIONS - deployed)[:2]
        data = {"format": configio.FORMAT, "version": 1,
                "regions": dict({r: {"enabled": True, "weights": {E: 0.5}} for r in missing},
                                **{"us-east-1": {"weights": {E: 0.33}}})}
        preview = self.call("POST", "import", {"config": data})
        self.assertEqual((preview["valid"], preview["skipped"]), (True, missing), preview)
        self.assertEqual([c["path"] for c in preview["changes"]], ["regions.us-east-1.weights." + E])
        applied = self.call("POST", "import", {"config": data, "apply": True})
        self.assertTrue(applied["applied"])
        self.assertEqual(float(store.region("us-east-1")["weights"][E]), 0.33)
        self.assertEqual({c["region"] for c in store.regions()}, deployed)  # 没有凭空建出区域

    def test_platform_region_list_matches_deploy_scripts(self):
        lib = (pathlib.Path(__file__).resolve().parents[1] / "deploy" / "lib.sh").read_text(encoding="utf-8")
        listed = re.search(r'ALL_REGIONS="(.*?)"', lib, re.S).group(1).replace("\\", " ").split()
        self.assertEqual(set(listed), set(configio.REGIONS))

    def test_import_rejects_bad_values_and_unknown_fields(self):
        bad = {"format": configio.FORMAT, "version": 1, "settings": {"interval_seconds": 0, "colour": "red"},
               "regions": {"mars-1": {}, "us-east-1": {"weights": {E: 3}}}, "instance_types": {"m5.large": {}}}
        out = self.call("POST", "import", {"config": bad})
        self.assertFalse(out["valid"])
        text = "\n".join(out["errors"])
        for expected in ("settings.interval_seconds", "settings.colour", "regions.mars-1", "weights", "m5.large"):
            self.assertIn(expected, text)
        self.call("POST", "import", {"config": "{not json"}, expect=400)

    def test_settings_topics_quotas_and_audit(self):
        import boto3
        boto3.client("sns", region_name="us-east-1").create_topic(Name="gpu-alerts")
        topics = self.call("GET", "sns/topics", query={"region": ["us-east-1"]})["topics"]
        self.assertEqual(topics[0]["name"], "gpu-alerts")
        self.call("PATCH", "settings", {"notify": {"topic_arn": topics[0]["arn"], "digest_hour": 1}})
        self.assertEqual(self.call("GET", "settings")["notify"]["digest_hour"], 1)
        self.call("PATCH", "settings", {"notify": {"topic_arn": "arn:aws:sqs:x"}}, expect=400)
        self.call("POST", "notify/test", {"topic_arn": topics[0]["arn"]})
        self.assertIn("test_notify", self.kicks())
        table = self.call("GET", "quotas")
        east = [r for r in table["regions"] if r["region"] == "us-east-1"][0]
        self.assertEqual(east["quotas"]["L-DB2E81BA"]["fits"][E], 8)
        self.call("POST", "quotas/us-east-1", {"code": "L-DB2E81BA", "value": 768})
        history = self.call("GET", "quotas/us-east-1/history", query={"code": ["L-DB2E81BA"]})
        self.assertEqual(history["requests"][0]["status"], "PENDING")
        self.assertIn("申请配额", [e["action"] for e in self.call("GET", "audit")["entries"]])

    def test_notifications_only_go_to_allowed_topics(self):
        import boto3
        sns = boto3.client("sns", region_name="us-east-1")
        own = sns.create_topic(Name="gpu-hunter-notify")["TopicArn"]
        listed = sns.create_topic(Name="gpu-alerts")["TopicArn"]
        other = sns.create_topic(Name="deploy-pipeline")["TopicArn"]
        store.update("SETTINGS", "GLOBAL", {"allowed_topics": [own.rsplit(":", 1)[0] + ":gpu-hunter-*", listed]})
        api.invalidate()
        topics = self.call("GET", "sns/topics", query={"region": ["us-east-1"]})["topics"]
        self.assertEqual([t["name"] for t in topics], ["gpu-alerts", "gpu-hunter-notify"])
        self.call("PATCH", "settings", {"notify": {"topic_arn": listed}})
        refused = self.call("PATCH", "settings", {"notify": {"topic_arn": other}}, expect=400)
        self.assertIn("NOTIFY_TOPIC_ARNS", refused["error"])
        self.call("POST", "notify/test", {"topic_arn": other}, expect=400)
        config = self.call("GET", "export")
        config["settings"]["notify"]["topic_arn"] = other
        checked = self.call("POST", "import", {"config": config})
        self.assertFalse(checked["valid"], checked)

    def test_template_page_lists_launch_subnets(self):
        region = self.call("GET", "templates")["regions"][0]
        detail = self.call("GET", f"templates/{region['region']}/{region['templates'][0]['id']}")
        self.assertEqual(len(detail["subnets"]), 4)
        self.assertEqual({s["az_id"] for s in detail["subnets"]}, set(fakes.azs(region["region"])))

    def test_local_console_needs_its_role(self):
        class Denied(fakes.FakeSTS):
            def get_caller_identity(self):
                if awsx._state["base"]:
                    raise fakes.error("AccessDenied", "AssumeRole")
                return super().get_caller_identity()

        with patch.object(fakes, "FakeSTS", Denied):
            view = api.connect(None)
        self.assertFalse(view["connected"], view)
        self.assertEqual([(c["name"], c["ok"]) for c in view["checks"]], [("凭证", True), ("操作员角色", False)])
        self.assertIn("CONSOLE_OPERATOR_ARNS", view["checks"][1]["detail"])

    def test_only_platform_templates_can_be_read_or_changed(self):
        region = self.call("GET", "templates")["regions"][0]["region"]
        refused = self.call("GET", f"templates/{region}/lt-0123456789abcdef0", expect=400)
        self.assertIn("不是本平台的启动模板", refused["error"])
        self.call("POST", f"templates/{region}/lt-0123456789abcdef0/versions", {"changes": {"root_gb": 500}}, expect=400)
        self.call("POST", f"templates/{region}/lt-0123456789abcdef0/default", {"version": 1}, expect=400)

    def test_overview_flags_requests_with_nowhere_to_go(self):
        self.submit()
        for region in ("us-east-1", "us-west-2"):
            store.update(f"REGION#{region}", "CONFIG", {"enabled": False})
        api.invalidate()
        problems = self.call("GET", "overview")["problems"]
        self.assertTrue(any("没有任何区域可申请" in p["text"] for p in problems), problems)

    def test_overview_marks_only_demanded_types_as_wanted(self):
        rid = self.submit()["request_id"]
        api.invalidate()
        cells = self.call("GET", "overview")["matrix"][0]["types"]
        need = set(store.get_request(rid)["need"])
        self.assertEqual({t for t, c in cells.items() if c["wanted"]}, need)
        self.call("POST", f"requests/{rid}/cancel")
        api.invalidate()
        cells = self.call("GET", "overview")["matrix"][0]["types"]
        self.assertFalse(any(c["wanted"] for c in cells.values()))


if __name__ == "__main__":
    unittest.main()
