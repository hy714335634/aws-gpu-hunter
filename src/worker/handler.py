"""区域实例申请函数。每个区域只跑一个循环，由本区域的 Step Functions 按间隔调用。
输入 {"lease": 令牌, "count": n}，输出同样的字段（count 加 1）和 done、waitSeconds。

每个 tick：
  1. 确认租约还是自己的（控制器接管后旧循环退出）
  2. 结清本区域进行中的请求：实例 running 就提交，否则退回数量
  3. 按优先级、提交时间处理排队的任务。同一机型的探测结果全队共用：本区域所有可用区都容量不足时，
     本轮不再为其他任务发请求。调用次数只和机型数有关，与任务数无关
  4. 写区域实时状态和小时统计，决定下一轮等多久

不变量：每个任务每个机型 remaining + 占用中 + held == need，多少区域并发都不会多开。
"""
import logging
import os
import random
import time
import uuid

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

import awsx
import store

log = logging.getLogger()
log.setLevel(logging.INFO)

CAPACITY = {"InsufficientInstanceCapacity", "InsufficientCapacity", "InsufficientHostCapacity"}
AZ_LOCAL = {"Unsupported", "InsufficientFreeAddressesInSubnet"}
THROTTLE = {"RequestLimitExceeded", "Throttling", "ThrottlingException"}
QUOTA = {"VcpuLimitExceeded", "InstanceLimitExceeded", "VolumeLimitExceeded", "MaxSpotInstanceCountExceeded"}
UNKNOWN = {"InternalError", "InternalFailure", "ServerInternal", "Unavailable", "ServiceUnavailable"}
# 启动调用不做 SDK 重试：InsufficientInstanceCapacity 是 HTTP 500，默认会在占用数量时重试
LAUNCH_CONFIG = Config(connect_timeout=5, read_timeout=20, retries={"total_max_attempts": 1})

DEFAULT_INTERVAL = 30
DEFAULT_CALL_BUDGET = 16   # 每个 tick 最多启动请求次数
MAX_BATCH = 5              # 开通第一台后，一次最多再要几台
FILL_WAIT = 5              # 刚开通实例，很快再来确认和继续申请
CONFIRM_WAIT = 10
SLOW_WAIT = 300            # 只剩配额或配置问题
MAX_THROTTLE_WAIT = 300
LOST_CLAIM_SECONDS = 180   # 结果未知的请求，超过此时间仍查不到实例则退回数量
CACHE_SECONDS = {"settings": 60, "catalog": 60, "config": 30}
_cache = {}


def handler(event, context):
    region = os.environ["AWS_REGION"]
    launch = awsx.client("ec2", region, config=LAUNCH_CONFIG)
    read = awsx.client("ec2", region)
    return Tick(region, event, launch, read).run()


def clear_cache():
    _cache.clear()


def _cached(name, load):
    hit = _cache.get(name)
    if not hit or time.time() - hit[0] > CACHE_SECONDS[name.split(":")[0]]:
        _cache[name] = (time.time(), load())
    return _cache[name][1]


class Pacer:
    """RunInstances 请求令牌桶是 5、每秒补 2，按账号按区域。这里自己控制在桶内并留余量。"""

    def __init__(self, budget, burst=4, rate=1.8, clock=time.monotonic, sleep=time.sleep):
        self.budget, self.tokens, self.burst, self.rate = budget, float(burst), burst, rate
        self.clock, self.sleep, self.last, self.used = clock, sleep, clock(), 0

    def take(self):
        if self.used >= self.budget:
            return False
        current = self.clock()
        self.tokens = min(self.burst, self.tokens + (current - self.last) * self.rate)
        self.last = current
        if self.tokens < 1:
            self.sleep((1 - self.tokens) / self.rate)
            self.tokens, self.last = 1.0, self.clock()
        self.tokens -= 1
        self.used += 1
        return True


