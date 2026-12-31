"""DynamoDB 单表访问层。区域实例申请函数、控制器 Lambda 和控制台共用。

pk / sk                                   gsi1pk / gsi1sk（列表用）
  SETTINGS      GLOBAL（节点记录里的 overflow 是超额状态，见 overflow.py）
  REGION#<区域>  CONFIG                     REGION / 区域
  TYPE#<机型>    CATALOG                    TYPE / 机型
  LIVE#<区域>    STATUS                     区域循环的租约和实时状态
  REQ#<id>      META                       ACTIVE（运行中）或 REQ / 创建时间
  REQ#<id>      RGN#<区域>                  该任务在该区域的请求统计
  REQ#<id>|SYS  EVT#<时间>#…                EVT / 时间（30 天过期）
  CLAIM#<区域>   <id>#<机型>#<token>         进行中的请求
  NODE#<实例>    NODE                       NODE / 启动时间；终止后归档到 NODE#GONE / 终止时间
  NODE#<实例>    PROBE                      GPU 利用率历史，单独存放，列表查询不读
  NODE#<实例>    RESV                       RESV / 申请时间（该节点最近一次容量预留）；节点归档且预留结束后为 RESV#DONE
  STATS         <小时>#<区域>               按小时累计的请求结果
  AUDIT         <时间>#<随机>               操作记录
  KICK          <时间>#<随机>               让控制器立即处理的指令
"""
import calendar
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

import awsx
import deployment

EVENT_TTL = 30 * 24 * 3600
TEXT_LIMIT = 4000   # 事件和操作记录的长度上限，要列得下一次批量操作涉及的实例
AUDIT_TTL = 180 * 24 * 3600
OPEN_STATUS = ("running", "paused")
_gets = ThreadPoolExecutor(max_workers=8, thread_name_prefix="get")


def table_name():
    # 其他区域的 Lambda 用表的完整 ARN 访问控制面区域的表
    return os.environ.get("TABLE_ARN") or os.environ.get("TABLE_NAME") or deployment.prefix()


def _table():
    return awsx.dynamodb().Table(table_name())


def now():
    return int(time.time())


def iso(ts=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if ts is None else ts))


def iso_ms():
    """任务排队按提交时间先后，秒级会并列。"""
    ts = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts * 1000) % 1000:03d}Z"


def num(value):
    """DynamoDB 不收 float。"""
    return Decimal(str(round(float(value), 6)))


def req_pk(rid):
    return f"REQ#{rid}"


def _key(pk, sk):
    return {"pk": pk, "sk": sk}


def _code(err):
    return err.response["Error"]["Code"]


def conditional_failure(err):
    return _code(err) in ("ConditionalCheckFailedException", "TransactionCanceledException")


def _retry_conflict(call):
    """条目正处在别人的事务里时稍等再试。"""
    for attempt in range(5):
        try:
            return call()
        except ClientError as err:
            if _code(err) != "TransactionConflictException" or attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


# ---------------------------------------------------------------- 基本读写
def get(pk, sk, consistent=True):
    return _table().get_item(Key=_key(pk, sk), ConsistentRead=consistent).get("Item")


def get_many(keys):
    """按键并行强一致读，返回顺序和 keys 一致，没有的是 None。耗时约一次往返；不用 BatchGetItem，角色不需要那个权限。"""
    if len(keys) <= 1:
        return [get(*key) for key in keys]
    return list(_gets.map(lambda key: get(*key), keys))


def warm():
    """读取线程各自建连接，空闲久了下一次要重新握手。控制台定时调一下。"""
    for _ in range(8):
        _gets.submit(get, "SETTINGS", "GLOBAL", False)


