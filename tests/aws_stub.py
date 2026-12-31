"""测试部署和拆除脚本用的假 aws 命令：测试进程里起一个小服务，PATH 里的 aws 只用 curl 把参数转过来
（脚本里一次部署或拆除要调上百次 aws，每次起一个 Python 太慢）。按 state 描述的账号回答查询，记下每次调用。

只实现脚本做判断时用到的查询。查单个资源是否存在的接口（Lambda、状态机等）一律回“不存在”。
"""
import json
import shlex
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jmespath

# 操作 → 返回里放列表的键
LISTS = {
    "describe-vpcs": "Vpcs", "describe-subnets": "Subnets", "describe-security-groups": "SecurityGroups",
    "describe-security-group-rules": "SecurityGroupRules", "describe-route-tables": "RouteTables",
    "describe-network-acls": "NetworkAcls", "describe-nat-gateways": "NatGateways",
    "describe-vpc-endpoints": "VpcEndpoints", "describe-internet-gateways": "InternetGateways",
    "describe-egress-only-internet-gateways": "EgressOnlyInternetGateways", "describe-vpn-gateways": "VpnGateways",
    "describe-transit-gateway-vpc-attachments": "TransitGatewayVpcAttachments",
    "describe-network-interfaces": "NetworkInterfaces", "describe-capacity-reservations": "CapacityReservations",
    "describe-vpc-peering-connections": "VpcPeeringConnections", "describe-addresses": "Addresses",
    "describe-launch-templates": "LaunchTemplates", "describe-key-pairs": "KeyPairs", "describe-volumes": "Volumes",
    "describe-iam-instance-profile-associations": "IamInstanceProfileAssociations",
    "describe-load-balancers": "LoadBalancers", "describe-log-groups": "logGroups",
    "list-event-source-mappings": "EventSourceMappings", "list-buckets": "Buckets",
}

SHIM = r"""#!/bin/bash
res=$(printf '%s\0' "$@" | curl -sS --max-time 30 --noproxy '*' --data-binary @- http://127.0.0.1:PORT/) || exit 255
code=${res%%$'\n'*}; rest=${res#*$'\n'}; err=${rest%%$'\n'*}; out=${rest#*$'\n'}; out=${out%$'\n'.}
[ -z "$err" ] || printf '%s\n' "$err" >&2
[ -z "$out" ] || printf '%s\n' "$out"
exit "$code"
"""


def matches(item, filters):
    tags = {t["Key"]: t["Value"] for t in item.get("Tags") or []}
    for name, values in filters:
        if name.startswith("tag:") and tags.get(name[4:]) not in values:
            return False
        if name == "vpc-id" and item.get("VpcId") not in values:
            return False
        if name == "cidr" and item.get("CidrBlock") not in values:
            return False
    return True


def text(value):
    """AWS CLI 的 --output text：列表一行，用制表符隔开；列表里套列表一项一行。"""
    if value is None:
        return "None"
    if isinstance(value, list):
        if any(isinstance(v, list) for v in value):
            return "\n".join(text(v) for v in value)
        return "\t".join(text(v) for v in value)
    return str(value)


def respond(service, operation, args, state):
    region = args.get("--region", [""])[0]
    filters = []
    for raw in args.get("--filters", []) + args.get("--filter", []):
        name, _, values = raw.partition(",Values=")
        filters.append((name[len("Name="):], values.split(",")))
    if operation == "get-caller-identity":
        return {"Account": "222222222222"}
    if operation == "describe-regions":
        return {"Regions": [{"RegionName": r} for r in state.get("regions", ["us-east-1"])]}
    if operation == "list-roles":
        return {"Roles": [{"RoleName": n} for n in state.get("roles", {})]}
    if operation == "list-role-tags":
        tags = state.get("roles", {}).get(args["--role-name"][0])
        return None if tags is None else {"Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}
    if operation == "list-tables":
        return {"TableNames": list(state.get("tables", {}).get(region, {}))}
    if operation == "list-tags-of-resource":
        parts = args["--resource-arn"][0].split(":")
        tags = state.get("tables", {}).get(parts[3], {}).get(parts[5].split("/", 1)[1])
        return None if tags is None else {"Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}
    if operation == "describe-instances":
        found = [i for i in state.get("instances", {}).get(region, []) if matches(i, filters)]
        return {"Reservations": [{"Instances": found}] if found else []}
    if operation in LISTS:
        found = state.get(operation, {}).get(region, []) if service != "elb" else []
        key = "LoadBalancerDescriptions" if service == "elb" else LISTS[operation]
        return {key: [i for i in found if matches(i, filters)]}
    return None


def answer(argv, state):
    """返回 (退出码, 错误信息, 标准输出)。"""
    service, operation, args, key = argv[0], argv[1], {}, None
    for word in argv[2:]:
        if word.startswith("--"):
            key = word
            args[key] = []
        elif key:
            args[key].append(word)
    if operation in state.get("fail", []):   # 模拟限流、没权限
        return 254, f"An error occurred (Throttling) when calling {operation}: Rate exceeded", ""
    found = respond(service, operation, args, state)
    if found is None:
        if operation.startswith(("get-", "describe-", "list-", "head-")):
            return 254, f"An error occurred (NotFound) when calling {operation}", ""
        return 0, "", ""
    if "--query" in args:
        found = jmespath.search(args["--query"][0], found)
    if args.get("--output", ["json"])[0] == "text":
        return 0, "", "" if found in ([], "") else text(found)
    return 0, "", json.dumps(found)


class Stub:
    """state 是假账号；calls 是每次调用的参数；policies 是写进角色的策略。"""

    def __init__(self):
        self.state, self.calls, self.policies, lock = {}, [], {}, threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                argv = self.rfile.read(int(self.headers["Content-Length"])).decode().split("\0")[:-1]
                with lock:
                    stub.calls.append(" ".join(argv))
                    if argv[1] == "put-role-policy":
                        values = dict(zip(argv, argv[1:]))
                        stub.policies[values["--role-name"]] = json.loads(values["--policy-document"])
                    code, err, out = answer(argv, stub.state)
                body = f"{code}\n{err}\n{out}\n.".encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def install(self, directory):
        """在 directory 里放一个叫 aws 的脚本，调用者把它放进 PATH。"""
        path = f"{directory}/aws"
        with open(path, "w", encoding="utf-8") as f:
            f.write(SHIM.replace("PORT", shlex.quote(str(self.server.server_port))))
        import os
        os.chmod(path, 0o755)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