class Tick:
    def __init__(self, region, event, launch_ec2, read_ec2, rng=random, pacer=None):
        self.region, self.launch_ec2, self.read_ec2, self.rng = region, launch_ec2, read_ec2, rng
        self.lease, self.count = event["lease"], int(event.get("count", 0))
        self.settings = _cached("settings", store.settings)
        self.catalog = _cached("catalog", store.catalog)
        self.config = _cached(f"config:{region}", lambda: store.region(region)) or {}
        self.pacer = pacer or Pacer(int(self.settings.get("max_launch_calls_per_tick") or DEFAULT_CALL_BUDGET))
        self.types_state = {}      # 机型 → 本轮结果
        self.stats = {}            # (机型, 指标) → 数
        self.per_request = {}      # 任务 → [请求次数, 返回码, 说明]
        self.preferred = {}        # 机型 → 本轮开成功的子网
        self.blocked = set()       # 本轮不再尝试的机型
        self.config_failures = {}
        self.launched = 0
        self.throttled = False

    # ------------------------------------------------------------ 主流程
    def run(self):
        live = store.live(self.region)
        if live.get("lease_token") != self.lease:
            return self.result(True)
        waiting = self.resolve_claims()
        requests = self.demand() if self.config.get("enabled", True) else []
        if not requests and not waiting:
            store.lease_save(self.region, self.lease,
                             {"state": "idle", "lease_until": 0, "queue": 0, "types": {}, "last_tick_at": store.now()})
            return self.result(True)
        self.serve(requests, waiting)
        state, wait, throttles = self.plan(requests, waiting, int(live.get("throttles") or 0))
        self.save(state, wait, throttles, len(requests), live)
        return self.result(False, wait)

    def result(self, done, wait=1):
        return {"lease": self.lease, "count": self.count + 1, "done": done, "waitSeconds": max(1, int(wait))}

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
            types = [t for t, n in request["need"].items()
                     if request["held"].get(t, 0) < n and self.can_hunt(request, t)]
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

    def serve(self, requests, waiting):
        for request in requests:
            for itype in request["hunt_types"]:
                rid = request["request_id"]
                if self.throttled:
                    return
                if itype in self.blocked or (rid, itype) in waiting or request["remaining"].get(itype, 0) <= 0:
                    continue
                self.fill(request, itype)

    def fill(self, request, itype):
        """先申请 1 台试探，成功后分批继续申请，直到任务数量分配完或本区域容量不足。"""
        rid, size = request["request_id"], 1
        while request["remaining"].get(itype, 0) > 0:
            batch = min(size, int(request["remaining"][itype]), MAX_BATCH)
            token = uuid.uuid4().hex
            claim = store.claim(rid, self.region, itype, batch, token)
            if not claim:
                return  # 数量已分配给其他区域，或任务刚被暂停
            outcome = self.launch(request, itype, claim)
            if outcome == "launched":
                request["remaining"][itype] -= int(claim["n"])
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
            return

    def launch(self, request, itype, claim):
        """按可用区依次请求。返回 launched / empty / quota / config / throttled / unknown / budget。"""
        rid = request["request_id"]
        template = (self.config.get("template_overrides") or {}).get(itype) or self.config.get("template") or {}
        azs = set((self.catalog.get(itype, {}).get("offered") or {}).get(self.region) or [])
        subnets = [s for s in self.config.get("subnets", []) if s["az_id"] in azs]
        if subnets:
            start = self.count % len(subnets)  # 每轮从不同可用区开始
            subnets = subnets[start:] + subnets[:start]
            if itype in self.preferred:
                subnets.sort(key=lambda s: s["subnet_id"] != self.preferred[itype])
        if not template.get("id") or not subnets:
            store.claim_release(claim)
            what = "没有配置启动模板" if not template.get("id") else "没有放置此机型的子网"
            return self.note(rid, itype, "config", "NotConfigured", what, calls=0)
        code, message = "InsufficientInstanceCapacity", ""
        for index, subnet in enumerate(subnets):
            if not self.pacer.take():
                store.claim_release(claim)
                return "budget"
            self.stats_add(itype, "attempts")
            try:
                resp = self.launch_ec2.run_instances(**self.params(request, itype, claim, template, subnet, index))
            except ClientError as err:
                code, message = err.response["Error"]["Code"], err.response["Error"].get("Message", "")
                if code in CAPACITY or code in AZ_LOCAL:
                    self.stats_add(itype, "no_capacity")
                    self.note(rid, itype, "empty", code, message)
                    continue
                if code in UNKNOWN:
                    return self.note(rid, itype, "unknown", code, message)  # 可能已创建：保留占用，下轮按标签核对
                store.claim_release(claim)
                if code in THROTTLE:
                    self.throttled = True
                    self.stats_add(itype, "throttled")
                    return self.note(rid, itype, "throttled", code, message)
                kind = "quota" if code in QUOTA else "config"
                self.stats_add(itype, kind)
                return self.note(rid, itype, kind, code, message)
            except BotoCoreError as err:  # 超时或连接中断：结果未知，绝不能换可用区再开
                return self.note(rid, itype, "unknown", type(err).__name__, str(err))
            ids = [i["InstanceId"] for i in resp["Instances"]]
            store.claim_launched(claim, ids)
            self.preferred[itype] = subnet["subnet_id"]
            self.launched += len(ids)
            self.stats_add(itype, "launched", len(ids))
            log.info("launched request=%s type=%s ids=%s", rid, itype, ids)
            return self.note(rid, itype, "launched", "Launched", ", ".join(ids))
        store.claim_release(claim)
        return "empty"

    def params(self, request, itype, claim, template, subnet, index):
        rid, token = request["request_id"], claim["token"]
        tags = dict(self.settings.get("extra_tags") or {})   # 部署时的 EXTRA_TAGS，区域和任务的标签可以覆盖
        tags.update(self.config.get("tags") or {})
        tags.update(request.get("tags") or {})
        tags.update({"app": "gpu-hunter", "Name": f"gpu-hunter-{rid}", "gpu-hunter:request": rid,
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
        """返回仍在等待中的 (任务, 机型)。暂停或取消之后开通的实例也照样记录。"""
        waiting = set()
        for claim in store.region_claims(self.region):
            if self.resolve(claim) == "waiting":
                waiting.add((claim["request_id"], claim["instance_type"]))
        return waiting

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
                store.event("info", f"{self.region} 请求结果未知且未查到实例，占用的数量已退回", rid, self.region)
            return "released"
        alive = [i for i in found if i["State"]["Name"] not in ("shutting-down", "terminated")]
        if any(i["State"]["Name"] == "pending" for i in alive):
            return "waiting"
        if not alive:
            reason = (found[0].get("StateReason") or {}).get("Code", "terminated")
            if store.claim_release(claim):
                store.event("info", f"{self.region} 实例未能运行（{reason}），占用的数量已退回", rid, self.region)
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

    # ------------------------------------------------------------ 节奏和状态
    def plan(self, requests, waiting, throttles):
        intervals = [int(r["interval_seconds"]) for r in requests if r.get("interval_seconds")]
        interval = min(intervals) if intervals else int(self.settings.get("interval_seconds") or DEFAULT_INTERVAL)
        jittered = interval * self.rng.uniform(0.8, 1.2)
        states = {s["state"] for s in self.types_state.values()}
        if self.throttled:
            return "throttled", min(MAX_THROTTLE_WAIT, interval * 2 ** min(throttles + 1, 6)), throttles + 1
        if self.launched:
            return "launching", FILL_WAIT, 0
        if "confirming" in states or waiting:
            return "confirming", CONFIRM_WAIT, 0
        if "no_capacity" in states:
            return "hunting", jittered, 0
        if "quota" in states:
            return "quota", SLOW_WAIT, 0
        if "error" in states:
            return "error", SLOW_WAIT, 0
        return "waiting", jittered, 0  # 数量均已分配给其他区域

    def save(self, state, wait, throttles, queue, previous):
        types = dict(previous.get("types") or {})
        types.update(self.types_state)
        store.lease_save(self.region, self.lease, {
            "state": state, "types": types, "queue": queue, "throttles": throttles, "last_tick_at": store.now(),
            "next_tick_at": store.now() + int(wait), "lease_until": store.now() + int(wait) + 120,
        })
        store.add_stats(self.region, self.stats)
        for rid, (calls, code, message) in self.per_request.items():
            fields = {"region": self.region, "state": state, "last_at": store.iso()}
            if code:
                fields.update(last_code=code, last_message=message)
            store.update(store.req_pk(rid), f"RGN#{self.region}", fields, add={"attempts": calls} if calls else None)
        for itype, result in self.types_state.items():
            old = (previous.get("types") or {}).get(itype, {}).get("state")
            if result["state"] in ("quota", "error") and old != result["state"]:
                hint = "配额不足，在控制台“配额”页申请" if result["state"] == "quota" else "配置或权限错误"
                store.event("error", f"{self.region} {itype} {hint}：{result['code']} {result['message']}",
                            name=self.region)
