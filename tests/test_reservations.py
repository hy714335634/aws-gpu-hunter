"""按节点的容量预留状态机。"""
import unittest

import fakes
from fakes import E
from moto import mock_aws

import reservations
import store

controller = fakes.load_lambda("controller")
REGION = "us-east-1"


def quiet(_):
    pass


class Base(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        self.aws = fakes.FakeAWS()
        fakes.install(self.aws)
        fakes.seed()
        self.ec2 = self.aws.region(REGION)

    def tearDown(self):
        fakes.uninstall()
        self.mock.stop()

    def node(self, preference="none", state="running"):
        self.ec2.preference = preference
        iid = self.ec2._create({"InstanceType": E, "SubnetId": f"subnet-{REGION}-1",
                                "TagSpecifications": [{"Tags": [{"Key": "app", "Value": "gpu-hunter"}]}]})
        self.ec2.instances[iid]["State"] = {"Name": state}
        item = store.node_item({"instance_id": iid, "instance_type": E, "region": REGION, "state": state,
                                "az": self.ec2.instances[iid]["Placement"]["AvailabilityZone"],
                                "launched_at": store.iso(), "price_hour": store.num(33.14)})
        store.put(item)
        return item

    def run_once(self, now=None):
        return reservations.process(now=now, sleep=quiet)

    def resv(self, node):
        return store.reservation(node["instance_id"])

    def instance(self, node):
        return self.ec2.instances[node["instance_id"]]


class ConvertTest(Base):
    def test_reservation_carries_deploy_tags(self):
        store.update("SETTINGS", "GLOBAL", {"extra_tags": {"cost-center": "1234"}})
        node = self.node()
        reservations.request(node, 0, "alice")
        self.run_once()
        tags = {t["Key"]: t["Value"] for t in self.ec2.cr_calls[0]["TagSpecifications"][0]["Tags"]}
        self.assertEqual((tags["cost-center"], tags["app"]), ("1234", "gpu-hunter"))

    def test_targeted_reservation_binds_exactly_this_instance(self):
        other, node = self.node(), self.node()
        self.assertIsNotNone(reservations.request(node, 0, "alice"))
        events = self.run_once()
        self.assertEqual([k for k, _ in events], ["active"])
        item = self.resv(node)
        self.assertEqual((item["state"], item["step"], item["match"], item["in_use"]), ("active", 3, "targeted", True))
        self.assertEqual(self.instance(node)["CapacityReservationId"], item["reservation_id"])
        self.assertNotIn("CapacityReservationId", self.instance(other))
        params = self.ec2.cr_calls[0]
        self.assertEqual((params["InstanceMatchCriteria"], params["EndDateType"], params["InstanceCount"]),
                         ("targeted", "unlimited", 1))
        self.assertEqual(params["InstancePlatform"], "Linux/UNIX")
        tags = {t["Key"]: t["Value"] for t in params["TagSpecifications"][0]["Tags"]}
        self.assertEqual((tags["app"], tags["gpu-hunter:instance"]), ("gpu-hunter", node["instance_id"]))

    def test_instance_with_open_preference_gets_an_open_reservation(self):
        node = self.node(preference="open")
        reservations.request(node, 7, "alice")
        self.run_once()
        item = self.resv(node)
        self.assertEqual((item["state"], item["match"]), ("active", "open"))
        self.assertEqual(self.ec2.cr_calls[0]["EndDateType"], "limited")
        self.assertTrue(item["end_at"].endswith("Z"))

    def test_second_open_preference_node_still_gets_its_own_reservation(self):
        first, second = self.node(preference="open"), self.node(preference="open")
        reservations.request(first, 0, "alice")
        self.run_once()
        covered = [n for n in (first, second) if self.instance(n).get("CapacityReservationId")]
        self.assertEqual(len(covered), 1)
        reservations.request(second if covered[0] is first else first, 0, "alice")
        self.run_once()
        self.assertEqual(len([n for n in (first, second) if self.instance(n).get("CapacityReservationId")]), 2)

    def test_waits_for_capacity_and_retries_with_backoff(self):
        node = self.node()
        self.ec2.cr_behaviour = ["InsufficientInstanceCapacity", "InsufficientInstanceCapacity"]
        reservations.request(node, 0, "alice")
        now = store.now()
        self.assertEqual(self.run_once(now), [])
        item = self.resv(node)
        self.assertEqual((item["state"], int(item["attempts"]), int(item["next_at"]) - now), ("waiting_capacity", 1, 60))
        self.run_once(now + 30)                           # 还没到重试时间
        self.assertEqual(len(self.ec2.cr_calls), 1)
        self.run_once(now + 61)
        self.assertEqual(int(self.resv(node)["next_at"]) - (now + 61), 120)
        self.assertEqual([k for k, _ in self.run_once(now + 182)], ["active"])
        self.assertEqual(len({c["ClientToken"] for c in self.ec2.cr_calls}), 3)

    def test_unknown_result_reuses_the_token_and_adopts_the_reservation(self):
        node = self.node()
        self.ec2.cr_behaviour = ["timeout_created"]
        reservations.request(node, 0, "alice")
        self.assertEqual(self.run_once(), [])
        self.assertEqual(self.resv(node)["state"], "creating")
        self.run_once()
        self.assertEqual(self.resv(node)["state"], "active")
        self.assertEqual(len(self.ec2.reservations), 1)

    def test_quota_error_fails_with_advice(self):
        node = self.node()
        self.ec2.cr_behaviour = ["InstanceLimitExceeded"]
        reservations.request(node, 0, "alice")
        self.assertEqual([k for k, _ in self.run_once()], ["failed"])
        item = self.resv(node)
        self.assertEqual((item["state"], item["step"], item["error_code"]), ("failed", 1, "InstanceLimitExceeded"))
        self.assertIn("配额", item["message"])
        self.assertIsNotNone(reservations.request(node, 0, "alice"))   # 失败后可以重试

    def test_bind_failure_cancels_the_reservation(self):
        node = self.node()
        reservations.request(node, 0, "alice")
        def refuse(**kwargs):
            raise fakes.error("UnauthorizedOperation", "ModifyInstanceCapacityReservationAttributes")
        self.ec2.modify_instance_capacity_reservation_attributes = refuse
        self.assertEqual([k for k, _ in self.run_once()], ["failed"])
        self.assertEqual([c["State"] for c in self.ec2.reservations.values()], ["cancelled"])
        self.assertIn("已取消", self.resv(node)["message"])

    def test_region_without_running_modify_fails_fast_and_cancels(self):
        node = self.node()
        reservations.request(node, 0, "alice")
        def refuse(**kwargs):   # eu-north-1 的实际返回
            raise fakes.error("IncorrectInstanceState", "ModifyInstanceCapacityReservationAttributes",
                              "The instance is not in an allowed state: stopped")
        self.ec2.modify_instance_capacity_reservation_attributes = refuse
        self.assertEqual(self.run_once(), [])
        self.assertEqual([k for k, _ in self.run_once()], ["failed"])
        item = self.resv(node)
        self.assertEqual((item["state"], item["step"], item["error_code"]), ("failed", 2, "ModifyNotSupported"))
        self.assertIn("open", item["message"])
        self.assertEqual([c["State"] for c in self.ec2.reservations.values()], ["cancelled"])

    def test_stopped_instance_is_refused(self):
        node = self.node(state="stopped")
        reservations.request(node, 0, "alice")
        self.assertEqual([k for k, _ in self.run_once()], ["failed"])
        self.assertEqual(self.ec2.cr_calls, [])

    def test_only_one_live_reservation_per_node(self):
        node = self.node()
        reservations.request(node, 0, "alice")
        self.assertIsNone(reservations.request(node, 0, "bob"))
        self.run_once()
        self.assertIsNone(reservations.request(node, 0, "bob"))

    def test_locked_item_is_left_to_the_other_runner(self):
        node = self.node()
        reservations.request(node, 0, "alice")
        store.update_reservation(node["instance_id"], {"lock_until": store.now() + 60})
        self.assertEqual(self.run_once(), [])
        self.assertEqual(self.resv(node)["state"], "queued")


class CancelAndMonitorTest(Base):
    def active(self):
        node = self.node()
        reservations.request(node, 0, "alice")
        self.run_once()
        return node

    def test_cancel_releases_the_reservation(self):
        node = self.active()
        reservations.cancel(node["instance_id"], "alice")
        self.run_once()
        self.assertEqual(self.resv(node)["state"], "cancelled")
        self.assertEqual([c["State"] for c in self.ec2.reservations.values()], ["cancelled"])
        self.assertIsNotNone(reservations.request(node, 0, "alice"))

    def test_cancel_while_waiting_for_capacity(self):
        node = self.node()
        self.ec2.cr_behaviour = ["InsufficientInstanceCapacity"]
        reservations.request(node, 0, "alice")
        self.run_once()
        reservations.cancel(node["instance_id"], "alice")
        self.run_once()
        self.assertEqual(self.resv(node)["state"], "cancelled")
        self.assertEqual(self.ec2.reservations, {})

    def test_terminated_instance_leaves_an_unused_reservation_reported_once(self):
        node = self.active()
        self.ec2.terminate_instances([node["instance_id"]])
        idle = reservations.monitor()
        self.assertEqual([i["instance_id"] for i in idle], [node["instance_id"]])
        self.assertFalse(self.resv(node)["in_use"])
        self.assertEqual(reservations.monitor(), [])      # 只提醒一次
        reservations.cancel(node["instance_id"], "alice")
        self.run_once()
        self.assertEqual(self.resv(node)["state"], "cancelled")

    def test_expired_reservation_is_closed(self):
        node = self.active()
        for item in self.ec2.reservations.values():
            item["State"] = "expired"
        reservations.monitor()
        item = self.resv(node)
        self.assertEqual(item["state"], "ended")
        self.assertIn("到期", item["log"][-1]["text"])


class ControllerTest(Base):
    def stream(self, ids):
        record = {"eventName": "INSERT", "dynamodb": {"NewImage": {
            "pk": {"S": "KICK"}, "sk": {"S": "1"}, "action": {"S": "reserve"}, "ids": {"L": [{"S": i} for i in ids]}}}}
        return controller.on_stream([record])

    def test_kick_runs_the_conversion_and_notifies(self):
        sent = []
        controller_publish, controller.publish = controller.publish, lambda arn, subject, text: sent.append((subject, text))
        store.update("SETTINGS", "GLOBAL", {"notify": {"topic_arn": "arn:aws:sns:us-east-1:1:t"}})
        try:
            node = self.node()
            reservations.request(node, 0, "alice")
            out = self.stream([node["instance_id"]])
        finally:
            controller.publish = controller_publish
        self.assertFalse(out["kicked"])                   # 不需要调度区域循环
        self.assertEqual(self.resv(node)["state"], "active")
        self.assertIn("capacity reservation active", sent[0][0])
        self.assertIn("$33.14", sent[0][1])

    def test_watchdog_retries_waiting_items(self):
        node = self.node()
        self.ec2.cr_behaviour = ["InsufficientInstanceCapacity"]
        reservations.request(node, 0, "alice")
        controller.watchdog(store.now())
        self.assertEqual(self.resv(node)["state"], "waiting_capacity")
        result = controller.watchdog(store.now() + 120)
        self.assertEqual(result["reservations"], [("active", node["instance_id"])])


if __name__ == "__main__":
    unittest.main()
