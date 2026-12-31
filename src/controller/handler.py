"""控制器 Lambda（控制面区域）。控制台关掉时平台靠它自己运转。

触发方式：
  表的变更流      KICK 指令（立即调度、测试通知、推进容量预留）、新节点、任务满足、需要处理的事件
  每分钟定时任务  过期任务、补启动区域循环（自愈）、推进容量预留、核对节点和预留状态、GPU 闲置检测、
                  超额实例超时释放、配额快照、长时间运行提醒、每日汇总
  直接调用        {"action": "discover", "types": [...]}，05-seed.sh 用它初始化机型目录

环境变量: CONTROL_ROLE_ARN（操作 EC2 和 Step Functions 的角色），TABLE_NAME，DEPLOYMENT_ID，WEBHOOK_PARAM（可选）。
"""
import json
import logging
import os
import secrets
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import BotoCoreError, ClientError

import awsx
import catalog as catalogs
import deployment
import fleet
import idle
import overflow
import reservations
import store
from configio import NOTIFY_EVENTS

log = logging.getLogger()
log.setLevel(logging.INFO)

WEBHOOK_PARAM = os.environ.get("WEBHOOK_PARAM") or f"/{deployment.prefix()}/webhook-url"
# 这些是重试也好不了的发布错误：记下来给控制台看，不让它堵住变更流
PERMANENT_SNS_ERRORS = {"NotFound", "NotFoundException", "AuthorizationError", "AuthorizationErrorException",
                        "InvalidParameter", "KMSAccessDenied", "KMSDisabled", "KMSNotFound"}
ALLOWED_HOSTS = {"open.feishu.cn", "open.larksuite.com", "qyapi.weixin.qq.com", "oapi.dingtalk.com",
                 "hooks.slack.com"}
RECONCILE_EVERY_MINUTES = 5
IDLE_MINUTE = 2          # 每 5 分钟里第几分钟查 GPU 闲置，和节点核对错开
_deserializer = TypeDeserializer()


def handler(event, context=None):
    if event.get("Records"):
        return on_stream(event["Records"])
    action = event.get("action")
    if action == "discover":
        missing = []
        return {"types": catalogs.discover(event["types"], missing), "unreachable": missing}
    if action == "dispatch":
        return {"started": dispatch(force=True)}
    return watchdog(event.get("now"))


# ---------------------------------------------------------------- 变更流
def _plain(image):
    return {k: _deserializer.deserialize(v) for k, v in (image or {}).items()}


def on_stream(records):
    nodes, messages, kicked, reserve = [], [], False, set()
    for record in records:
        change = record.get("dynamodb", {})
        new, old = _plain(change.get("NewImage")), _plain(change.get("OldImage"))
        kind, name = record.get("eventName"), record.get("eventSourceARN", "")
        pk, sk = new.get("pk", ""), new.get("sk", "")
        if kind == "INSERT" and pk == "KICK":
            if new.get("action") == "test_notify":
                test_notify(new)
            elif new.get("action") == "reserve":
                reserve.update(new.get("ids") or [])
            else:
                kicked = True
        elif kind == "INSERT" and sk == "NODE":
            nodes.append(new)
        elif kind == "MODIFY" and sk == "META" and new.get("status") == "satisfied" and old.get("status") != "satisfied":
            messages.append(satisfied_message(new))
        elif kind == "INSERT" and sk.startswith("EVT#") and new.get("level") in ("error", "node"):
            topic = "problem" if new["level"] == "error" else "node"
            messages.append((topic, f"[gpu-hunter] {topic} {new.get('region', '')}".strip(), new.get("message", "")))
        else:
            log.debug("ignored record %s %s from %s", kind, sk, name)
    if kicked:  # 先调度再通知：通知出错重试时不耽误启动
        dispatch(force=True)
    if reserve:
        messages += reservation_messages(reservations.process(ids=reserve))
    if nodes:
        messages.insert(0, acquired_message(nodes))
    for topic, subject, text in messages:
        notify(topic, subject, text, force=topic == "overflow")  # 超额实例会被自动释放，通知总要发
    return {"sent": len(messages), "kicked": kicked}


