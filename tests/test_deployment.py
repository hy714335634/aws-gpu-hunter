"""部署标识：脚本认哪一套部署、配置文件用错了能不能发现、拆除前的拦截；控制台和 Lambda 只认本部署的资源。"""
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "ACCOUNT_ID=222222222222\nCONTROL_REGION=us-east-1\n"
RESOLVE = '. "{lib}"; CONFIG_FILE="{config}"; APPLY={apply}; load_config; resolve_deployment {mode}; printf "%s|%s|%s" "$PREFIX" "$KEY_NAME" "$DEPLOY_NEW"'


def app_tags(deployment=""):
    tags = {"app": "gpu-hunter"}
    if deployment:
        tags["gpu-hunter:deployment"] = deployment
    return tags


def tag_list(deployment=""):
    return [{"Key": k, "Value": v} for k, v in app_tags(deployment).items()]


def account(*deployments, **more):
    """deployments: (ID, 控制面区域, 网段)。ID 为空表示旧版本部署。"""
    state = {"roles": {}, "tables": {}}
    for deployment, region, cidr in deployments:
        prefix = f"gpu-hunter-{deployment}" if deployment else "gpu-hunter"
        state["roles"][f"{prefix}-control"] = dict(app_tags(deployment), **{
            "gpu-hunter:control-region": region, "gpu-hunter:vpc-cidr": cidr})
        state["roles"][f"{prefix}-console-control"] = app_tags(deployment)
        state["tables"].setdefault(region, {})[prefix] = app_tags(deployment)
    state.update(more)
    return state


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class ScriptTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import aws_stub
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.stub = aws_stub.Stub()
        self.addCleanup(self.stub.close)
        self.stub.install(self.tmp.name)
        self.config = pathlib.Path(self.tmp.name) / "config.env"

    def run_bash(self, script, state, stdin=""):
        self.stub.state, self.stub.calls[:], self.stub.policies = state, [], {}
        env = dict(os.environ, PATH=f"{self.tmp.name}{os.pathsep}{os.environ['PATH']}", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(["bash", "-c", script], input=stdin, capture_output=True, text=True, timeout=120, env=env)

    def assert_nothing_changed(self):
        changing = [c for c in self.stub.calls
                    if re.match(r"^\S+ (delete|create|terminate|release|revoke|reject|replace|detach|put|update|stop|cancel|disassociate)-", c)]
        self.assertEqual(changing, [])

    def resolve(self, state, extra="", mode="deploy", apply=0):
        self.config.write_text(BASE + extra, encoding="utf-8")
        return self.run_bash(RESOLVE.format(lib=ROOT / "deploy" / "lib.sh", config=self.config, apply=apply, mode=mode), state)

    def destroy(self, state, args="", stdin="", extra="DEPLOYMENT_ID=auto\n"):
        self.config.write_text(BASE + extra, encoding="utf-8")
        script = f"bash {shlex.quote(str(ROOT / 'deploy' / 'destroy.sh'))} --config {shlex.quote(str(self.config))} {args}"
        return self.run_bash(script, state, stdin)

    def test_first_deploy_generates_an_id_and_writes_it_back(self):
        dry = self.resolve(account())
        self.assertEqual(dry.stdout, "gpu-hunter-new000|gpu-hunter-new000|1", dry.stderr)
        self.assertNotIn("DEPLOYMENT_ID", self.config.read_text(encoding="utf-8"))
        out = self.resolve(account(), "DEPLOYMENT_ID=auto\n", apply=1)
        prefix, key, new = out.stdout.split("|")
        self.assertRegex(prefix, r"^gpu-hunter-(?=[a-f]*[0-9])[0-9a-f]{6}$", out.stderr)
        self.assertEqual((key, new), (prefix, "1"))
        written = self.config.read_text(encoding="utf-8")
        self.assertIn(f"DEPLOYMENT_ID={prefix.rsplit('-', 1)[1]}", written)
        self.assertNotIn("DEPLOYMENT_ID=auto", written)

    def test_existing_deployment_is_reused_and_others_are_left_alone(self):
        state = account(("abc123", "us-east-1", "10.200.0.0/18"), ("def456", "us-west-2", "10.201.0.0/18"))
        out = self.resolve(state, "KEY_NAME=mine\n")
        self.assertEqual(out.stdout, "gpu-hunter-abc123|mine|0", out.stderr)
        second = self.resolve(state, "DEPLOYMENT_ID=prod01\n")
        self.assertEqual(second.stdout, "gpu-hunter-prod01|gpu-hunter-prod01|1", second.stderr)
        legacy = self.resolve(account(("", "us-east-1", "10.200.0.0/18")))
        self.assertEqual(legacy.stdout, "gpu-hunter|gpu-hunter|0", legacy.stderr)

    def test_config_that_does_not_fit_is_refused(self):
        state = account(("abc123", "us-east-1", "10.200.0.0/18"), ("def456", "us-west-2", "10.201.0.0/18"))
        for extra, mode, message in (
                ("DEPLOYMENT_ID=def456\n", "deploy", "控制面区域是 us-west-2"),
                ("CONTROL_REGION=eu-west-1\n", "destroy", "没有部署"),
                ("DEPLOYMENT_ID=zzz999\nCONTROL_REGION=us-west-2\n", "deploy", None),
                ("DEPLOYMENT_ID=console\n", "deploy", "至少有一个数字")):
            out = self.resolve(state, extra, mode)
            if message is None:
                self.assertEqual(out.returncode, 0, out.stderr)
                continue
            self.assertNotEqual(out.returncode, 0, extra)
            self.assertIn(message, out.stderr, extra)
        two = account(("abc123", "us-east-1", "10.200.0.0/18"), ("def456", "us-east-1", "10.201.0.0/18"))
        out = self.resolve(two)
        self.assertIn("有多套部署", out.stderr)
        # 网段改了而且还有 VPC：多半是另一套部署的配置文件
        with_vpc = account(("abc123", "us-east-1", "10.200.0.0/18"), **{"describe-vpcs": {"us-east-1": [
            {"VpcId": "vpc-1", "CidrBlock": "10.200.0.0/26", "Tags": tag_list("abc123")}]}})
        out = self.resolve(with_vpc, "VPC_CIDR=10.210.0.0/18\n")
        self.assertIn("VPC_CIDR 是 10.200.0.0/18", out.stderr)

    def platform(self, **extra):
        state = account(("abc123", "us-east-1", "10.200.0.0/18"), **{"describe-vpcs": {"us-east-1": [
            {"VpcId": "vpc-1", "CidrBlock": "10.200.0.0/26", "Tags": tag_list("abc123")}]}})
        state.update(extra)
        return state

    def policies(self, state, extra):
        self.config.write_text(BASE + extra, encoding="utf-8")
        script = f"bash {shlex.quote(str(ROOT / 'deploy' / '01-iam.sh'))} --config {shlex.quote(str(self.config))} --apply"
        out = self.run_bash(script, state)
        self.assertEqual(out.returncode, 0, out.stderr)
        return {name: {s.get("Sid"): s for s in doc["Statement"]} for name, doc in self.stub.policies.items()}

    def test_roles_only_reach_their_own_deployment(self):
        new = self.policies(account(), "DEPLOYMENT_ID=abc123\n")
        instance = new["gpu-hunter-abc123-worker-role"]["Instance"]["Condition"]
        self.assertEqual(instance["StringEquals"]["aws:RequestTag/gpu-hunter:deployment"], "abc123")
        self.assertNotIn("Null", instance)
        release = new["gpu-hunter-abc123-control"]["ReleaseSurplusInstances"]["Condition"]
        self.assertEqual(release["StringEquals"]["aws:ResourceTag/gpu-hunter:deployment"], "abc123")
        # 旧版本部署原地更新：名字不变，只认没有部署标签的资源
        old = self.policies(account(("", "us-east-1", "10.200.0.0/18")), "DEPLOYMENT_ID=auto\n")
        for role, sid, key in (("gpu-hunter-worker-role", "Instance", "aws:RequestTag"),
                               ("gpu-hunter-worker-role", "OurNetworkAndTemplates", "ec2:ResourceTag"),
                               ("gpu-hunter-control", "ReleaseSurplusInstances", "aws:ResourceTag"),
                               ("gpu-hunter-console-control", "ReleaseOurInstances", "aws:ResourceTag")):
            condition = old[role][sid]["Condition"]
            self.assertEqual(condition["Null"], {f"{key}/gpu-hunter:deployment": "true"}, (role, sid))
        self.assertIn("DEPLOYMENT_ID=legacy", self.config.read_text(encoding="utf-8"))

    def test_destroy_stops_when_the_config_range_does_not_match_the_vpc(self):
        out = self.destroy(self.platform(), "--apply", "abc123\n", extra="VPC_CIDR=10.210.0.0/18\n")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("对不上", out.stderr)
        self.assert_nothing_changed()

    def test_destroy_touches_nothing_while_others_use_the_vpc(self):
        state = self.platform(**{"describe-security-groups": {"us-east-1": [
            {"GroupId": "sg-team", "GroupName": "team-app", "VpcId": "vpc-1"}]}})
        dry = self.destroy(state)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("sg-team", dry.stderr)
        self.assertIn("加 -f", dry.stderr)
        refused = self.destroy(state, "--apply", "abc123\n")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("别人的资源", refused.stderr)
        unconfirmed = self.destroy(state, "--apply -f", "yes\n")
        self.assertIn("没有确认", unconfirmed.stderr)
        self.assert_nothing_changed()

    def test_destroy_force_refuses_other_services_and_deletes_only_listed_things(self):
        managed = self.platform(**{"describe-network-interfaces": {"us-east-1": [
            {"NetworkInterfaceId": "eni-db", "VpcId": "vpc-1", "Status": "in-use", "RequesterManaged": True,
             "Description": "RDSNetworkInterface"}]}})
        out = self.destroy(managed, "--apply -f", "abc123\n")
        self.assertIn("-f 也不删", out.stderr)
        self.assert_nothing_changed()
        foreign = self.platform(**{"describe-security-groups": {"us-east-1": [
            {"GroupId": "sg-team", "GroupName": "team-app", "VpcId": "vpc-1"}]}})
        out = self.destroy(foreign, "--apply -f", "abc123\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        deleted = [c for c in self.stub.calls if c.startswith("ec2 delete-security-group")]
        self.assertEqual(len(deleted), 1, deleted)
        self.assertIn("sg-team", deleted[0])


    def test_half_finished_deploy_can_still_be_resumed_and_removed(self):
        # 只建出部分角色（还没记控制面区域）时，按 ID 认得出
        state = {"roles": {"gpu-hunter-abc123-console-role": app_tags("abc123")}, "tables": {}}
        out = self.resolve(state, "DEPLOYMENT_ID=abc123\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("上次部署没做完", out.stderr)
        self.assertNotIn("新部署）", out.stderr)
        out = self.destroy(state, "--apply", "abc123\n", extra="DEPLOYMENT_ID=abc123\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("找不到", out.stderr)
        self.assertIn("拆除完成", out.stderr)

    def test_destroy_stops_on_errors_instead_of_reporting_nothing_there(self):
        for operation in ("describe-addresses", "get-function"):
            out = self.destroy(self.platform(fail=[operation]), "--apply", "abc123\n")
            self.assertNotEqual(out.returncode, 0, operation)
            self.assertNotIn("拆除完成", out.stderr, operation)

    def test_destroy_keeps_a_peered_network_and_remembers_the_deployment(self):
        state = self.platform(**{"describe-vpc-peering-connections": {"us-east-1": [
            {"VpcPeeringConnectionId": "pcx-1", "Status": {"Code": "active"}, "AccepterVpcInfo": {"VpcId": "vpc-1"}}]}})
        out = self.destroy(state, "--apply", "abc123\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("保留网络", out.stderr)
        self.assertIn("DEPLOYMENT_ID=abc123", self.config.read_text(encoding="utf-8"))
        self.assertEqual([c for c in self.stub.calls if c.startswith("ec2 delete-vpc ")], [])
        state["describe-vpc-peering-connections"]["us-east-1"][0]["Status"]["Code"] = "pending-acceptance"
        out = self.destroy(state, "--apply --delete-peering", "abc123\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        removed = [c for c in self.stub.calls if "vpc-peering-connection " in c and not c.startswith("ec2 describe")]
        self.assertEqual(removed, ["ec2 reject-vpc-peering-connection --region us-east-1 --vpc-peering-connection-id pcx-1"])


class DeploymentNamesTest(unittest.TestCase):
    def test_python_side_uses_the_same_names_and_tags(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import fakes  # noqa: F401
        import deployment
        with patch.dict(os.environ, {"DEPLOYMENT_ID": "abc123"}):
            self.assertEqual(deployment.prefix(), "gpu-hunter-abc123")
            self.assertTrue(deployment.mine({"Tags": tag_list("abc123")}))
            self.assertFalse(deployment.mine({"Tags": tag_list()}))
            self.assertFalse(deployment.mine({"Tags": tag_list("def456")}))
        with patch.dict(os.environ, {"DEPLOYMENT_ID": ""}):
            self.assertEqual(deployment.prefix(), "gpu-hunter")
            self.assertTrue(deployment.mine({"Tags": tag_list()}))
            self.assertFalse(deployment.mine({"Tags": tag_list("abc123")}))
            self.assertFalse(deployment.mine({}))


if __name__ == "__main__":
    unittest.main()
