"""按节点把已开通的实例放进容量预留（On-Demand Capacity Reservation）。
控制台只写请求，控制器按状态机推进，关掉页面也继续。

  queued → creating → binding → active
  creating 时没有空余容量 → waiting_capacity，退避后重试，直到成功或用户取消
  出错 → failed（已经建出来的预留先取消，避免空付费）
  cancel_requested → cancelled；到期或在平台外被取消 → ended

绑定方式取决于实例的预留偏好。启动模板把新实例设为 none，运行中可以改为指向一个定向预留，
预留只给这台实例用。偏好是 open 的实例运行中改不了，只能建开放匹配预留，
同一可用区的同机型实例都可能占用它。
"""
import datetime
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from botocore.exceptions import BotoCoreError, ClientError

import awsx
import deployment
import store

log = logging.getLogger(__name__)

OPEN = ("queued", "creating", "waiting_capacity", "binding")   # 还需要推进
HOLDING = OPEN + ("active",)                                    # 占着预留或正在建，不能再发起
CAPACITY = {"InsufficientInstanceCapacity", "InsufficientCapacity", "InsufficientHostCapacity"}
TRANSIENT = {"RequestLimitExceeded", "Throttling", "InternalError", "ServiceUnavailable", "Unavailable"}
LIVE_STATES = ("active", "pending", "scheduled", "assessing")   # 还在计费或即将计费
MAX_DAYS = 365
MAX_BIND_ATTEMPTS = 5
# 实测 eu-north-1 不允许修改运行中实例的预留设置（其余 23 个区域可以），EC2 仅返回实例状态错误
NOT_MODIFIABLE = ("该区域不支持为运行中的实例绑定定向预留（EC2 要求先停止实例，停止后可能无法再次启动，请勿停止）。"
                  "到“启动模板”页把本区域的容量预留偏好改成 open，以后启动的实例用开放匹配预留")
LOCK_SECONDS = 90


def holding(item):
    return bool(item) and item.get("state") in HOLDING


def needs_work(item):
    return item.get("state") in OPEN or (item.get("state") == "active" and item.get("cancel_requested"))


def request(node, days, actor):
    """登记一次预留请求。节点已经有进行中或生效的预留时返回 None。"""
    now = store.now()
    iid = node["instance_id"]
    item = {"pk": f"NODE#{iid}", "sk": "RESV", "gsi1pk": "RESV", "gsi1sk": f"{store.iso(now)}#{iid}",
            "instance_id": iid, "region": node["region"], "instance_type": node["instance_type"],
            "az": node.get("az", ""), "price_hour": node.get("price_hour"), "days": int(days), "state": "queued",
            "step": 0, "attempts": 0, "requested_at": store.iso(now), "requested_ts": now, "requested_by": actor,
            "updated_at": store.iso(now), "log": [{"at": store.iso(now), "text": f"{actor} 提交"}]}
    return item if store.put_reservation(item) else None


def cancel(iid, actor):
    """请求取消。只写标记，状态仍由控制器推进，避免两边同时改状态。"""
    item = store.reservation(iid)
    if not holding(item):
        return None
    if item.get("cancel_requested"):
        return item
    entry = {"at": store.iso(), "text": f"{actor} 请求取消"}
    return store.update_reservation(iid, {"cancel_requested": True, "log": (item.get("log") or [])[-19:] + [entry]})


def find_tagged(ec2, iid):
    """给这台实例建过、还活着的预留。建成功但没来得及记下时靠它找回。"""
    found = awsx.paginate(ec2.describe_capacity_reservations, "CapacityReservations",
                          Filters=[{"Name": "tag:gpu-hunter:instance", "Values": [iid]}])
    return [c for c in found if c.get("State") in LIVE_STATES]


def _describe(ec2, ids):
    try:
        return awsx.paginate(ec2.describe_capacity_reservations, "CapacityReservations", CapacityReservationIds=list(ids))
    except ClientError as err:
        if not err.response["Error"]["Code"].startswith("InvalidCapacityReservationId"):
            raise
        if len(ids) == 1:
            return []
        return [c for i in ids for c in _describe(ec2, [i])]