def ssh_command(node, bastion):
    jump = f"-J {bastion.get('user', 'ec2-user')}@{bastion['host']} " if bastion.get("host") else ""
    return f"ssh {jump}{node.get('ssh_user', 'ubuntu')}@{node.get('private_ip', '')}"


def node_lines(node, bastion):
    price = f"  ${float(node['price_hour']):.2f}/小时" if node.get("price_hour") else ""
    return (f"- {node['instance_type']}  {node['region']}（{node.get('az', '')}）  {node['instance_id']}{price}\n"
            f"  私网 IP {node.get('private_ip', '')}  用户 {node.get('ssh_user', '')}  密钥对 {node.get('key_name', '')}\n"
            f"  {ssh_command(node, bastion)}")


def acquired_message(nodes):
    """新开通节点的通知。超出需求的单独标出，提醒在确认时间内确认保留。"""
    marked = []
    for rid in sorted({n.get("request_id") for n in nodes if n.get("request_id")}):
        marked += overflow.evaluate(rid, extra_ids=[n["instance_id"] for n in nodes if n.get("request_id") == rid])
    current = {n["instance_id"]: store.get_node(n["instance_id"]) or n for n in nodes}
    # 之前已通知过、这次因为更高权重区域的实例开出而改列为超额的
    earlier = [n for n in marked if n["instance_id"] not in current]
    bastion = store.settings().get("bastion") or {}
    listed = sorted(current.values(), key=lambda n: (overflow.state(n) == "pending", n["region"], n["instance_id"]))
    extra = [n for n in listed if overflow.state(n) == "pending"] + earlier
    head = f"已开通 {len(listed)} 台 GPU 实例" if len(listed) > 1 else "已开通 1 台实例"
    owners = "、".join(sorted({n.get("owner", "") for n in listed if n.get("owner")}))
    body = "\n".join(extra_lines(n, bastion) if overflow.state(n) == "pending" else node_lines(n, bastion)
                     for n in listed)
    if earlier:
        body += "\n\n先前开通、现在列为超额：\n" + "\n".join(extra_lines(n, bastion) for n in earlier)
    tail = "使用完毕后请在控制台释放。请勿“停止”实例，停止后可能无法再次启动。"
    if not extra:
        return ("acquired", f"[gpu-hunter] acquired {len(listed)} instance(s)",
                f"{head}（申请人 {owners}）\n\n{body}\n\n{tail}")
    minutes = overflow.window() // 60
    warning = (f"超出需求 {len(extra)} 台。要保留请在 {minutes} 分钟内到控制台“节点”页点“确认保留”，"
               "否则平台自动释放（终止实例，数据删除）。")
    return ("overflow", f"[gpu-hunter] {len(extra)} extra instance(s): confirm within {minutes} min",
            f"{head}（申请人 {owners}）。{warning}\n\n{body}\n\n{tail}")


def extra_lines(node, bastion):
    deadline = time.strftime("%H:%M UTC", time.gmtime(int(node["overflow"]["deadline"])))
    return (f"【超额·待确认，{deadline} 前不确认将自动释放】\n{node_lines(node, bastion)}\n"
            f"  原因：{node['overflow'].get('reason', '')}")


def released_message(nodes):
    body = "\n".join(f"- {n['instance_type']}  {n['region']}（{n.get('az', '')}）  {n['instance_id']}\n"
                     f"  原因：{(n.get('overflow') or {}).get('reason', '')}" for n in nodes)
    return ("overflow", f"[gpu-hunter] released {len(nodes)} extra instance(s)",
            f"以下超出需求的实例超过确认时间，已自动释放（终止）：\n\n{body}")


def satisfied_message(meta):
    got = "，".join(f"{t} × {int(n)}" for t, n in meta.get("held", {}).items())
    return ("satisfied", f"[gpu-hunter] request {meta.get('request_id')} satisfied",
            f"需求已全部满足\n任务 {meta.get('request_id')}（{meta.get('owner', '')}）\n已开通 {got}")


