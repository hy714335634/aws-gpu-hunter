"""机型目录：规格、各区域支持的可用区、按需单价、Spot 评分和初始权重。
控制台“添加机型”、控制器的定期刷新和 05-seed.sh 用同一份代码。
"""
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from botocore.exceptions import BotoCoreError, ClientError

import awsx
import store

log = logging.getLogger(__name__)
TYPE_NAME = re.compile(r"^[a-z0-9-]{2,20}\.[a-z0-9-]{2,20}$")
# vCPU 配额按机型系列区分
QUOTAS = {
    "gvt": ("L-DB2E81BA", "G / VT"), "p": ("L-417A185B", "P"), "trn": ("L-2C3B7624", "Trn"),
    "inf": ("L-1945791B", "Inf"), "dl": ("L-6E869C2A", "DL"), "f": ("L-74FC7D96", "F"), "x": ("L-7295265B", "X"),
    "hpc": ("L-F7808C92", "HPC"), "standard": ("L-1216C47A", "标准 (A C D H I M R T Z)"),
}


def family(itype):
    return itype.split(".")[0]


def quota_key(itype):
    name = family(itype)
    for prefix in ("trn", "inf", "hpc", "dl"):
        if name.startswith(prefix):
            return prefix
    if name.startswith(("g", "vt")):
        return "gvt"
    if name.startswith("p"):
        return "p"
    if name.startswith(("f", "x")):
        return name[0]
    return "standard"


def short_name(itype):
    return family(itype)


def initial_weight(score, az_count):
    """0.5 × Spot placement score/10 + 0.3 × min(支持的可用区数, 4)/4，最高 0.8。"""
    if not az_count:
        return 0.0
    return round(0.5 * score / 10 + 0.3 * min(az_count, 4) / 4, 2)


def describe_type(ec2, itype):
    """规格。当前区域没有这个机型时返回 None。"""
    try:
        found = ec2.describe_instance_types(InstanceTypes=[itype])["InstanceTypes"]
    except ClientError as err:
        if err.response["Error"]["Code"] in ("InvalidInstanceType", "InvalidParameterValue"):
            return None
        raise
    if not found:
        return None
    info = found[0]
    accelerators = info.get("GpuInfo", {}).get("Gpus") or info.get("InferenceAcceleratorInfo", {}).get("Accelerators") \
        or info.get("NeuronInfo", {}).get("NeuronDevices") or []
    first = accelerators[0] if accelerators else {}
    return {
        "vcpus": int(info.get("VCpuInfo", {}).get("DefaultVCpus", 0)),
        "memory_gib": int(round(info.get("MemoryInfo", {}).get("SizeInMiB", 0) / 1024)),
        "gpu_count": int(sum(a.get("Count", 0) for a in accelerators)),
        "gpu_name": " ".join(filter(None, [first.get("Manufacturer"), first.get("Name")])),
        "gpu_memory_gib": int(round(info.get("GpuInfo", {}).get("TotalGpuMemoryInMiB", 0) / 1024)),
        "arch": (info.get("ProcessorInfo", {}).get("SupportedArchitectures") or ["x86_64"])[0],
    }


def offered_azs(ec2, types):
    """{机型: [可用区 ID]}，只包含普通可用区。"""
    azs = {z["ZoneId"] for z in ec2.describe_availability_zones(
        Filters=[{"Name": "zone-type", "Values": ["availability-zone"]}])["AvailabilityZones"]}
    result, kwargs = {}, {"LocationType": "availability-zone-id",
                          "Filters": [{"Name": "instance-type", "Values": list(types)}]}
    while True:
        resp = ec2.describe_instance_type_offerings(**kwargs)
        for item in resp["InstanceTypeOfferings"]:
            if item["Location"] in azs:
                result.setdefault(item["InstanceType"], []).append(item["Location"])
        if not resp.get("NextToken"):
            return {t: sorted(v) for t, v in result.items()}
        kwargs["NextToken"] = resp["NextToken"]


