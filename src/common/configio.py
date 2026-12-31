"""配置的导出和导入。导出可交给人或 AI 修改后再导入；导入先校验、列出差异，确认后才写入。
只改文件里出现的项，没出现的保持原样；不会删除任何东西。任务和节点是运行数据，不在其中。
"""
import re
from decimal import Decimal

import catalog as catalogs
import idle
import store

FORMAT = "gpu-hunter-config"
# 平台支持的区域，和 deploy/lib.sh 的 ALL_REGIONS 一致（测试里校验）。
# 导入文件里出现但本账号还没部署的区域跳过，同一份全球配置才能用在任何客户账号
REGIONS = frozenset("""us-east-1 us-east-2 us-west-1 us-west-2 ca-central-1 ca-west-1 mx-central-1 sa-east-1 sa-west-1
ap-northeast-1 ap-northeast-2 ap-northeast-3 ap-east-1 ap-east-2 ap-south-1 ap-south-2 ap-southeast-1 ap-southeast-2
ap-southeast-3 ap-southeast-4 ap-southeast-5 ap-southeast-6 ap-southeast-7 eu-west-1 eu-west-2 eu-west-3
eu-central-1 eu-central-2 eu-north-1 eu-south-1 eu-south-2 il-central-1 af-south-1""".split())
NOTIFY_EVENTS = ("acquired", "satisfied", "problem", "node", "longrun", "digest", "idle", "reservation")
TOPIC = re.compile(r"^arn:aws:sns:[a-z0-9-]+:\d{12}:[A-Za-z0-9_-]{1,256}$")
HOST = re.compile(r"^[A-Za-z0-9.\-]{1,253}$")
USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
TAG_KEY = re.compile(r"^[\w .:/=+\-@]{1,128}$")
SETTING_RANGES = {"interval_seconds": (1, 600), "max_count_per_type": (1, 64), "launch_calls_per_minute": (6, 120),
                  "worker_run_minutes": (1, 14), "overflow_confirm_minutes": (1, 60), "default_expire_hours": (0, 24 * 30)}
DEFAULTS = {"interval_seconds": 1, "max_count_per_type": 8, "launch_calls_per_minute": 60, "worker_run_minutes": 10,
            "overflow_confirm_minutes": 5, "default_expire_hours": 0}
RETIRED = {"max_launch_calls_per_tick"}  # 旧版本导出的文件里有，导入时忽略
README = {
    "说明": "只需保留要改的部分。没写的项不变，删掉某一项不会删除它。还没部署的区域会跳过。改完在控制台“设置 → 导入和导出配置”里先看差异再应用。",
    "settings.interval_seconds": "同一机型两次请求的最短间隔，1 到 600 秒",
    "settings.max_count_per_type": "单个任务每种机型最多台数，1 到 64",
    "settings.launch_calls_per_minute": "每个区域每分钟最多发起的启动请求数，6 到 120（EC2 上限是每秒 2 次）",
    "settings.worker_run_minutes": "实例申请函数单次最长运行时间（分钟），1 到 14；没有待办时提前结束",
    "settings.overflow_confirm_minutes": "超出需求的实例等待确认的时间（分钟），超时自动释放，1 到 60",
    "settings.default_expire_hours": "新任务默认有效期（小时），0 表示不过期",
    "settings.bastion": "堡垒机地址和用户，用于生成可复制的登录命令",
    "settings.notify.topic_arn": "要发布到的 SNS 标准主题 ARN，空字符串表示不发",
    "settings.notify.events": "可选值 " + " ".join(NOTIFY_EVENTS),
    "settings.notify.digest_hour": "每日汇总的 UTC 小时 0 到 23，null 表示不发",
    "settings.notify.longrun_hours": "节点运行超过多少小时提醒一次，0 表示不提醒",
    "settings.idle": "GPU 闲置检测：enabled 开关，threshold 利用率百分比阈值（1 到 99），minutes 持续多少分钟算闲置（5 到 10080）",
    "instance_types.<机型>.enabled": "false 时不再申请这个机型。写一个目录里没有的机型，应用时会自动查询并添加",
    "instance_types.<机型>.ami": "覆盖启动模板里的镜像：ami-xxx 或 resolve:ssm:/aws/service/...；空字符串表示用模板的",
    "regions.<区域>.enabled": "false 时不在这个区域申请",
    "regions.<区域>.weights.<机型>": "权重 0 到 1，超额实例按权重从低到高释放",
    "regions.<区域>.template_version": "用启动模板的哪个版本：$Default、$Latest 或版本号",
    "regions.<区域>.key_name": "启动实例使用的密钥对名称",
    "regions.<区域>.tags": "该区域开通的实例附加的标签",
}