def webhook_url():
    try:
        value = awsx.client("ssm", awsx.TABLE_REGION).get_parameter(Name=WEBHOOK_PARAM, WithDecryption=True)[
            "Parameter"]["Value"]
    except ClientError as err:
        if err.response["Error"]["Code"] != "ParameterNotFound":
            log.warning("webhook parameter not readable: %s", err.response["Error"]["Code"])
        return None
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        log.warning("webhook host not allowed: %s", parsed.hostname)
        return None
    return value


def webhook_payload(url, text):
    host = urlparse(url).hostname
    if host in ("open.feishu.cn", "open.larksuite.com"):
        return {"msg_type": "text", "content": {"text": text}}
    if host == "hooks.slack.com":
        return {"text": text}
    return {"msgtype": "text", "text": {"content": text}}


def post(url, text):
    request = urllib.request.Request(url, data=json.dumps(webhook_payload(url, text)).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=8) as response:  # noqa: S310  域名已限定
        response.read()


def publish(topic_arn, subject, text):
    awsx.client("sns", topic_arn.split(":")[3]).publish(TopicArn=topic_arn, Subject=subject[:99], Message=text)


def notify(topic, subject, text, force=False):
    """按设置发到选定的 SNS 主题和群机器人。SNS 失败时抛出，让变更流重试。"""
    config = store.settings().get("notify") or {}
    if not force and topic not in (config.get("events") or NOTIFY_EVENTS):
        return False
    sent = False
    if config.get("topic_arn"):
        try:
            publish(config["topic_arn"], subject, text)
            sent = True
            if store.settings().get("notify_error"):
                store.update("SETTINGS", "GLOBAL", {"notify_error": None})
        except ClientError as err:
            code = err.response["Error"]["Code"]
            if code not in PERMANENT_SNS_ERRORS:
                raise
            log.error("publish to %s failed: %s", config["topic_arn"], code)
            store.update("SETTINGS", "GLOBAL",
                         {"notify_error": {"at": store.iso(), "code": code, "topic_arn": config["topic_arn"]}})
    url = webhook_url()
    if url:
        try:
            post(url, f"{subject}\n{text}")
            sent = True
        except Exception:  # noqa: BLE001  机器人失败不影响邮件，也不重试整批
            log.exception("webhook failed")
    return sent


def test_notify(command):
    topic = command.get("topic_arn") or (store.settings().get("notify") or {}).get("topic_arn")
    result = {"at": store.iso(), "topic_arn": topic or ""}
    try:
        if not topic:
            raise ValueError("还没有选择 SNS 主题")
        publish(topic, "[gpu-hunter] test notification",
                f"这是一条测试消息，由 {command.get('actor', '')} 在控制台发起。收到说明通知链路正常。")
        result["ok"] = True
    except (ClientError, BotoCoreError, ValueError) as err:
        result.update(ok=False, error=str(err)[:300])
    store.update("SETTINGS", "GLOBAL", {"last_test": result})


# ---------------------------------------------------------------- 调度
def demand_regions(requests, catalog, configs, now):
    """有待申请需求的区域。"""
    wanted = set()
    for request in requests:
        if request.get("expires_at") and now >= int(request["expires_at"]):
            continue
        allowed = request.get("regions") or ["*"]
        cap = request.get("max_price")
        for itype in request["need"]:
            item = catalog.get(itype)
            if not item or not item.get("enabled", True) or int(request["remaining"].get(itype, 0)) <= 0:
                continue
            for name in item.get("offered") or {}:
                price = (item.get("prices") or {}).get(name)
                if ("*" in allowed or name in allowed) and (cap is None or (price is not None and price <= cap)):
                    wanted.add(name)
    return {n for n in wanted if configs.get(n, {}).get("enabled", True)}


