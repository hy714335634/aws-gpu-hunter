#!/usr/bin/env python3
"""本地演示：真实的控制台、区域轮询和控制器代码，加上内存里的 DynamoDB/SNS、假 EC2/配额/定价。

    pip install -r tests/requirements.txt
    python3 tests/local_sim.py            # 打开打印出的地址（密钥 demo）
    python3 tests/local_sim.py --empty    # 不预置任务和历史

不访问任何 AWS 账号。容量不足、限流、配额不足都是随机或写死的模拟结果。
等待时间按 --speed 压缩（默认 0.15，即 30 秒的间隔实际走 4.5 秒）。
"""
import argparse
import datetime
import heapq
import itertools
import logging
import os
import random
import threading
import time

import fakes
from fakes import E, G, OFFERS
from moto import mock_aws

import api
import awsx
import idle
import overflow
import reservations
import server
import store

REGIONS = ("us-east-1", "us-east-2", "us-west-2", "ap-northeast-1", "ap-northeast-2", "eu-north-1", "eu-south-2",
           "ca-central-1", "sa-east-1")


class Sim:
    def __init__(self, speed):
        self.speed = speed
        self.lock = threading.RLock()  # moto 的内存后端不是线程安全的
        self.queue, self.order, self.seen_kicks = [], itertools.count(), set()
        self.aws = fakes.FakeAWS(chooser_for=self.chooser)
        self.aws.on_start = lambda region, payload: self.schedule(0.3 + random.random(), region, payload)
        self.worker = fakes.load_lambda("worker")
        self.controller = fakes.load_lambda("controller")

    def chooser(self, region):
        def choose(params):
            itype = params.get("InstanceType", E)
            score = OFFERS.get(itype, {}).get(region, (0, 0, 1))[2]
            if region == "eu-south-2":
                return "VcpuLimitExceeded"
            if random.random() < 0.005:
                return "RequestLimitExceeded"
            if random.random() < 0.002 + 0.0006 * score * score / 10:
                return "ok:%d" % random.choice((1, 1, 2, 3))
            return "InsufficientInstanceCapacity"
        return choose

    def settle(self):
        for ec2 in self.aws.ec2.values():
            for inst in ec2.instances.values():
                if inst["State"]["Name"] == "pending" and time.time() - inst["LaunchTime"].timestamp() > 1.5:
                    inst["State"] = {"Name": "running"}

    def seed(self, empty):
        fakes.seed(regions=REGIONS, types=(E, G), digest_hour=None, interval_seconds=10)
        store.update("REGION#eu-south-2", "CONFIG", {"quotas": {"L-DB2E81BA": 0}})
        import boto3
        sns = boto3.client("sns", region_name="us-east-1")
        topic = sns.create_topic(Name="gpu-alerts")["TopicArn"]
        sns.subscribe(TopicArn=topic, Protocol="email", Endpoint="ops@example.com")
        sns.create_topic(Name="team-notify")
        store.update("SETTINGS", "GLOBAL", {"notify": {"topic_arn": topic, "longrun_hours": 24}})
        if empty:
            return
        for hour in range(23, 0, -1):
            ts = time.time() - hour * 3600
            for region in ("us-east-1", "us-west-2", "ap-northeast-1"):
                base = random.randint(20, 90)
                store.add_stats(region, {(E, "attempts"): base, (E, "no_capacity"): base,
                                         (G, "launched"): 1 if random.random() < 0.08 else 0}, ts)
        self.demo_nodes()
        fakes.request("r1229010203-demo01", need={E: 4, G: 2}, priority=2, created=store.iso_ms(), title="LLM eval cluster", owner="alice")
        fakes.request("r1229010415-demo02", need={E: 2}, priority=3, created=store.iso_ms(), title="Batch inference", owner="bob")
        self.demo_surplus()
        self.controller.dispatch(force=True)

    def demo_surplus(self):
        """只差 1 台的任务，两个区域几乎同时开出：权重低的那台待确认，到时自动释放。"""
        rid = "r1229010530-demo03"
        fakes.request(rid, need={E: 1}, created=store.iso_ms(), title="Urgent debugging", owner="carol")
        for region in ("us-west-2", "eu-north-1"):
            ec2 = self.aws.region(region)
            iid = ec2._create({"InstanceType": E, "SubnetId": f"subnet-{region}-1",
                               "TagSpecifications": [{"Tags": [{"Key": "app", "Value": "gpu-hunter"}]}]})
            ec2.instances[iid]["State"] = {"Name": "running"}
            ec2.console[iid] = self.probe_lines(store.now(), "busy", 7)
            store.put(store.node_item({
                "instance_id": iid, "instance_type": E, "region": region,
                "az": ec2.instances[iid]["Placement"]["AvailabilityZone"], "private_ip": ec2.instances[iid]["PrivateIpAddress"],
                "public_ip": "", "subnet_id": f"subnet-{region}-1", "vpc_id": "", "key_name": "gpu-hunter",
                "image_id": "ami-0fake0fake0fake00", "ssh_user": "ubuntu", "request_id": rid, "owner": "carol",
                "assignee": "", "note": "", "state": "running", "launched_at": store.iso(), "registered_at": store.now(),
                "region_weight": store.region(region)["weights"][E], "price_hour": store.num(OFFERS[E][region][1]), "tags": {}}))
        store.update(store.req_pk(rid), "META", {"held": {E: 2}, "remaining": {E: -1}, "status": "satisfied",
                                                  "gsi1pk": "REQ"})
        overflow.evaluate(rid)

    def demo_nodes(self):
        """几台早先已开通的实例：探针和容量预留的各种状态。"""
        now = store.now()
        # (区域, 机型, 启动多少小时, 探针表现, 使用人)
        demo = [("us-east-1", E, 5.2, "busy", "bob"), ("us-west-2", E, 7.5, "idle", "carol"),
                ("us-east-2", G, 1.3, "quiet", ""), ("ap-northeast-1", G, 3.0, "silent", "dave"),
                ("ap-northeast-2", E, 2.4, "busy", ""), ("ca-central-1", E, 9.0, "idle", "")]
        ids = []
        for index, (region, itype, hours, mode, person) in enumerate(demo):
            ec2 = self.aws.region(region)
            iid = ec2._create({"InstanceType": itype, "SubnetId": f"subnet-{region}-1",
                               "TagSpecifications": [{"Tags": [{"Key": "app", "Value": "gpu-hunter"}]}]})
            launched = now - int(hours * 3600)
            ec2.instances[iid]["State"] = {"Name": "running"}
            ec2.instances[iid]["LaunchTime"] = datetime.datetime.fromtimestamp(launched, datetime.timezone.utc)
            ec2.console[iid] = self.probe_lines(launched, mode, index)
            price = OFFERS[itype][region][1]
            store.put(store.node_item({
                "instance_id": iid, "instance_type": itype, "region": region,
                "az": ec2.instances[iid]["Placement"]["AvailabilityZone"], "private_ip": ec2.instances[iid]["PrivateIpAddress"],
                "public_ip": "", "subnet_id": f"subnet-{region}-1", "vpc_id": "", "key_name": "gpu-hunter",
                "image_id": "ami-0fake0fake0fake00", "ssh_user": "ubuntu", "request_id": "", "owner": "alice",
                "assignee": person, "note": "", "state": "running", "launched_at": store.iso(launched),
                "price_hour": store.num(price), "tags": {}}))
            ids.append((iid, region))
        idle.check(store.nodes(), alert=True)
        nodes = {n["instance_id"]: n for n in store.nodes()}
        reservations.request(nodes[ids[0][0]], 0, "alice")                 # 生效
        reservations.process(sleep=lambda s: None)
        self.aws.region("ap-northeast-2").cr_behaviour = ["InsufficientInstanceCapacity"] * 3
        reservations.request(nodes[ids[4][0]], 7, "alice")                 # 等容量，几分钟后生效
        self.aws.region("ca-central-1").cr_behaviour = ["InstanceLimitExceeded"]
        reservations.request(nodes[ids[5][0]], 1, "bob")               # 配额不够
        reservations.process(sleep=lambda s: None)

    @staticmethod
    def probe_lines(launched, mode, seed):
        def render():
            if mode == "silent":
                return "[    0.000000] Linux version 6.14\n"
            now, rng = int(time.time()), random.Random(seed)
            lines = []
            for stamp in range(max(launched + 120, now - 4 * 3600) // 60 * 60, now + 1, 60):
                age = now - stamp
                working = mode == "busy" or (mode == "idle" and age > 2 * 3600 + 600) or (mode == "quiet" and age > 700)
                util = [rng.randint(62, 98) if working else 0 for _ in range(8)]
                mem = [rng.randint(70, 92) if working else (1 if mode != "quiet" else 64) for _ in range(8)]
                lines.append(f"GPUH1 t={stamp} u={','.join(map(str, util))} m={','.join(map(str, mem))} "
                             f"p={8 if working or mode == 'quiet' else 0} end")
            return "\n".join(lines)
        return render

    def schedule(self, delay, region, event):
        heapq.heappush(self.queue, (time.time() + delay, next(self.order), region, event))

    def tick(self, region, event):
        self.worker.clear_cache()
        ec2 = self.aws.region(region)
        pacer = self.worker.Pacer(120, sleep=lambda s: None)
        out = self.worker.Tick(region, event, ec2, ec2, pacer=pacer, run_seconds=0).run()
        if not out["done"]:
            wait = out["waitSeconds"] * self.speed
            self.schedule(max(0.4, wait), region, {"lease": out["lease"], "count": out["count"]})

    def commands(self):
        for item in store.query("KICK"):
            if item["sk"] in self.seen_kicks:
                continue
            self.seen_kicks.add(item["sk"])
            if item["action"] == "test_notify":
                self.controller.test_notify(item)
            elif item["action"] == "reserve":
                reservations.process(ids=set(item["ids"]), sleep=lambda s: None)
            else:
                self.controller.dispatch(force=True)

    def run(self):
        """代替 Step Functions 和控制器的触发器。"""
        watchdog_at = idle_at = 0
        while True:
            try:
                with self.lock:
                    self.settle()
                    self.commands()
                    if time.time() >= watchdog_at:
                        watchdog_at = time.time() + 10
                        self.controller.watchdog()
                    if time.time() >= idle_at:   # 真实环境 5 分钟一次
                        idle_at = time.time() + 30
                        self.controller.idle_check(store.now())
                    while self.queue and self.queue[0][0] <= time.time():
                        _, _, region, event = heapq.heappop(self.queue)
                        self.tick(region, event)
            except Exception:  # noqa: BLE001  演示进程不因单次错误退出
                logging.exception("simulation step failed")
            time.sleep(0.1)


def main():
    parser = argparse.ArgumentParser(description="本地演示 GPU 容量管理控制台")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--speed", type=float, default=0.15, help="等待时间的缩放比例")
    parser.add_argument("--key", default="demo", help="访问密钥")
    parser.add_argument("--empty", action="store_true", help="不预置任务和历史数据")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    with mock_aws():
        sim = Sim(args.speed)
        fakes.install(sim.aws)
        sim.seed(args.empty)
        api.set_mode("local")
        api.KEEPALIVE_SECONDS = 0   # moto 的内存后端不是线程安全的，不在后台读
        api.connect(None)
        original = api.handle

        def locked(*a, **kw):
            with sim.lock:
                return original(*a, **kw)

        api.handle = locked
        threading.Thread(target=sim.run, daemon=True).start()
        web = os.path.join(fakes.ROOT, "web")
        httpd = server.make_server(("127.0.0.1", args.port), server.Token(fixed=args.key), web)
        print(f"打开 / Open http://127.0.0.1:{args.port}/#key={args.key}  （Ctrl+C 结束 / to stop）", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
