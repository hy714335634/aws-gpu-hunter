"""区域区域轮询和控制器。"""
import json
import time
import unittest
from unittest import mock

import fakes
from fakes import E, G
from moto import mock_aws

import awsx
import overflow
import store

worker = fakes.load_lambda("worker")
controller = fakes.load_lambda("controller")


class Base(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        self.aws = fakes.FakeAWS()
        fakes.install(self.aws)
        worker.clear_cache()
        fakes.seed()

    def tearDown(self):
        fakes.uninstall()
        self.mock.stop()

    def lease(self, region, token="t1"):
        store.lease_acquire(region, token, store.now() + 120, store.live(region).get("lease_token"))
        return {"lease": token, "count": 0}

    def tick(self, region="us-east-1", event=None):
        ec2 = self.aws.region(region)
        event = event or {"lease": store.live(region).get("lease_token") or "t1", "count": 0}
        if not store.live(region):
            self.lease(region, event["lease"])
        pacer = worker.Pacer(120, sleep=lambda s: None)
        return worker.Tick(region, event, ec2, ec2, pacer=pacer, run_seconds=0).run()

    def meta(self, rid="r1"):
        return store.get_request(rid)

    def invariant(self, rid="r1"):
        meta = self.meta(rid)
        for itype, need in meta["need"].items():
            pending = meta.get("pending", {}).get(itype, 0)
            self.assertEqual(meta["remaining"][itype] + pending + meta["held"][itype], need, (itype, meta))


class SchedulerTest(Base):
    def test_launch_confirm_commit_and_satisfy(self):
        fakes.request(need={E: 1})
        self.aws.region("us-east-1").behaviour = ["ok"]
        out = self.tick()
        self.assertEqual((out["done"], out["waitSeconds"]), (False, worker.RESOLVE_EVERY))
        self.assertEqual((self.meta()["remaining"][E], self.meta()["pending"][E], self.meta()["held"][E]), (0, 1, 0))
        self.aws.region("us-east-1").settle()
        out = self.tick(event={"lease": "t1", "count": 1})
        self.assertEqual(self.meta()["status"], "satisfied")
        node = store.nodes()[0]
        self.assertEqual((node["region"], node["ssh_user"], node["request_id"], float(node["price_hour"])),
                         ("us-east-1", "ubuntu", "r1", 33.14))
        region = store.region("us-east-1")
        self.assertEqual(int(region["launched"][E]), 1)
        self.assertGreater(float(region["weights"][E]), 0.9 - 0.5)
        stats = store.stats_since(1)[0]
        self.assertEqual(int(stats[f"{E}|launched"]), 1)
        self.invariant()

    def test_a_launched_instance_stops_other_regions(self):
        fakes.request(need={E: 1})
        for region in ("us-east-1", "us-west-2"):
            self.aws.region(region).default = "ok"
        self.tick("us-east-1")
        self.tick("us-west-2")
        total = sum(len(self.aws.region(r).instances) for r in ("us-east-1", "us-west-2"))
        self.assertEqual(total, 1)
        self.invariant()

    def test_weight_update_creates_missing_maps(self):
        store.update("REGION#us-east-1", "CONFIG", {"weights": None, "launched": None})
        store.add_launched("us-east-1", E, 0.5, 2)
        region = store.region("us-east-1")
        self.assertEqual((float(region["weights"][E]), int(region["launched"][E])), (0.5, 2))

    def test_launched_instances_carry_deploy_tags(self):
        store.update("SETTINGS", "GLOBAL", {"extra_tags": {"team": "ai", "env": "prod"}})
        store.update("REGION#us-east-1", "CONFIG", {"tags": {"env": "lab"}})
        worker.clear_cache()
        fakes.request(need={E: 1})
        ec2 = self.aws.region("us-east-1")
        ec2.behaviour = ["ok"]
        self.tick()
        tags = {t["Key"]: t["Value"] for t in ec2.calls[0]["TagSpecifications"][0]["Tags"]}
        self.assertEqual((tags["team"], tags["env"], tags["app"]), ("ai", "lab", "gpu-hunter"))

    def test_priority_then_submit_time(self):
        fakes.request("old", need={E: 1}, priority=2, created="2026-12-28T00:00:00Z")
        fakes.request("vip", need={E: 1}, priority=1, created="2026-12-28T01:00:00Z")
        ec2 = self.aws.region("us-east-1")
        ec2.behaviour = ["ok", "InsufficientInstanceCapacity", "InsufficientInstanceCapacity", "InsufficientInstanceCapacity"]
        self.tick()
        tags = {t["Key"]: t["Value"] for t in ec2.calls[0]["TagSpecifications"][0]["Tags"]}
        self.assertEqual(tags["gpu-hunter:request"], "vip")

    def test_empty_type_is_probed_once_for_the_whole_queue(self):
        for i in range(5):
            fakes.request(f"r{i}", need={E: 2}, created=f"2026-12-28T0{i}:00:00Z")
        self.tick()
        self.assertEqual(len(self.aws.region("us-east-1").calls), 3)  # g7e 在 us-east-1 有 3 个可用区
        for i in range(5):
            self.invariant(f"r{i}")

    def test_fills_in_batches_after_the_first_success(self):
        fakes.request(need={E: 8})
        self.aws.region("us-east-1").default = "ok"
        self.tick()
        self.assertEqual([c["MaxCount"] for c in self.aws.region("us-east-1").calls], [1, 5, 2])
        self.aws.region("us-east-1").settle()
        self.tick()
        self.assertEqual((self.meta()["held"][E], self.meta()["status"]), (8, "satisfied"))

    def test_partial_batch_returns_the_rest(self):
        fakes.request(need={E: 6})
        self.aws.region("us-east-1").behaviour = ["ok", "ok:2"] + ["InsufficientInstanceCapacity"] * 3
        self.tick()
        self.invariant()
        self.assertEqual(self.meta()["remaining"][E], 3)

    def test_next_request_uses_leftover_capacity(self):
        fakes.request("a", need={E: 1}, created="2026-12-28T00:00:00Z")
        fakes.request("b", need={E: 1}, created="2026-12-28T01:00:00Z")
        self.aws.region("us-east-1").default = "ok"
        self.tick()
        self.assertEqual(len(self.aws.region("us-east-1").instances), 2)

    def test_timeout_after_create_is_reconciled_by_tag(self):
        fakes.request(need={E: 1})
        ec2 = self.aws.region("us-east-1")
        ec2.behaviour = ["timeout_created"]
        self.tick()
        self.assertEqual(len(ec2.calls), 1)  # 结果未知时不换可用区再开
        ec2.settle()
        self.tick()
        self.assertEqual(self.meta()["status"], "satisfied")
        self.invariant()

    def test_lost_claim_is_released_after_grace(self):
        fakes.request(need={E: 1})
        self.aws.region("us-east-1").behaviour = ["timeout"]
        self.tick()
        self.assertEqual((self.meta()["remaining"][E], len(self.aws.region("us-east-1").calls)), (1, 1))
        self.tick()  # 结果未知时本区域先不再请求
        self.assertEqual(len(self.aws.region("us-east-1").calls), 1)
        claim = store.region_claims("us-east-1")[0]
        store.update(claim["pk"], claim["sk"], {"created_at": store.now() - 400})
        self.aws.region("us-east-1").default = "Unsupported"
        self.tick()
        self.assertEqual(store.region_claims("us-east-1"), [])
        self.invariant()

    def test_instance_that_never_runs_returns_the_slot(self):
        fakes.request(need={E: 1})
        ec2 = self.aws.region("us-east-1")
        ec2.behaviour = ["ok"]
        self.tick()
        ec2.settle("terminated", "Server.InsufficientInstanceCapacity")
        self.tick()
        self.assertEqual((self.meta()["held"][E], store.nodes()), (0, []))
        self.invariant()

    def test_quota_error_slows_down_and_reports_once(self):
        fakes.request(need={E: 2})
        self.aws.region("us-east-1").default = "VcpuLimitExceeded"
        out = self.tick()
        self.assertEqual(out["waitSeconds"], worker.SLOW_WAIT)
        self.tick()
        events = [e for e in store.recent_events() if e["level"] == "error"]
        self.assertEqual(len(events), 1)
        self.assertEqual(store.live("us-east-1")["state"], "quota")
        self.invariant()

    def test_throttling_backs_off(self):
        fakes.request(need={E: 1, G: 1})
        self.aws.region("us-east-1").default = "RequestLimitExceeded"
        first = self.tick()
        second = self.tick()
        self.assertEqual(len(self.aws.region("us-east-1").calls), 2)  # 限流后本轮不再发别的请求
        self.assertGreater(second["waitSeconds"], first["waitSeconds"])
        self.invariant()

    def test_in_flight_machine_is_recorded_after_cancel(self):
        fakes.request(need={E: 1})
        self.aws.region("us-east-1").behaviour = ["ok"]
        self.tick()
        store.set_status("r1", "cancelled", ("running",))
        self.aws.region("us-east-1").settle()
        out = self.tick()
        self.assertEqual((self.meta()["status"], self.meta()["held"][E], len(store.nodes())), ("cancelled", 1, 1))
        self.assertTrue(self.tick()["done"] or out["done"])

    def test_loop_exits_when_lease_taken_or_no_demand(self):
        self.lease("us-east-1", "new")
        self.assertTrue(self.tick(event={"lease": "old", "count": 0})["done"])
        self.assertTrue(self.tick(event={"lease": "new", "count": 0})["done"])
        self.assertEqual(int(store.live("us-east-1")["lease_until"]), 0)

    def test_price_cap_disabled_region_and_region_list(self):
        fakes.request("cheap", need={E: 1}, max_price=store.num(30))
        fakes.request("west", need={E: 1}, regions=("us-west-2",))
        store.update("REGION#us-west-2", "CONFIG", {"enabled": False})
        self.aws.region("us-west-2").default = "ok"
        self.aws.region("us-east-1").default = "ok"
        self.assertTrue(self.tick("us-east-1")["done"])
        self.tick("us-west-2")
        self.assertEqual(sum(len(self.aws.region(r).calls) for r in ("us-east-1", "us-west-2")), 0)

    def test_requests_are_paced_at_the_configured_rate(self):
        sleeps = []
        clock = [0.0]

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
        pacer = worker.Pacer(60, burst=2, clock=lambda: clock[0], sleep=sleep)
        for _ in range(5):
            pacer.take()
        self.assertEqual([round(s, 2) for s in sleeps], [1.0, 1.0, 1.0])

    def run_loop(self, region="us-east-1", run_seconds=60, on_sleep=None):
        """用假时钟跑一次多轮执行，返回结果、假时钟走过的秒数和请求次数。"""
        clock = [0.0]

        def sleep(seconds):
            clock[0] += max(seconds, 0.05)
            if on_sleep:
                on_sleep(clock[0])
        if not store.live(region):
            self.lease(region, "t1")
        ec2 = self.aws.region(region)
        before = len(ec2.calls)
        event = {"lease": store.live(region)["lease_token"], "count": 0}
        out = worker.Tick(region, event, ec2, ec2, run_seconds=run_seconds, clock=lambda: clock[0], sleep=sleep).run()
        return out, clock[0], len(ec2.calls) - before

    def test_one_run_keeps_requesting_until_its_time_is_up(self):
        fakes.request(need={E: 1})
        store.update("SETTINGS", "GLOBAL", {"interval_seconds": 1})
        worker.clear_cache()
        out, elapsed, calls = self.run_loop(run_seconds=60)
        self.assertFalse(out["done"])
        self.assertLessEqual(elapsed, 62)
        self.assertTrue(55 <= calls <= 64, calls)  # 每分钟 60 次，加开头的 2 次突发

    def test_run_stops_early_once_the_need_is_met(self):
        fakes.request(need={E: 2})
        ec2 = self.aws.region("us-east-1")
        ec2.default = "ok"
        out, elapsed, _ = self.run_loop(run_seconds=600, on_sleep=lambda now: ec2.settle())
        self.assertTrue(out["done"])
        self.assertLess(elapsed, 30)
        self.assertEqual((self.meta()["status"], self.meta()["held"][E]), ("satisfied", 2))

    def test_never_runs_past_the_function_limit(self):
        fakes.request(need={E: 1, G: 1})
        store.update("SETTINGS", "GLOBAL", {"launch_calls_per_minute": 6, "interval_seconds": 1})
        worker.clear_cache()
        clock = [0.0]
        self.lease("us-east-1", "t1")
        store.lease_acquire("us-east-1", "t1", store.now() + 120, store.live("us-east-1").get("lease_token"))
        ec2 = self.aws.region("us-east-1")
        worker.Tick("us-east-1", {"lease": "t1", "count": 0}, ec2, ec2, run_seconds=600, limit=30,
                    clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)).run()
        self.assertLessEqual(clock[0], 41)  # 时限 30 秒，最多再等完一次发送间隔
        self.assertEqual(store.region_claims("us-east-1"), [])
        self.invariant()

    def test_long_waits_leave_the_function(self):
        fakes.request(need={E: 1})
        self.aws.region("us-east-1").default = "VcpuLimitExceeded"
        out, elapsed, calls = self.run_loop(run_seconds=600)
        self.assertEqual((out["done"], out["waitSeconds"], calls), (False, worker.SLOW_WAIT, 1))
        self.assertLess(elapsed, 1)

    def test_a_run_stops_when_another_loop_takes_over(self):
        fakes.request(need={E: 1})
        store.update("SETTINGS", "GLOBAL", {"interval_seconds": 1})
        worker.clear_cache()
        takeover = lambda now: now > 10 and store.lease_acquire("us-east-1", "new", store.now() + 120, "t1")
        out, elapsed, _ = self.run_loop(run_seconds=600, on_sleep=takeover)
        self.assertTrue(out["done"])
        self.assertLess(elapsed, 20)

    def test_default_interval_is_not_slowed_by_a_task_with_a_longer_one(self):
        fakes.request("fast", need={E: 1})
        fakes.request("slow", need={E: 1}, priority=3, interval_seconds=600)
        out = self.tick()
        self.assertLessEqual(out["waitSeconds"], 36)  # 默认 30 秒 ±20%

    def test_region_requests_even_when_another_region_is_mid_request(self):
        fakes.request(need={E: 1})
        east, west = self.aws.region("us-east-1"), self.aws.region("us-west-2")
        east.default = west.default = "ok"
        real = east.run_instances

        def meanwhile(**kwargs):
            east.run_instances = real
            self.tick("us-west-2")
            return real(**kwargs)
        east.run_instances = meanwhile
        self.tick("us-east-1")
        self.assertEqual(len(east.instances) + len(west.instances), 2)  # 超出的一台由超额处理
        self.assertEqual((self.meta()["remaining"][E], self.meta()["pending"][E]), (-1, 2))
        self.invariant()