def settings_view(item):
    view = {k: int(item.get(k, v)) for k, v in DEFAULTS.items()}
    bastion = item.get("bastion") or {}
    view["bastion"] = {"host": bastion.get("host", ""), "user": bastion.get("user", "ec2-user")}
    notify = item.get("notify") or {}
    hour = notify.get("digest_hour")
    view["idle"] = idle.options(item)
    view["notify"] = {"topic_arn": notify.get("topic_arn", ""),
                      "events": list(notify.get("events") or NOTIFY_EVENTS),
                      "digest_hour": None if hour is None else int(hour),
                      "longrun_hours": int(notify.get("longrun_hours") or 0)}
    return view


def region_view(config):
    template = config.get("template") or {}
    return {"enabled": config.get("enabled", True), "key_name": config.get("key_name") or "",
            "tags": dict(config.get("tags") or {}), "template_version": str(template.get("version") or "$Default"),
            "weights": {t: float(w) for t, w in (config.get("weights") or {}).items()}}


def export():
    types = store.catalog()
    regions = {}
    for config in sorted(store.regions(), key=lambda c: c["region"]):
        if config.get("vpc_id") or config.get("weights"):
            view = region_view(config)
            # 删掉的机型在区域配置里还留着权重（加回来时沿用）；导出里带上它们，这份文件就导不回来
            view["weights"] = {t: w for t, w in view["weights"].items() if t in types}
            regions[config["region"]] = view
    return {
        "format": FORMAT, "version": 1, "exported_at": store.iso(), "_readme": README,
        "settings": settings_view(store.settings()),
        "instance_types": {t: {"enabled": i.get("enabled", True), "ami": i.get("ami") or ""}
                           for t, i in sorted(types.items())},
        "regions": regions,
    }


class Check:
    def __init__(self):
        self.errors = []

    def fail(self, path, message):
        self.errors.append(f"{path}: {message}")

    def keys(self, path, value, allowed):
        if not isinstance(value, dict):
            self.fail(path, "应该是对象")
            return False
        for key in value:
            if key not in allowed:
                self.fail(f"{path}.{key}", "不认识的字段")
        return True

    def number(self, path, value, low, high, integer=True):
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)) or (integer and value != int(value)) \
                or not low <= value <= high:
            self.fail(path, f"应该是 {low} 到 {high} 之间的{'整数' if integer else '数'}")
            return False
        return True

    def text(self, path, value, pattern, message, empty_ok=True):
        if not isinstance(value, str) or (value and not pattern.match(value)) or (not value and not empty_ok):
            self.fail(path, message)
            return False
        return True

    def tags(self, path, value):
        if not isinstance(value, dict) or len(value) > 10:
            self.fail(path, "标签是最多 10 项的对象")
            return
        for k, v in value.items():
            if not TAG_KEY.match(str(k)) or not isinstance(v, str) or len(v) > 256 or k in ("app", "Name") \
                    or str(k).lower().startswith(("aws:", "gpu-hunter:")):
                self.fail(f"{path}.{k}", "标签键或值不合法（app、Name、aws:、gpu-hunter: 是保留的）")

    def version(self, path, value):
        if str(value) not in ("$Default", "$Latest") and not (str(value).isdigit() and int(value) > 0):
            self.fail(path, "只能是 $Default、$Latest 或正整数版本号")