def dispatch(force=False, now=None):
    """让每个有需求或有未结清请求的区域恰好有一个循环。force 时唤醒正在长等待的循环。"""
    now = now or store.now()
    configs = {c["region"]: c for c in store.regions() if c.get("state_machine_arn")}
    wanted = demand_regions(store.active_requests(), store.catalog(), configs, now) & set(configs)

    def has_claims(name):
        return name, bool(store.region_claims(name))

    with ThreadPoolExecutor(max_workers=8) as pool:
        wanted |= {name for name, pending in pool.map(has_claims, sorted(set(configs) - wanted)) if pending}
    started = []
    for name in sorted(wanted):
        live = store.live(name)
        alive = int(live.get("lease_until") or 0) > now
        sleeping = alive and int(live.get("next_tick_at") or 0) > now + 60
        if alive and not (force and sleeping):
            continue
        if start_loop(name, configs[name], live.get("lease_token"), now):
            started.append(name)
    return started


def start_loop(name, config, previous, now):
    token = secrets.token_hex(8)
    if not store.lease_acquire(name, token, now + 180, previous):
        return False  # 另一个调度同时启动了
    try:
        out = awsx.client("stepfunctions", name, control=True).start_execution(
            stateMachineArn=config["state_machine_arn"], name=f"hunter-{name}-{token}",
            input=json.dumps({"lease": token, "count": 0}))
    except (ClientError, BotoCoreError) as err:
        code = err.response["Error"]["Code"] if isinstance(err, ClientError) else type(err).__name__
        store.lease_save(name, token, {"state": "start_error", "lease_until": 0, "error": code})
        if store.live(name).get("start_error_code") != code:
            store.update(f"LIVE#{name}", "STATUS", {"start_error_code": code})
            store.event("error", f"{name} 启动区域循环失败：{code}", name=name)
        return False
    store.lease_save(name, token, {"execution_arn": out["executionArn"], "start_error_code": None})
    return True


# ---------------------------------------------------------------- 定时任务
def watchdog(now=None):
    now = int(now or store.now())
    minute = now // 60
    store.update("SETTINGS", "GLOBAL", {"watchdog_at": now})  # 控制台据此显示控制器是否在运转
    result = {"expired": expire(now), "started": dispatch(now=now)}
    result["overflow"] = sweep_overflow(now)
    if minute % RECONCILE_EVERY_MINUTES == 0:
        result["reconciled"] = fleet.reconcile(now)
    else:  # 有节点在启动、停止或释放中时，每分钟跟进
        moving = {n["region"] for n in store.nodes() if n["state"] in fleet.TRANSITIONAL}
        if moving:
            result["reconciled"] = fleet.reconcile(now, only=moving)
    result["archived"] = fleet.retire(now)
    if any(c.get("vpc_id") and c.get("quotas_at", "") < store.iso(now - 3600) for c in store.regions()):
        result["quotas"] = fleet.refresh_quotas()
    result["reservations"] = run_reservations(now, monitor=minute % RECONCILE_EVERY_MINUTES == 0)
    if minute % RECONCILE_EVERY_MINUTES == IDLE_MINUTE:
        result["idle"] = idle_check(now)
    result["longrun"] = longrun(now)
    result["digest"] = digest(now)
    return result


# ---------------------------------------------------------------- 超额实例
def sweep_overflow(now):
    marked, released = overflow.sweep(now)
    if marked:  # 正常情况下由变更流划分并通知，这里只在变更流漏掉时补发
        bastion = store.settings().get("bastion") or {}
        notify("overflow", f"[gpu-hunter] {len(marked)} extra instance(s): confirm within {overflow.window() // 60} min",
               "以下实例超出需求，请在控制台确认保留，否则到时自动释放：\n\n" +
               "\n".join(extra_lines(n, bastion) for n in marked), force=True)
    if released:
        notify(*released_message(released), force=True)
    return [n["instance_id"] for n in released]


# ---------------------------------------------------------------- 容量预留和 GPU 闲置
def reservation_messages(events):
    messages = []
    for kind, item in events:
        iid, where = item["instance_id"], f"{item['instance_type']} {item['region']}（{item.get('az', '')}）"
        price = f"${float(item['price_hour']):.2f}/小时" if item.get("price_hour") else "按需价"
        rid = item.get("reservation_id", "")
        if kind == "active":
            until = f"到 {item['end_at']} 自动结束" if item.get("end_at") else "直到取消为止"
            text = f"容量预留已生效：{rid}\n实例 {iid}，{where}\n从现在起按 {price} 计费，实例停止期间照常计费，{until}。"
        elif kind == "failed":
            text = f"容量预留创建失败\n实例 {iid}，{where}\n原因：{item.get('message', '')}"
        else:
            text = (f"容量预留空置：{rid}\n原来的实例 {iid}，{where}\n现在没有实例占用它，仍按 {price} 计费。"
                    "不需要了就在控制台取消。")
        messages.append(("reservation", f"[gpu-hunter] capacity reservation {kind} {iid}", text))
    return messages