class ControllerTest(Base):
    def test_dispatch_starts_one_loop_per_region_with_demand(self):
        fakes.request(need={E: 1}, regions=("us-west-2",))
        self.assertEqual(controller.dispatch(), ["us-west-2"])
        self.assertEqual(controller.dispatch(), [])
        self.assertEqual(len(self.aws.started), 1)

    def test_kick_wakes_a_sleeping_loop(self):
        fakes.request(need={E: 1}, regions=("us-east-1",))
        controller.dispatch()
        store.lease_save("us-east-1", self.aws.started[0][2]["lease"], {"next_tick_at": store.now() + 300})
        self.assertEqual(controller.dispatch(), [])
        self.assertEqual(controller.dispatch(force=True), ["us-east-1"])

    def test_dead_loop_is_restarted_and_start_errors_are_visible(self):
        fakes.request(need={E: 1}, regions=("us-east-1",))
        controller.dispatch()
        store.update("LIVE#us-east-1", "STATUS", {"lease_until": store.now() - 1})
        self.assertEqual(controller.dispatch(), ["us-east-1"])
        store.update("LIVE#us-east-1", "STATUS", {"lease_until": 0})
        self.aws.failing = {"us-east-1"}
        self.assertEqual(controller.dispatch(), [])
        controller.dispatch()
        self.assertEqual(store.live("us-east-1")["state"], "start_error")
        self.assertEqual(sum(1 for e in store.recent_events() if "启动区域循环失败" in e["message"]), 1)

    def test_region_with_outstanding_claim_gets_a_loop(self):
        fakes.request(need={E: 1}, regions=("us-east-1",))
        store.claim("r1", "us-east-1", E, 1, "tok")
        self.assertEqual(controller.dispatch(), ["us-east-1"])

    def test_expired_request_stops(self):
        fakes.request(need={E: 1}, expires_at=store.now() - 5)
        controller.watchdog()
        self.assertEqual(store.get_request("r1")["status"], "expired")
        self.assertEqual(self.aws.started, [])

    def test_reconcile_detects_outside_termination_and_adopts_orphans(self):
        fakes.request(need={E: 1})
        ec2 = self.aws.region("us-east-1")
        ec2.behaviour = ["ok"]
        self.tick()
        ec2.settle()
        self.tick()
        node = store.nodes()[0]["instance_id"]
        orphan = ec2._create({"SubnetId": "subnet-us-east-1-1", "TagSpecifications": [{"Tags": [
            {"Key": "app", "Value": "gpu-hunter"}, {"Key": "gpu-hunter:owner", "Value": "bob"}]}]})
        ec2.settle()
        ec2.instances[orphan]["LaunchTime"] = ec2.instances[orphan]["LaunchTime"].replace(year=2025)
        ec2.terminate_instances([node])
        changed = controller.fleet.reconcile()
        self.assertEqual(sorted(changed), sorted([node, orphan]))
        self.assertEqual(store.get_node(node)["state"], "terminated")
        self.assertEqual(store.get_node(orphan)["owner"], "bob")
        self.assertTrue(any("平台之外" in e["message"] for e in store.recent_events()))

    def test_quota_snapshot(self):
        controller.fleet.refresh_quotas()
        self.assertEqual(int(store.region("us-east-1")["quotas"]["L-DB2E81BA"]), 768)