def validate(data, known_types, deployed_regions):
    check = Check()
    if not check.keys("$", data, {"format", "version", "exported_at", "_readme", "settings", "instance_types",
                                  "regions"}):
        return check.errors
    if data.get("format") != FORMAT or data.get("version") != 1:
        check.fail("format", f"不是本平台导出的配置（format={FORMAT}, version=1）")
    settings = data.get("settings", {})
    if check.keys("settings", settings, set(SETTING_RANGES) | {"bastion", "notify", "idle"} | RETIRED):
        for name, (low, high) in SETTING_RANGES.items():
            if name in settings:
                check.number(f"settings.{name}", settings[name], low, high)
        if "bastion" in settings and check.keys("settings.bastion", settings["bastion"], {"host", "user"}):
            check.text("settings.bastion.host", settings["bastion"].get("host", ""), HOST, "主机名或 IP 不合法")
            check.text("settings.bastion.user", settings["bastion"].get("user", "ec2-user"), USER, "用户名不合法")
        conf = settings.get("idle", {})
        if check.keys("settings.idle", conf, {"enabled", "threshold", "minutes"}):
            if "enabled" in conf and not isinstance(conf["enabled"], bool):
                check.fail("settings.idle.enabled", "应该是 true 或 false")
            if "threshold" in conf:
                check.number("settings.idle.threshold", conf["threshold"], 1, 99)
            if "minutes" in conf:
                check.number("settings.idle.minutes", conf["minutes"], 5, 7 * 24 * 60)
        notify = settings.get("notify", {})
        if check.keys("settings.notify", notify, {"topic_arn", "events", "digest_hour", "longrun_hours"}):
            if "topic_arn" in notify:
                check.text("settings.notify.topic_arn", notify["topic_arn"], TOPIC, "不是 SNS 标准主题的 ARN")
            if "events" in notify and (not isinstance(notify["events"], list) or set(notify["events"]) - set(NOTIFY_EVENTS)):
                check.fail("settings.notify.events", "只能从 " + " ".join(NOTIFY_EVENTS) + " 里选")
            if notify.get("digest_hour") is not None:
                check.number("settings.notify.digest_hour", notify["digest_hour"], 0, 23)
            if "longrun_hours" in notify:
                check.number("settings.notify.longrun_hours", notify["longrun_hours"], 0, 24 * 30)
    types = data.get("instance_types", {})
    if check.keys("instance_types", types, set(types) if isinstance(types, dict) else set()):
        for name, spec in types.items():
            path = f"instance_types.{name}"
            if not catalogs.TYPE_NAME.match(name):
                check.fail(path, "机型名不合法")
                continue
            if check.keys(path, spec, {"enabled", "ami"}):
                if "enabled" in spec and not isinstance(spec["enabled"], bool):
                    check.fail(f"{path}.enabled", "应该是 true 或 false")
                if "ami" in spec:
                    check.text(f"{path}.ami", spec["ami"], re.compile(
                        r"^(ami-[0-9a-f]{8,17}|resolve:ssm:/[A-Za-z0-9_.\-/]{3,500})$"), "填 ami-xxx 或 resolve:ssm:/...")
    all_types = set(known_types) | (set(types) if isinstance(types, dict) else set())
    regions = data.get("regions", {})
    if check.keys("regions", regions, set(regions) if isinstance(regions, dict) else set()):
        for name, spec in regions.items():
            path = f"regions.{name}"
            if name not in REGIONS and name not in deployed_regions:
                check.fail(path, "不认识的区域")
                continue
            if not check.keys(path, spec, {"enabled", "key_name", "tags", "template_version", "weights"}):
                continue
            if "enabled" in spec and not isinstance(spec["enabled"], bool):
                check.fail(f"{path}.enabled", "应该是 true 或 false")
            if "key_name" in spec and (not isinstance(spec["key_name"], str) or len(spec["key_name"]) > 255):
                check.fail(f"{path}.key_name", "密钥对名称不合法")
            if "tags" in spec:
                check.tags(f"{path}.tags", spec["tags"])
            if "template_version" in spec:
                check.version(f"{path}.template_version", spec["template_version"])
            if "weights" in spec and check.keys(f"{path}.weights", spec["weights"], all_types):
                for itype, value in spec["weights"].items():
                    check.number(f"{path}.weights.{itype}", value, 0, 1, integer=False)
    return check.errors


