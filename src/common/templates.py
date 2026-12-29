"""各区域的启动模板：查看版本、基于某个版本改出新版本、切换默认版本。
只处理带 app=gpu-hunter 标签的模板；IAM 也只放行这些。

用户数据里可以带 GPU 闲置探针（gpu_probe.sh）。用户自己的启动脚本和探针分成两段 MIME，
控制台里只编辑自己那一段，改脚本不会把探针弄丢。
"""
import base64
import binascii
import os
import re

from botocore.exceptions import ClientError

VOLUME_TYPES = ("gp3", "gp2", "io2", "io1")
AMI = re.compile(r"^(ami-[0-9a-f]{8,17}|resolve:ssm:/[A-Za-z0-9_.\-/]{3,500})$")
EDITABLE = ("image_id", "key_name", "root_gb", "volume_type", "security_group_ids", "user_data",
            "metadata_hop_limit", "instance_profile", "gpu_probe", "reservation_preference")
PROBE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gpu_probe.sh")
PROBE_MARK = "#!/bin/bash\n# gpu-hunter-probe"
BOUNDARY = "gpu-hunter-userdata"
MIME_HEAD = f'Content-Type: multipart/mixed; boundary="{BOUNDARY}"\nMIME-Version: 1.0\n'
USER_PART = "50-user"
USER_DATA_LIMIT = 16384


class Invalid(ValueError):
    pass


def probe_script():
    with open(PROBE_FILE, encoding="utf-8") as f:
        return f.read()


def _content_type(script):
    for prefix, kind in (("#cloud-config", "text/cloud-config"), ("#cloud-boothook", "text/cloud-boothook"),
                         ("#include", "text/x-include-url"), ("#!", "text/x-shellscript")):
        if script.startswith(prefix):
            return kind
    return "text/plain"


def compose_user_data(user, probe):
    """用户脚本 + 是否带探针 → 实际写进模板的用户数据。"""
    user = user or ""
    if not probe:
        return user
    script = probe_script()
    if not user.strip():
        return script
    if user.lstrip().lower().startswith("content-type:"):
        raise Invalid("启动脚本已经是 MIME 多段格式，没法自动加探针：把探针合进去，或者取消安装探针")
    if BOUNDARY in user:
        raise Invalid(f"启动脚本里不能出现 {BOUNDARY}")
    parts = [("text/x-shellscript", "00-gpu-hunter-probe", script), (_content_type(user), USER_PART, user)]
    body = "".join(f'--{BOUNDARY}\nContent-Type: {kind}; charset="utf-8"\n'
                   f'Content-Disposition: attachment; filename="{name}"\n\n{text}\n' for kind, name, text in parts)
    return f"{MIME_HEAD}\n{body}--{BOUNDARY}--\n"


def split_user_data(text):
    """模板里的用户数据 → (用户脚本, 是否带探针)。"""
    text = text or ""
    if text.startswith(PROBE_MARK):
        return "", True
    if not text.startswith(MIME_HEAD):
        return text, False
    for part in text.split(f"--{BOUNDARY}\n")[1:]:
        head, _, content = part.partition("\n\n")
        if f'filename="{USER_PART}"' in head:
            return content.split(f"\n--{BOUNDARY}--")[0], True
    return "", True


def list_templates(ec2):
    found, kwargs = [], {"Filters": [{"Name": "tag:app", "Values": ["gpu-hunter"]}]}
    while True:
        resp = ec2.describe_launch_templates(**kwargs)
        found += [{"id": t["LaunchTemplateId"], "name": t["LaunchTemplateName"],
                   "default_version": t["DefaultVersionNumber"], "latest_version": t["LatestVersionNumber"],
                   "created_at": t["CreateTime"].isoformat() if t.get("CreateTime") else ""}
                  for t in resp["LaunchTemplates"]]
        if not resp.get("NextToken"):
            return sorted(found, key=lambda t: t["name"])
        kwargs["NextToken"] = resp["NextToken"]


def _decode(user_data):
    if not user_data:
        return ""
    try:
        return base64.b64decode(user_data).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return user_data