class OverflowTest(Base):
    """两个区域同时开出、超出需求的处理。"""

    def setUp(self):
        super().setUp()
        store.set_weight("us-east-1", E, 0.9)
        store.set_weight("us-west-2", E, 0.3)
        worker.clear_cache()
        fakes.request(need={E: 1})

    def both_regions(self):
        """两个区域都开出一台并提交。先提交的是权重低的 us-west-2。"""
        east, west = self.aws.region("us-east-1"), self.aws.region("us-west-2")
        east.default = west.default = "ok"
        real = west.run_instances

        def meanwhile(**kwargs):
            west.run_instances = real
            self.tick("us-east-1")
            return real(**kwargs)
        west.run_instances = meanwhile
        self.tick("us-west-2")
        for ec2 in (east, west):
            ec2.settle()
        self.tick("us-west-2")
        self.tick("us-east-1")
        return {n["region"]: n for n in store.nodes()}

    def test_lower_weight_region_is_the_surplus_one(self):
        nodes = self.both_regions()
        marked = overflow.evaluate("r1")
        self.assertEqual([n["region"] for n in marked], ["us-west-2"])
        extra = store.get_node(nodes["us-west-2"]["instance_id"])["overflow"]
        self.assertEqual(extra["state"], "pending")
        self.assertIn("us-east-1（权重 0.90）", extra["reason"])
        self.assertIn("权重低的区域先释放", extra["reason"])
        self.assertNotIn("overflow", store.get_node(nodes["us-east-1"]["instance_id"]))
        self.assertEqual(overflow.evaluate("r1"), [])  # 重复划分不变
        self.assertEqual((self.meta()["held"][E], self.meta()["remaining"][E], self.meta()["status"]), (2, -1, "satisfied"))

    def test_unconfirmed_surplus_is_terminated_after_the_window(self):
        nodes = self.both_regions()
        iid = nodes["us-west-2"]["instance_id"]
        overflow.evaluate("r1")
        self.assertEqual(overflow.release_due(), [])  # 还没到时间
        released = overflow.release_due(store.now() + 301)
        self.assertEqual([n["instance_id"] for n in released], [iid])
        self.assertEqual(self.aws.region("us-west-2").instances[iid]["State"]["Name"], "terminated")
        node = store.get_node(iid)
        self.assertEqual((node["state"], node["released_by"], node["overflow"]["state"]),
                         ("shutting-down", overflow.AUTO, "released"))
        self.assertEqual((self.meta()["held"][E], self.meta()["remaining"][E]), (1, 0))
        self.assertEqual(self.aws.region("us-east-1").instances[nodes["us-east-1"]["instance_id"]]["State"]["Name"],
                         "running")

    def test_confirmed_surplus_is_kept(self):
        nodes = self.both_regions()
        iid = nodes["us-west-2"]["instance_id"]
        overflow.evaluate("r1")
        self.assertTrue(overflow.confirm(iid, "alice"))
        self.assertEqual(overflow.release_due(store.now() + 3600), [])
        self.assertEqual(store.get_node(iid)["overflow"]["state"], "kept")
        self.assertEqual(overflow.evaluate("r1"), [])  # 确认保留多出的一台，不会把另一台挤成超额
        self.assertNotIn("overflow", store.get_node(nodes["us-east-1"]["instance_id"]))
        self.assertFalse(overflow.confirm(iid, "alice"))

    def test_asking_for_more_turns_surplus_into_wanted(self):
        nodes = self.both_regions()
        overflow.evaluate("r1")
        self.assertIsNotNone(store.set_need("r1", E, 2, 1))
        overflow.evaluate("r1")
        self.assertNotIn("overflow", store.get_node(nodes["us-west-2"]["instance_id"]))

    def test_instances_older_than_the_window_are_never_reclaimed(self):
        nodes = self.both_regions()
        old = nodes["us-west-2"]["instance_id"]
        store.update_node(old, {"registered_at": store.now() - 3600})
        marked = overflow.evaluate("r1")
        self.assertEqual([n["region"] for n in marked], ["us-east-1"])  # 权重高也只能是新开的那台超额
        self.assertNotIn("overflow", store.get_node(old))

    def test_later_higher_weight_instance_demotes_an_announced_one_once(self):
        nodes = self.both_regions()
        low = nodes["us-west-2"]
        with mock.patch.object(controller, "notify"):
            first = controller.acquired_message([low])  # 通知时两台都在，权重低的那台已是超额
            self.assertEqual(first[0], "overflow")
        topic, subject, body = controller.acquired_message([nodes["us-east-1"]])
        self.assertEqual(topic, "acquired")
        self.assertNotIn("先前开通", body)

    def test_watchdog_releases_and_tells_people(self):
        self.both_regions()
        with mock.patch.object(controller, "notify") as notify:
            controller.acquired_message(store.nodes())
            controller.sweep_overflow(store.now() + 301)
        self.assertEqual([c.args[0] for c in notify.call_args_list], ["overflow"])
        self.assertIn("已自动释放", notify.call_args_list[0].args[2])


