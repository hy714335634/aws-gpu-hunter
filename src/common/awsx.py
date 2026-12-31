"""取 AWS 客户端的唯一入口。

Lambda 用自身角色；控制台按所选 profile（云上是实例角色），本机运行时再扮演 gpu-hunter-operator-role。全进程共用一个会话：客户端是线程安全的，
按服务、区域缓存后各线程共用。给每个线程建会话的话，每个会话都要再解析一遍 EC2 的接口模型，
区域多时控制器 512MB 内存会用完。resource 不是线程安全的，DynamoDB 仍然每个线程一个。
操作 EC2 和 Step Functions 的接口经 control role 访问。测试和本地演示用 set_factory 换成假实现。
"""
import gzip
import os
import threading
import time

import boto3
import botocore.session
from botocore.config import Config
from botocore.credentials import RefreshableCredentials

TABLE_REGION = os.environ.get("TABLE_REGION") or "us-east-1"
CONFIG = Config(connect_timeout=3, read_timeout=12, tcp_keepalive=True, max_pool_connections=20,
                retries={"mode": "standard", "total_max_attempts": 4})
_state = {"profile": None, "role": os.environ.get("CONTROL_ROLE_ARN") or None, "base": None, "generation": 0, "factory": None}
_shared = {"generation": None, "session": None, "clients": {}}
_lock = threading.RLock()          # 会话只在持锁时用来建客户端
_local = threading.local()
_creds = {}
_creds_lock = threading.Lock()


def configure(profile=None, role=None, base=None):
    """切换 profile、control role 或 base 角色（所有调用都以它的身份发出）。下一次取客户端时重建会话。"""
    _state.update(profile=profile, role=role, base=base)
    _state["generation"] += 1
    with _creds_lock:
        _creds.clear()


def set_factory(factory):
    """factory(service, region, control) -> 客户端或 resource。传 None 恢复真实实现。"""
    _state["factory"] = factory
    _state["generation"] += 1


def generation():
    """连接换过（profile、角色或测试实现）就加一，缓存据此作废。"""
    return _state["generation"]


def control_role():
    return _state["role"]


def profile():
    return _state["profile"]


def session():
    """当前配置的共享会话。"""
    with _lock:
        if _shared["generation"] != _state["generation"]:
            name = _state["profile"]
            current = boto3.session.Session(profile_name=name) if name else boto3.session.Session()
            if _state["base"]:
                current = _role_session(current, _state["base"])
            _shared.update(generation=_state["generation"], clients={}, session=current)
        return _shared["session"]


def _role_session(source, role):
    """扮演 role 的会话，凭证快到期时 botocore 自动续。"""
    sts = source.client("sts", region_name=TABLE_REGION, endpoint_url=f"https://sts.{TABLE_REGION}.amazonaws.com",
                        config=CONFIG)

    def fetch():
        creds = sts.assume_role(RoleArn=role, RoleSessionName="gpu-hunter-console")["Credentials"]
        return {"access_key": creds["AccessKeyId"], "secret_key": creds["SecretAccessKey"],
                "token": creds["SessionToken"], "expiry_time": creds["Expiration"].isoformat()}

    core = botocore.session.get_session()
    # botocore 没有公开的设置方法，这是给会话换可续期凭证的通行做法
    core._credentials = RefreshableCredentials.create_from_metadata(fetch(), fetch, "sts-assume-role")
    return boto3.session.Session(botocore_session=core)


def _assumed():
    """control role 的临时凭证，进程内共享，到期前 5 分钟刷新。"""
    role = _state["role"]
    with _creds_lock:
        creds = _creds.get(role)
        if not creds or time.time() > creds["Expiration"].timestamp() - 300:
            with _lock:
                sts = session().client("sts", region_name=TABLE_REGION,
                                       endpoint_url=f"https://sts.{TABLE_REGION}.amazonaws.com", config=CONFIG)
            creds = sts.assume_role(RoleArn=role, RoleSessionName="gpu-hunter")["Credentials"]
            _creds[role] = creds
        return creds


def source_identity(profile=None):
    """profile 本身的身份。单独建会话查，不改正在用的共享会话。"""
    if _state["factory"]:
        return _state["factory"]("sts", TABLE_REGION, False).get_caller_identity()
    source = boto3.session.Session(profile_name=profile) if profile else boto3.session.Session()
    return source.client("sts", region_name=TABLE_REGION, endpoint_url=f"https://sts.{TABLE_REGION}.amazonaws.com",
                         config=CONFIG).get_caller_identity()


def client(service, region, control=False, config=None):
    """control=True 表示用 control role 操作资源。没有配置时就用当前凭证。"""
    if _state["factory"]:
        return _state["factory"](service, region, control)
    extra, stamp = {}, None
    if control and _state["role"]:
        creds = _assumed()
        stamp = creds["AccessKeyId"]
        extra = {"aws_access_key_id": creds["AccessKeyId"], "aws_secret_access_key": creds["SecretAccessKey"],
                 "aws_session_token": creds["SessionToken"]}
    key = (service, region, stamp is not None, id(config))
    with _lock:
        shared = session()
        hit = _shared["clients"].get(key)
        if not hit or hit[0] != stamp:      # 临时凭证换了就重建，旧客户端随之丢掉
            if service == "sts":
                extra["endpoint_url"] = f"https://sts.{region}.amazonaws.com"
            hit = (stamp, shared.client(service, region_name=region, config=config or CONFIG, **extra))
            _shared["clients"][key] = hit
        return hit[1]


def paginate(call, key, **kwargs):
    """按 NextToken 翻完所有页，返回 key 下的全部条目。EC2 带过滤条件时某一页可能是空的，不能只看第一页。"""
    found = []
    while True:
        resp = call(**kwargs)
        found += resp.get(key, [])
        if not resp.get("NextToken"):
            return found
        kwargs["NextToken"] = resp["NextToken"]


def instances(ec2, **kwargs):
    return [i for r in paginate(ec2.describe_instances, "Reservations", **kwargs) for i in r.get("Instances", [])]


def _accept_gzip(request, **_):
    request.headers["Accept-Encoding"] = "gzip"


def _gunzip(response_dict, **_):
    # botocore 不解压响应。在解析前解压；CRC 校验看的是原始字节，不受影响
    if (response_dict.get("headers") or {}).get("content-encoding") == "gzip":
        response_dict["body"] = gzip.decompress(response_dict["body"])


def compressed(client):
    """让 DynamoDB 返回 gzip：节点、任务这类数据能压到十分之一左右，从本机访问时少传很多。"""
    client.meta.events.register("before-send.dynamodb", _accept_gzip)
    client.meta.events.register("before-parse.dynamodb", _gunzip)
    return client


def dynamodb():
    if _state["factory"]:
        return _state["factory"]("dynamodb-resource", TABLE_REGION, False)
    if getattr(_local, "generation", None) != _state["generation"]:
        with _lock:
            _local.ddb = session().resource("dynamodb", region_name=TABLE_REGION, config=CONFIG)
            compressed(_local.ddb.meta.client)
            _local.generation = _state["generation"]
    return _local.ddb
