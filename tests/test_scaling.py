"""数据变多后轮询不变慢、记录也不缺：终止节点归档、历史和日志按需读并能取全、统计缓存、模板清单落表、传输压缩。"""
import datetime
import gzip
import http.client
import json
import os
import pathlib
import threading
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import boto3
from botocore.awsrequest import AWSResponse
from moto import mock_aws

import fakes
from fakes import E

import api
import awsx
import fleet
import reservations
import server
import store


class Console(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        self.aws = fakes.FakeAWS()
        fakes.install(self.aws)
        fakes.seed(regions=("us-east-1", "us-west-2"))
        api.invalidate()
        api._created.clear()
        api._session.update(connected=True, mode="local")

    def tearDown(self):
        fakes.uninstall()
        self.mock.stop()

    def call(self, method, path, body=None, query=None, expect=200):
        status, result = api.handle(method, path.split("/"), query or {}, body or {}, "tester")
        self.assertEqual(status, expect, result)
        return json.loads(api.dumps(result))

    def node(self, iid, hours_ago=1, state="running", stopped_after=None, region="us-east-1", **extra):
        """stopped_after: 启动多少小时后终止。"""
        launched = store.now() - int(hours_ago * 3600)
        item = {"instance_id": iid, "instance_type": E, "region": region, "az": region + "a", "state": state,
                "private_ip": "10.200.0.5", "launched_at": store.iso(launched), "price_hour": store.num(33.14),
                "owner": "alice", "request_id": ""}
        if stopped_after is not None:
            item.update(state="terminated", terminated_at=store.iso(launched + int(stopped_after * 3600)))
        item.update(extra)
        store.put(store.node_item(item))
        ec2 = self.aws.region(region)
        ec2.instances[iid] = {"InstanceId": iid, "State": {"Name": item["state"]}, "Tags": [], "InstanceType": E,
                              "Placement": {"AvailabilityZone": region + "a"},
                              "CapacityReservationSpecification": {"CapacityReservationPreference": "none"}}
        api.invalidate()
        return iid

    def ids(self, path="nodes", **query):
        return sorted(n["instance_id"] for n in self.call("GET", path, query={k: [v] for k, v in query.items()})["nodes"])


class ArchiveTest(Console):
    def test_terminated_nodes_leave_the_polls_but_stay_reachable(self):
        rid = self.call("POST", "requests", {"owner": "alice", "items": {E: 1}}, expect=201)["request_id"]
        running = self.node("i-0000000000000000a", 1)
        recent = self.node("i-0000000000000000b", 3, stopped_after=2, request_id=rid, terminated_at=store.iso())
        old = self.node("i-0000000000000000c", 80, stopped_after=1,
                        probe={"state": "busy", "util": [90], "history": [[1, 90], [301, 80]]})
        self.assertEqual(fleet.retire(), 2)
        api.invalidate()
        self.assertEqual([n["instance_id"] for n in store.nodes()], [running])
        self.assertEqual(sorted(n["instance_id"] for n in store.gone_nodes()), [recent, old])
        # 早期版本存在节点里的历史挪到单独的记录
        self.assertEqual(store.probe_history(old), [[1, 90], [301, 80]])
        self.assertNotIn("history", store.get_node(old)["probe"])
        self.assertEqual(self.ids(), [running])
        self.assertEqual(self.ids(gone="1"), [running, recent, old])
        kpi = self.call("GET", "overview")["kpi"]
        self.assertEqual(kpi["nodes"], 1)
        # 近 24 小时费用：运行中的 1 小时加上刚终止那台的 3 小时，三天前的不算
        self.assertAlmostEqual(kpi["spend_24h"], 33.14 * 4, delta=1)
        self.assertEqual([n["instance_id"] for n in self.call("GET", f"requests/{rid}")["nodes"]], [recent])

    def test_reservation_keeps_a_gone_node_listed_until_it_ends(self):
        iid = self.node("i-0000000000000000a")
        self.call("POST", "nodes/reserve", {"ids": [iid], "days": 0})
        reservations.process(sleep=lambda s: None)
        store.update_node(iid, {"state": "terminated", "terminated_at": store.iso()})
        fleet.retire()
        api.invalidate()
        listed = self.call("GET", "nodes")["nodes"]
        self.assertEqual([(n["instance_id"], n["reservation"]["state"]) for n in listed], [(iid, "active")])
        self.call("POST", "nodes/unreserve", {"ids": [iid]})
        reservations.process(sleep=lambda s: None)
        fleet.retire()
        api.invalidate()
        self.assertEqual(self.ids(), [])
        self.assertEqual(store.reservations(), [])
        gone = self.call("GET", "nodes", query={"gone": ["1"]})["nodes"]
        self.assertEqual(gone[0]["reservation"]["state"], "cancelled")

    def test_archived_nodes_are_not_registered_again(self):
        iid = self.node("i-0000000000000000a", 5, stopped_after=1, assignee="bob")
        fleet.retire()
        ec2 = self.aws.region("us-east-1")
        ec2.instances[iid].update(State={"Name": "running"}, LaunchTime=__import__("datetime").datetime.now(
            __import__("datetime").timezone.utc) - __import__("datetime").timedelta(hours=5),
            Tags=[{"Key": "app", "Value": "gpu-hunter"}])
        fleet.reconcile()
        self.assertEqual(store.get_node(iid)["assignee"], "bob")
        self.assertEqual(store.nodes(), [])


class OnDemandTest(Console):
    def test_history_and_log_only_in_the_detail(self):
        iid = self.node("i-0000000000000000a", probe={"state": "busy", "util": [70], "sample_at": 1000})
        store.put_probe_history(iid, [[600, 70]])
        self.call("POST", "nodes/reserve", {"ids": [iid], "days": 0})
        listed = self.call("GET", "nodes")["nodes"][0]
        self.assertNotIn("history", listed["probe"])
        self.assertNotIn("log", listed["reservation"])
        detail = self.call("GET", f"nodes/{iid}")["node"]
        self.assertEqual(detail["probe"]["history"], [[600, 70]])
        self.assertTrue(detail["reservation"]["log"])
        self.call("GET", "nodes/i-0ffffffffffffffff", expect=404)

    def test_past_hours_are_read_once(self):
        store.add_stats("us-east-1", {(E, "attempts"): 5}, store.now() - 7200)
        with patch.object(store, "stats_before", wraps=store.stats_before) as before, \
                patch.object(store, "stats_of_hour", wraps=store.stats_of_hour) as current:
            for _ in range(3):
                api.invalidate()
                self.assertEqual(self.call("GET", "overview")["kpi"]["attempts_24h"], 5)
        self.assertEqual((before.call_count, current.call_count), (1, 3))

    def test_template_list_comes_from_the_region_config(self):
        calls = []
        for name in ("us-east-1", "us-west-2"):
            ec2 = self.aws.region(name)
            real = ec2.describe_launch_templates
            ec2.describe_launch_templates = lambda real=real, name=name, **kw: calls.append(name) or real(**kw)
        rows = self.call("GET", "templates")["regions"]
        self.assertEqual(sorted(calls), ["us-east-1", "us-west-2"])
        self.assertTrue(all(r["templates"] for r in rows))
        self.assertTrue(store.region("us-east-1")["template_list"])
        del calls[:]
        self.call("GET", "templates")
        self.assertEqual(calls, [])
        template = rows[0]["templates"][0]
        self.call("POST", f"templates/us-east-1/{template['id']}/versions", {"changes": {"root_gb": 500}}, expect=201)
        listed = self.call("GET", "templates")["regions"][0]["templates"][0]
        self.assertEqual(listed["latest_version"], template["latest_version"] + 1)
        del calls[:]
        self.call("GET", "templates", query={"fresh": ["1"]})
        self.assertEqual(sorted(set(calls)), ["us-east-1", "us-west-2"])

    def test_releasing_many_nodes_updates_every_counter(self):
        rid = self.call("POST", "requests", {"owner": "alice", "items": {E: 4}}, expect=201)["request_id"]
        ids = [self.node(f"i-000000000000000{i}a", request_id=rid,
                         region="us-east-1" if i < 2 else "us-west-2",
                         overflow={"state": "pending", "deadline": store.now() + 300, "reason": "x"}) for i in range(4)]
        store.update(store.req_pk(rid), "META", {"held": {E: 4}, "remaining": {E: 0}})
        west = self.aws.region("us-west-2")
        west.terminate_instances = lambda InstanceIds: (_ for _ in ()).throw(fakes.error("UnauthorizedOperation", "TerminateInstances"))
        out = self.call("POST", "nodes/release", {"ids": ids, "confirm": 4})
        self.assertEqual((sorted(out["released"]), out["failed"]), (sorted(ids[:2]), {"us-west-2": "UnauthorizedOperation"}))
        self.assertEqual((store.get_request(rid)["held"][E], store.get_request(rid)["remaining"][E]), (2, 2))
        self.assertEqual([store.get_node(i)["overflow"]["state"] for i in ids], ["released", "released", "pending", "pending"])
        self.assertEqual(len([e for e in store.request_events(rid) if "释放了" in e["message"]]), 2)


class HistoryTest(Console):
    """历史再多，进行中的不漏，其余能一次取全。"""

    def listed(self, **query):
        out = self.call("GET", "requests", query={k: [v] for k, v in query.items()})
        return [r["request_id"] for r in out["requests"]], out["truncated"]

    def test_paused_requests_stay_listed_however_long_the_history_is(self):
        fakes.request("r-paused", need={E: 1}, created="2026-01-01T00:00:00Z", status="paused")
        fakes.request("r-running", need={fakes.G: 1}, created="2026-01-02T00:00:00Z")
        for i in range(5):
            fakes.request(f"r-done{i}", created=f"2026-02-0{i + 1}T00:00:00Z", status="cancelled")
        with patch.object(api, "REQUEST_HISTORY", 3):
            self.assertEqual(self.listed(), (["r-done4", "r-done3", "r-done2", "r-running", "r-paused"], 3))
            ids, truncated = self.listed(all="1")
            self.assertEqual((len(ids), truncated), (7, 0))
        # 只有那个很早的暂停任务在用这个机型，删机型要拦下
        self.assertIn("r-paused", self.call("DELETE", f"catalog/{E}", expect=409)["error"])

    def test_terminated_nodes_beyond_the_first_batch_can_be_loaded(self):
        for i in range(4):
            self.node(f"i-000000000000000{i}a", hours_ago=10 - i, stopped_after=1)
        fleet.retire()
        api.invalidate()
        with patch.object(api, "NODE_HISTORY", 2):
            out = self.call("GET", "nodes", query={"gone": ["1"]})
            self.assertEqual((sorted(n["instance_id"][-2:] for n in out["nodes"]), out["truncated"]), (["2a", "3a"], 2))
            out = self.call("GET", "nodes", query={"gone": ["1"], "all": ["1"]})
            self.assertEqual((len(out["nodes"]), out["truncated"]), (4, 0))

    def test_events_and_audit_log_can_be_loaded_in_full(self):
        rid = self.call("POST", "requests", {"owner": "alice", "items": {E: 1}}, expect=201)["request_id"]
        for i in range(5):
            time.sleep(0.002)   # 时间戳到毫秒，错开才有确定的顺序
            store.event("info", f"事件 {i}", rid)
            store.audit("bob", f"操作 {i}")
        with patch.object(api, "EVENT_HISTORY", 3), patch.object(api, "AUDIT_HISTORY", 2):
            out = self.call("GET", f"requests/{rid}")
            self.assertEqual(([e["message"] for e in out["events"]], out["truncated"]), (["事件 4", "事件 3", "事件 2"], 3))
            out = self.call("GET", f"requests/{rid}", query={"all": ["1"]})
            self.assertEqual((sum(e["message"].startswith("事件") for e in out["events"]), out["truncated"]), (5, 0))
            out = self.call("GET", "audit")
            self.assertEqual(([e["action"] for e in out["entries"]], out["truncated"]), (["操作 4", "操作 3"], 2))
            out = self.call("GET", "audit", query={"all": ["1"]})
            self.assertEqual((sum(e["action"].startswith("操作") for e in out["entries"]), out["truncated"]), (5, 0))

    def test_bulk_operations_are_recorded_in_full(self):
        ids = ", ".join(f"i-{n:017x}" for n in range(100))
        store.audit("bob", "释放节点", ids)
        store.event("info", ids, "r1")
        self.assertEqual((store.audit_list()[0]["target"], store.request_events("r1")[0]["message"]), (ids, ids))

    def test_quota_history_reads_every_page(self):
        pages = [[{"Status": "APPROVED", "DesiredValue": 96.0,
                   "Created": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)}],
                 [{"Status": "PENDING", "DesiredValue": 192.0,
                   "Created": datetime.datetime(2026, 2, 1, tzinfo=datetime.timezone.utc)}]]

        def history(self, ServiceCode, QuotaCode, NextToken=None):
            page = int(NextToken or 0)
            return dict({"RequestedQuotas": pages[page]}, **({"NextToken": str(page + 1)} if page + 1 < len(pages) else {}))
        with patch.object(fakes.FakeQuotas, "list_requested_service_quota_change_history_by_quota", history):
            out = self.call("GET", "quotas/us-east-1/history", query={"code": ["L-DB2E81BA"]})
        self.assertEqual([r["value"] for r in out["requests"]], [192, 96])   # 新的在前

    def test_platform_topics_are_found_among_many(self):
        sns = boto3.client("sns", region_name="us-east-1")
        for i in range(120):
            sns.create_topic(Name=f"aaa-{i:03d}")
        mine = sns.create_topic(Name="gpu-hunter-notify")["TopicArn"]
        store.update("SETTINGS", "GLOBAL", {"allowed_topics": []})
        api.invalidate()
        self.assertEqual(len(self.call("GET", "sns/topics")["topics"]), 121)
        store.update("SETTINGS", "GLOBAL", {"allowed_topics": [mine.rsplit(":", 1)[0] + ":gpu-hunter-*"]})
        api.invalidate()
        self.assertEqual([t["arn"] for t in self.call("GET", "sns/topics")["topics"]], [mine])

    def test_reconcile_checks_every_untagged_node_by_id(self):
        for n in range(205):   # 过滤条件一次最多 200 个值，多出来的不能当成已终止
            self.node(f"i-{n:017x}")
        fleet.reconcile()
        self.assertEqual({n["state"] for n in store.nodes()}, {"running"})

    def test_ec2_queries_follow_empty_pages(self):
        pages = iter([{"Reservations": [], "NextToken": "a"},
                      {"Reservations": [{"Instances": [{"InstanceId": "i-1"}]}]}])
        tokens = []
        ec2 = SimpleNamespace(describe_instances=lambda **kw: tokens.append(kw.get("NextToken")) or next(pages))
        self.assertEqual(awsx.instances(ec2, Filters=[]), [{"InstanceId": "i-1"}])
        self.assertEqual(tokens, [None, "a"])