def _query(kwargs, limit=None):
    items = []
    while True:
        resp = _table().query(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp or (limit and len(items) >= limit):
            return items[:limit] if limit else items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def query(pk, prefix=None, between=None, newest_first=False, limit=None, consistent=True):
    condition = Key("pk").eq(pk)
    if prefix:
        condition &= Key("sk").begins_with(prefix)
    if between:
        condition &= Key("sk").between(*between)
    kwargs = {"KeyConditionExpression": condition, "ConsistentRead": consistent, "ScanIndexForward": not newest_first}
    if limit:
        kwargs["Limit"] = limit
    return _query(kwargs, limit)


def query_index(gsi1pk, newest_first=False, limit=None, since=None, where=None):
    condition = Key("gsi1pk").eq(gsi1pk)
    if since:
        condition &= Key("gsi1sk").gte(since)
    kwargs = {"IndexName": "gsi1", "KeyConditionExpression": condition, "ScanIndexForward": not newest_first}
    if where is not None:
        kwargs["FilterExpression"] = where   # 过滤在读出之后，所以要翻页翻到够数或翻完
    if limit:
        kwargs["Limit"] = limit
    return _query(kwargs, limit)


def put(item, unless_exists=False):
    """unless_exists=True 时，已存在返回 False。"""
    kwargs = {"Item": item}
    if unless_exists:
        kwargs["ConditionExpression"] = "attribute_not_exists(pk)"
    try:
        _retry_conflict(lambda: _table().put_item(**kwargs))
        return True
    except ClientError as err:
        if unless_exists and conditional_failure(err):
            return False
        raise


def delete(pk, sk):
    _table().delete_item(Key=_key(pk, sk))


def update(pk, sk, fields=None, add=None, expect=None, must_exist=False):
    """fields: 整体覆盖（值为 None 表示删除）；add: 数值累加；expect: 这些属性当前值相等才更新。
    返回更新后的项；条件不满足返回 None。属性名里可以带点号。"""
    names, values, sets, removes, adds, conditions = {}, {}, [], [], [], []
    for i, (name, value) in enumerate((fields or {}).items()):
        names[f"#s{i}"] = name
        if value is None:
            removes.append(f"#s{i}")
        else:
            values[f":s{i}"] = value
            sets.append(f"#s{i} = :s{i}")
    for i, (name, value) in enumerate((add or {}).items()):
        names[f"#a{i}"] = name
        values[f":a{i}"] = value
        adds.append(f"#a{i} :a{i}")
    for i, (name, value) in enumerate((expect or {}).items()):
        names[f"#e{i}"] = name
        if value is None:
            conditions.append(f"attribute_not_exists(#e{i})")
        else:
            values[f":e{i}"] = value
            conditions.append(f"#e{i} = :e{i}")
    if must_exist:
        conditions.append("attribute_exists(pk)")
    parts = [("SET", sets), ("REMOVE", removes), ("ADD", adds)]
    expression = " ".join(f"{verb} " + ", ".join(items) for verb, items in parts if items)
    kwargs = {"Key": _key(pk, sk), "UpdateExpression": expression, "ReturnValues": "ALL_NEW"}
    if names:
        kwargs["ExpressionAttributeNames"] = names
    if values:
        kwargs["ExpressionAttributeValues"] = values
    if conditions:
        kwargs["ConditionExpression"] = " AND ".join(conditions)
    try:
        return _retry_conflict(lambda: _table().update_item(**kwargs))["Attributes"]
    except ClientError as err:
        if conditional_failure(err):
            return None
        raise


def transact(items):
    """全部成功返回 True；条件不满足或事务冲突返回 False。"""
    try:
        awsx.dynamodb().meta.client.transact_write_items(TransactItems=items)
        return True
    except ClientError as err:
        if conditional_failure(err):
            return False
        raise


# ---------------------------------------------------------------- 配置、目录、区域
def settings():
    return get("SETTINGS", "GLOBAL") or {}


def regions():
    return query_index("REGION")


def region(name):
    return get(f"REGION#{name}", "CONFIG")


def catalog():
    return {item["type"]: item for item in query_index("TYPE")}


# ---------------------------------------------------------------- 任务
def get_request(rid):
    return get(req_pk(rid), "META")


def create_request(item):
    item = dict(item, pk=req_pk(item["request_id"]), sk="META",
                gsi1pk="ACTIVE" if item["status"] == "running" else "REQ", gsi1sk=item["created_at"])
    item.setdefault("pending", {t: 0 for t in item.get("need") or {}})
    put(item, unless_exists=True)
    return item


def active_requests():
    """运行中的任务。索引是最终一致的，发请求前要一致性读 META 里的缺口。"""
    return query_index("ACTIVE")


def paused_requests():
    """暂停中的任务。它们和已结束的任务在同一个索引分区里，翻完所有页，历史再多也不会漏。"""
    return query_index("REQ", where=Attr("status").eq("paused"))


def done_requests(limit=None):
    """不在进行中的任务（含暂停的），按提交时间倒序；limit 为 None 取全部。"""
    return query_index("REQ", newest_first=True, limit=limit)


def set_status(rid, new_status, allowed_from, extra=None):
    """仅当当前状态在 allowed_from 里时改状态，返回更新后的项，否则 None。"""
    names = {"#s": "status", "#g": "gsi1pk", "#u": "updated_at"}
    values = {":new": new_status, ":g": "ACTIVE" if new_status == "running" else "REQ", ":u": iso()}
    sets = ["#s = :new", "#g = :g", "#u = :u"]
    for i, (name, value) in enumerate((extra or {}).items()):
        names[f"#x{i}"] = name
        values[f":x{i}"] = value
        sets.append(f"#x{i} = :x{i}")
    for i, status in enumerate(allowed_from):
        values[f":f{i}"] = status
    condition = "#s IN (" + ", ".join(f":f{i}" for i in range(len(allowed_from))) + ")"
    try:
        return _retry_conflict(lambda: _table().update_item(
            Key=_key(req_pk(rid), "META"), UpdateExpression="SET " + ", ".join(sets), ConditionExpression=condition,
            ExpressionAttributeNames=names, ExpressionAttributeValues=values, ReturnValues="ALL_NEW"))["Attributes"]
    except ClientError as err:
        if conditional_failure(err):
            return None
        raise


def set_need(rid, itype, new_need, old_need):
    """运行中调整某机型台数。余额不能减成负数（在途和已开通的不能收回）。"""
    delta = new_need - old_need
    names = {"#n": "need", "#r": "remaining", "#h": "held", "#t": itype, "#u": "updated_at"}
    values = {":new": new_need, ":old": old_need, ":d": delta, ":u": iso(), ":zero": 0}
    condition = "#n.#t = :old"
    if delta < 0:
        condition += " AND #r.#t >= :min"
        values[":min"] = -delta
    try:
        return _retry_conflict(lambda: _table().update_item(
            Key=_key(req_pk(rid), "META"),
            UpdateExpression="SET #n.#t = :new, #r.#t = if_not_exists(#r.#t, :zero) + :d, "
                             "#h.#t = if_not_exists(#h.#t, :zero), #u = :u",
            ConditionExpression=condition, ExpressionAttributeNames=names, ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW"))["Attributes"]
    except ClientError as err:
        if conditional_failure(err):
            return None
        raise


def add_need_type(rid, itype, count):
    """给任务增加一个原来没有的机型。"""
    ensure_pending(rid)
    try:
        return _retry_conflict(lambda: _table().update_item(
            Key=_key(req_pk(rid), "META"),
            UpdateExpression="SET #n.#t = :c, #r.#t = :c, #h.#t = :zero, #p.#t = :zero, #u = :u",
            ConditionExpression="attribute_not_exists(#n.#t)",
            ExpressionAttributeNames={"#n": "need", "#r": "remaining", "#h": "held", "#p": "pending", "#t": itype,
                                      "#u": "updated_at"},
            ExpressionAttributeValues={":c": count, ":zero": 0, ":u": iso()}, ReturnValues="ALL_NEW"))["Attributes"]
    except ClientError as err:
        if conditional_failure(err):
            return None
        raise


def ensure_pending(rid):
    """升级前建的任务没有 pending 这个映射，嵌套路径更新前先补上。"""
    _retry_conflict(lambda: _table().update_item(
        Key=_key(req_pk(rid), "META"), UpdateExpression="SET #p = if_not_exists(#p, :empty)",
        ExpressionAttributeNames={"#p": "pending"}, ExpressionAttributeValues={":empty": {}}))


def try_satisfy(rid):
    meta = get_request(rid)
    if meta and all(meta["held"].get(t, 0) >= n for t, n in meta["need"].items()):
        return set_status(rid, "satisfied", OPEN_STATUS, {"satisfied_at": iso()}) is not None
    return False


# ---------------------------------------------------------------- 请求占用：claim → launched → commit / release
# 发请求前不扣台数，所以多个区域能同时请求（超额处理见 overflow.py）。占用记录让进程中途退出时能按标签找回实例。
# 实例开出后计入 pending（启动中），remaining 随之减少：remaining + pending + held == need，超额时 remaining 为负。
# 没有 counted 属性的是升级前写的占用：那时发请求时就从 remaining 里扣了。
def region_claims(name):
    return query(f"CLAIM#{name}")


def claim(rid, name, itype, count, token):
    """发启动请求前记一笔。"""
    item = {"pk": f"CLAIM#{name}", "sk": f"{rid}#{itype}#{token}", "request_id": rid, "region": name,
            "instance_type": itype, "token": token, "n": count, "instance_ids": [], "counted": False,
            "created_at": now()}
    put(item, unless_exists=True)
    return item


def _count(item, expression, values):
    """更新任务 META 里某机型的计数。表达式里用到的 #h/#r/#p 对应 held/remaining/pending。"""
    names = {k: v for k, v in (("#h", "held"), ("#r", "remaining"), ("#p", "pending")) if k in expression}
    names["#t"] = item["instance_type"]
    return {"Update": {"TableName": table_name(), "Key": _key(req_pk(item["request_id"]), "META"),
                       "UpdateExpression": expression, "ExpressionAttributeNames": names,
                       "ExpressionAttributeValues": values}}


def claim_launched(item, instance_ids):
    """请求成功：记下实例 ID，计入“启动中”，其他区域看到缺口补齐就不再请求。台数没记上时返回 False。"""
    count = len(instance_ids)
    ensure_pending(item["request_id"])
    steps = [
        {"Update": {"TableName": table_name(), "Key": _key(item["pk"], item["sk"]),
                    "UpdateExpression": "SET instance_ids = :ids, #n = :n, #c = :yes", "ConditionExpression": "#c = :no",
                    "ExpressionAttributeNames": {"#n": "n", "#c": "counted"},
                    "ExpressionAttributeValues": {":ids": instance_ids, ":n": count, ":yes": True, ":no": False}}},
        _count(item, "SET #p.#t = if_not_exists(#p.#t, :zero) + :k, #r.#t = #r.#t - :k", {":k": count, ":zero": 0}),
    ]
    for attempt in range(5):
        if transact(steps):
            item.update(instance_ids=instance_ids, n=count, counted=True)
            return True
        time.sleep(0.05 * (attempt + 1))
    # 事务持续冲突时至少记下实例 ID，台数在核对提交时扣
    update(item["pk"], item["sk"], {"instance_ids": instance_ids, "n": count})
    item.update(instance_ids=instance_ids, n=count)
    return False


def claim_release(item):
    """请求没有开出实例：删掉占用，计过“启动中”的台数退回。已被其他流程处理时返回 False。"""
    steps = [{"Delete": {"TableName": table_name(), "Key": _key(item["pk"], item["sk"]),
                         "ConditionExpression": "attribute_exists(pk)"}}]
    if item.get("counted"):
        steps.append(_count(item, "SET #p.#t = #p.#t - :n, #r.#t = #r.#t + :n", {":n": item["n"]}))
    elif "counted" not in item:
        steps.append(_count(item, "SET #r.#t = #r.#t + :n", {":n": item["n"]}))
    return transact(steps)


def claim_commit(item, nodes):
    """把占用转为已开通并写节点记录，在同一事务中完成。"""
    count, spare = len(nodes), int(item["n"]) - len(nodes)
    if item.get("counted"):
        step = _count(item, "SET #h.#t = #h.#t + :k, #p.#t = #p.#t - :n, #r.#t = #r.#t + :spare",
                      {":k": count, ":n": item["n"], ":spare": spare})
    elif "counted" in item:  # 实例 ID 没记上（进程中途退出），台数还没扣过
        step = _count(item, "SET #h.#t = #h.#t + :k, #r.#t = #r.#t - :k", {":k": count})
    else:
        step = _count(item, "SET #h.#t = #h.#t + :k, #r.#t = #r.#t + :spare", {":k": count, ":spare": spare})
    steps = [{"Delete": {"TableName": table_name(), "Key": _key(item["pk"], item["sk"]),
                         "ConditionExpression": "attribute_exists(pk)"}}, step]
    steps += [{"Put": {"TableName": table_name(), "Item": node_item(n)}} for n in nodes]
    return transact(steps)


def release_held(rid, itype, count=1):
    """超额实例释放后从“已开通”里减掉。"""
    item = {"request_id": rid, "instance_type": itype}
    step = _count(item, "SET #h.#t = #h.#t - :k, #r.#t = #r.#t + :k", {":k": count})["Update"]
    try:
        _retry_conflict(lambda: _table().update_item(
            Key=step["Key"], UpdateExpression=step["UpdateExpression"], ConditionExpression="#h.#t >= :k",
            ExpressionAttributeNames=step["ExpressionAttributeNames"],
            ExpressionAttributeValues=step["ExpressionAttributeValues"]))
    except ClientError as err:
        if not conditional_failure(err):
            raise


# ---------------------------------------------------------------- 节点
def node_item(node):
    iid = node["instance_id"]
    return dict(node, pk=f"NODE#{iid}", sk="NODE", gsi1pk="NODE", gsi1sk=f"{node['launched_at']}#{iid}")


def nodes():
    """未归档的节点：运行中、启动中、停止、释放中的，和刚终止还没归档的。轮询只读这些。
    不设上限：少读一台就可能漏掉核对、闲置检测和费用。"""
    return query_index("NODE", newest_first=True)


def gone_nodes(since=None, limit=None):
    """已归档的（终止了的）节点，按终止时间倒序；since 只取这个时间以后终止的，limit 为 None 取全部。"""
    return query_index("NODE#GONE", newest_first=True, limit=limit, since=since)


def archive_node(node):
    """终止的节点挪出轮询范围。早期版本存在节点里的利用率历史一起移走。节点状态又变了就不挪。"""
    iid = node["instance_id"]
    fields = {"gsi1pk": "NODE#GONE", "gsi1sk": f"{node.get('terminated_at') or iso()}#{iid}"}
    probe = node.get("probe")
    if probe and probe.get("history"):
        put_probe_history(iid, probe["history"])
        fields["probe"] = {k: v for k, v in probe.items() if k != "history"}
    return update(f"NODE#{iid}", "NODE", fields, expect={"state": "terminated"}, must_exist=True) is not None


def get_node(iid):
    return get(f"NODE#{iid}", "NODE")


def get_nodes(ids):
    """按 ID 取节点（含已归档的），返回 {实例 ID: 节点}。"""
    found = get_many([(f"NODE#{iid}", "NODE") for iid in ids])
    return {n["instance_id"]: n for n in found if n}


def probe_history(iid):
    return (get(f"NODE#{iid}", "PROBE", consistent=False) or {}).get("history") or []


def put_probe_history(iid, history):
    put({"pk": f"NODE#{iid}", "sk": "PROBE", "history": history})


def update_node(iid, fields):
    return update(f"NODE#{iid}", "NODE", fields, must_exist=True)


def set_overflow(iid, value, expected):
    """只在节点的超额状态等于 expected 时改（None 表示还没有这个属性）；value 为 None 时删除。返回是否改了。"""
    names, values = {"#o": "overflow"}, {}
    if expected is None:
        condition = "attribute_exists(pk) AND attribute_not_exists(#o)"
    else:
        condition, names["#s"], values[":e"] = "#o.#s = :e", "state", expected
    expression = "REMOVE #o"
    if value is not None:
        expression, values[":v"] = "SET #o = :v", value
    kwargs = {"Key": _key(f"NODE#{iid}", "NODE"), "UpdateExpression": expression, "ConditionExpression": condition,
              "ExpressionAttributeNames": names}
    if values:
        kwargs["ExpressionAttributeValues"] = values
    try:
        _retry_conflict(lambda: _table().update_item(**kwargs))
        return True
    except ClientError as err:
        if conditional_failure(err):
            return False
        raise


# ---------------------------------------------------------------- 按节点的容量预留

def reservation(iid):
    return get(f"NODE#{iid}", "RESV")


def reservations():
    """还在用的预留记录：未归档节点的，和仍占着预留的。"""
    return query_index("RESV", newest_first=True)


def done_reservations():
    return query_index("RESV#DONE", newest_first=True)


def archive_reservation(item):
    return update(item["pk"], "RESV", {"gsi1pk": "RESV#DONE"}, expect={"state": item["state"]}, must_exist=True) is not None


def put_reservation(item):
    """同一节点同时只能有一个进行中或生效的预留，已结束的可以覆盖。返回是否写入。"""
    try:
        _retry_conflict(lambda: _table().put_item(
            Item=item, ConditionExpression="attribute_not_exists(pk) OR #s IN (:f, :c, :e)",
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={":f": "failed", ":c": "cancelled", ":e": "ended"}))
        return True
    except ClientError as err:
        if conditional_failure(err):
            return False
        raise


def update_reservation(iid, fields, expect=None):
    return update(f"NODE#{iid}", "RESV", fields, expect=expect, must_exist=True)


# ---------------------------------------------------------------- 事件、统计、审计、指令
def event(level, message, rid=None, name=None):
    ts = time.time()
    put({"pk": req_pk(rid) if rid else "SYS", "sk": f"EVT#{ts:017.3f}#{name or '-'}#{secrets.token_hex(2)}",
         "gsi1pk": "EVT", "gsi1sk": f"{ts:017.3f}", "at": iso(ts), "level": level, "message": message[:TEXT_LIMIT],
         "region": name or "", "request_id": rid or "", "ttl": int(ts) + EVENT_TTL})


def request_events(rid, limit=100):
    return query(req_pk(rid), prefix="EVT#", newest_first=True, limit=limit)


def recent_events(limit=40):
    return query_index("EVT", newest_first=True, limit=limit)


def stats_hour(ts=None):
    return time.strftime("%Y-%m-%dT%H", time.gmtime(time.time() if ts is None else ts))


def add_stats(name, counts, ts=None):
    """counts: {(机型, 指标): 数}。按小时、区域累加。"""
    if counts:
        update("STATS", f"{stats_hour(ts)}#{name}", {"ttl": int(time.time()) + EVENT_TTL},
               add={f"{t}|{metric}": value for (t, metric), value in counts.items() if value})


def stats_since(hours=24):
    start = stats_hour(time.time() - (hours - 1) * 3600)
    return query("STATS", between=(start, stats_hour() + "#~"), consistent=False)


def stats_before(hour, hours=24):
    """hour 之前的几个小时（不含 hour 本身）。过去的小时不会再变，可以缓存。"""
    ts = calendar.timegm(time.strptime(hour, "%Y-%m-%dT%H"))
    return query("STATS", between=(stats_hour(ts - (hours - 1) * 3600), hour), consistent=False)


def stats_of_hour(hour):
    return query("STATS", prefix=hour, consistent=False)


def audit(actor, action, target="", detail=""):
    ts = time.time()
    put({"pk": "AUDIT", "sk": f"{ts:017.3f}#{secrets.token_hex(3)}", "at": iso(ts), "actor": actor or "unknown",
         "action": action, "target": target[:TEXT_LIMIT], "detail": detail[:TEXT_LIMIT], "ttl": int(ts) + AUDIT_TTL})


def audit_list(limit=200):
    return query("AUDIT", newest_first=True, limit=limit, consistent=False)


def kick(action, **data):
    """写一条指令，控制器经表的变更流收到。写表就能调用，不需要额外权限。"""
    ts = time.time()
    put(dict(data, pk="KICK", sk=f"{ts:017.3f}#{secrets.token_hex(3)}", action=action, at=iso(ts),
             ttl=int(ts) + 3600))


# ---------------------------------------------------------------- 区域循环租约
def live(name):
    return get(f"LIVE#{name}", "STATUS") or {}


def live_all():
    return {i["region"]: i for i in query_index("LIVE")}


def lease_acquire(name, token, until, previous):
    """previous 是读到的旧令牌（没有则 None）。并发调度时只有一个能拿到。"""
    return update(f"LIVE#{name}", "STATUS",
                  {"lease_token": token, "lease_until": until, "region": name, "gsi1pk": "LIVE", "gsi1sk": name,
                   "state": "starting", "last_tick_at": now(), "next_tick_at": now(), "error": None},
                  expect={"lease_token": previous}) is not None


def lease_save(name, token, fields):
    """持有租约时写状态。租约已被接管返回 False。"""
    return update(f"LIVE#{name}", "STATUS", fields, expect={"lease_token": token}) is not None


# ---------------------------------------------------------------- 区域里按机型存放的映射：weights、launched
def _ensure_map(key, attr):
    _table().update_item(Key=key, UpdateExpression="SET #m = if_not_exists(#m, :empty)",
                         ExpressionAttributeNames={"#m": attr}, ExpressionAttributeValues={":empty": {}})


def set_weights(name, weights):
    """一次写入几个机型的权重。"""
    key = _key(f"REGION#{name}", "CONFIG")
    _ensure_map(key, "weights")
    names, values, sets = {"#w": "weights"}, {}, []
    for i, (itype, value) in enumerate(weights.items()):
        names[f"#t{i}"], values[f":v{i}"] = itype, num(value)
        sets.append(f"#w.#t{i} = :v{i}")
    _retry_conflict(lambda: _table().update_item(Key=key, UpdateExpression="SET " + ", ".join(sets),
                                                 ExpressionAttributeNames=names, ExpressionAttributeValues=values))


def set_weight(name, itype, value, only_missing=False):
    key = _key(f"REGION#{name}", "CONFIG")
    _ensure_map(key, "weights")
    expression = "SET #w.#t = if_not_exists(#w.#t, :v)" if only_missing else "SET #w.#t = :v"
    _retry_conflict(lambda: _table().update_item(
        Key=key, UpdateExpression=expression, ExpressionAttributeNames={"#w": "weights", "#t": itype},
        ExpressionAttributeValues={":v": num(value)}))


def set_missing_weights(itype, weights):
    """{区域: 权重}，只补没有的。各区域并行写，机型多、区域多时不用排队等往返。"""
    list(_gets.map(lambda item: set_weight(item[0], itype, item[1], only_missing=True), weights.items()))


def add_launched(name, itype, increment, count):
    """开通实例后给区域加分：weight = min(1, weight + increment)，并累计台数。"""
    key = _key(f"REGION#{name}", "CONFIG")
    try:
        _add_launched(key, itype, increment, count)
    except ClientError as err:
        if _code(err) != "ValidationException":  # 映射还不存在时嵌套路径会报这个错，补建后重试
            raise
        _ensure_map(key, "weights")
        _ensure_map(key, "launched")
        _add_launched(key, itype, increment, count)


def _add_launched(key, itype, increment, count):
    names = {"#w": "weights", "#l": "launched", "#t": itype}
    increment = num(min(increment, 1))
    try:
        _table().update_item(
            Key=key,
            UpdateExpression="SET #w.#t = if_not_exists(#w.#t, :zero) + :inc, #l.#t = if_not_exists(#l.#t, :zero) + :n",
            ConditionExpression="attribute_not_exists(#w.#t) OR #w.#t <= :max", ExpressionAttributeNames=names,
            ExpressionAttributeValues={":zero": 0, ":inc": increment, ":n": count, ":max": Decimal(1) - increment})
    except ClientError as err:
        if not conditional_failure(err):
            raise
        _table().update_item(
            Key=key, UpdateExpression="SET #w.#t = :one, #l.#t = if_not_exists(#l.#t, :zero) + :n",
            ExpressionAttributeNames=names, ExpressionAttributeValues={":one": 1, ":zero": 0, ":n": count})
