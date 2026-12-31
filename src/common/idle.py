"""GPU 闲置检测。启动时装的探针（gpu_probe.sh）每分钟往串口控制台写一行各卡利用率，
这里读 get-console-output 算出每台实例闲置了多久。只做判断和提醒，从不停机或释放。
"""
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from botocore.exceptions import BotoCoreError, ClientError
import awsx
import fleet
import store
log = logging.getLogger(__name__)
# 实例上的 root 可以往串口写任意内容，所以限定每个数的位数和个数
LINE = re.compile(r"GPUH1 t=(\d{10}) (?:(nogpu)|u=(-?\d{1,3}(?:,-?\d{1,3}){0,63}) m=(\d{1,9}(?:,\d{1,9}){0,63}) p=(\d{1,7})) end")
STALE = 900       # 超过 15 分钟没有新数据
WARMUP = 900      # 启动不到 15 分钟还没数据，算等待而不是异常
GAP = 600         # 两条记录相隔超过 10 分钟，中间发生了什么不知道，闲置时间重新计
BUCKET = 300      # 历史曲线每格 5 分钟
KEEP = 72         # 保留 6 小时
DEFAULTS = {"enabled": True, "threshold": 5, "minutes": 60}


def options(settings):
    """SETTINGS.idle 补齐默认值。"""
    conf = dict(DEFAULTS, **(settings.get("idle") or {}))
    return {"enabled": bool(conf["enabled"]), "threshold": int(conf["threshold"]), "minutes": int(conf["minutes"])}


def parse(text):
    """控制台输出里的探针记录，按时间排序。缓冲区开头可能是半行，只认带 end 的完整行。"""
    found = {}
    for stamp, nogpu, util, mem, procs in LINE.findall(text or ""):
        found[int(stamp)] = {"t": int(stamp), "util": None if nogpu else [int(u) for u in util.split(",")],
                             "mem": [] if nogpu else [int(m) for m in mem.split(",")], "procs": int(procs or 0)}
    return [found[t] for t in sorted(found)]


def busy(sample, threshold):
    known = [u for u in sample["util"] if u >= 0]
    return max(known) > threshold if known else sample["procs"] > 0  # 读不到利用率（MIG）时看有没有进程


def evaluate(previous, samples, now, conf, launched):
    """在上次结果上接着处理新记录。控制台缓冲区只有几小时，累计值存在节点记录和它的历史记录里。"""
    prev = previous or {}
    seen = int(prev.get("sample_at") or 0)
    idle_since = int(prev["idle_since"]) if prev.get("idle_since") else None
    last_busy = int(prev["last_busy_at"]) if prev.get("last_busy_at") else None
    history = {int(t): int(u) for t, u in prev.get("history") or []}
    latest = {"util": [int(u) for u in prev.get("util") or []], "mem": [int(m) for m in prev.get("mem") or []],
              "procs": int(prev.get("procs") or 0), "nogpu": bool(prev.get("nogpu"))}
    for sample in samples:
        stamp = sample["t"]
        if stamp <= seen or stamp < launched - 60 or stamp > now + GAP:  # 启动前的旧行和未来时间都不算
            continue
        if seen and stamp - seen > GAP:
            idle_since = None
        seen = stamp
        if sample["util"] is None:
            latest, idle_since = {"util": [], "mem": [], "procs": 0, "nogpu": True}, None
            continue
        latest = {"util": sample["util"], "mem": sample["mem"], "procs": sample["procs"], "nogpu": False}
        known = [u for u in sample["util"] if u >= 0]
        if known:
            slot = stamp - stamp % BUCKET
            history[slot] = max(history.get(slot, 0), max(known))
        if busy(sample, conf["threshold"]):
            idle_since, last_busy = None, stamp
        elif idle_since is None:
            idle_since = stamp
    if not seen:
        state = "waiting" if now - launched < WARMUP else "no_data"
    elif now - seen > STALE:
        state = "no_data"
    elif latest["nogpu"]:
        state = "no_gpu"
    elif idle_since is None:
        state = "busy"
    elif seen - idle_since >= conf["minutes"] * 60:
        state = "idle"
    else:
        state = "quiet"
    result = dict(latest, state=state, sample_at=seen or None, idle_since=idle_since, last_busy_at=last_busy,
                  history=[[t, history[t]] for t in sorted(history)[-KEEP:]], checked_at=store.iso(now))
    if prev.get("alerted"):
        result["alerted"] = int(prev["alerted"])
    return result


def check(nodes, now=None, alert=False):
    """读这些节点的控制台输出，更新节点的 probe 字段。alert=True 时返回这一轮新进入闲置的节点。"""
    now = int(now or store.now())
    conf = options(store.settings())
    running = [n for n in nodes if n["state"] == "running"]
    if not conf["enabled"] or not running:
        return []

    def one(node):
        try:
            ec2 = awsx.client("ec2", node["region"], control=True)
            text = ec2.get_console_output(InstanceId=node["instance_id"], Latest=True).get("Output", "")
        except (ClientError, BotoCoreError) as err:
            log.warning("console output of %s: %s", node["instance_id"], err)
            return None
        try:
            iid = node["instance_id"]
            previous = dict(node.get("probe") or {})
            inline = previous.pop("history", None)   # 早期版本存在节点记录里，这次挪到单独的记录
            before = inline if inline is not None else store.probe_history(iid)
            probe = evaluate(dict(previous, history=before), parse(text), now, conf, fleet.epoch(node["launched_at"]))
            history = probe.pop("history")
            # 每一段闲置只提醒一次
            fresh = alert and probe["state"] == "idle" and probe.get("alerted") != probe["idle_since"]
            if fresh:
                probe["alerted"] = probe["idle_since"]
            if inline is not None or history != [[int(t), int(u)] for t, u in before]:
                store.put_probe_history(iid, history)
            store.update_node(iid, {"probe": probe})
        except Exception:  # noqa: BLE001  一台实例的数据有问题，其他实例照常检查
            log.exception("idle check of %s", node["instance_id"])
            return None
        return dict(node, probe=probe) if fresh else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        return [n for n in pool.map(one, running) if n]