class Run:
    """推进一条预留记录。"""

    def __init__(self, item, ec2, now, sleep=time.sleep):
        self.item, self.ec2, self.now, self.sleep = item, ec2, now, sleep
        self.iid = item["instance_id"]

    def save(self, text=None, **fields):
        if text:
            fields["log"] = (self.item.get("log") or [])[-19:] + [{"at": store.iso(self.now), "text": text}]
        fields["updated_at"] = store.iso(self.now)
        self.item = store.update_reservation(self.iid, fields) or self.item

    def go(self):
        """返回需要通知的事件：active、failed 或 None。"""
        if self.item.get("cancel_requested"):
            return self.drop()
        if self.item["state"] in ("queued", "creating", "waiting_capacity"):
            if self.item["state"] == "waiting_capacity" and self.now < int(self.item.get("next_at") or 0):
                return None
            event = self.create()
            if event or self.item["state"] != "binding":
                return event
        if self.item["state"] == "binding":
            return self.bind()
        return None

    def instance(self):
        try:
            found = self.ec2.describe_instances(InstanceIds=[self.iid])
        except ClientError as err:
            if err.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
                return None
            raise
        instances = [i for r in found.get("Reservations", []) for i in r.get("Instances", [])]
        return instances[0] if instances else None

    def fail(self, code, message, reservation_id=None):
        """失败前先取消已经建出来的预留，不让它空着计费。"""
        note = message
        if reservation_id:
            try:
                self.ec2.cancel_capacity_reservation(CapacityReservationId=reservation_id)
                note = f"{message}（已取消 {reservation_id}）"
            except (ClientError, BotoCoreError) as err:
                log.warning("cancel %s after failure: %s", reservation_id, err)
                note = f"{message}（{reservation_id} 没能取消，仍在计费，到控制台手工取消）"
        self.save(note, state="failed", error_code=code, message=note[:400])
        return "failed"

    def aws_failure(self, err, reservation_id=None):
        code = err.response["Error"]["Code"]
        text = err.response["Error"].get("Message", "")[:200]
        if code in CAPACITY:
            attempts = int(self.item.get("attempts") or 0) + 1
            wait = min(60 * 2 ** (attempts - 1), 300)
            note = f"这个可用区暂时没有空余容量，第 {attempts} 次，{wait} 秒后重试"
            self.save(note if attempts in (1, 2, 5) or attempts % 10 == 0 else None, state="waiting_capacity",
                      attempts=attempts, next_at=self.now + wait, error_code=code, message=note)
            return None
        if code in TRANSIENT:
            self.save(state=self.item["state"], error_code=code, message="AWS 接口暂时不可用，下一分钟重试")
            return None
        if code.endswith("LimitExceeded"):
            return self.fail(code, "vCPU 配额不够。创建预留时配额里还要能再放下一台（运行中的这台此时还没算进预留），"
                             "到“配额”页申请提高后重试", reservation_id)
        if code == "Unsupported":
            return self.fail(code, f"这个可用区不支持给 {self.item['instance_type']} 建预留：{text}", reservation_id)
        return self.fail(code, f"{code}：{text}", reservation_id)

    def create(self):
        """建预留（或找回已经建好的），成功后进入 binding。"""
        instance = self.instance()
        if not instance or instance["State"]["Name"] != "running":
            if instance and instance["State"]["Name"] == "pending":
                return None
            return self.fail("InstanceNotRunning", "实例不在运行中，没有建预留")
        spec = instance.get("CapacityReservationSpecification") or {}
        preference = spec.get("CapacityReservationPreference")
        target = (spec.get("CapacityReservationTarget") or {}).get("CapacityReservationId")
        try:
            mine = find_tagged(self.ec2, self.iid)
            current = instance.get("CapacityReservationId")
            if current and current not in [c["CapacityReservationId"] for c in mine]:
                holder = _describe(self.ec2, [current])
                if holder and holder[0].get("State") in LIVE_STATES and not _shared_open(holder[0]):
                    return self.fail("AlreadyReserved", f"这台实例已经在容量预留 {current} 里")
            if mine:
                chosen = mine[0]
                self.save(f"找到已建好的预留 {chosen['CapacityReservationId']}", state="binding", step=2,
                          reservation_id=chosen["CapacityReservationId"], match=chosen["InstanceMatchCriteria"],
                          end_at=_iso(chosen.get("EndDate")), error_code=None, message=None, attempts=0)
                return None
            if preference == "open" or (not preference and not target):
                match = "open"
            elif preference == "none" or target:
                if target:
                    old = _describe(self.ec2, [target])
                    if old and old[0].get("State") in LIVE_STATES:
                        return self.fail("AlreadyReserved", f"这台实例指定了另一个还在用的预留 {target}")
                match = "targeted"
            else:
                return self.fail("Unsupported", f"实例的预留偏好是 {preference}，运行中不能绑定")
            self.save(state="creating", step=1, match=match)
            params = {
                "InstanceType": instance["InstanceType"],
                "InstancePlatform": instance.get("PlatformDetails") or "Linux/UNIX",
                "AvailabilityZone": instance["Placement"]["AvailabilityZone"],
                "Tenancy": instance["Placement"].get("Tenancy") or "default",
                "EbsOptimized": bool(instance.get("EbsOptimized")), "InstanceCount": 1,
                "InstanceMatchCriteria": match, "EndDateType": "unlimited",
                # 没有结果时下一轮用同一个令牌重发，不会建出两个
                "ClientToken": f"gh-{self.iid}-{int(self.item['requested_ts'])}-{int(self.item.get('attempts') or 0)}",
                "TagSpecifications": [{"ResourceType": "capacity-reservation", "Tags": [
                    *({"Key": k, "Value": str(v)} for k, v in (store.settings().get("extra_tags") or {}).items()),
                    *[{"Key": k, "Value": v} for k, v in deployment.tags().items()],
                    {"Key": "Name", "Value": f"{deployment.prefix()}-{self.iid}"},
                    {"Key": "gpu-hunter:instance", "Value": self.iid},
                    {"Key": "gpu-hunter:owner", "Value": str(self.item.get("requested_by") or "")[:128]}]}],
            }
            if int(self.item.get("days") or 0):
                params.update(EndDateType="limited",
                              EndDate=_datetime(int(self.item["requested_ts"]) + int(self.item["days"]) * 86400))
            created = self.ec2.create_capacity_reservation(**params)["CapacityReservation"]
        except ClientError as err:
            return self.aws_failure(err)
        rid = created["CapacityReservationId"]
        self.save(f"已创建预留 {rid}", state="binding", step=2, reservation_id=rid, end_at=_iso(created.get("EndDate")),
                  error_code=None, message=None, attempts=0)
        return None

    def bind(self):
        rid = self.item["reservation_id"]
        targeted = self.item.get("match") == "targeted"
        try:
            found = _describe(self.ec2, [rid])
            if not found or found[0].get("State") not in LIVE_STATES:
                return self.fail("ReservationGone", f"预留 {rid} 已经不可用")
            instance = self.instance()
            if not instance or instance["State"]["Name"] not in ("running", "pending"):
                return self.fail("InstanceNotRunning", "实例已经不在运行", rid)
            spec = instance.get("CapacityReservationSpecification") or {}
            target = (spec.get("CapacityReservationTarget") or {}).get("CapacityReservationId")
            if targeted and instance.get("CapacityReservationId") != rid and target != rid:
                self.ec2.modify_instance_capacity_reservation_attributes(
                    InstanceId=self.iid, CapacityReservationSpecification={
                        "CapacityReservationTarget": {"CapacityReservationId": rid}})
                self.save("已把实例指向这个预留")
            for _ in range(3):
                holder = (self.instance() or {}).get("CapacityReservationId")
                done = holder == rid if targeted else \
                    _describe(self.ec2, [rid])[0].get("AvailableInstanceCount") == 0
                if done:
                    mine = holder == rid
                    note = "生效" if mine else "生效（开放匹配：目前被同一可用区的另一台同机型实例占用）"
                    self.save(note, state="active", step=3, in_use=True, unused_since=None, error_code=None,
                              message=None, active_at=store.iso(self.now))
                    return "active"
                self.sleep(2)
        except ClientError as err:
            code = err.response["Error"]["Code"]
            attempts = int(self.item.get("attempts") or 0) + 1
            if code in TRANSIENT or (code == "IncorrectInstanceState" and attempts < 2):
                self.save(attempts=attempts, message=f"绑定没有成功（{code}），下一分钟重试")
                return None
            if code == "IncorrectInstanceState" and targeted:
                return self.fail("ModifyNotSupported", NOT_MODIFIABLE, rid)
            return self.aws_failure(err, rid)
        attempts = int(self.item.get("attempts") or 0) + 1
        if attempts >= MAX_BIND_ATTEMPTS:
            if targeted:
                return self.fail("BindTimeout", "实例一直没有进入预留", rid)
            self.save("预留生效，但还没有匹配的实例占用", state="active", step=3, in_use=False,
                      unused_since=self.now, active_at=store.iso(self.now))
            return "active"
        self.save(attempts=attempts, message="等实例进入预留")
        return None

    def drop(self):
        rid = self.item.get("reservation_id")
        try:
            ids = {c["CapacityReservationId"] for c in find_tagged(self.ec2, self.iid)}
            if rid and any(c.get("State") in LIVE_STATES for c in _describe(self.ec2, [rid])):
                ids.add(rid)
            for one in sorted(ids):
                self.ec2.cancel_capacity_reservation(CapacityReservationId=one)
        except ClientError as err:
            code = err.response["Error"]["Code"]
            self.save(message=f"取消没有成功（{code}），下一分钟重试", error_code=code)
            return None
        self.save("已取消" + (f" {', '.join(sorted(ids))}" if ids else ""), state="cancelled", cancel_requested=False,
                  error_code=None, message=None, unused_since=None)
        return None


