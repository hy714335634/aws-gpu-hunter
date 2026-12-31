"""测试和本地演示共用的假 AWS。DynamoDB、SNS 用 moto；EC2、定价、配额、Step Functions 在这里模拟。
不访问任何真实账号。
"""
import base64
import datetime
import importlib.util
import json
import os
import random
import sys
import threading
import time
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src", "common"))
sys.path.append(os.path.join(ROOT, "src", "console"))
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("TABLE_NAME", "gpu-hunter")

import boto3  # noqa: E402
from botocore.exceptions import ClientError, ReadTimeoutError  # noqa: E402

import awsx  # noqa: E402
import store  # noqa: E402
import templates  # noqa: E402

E, G = "g7e.48xlarge", "g7.48xlarge"
SPECS = {
    E: (192, 2048, "RTX PRO 6000", 8, 768), G: (192, 768, "RTX PRO 4500", 8, 256),
    "g6e.48xlarge": (192, 1536, "L40S", 8, 384), "p5.48xlarge": (192, 2048, "H100", 8, 640),
    "t3.micro": (2, 1, "", 0, 0),
}
MESSAGES = {
    "VcpuLimitExceeded": "You have requested more vCPU capacity than your current vCPU limit allows.",
    "InsufficientInstanceCapacity": "We currently do not have sufficient capacity in the Availability Zone you requested.",
    "RequestLimitExceeded": "Request limit exceeded.",
    "UnauthorizedOperation": "You are not authorized to perform this operation.",
    "InstanceLimitExceeded": "You have requested more vCPU capacity than your current vCPU limit allows.",
}
# 机型 → 区域 → (可用区数, 单价, Spot 评分)
OFFERS = {
    E: {"us-east-1": (3, 33.14, 9), "us-east-2": (3, 33.14, 9), "us-west-2": (4, 33.14, 9), "ap-northeast-1": (2, 48.07, 8),
        "ap-northeast-2": (2, 40.75, 1), "eu-south-2": (2, 34.93, 9), "eu-north-1": (2, 47.81, 9), "ca-central-1": (1, 36.79, 8)},
    G: {"us-east-1": (4, 28.51, 9), "us-east-2": (3, 28.51, 9), "us-west-2": (4, 28.51, 9), "ap-northeast-1": (2, 41.35, 8),
        "ap-northeast-2": (4, 38.11, 9), "eu-south-2": (2, 29.94, 1), "eu-north-1": (2, 30.24, 6), "sa-east-1": (3, 45.62, 9)},
    "g6e.48xlarge": {"us-east-1": (4, 30.13, 7), "us-west-2": (3, 30.13, 8), "ap-northeast-1": (2, 40.0, 5)},
    "p5.48xlarge": {"us-east-1": (2, 55.04, 2), "us-west-2": (2, 55.04, 3)},
}
SLOT = {"us-east-1": 0, "us-east-2": 1, "us-west-2": 3, "ca-central-1": 4, "sa-east-1": 7, "ap-northeast-1": 10,
        "ap-northeast-2": 11, "eu-north-1": 35, "eu-south-2": 37}
ROLE = "arn:aws:iam::222222222222:role/gpu-hunter-control"


def load_lambda(folder):
    """两个 Lambda 都叫 handler.py，按路径加载并起不同的模块名。"""
    name = f"{folder}_handler"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "src", folder, "handler.py"))
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


def error(code, operation, message=None):
    return ClientError({"Error": {"Code": code, "Message": message or MESSAGES.get(code, code)}}, operation)


def azs(region, count=4):
    return [f"{region}-az{i + 1}" for i in range(count)]


