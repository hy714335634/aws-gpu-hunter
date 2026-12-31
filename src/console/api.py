"""控制台接口。server.py 完成认证后调用 route()。页面关掉不影响申请：这里只读写状态表，
实际请求由区域循环完成，调度和通知由控制器完成。
"""
import fnmatch
import json
import logging
import os
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from botocore.exceptions import BotoCoreError, ClientError

import awsx
import catalog as catalogs
import configio
import deployment
import fleet
import idle
import overflow
import reservations
import store
import templates

log = logging.getLogger("api")
STATUSES = ("running", "paused", "satisfied", "cancelled", "expired")
PRIORITIES = (1, 2, 3)
LAUNCHABLE = ("g*.*", "p*.*", "trn*.*", "inf*.*", "dl*.*")   # IAM 默认放行的机型，写法同 StringLike，和 deploy/lib.sh 一致
INSTANCE_ID = re.compile(r"^i-[0-9a-f]{8,17}$")
_session = {"connected": False, "identity": None, "checks": [], "mode": "local"}
_cache, _cache_lock, _gates = {}, threading.Lock(), {}
_generation = 0
_created = {}                 # 任务 ID → 创建时间（不会变）
_seen, _keepalive = [0.0], []
KEEPALIVE_SECONDS = 40        # 空闲的连接会被断开，重新握手要多花一秒左右；0 表示不保活
TEMPLATE_STALE = 600          # 启动模板清单超过这么久，先用旧的，后台更新
# 列表默认只给最近这么多条历史，可以一次取全（?all=1）；有更早的没给时，返回的 truncated 是给了多少条，页面据此说明。
# 进行中和暂停的任务、未终止的节点总是全给
REQUEST_HISTORY, NODE_HISTORY, EVENT_HISTORY, AUDIT_HISTORY = 200, 2000, 100, 200
TOPIC_COUNTS = 100            # 通知主题全部列出，订阅数只查这么多个
IMAGE_LOOKUPS = 20            # 模板版本里最多查这么多个不同镜像的名称
_background = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bg")
READERS = 12
_readers = ThreadPoolExecutor(max_workers=READERS, thread_name_prefix="read")


class Bad(Exception):
    def __init__(self, message, status=400, detail=None):
        super().__init__(message)
        self.status, self.detail = status, detail


# ---------------------------------------------------------------- 连接
def set_mode(mode):
    _session["mode"] = mode


def connect(profile=None, role=None):
    """用某个 profile（云上是实例角色）连接平台并逐项检查。任何一项失败都如实返回。
    本机运行时只在扮演操作员角色之后才发请求，不用 profile 自身的权限操作任何资源。"""
    _session["connected"] = False   # 切换期间拒绝其他请求
    local = _session["mode"] == "local"
    checks, identity, base = [], None, None

    def check(name, fn):
        try:
            detail = fn()
            checks.append({"name": name, "ok": True, "detail": detail or ""})
            return True
        except ClientError as err:
            checks.append({"name": name, "ok": False, "detail": err.response["Error"]["Code"] + ": " +
                           err.response["Error"].get("Message", "")[:200]})
        except (BotoCoreError, Bad, OSError, ValueError) as err:
            checks.append({"name": name, "ok": False, "detail": str(err)[:300]})
        return False

    def who():
        nonlocal identity
        out = awsx.source_identity(profile)
        identity = {"account": out["Account"], "arn": out["Arn"]}
        return out["Arn"]

    def operator_role():
        nonlocal base
        operator = f"{deployment.prefix()}-operator-role"
        if f":assumed-role/{operator}/" in identity["arn"]:
            awsx.configure(profile=profile, role=role)
            return "当前凭证就是操作员角色"
        account = os.environ.get("GPU_HUNTER_ACCOUNT") or identity["account"]
        base = f"arn:aws:iam::{account}:role/{operator}"
        awsx.configure(profile=profile, role=role, base=base)
        try:
            awsx.client("sts", awsx.TABLE_REGION).get_caller_identity()
        except (BotoCoreError, ClientError) as err:
            code = err.response["Error"]["Code"] if isinstance(err, ClientError) else type(err).__name__
            raise Bad(f"不能扮演 {base}（{code}）。把您的 IAM 角色或用户写进 deploy/config.env 的 "
                      "CONSOLE_OPERATOR_ARNS，再运行 ./deploy/01-iam.sh --apply")
        return base

    connected = check("凭证", who)
    if connected and local:
        connected = check("操作员角色", operator_role)
    elif connected:
        awsx.configure(profile=profile, role=role)
    settings = {}

    def table():
        nonlocal settings
        settings = store.settings()
        if not settings:
            raise Bad("表里还没有配置，先运行 deploy/deploy.sh --apply")
        return f"{store.table_name()}（{awsx.TABLE_REGION}）"

    connected = connected and check("状态表", table)
    if connected:
        role = role or settings.get("control_role_arn")
        awsx.configure(profile=profile, role=role, base=base)

        def control():
            if not role:
                return "没有单独的角色，直接用当前凭证"
            client = awsx.client("sts", awsx.TABLE_REGION, control=True)
            return client.get_caller_identity()["Arn"]

        check("EC2 操作角色", control)

        def engine():
            seen = int(settings.get("watchdog_at") or 0)
            if not seen:
                raise Bad("控制器还没有运行过，检查 deploy/02-control.sh")
            age = store.now() - seen
            if age > 180:
                raise Bad(f"控制器已经 {age // 60} 分钟没有运行，定时任务可能被停用了")
            return f"控制器 {age} 秒前运行过"

        check("自动调度", engine)

        def deployed():
            found = [c for c in store.regions() if c.get("state_machine_arn")]
            if not found:
                raise Bad("没有部署任何区域，运行 deploy/deploy.sh --apply")
            return f"{len(found)} 个区域可申请"

        check("区域部署", deployed)
    invalidate()
    _session.update(connected=connected, identity=identity, checks=checks)
    if connected:
        _seen[0] = time.time()
        warm_up()
        start_keepalive()
    return session_view()


def session_view():
    import boto3
    local = _session["mode"] == "local"
    return {"mode": _session["mode"], "connected": _session["connected"], "profile": awsx.profile(),
            "profiles": sorted(boto3.session.Session().available_profiles) if local else [],
            "identity": _session["identity"], "checks": _session["checks"], "region": awsx.TABLE_REGION}


# ---------------------------------------------------------------- 缓存（多人轮询时少读表）
def cached(name, load, ttl=3):
    """ttl 秒内复用。同一份数据同时只读一次；读的过程中有写入，结果不缓存；换了连接的旧数据不用。"""
    with _cache_lock:
        gate = _gates.setdefault(name, threading.Lock())
    with gate:
        source = awsx.generation()
        with _cache_lock:
            hit, writes = _cache.get(name), _generation
        if hit and hit[2] == source and time.time() - hit[0] < ttl:
            return hit[1]
        value = load()
        with _cache_lock:
            if writes == _generation:
                _cache[name] = (time.time(), value, source)
        return value


def invalidate(listings=True):
    """有写入后丢掉缓存。过去小时的统计和控制台无关，不丢；listings=False 时 EC2、SNS 的清单也保留（读一遍要跨区域）。"""
    global _generation
    with _cache_lock:
        _generation += 1
        for name in [n for n in _cache if not n.startswith("stats:") and (listings or not n.startswith("aws:"))]:
            del _cache[name]


def each(items, fn):
    """对每一项并行执行 fn（逐台读写用），返回结果顺序和 items 一致。"""
    return gather(*[lambda item=item: fn(item) for item in items]) if items else []


def gather(*loaders):
    """互不依赖的读取同时做。访问表一次要跨区域往返一次，串着读时间会叠起来。"""
    if threading.current_thread().name.startswith("read"):
        return [load() for load in loaders]   # 已经在读取线程里，再排队可能互相等
    futures = [_readers.submit(load) for load in loaders]
    return [f.result() for f in futures]


def warm_up():
    """读取线程各自建 DynamoDB 客户端和 TLS 连接要一两秒，连上后先在后台做掉。"""
    for _ in range(READERS):
        _readers.submit(store.get, "SETTINGS", "GLOBAL", False)
    store.warm()   # 并行按键读写用的是另一组线程


def start_keepalive():
    """有人在用控制台时，隔一会儿让各线程读一次，保持连接。"""
    if KEEPALIVE_SECONDS <= 0 or _keepalive:
        return

    def loop():
        while True:
            time.sleep(KEEPALIVE_SECONDS)
            if _session["connected"] and time.time() - _seen[0] < 1800:
                warm_up()

    thread = threading.Thread(target=loop, name="keepalive", daemon=True)
    _keepalive.append(thread)
    thread.start()