class NotifyTest(Base):
    def setUp(self):
        super().setUp()
        import boto3
        sns = boto3.client("sns", region_name="us-east-1")
        sqs = boto3.client("sqs", region_name="us-east-1")
        self.topic = sns.create_topic(Name="gpu-alerts")["TopicArn"]
        self.queue = sqs.create_queue(QueueName="inbox")["QueueUrl"]
        arn = sqs.get_queue_attributes(QueueUrl=self.queue, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        sns.subscribe(TopicArn=self.topic, Protocol="sqs", Endpoint=arn)
        self.sqs = sqs
        store.update("SETTINGS", "GLOBAL", {"notify": {"topic_arn": self.topic}})

    def inbox(self):
        out = []
        while True:
            found = self.sqs.receive_message(QueueUrl=self.queue, MaxNumberOfMessages=10).get("Messages", [])
            if not found:
                return out
            for message in found:
                out.append(json.loads(message["Body"]))
                self.sqs.delete_message(QueueUrl=self.queue, ReceiptHandle=message["ReceiptHandle"])

    @staticmethod
    def record(name, new, old=None):
        from boto3.dynamodb.types import TypeSerializer
        s = TypeSerializer()
        change = {"NewImage": {k: s.serialize(v) for k, v in new.items()}}
        if old:
            change["OldImage"] = {k: s.serialize(v) for k, v in old.items()}
        return {"eventName": name, "dynamodb": change}

    def test_surplus_nodes_are_announced_with_the_deadline(self):
        fakes.request("r1", need={E: 1})
        for iid, region, weight in (("i-0aaa1111bbbb22223", "us-east-1", 0.9), ("i-0bbb1111bbbb22223", "us-west-2", 0.3)):
            store.put(store.node_item({"instance_id": iid, "instance_type": E, "region": region, "az": region + "a",
                                       "private_ip": "10.200.0.5", "ssh_user": "ubuntu", "request_id": "r1", "owner": "alice",
                                       "state": "running", "launched_at": store.iso(), "registered_at": store.now(),
                                       "region_weight": store.num(weight)}))
        store.update("SETTINGS", "GLOBAL", {"notify": {"topic_arn": self.topic, "events": ["digest"]}})
        controller.handler({"Records": [self.record("INSERT", dict(n, pk=f"NODE#{n['instance_id']}", sk="NODE"))
                                        for n in store.nodes()]})
        messages = self.inbox()
        self.assertEqual(len(messages), 1)
        self.assertIn("extra instance(s): confirm within 5 min", messages[0]["Subject"])
        text = messages[0]["Message"]
        self.assertIn("超额·待确认", text)
        self.assertIn("5 分钟内", text)
        self.assertLess(text.index("us-east-1"), text.index("超额·待确认"))

    def test_new_nodes_are_grouped_into_one_message(self):
        node = {"pk": "NODE#i-1", "sk": "NODE", "instance_id": "i-0abc", "instance_type": E, "region": "us-east-1",
                "az": "us-east-1a", "private_ip": "10.200.0.5", "ssh_user": "ubuntu", "key_name": "gpu-hunter", "owner": "alice"}
        controller.handler({"Records": [self.record("INSERT", node), self.record("INSERT", dict(node, instance_id="i-0def"))]})
        messages = self.inbox()
        self.assertEqual(len(messages), 1)
        self.assertIn("ssh -J ec2-user@10.0.0.10 ubuntu@10.200.0.5", messages[0]["Message"])
        self.assertIn("2 台", messages[0]["Message"])

    def test_satisfied_and_test_message(self):
        meta = {"pk": "REQ#r9", "sk": "META", "request_id": "r9", "status": "satisfied", "held": {E: 1}, "owner": "alice"}
        controller.handler({"Records": [self.record("MODIFY", meta, dict(meta, status="running"))]})
        controller.handler({"Records": [self.record("INSERT", {"pk": "KICK", "sk": "1", "action": "test_notify",
                                                              "topic_arn": self.topic, "actor": "alice"})]})
        self.assertEqual(len(self.inbox()), 2)
        self.assertTrue(store.settings()["last_test"]["ok"])

    def test_deleted_topic_is_reported_and_does_not_block(self):
        store.update("SETTINGS", "GLOBAL", {"notify": {"topic_arn": self.topic.replace("gpu-alerts", "gone")}})
        meta = {"pk": "REQ#r9", "sk": "META", "request_id": "r9", "status": "satisfied", "held": {E: 1}}
        controller.handler({"Records": [self.record("MODIFY", meta, dict(meta, status="running"))]})
        self.assertEqual(store.settings()["notify_error"]["code"], "NotFound")

    def test_event_types_can_be_switched_off(self):
        store.update("SETTINGS", "GLOBAL", {"notify": {"topic_arn": self.topic, "events": ["digest"]}})
        meta = {"pk": "REQ#r9", "sk": "META", "request_id": "r9", "status": "satisfied", "held": {E: 1}}
        controller.handler({"Records": [self.record("MODIFY", meta, dict(meta, status="running"))]})
        self.assertEqual(self.inbox(), [])

    def test_daily_digest_and_longrun_reminder_once(self):
        store.update("SETTINGS", "GLOBAL", {"notify": {"topic_arn": self.topic, "digest_hour": 3, "longrun_hours": 1}})
        store.put(store.node_item({"instance_id": "i-0abc", "instance_type": E, "region": "us-east-1", "state": "running",
                                   "launched_at": "2026-01-01T00:00:00Z", "price_hour": store.num(33.14), "owner": "alice"}))
        at = 1798340400  # 2026-12-27 03:00 UTC
        self.assertTrue(controller.digest(at))
        self.assertFalse(controller.digest(at + 60))
        self.assertEqual(controller.longrun(at), ["i-0abc"])
        self.assertEqual(controller.longrun(at), [])
        self.assertEqual(len(self.inbox()), 2)


if __name__ == "__main__":
    unittest.main()