def price(pricing, region, itype):
    """按需 Linux 单价（美元/小时），查不到返回 None。"""
    filters = [{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in (
        ("instanceType", itype), ("regionCode", region), ("operatingSystem", "Linux"), ("tenancy", "Shared"),
        ("preInstalledSw", "NA"), ("capacitystatus", "Used"))]
    for raw in pricing.get_products(ServiceCode="AmazonEC2", Filters=filters, MaxResults=5)["PriceList"]:
        for term in json.loads(raw).get("terms", {}).get("OnDemand", {}).values():
            for dimension in term.get("priceDimensions", {}).values():
                usd = float(dimension.get("pricePerUnit", {}).get("USD", 0))
                if usd > 0:
                    return round(usd, 4)
    return None


def spot_scores(ec2, itype, regions):
    """{区域: 1..10}。一次最多 10 个区域；查询失败的区域缺省。"""
    scores = {}
    for start in range(0, len(regions), 10):
        try:
            resp = ec2.get_spot_placement_scores(InstanceTypes=[itype], TargetCapacity=1,
                                                 RegionNames=regions[start:start + 10])
            scores.update({s["Region"]: int(s["Score"]) for s in resp["SpotPlacementScores"]})
        except (ClientError, BotoCoreError) as err:
            log.warning("spot placement score failed for %s: %s", itype, err)
    return scores


def _safe(fn, default):
    try:
        return fn()
    except (ClientError, BotoCoreError) as err:
        log.warning("discovery call failed: %s", err)
        return default


def discover(types, note_errors=None):
    """刷新这些机型的规格、支持的可用区、价格，并给支持区域补初始权重。返回每个机型的摘要。"""
    configs = [c for c in store.regions() if c.get("vpc_id") or c.get("enabled", True)]
    names = sorted(c["region"] for c in configs)

    def region_offers(name):
        ec2 = awsx.client("ec2", name, control=True)
        return name, _safe(lambda: offered_azs(ec2, types), None)

    with ThreadPoolExecutor(max_workers=12) as pool:
        offers = dict(pool.map(region_offers, names))
    reachable = {r: v for r, v in offers.items() if v is not None}
    if note_errors is not None:
        note_errors.extend(sorted(set(names) - set(reachable)))
    existing, summary = store.catalog(), {}
    for itype in types:
        offered = {r: v[itype] for r, v in reachable.items() if v.get(itype)}
        spec = None
        for probe in list(offered)[:3] + ["us-east-1"]:
            spec = _safe(lambda: describe_type(awsx.client("ec2", probe, control=True), itype), None)
            if spec:
                break
        if not spec:
            summary[itype] = {"ok": False, "error": "查不到这个机型"}
            continue

        def region_price(name):
            pricing = awsx.client("pricing", "us-east-1", control=True)
            return name, _safe(lambda: price(pricing, name, itype), None)

        with ThreadPoolExecutor(max_workers=8) as pool:
            prices = {r: p for r, p in pool.map(region_price, offered) if p}
        scores = spot_scores(awsx.client("ec2", "us-east-1", control=True), itype, sorted(offered))
        old = existing.get(itype, {})
        item = dict(old, **spec)
        item.update({
            "pk": f"TYPE#{itype}", "sk": "CATALOG", "gsi1pk": "TYPE", "gsi1sk": itype, "type": itype,
            "enabled": old.get("enabled", True), "quota_code": QUOTAS[quota_key(itype)][0],
            "offered": offered, "prices": {r: store.num(p) for r, p in prices.items()},
            "scores": {r: s for r, s in scores.items()}, "discovered_at": store.iso(),
            "added_at": old.get("added_at") or store.iso(),
        })
        store.put(item)
        for name in names:
            if name in offered:
                weight = initial_weight(scores.get(name, 3), len(offered[name]))
                store.set_weight(name, itype, Decimal(str(weight)), only_missing=True)
        summary[itype] = {"ok": True, "regions": len(offered), "priced": len(prices), "vcpus": spec["vcpus"]}
    return summary