def _shared_open(reservation):
    """本平台给别的实例建的开放匹配预留可能正好占着这一台，不影响给这一台再建一个。"""
    keys = {t["Key"] for t in reservation.get("Tags", [])}
    return reservation.get("InstanceMatchCriteria") == "open" and "gpu-hunter:instance" in keys


def _iso(value):
    """EndDate 是 datetime（没有则 None）。"""
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value else ""


def _datetime(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)


def advance(item, now=None, sleep=time.sleep):
    """加锁后推进一条记录。返回 (事件, 最新记录) 或 None（别人正在处理）。"""
    now = int(now or store.now())
    previous = item.get("lock_until")
    if previous and int(previous) > now:
        return None
    locked = store.update_reservation(item["instance_id"], {"lock_until": now + LOCK_SECONDS},
                                      expect={"lock_until": previous})
    if not locked:
        return None
    run = Run(locked, awsx.client("ec2", locked["region"], control=True), now, sleep)
    try:
        event = run.go()
    except (ClientError, BotoCoreError) as err:
        log.warning("reservation %s: %s", item["instance_id"], err)
        event = None
    finally:
        store.update_reservation(item["instance_id"], {"lock_until": 0})
    return event, run.item


def process(ids=None, now=None, sleep=time.sleep):
    """推进所有（或指定节点的）未完成记录，返回 [(事件, 记录)]。"""
    items = [i for i in store.reservations() if needs_work(i) and (ids is None or i["instance_id"] in ids)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda i: advance(i, now, sleep), items))
    return [r for r in results if r and r[0]]