def summarize(data):
    mappings = data.get("BlockDeviceMappings") or []
    root = next((m for m in mappings if m.get("Ebs")), {})
    profile = data.get("IamInstanceProfile") or {}
    user, probe = split_user_data(_decode(data.get("UserData")))
    reservation = data.get("CapacityReservationSpecification") or {}
    return {
        "image_id": data.get("ImageId", ""), "instance_type": data.get("InstanceType", ""),
        "key_name": data.get("KeyName", ""), "root_device": root.get("DeviceName", ""),
        "root_gb": root.get("Ebs", {}).get("VolumeSize"), "volume_type": root.get("Ebs", {}).get("VolumeType", ""),
        "encrypted": root.get("Ebs", {}).get("Encrypted"),
        "security_group_ids": data.get("SecurityGroupIds") or [],
        "user_data": user, "gpu_probe": probe,
        "reservation_preference": "targeted" if reservation.get("CapacityReservationTarget")
        else reservation.get("CapacityReservationPreference") or "open",
        "metadata_hop_limit": (data.get("MetadataOptions") or {}).get("HttpPutResponseHopLimit"),
        "http_tokens": (data.get("MetadataOptions") or {}).get("HttpTokens", ""),
        "instance_profile": profile.get("Name") or profile.get("Arn", ""),
    }


def versions(ec2, template_id):
    found, kwargs = [], {"LaunchTemplateId": template_id}
    while True:
        resp = ec2.describe_launch_template_versions(**kwargs)
        for v in resp["LaunchTemplateVersions"]:
            found.append({"version": v["VersionNumber"], "description": v.get("VersionDescription", ""),
                          "default": v.get("DefaultVersion", False), "created_by": v.get("CreatedBy", ""),
                          "created_at": v["CreateTime"].isoformat() if v.get("CreateTime") else "",
                          "data": summarize(v["LaunchTemplateData"])})
        if not resp.get("NextToken"):
            return sorted(found, key=lambda v: v["version"], reverse=True)
        kwargs["NextToken"] = resp["NextToken"]


def image_info(ec2, ssm, image_id):
    """解析 resolve:ssm: 或 AMI ID，返回名称、根设备名、快照大小和属主。"""
    ami = image_id
    if image_id.startswith("resolve:ssm:"):
        ami = ssm.get_parameter(Name=image_id[len("resolve:ssm:"):])["Parameter"]["Value"]
    images = ec2.describe_images(ImageIds=[ami]).get("Images", [])
    if not images:
        raise Invalid(f"这个区域找不到镜像 {ami}")
    image = images[0]
    mappings = [m for m in image.get("BlockDeviceMappings", []) if m.get("Ebs")]
    return {"image_id": ami, "name": image.get("Name", ""), "root_device": image.get("RootDeviceName", "/dev/sda1"),
            "min_gb": mappings[0]["Ebs"].get("VolumeSize", 0) if mappings else 0,
            "owner": image.get("ImageOwnerAlias") or image.get("OwnerId", "")}


def check_changes(changes, bulk=False):
    unknown = set(changes) - set(EDITABLE)
    if unknown:
        raise Invalid("不能修改的字段: " + ", ".join(sorted(unknown)))
    if "image_id" in changes and not AMI.match(str(changes["image_id"])):
        raise Invalid("镜像要填 ami-xxxx 或 resolve:ssm:/aws/service/...")
    if "root_gb" in changes:
        if not isinstance(changes["root_gb"], int) or not 8 <= changes["root_gb"] <= 16384:
            raise Invalid("根盘大小要在 8 到 16384 GiB 之间")
    if "volume_type" in changes and changes["volume_type"] not in VOLUME_TYPES:
        raise Invalid("卷类型只能是 " + ", ".join(VOLUME_TYPES))
    if "metadata_hop_limit" in changes:
        if not isinstance(changes["metadata_hop_limit"], int) or not 1 <= changes["metadata_hop_limit"] <= 64:
            raise Invalid("元数据跳数要在 1 到 64 之间")
    if "user_data" in changes:
        if not isinstance(changes["user_data"], str) or len(changes["user_data"].encode()) > USER_DATA_LIMIT:
            raise Invalid("用户数据最多 16 KB")
    if "gpu_probe" in changes and not isinstance(changes["gpu_probe"], bool):
        raise Invalid("gpu_probe 应该是 true 或 false")
    if "reservation_preference" in changes and changes["reservation_preference"] not in ("none", "open"):
        raise Invalid("容量预留偏好只能是 none 或 open")
    if "security_group_ids" in changes:
        groups = changes["security_group_ids"]
        if not isinstance(groups, list) or not groups or not all(re.match(r"^sg-[0-9a-f]+$", str(g)) for g in groups):
            raise Invalid("安全组要填 sg- 开头的 ID 列表")
    if bulk:
        if "security_group_ids" in changes:
            raise Invalid("安全组 ID 每个区域不同，不能批量修改")
        if str(changes.get("image_id", "")).startswith("ami-"):
            raise Invalid("AMI ID 每个区域不同，批量修改请用 resolve:ssm: 参数")


