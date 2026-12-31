"""区域实例申请函数。每个区域只跑一个循环，由本区域的 Step Functions 反复调用。
输入 {"lease": 令牌, "count": n}，输出同样的字段（count 加 1）和 done、waitSeconds。

一次执行最长运行 worker_run_minutes（默认 10 分钟），期间不断：
  1. 确认租约还是自己的（控制器接管后旧循环退出）
  2. 结清本区域进行中的请求：实例 running 就提交，否则退回
  3. 按优先级、提交时间处理任务。同一机型本区域所有可用区都没有容量时，按轮询间隔（默认 1 秒）再试；
     配额或配置错误 5 分钟后再试；被限流时指数退避。发请求的速率不超过 launch_calls_per_minute（默认每分钟 60 次）
没有待办时提前结束。下一次尝试在 20 秒之后时也结束，由状态机等待，不为空等付费。

并发：多个区域可以同时请求，只差 1 台也一样。实例开出后计入“启动中”，其他区域看到缺口补齐就停。
同时返回的请求可能让台数超过需求，超额部分由控制器标记，超时未确认自动释放（见 overflow.py）。
不变量：每个任务每个机型 remaining + pending + held == need（超额时 remaining 为负）。
"""
import logging
import os
import random
import time
import uuid

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

import awsx
import deployment
import store

log = logging.getLogger()
log.setLevel(logging.INFO)

CAPACITY = {"InsufficientInstanceCapacity", "InsufficientCapacity", "InsufficientHostCapacity"}
AZ_LOCAL = {"Unsupported", "InsufficientFreeAddressesInSubnet"}
THROTTLE = {"RequestLimitExceeded", "Throttling", "ThrottlingException"}
QUOTA = {"VcpuLimitExceeded", "InstanceLimitExceeded", "VolumeLimitExceeded", "MaxSpotInstanceCountExceeded"}
UNKNOWN = {"InternalError", "InternalFailure", "ServerInternal", "Unavailable", "ServiceUnavailable"}
# 启动调用不做 SDK 重试：InsufficientInstanceCapacity 是 HTTP 500，默认会重试
LAUNCH_CONFIG = Config(connect_timeout=5, read_timeout=20, retries={"total_max_attempts": 1})

DEFAULT_INTERVAL = 1            # 同一机型两次请求的最短间隔（秒）
DEFAULT_CALLS_PER_MINUTE = 60   # EC2 限制 RunInstances 突发 5 次、持续每秒 2 次（按账号按区域）
DEFAULT_RUN_MINUTES = 10
MAX_BATCH = 5                   # 开通第一台后，一次最多再要几台
CONFIRM_WAIT = 10
SLOW_WAIT = 300                 # 配额或配置问题
MAX_THROTTLE_WAIT = 300
SLEEP_IN_LAMBDA = 20            # 要等得比这久就结束本次执行
RESOLVE_EVERY = 5               # 核对启动中的实例
SAVE_EVERY = 5                  # 续租、写实时状态
FLUSH_EVERY = 30                # 写统计
LEASE_SECONDS = 120
LOST_CLAIM_SECONDS = 180        # 结果未知的请求，超过此时间仍查不到实例则退回
EXIT_MARGIN = 60                # 函数超时前留出的时间
CACHE_SECONDS = {"settings": 60, "catalog": 60, "config": 30}
_cache = {}


def handler(event, context):
    region = os.environ["AWS_REGION"]
    launch = awsx.client("ec2", region, config=LAUNCH_CONFIG)
    read = awsx.client("ec2", region)
    limit = context.get_remaining_time_in_millis() / 1000 - EXIT_MARGIN if context else None
    return Tick(region, event, launch, read, limit=limit).run()


def clear_cache():
    _cache.clear()


def _cached(name, load):
    hit = _cache.get(name)
    if not hit or time.time() - hit[0] > CACHE_SECONDS[name.split(":")[0]]:
        _cache[name] = (time.time(), load())
    return _cache[name][1]