class FakeEC2:
    """behaviour 按调用顺序消费（返回码、"ok"、"ok:2"、"timeout"、"timeout_created"），用完后用 chooser 或 default。"""

    def __init__(self, region, default="InsufficientInstanceCapacity", chooser=None):
        self.region, self.default, self.chooser = region, default, chooser
        self.behaviour, self.calls, self.instances = [], [], {}
        self.reservations, self.tokens, self.console = {}, {}, {}
        self.cr_behaviour, self.cr_calls, self.preference = [], [], "none"
        self.templates = {f"lt-{region_hash(region)}": {
            "name": "gpu-hunter", "default": 1,
            "versions": [{"desc": "initial", "data": {
                "ImageId": "resolve:ssm:/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id",
                "SecurityGroupIds": [f"sg-{region_hash(region)}"], "KeyName": "gpu-hunter",
                "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 300, "VolumeType": "gp3", "Encrypted": True, "DeleteOnTermination": True}}],
                "MetadataOptions": {"HttpTokens": "required", "HttpPutResponseHopLimit": 2},
                "CapacityReservationSpecification": {"CapacityReservationPreference": "none"},
                "UserData": base64.b64encode(templates.probe_script().encode()).decode()}}]}}

    # ---- 启动和节点
    def _create(self, params, index=0):
        iid = "i-0%016x" % random.getrandbits(64)
        subnet = params.get("SubnetId", "")
        zone = subnet.rsplit("-", 1)[-1] if subnet.rsplit("-", 1)[-1].isdigit() else "1"
        self.instances[iid] = {
            "InstanceId": iid, "InstanceType": params.get("InstanceType", E), "State": {"Name": "pending"},
            "Placement": {"AvailabilityZone": self.region + "abcdefgh"[int(zone) - 1]}, "SubnetId": subnet, "VpcId": f"vpc-{region_hash(self.region)}",
            "PrivateIpAddress": "10.200.%d.%d" % (SLOT.get(self.region, 50), 4 + len(self.instances) % 11),
            "Tags": params["TagSpecifications"][0]["Tags"], "KeyName": params.get("KeyName", "gpu-hunter"),
            "ImageId": "ami-0fake0fake0fake00", "LaunchTime": datetime.datetime.now(datetime.timezone.utc),
            "PlatformDetails": "Linux/UNIX", "EbsOptimized": False,
            "CapacityReservationSpecification": {"CapacityReservationPreference": self.preference},
        }
        return iid

    def run_instances(self, **params):
        self.calls.append(params)
        outcome = self.behaviour.pop(0) if self.behaviour else (self.chooser(params) if self.chooser else self.default)
        if outcome.startswith("ok"):
            count = int(outcome.split(":")[1]) if ":" in outcome else params.get("MaxCount", 1)
            count = max(1, min(count, params.get("MaxCount", 1)))
            return {"Instances": [{"InstanceId": self._create(params, i)} for i in range(count)]}
        if outcome in ("timeout", "timeout_created"):
            if outcome == "timeout_created":
                self._create(params)
            raise ReadTimeoutError(endpoint_url="https://ec2.fake")
        raise error(outcome, "RunInstances")

    def settle(self, state="running", reason=None):
        for inst in self.instances.values():
            if inst["State"]["Name"] == "pending":
                inst["State"] = {"Name": state}
                if reason:
                    inst["StateReason"] = {"Code": reason}

    def describe_instances(self, InstanceIds=None, Filters=None, **kwargs):
        found = list(self.instances.values())
        if InstanceIds:
            if [i for i in InstanceIds if i not in self.instances]:
                raise error("InvalidInstanceID.NotFound", "DescribeInstances")
            found = [self.instances[i] for i in InstanceIds]
        for item in Filters or []:
            name, values = item["Name"], item["Values"]
            if name == "instance-id":
                found = [i for i in found if i["InstanceId"] in values]
            elif name.startswith("tag:"):
                key = name[4:]
                found = [i for i in found if any(t["Key"] == key and t["Value"] in values for t in i["Tags"])]
        return {"Reservations": [{"Instances": found}]}

    def terminate_instances(self, InstanceIds):
        for iid in InstanceIds:
            self.instances[iid]["State"] = {"Name": "terminated"}
            self._leave(iid)
        return {"TerminatingInstances": [{"InstanceId": i} for i in InstanceIds]}

    # ---- 容量预留（语义按文档和实测：偏好 open 的运行实例不能改指向；定向预留只收指向它的实例）
    def _usage(self):
        for cr in list(self.reservations.values()):   # 多个线程同时建预留时字典在变
            used = sum(1 for i in list(self.instances.values()) if i.get("CapacityReservationId") == cr["CapacityReservationId"])
            cr["AvailableInstanceCount"] = cr["TotalInstanceCount"] - used

    def _leave(self, iid):
        self.instances[iid].pop("CapacityReservationId", None)
        self._usage()
        self._cover()

    def _cover(self):
        """开放匹配的预留自动收下匹配的运行实例。"""
        self._usage()
        for cr in list(self.reservations.values()):
            if cr["State"] != "active" or cr["InstanceMatchCriteria"] != "open":
                continue
            for inst in list(self.instances.values()):
                if cr["AvailableInstanceCount"] <= 0:
                    break
                spec = inst.get("CapacityReservationSpecification") or {}
                if inst["State"]["Name"] == "running" and not inst.get("CapacityReservationId") \
                        and spec.get("CapacityReservationPreference") == "open" and inst["InstanceType"] == cr["InstanceType"] \
                        and inst["Placement"]["AvailabilityZone"] == cr["AvailabilityZone"]:
                    inst["CapacityReservationId"] = cr["CapacityReservationId"]
                    cr["AvailableInstanceCount"] -= 1

    def create_capacity_reservation(self, **params):
        self.cr_calls.append(params)
        token = params.get("ClientToken")
        if token in self.tokens:
            return {"CapacityReservation": self.reservations[self.tokens[token]]}
        outcome = self.cr_behaviour.pop(0) if self.cr_behaviour else "ok"
        if outcome == "timeout_created" or outcome == "ok":
            cr = {"CapacityReservationId": "cr-0%016x" % random.getrandbits(64), "State": "active",
                  "InstanceType": params["InstanceType"], "AvailabilityZone": params["AvailabilityZone"],
                  "InstanceMatchCriteria": params["InstanceMatchCriteria"], "TotalInstanceCount": params["InstanceCount"],
                  "AvailableInstanceCount": params["InstanceCount"], "EndDate": params.get("EndDate"),
                  "Tags": params["TagSpecifications"][0]["Tags"]}
            self.reservations[cr["CapacityReservationId"]] = cr
            self.tokens[token] = cr["CapacityReservationId"]
            self._cover()
            if outcome == "timeout_created":
                raise ReadTimeoutError(endpoint_url="https://ec2.fake")
            return {"CapacityReservation": cr}
        if outcome == "timeout":
            raise ReadTimeoutError(endpoint_url="https://ec2.fake")
        raise error(outcome, "CreateCapacityReservation")

    def describe_capacity_reservations(self, CapacityReservationIds=None, Filters=None):
        self._usage()
        found = list(self.reservations.values())
        if CapacityReservationIds:
            if [i for i in CapacityReservationIds if i not in self.reservations]:
                raise error("InvalidCapacityReservationId.NotFound", "DescribeCapacityReservations")
            found = [self.reservations[i] for i in CapacityReservationIds]
        for item in Filters or []:
            name, values = item["Name"], item["Values"]
            if name == "state":
                found = [c for c in found if c["State"] in values]
            elif name.startswith("tag:"):
                found = [c for c in found if any(t["Key"] == name[4:] and t["Value"] in values for t in c["Tags"])]
        return {"CapacityReservations": found}

    def modify_instance_capacity_reservation_attributes(self, InstanceId, CapacityReservationSpecification):
        inst = self.instances[InstanceId]
        spec = inst.get("CapacityReservationSpecification") or {}
        if inst["State"]["Name"] == "running" and spec.get("CapacityReservationPreference") == "open":
            raise error("IncorrectInstanceState", "ModifyInstanceCapacityReservationAttributes")
        inst["CapacityReservationSpecification"] = CapacityReservationSpecification
        rid = CapacityReservationSpecification["CapacityReservationTarget"]["CapacityReservationId"]
        self._usage()
        if self.reservations[rid]["State"] == "active" and self.reservations[rid]["AvailableInstanceCount"] > 0:
            inst["CapacityReservationId"] = rid
        self._usage()
        return {"Return": True}

    def cancel_capacity_reservation(self, CapacityReservationId):
        self.reservations[CapacityReservationId]["State"] = "cancelled"
        for inst in self.instances.values():
            if inst.get("CapacityReservationId") == CapacityReservationId:
                inst.pop("CapacityReservationId")
        self._usage()
        return {"Return": True}

    def get_console_output(self, InstanceId, Latest=False):
        text = self.console.get(InstanceId, "")
        return {"InstanceId": InstanceId, "Output": text() if callable(text) else text}

    # ---- 目录
    def describe_availability_zones(self, **kwargs):
        return {"AvailabilityZones": [{"ZoneId": z, "ZoneName": self.region + "abcd"[i]} for i, z in enumerate(azs(self.region))]}

    def describe_instance_type_offerings(self, **kwargs):
        wanted = kwargs["Filters"][0]["Values"]
        out = []
        for itype in wanted:
            offer = OFFERS.get(itype, {}).get(self.region)
            out += [{"InstanceType": itype, "Location": z} for z in azs(self.region, offer[0] if offer else 0)]
        return {"InstanceTypeOfferings": out}

    def describe_instance_types(self, InstanceTypes):
        itype = InstanceTypes[0]
        if itype not in SPECS:
            raise error("InvalidInstanceType", "DescribeInstanceTypes")
        vcpus, mem, gpu, count, gpu_mem = SPECS[itype]
        return {"InstanceTypes": [{"InstanceType": itype, "VCpuInfo": {"DefaultVCpus": vcpus}, "MemoryInfo": {"SizeInMiB": mem * 1024},
                                   "GpuInfo": {"Gpus": [{"Name": gpu, "Manufacturer": "NVIDIA", "Count": count}] if count else [], "TotalGpuMemoryInMiB": gpu_mem * 1024},
                                   "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]}}]}

    def get_spot_placement_scores(self, InstanceTypes, TargetCapacity, RegionNames):
        itype = InstanceTypes[0]
        return {"SpotPlacementScores": [{"Region": r, "Score": OFFERS.get(itype, {}).get(r, (0, 0, 3))[2]} for r in RegionNames]}

    def describe_images(self, ImageIds):
        return {"Images": [{"ImageId": ImageIds[0], "Name": "Deep Learning Base OSS Nvidia Driver GPU AMI (Ubuntu 24.04) 20261225",
                            "RootDeviceName": "/dev/sda1", "ImageOwnerAlias": "amazon", "BlockDeviceMappings": [{"Ebs": {"VolumeSize": 75}}]}]}

    # ---- 启动模板
    def describe_launch_templates(self, **kwargs):
        return {"LaunchTemplates": [{"LaunchTemplateId": i, "LaunchTemplateName": t["name"], "DefaultVersionNumber": t["default"],
                                     "LatestVersionNumber": len(t["versions"]), "CreateTime": datetime.datetime(2026, 12, 28),
                                     "Tags": [{"Key": "app", "Value": "gpu-hunter"}]}
                                    for i, t in self.templates.items()]}

    def describe_launch_template_versions(self, LaunchTemplateId, Versions=None, **kwargs):
        template = self.templates[LaunchTemplateId]
        numbers = range(1, len(template["versions"]) + 1)
        if Versions:
            picked = {"$Default": template["default"], "$Latest": len(template["versions"])}
            numbers = [picked.get(v) or int(v) for v in Versions]
        return {"LaunchTemplateVersions": [{"VersionNumber": n, "VersionDescription": template["versions"][n - 1]["desc"],
                                            "DefaultVersion": n == template["default"], "CreatedBy": "arn:aws:sts::222222222222:assumed-role/x/demo",
                                            "CreateTime": datetime.datetime(2026, 12, 28), "LaunchTemplateData": template["versions"][n - 1]["data"]}
                                           for n in numbers if 0 < n <= len(template["versions"])]}

    def create_launch_template_version(self, LaunchTemplateId, LaunchTemplateData, VersionDescription="", SourceVersion=None):
        template = self.templates[LaunchTemplateId]
        base = {}
        if SourceVersion:
            base = self.describe_launch_template_versions(LaunchTemplateId, [SourceVersion])["LaunchTemplateVersions"][0]["LaunchTemplateData"]
        template["versions"].append({"desc": VersionDescription, "data": dict(base, **LaunchTemplateData)})
        return {"LaunchTemplateVersion": {"VersionNumber": len(template["versions"])}}

    def modify_launch_template(self, LaunchTemplateId, DefaultVersion):
        self.templates[LaunchTemplateId]["default"] = int(DefaultVersion)

    def describe_security_groups(self, **kwargs):
        return {"SecurityGroups": [{"GroupId": f"sg-{region_hash(self.region)}", "GroupName": "gpu-hunter-access",
                                    "Tags": [{"Key": "app", "Value": "gpu-hunter"}]}]}

    def describe_key_pairs(self):
        return {"KeyPairs": [{"KeyName": "gpu-hunter"}, {"KeyName": "team-a"}]}


def region_hash(region):
    return "%08x" % (sum(ord(c) * 31 ** i for i, c in enumerate(region)) % (16 ** 8))


class FakePricing:
    def get_products(self, ServiceCode, Filters, **kwargs):
        values = {f["Field"]: f["Value"] for f in Filters}
        offer = OFFERS.get(values["instanceType"], {}).get(values["regionCode"])
        if not offer:
            return {"PriceList": []}
        return {"PriceList": [json.dumps({"terms": {"OnDemand": {"x": {"priceDimensions": {"y": {"pricePerUnit": {"USD": str(offer[1])}}}}}}})]}


class FakeQuotas:
    values = {}
    requests = []

    def __init__(self, region):
        self.region = region

    def get_service_quota(self, ServiceCode, QuotaCode):
        return {"Quota": {"Value": float(self.values.get((self.region, QuotaCode), 768 if self.region != "eu-south-2" else 0))}}

    def request_service_quota_increase(self, ServiceCode, QuotaCode, DesiredValue):
        record = {"Status": "PENDING", "DesiredValue": DesiredValue, "QuotaCode": QuotaCode, "Region": self.region,
                  "Created": datetime.datetime.now(datetime.timezone.utc)}
        self.requests.append(record)
        return {"RequestedQuota": record}

    def list_requested_service_quota_change_history_by_quota(self, ServiceCode, QuotaCode):
        return {"RequestedQuotas": [r for r in self.requests if r["Region"] == self.region and r["QuotaCode"] == QuotaCode]}


class FakeSTS:
    def get_caller_identity(self):
        return {"Account": "111111111111", "Arn": "arn:aws:sts::111111111111:assumed-role/Admin/demo"}

    def assume_role(self, **kwargs):
        return {"Credentials": {"AccessKeyId": "x", "SecretAccessKey": "y", "SessionToken": "z",
                                "Expiration": datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)}}


class FakeSSM:
    def get_parameter(self, Name, **kwargs):
        if "webhook" in Name:
            raise error("ParameterNotFound", "GetParameter")
        return {"Parameter": {"Value": "ami-0fake0fake0fake00"}}


_resources = threading.local()   # 跨用例复用
_ddb_session, _ddb_lock = [], threading.Lock()


class FakeAWS:
    """作为 awsx 的工厂。moto 的 mock_aws 必须已经启动。"""

    def __init__(self, default="InsufficientInstanceCapacity", chooser_for=None):
        self.ec2, self.default, self.chooser_for = {}, default, chooser_for
        self.started, self.failing = [], set()
        self.on_start = None
        FakeQuotas.values, FakeQuotas.requests = {}, []

    def region(self, name):
        if name not in self.ec2:
            chooser = self.chooser_for(name) if self.chooser_for else None
            self.ec2[name] = FakeEC2(name, default=self.default, chooser=chooser)
        return self.ec2[name]

    def __call__(self, service, region, control):
        if service == "dynamodb-resource":   # 和真实实现一样每个线程一个：resource 的条件表达式生成器不是线程安全的
            if not hasattr(_resources, "ddb"):   # 会话共用：每个线程新建会话要几百毫秒，模拟器会卡
                with _ddb_lock:
                    if not _ddb_session:
                        _ddb_session.append(boto3.session.Session())
                    _resources.ddb = _ddb_session[0].resource("dynamodb", region_name="us-east-1")
            return _resources.ddb
        if service == "ec2":
            return self.region(region)
        if service == "pricing":
            return FakePricing()
        if service == "service-quotas":
            return FakeQuotas(region)
        if service == "stepfunctions":
            return FakeSFN(self, region)
        if service == "sts":
            return FakeSTS()
        if service == "ssm":
            return FakeSSM()
        return boto3.client(service, region_name=region)


class FakeSFN:
    def __init__(self, aws, region):
        self.aws, self.region = aws, region

    def start_execution(self, stateMachineArn, name, input):
        if self.region in self.aws.failing:
            raise error("StateMachineDoesNotExist", "StartExecution")
        payload = json.loads(input)
        self.aws.started.append((self.region, name, payload))
        if self.aws.on_start:
            self.aws.on_start(self.region, payload)
        return {"executionArn": f"arn:aws:states:{self.region}:222222222222:execution:gpu-hunter-loop:{name}"}


def create_table(name="gpu-hunter"):
    ddb = boto3.client("dynamodb", region_name="us-east-1")
    attr = lambda n: {"AttributeName": n, "AttributeType": "S"}
    schema = lambda h, r: [{"AttributeName": h, "KeyType": "HASH"}, {"AttributeName": r, "KeyType": "RANGE"}]
    ddb.create_table(
        TableName=name, BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[attr("pk"), attr("sk"), attr("gsi1pk"), attr("gsi1sk")],
        KeySchema=schema("pk", "sk"),
        GlobalSecondaryIndexes=[{"IndexName": "gsi1", "KeySchema": schema("gsi1pk", "gsi1sk"),
                                 "Projection": {"ProjectionType": "ALL"}}])


def region_item(region, enabled=True, quota=1536):
    zones = azs(region)
    return {
        "pk": f"REGION#{region}", "sk": "CONFIG", "gsi1pk": "REGION", "gsi1sk": region, "region": region,
        "enabled": enabled, "vpc_id": f"vpc-{region_hash(region)}", "security_group_id": f"sg-{region_hash(region)}",
        "key_name": "gpu-hunter", "tags": {},
        "subnets": [{"az_id": z, "az_name": region + "abcd"[i], "subnet_id": f"subnet-{region}-{i + 1}"} for i, z in enumerate(zones)],
        "template": {"id": f"lt-{region_hash(region)}", "name": "gpu-hunter", "version": "$Default"},
        "weights": {}, "launched": {}, "quotas": {"L-DB2E81BA": quota, "L-417A185B": quota},
        "state_machine_arn": f"arn:aws:states:{region}:222222222222:stateMachine:gpu-hunter-loop",
    }


def type_item(itype):
    vcpus, mem, gpu, count, gpu_mem = SPECS[itype]
    offered = OFFERS.get(itype, {})
    return {
        "pk": f"TYPE#{itype}", "sk": "CATALOG", "gsi1pk": "TYPE", "gsi1sk": itype, "type": itype, "enabled": True,
        "vcpus": vcpus, "memory_gib": mem, "gpu_name": f"NVIDIA {gpu}".strip(), "gpu_count": count, "gpu_memory_gib": gpu_mem,
        "quota_code": "L-417A185B" if itype.startswith("p") else "L-DB2E81BA",
        "offered": {r: azs(r, v[0]) for r, v in offered.items()}, "prices": {r: Decimal(str(v[1])) for r, v in offered.items()},
        "added_at": "2026-12-28T00:00:00Z", "discovered_at": store.iso(),
    }


def settings_item(**extra):
    item = {"pk": "SETTINGS", "sk": "GLOBAL", "interval_seconds": 30, "max_count_per_type": 8,
            "account": "111111111111",
            "control_role_arn": ROLE, "bastion": {"host": "10.0.0.10", "user": "ec2-user"}, "watchdog_at": store.now()}
    item.update(extra)
    return item


def seed(regions=("us-east-1", "us-west-2"), types=(E, G), **settings):
    """建表并写入区域、机型和设置。"""
    create_table()
    store.put(settings_item(**settings))
    for itype in types:
        store.put(type_item(itype))
    for region in regions:
        store.put(region_item(region))
        for itype in types:
            offer = OFFERS.get(itype, {}).get(region)
            if offer:
                store.set_weight(region, itype, Decimal(str(round(0.5 * offer[2] / 10 + 0.3 * min(offer[0], 4) / 4, 2))))


def request(rid="r1", need=None, regions=("*",), priority=2, created="2026-12-28T00:00:00Z", **extra):
    need = need or {E: 1}
    item = {"request_id": rid, "owner": "tester", "status": "running", "priority": priority, "need": dict(need),
            "remaining": dict(need), "held": {t: 0 for t in need}, "regions": list(regions), "tags": {},
            "created_at": created, "updated_at": created}
    item.update(extra)
    return store.create_request(item)


def install(aws):
    awsx.configure(role=None)
    awsx.set_factory(aws)


def uninstall():
    awsx.set_factory(None)
    awsx.configure(role=None)