def new_version(ec2, ssm, template_id, source_version, changes, description=""):
    """在 source_version 基础上改出一个新版本，返回版本号。"""
    check_changes(changes)
    source = ec2.describe_launch_template_versions(LaunchTemplateId=template_id,
                                                   Versions=[str(source_version)])["LaunchTemplateVersions"]
    if not source:
        raise Invalid(f"找不到版本 {source_version}")
    current = source[0]["LaunchTemplateData"]
    data = {}
    if "image_id" in changes:
        data["ImageId"] = changes["image_id"]
    if "key_name" in changes and changes["key_name"]:
        data["KeyName"] = changes["key_name"]
    if "security_group_ids" in changes:
        data["SecurityGroupIds"] = changes["security_group_ids"]
    if "metadata_hop_limit" in changes:
        data["MetadataOptions"] = dict(current.get("MetadataOptions") or {}, HttpTokens="required",
                                       HttpPutResponseHopLimit=changes["metadata_hop_limit"])
        data["MetadataOptions"].pop("State", None)
    if "instance_profile" in changes and changes["instance_profile"]:
        data["IamInstanceProfile"] = {"Name": changes["instance_profile"]}
    if "reservation_preference" in changes:
        data["CapacityReservationSpecification"] = {"CapacityReservationPreference": changes["reservation_preference"]}
    if {"root_gb", "volume_type", "image_id"} & set(changes):
        data["BlockDeviceMappings"] = _mappings(ec2, ssm, current, changes)
    composed = None
    if "user_data" in changes or "gpu_probe" in changes:
        user, probe = split_user_data(_decode(current.get("UserData")))
        composed = compose_user_data(changes.get("user_data", user), changes.get("gpu_probe", probe))
        if len(composed.encode()) > USER_DATA_LIMIT:
            raise Invalid("启动脚本加上探针超过 16 KB，缩短脚本或取消安装探针")
        if composed:
            data["UserData"] = base64.b64encode(composed.encode()).decode()
    kwargs = {"LaunchTemplateId": template_id, "LaunchTemplateData": data,
              "VersionDescription": (description or "console")[:255]}
    clearing = [name for field, name in (("key_name", "KeyName"), ("instance_profile", "IamInstanceProfile"))
                if field in changes and not changes[field] and current.get(name)]
    if composed == "" and current.get("UserData"):
        clearing.append("UserData")
    if clearing:
        # 继承来源版本时删不掉字段，改成提交完整内容
        full = dict(current, **data)
        for name in clearing:
            full.pop(name, None)
        kwargs["LaunchTemplateData"] = full
    else:
        kwargs["SourceVersion"] = str(source_version)
        if not data:
            raise Invalid("没有任何改动")
    try:
        return ec2.create_launch_template_version(**kwargs)["LaunchTemplateVersion"]["VersionNumber"]
    except ClientError as err:
        raise Invalid(err.response["Error"].get("Message", err.response["Error"]["Code"]))


def _mappings(ec2, ssm, current, changes):
    """根卷要挂在镜像自己的根设备名上，写错会多出一块盘。"""
    image_id = changes.get("image_id") or current.get("ImageId", "")
    mappings = [dict(m) for m in current.get("BlockDeviceMappings") or []]
    root = next((m for m in mappings if m.get("Ebs")), None)
    if root is None:
        root = {"DeviceName": "/dev/sda1", "Ebs": {"VolumeType": "gp3", "DeleteOnTermination": True, "Encrypted": True}}
        mappings.insert(0, root)
    ebs = dict(root.get("Ebs") or {})
    if "root_gb" in changes:
        ebs["VolumeSize"] = changes["root_gb"]
    if "volume_type" in changes:
        ebs["VolumeType"] = changes["volume_type"]
        if changes["volume_type"] not in ("gp3", "io1", "io2"):
            ebs.pop("Iops", None)
        if changes["volume_type"] != "gp3":
            ebs.pop("Throughput", None)
    root["Ebs"] = ebs
    if image_id:
        info = image_info(ec2, ssm, image_id)
        root["DeviceName"] = info["root_device"]
        if ebs.get("VolumeSize") and ebs["VolumeSize"] < info["min_gb"]:
            raise Invalid(f"根盘 {ebs['VolumeSize']} GiB 小于镜像要求的 {info['min_gb']} GiB")
    return mappings


def set_default(ec2, template_id, version):
    try:
        ec2.modify_launch_template(LaunchTemplateId=template_id, DefaultVersion=str(version))
    except ClientError as err:
        raise Invalid(err.response["Error"].get("Message", err.response["Error"]["Code"]))
