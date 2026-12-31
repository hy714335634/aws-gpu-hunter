"""节点生命周期：按标签核对实例状态、补登记遗漏的实例、计算运行时长和费用。
控制器定时调用，控制台“立即核对”也用它。
"""
import calendar
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from botocore.exceptions import BotoCoreError, ClientError

import awsx
import deployment
import store

log = logging.getLogger(__name__)
ADOPT_AFTER_SECONDS = 600
GONE = ("terminated", "shutting-down")          # 不再计费、不算在运行
TRANSITIONAL = ("pending", "stopping", "shutting-down")


def epoch(text):
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def node_hours(node, now):
    end = epoch(node["terminated_at"]) if node.get("terminated_at") else now
    return max(0.0, (end - epoch(node["launched_at"])) / 3600)


def retire(now=None):
    """已终止的节点归档（含升级前的历史记录），归档节点上已经结束的预留一起挪走。
    轮询只读未归档的记录，读取量不随历史累积增长。返回归档的节点数。"""
    now = now or store.now()
    live = store.nodes()
    done = [n for n in live if n["state"] == "terminated"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(store.archive_node, done))
    alive = {n["instance_id"] for n in live if n["state"] != "terminated"}
    day_ago = store.iso(now - 86400)   # 失败的预留当天还要在总览上提示
    stale = [i for i in store.reservations() if i["instance_id"] not in alive and (
        i.get("state") in ("cancelled", "ended") or i.get("state") == "failed" and i.get("updated_at", "") < day_ago)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(store.archive_reservation, stale))
    return len(done)


def reconcile(now=None, only=None):
    """按标签核对各区域的实例：更新节点状态，发现平台外被终止的节点，补登记遗漏的实例。"""
    now = now or store.now()
    configs = [c for c in store.regions() if c.get("vpc_id")]
    names = [c["region"] for c in configs if not only or c["region"] in only]
    nodes = {n["instance_id"]: n for n in store.nodes()}
    changed = []

    def fetch(name):
        ec2 = awsx.client("ec2", name, control=True)
        try:
            found, kwargs = [], {"Filters": deployment.filters()}
            while True:
                resp = ec2.describe_instances(**kwargs)
                found += [i for r in resp["Reservations"] for i in r["Instances"] if deployment.mine(i)]
                if not resp.get("NextToken"):
                    break
                kwargs["NextToken"] = resp["NextToken"]
            seen = {i["InstanceId"] for i in found}
            missing = [n["instance_id"] for n in nodes.values()
                       if n["region"] == name and n["state"] != "terminated" and n["instance_id"] not in seen]
            if missing:  # 标签被改掉的实例按 ID 再查一次
                resp = ec2.describe_instances(Filters=[{"Name": "instance-id", "Values": missing[:200]}])
                found += [i for r in resp["Reservations"] for i in r["Instances"]]
            return name, found, ec2
        except (ClientError, BotoCoreError) as err:
            log.warning("reconcile %s failed: %s", name, err)
            return name, None, None

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(fetch, names))
    for name, found, ec2 in results:
        if found is None:
            continue
        current = {i["InstanceId"]: i for i in found}
        claimed = {c["token"] for c in store.region_claims(name)}
        for iid, node in nodes.items():
            if node["region"] != name or node["state"] == "terminated":
                continue
            instance = current.get(iid)
            state = instance["State"]["Name"] if instance else "terminated"
            fields = {"last_checked_at": store.iso()}
            if instance and instance.get("PrivateIpAddress") and instance["PrivateIpAddress"] != node.get("private_ip"):
                fields["private_ip"] = instance["PrivateIpAddress"]
            if state != node["state"]:
                fields["state"] = state
                if state in ("terminated", "shutting-down") and not node.get("terminated_at"):
                    fields["terminated_at"] = store.iso()
                    if not node.get("released_by"):
                        store.event("node", f"{name} 节点 {iid}（{node['instance_type']}）被平台之外的操作终止",
                                    node.get("request_id") or None, name)
                elif state in ("stopped", "stopping"):
                    store.event("node", f"{name} 节点 {iid} 被停止。GPU 容量可能已释放，不一定能再启动",
                                node.get("request_id") or None, name)
                changed.append(iid)
            store.update_node(iid, fields)
        for iid, instance in current.items():
            if iid not in nodes and adopt(name, instance, claimed, ec2, now):
                changed.append(iid)
    return changed


def adopt(name, instance, claimed_tokens, ec2, now):
    """带平台标签却没有记录的实例（例如记录写入失败）：登记下来，避免看不见的费用。"""
    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
    launched = instance.get("LaunchTime")
    if instance["State"]["Name"] in ("terminated", "shutting-down") or not launched:
        return False
    if now - launched.timestamp() < ADOPT_AFTER_SECONDS or tags.get("gpu-hunter:claim") in claimed_tokens:
        return False
    if store.get_node(instance["InstanceId"]):   # 已归档的节点，别覆盖它的记录
        return False
    itype = instance.get("InstanceType", "")
    price = (store.catalog().get(itype, {}).get("prices") or {}).get(name)
    store.put(store.node_item({
        "instance_id": instance["InstanceId"], "instance_type": itype, "region": name,
        "az": instance.get("Placement", {}).get("AvailabilityZone", ""),
        "private_ip": instance.get("PrivateIpAddress", ""), "public_ip": instance.get("PublicIpAddress", ""),
        "subnet_id": instance.get("SubnetId", ""), "vpc_id": instance.get("VpcId", ""),
        "key_name": instance.get("KeyName", ""), "image_id": instance.get("ImageId", ""), "ssh_user": "ubuntu",
        "request_id": tags.get("gpu-hunter:request", ""), "owner": tags.get("gpu-hunter:owner", ""),
        "assignee": "", "note": "补登记", "state": instance["State"]["Name"],
        "launched_at": store.iso(launched.timestamp()), "price_hour": price, "tags": tags}))
    store.event("node", f"{name} 补登记了节点 {instance['InstanceId']}（{itype}）", name=name)
    return True


def refresh_quotas():
    """把各区域的 vCPU 配额存进区域配置，控制台做预检和展示时不用实时查。"""
    codes = sorted({item.get("quota_code") for item in store.catalog().values() if item.get("quota_code")})
    names = [c["region"] for c in store.regions() if c.get("vpc_id")]

    def fetch(name):
        quotas = awsx.client("service-quotas", name, control=True)
        values = {}
        for code in codes:
            try:
                values[code] = int(quotas.get_service_quota(ServiceCode="ec2", QuotaCode=code)["Quota"]["Value"])
            except (ClientError, BotoCoreError) as err:
                log.warning("quota %s %s: %s", name, code, err)
        return name, values

    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, values in pool.map(fetch, names):
            if values:
                store.update(f"REGION#{name}", "CONFIG", {"quotas": values, "quotas_at": store.iso()})
    return len(names)