def skipped_regions(data, deployed_regions):
    """文件里有、本账号还没部署的区域。"""
    return sorted(set(data.get("regions") or {}) - set(deployed_regions))


def diff(data):
    """返回 [(路径, 旧值, 新值)]。"""
    changes = []

    def compare(path, old, new):
        if isinstance(new, dict) and path.split(".")[-1] in ("bastion", "notify", "weights", "idle"):
            for key, value in new.items():
                compare(f"{path}.{key}", (old or {}).get(key), value)
        elif _normal(old) != _normal(new):
            changes.append((path, old, new))

    current = export()
    for name, value in (data.get("settings") or {}).items():
        if name not in RETIRED:
            compare(f"settings.{name}", current["settings"].get(name), value)
    for name, spec in (data.get("instance_types") or {}).items():
        old = current["instance_types"].get(name)
        if old is None:
            changes.append((f"instance_types.{name}", None, "新增（应用时查询规格、支持区域和价格）"))
            old = {"enabled": True, "ami": ""}
        for key, value in spec.items():
            compare(f"instance_types.{name}.{key}", old.get(key), value)
    deployed = {c["region"] for c in store.regions()}
    for name, spec in (data.get("regions") or {}).items():
        if name not in deployed:
            continue
        old = current["regions"].get(name, {})
        for key, value in spec.items():
            compare(f"regions.{name}.{key}", old.get(key), value)
    return changes


def _normal(value):
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return round(float(value), 4)
    if isinstance(value, list):
        return sorted(value)
    return value


def apply(data, discover=catalogs.discover):
    """调用前必须已通过 validate。先添加新机型（要查询 AWS），再写各项。"""
    known = store.catalog()
    new_types = [t for t in (data.get("instance_types") or {}) if t not in known]
    added = discover(new_types) if new_types else {}
    settings = data.get("settings") or {}
    if settings:
        current = store.settings()
        fields = {k: int(settings[k]) for k in SETTING_RANGES if k in settings}
        if "bastion" in settings:
            fields["bastion"] = dict(current.get("bastion") or {}, **settings["bastion"])
        if "notify" in settings:
            fields["notify"] = dict(current.get("notify") or {}, **settings["notify"])
        if "idle" in settings:
            fields["idle"] = dict(current.get("idle") or {}, **settings["idle"])
        store.update("SETTINGS", "GLOBAL", fields)
    for name, spec in (data.get("instance_types") or {}).items():
        fields = {}
        if "enabled" in spec:
            fields["enabled"] = spec["enabled"]
        if "ami" in spec:
            fields["ami"] = spec["ami"] or None
        if fields and store.get(f"TYPE#{name}", "CATALOG"):
            store.update(f"TYPE#{name}", "CATALOG", fields, must_exist=True)
    for name, spec in (data.get("regions") or {}).items():
        config = store.region(name)
        if not config:
            continue  # 未部署的区域
        fields = {"updated_at": store.iso()}
        if "enabled" in spec:
            fields["enabled"] = spec["enabled"]
        if "key_name" in spec:
            fields["key_name"] = spec["key_name"] or None
        if "tags" in spec:
            fields["tags"] = spec["tags"]
        if "template_version" in spec and config.get("template"):
            fields["template"] = dict(config["template"], version=str(spec["template_version"]))
        store.update(f"REGION#{name}", "CONFIG", fields, must_exist=True)
        for itype, value in (spec.get("weights") or {}).items():
            store.set_weight(name, itype, value)
    return added