class Pacer:
    """按设定速率发启动请求的令牌桶，给账号里其他调用留余量。"""

    def __init__(self, per_minute, burst=2, clock=time.monotonic, sleep=time.sleep):
        self.rate, self.burst, self.tokens = per_minute / 60, burst, float(burst)
        self.clock, self.sleep, self.last = clock, sleep, clock()

    def take(self):
        current = self.clock()
        self.tokens = min(self.burst, self.tokens + (current - self.last) * self.rate)
        self.last = current
        if self.tokens < 1:
            self.sleep((1 - self.tokens) / self.rate)
            self.tokens, self.last = 1.0, self.clock()
        self.tokens -= 1


class Tick:
    """一次执行。run_seconds=0 时只做一轮（测试和本地演示用）。"""

    def __init__(self, region, event, launch_ec2, read_ec2, rng=random, pacer=None, run_seconds=None, limit=None,
                 clock=time.monotonic, sleep=time.sleep):
        self.region, self.launch_ec2, self.read_ec2, self.rng = region, launch_ec2, read_ec2, rng
        self.lease, self.count = event["lease"], int(event.get("count", 0))
        self.clock, self.sleep = clock, sleep
        self.load()
        seconds = run_seconds
        if seconds is None:
            seconds = int(self.settings.get("worker_run_minutes") or DEFAULT_RUN_MINUTES) * 60
        self.deadline = clock() + (seconds if limit is None else min(seconds, limit))
        self.own_pacer = pacer is None
        self.hard_stop = float("inf") if limit is None else clock() + limit  # 函数超时前必须停
        self.pacer = pacer or Pacer(self.calls_per_minute(), clock=clock, sleep=sleep)
        self.next_at = {}          # 机型 → 下次尝试的时间
        self.throttle_until = 0.0
        self.throttles = 0
        self.next_resolve = 0.0
        self.saved_at = None
        self.flushed_at = clock()
        self.lost = False
        self.open_claims = 0
        self.waiting = set()       # 结果未知的 (任务, 机型)，核对前不再请求
        self.previous = {}         # 机型 → 已写进实时状态的结果，状态变化时记事件
        self.types_state = {}      # 机型 → 最近一次结果
        self.stats = {}            # (机型, 指标) → 数
        self.per_request = {}      # 任务 → [请求次数, 返回码, 说明]
        self.preferred = {}        # 机型 → 开成功过的子网
        self.blocked = set()       # 本轮不再尝试的机型
        self.config_failures = {}
        self.queue = 0
        self.launched = 0

    def calls_per_minute(self):
        return int(self.settings.get("launch_calls_per_minute") or DEFAULT_CALLS_PER_MINUTE)

    def load(self):  # 缓存几十秒，长时间运行时也能看到控制台里的修改
        self.settings = _cached("settings", store.settings)
        self.catalog = _cached("catalog", store.catalog)
        self.config = _cached(f"config:{self.region}", lambda: store.region(self.region)) or {}

    # ------------------------------------------------------------ 主循环
    def run(self):
        live = store.live(self.region)
        if live.get("lease_token") != self.lease:
            return self.result(True)
        self.throttles = int(live.get("throttles") or 0)
        self.previous = dict(live.get("types") or {})
        while True:
            self.load()
            if self.own_pacer:
                self.pacer.rate = self.calls_per_minute() / 60
            requests = self.step()
            if requests is None:
                self.flush()
                store.lease_save(self.region, self.lease,
                                 {"state": "idle", "lease_until": 0, "queue": 0, "types": {}, "last_tick_at": store.now()})
                return self.result(True)
            wait = self.next_wait(requests)
            leaving = wait > SLEEP_IN_LAMBDA or self.clock() + wait >= self.deadline
            if not self.heartbeat(wait, force=leaving):
                self.flush()
                return self.result(True)
            if leaving:
                self.flush()
                return self.result(False, wait)
            if self.clock() - self.flushed_at >= FLUSH_EVERY:
                self.flush()
            self.sleep(wait)

    def result(self, done, wait=1):
        return {"lease": self.lease, "count": self.count + 1, "done": done, "waitSeconds": max(1, int(round(wait)))}

    def step(self):
        """一轮：核对进行中的请求，给到时间的机型发请求。没有待办时返回 None。"""
        if self.clock() >= self.next_resolve:
            self.resolve_claims()
            self.next_resolve = self.clock() + RESOLVE_EVERY
        requests = self.demand() if self.config.get("enabled", True) else []
        self.queue = len(requests)
        if not requests and not self.open_claims:
            return None
        if requests and self.clock() >= self.throttle_until:
            self.serve(requests)
        return requests

    def next_wait(self, requests):
        now = self.clock()
        due = [max(self.throttle_until, self.next_at.get(t, now)) for r in requests for t in r["hunt_types"]]
        if self.open_claims:
            due.append(self.next_resolve)
        return max(0.0, min(due) - now) if due else CONFIRM_WAIT

    # ------------------------------------------------------------ 需求队列
    def demand(self):
        """本区域还能出力的运行中任务，按优先级和提交时间排序。"""
        now, found = store.now(), []
        for request in store.active_requests():
            regions = request.get("regions") or ["*"]
            if "*" not in regions and self.region not in regions:
                continue
            if request.get("expires_at") and now >= int(request["expires_at"]):
                continue
            types = [t for t in request["need"]
                     if int(request["remaining"].get(t, 0)) > 0 and self.can_hunt(request, t)]
            if types:
                found.append(dict(request, hunt_types=types))
        return sorted(found, key=lambda r: (int(r.get("priority", 2)), r["created_at"], r["request_id"]))

    def can_hunt(self, request, itype):
        item = self.catalog.get(itype)
        if not item or not item.get("enabled", True) or self.region not in (item.get("offered") or {}):
            return False
        cap = request.get("max_price")
        if cap is None:
            return True
        price = (item.get("prices") or {}).get(self.region)
        return price is not None and price <= cap

    def interval(self, itype, requests):
        """要这个机型的任务里最短的间隔；没单独设置的任务按默认间隔算。"""
        default = int(self.settings.get("interval_seconds") or DEFAULT_INTERVAL)
        return min(int(r.get("interval_seconds") or default) for r in requests if itype in r["hunt_types"])

    def serve(self, requests):
        now = self.clock()
        self.blocked, self.config_failures = set(), {}
        due = {t for r in requests for t in r["hunt_types"] if self.next_at.get(t, now) <= now}
        outcomes = {}
        for request in requests:
            for itype in request["hunt_types"]:
                if self.throttle_until > self.clock() or self.lost or self.clock() >= self.hard_stop:
                    return
                if itype not in due or itype in self.blocked or (request["request_id"], itype) in self.waiting:
                    continue
                outcome = self.fill(request, itype)
                if outcome:
                    outcomes[itype] = outcome
        for itype in due:
            if outcomes.get(itype) in ("quota", "config"):
                self.next_at[itype] = now + SLOW_WAIT
            else:
                self.next_at[itype] = now + self.interval(itype, requests) * self.rng.uniform(0.8, 1.2)

    def fill(self, request, itype):
        """先申请 1 台试探，成功后分批继续，直到缺口补齐或本区域没有容量。返回最后一次的结果。"""
        rid, size = request["request_id"], 1
        while True:
            meta = store.get_request(rid)  # 别的区域可能刚补上，一致性读缺口
            if not meta or meta["status"] != "running":
                return None
            short = int(meta["remaining"].get(itype, 0))
            if short <= 0:
                return None
            batch = min(size, short, MAX_BATCH)
            claim = store.claim(rid, self.region, itype, batch, uuid.uuid4().hex)
            outcome = self.launch(request, itype, claim)
            if outcome == "stopped":
                return None
            if outcome == "launched":
                if not claim.get("counted"):
                    return outcome  # 台数没记上，先停下，核对时再扣
                size = MAX_BATCH
                continue
            if outcome == "quota" and batch > 1:
                size = 1
                continue
            if outcome == "config":
                # 可能只是这个任务的参数有问题（比如指定的密钥对不存在），给别的任务留一次机会
                self.config_failures[itype] = self.config_failures.get(itype, 0) + 1
                if self.config_failures[itype] >= 2:
                    self.blocked.add(itype)
            elif outcome != "unknown":
                self.blocked.add(itype)
            return outcome

    def launch(self, request, itype, claim):
        """按可用区依次请求。返回 launched / empty / quota / config / throttled / unknown / stopped。"""
        rid = request["request_id"]
        template = (self.config.get("template_overrides") or {}).get(itype) or self.config.get("template") or {}
        azs = set((self.catalog.get(itype, {}).get("offered") or {}).get(self.region) or [])
        subnets = [s for s in self.config.get("subnets", []) if s["az_id"] in azs]
        if subnets:
            start = self.count % len(subnets)  # 每次执行从不同可用区开始
            subnets = subnets[start:] + subnets[:start]
            if itype in self.preferred:
                subnets.sort(key=lambda s: s["subnet_id"] != self.preferred[itype])
        if not template.get("id") or not subnets:
            store.claim_release(claim)
            what = "没有配置启动模板" if not template.get("id") else "没有放置此机型的子网"
            return self.note(rid, itype, "config", "NotConfigured", what, calls=0)
        code, message = "InsufficientInstanceCapacity", ""
        for index, subnet in enumerate(subnets):
            if self.clock() >= self.hard_stop:  # 速率设得很低时一轮也可能很长
                store.claim_release(claim)
                return "stopped"
            self.pacer.take()
            self.heartbeat(0)  # 按速率发送可能要几秒，期间续租
            self.stats_add(itype, "attempts")
            try:
                resp = self.launch_ec2.run_instances(**self.params(request, itype, claim, template, subnet, index))
            except ClientError as err:
                code, message = err.response["Error"]["Code"], err.response["Error"].get("Message", "")
                if code in CAPACITY or code in AZ_LOCAL:
                    self.throttles = 0
                    self.stats_add(itype, "no_capacity")
                    self.note(rid, itype, "empty", code, message)
                    continue
                if code in UNKNOWN:
                    return self.unknown(rid, itype, code, message)  # 可能已创建：保留占用，按标签核对
                store.claim_release(claim)
                if code in THROTTLE:
                    self.back_off()
                    self.stats_add(itype, "throttled")
                    return self.note(rid, itype, "throttled", code, message)
                kind = "quota" if code in QUOTA else "config"
                self.stats_add(itype, kind)
                return self.note(rid, itype, kind, code, message)
            except BotoCoreError as err:  # 超时或连接中断：结果未知，绝不能换可用区再开
                return self.unknown(rid, itype, type(err).__name__, str(err))
            ids = [i["InstanceId"] for i in resp["Instances"]]
            store.claim_launched(claim, ids)
            self.open_claims += 1
            self.throttles = 0
            self.preferred[itype] = subnet["subnet_id"]
            self.launched += len(ids)
            self.stats_add(itype, "launched", len(ids))
            log.info("launched request=%s type=%s ids=%s", rid, itype, ids)
            return self.note(rid, itype, "launched", "Launched", ", ".join(ids))
        store.claim_release(claim)
        return "empty"

    def unknown(self, rid, itype, code, message):
        self.open_claims += 1
        self.waiting.add((rid, itype))
        return self.note(rid, itype, "unknown", code, message)

    def back_off(self):
        self.throttles += 1
        base = max(5, int(self.settings.get("interval_seconds") or DEFAULT_INTERVAL))
        self.throttle_until = self.clock() + min(MAX_THROTTLE_WAIT, base * 2 ** min(self.throttles, 6))

    def params(self, request, itype, claim, template, subnet, index):
        rid, token = request["request_id"], claim["token"]
        tags = dict(self.settings.get("extra_tags") or {})   # 部署时的 EXTRA_TAGS，区域和任务的标签可以覆盖
        tags.update(self.config.get("tags") or {})
        tags.update(request.get("tags") or {})
        tags.update(deployment.tags())
        tags.update({"Name": f"{deployment.prefix()}-{rid}", "gpu-hunter:request": rid,
                     "gpu-hunter:claim": token, "gpu-hunter:owner": request.get("owner", "")})
        tag_list = [{"Key": k, "Value": str(v)} for k, v in tags.items()]
        params = {"LaunchTemplate": {"LaunchTemplateId": template["id"],
                                     "Version": str(template.get("version") or "$Default")},
                  "InstanceType": itype, "MinCount": 1, "MaxCount": int(claim["n"]), "SubnetId": subnet["subnet_id"],
                  "ClientToken": f"{token}-{index}",
                  "TagSpecifications": [{"ResourceType": "instance", "Tags": tag_list},
                                        {"ResourceType": "volume", "Tags": tag_list}]}
        image = self.catalog.get(itype, {}).get("ami")
        if image:
            params["ImageId"] = image
        key = request.get("key_name") or self.config.get("key_name")
        if key:
            params["KeyName"] = key
        return params

    def note(self, rid, itype, outcome, code, message, calls=1):
        entry = self.per_request.setdefault(rid, [0, "", ""])
        entry[0] += calls
        entry[1], entry[2] = code, message[:300]
        state = {"empty": "no_capacity", "config": "error", "unknown": "confirming"}.get(outcome, outcome)
        self.types_state[itype] = {"state": state, "code": code, "message": message[:300], "at": store.iso()}
        return outcome

    def stats_add(self, itype, metric, value=1):
        self.stats[(itype, metric)] = self.stats.get((itype, metric), 0) + value

    # ------------------------------------------------------------ 结清占用
    def resolve_claims(self):
        """结清进行中的请求。暂停或取消之后开通的实例也照样记录。"""
        self.waiting, self.open_claims = set(), 0
        for claim in store.region_claims(self.region):
            if self.resolve(claim) == "waiting":
                self.open_claims += 1
                if not claim.get("instance_ids"):
                    self.waiting.add((claim["request_id"], claim["instance_type"]))

    def resolve(self, claim):
        rid, itype = claim["request_id"], claim["instance_type"]
        age = store.now() - int(claim["created_at"])
        ids = list(claim.get("instance_ids") or [])
        try:
            if ids:
                found = self.describe(InstanceIds=ids)
            else:
                found = self.describe(Filters=[{"Name": "tag:gpu-hunter:claim", "Values": [claim["token"]]}])
        except ClientError as err:
            code = err.response["Error"]["Code"]
            if code in THROTTLE or (code == "InvalidInstanceID.NotFound" and age < LOST_CLAIM_SECONDS * 2):
                return "waiting"
            if code != "InvalidInstanceID.NotFound":
                raise
            found = []
        if not found:
            if age < LOST_CLAIM_SECONDS:
                return "waiting"
            if store.claim_release(claim):
                store.event("info", f"{self.region} 请求结果未知且未查到实例，这次请求作废", rid, self.region)
            return "released"
        alive = [i for i in found if i["State"]["Name"] not in ("shutting-down", "terminated")]
        if any(i["State"]["Name"] == "pending" for i in alive):
            if "counted" in claim and not claim["counted"]:  # 补记“启动中”，别的区域就不会再补
                store.claim_launched(claim, [i["InstanceId"] for i in alive])
            return "waiting"
        if not alive:
            reason = (found[0].get("StateReason") or {}).get("Code", "terminated")
            if store.claim_release(claim):
                store.event("info", f"{self.region} 实例未能运行（{reason}），台数已退回", rid, self.region)
            return "released"
        request = store.get_request(rid) or {}
        nodes = [self.node(i, itype, request) for i in alive]
        if not store.claim_commit(claim, nodes):
            return "released"  # 已被处理过
        offering = len((self.catalog.get(itype, {}).get("offered") or {})) or 1
        store.add_launched(self.region, itype, len(nodes) / offering, len(nodes))
        summary = "，".join(f"{n['instance_id']}（{n['az']}，{n['private_ip']}）" for n in nodes)
        store.event("success", f"{self.region} 已开通 {itype} × {len(nodes)}：{summary}", rid, self.region)
        store.try_satisfy(rid)
        return "committed"

    def describe(self, **kwargs):
        resp = self.read_ec2.describe_instances(**kwargs)
        return [i for r in resp.get("Reservations", []) for i in r.get("Instances", [])]

    def node(self, instance, itype, request):
        price = (self.catalog.get(itype, {}).get("prices") or {}).get(self.region)
        launched = instance.get("LaunchTime")
        return {
            "instance_id": instance["InstanceId"], "instance_type": instance.get("InstanceType", itype),
            "region": self.region, "az": instance.get("Placement", {}).get("AvailabilityZone", ""),
            "private_ip": instance.get("PrivateIpAddress", ""), "public_ip": instance.get("PublicIpAddress", ""),
            "subnet_id": instance.get("SubnetId", ""), "vpc_id": instance.get("VpcId", ""),
            "key_name": instance.get("KeyName", ""), "image_id": instance.get("ImageId", ""),
            "ssh_user": self.ssh_user(instance.get("ImageId")), "request_id": request.get("request_id", ""),
            "owner": request.get("owner", ""), "assignee": "", "note": "", "state": "running",
            "launched_at": store.iso(launched.timestamp()) if launched else store.iso(),
            "registered_at": store.now(),  # 超额判断用
            "region_weight": store.num((self.config.get("weights") or {}).get(itype, 0)),
            "price_hour": price, "tags": {t["Key"]: t["Value"] for t in instance.get("Tags", [])},
        }

    def ssh_user(self, image_id):
        if not image_id:
            return "ec2-user"

        def load():
            try:
                images = self.read_ec2.describe_images(ImageIds=[image_id]).get("Images", [])
            except ClientError as err:
                log.warning("describe image failed: %s", err.response["Error"]["Code"])
                return "ubuntu"
            name = images[0].get("Name", "").lower() if images else ""
            return "ubuntu" if not images or "ubuntu" in name else "ec2-user"
        return _cached(f"catalog:image:{image_id}", load)

    # ------------------------------------------------------------ 状态和统计
    def state(self):
        states = {s["state"] for s in self.types_state.values()}
        if self.throttle_until > self.clock():
            return "throttled"
        if self.launched and self.open_claims:
            return "launching"
        for name, label in (("confirming", "confirming"), ("no_capacity", "hunting"), ("quota", "quota"),
                            ("error", "error")):
            if name in states:
                return label
        return "confirming" if self.open_claims else "waiting"  # waiting：缺口都在启动中

    def heartbeat(self, wait, force=False):
        """续租并写实时状态。租约被接管时返回 False。"""
        now = self.clock()
        if not force and self.saved_at is not None and now - self.saved_at < SAVE_EVERY:
            return not self.lost
        ok = store.lease_save(self.region, self.lease, {
            "state": self.state(), "types": dict(self.previous, **self.types_state), "queue": self.queue,
            "throttles": self.throttles, "last_tick_at": store.now(), "next_tick_at": store.now() + int(wait),
            "lease_until": store.now() + int(wait) + LEASE_SECONDS})
        self.saved_at, self.lost = now, not ok
        return ok

    def flush(self):
        """写统计、任务在本区域的请求次数，配额和配置问题只在状态变化时记一次事件。"""
        self.flushed_at = self.clock()
        store.add_stats(self.region, self.stats)
        self.stats = {}
        for rid, (calls, code, message) in self.per_request.items():
            fields = {"region": self.region, "state": self.state(), "last_at": store.iso()}
            if code:
                fields.update(last_code=code, last_message=message)
            store.update(store.req_pk(rid), f"RGN#{self.region}", fields, add={"attempts": calls} if calls else None)
        self.per_request = {}
        for itype, result in self.types_state.items():
            old = (self.previous.get(itype) or {}).get("state")
            if result["state"] in ("quota", "error") and old != result["state"]:
                hint = "配额不足，在控制台“配额”页申请" if result["state"] == "quota" else "配置或权限错误"
                store.event("error", f"{self.region} {itype} {hint}：{result['code']} {result['message']}",
                            name=self.region)
            self.previous[itype] = result