def run_reservations(now, monitor):
    events = reservations.process(now=now)
    if monitor:
        events += [("unused", item) for item in reservations.monitor(now)]
    for message in reservation_messages(events):
        notify(*message)
    return [(kind, item["instance_id"]) for kind, item in events]


def idle_check(now):
    """读各节点的探针数据。一轮里新进入闲置的实例合并成一条通知，每段闲置只提醒一次。"""
    fresh = idle.check(store.nodes(), now=now, alert=True)
    if fresh:
        bastion = store.settings().get("bastion") or {}
        lines = [f"{node_lines(n, bastion)}\n  已闲置 {(n['probe']['sample_at'] - n['probe']['idle_since']) // 60} 分钟，"
                 f"使用人 {n.get('assignee') or n.get('owner') or '未指定'}" for n in fresh]
        notify("idle", f"[gpu-hunter] {len(fresh)} idle GPU instance(s)",
               "以下实例的 GPU 闲置超过设定时间。平台不会自动停机或释放，确认后在控制台处理：\n\n" + "\n".join(lines))
    return [n["instance_id"] for n in fresh]


def expire(now):
    expired = []
    for request in store.active_requests():
        if request.get("expires_at") and now >= int(request["expires_at"]):
            if store.set_status(request["request_id"], "expired", ("running",)):
                store.event("info", "超过有效期，停止申请。已开通的实例保留", request["request_id"])
                expired.append(request["request_id"])
    return expired


def longrun(now):
    config = store.settings().get("notify") or {}
    hours = int(config.get("longrun_hours") or 0)
    if not hours:
        return []
    bastion, alerted = store.settings().get("bastion") or {}, []
    for node in store.nodes():
        if node["state"] == "running" and not node.get("longrun_alerted") and fleet.node_hours(node, now) >= hours:
            if not store.update(f"NODE#{node['instance_id']}", "NODE", {"longrun_alerted": True},
                                expect={"longrun_alerted": None}):
                continue
            notify("longrun", f"[gpu-hunter] instance running over {hours}h",
                   f"以下实例已连续运行超过 {hours} 小时，确认是否还要保留：\n\n{node_lines(node, bastion)}"
                   f"\n申请人 {node.get('owner', '')}，使用人 {node.get('assignee') or '未指定'}")
            alerted.append(node["instance_id"])
    return alerted


def digest(now):
    settings = store.settings()
    config = settings.get("notify") or {}
    hour = config.get("digest_hour")
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    if hour is None or int(time.strftime("%H", time.gmtime(now))) != int(hour) or settings.get("digest_date") == today:
        return False
    if not store.update("SETTINGS", "GLOBAL", {"digest_date": today}, expect={"digest_date": settings.get("digest_date")}):
        return False
    running = [n for n in store.nodes() if n["state"] not in fleet.GONE]
    requests = store.active_requests()
    lines = [f"运行中节点 {len(running)} 台，合计 ${sum(float(n.get('price_hour') or 0) for n in running):.2f}/小时；"
             f"进行中任务 {len(requests)} 个。", ""]
    bastion = settings.get("bastion") or {}
    for node in sorted(running, key=lambda n: n["launched_at"]):
        lines.append(node_lines(node, bastion) + f"\n  已运行 {fleet.node_hours(node, now):.1f} 小时，"
                     f"使用人 {node.get('assignee') or node.get('owner') or '未指定'}")
    if not running:
        lines.append("没有运行中的实例。")
    notify("digest", f"[gpu-hunter] daily digest {today}", "\n".join(lines))
    return True
