"""超额实例：多个区域可以同时请求，开出的台数可能超过需求。超出部分按区域权重从低到高列为“超额”，
确认时间（默认 5 分钟）内没在控制台确认保留就自动释放。只处理刚开通的实例：开通超过确认时间的不会再被列为超额。

节点属性 overflow = {state: pending|releasing|kept|released, deadline, reason, at, by, error}
"""
import logging

from botocore.exceptions import BotoCoreError, ClientError

import awsx
import fleet
import reservations
import store

log = logging.getLogger(__name__)
DEFAULT_MINUTES = 5
AUTO = "平台自动（超额超时未确认）"


def window(settings=None):
    settings = store.settings() if settings is None else settings
    return int(settings.get("overflow_confirm_minutes") or DEFAULT_MINUTES) * 60


def state(node):
    return ((node or {}).get("overflow") or {}).get("state", "")


def fresh(node, now, seconds):
    """还没定论的实例：超额待确认的，或开通不超过确认时间且没处理过的。补登记和升级前的节点不算。"""
    if state(node):
        return state(node) == "pending"
    registered = node.get("registered_at")
    return registered is not None and now - int(registered) < seconds


def weight(node):
    return float(node.get("region_weight") or 0)


def _nodes_of(rid, extra_ids):
    # 索引是最终一致的，刚写入的节点靠 extra_ids 补上；逐个强一致读（一个任务的节点不多，角色不需要批量读权限）
    ids = [n["instance_id"] for n in store.nodes() if n.get("request_id") == rid]
    return [n for n in (store.get_node(i) for i in dict.fromkeys(ids + list(extra_ids))) if n]


def evaluate(rid, now=None, extra_ids=()):
    """按当前需求重新划分超额实例，返回本次新列为超额的节点。可以重复调用。"""
    now = now or store.now()
    meta = store.get_request(rid) if rid else None
    if not meta:
        return []
    seconds = window()
    live = [n for n in _nodes_of(rid, extra_ids) if n["state"] not in fleet.GONE and state(n) != "releasing"]
    marked = []
    for itype in sorted({n["instance_type"] for n in live}):
        group = [n for n in live if n["instance_type"] == itype]
        undecided = [n for n in group if fresh(n, now, seconds)]
        settled = [n for n in group if not fresh(n, now, seconds)]
        # 用户确认保留的是额外多要的一台，不占需求名额
        allowed = int(meta["need"].get(itype, 0)) + sum(1 for n in group if state(n) == "kept")
        keep = max(0, allowed - len(settled))
        # 权重高的优先保留；权重相同时先开通的优先
        undecided.sort(key=lambda n: (-weight(n), int(n.get("registered_at") or 0), n["instance_id"]))
        for node in undecided[:keep]:
            if state(node) == "pending" and store.set_overflow(node["instance_id"], None, "pending"):
                node.pop("overflow")
        kept = settled + undecided[:keep]
        for node in undecided[keep:]:
            if state(node) == "pending":
                continue
            value = {"state": "pending", "deadline": now + seconds, "at": store.iso(now),
                     "reason": _reason(meta, itype, node, kept, len(group))}
            if store.set_overflow(node["instance_id"], value, None):
                node["overflow"] = value
                marked.append(node)
                store.event("info", f"{node['region']} {itype} {node['instance_id']} 超出需求，"
                                    f"{seconds // 60} 分钟内未确认保留将自动释放", rid, node["region"])
    return marked


def _reason(meta, itype, node, kept, total):
    others = "、".join(sorted({f"{k['region']}（权重 {weight(k):.2f}）" for k in kept})) or "已有实例"
    if any(weight(k) < weight(node) for k in kept):
        rule = "超过确认时间或已确认的实例不回收"
    elif any(weight(k) == weight(node) for k in kept):
        rule = "权重相同时先开通的优先保留"
    else:
        rule = "权重低的区域先释放"
    return (f"超出需求：任务 {meta['request_id']} 需要 {itype} {int(meta['need'].get(itype, 0))} 台，实际开出 {total} 台。"
            f"保留 {others}；本实例在 {node['region']}（权重 {weight(node):.2f}），{rule}，列为超额")


def confirm(iid, actor):
    """控制台点“确认保留”。返回是否确认成功（已在释放中则不行）。"""
    node = store.get_node(iid)
    if state(node) != "pending":
        return False
    kept = dict(node["overflow"], state="kept", by=actor, confirmed_at=store.iso())
    if not store.set_overflow(iid, kept, "pending"):
        return False
    if node.get("request_id"):
        store.event("info", f"{actor} 确认保留超额实例 {iid}", node["request_id"], node["region"])
    return True


def mark_released(node):
    """超额实例已经终止：记下状态，并从任务的“已开通”里减掉。"""
    iid = node["instance_id"]
    store.update_node(iid, {"overflow": dict(node.get("overflow") or {}, state="released")})
    if node.get("request_id"):
        store.release_held(node["request_id"], node["instance_type"])


def release_due(now=None):
    """释放超过确认时间的超额实例，返回已释放的节点。"""
    now = now or store.now()

    def due(node):
        return state(node) == "pending" and int(node["overflow"]["deadline"]) <= now and node["state"] not in fleet.GONE

    found = [n for n in store.nodes() if due(n)]
    for rid in sorted({n.get("request_id") for n in found if n.get("request_id")}):
        evaluate(rid, now)  # 需求或实例可能变了，先重新划分
    released = []
    for iid in [n["instance_id"] for n in found]:
        node = store.get_node(iid)
        if not node or not due(node):
            continue
        if not store.set_overflow(iid, dict(node["overflow"], state="releasing"), "pending"):
            continue  # 刚被确认保留
        try:
            awsx.client("ec2", node["region"], control=True).terminate_instances(InstanceIds=[iid])
        except (ClientError, BotoCoreError) as err:
            code = err.response["Error"]["Code"] if isinstance(err, ClientError) else type(err).__name__
            if code != "InvalidInstanceID.NotFound":
                # 下一分钟再试；同一个错误只记一次事件，免得反复发通知
                store.set_overflow(iid, dict(node["overflow"], state="pending", error=code), "releasing")
                if node["overflow"].get("error") != code:
                    store.event("error", f"{node['region']} 超额实例 {iid} 释放失败：{code}",
                                node.get("request_id"), node["region"])
                continue
        stamp = store.iso()
        store.update_node(iid, {"state": "shutting-down", "released_by": AUTO, "released_at": stamp,
                                "terminated_at": stamp})
        mark_released(node)
        reservations.cancel(iid, AUTO)  # 有容量预留的话一起取消，否则继续计费
        if node.get("request_id"):
            store.event("info", f"{node['region']} 超额实例 {iid}（{node['instance_type']}）超时未确认，已释放",
                        node["request_id"], node["region"])
        released.append(node)
    return released


def sweep(now=None):
    """定时任务：补划分（变更流漏掉时），再释放超时的。返回（本次新列为超额的, 已释放的）。"""
    now = now or store.now()
    seconds = window()
    recent = {n.get("request_id") for n in store.nodes() if n["state"] not in fleet.GONE and fresh(n, now, seconds)}
    marked = [n for rid in sorted(r for r in recent if r) for n in evaluate(rid, now)]
    return marked, release_due(now)