def regions_():
    return cached("regions", lambda: {c["region"]: c for c in store.regions()}, ttl=10)


def catalog_():
    return cached("catalog", store.catalog, ttl=60)


def settings_():
    return cached("settings", store.settings)


def nodes_():
    """未归档的节点。轮询只读这些，历史再多也不变慢。"""
    return cached("nodes", store.nodes)


def gone_(since=None, limit=None, ttl=30):
    """归档节点很少变化，缓存久一些；控制台里的写入照样让它失效。"""
    return cached(f"gone:{since or 'all'}:{limit or 'all'}", lambda: store.gone_nodes(since=since, limit=limit), ttl=ttl)


def recent_gone_():
    """最近 24 小时内终止的归档节点，算费用用。起点按整点取，缓存键稳定。"""
    return gone_(since=store.iso((store.now() - 86400) // 3600 * 3600))


def done_reservations_():
    return cached("resv-done", lambda: {r["instance_id"]: r for r in store.done_reservations()}, ttl=30)


def stats_past_():
    hour = store.stats_hour()
    with _cache_lock:   # 换了小时，旧的缓存不再用
        for name in [n for n in _cache if n.startswith("stats:past:") and not n.endswith(hour)]:
            del _cache[name]
            _gates.pop(name, None)
    return cached("stats:past:" + hour, lambda: store.stats_before(hour), ttl=600)


def stats_now_():
    return cached("stats-now", lambda: store.stats_of_hour(store.stats_hour()), ttl=8)


def events_():
    return cached("events", lambda: store.recent_events(30))


def live_():
    return cached("live", store.live_all, ttl=2)


def reservations_():
    """实例 ID → 该节点最近一次容量预留。"""
    return cached("reservations", lambda: {r["instance_id"]: r for r in store.reservations()})


def paused_():
    return cached("paused", store.paused_requests, ttl=30)


def requests_(everything=False):
    """任务列表：进行中和暂停的全部给，已结束的默认只给最近的。返回 (任务, truncated)。"""
    recent, active, older = gather(
        lambda: cached("requests", lambda: store.done_requests(REQUEST_HISTORY + 1), ttl=2), active_,
        (lambda: cached("requests:all", store.done_requests, ttl=30)) if everything else paused_)
    truncated = 0 if everything or len(recent) <= REQUEST_HISTORY else REQUEST_HISTORY
    merged = {r["request_id"]: r for r in older + recent[:REQUEST_HISTORY] + active}   # 重复的以后面（读得更勤）的为准
    return _remember(sorted(merged.values(), key=lambda r: r["created_at"], reverse=True)), truncated


def active_():
    """运行中的任务。总览、顶栏和任务详情只需要这些。"""
    return cached("active", lambda: _remember(store.active_requests()), ttl=2)


def _remember(requests):
    _created.update((r["request_id"], r["created_at"]) for r in requests)
    return requests


# ---------------------------------------------------------------- 小工具
def wants_all(query):
    return (query.get("all") or [""])[0] == "1"


def clean(item):
    return {k: v for k, v in item.items() if k not in ("pk", "sk", "gsi1pk", "gsi1sk", "ttl")}


def jsonable(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, set):
        return sorted(value)
    return str(value)


def as_int(value, low, high, name):
    try:
        number = int(value)
        if isinstance(value, bool) or number != float(value):
            raise ValueError
    except (TypeError, ValueError):
        raise Bad(f"{name} 必须是整数")
    if not low <= number <= high:
        raise Bad(f"{name} 必须在 {low} 到 {high} 之间")
    return number


def as_price(value):
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise Bad("单价上限必须是数字")
    if not 0 < number < 10000:
        raise Bad("单价上限不合理")
    return store.num(number)


def as_tags(value):
    if value in (None, ""):
        return {}
    check = configio.Check()
    check.tags("tags", value)
    if check.errors:
        raise Bad(check.errors[0])
    return value


def region_names(value, configs):
    if value in (None, [], "*", ["*"]):
        return ["*"]
    if not isinstance(value, list) or not all(isinstance(r, str) for r in value):
        raise Bad("regions 必须是区域代码列表")
    unknown = sorted(set(value) - set(configs))
    if unknown:
        raise Bad("这些区域没有部署: " + ", ".join(unknown))
    return sorted(set(value))


def used_vcpus(nodes, catalog):
    used = {}
    for node in nodes:
        if node["state"] in ("terminated", "stopped"):
            continue
        item = catalog.get(node["instance_type"], {})
        key = (node["region"], item.get("quota_code", ""))
        used[key] = used.get(key, 0) + int(item.get("vcpus", 0))
    return used


def eligibility(need, allowed, cap, configs, catalog, used=None):
    """每个区域能不能为这个需求出力，以及原因。"""
    used = used or {}
    result = []
    for name, config in sorted(configs.items()):
        if "*" not in allowed and name not in allowed:
            continue
        types, issues = {}, []
        if not config.get("enabled", True):
            issues.append("区域已停用")
        if not config.get("state_machine_arn"):
            issues.append("区域还没部署")
        if not (config.get("template") or {}).get("id"):
            issues.append("没有启动模板")
        for itype in need:
            item = catalog.get(itype, {})
            azs = (item.get("offered") or {}).get(name) or []
            price = (item.get("prices") or {}).get(name)
            entry = {"offered": len(azs), "price": price, "ok": False, "why": ""}
            quota = (config.get("quotas") or {}).get(item.get("quota_code"))
            vcpus = int(item.get("vcpus") or 0)
            if quota is not None and vcpus:
                entry["quota_fits"] = max(0, (int(quota) - used.get((name, item.get("quota_code")), 0)) // vcpus)
            if not azs:
                entry["why"] = "无此机型"
            elif not item.get("enabled", True):
                entry["why"] = "机型已停用"
            elif cap is not None and (price is None or price > cap):
                entry["why"] = "超过单价上限"
            elif not {s["az_id"] for s in config.get("subnets", [])} & set(azs):
                entry["why"] = "该可用区没有子网"
            elif entry.get("quota_fits") == 0:
                entry["why"] = "配额不足"
            else:
                entry["ok"] = True
            types[itype] = entry
        ok = not issues and any(t["ok"] for t in types.values())
        if not any(t["offered"] for t in types.values()) and not issues:
            continue  # 根本不卖这些机型的区域不列出来
        result.append({"region": name, "ok": ok, "issues": issues, "types": types})
    return result


def queue_positions(requests):
    """同一机型前面还有几个任务在申请（优先级高的和提交早的在前）。"""
    active = sorted((r for r in requests if r["status"] == "running"),
                    key=lambda r: (int(r.get("priority", 2)), r["created_at"], r["request_id"]))
    ahead, seen = {}, []
    for request in active:
        rid, mine = request["request_id"], set(request.get("regions") or ["*"])
        for itype, need in request["need"].items():
            if request["held"].get(itype, 0) >= need:
                continue
            count = sum(1 for t, regions in seen if t == itype and ("*" in regions or "*" in mine or regions & mine))
            ahead.setdefault(rid, {})[itype] = count
        seen += [(t, mine) for t, n in request["need"].items() if request["held"].get(t, 0) < n]
    return ahead


def request_view(request, queue=None):
    item = clean(request)
    item["extra"] = {t: max(0, int(item["held"].get(t, 0)) - int(n)) for t, n in item["need"].items()}
    item["in_flight"] = {t: max(0, int(n) - int(item["held"].get(t, 0)) - int(item["remaining"].get(t, 0)))
                         for t, n in item["need"].items()}
    item["ahead"] = (queue or {}).get(item["request_id"], {})
    return item


def node_view(node, catalog, now):
    item = clean(node)
    if item.get("probe"):   # 利用率历史只在节点详情里给
        item["probe"] = {k: v for k, v in item["probe"].items() if k != "history"}
    hours = fleet.node_hours(item, now)
    spec = catalog.get(item["instance_type"], {})
    item.update(hours=round(hours, 3), cost=round(hours * float(item.get("price_hour") or 0), 2),
                gpu=f"{spec['gpu_count']}×{spec.get('gpu_name', '')}" if spec.get("gpu_count") else "",
                vcpus=spec.get("vcpus", 0))
    return item


def live_view(live, now):
    if not live:
        return {"running": False, "state": "idle", "types": {}}
    running = int(live.get("lease_until") or 0) > now
    return {"running": running, "state": live.get("state", "idle") if running or live.get("state") == "start_error"
            else "idle", "types": live.get("types") or {}, "queue": live.get("queue", 0),
            "last_tick_at": live.get("last_tick_at"), "next_tick_at": live.get("next_tick_at"),
            "error": live.get("error")}


# ---------------------------------------------------------------- 总览
def overview(query):
    now = store.now()
    configs, catalog, lives, current, archived, requests, past, this_hour, settings, held, events = gather(
        regions_, catalog_, live_, nodes_, recent_gone_, active_, stats_past_, stats_now_, settings_, reservations_, events_)
    stats = past + this_hour
    seen = {n["instance_id"] for n in current}
    nodes = [node_view(n, catalog, now) for n in current + [n for n in archived if n["instance_id"] not in seen]]
    alive = [n for n in nodes if n["state"] not in fleet.GONE]
    spend = 0.0
    for node in nodes:
        end = fleet.epoch(node["terminated_at"]) if node.get("terminated_at") else now
        start = max(fleet.epoch(node["launched_at"]), now - 86400)
        spend += max(0, end - start) / 3600 * float(node.get("price_hour") or 0)
    series, totals = {}, {"attempts": 0, "launched": 0, "no_capacity": 0, "throttled": 0}
    for row in stats:
        hour, region = row["sk"].split("#", 1)
        for key, value in row.items():
            if "|" not in key:
                continue
            itype, metric = key.split("|", 1)
            bucket = series.setdefault(hour, {}).setdefault(itype, {})
            bucket[metric] = bucket.get(metric, 0) + int(value)
            if metric in totals:
                totals[metric] += int(value)
    hours = [store.stats_hour(now - i * 3600) for i in range(23, -1, -1)]
    types = sorted(t for t, i in catalog.items() if i.get("enabled", True))
    per_cell = {}
    for node in alive:
        key = (node["region"], node["instance_type"])
        per_cell[key] = per_cell.get(key, 0) + 1
    matrix = []
    # 还有任务缺（或正在开）某机型的区域，才标“申请中”
    open_requests = [r for r in requests if r["status"] == "running"]
    for name, config in sorted(configs.items()):
        cells = {}
        live = live_view(lives.get(name), now)
        for itype in types:
            item = catalog[itype]
            azs = (item.get("offered") or {}).get(name) or []
            last = live["types"].get(itype) or {}
            cells[itype] = {"offered": len(azs), "price": (item.get("prices") or {}).get(name),
                            "weight": (config.get("weights") or {}).get(itype, 0), "nodes": per_cell.get((name, itype), 0),
                            "state": last.get("state", ""), "code": last.get("code", ""), "at": last.get("at", ""),
                            "wanted": any((r["remaining"].get(itype, 0) or r["held"].get(itype, 0))
                                          and (r["regions"][0] == "*" or name in r["regions"]) for r in open_requests)}
        if config.get("state_machine_arn") or any(c["offered"] for c in cells.values()):
            matrix.append({"region": name, "enabled": config.get("enabled", True),
                           "deployed": bool(config.get("state_machine_arn")), "live": live, "types": cells})
    problems, grouped = [], {}
    hunting = any(r["status"] == "running" for r in requests)  # 没有任务时，循环里残留的旧结果不算问题
    for row in matrix:
        live = row["live"]
        if live["state"] == "start_error":
            problems.append({"level": "error", "text": f"{row['region']} 区域循环启动失败：{live.get('error')}"})
        for itype, info in live["types"].items():
            if hunting and live["running"] and info.get("state") in ("quota", "error"):
                grouped.setdefault((row["region"], info["state"], info.get("code")), []).append(itype)
    for (region, state, code), found in grouped.items():
        quota = state == "quota"
        problems.append({"level": "warn" if quota else "error",
                         "text": f"{region} {'配额不足' if quota else '配置或权限错误'}：{'、'.join(sorted(found))}（{code}）",
                         "href": "#/quotas" if quota else "#/templates", "link": "去申请" if quota else "检查模板"})
    for request in requests:
        if request["status"] != "running":
            continue
        short = {t: n for t, n in request["need"].items() if request["held"].get(t, 0) < n}
        if short and not any(r["ok"] for r in eligibility(short, request.get("regions") or ["*"],
                                                         request.get("max_price"), configs, catalog)):
            problems.append({"level": "error", "request_id": request["request_id"],
                             "text": f"任务 {request['request_id']} 当前没有任何区域可申请（请检查区域、机型、单价上限和配额）"})
    conf = idle.options(settings)
    reserved = [r for r in held.values() if r.get("state") == "active"]
    unused = [r for r in reserved if not r.get("in_use")]
    for item in unused:
        problems.append({"level": "error", "text": f"容量预留 {item.get('reservation_id', '')}（{item['instance_type']}，"
                         f"{item['region']}）空置，仍在计费", "href": "#/nodes/reserved", "link": "处理"})
    for item in held.values():
        if item.get("state") == "failed" and item.get("updated_at", "") >= store.iso(now - 86400):
            problems.append({"level": "warn", "text": f"{item['instance_id']} 容量预留失败：{item.get('message', '')}",
                             "href": "#/nodes", "link": "查看"})
    idling = [n for n in alive if n["state"] == "running" and (n.get("probe") or {}).get("state") == "idle"]
    idle_hourly = round(sum(float(n.get("price_hour") or 0) for n in idling), 2)
    if idling and conf["enabled"]:
        problems.append({"level": "warn", "text": f"{len(idling)} 台实例 GPU 闲置超过 {conf['minutes']} 分钟，"
                         f"合计 ${idle_hourly:.2f}/小时", "href": "#/nodes/idle", "link": "查看"})
    age = now - int(settings.get("watchdog_at") or 0)
    failed = settings.get("notify_error")
    if failed:
        problems.append({"level": "error", "text": f"通知发不出去（{failed['code']}）：{failed['topic_arn']}",
                         "href": "#/settings", "link": "换主题"})
    extra = [n for n in alive if overflow.state(n) == "pending"]
    if extra:
        first = max(0, min(int(n["overflow"]["deadline"]) for n in extra) - now)
        problems.insert(0, {"level": "warn", "text": f"{len(extra)} 台超出需求的实例待确认，最早 {max(1, round(first / 60))} 分钟后自动释放",
                            "href": "#/nodes/extra", "link": "去确认"})
    if settings and age > 180:
        problems.insert(0, {"level": "error", "text": "控制器超过 3 分钟没有运行，自动调度和通知可能已停止"})
    running = [r for r in requests if r["status"] == "running"]
    return {
        "now": store.iso(now), "types": types,
        "kpi": {"nodes": len(alive), "vcpus": sum(n["vcpus"] for n in alive),
                "hourly": round(sum(float(n.get("price_hour") or 0) for n in alive), 2), "spend_24h": round(spend, 2),
                "active": len(running), "waiting": int(sum(sum(max(0, v) for v in r["remaining"].values()) for r in running)),
                "loops": sum(1 for r in matrix if r["live"]["running"]), "attempts_24h": totals["attempts"],
                "launched_24h": totals["launched"], "throttled_24h": totals["throttled"], "watchdog_age": age,
                "idle": len(idling) if conf["enabled"] else None, "idle_hourly": idle_hourly,
                "reserved": len(reserved), "reserved_unused": len(unused)},
        "series": [{"hour": h, "types": series.get(h, {})} for h in hours],
        "matrix": matrix, "problems": problems,
        "requests": [request_view(r, queue_positions(requests)) for r in running][:20],
        "events": [clean(e) for e in events],
    }


def summary(query):
    """顶栏用的几个数，任何页面都在轮询。"""
    nodes, running, settings = gather(nodes_, active_, settings_)
    alive = [n for n in nodes if n["state"] not in fleet.GONE]
    return {"nodes": len(alive), "hourly": round(sum(float(n.get("price_hour") or 0) for n in alive), 2),
            "active": len(running), "watchdog_age": store.now() - int(settings.get("watchdog_at") or 0)}


# ---------------------------------------------------------------- 任务
def list_requests(query):
    requests, truncated = requests_(wants_all(query))
    queue = queue_positions(requests)
    return {"requests": [request_view(r, queue) for r in requests], "truncated": truncated}


def preflight(body):
    configs, catalog, settings, nodes = gather(regions_, catalog_, settings_, nodes_)
    need = need_from(body.get("items"), catalog, settings)
    allowed = region_names(body.get("regions"), configs)
    result = eligibility(need, allowed, as_price(body.get("max_price")), configs, catalog,
                         used_vcpus(nodes, catalog))
    hourly = {}
    for itype in need:
        prices = [r["types"][itype]["price"] for r in result if r["ok"] and r["types"][itype]["ok"]
                  and r["types"][itype]["price"] is not None]
        if prices:
            hourly[itype] = [float(min(prices)), float(max(prices))]
    uncovered = [t for t in need if not any(r["ok"] and r["types"][t]["ok"] for r in result)]
    return {"regions": result, "usable": sum(1 for r in result if r["ok"]), "uncovered": uncovered, "price": hourly}


def need_from(items, catalog, settings):
    limit = int(settings.get("max_count_per_type") or 8)
    if not isinstance(items, dict):
        raise Bad("至少填一个机型的台数")
    unknown = sorted(t for t in items if t not in catalog or not catalog[t].get("enabled", True))
    if unknown:
        raise Bad("机型不在目录里或已停用: " + ", ".join(unknown))
    need = {t: as_int(n, 0, limit, f"{t} 台数") for t, n in items.items()}
    need = {t: n for t, n in need.items() if n > 0}
    if not need:
        raise Bad("至少填一个机型的台数")
    return need


def create_request(body, actor):
    owner = str(body.get("owner") or "").strip()
    if not 1 <= len(owner) <= 64:
        raise Bad("请填写申请人（64 字以内）")
    title = str(body.get("title") or "").strip()[:80]
    configs, catalog, settings = gather(regions_, catalog_, settings_)
    need = need_from(body.get("items"), catalog, settings)
    allowed = region_names(body.get("regions"), configs)
    priority = as_int(body.get("priority", 2), 1, 3, "优先级")
    cap = as_price(body.get("max_price"))
    check = eligibility(need, allowed, cap, configs, catalog)
    uncovered = [t for t in need if not any(r["ok"] and r["types"][t]["ok"] for r in check)]
    if uncovered:
        raise Bad("当前没有可申请以下机型的区域：" + ", ".join(uncovered) + "（区域、单价上限、子网或配额的限制）", 409)
    hours = body.get("expire_hours", settings.get("default_expire_hours", 0))
    hours = as_int(hours or 0, 0, 24 * 30, "有效期小时数")
    rid = f"r{time.strftime('%m%d%H%M%S', time.gmtime())}-{secrets.token_hex(3)}"
    created = store.iso_ms()
    item = {"request_id": rid, "owner": owner, "title": title, "status": "running", "priority": priority,
            "need": need, "remaining": dict(need), "held": {t: 0 for t in need}, "regions": allowed,
            "tags": as_tags(body.get("tags")), "created_at": created, "updated_at": created, "created_by": actor}
    if cap is not None:
        item["max_price"] = cap
    if hours:
        item["expires_at"] = store.now() + hours * 3600
    if body.get("interval_seconds") not in (None, ""):
        item["interval_seconds"] = as_int(body["interval_seconds"], 1, 600, "间隔秒数")
    if body.get("key_name"):
        item["key_name"] = str(body["key_name"])[:255]
    store.create_request(item)
    gather(lambda: store.kick("dispatch", request_id=rid),
           lambda: store.audit(actor, "提交任务", rid, ", ".join(f"{t}×{n}" for t, n in need.items())))
    return {"request_id": rid, "regions": sum(1 for r in check if r["ok"])}


def get_meta(rid):
    meta = store.get_request(rid)
    if not meta:
        raise Bad("任务不存在", 404)
    return meta


def request_detail(rid, query=None):
    everything = wants_all(query or {})
    created = _created.get(rid) or get_meta(rid)["created_at"]
    meta, configs, catalog, lives, regional, current, archived, requests, events = gather(
        lambda: get_meta(rid), regions_, catalog_, live_, lambda: store.query(store.req_pk(rid), prefix="RGN#"),
        nodes_, lambda: gone_(since=created[:19]), active_,
        lambda: store.request_events(rid, limit=None if everything else EVENT_HISTORY + 1))
    now = store.now()
    mine = {i["region"]: i for i in regional}
    allowed = meta.get("regions") or ["*"]
    rows = []
    for entry in eligibility(meta["need"], allowed, meta.get("max_price"), configs, catalog):
        name = entry["region"]
        own = mine.get(name, {})
        rows.append(dict(entry, live=live_view(lives.get(name), now), attempts=own.get("attempts", 0),
                         last_code=own.get("last_code", ""), last_message=own.get("last_message", ""),
                         last_at=own.get("last_at", "")))
    seen = {n["instance_id"] for n in current}
    nodes = [node_view(n, catalog, now) for n in current + [n for n in archived if n["instance_id"] not in seen]
             if n.get("request_id") == rid]
    queue = queue_positions(requests)
    truncated = 0 if everything or len(events) <= EVENT_HISTORY else EVENT_HISTORY
    return {"request": request_view(meta, queue), "regions": rows, "nodes": nodes, "truncated": truncated,
            "events": [clean(e) for e in events[:truncated or None]], "now": store.iso(now)}


def update_request(rid, body, actor):
    meta, configs, catalog, settings = gather(lambda: get_meta(rid), regions_, catalog_, settings_)
    if meta["status"] not in ("running", "paused", "satisfied"):
        raise Bad("已取消或过期的任务不能修改", 409)
    fields, notes = {}, []
    if "title" in body:
        fields["title"] = str(body["title"] or "")[:80]
    if "priority" in body:
        fields["priority"] = as_int(body["priority"], 1, 3, "优先级")
        notes.append(f"优先级 {fields['priority']}")
    if "interval_seconds" in body:
        value = body["interval_seconds"]
        fields["interval_seconds"] = None if value in (None, "") else as_int(value, 1, 600, "间隔秒数")
    if "regions" in body:
        fields["regions"] = region_names(body["regions"], configs)
        notes.append("区域 " + ",".join(fields["regions"]))
    if "max_price" in body:
        fields["max_price"] = as_price(body["max_price"])
    if "expire_hours" in body:
        hours = as_int(body["expire_hours"] or 0, 0, 24 * 30, "有效期小时数")
        fields["expires_at"] = store.now() + hours * 3600 if hours else None
    if fields:
        store.update(store.req_pk(rid), "META", dict(fields, updated_at=store.iso()), must_exist=True)
    reopened = False
    if "need" in body:
        if not isinstance(body["need"], dict):
            raise Bad("need 必须是 机型→台数")
        limit = int(settings.get("max_count_per_type") or 8)
        for itype, value in body["need"].items():
            if itype not in catalog:
                raise Bad(f"机型不在目录里: {itype}")
            count = as_int(value, 0, limit, f"{itype} 台数")
            if itype not in meta["need"]:
                if count and not store.add_need_type(rid, itype, count):
                    raise Bad("任务刚刚变化过，请重试", 409)
            elif count != meta["need"][itype]:
                if not store.set_need(rid, itype, count, meta["need"][itype]):
                    held = int(meta["need"][itype]) - int(meta["remaining"].get(itype, 0))
                    raise Bad(f"{itype} 最少 {held} 台（已开通和启动中的不能减）", 409)
            notes.append(f"{itype}→{count}")
        meta = get_meta(rid)
        short = any(meta["held"].get(t, 0) < n for t, n in meta["need"].items())
        if meta["status"] == "satisfied" and short:
            reopened = store.set_status(rid, "running", ("satisfied",)) is not None
        elif meta["status"] == "running" and not short:
            store.try_satisfy(rid)
        overflow.evaluate(rid)  # 追加台数后，原先超额的可能变成需要的
    updated = gather(lambda: get_meta(rid), lambda: store.kick("dispatch", request_id=rid),
                     lambda: store.audit(actor, "修改任务", rid, "; ".join(notes)))[0]
    return {"request": request_view(updated), "reopened": reopened}


def set_state(rid, action, actor):
    if action == "pause":
        updated = store.set_status(rid, "paused", ("running",))
        error = "只有运行中的任务可以暂停"
    elif action == "resume":
        meta = get_meta(rid)
        if meta.get("expires_at") and store.now() >= int(meta["expires_at"]):
            raise Bad("任务已过有效期，先改有效期再继续", 409)
        updated = store.set_status(rid, "running", ("paused",))
        error = "只有暂停的任务可以继续"
    else:
        updated = store.set_status(rid, "cancelled", ("running", "paused"))
        error = "任务已经结束"
    if not updated:
        get_meta(rid)   # 任务不存在时给 404
        raise Bad(error, 409)
    label = {"pause": "暂停任务", "resume": "继续任务", "cancel": "取消任务"}[action]
    writes = [lambda: store.audit(actor, label, rid)]
    if action == "resume":
        writes.append(lambda: store.kick("dispatch", request_id=rid))
    gather(*writes)
    return {"request": request_view(updated)}


def stop_all(actor):
    active = [r["request_id"] for r in store.active_requests()]
    done = each(active, lambda rid: store.set_status(rid, "paused", ("running",)))
    paused = [rid for rid, ok in zip(active, done) if ok]
    store.audit(actor, "全部暂停", "", ", ".join(paused))
    return {"paused": paused}


# ---------------------------------------------------------------- 节点
def reservation_view(item, log=False):
    if not item:
        return None
    fields = ("state", "step", "days", "reservation_id", "match", "end_at", "message", "error_code", "attempts", "next_at",
              "in_use", "unused_since", "requested_at", "requested_by", "active_at", "cancel_requested", "price_hour")
    return {k: item.get(k) for k in fields + (("log",) if log else ())}


def quota_room(nodes, catalog, configs, held):
    """给运行中的节点建预留还放得下吗：预留建出来时，这台还没算进预留，配额要能再放一台。"""
    used = used_vcpus(nodes, catalog)
    for item in held.values():
        if item.get("state") == "active" and not item.get("in_use"):
            spec = catalog.get(item["instance_type"], {})
            key = (item["region"], spec.get("quota_code", ""))
            used[key] = used.get(key, 0) + int(spec.get("vcpus", 0))

    def fits(node):
        spec = catalog.get(node["instance_type"], {})
        quota = ((configs.get(node["region"]) or {}).get("quotas") or {}).get(spec.get("quota_code"))
        if quota is None or not spec.get("vcpus"):
            return None
        return int(quota) - used.get((node["region"], spec.get("quota_code")), 0) >= int(spec["vcpus"])
    return fits


def list_nodes(query):
    """默认只给未终止的节点和还占着预留的；gone=1 时连同归档节点一起给（默认最近的，all=1 全部）。"""
    now = store.now()
    with_gone = (query.get("gone") or [""])[0] == "1"
    cap = None if wants_all(query) else NODE_HISTORY + 1
    loaders = [nodes_, catalog_, settings_, reservations_, regions_]
    if with_gone:
        loaders += [lambda: gone_(limit=cap), done_reservations_]
    raw, catalog, settings, held, configs, *history = gather(*loaders)
    seen, truncated = {n["instance_id"] for n in raw}, 0
    if with_gone:
        archived, done = history
        truncated = 0 if cap is None or len(archived) <= NODE_HISTORY else NODE_HISTORY
        raw = raw + [n for n in archived[:truncated or None] if n["instance_id"] not in seen]
        held = dict(done, **held)
    else:
        missing = sorted(i for i, r in held.items() if i not in seen and reservations.holding(r))
        raw = [n for n in raw if n["state"] != "terminated" or reservations.holding(held.get(n["instance_id"]))]
        raw += list(store.get_nodes(missing).values()) if missing else []
    fits = quota_room(raw, catalog, configs, held)
    nodes = []
    for node in raw:
        item = node_view(node, catalog, now)
        item["reservation"] = reservation_view(held.get(node["instance_id"]))
        if node["state"] == "running" and not reservations.holding(held.get(node["instance_id"])):
            item["reserve_quota_ok"] = fits(node)
        nodes.append(item)
    return {"nodes": nodes, "bastion": configio.settings_view(settings)["bastion"], "idle": idle.options(settings),
            "gone": with_gone, "truncated": truncated, "now": store.iso(now)}


def node_detail(iid):
    """节点详情：另带利用率历史和预留日志，列表里不给。"""
    node, history, held, catalog = gather(lambda: store.get_node(iid), lambda: store.probe_history(iid),
                                          lambda: store.reservation(iid), catalog_)
    if not node:
        raise Bad("节点不存在", 404)
    item = node_view(node, catalog, store.now())
    if item.get("probe") is not None:
        item["probe"]["history"] = history or node["probe"].get("history") or []
    item["reservation"] = reservation_view(held, log=True)
    return {"node": item}


def node_ids(body):
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 100 or not all(INSTANCE_ID.match(str(i)) for i in ids):
        raise Bad("实例 ID 列表不合法")
    return list(dict.fromkeys(ids))


def platform_nodes(ids):
    found = store.get_nodes(ids)
    missing = sorted(set(ids) - set(found))
    if missing:
        raise Bad("不是本平台管理的节点: " + ", ".join(missing))
    return found


def reserve_nodes(body, actor):
    """逐台登记容量预留请求，交给控制器推进。"""
    ids = node_ids(body)
    days = as_int(body.get("days") or 0, 0, reservations.MAX_DAYS, "有效天数")
    found = platform_nodes(ids)

    def one(iid):   # 返回跳过的原因，None 表示已登记
        node = found[iid]
        if node["state"] != "running":
            return "不在运行中"
        if overflow.state(node) == "releasing":
            return "超额实例正在释放"
        if reservations.request(node, days, actor) is None:
            return "已经有进行中或生效的预留"
        if overflow.state(node) == "pending":
            overflow.confirm(iid, actor)  # 为它建容量预留就是要保留
        return None

    reasons = each(ids, one)
    queued = [iid for iid, why in zip(ids, reasons) if not why]
    skipped = {iid: why for iid, why in zip(ids, reasons) if why}
    if queued:
        gather(lambda: store.kick("reserve", ids=queued),
               lambda: store.audit(actor, "创建容量预留", ", ".join(queued), f"{days} 天后到期" if days else "不设结束时间"))
    return {"queued": queued, "skipped": skipped}


def cancel_followups(cancelled, actor):
    return [lambda: store.kick("reserve", ids=cancelled), lambda: store.audit(actor, "取消容量预留", ", ".join(cancelled))]


def unreserve_nodes(body, actor):
    ids = node_ids(body)
    cancelled = [iid for iid, item in zip(ids, each(ids, lambda iid: reservations.cancel(iid, actor))) if item]
    if cancelled:
        gather(*cancel_followups(cancelled, actor))
    return {"cancelled": cancelled}


def update_node(iid, body, actor):
    if not INSTANCE_ID.match(iid):
        raise Bad("节点不存在", 404)
    fields = {}
    for name in ("assignee", "note"):
        if name in body:
            fields[name] = str(body[name] or "")[:200]
    if not fields:
        raise Bad("只能改使用人和备注")
    node = store.update_node(iid, fields)   # 节点不存在时返回 None
    if node is None:
        raise Bad("节点不存在", 404)
    store.audit(actor, "修改节点", iid, json.dumps(fields, ensure_ascii=False))
    return {"node": clean(node)}


def release_nodes(body, actor):
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 100 or not all(INSTANCE_ID.match(str(i)) for i in ids):
        raise Bad("要释放的实例 ID 列表不合法")
    if body.get("confirm") != len(ids):
        raise Bad("释放会终止实例且不可恢复，confirm 要等于实例个数")
    found = platform_nodes(list(dict.fromkeys(ids)))
    by_region = {}
    for node in found.values():
        if node["state"] not in ("terminated", "shutting-down"):
            by_region.setdefault(node["region"], []).append(node["instance_id"])

    def terminate(name):
        try:
            awsx.client("ec2", name, control=True).terminate_instances(InstanceIds=by_region[name])
        except (ClientError, BotoCoreError) as err:
            return err.response["Error"]["Code"] if isinstance(err, ClientError) else str(err)[:100]
        return None

    def record(iid):
        node = found[iid]
        stamp = store.iso()
        store.update_node(iid, {"state": "shutting-down", "released_by": actor, "released_at": stamp, "terminated_at": stamp})
        if overflow.state(node) == "pending":
            overflow.mark_released(node)
        if node.get("request_id"):
            store.event("info", f"{actor} 释放了 {iid}（{node['instance_type']}，{node['region']}）",
                        node["request_id"], node["region"])

    names = sorted(by_region)
    errors = each(names, terminate)
    failed = {name: error for name, error in zip(names, errors) if error}
    released = [iid for name, error in zip(names, errors) if not error for iid in by_region[name]]
    dropping = released if body.get("cancel_reservation") else []
    steps = [lambda iid=iid: record(iid) for iid in released]
    steps += [lambda iid=iid: reservations.cancel(iid, actor) for iid in dropping]
    steps.append(lambda: store.audit(actor, "释放节点", ", ".join(released), json.dumps(failed, ensure_ascii=False) if failed else ""))
    results = gather(*steps)
    cancelled = [iid for iid, item in zip(dropping, results[len(released):]) if item]
    if cancelled:
        gather(*cancel_followups(cancelled, actor))
    return {"released": released, "failed": failed, "cancelled_reservations": cancelled}


def confirm_nodes(body, actor):
    """确认保留超出需求的实例。"""
    ids = node_ids(body)
    platform_nodes(ids)
    confirmed = [iid for iid, ok in zip(ids, each(ids, lambda iid: overflow.confirm(iid, actor))) if ok]
    if confirmed:
        store.audit(actor, "确认保留超额实例", ", ".join(confirmed))
    return {"confirmed": confirmed, "skipped": [iid for iid in ids if iid not in confirmed]}


def refresh_nodes(actor):
    changed = fleet.reconcile()
    fleet.retire()
    idle.check(store.nodes())
    return {"changed": changed}


# ---------------------------------------------------------------- 机型目录和区域
def get_catalog(query):
    catalog, configs, settings = gather(catalog_, regions_, settings_)
    types = []
    for name, item in sorted(catalog.items()):
        prices = [float(p) for p in (item.get("prices") or {}).values()]
        types.append(dict(clean(item), region_count=len(item.get("offered") or {}),
                          price_min=min(prices) if prices else None, price_max=max(prices) if prices else None))
    regions = []
    for name, config in sorted(configs.items()):
        view = configio.region_view(config)
        view.update(region=name, deployed=bool(config.get("state_machine_arn")), vpc_id=config.get("vpc_id", ""),
                    template=config.get("template") or {}, template_overrides=config.get("template_overrides") or {},
                    subnets=config.get("subnets", []), launched=config.get("launched") or {},
                    security_group_id=config.get("security_group_id", ""))
        regions.append(view)
    return {"types": types, "regions": regions, "families": list(settings.get("allowed_families") or LAUNCHABLE)}


def check_family(itype, families):
    if not any(fnmatch.fnmatchcase(itype, pattern) for pattern in families):
        raise Bad(f"{itype} 没有被 IAM 放行（当前放行 {' '.join(families)}）。控制台不能修改 IAM：在部署用的配置文件里把 "
                  f"ALLOWED_FAMILIES 设为 all（全部 GPU 和加速机型）或加上它的系列，再用您自己的管理员权限运行 "
                  f"./deploy/01-iam.sh --apply 和 ./deploy/05-seed.sh --apply（部署时带了 --config 的，这里也要带上）")


def add_types(body, actor):
    names = body.get("types")
    if not isinstance(names, list) or not 1 <= len(names) <= 10:
        raise Bad("types 要填 1 到 10 个机型")
    names = sorted({str(n).strip().lower() for n in names})
    families = list(settings_().get("allowed_families") or LAUNCHABLE)
    for name in names:
        if not catalogs.TYPE_NAME.match(name):
            raise Bad(f"机型名不合法: {name}")
        check_family(name, families)
    unreachable = []
    summary = catalogs.discover(names, unreachable)
    store.audit(actor, "添加或刷新机型", ", ".join(names), json.dumps(summary, ensure_ascii=False))
    return {"types": summary, "unreachable": unreachable}


def update_type(itype, body, actor):
    if itype not in catalog_():
        raise Bad("机型不在目录里", 404)
    unknown = set(body) - {"enabled", "ami"}
    if unknown:
        raise Bad("不能修改的字段: " + ", ".join(sorted(unknown)))
    errors = configio.validate({"format": configio.FORMAT, "version": 1, "instance_types": {itype: body}}, [itype], [])
    if errors:
        raise Bad(errors[0])
    fields = {}
    if "enabled" in body:
        fields["enabled"] = body["enabled"]
    if "ami" in body:
        fields["ami"] = body["ami"] or None
    store.update(f"TYPE#{itype}", "CATALOG", fields, must_exist=True)
    gather(lambda: store.kick("dispatch"), lambda: store.audit(actor, "修改机型", itype, json.dumps(body, ensure_ascii=False)))
    return {"ok": True}


def delete_type(itype, actor):
    if itype not in catalog_():
        raise Bad("机型不在目录里", 404)
    users = [r["request_id"] for r in store.active_requests() + store.paused_requests() if itype in r["need"]]
    if users:
        raise Bad("这些任务还在用它: " + ", ".join(users), 409)
    store.delete(f"TYPE#{itype}", "CATALOG")
    store.audit(actor, "删除机型", itype)
    return {"ok": True}


def update_region(name, body, actor):
    if name not in regions_():
        raise Bad("区域不存在", 404)
    unknown = set(body) - {"enabled", "weights", "tags", "key_name", "template", "template_overrides"}
    if unknown:
        raise Bad("不能修改的字段: " + ", ".join(sorted(unknown)))
    fields = {"updated_at": store.iso()}
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            raise Bad("enabled 必须是布尔值")
        fields["enabled"] = body["enabled"]
    if "tags" in body:
        fields["tags"] = as_tags(body["tags"])
    if "key_name" in body:
        value = str(body["key_name"] or "")
        if len(value) > 255:
            raise Bad("密钥对名称过长")
        fields["key_name"] = value or None
    if "template" in body:
        fields["template"] = template_choice(body["template"])
    if "template_overrides" in body:
        overrides = body["template_overrides"]
        if not isinstance(overrides, dict):
            raise Bad("template_overrides 必须是对象")
        fields["template_overrides"] = {t: template_choice(v) for t, v in overrides.items() if v}
    weights = body.get("weights")
    if weights is not None:
        if not isinstance(weights, dict) or set(weights) - set(catalog_()):
            raise Bad("权重只能按目录里的机型填写")
        for itype, value in weights.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
                raise Bad("权重必须是 0 到 1 之间的数")
    writes = [lambda: store.update(f"REGION#{name}", "CONFIG", fields, must_exist=True)]
    if weights:
        writes.append(lambda: store.set_weights(name, weights))
    gather(*writes)
    gather(lambda: store.kick("dispatch"), lambda: store.audit(actor, "修改区域", name, json.dumps(body, ensure_ascii=False)))
    return {"ok": True}


def template_choice(value):
    if not isinstance(value, dict) or not re.match(r"^lt-[0-9a-f]+$", str(value.get("id", ""))):
        raise Bad("模板要给出 lt- 开头的 ID")
    check = configio.Check()
    check.version("version", value.get("version", "$Default"))
    if check.errors:
        raise Bad(check.errors[0])
    return {"id": value["id"], "name": str(value.get("name", ""))[:128], "version": str(value.get("version", "$Default"))}


# ---------------------------------------------------------------- 启动模板
def deployed_regions():
    return sorted(n for n, c in regions_().items() if c.get("vpc_id"))


def parallel(names, fn):
    def run(name):
        try:
            return name, fn(name), None
        except ClientError as err:
            return name, None, err.response["Error"]["Code"]
        except (BotoCoreError, templates.Invalid) as err:
            return name, None, str(err)[:200]

    with ThreadPoolExecutor(max_workers=16) as pool:
        return list(pool.map(run, names))


def template_list(name, fresh=False):
    """区域里本部署的启动模板（跨区域实时查，缓存 5 分钟）。写操作前核对归属用。"""
    key = "aws:templates:" + name
    if fresh:
        with _cache_lock:
            _cache.pop(key, None)
    return cached(key, lambda: templates.list_templates(awsx.client("ec2", name, control=True)), ttl=300)


def read_templates(name):
    """查 EC2 并记到区域配置里，之后打开页面直接读表。"""
    found = template_list(name, fresh=True)
    store.update(f"REGION#{name}", "CONFIG", {"template_list": found, "templates_at": store.iso()}, must_exist=True)
    with _cache_lock:
        _cache.pop("regions", None)   # 缓存的区域配置里还是旧清单
    return found


def refresh_templates_later(names):
    def one(name):
        try:
            read_templates(name)
        except Exception as err:  # noqa: BLE001  后台更新失败不影响页面，下次再试
            log.warning("template list of %s: %s", name, err)

    for name in names:
        _background.submit(one, name)


def list_templates(query):
    """优先用记下的清单；没记过的区域现查，记得久了的后台更新。fresh=1（点“刷新”）全部现查。"""
    configs, = gather(regions_)
    fresh = (query.get("fresh") or [""])[0] == "1"
    names = sorted(n for n, c in configs.items() if c.get("vpc_id"))
    missing = [n for n in names if fresh or "template_list" not in configs[n]]
    loaded = {name: (found, error) for name, found, error in parallel(missing, read_templates)}
    old = store.iso(store.now() - TEMPLATE_STALE)
    refresh_templates_later([n for n in names if n not in loaded and configs[n].get("templates_at", "") < old])
    rows = []
    for name in names:
        config = configs[name]
        found, error = loaded.get(name, (config.get("template_list"), None))
        rows.append({"region": name, "templates": found or [], "error": error, "selected": config.get("template") or {},
                     "overrides": config.get("template_overrides") or {}})
    return {"regions": rows}


def known_region(name):
    if name not in deployed_regions():
        raise Bad("区域没有部署", 404)
    return awsx.client("ec2", name, control=True)


def our_template(name, template_id):
    """只处理本部署的启动模板。查询接口没法按资源限权，这里按标签核对，免得读到账号里别的模板。"""
    if template_id not in {t["id"] for t in template_list(name)}:
        raise templates.Invalid("不是本平台的启动模板")


def template_versions(name, template_id):
    ec2 = known_region(name)
    ssm = awsx.client("ssm", name, control=True)
    our_template(name, template_id)
    found, groups, keys = gather(
        lambda: templates.versions(ec2, template_id),
        lambda: [g for g in ec2.describe_security_groups(Filters=deployment.filters())["SecurityGroups"] if deployment.mine(g)],
        lambda: ec2.describe_key_pairs()["KeyPairs"])

    def info(image):
        try:
            return templates.image_info(ec2, ssm, image)
        except (ClientError, BotoCoreError, templates.Invalid) as err:
            return {"error": str(err)[:200]}

    wanted = list(dict.fromkeys(v["data"]["image_id"] for v in found if v["data"]["image_id"]))[:IMAGE_LOOKUPS]
    images = dict(zip(wanted, gather(*[lambda image=image: info(image) for image in wanted]))) if wanted else {}
    for version in found:
        version["image"] = images.get(version["data"]["image_id"])
    config = regions_()[name]
    return {"versions": found, "selected": config.get("template") or {}, "subnets": config.get("subnets") or [],
            "overrides": config.get("template_overrides") or {},
            "security_groups": [{"id": g["GroupId"], "name": g["GroupName"]} for g in groups],
            "key_pairs": sorted(k["KeyName"] for k in keys)}


def apply_template(name, template_id, changes, source, description, set_default, use):
    ec2 = known_region(name)
    ssm = awsx.client("ssm", name, control=True)
    our_template(name, template_id)
    version = templates.new_version(ec2, ssm, template_id, source, changes, description)
    if set_default:
        templates.set_default(ec2, template_id, version)
    read_templates(name)   # 版本号变了，记下的清单跟着更新
    config = regions_()[name]
    selected = config.get("template") or {}
    if use and selected.get("id") == template_id:
        wanted = "$Default" if set_default else str(version)
        store.update(f"REGION#{name}", "CONFIG", {"template": dict(selected, version=wanted)}, must_exist=True)
    return version


def create_template_version(name, template_id, body, actor):
    changes = body.get("changes")
    if not isinstance(changes, dict) or not changes:
        raise Bad("没有任何改动")
    source = str(body.get("source_version") or "$Default")
    try:
        version = apply_template(name, template_id, changes, source, str(body.get("description") or ""),
                                 bool(body.get("set_default")), bool(body.get("use", True)))
    except ClientError as err:
        raise Bad(err.response["Error"].get("Message", err.response["Error"]["Code"]))
    store.audit(actor, "新建模板版本", f"{name}/{template_id} v{version}", ", ".join(sorted(changes)))
    return {"version": version}


def bulk_templates(body, actor):
    names = body.get("regions")
    changes = body.get("changes")
    if not isinstance(names, list) or not names or set(names) - set(deployed_regions()):
        raise Bad("regions 必须是已部署区域的列表")
    if not isinstance(changes, dict) or not changes:
        raise Bad("没有任何改动")
    templates.check_changes(changes, bulk=True)
    configs = regions_()

    def one(name):
        selected = configs[name].get("template") or {}
        if not selected.get("id"):
            raise templates.Invalid("没有选定模板")
        return apply_template(name, selected["id"], changes, selected.get("version") or "$Default",
                              str(body.get("description") or "批量修改"), bool(body.get("set_default", True)),
                              bool(body.get("use", True)))

    results = parallel(names, one)
    done = {n: v for n, v, e in results if not e}
    failed = {n: e for n, v, e in results if e}
    store.audit(actor, "批量修改模板", ", ".join(sorted(done)), ", ".join(sorted(changes)))
    return {"versions": done, "failed": failed}


def set_default_version(name, template_id, body, actor):
    version = as_int(body.get("version"), 1, 100000, "版本号")
    ec2 = known_region(name)
    our_template(name, template_id)
    templates.set_default(ec2, template_id, version)
    read_templates(name)
    store.audit(actor, "设置默认模板版本", f"{name}/{template_id}", f"v{version}")
    return {"ok": True}


# ---------------------------------------------------------------- 配额
def quota_table(query):
    configs, catalog, nodes = gather(regions_, catalog_, nodes_)
    used = used_vcpus(nodes, catalog)
    codes = {}
    for itype, item in catalog.items():
        codes.setdefault(item.get("quota_code", ""), []).append(itype)
    labels = {code: label for code, label in catalogs.QUOTAS.values()}
    rows = []
    for name, config in sorted(configs.items()):
        if not config.get("vpc_id"):
            continue
        quotas = config.get("quotas") or {}
        entries = {}
        for code, types in codes.items():
            if not any(name in (catalog[t].get("offered") or {}) for t in types):
                continue
            value = quotas.get(code)
            entries[code] = {"value": value, "used": used.get((name, code), 0), "fits": {
                t: None if value is None else int((int(value) - used.get((name, code), 0)) // int(catalog[t]["vcpus"] or 1))
                for t in types if name in (catalog[t].get("offered") or {})}}
        rows.append({"region": name, "quotas": entries, "checked_at": config.get("quotas_at", "")})
    return {"codes": [{"code": c, "label": labels.get(c, c), "types": sorted(t),
                       "vcpus": {x: catalog[x].get("vcpus") for x in t}} for c, t in sorted(codes.items()) if c],
            "regions": rows}


def refresh_quota(actor):
    count = fleet.refresh_quotas()
    return {"regions": count}


def quota_history(name, query):
    code = (query.get("code") or [""])[0]
    if not re.match(r"^L-[0-9A-F]{8}$", code):
        raise Bad("配额代码不合法")
    known_region(name)
    client = awsx.client("service-quotas", name, control=True)
    found = awsx.paginate(client.list_requested_service_quota_change_history_by_quota, "RequestedQuotas",
                          ServiceCode="ec2", QuotaCode=code)
    rows = [{"status": r["Status"], "value": r["DesiredValue"], "case": r.get("CaseId", ""),
             "at": r["Created"].isoformat() if r.get("Created") else ""} for r in found]
    return {"requests": sorted(rows, key=lambda r: r["at"], reverse=True)}


def request_quota(name, body, actor):
    known_region(name)
    code = str(body.get("code", ""))
    if code not in {c for c, _ in catalogs.QUOTAS.values()}:
        raise Bad("配额代码不合法")
    value = as_int(body.get("value"), 1, 100000, "目标 vCPU")
    client = awsx.client("service-quotas", name, control=True)
    try:
        out = client.request_service_quota_increase(ServiceCode="ec2", QuotaCode=code, DesiredValue=float(value))
    except ClientError as err:
        raise Bad(err.response["Error"].get("Message", err.response["Error"]["Code"]), 409)
    status = out["RequestedQuota"]["Status"]
    store.audit(actor, "申请配额", f"{name}/{code}", f"{value} vCPU, {status}")
    return {"status": status, "case": out["RequestedQuota"].get("CaseId", "")}


# ---------------------------------------------------------------- 设置、通知、导入导出
def get_settings(query):
    settings, = gather(settings_)   # 单次读取也走读取线程，它们的连接常用着
    view = configio.settings_view(settings)
    view.update(last_test=settings.get("last_test"), account=settings.get("account", ""),
                control_role_arn=settings.get("control_role_arn", ""),
                allowed_families=list(settings.get("allowed_families") or LAUNCHABLE),
                watchdog_at=settings.get("watchdog_at"), table=store.table_name(), deployment_id=deployment.deployment_id())
    return view


def check_topic(arn):
    """通知只能发到部署时放行的主题（IAM 也只放行这些）。"""
    allowed = settings_().get("allowed_topics") or []
    if arn and allowed and not any(fnmatch.fnmatchcase(arn, pattern) for pattern in allowed):
        raise Bad("平台没有放行这个主题。写进 deploy/config.env 的 NOTIFY_TOPIC_ARNS，再运行 ./deploy/deploy.sh --apply")


def patch_settings(body, actor):
    errors = configio.validate({"format": configio.FORMAT, "version": 1, "settings": body}, [], [])
    if errors:
        raise Bad("; ".join(errors))
    check_topic((body.get("notify") or {}).get("topic_arn"))
    configio.apply({"settings": body})
    store.audit(actor, "修改设置", "", json.dumps(body, ensure_ascii=False))
    invalidate()
    return get_settings({})


def sns_topics(query):
    region = (query.get("region") or [awsx.TABLE_REGION])[0]
    if not re.match(r"^[a-z]{2}(-[a-z]+)+-\d$", region):
        raise Bad("区域代码不合法")
    sns = awsx.client("sns", region)

    def describe(arn):
        try:
            attributes = sns.get_topic_attributes(TopicArn=arn)["Attributes"]
            return {"arn": arn, "name": arn.split(":")[-1], "subscriptions": int(attributes.get("SubscriptionsConfirmed", 0))}
        except ClientError:
            return {"arn": arn, "name": arn.split(":")[-1], "subscriptions": None}

    def load():
        topics = [t["TopicArn"] for t in awsx.paginate(sns.list_topics, "Topics")]
        if allowed:   # 先按放行范围过滤再取数量，账号里主题多时本平台的也不会漏
            topics = [t for t in topics if any(fnmatch.fnmatchcase(t, pattern) for pattern in allowed)]
        topics = sorted(t for t in topics if not t.endswith(".fifo"))
        with ThreadPoolExecutor(max_workers=8) as pool:
            counted = list(pool.map(describe, topics[:TOPIC_COUNTS]))
        return counted + [{"arn": a, "name": a.split(":")[-1], "subscriptions": None} for a in topics[TOPIC_COUNTS:]]

    allowed = gather(settings_)[0].get("allowed_topics")
    key = "aws:sns:" + region
    if (query.get("fresh") or [""])[0] == "1":
        with _cache_lock:
            _cache.pop(key, None)
    return {"region": region, "topics": cached(key, load, ttl=60)}


def test_notify(body, actor):
    topic = str(body.get("topic_arn") or "")
    if topic and not configio.TOPIC.match(topic):
        raise Bad("不是 SNS 标准主题的 ARN")
    check_topic(topic)
    store.kick("test_notify", topic_arn=topic, actor=actor)
    return {"queued": True}


def export_config(query):
    return configio.export()


def import_config(body, actor):
    data = body.get("config")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError as err:
            raise Bad(f"不是合法的 JSON：{err}")
    if not isinstance(data, dict):
        raise Bad("缺少 config 对象")
    catalog = store.catalog()
    deployed = [c["region"] for c in store.regions()]
    errors = configio.validate(data, catalog, deployed)
    families = list(store.settings().get("allowed_families") or LAUNCHABLE)
    for name in data.get("instance_types") or {}:
        if name not in catalog and catalogs.TYPE_NAME.match(name):
            try:
                check_family(name, families)
            except Bad as err:
                errors.append(str(err))
    if not errors:
        try:
            check_topic(((data.get("settings") or {}).get("notify") or {}).get("topic_arn"))
        except Bad as err:
            errors.append(str(err))
    if errors:
        rest = [f"另有 {len(errors) - 50} 条错误未列出"] if len(errors) > 50 else []
        return {"valid": False, "errors": errors[:50] + rest, "changes": []}
    changes = [{"path": p, "old": o, "new": n} for p, o, n in configio.diff(data)]
    skipped = configio.skipped_regions(data, deployed)
    if not body.get("apply"):
        return {"valid": True, "errors": [], "changes": changes, "skipped": skipped}
    added = configio.apply(data)
    store.kick("dispatch")
    store.audit(actor, "导入配置", "", f"{len(changes)} 处改动" + (f"，跳过 {len(skipped)} 个未部署区域" if skipped else ""))
    return {"valid": True, "errors": [], "changes": changes, "skipped": skipped, "applied": True, "added": added}


def audit_log(query):
    everything = wants_all(query)
    entries, = gather(lambda: store.audit_list(None if everything else AUDIT_HISTORY + 1))
    truncated = 0 if everything or len(entries) <= AUDIT_HISTORY else AUDIT_HISTORY
    return {"entries": [clean(e) for e in entries[:truncated or None]], "truncated": truncated}


def dispatch_now(actor):
    store.kick("dispatch")
    return {"queued": True}


# ---------------------------------------------------------------- 路由
GET = {"summary": summary, "overview": overview, "requests": list_requests, "nodes": list_nodes, "catalog": get_catalog,
       "templates": list_templates, "quotas": quota_table, "settings": get_settings, "export": export_config,
       "audit": audit_log, "sns/topics": sns_topics,
       "probe": lambda query: {"script": templates.probe_script()}}


def route(method, parts, query, body, actor):
    path = "/".join(parts)
    _seen[0] = time.time()
    if path == "session":
        if method == "GET":
            return 200, session_view()
        if method == "POST":
            if _session["mode"] != "local":
                raise Bad("云上用实例角色，不能切换 profile", 403)
            name = str(body.get("profile") or "") or None
            if name and name not in session_view()["profiles"]:
                raise Bad("本机没有这个 profile", 404)
            return 200, connect(name)
    if not _session["connected"]:
        raise Bad("还没有连接到平台", 409)
    if method == "GET":
        if path in GET:
            return 200, GET[path](query)
        if len(parts) == 2 and parts[0] == "requests":
            return 200, request_detail(parts[1], query)
        if len(parts) == 2 and parts[0] == "nodes" and INSTANCE_ID.match(parts[1]):
            return 200, node_detail(parts[1])
        if len(parts) == 3 and parts[0] == "templates":
            return 200, template_versions(parts[1], parts[2])
        if len(parts) == 3 and parts[0] == "quotas" and parts[2] == "history":
            return 200, quota_history(parts[1], query)
        raise Bad("没有这个接口", 404)
    result = write(method, parts, body, actor)
    if path != "preflight":   # 预检不写任何东西
        invalidate(listings=parts[0] == "templates")
    return result


def write(method, parts, body, actor):
    path = "/".join(parts)
    n = len(parts)
    if method == "POST":
        if path == "requests":
            return 201, create_request(body, actor)
        if path == "preflight":
            return 200, preflight(body)
        if n == 3 and parts[0] == "requests" and parts[2] in ("pause", "resume", "cancel"):
            return 200, set_state(parts[1], parts[2], actor)
        if path == "stop-all":
            return 200, stop_all(actor)
        if path == "nodes/release":
            return 200, release_nodes(body, actor)
        if path == "nodes/reserve":
            return 200, reserve_nodes(body, actor)
        if path == "nodes/confirm":
            return 200, confirm_nodes(body, actor)
        if path == "nodes/unreserve":
            return 200, unreserve_nodes(body, actor)
        if path == "nodes/refresh":
            return 200, refresh_nodes(actor)
        if path == "catalog":
            return 200, add_types(body, actor)
        if path == "templates/bulk":
            return 200, bulk_templates(body, actor)
        if n == 4 and parts[0] == "templates" and parts[3] == "versions":
            return 201, create_template_version(parts[1], parts[2], body, actor)
        if n == 4 and parts[0] == "templates" and parts[3] == "default":
            return 200, set_default_version(parts[1], parts[2], body, actor)
        if path == "quotas/refresh":
            return 200, refresh_quota(actor)
        if n == 2 and parts[0] == "quotas":
            return 200, request_quota(parts[1], body, actor)
        if path == "notify/test":
            return 200, test_notify(body, actor)
        if path == "import":
            return 200, import_config(body, actor)
        if path == "dispatch":
            return 200, dispatch_now(actor)
    if method == "PATCH":
        if n == 2 and parts[0] == "requests":
            return 200, update_request(parts[1], body, actor)
        if n == 2 and parts[0] == "nodes":
            return 200, update_node(parts[1], body, actor)
        if n == 2 and parts[0] == "catalog":
            return 200, update_type(parts[1], body, actor)
        if n == 2 and parts[0] == "regions":
            return 200, update_region(parts[1], body, actor)
        if path == "settings":
            return 200, patch_settings(body, actor)
    if method == "DELETE" and n == 2 and parts[0] == "catalog":
        return 200, delete_type(parts[1], actor)
    raise Bad("没有这个接口", 404)


def handle(method, parts, query, body, actor):
    """返回 (状态码, 对象)。细节只进日志。"""
    try:
        return route(method, parts, query, body, actor)
    except Bad as err:
        return err.status, {"error": str(err)}
    except templates.Invalid as err:
        return 400, {"error": str(err)}
    except ClientError as err:
        code = err.response["Error"]["Code"]
        log.warning("aws error on %s %s: %s", method, "/".join(parts), code)
        if code in ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation"):
            return 403, {"error": f"当前角色没有权限（{code}）。" + err.response["Error"].get("Message", "")[:300]}
        return 502, {"error": f"AWS 返回 {code}：" + err.response["Error"].get("Message", "")[:300]}
    except BotoCoreError as err:
        log.warning("aws connection error: %s", err)
        return 502, {"error": f"连接 AWS 失败：{str(err)[:200]}"}
    except Exception:  # noqa: BLE001  统一兜底
        log.exception("request failed: %s %s", method, "/".join(parts))
        return 500, {"error": "内部错误，详见控制台服务日志"}


def dumps(value):
    return json.dumps(value, ensure_ascii=False, default=jsonable)