def monitor(now=None):
    """核对生效中的预留：到期、被取消、空置（实例已停止或不存在但仍在计费）。返回新出现的空置记录。"""
    now = int(now or store.now())
    items = [i for i in store.reservations() if i.get("state") == "active" and not i.get("cancel_requested")]
    by_region = {}
    for item in items:
        by_region.setdefault(item["region"], []).append(item)
    idle = []
    for region, batch in by_region.items():
        try:
            ec2 = awsx.client("ec2", region, control=True)
            found = {c["CapacityReservationId"]: c for c in _describe(ec2, [i["reservation_id"] for i in batch])}
        except (ClientError, BotoCoreError) as err:
            log.warning("monitor reservations in %s: %s", region, err)
            continue
        for item in batch:
            run = Run(item, ec2, now)
            current = found.get(item["reservation_id"])
            if not current or current.get("State") not in LIVE_STATES:
                expired = current and current.get("State") == "expired"
                run.save("预留到期" if expired else "预留已在平台之外取消", state="ended", unused_since=None)
                continue
            in_use = current.get("AvailableInstanceCount") == 0
            if in_use and (not item.get("in_use") or item.get("unused_since")):
                run.save("预留重新被占用", in_use=True, unused_since=None)
            elif not in_use and not item.get("unused_since"):
                run.save("预留空置：实例已停止或不存在，预留仍按小时计费", in_use=False, unused_since=now)
                idle.append(run.item)
    return idle