class CompressionTest(unittest.TestCase):
    def test_dynamodb_responses_are_asked_for_compressed_and_unpacked(self):
        body = gzip.compress(json.dumps({"Items": [{"pk": {"S": "x"}, "n": {"N": "1"}}], "Count": 1}).encode())
        seen = {}

        class Raw:
            def stream(self, **_):
                yield body

        def canned(request, **_):
            seen["accept"] = request.headers.get("Accept-Encoding")
            return AWSResponse(request.url, 200, {"content-encoding": "gzip"}, Raw())

        client = awsx.compressed(boto3.client("dynamodb", region_name="us-east-1", aws_access_key_id="a",
                                              aws_secret_access_key="b"))
        client.meta.events.register("before-send.dynamodb", canned)
        out = client.query(TableName="t", KeyConditionExpression="pk = :p", ExpressionAttributeValues={":p": {"S": "x"}})
        self.assertEqual((out["Items"][0]["n"]["N"], seen["accept"].decode() if isinstance(seen["accept"], bytes) else seen["accept"]),
                         ("1", "gzip"))

    def test_console_responses_are_compressed_when_the_browser_accepts(self):
        web = os.path.join(fakes.ROOT, "web")
        httpd = server.make_server(("127.0.0.1", 0), server.Token(fixed="secret"), web)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            def fetch(headers):
                conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=20)
                conn.request("GET", "/app.js", headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                conn.close()
                return resp.getheader("Content-Encoding"), data

            plain = pathlib.Path(web, "app.js").read_bytes()
            self.assertEqual(fetch({}), (None, plain))
            encoding, data = fetch({"Accept-Encoding": "gzip, deflate"})
            self.assertEqual((encoding, gzip.decompress(data)), ("gzip", plain))
            self.assertLess(len(data), len(plain) // 3)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
