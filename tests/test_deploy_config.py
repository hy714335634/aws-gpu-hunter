"""deploy 脚本：读配置（网段、区域、可选项），以及 01-iam.sh 生成的角色权限。"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = r'''
. "{lib}"
CONFIG_FILE="{config}"
load_config
printf '%s|%s|%s|%s\n' "$CONTROL_REGION" "$VPC_CIDR" "$REGIONS" "$(region_net af-south-1)"
'''
OPTIONS = r'''
. "{lib}"
CONFIG_FILE="{config}"
load_config
printf '%s|%s|%s|%s|%s' "$NAT_GATEWAY" "$ALLOWED_FAMILIES" "$(bastion_cidrs | tr '\n' ' ')" "$BASTION_PORTS" "$EXTRA_TAGS_JSON"
'''
# 打印读完配置后的每个参数
DUMP = r'''
. "{lib}"
CONFIG_FILE="{config}"
load_config
for name in {names}; do eval "value=\${{$name-__unset__}}"; printf '%s=%s\n' "$name" "$value"; done
'''
MERGE = r'''
. "{lib}"
CONFIG_FILE="{config}"
load_config
merge_console_defaults '{current}' "$(console_defaults_json)"
'''
EXAMPLE = (ROOT / "deploy" / "config.env.example").read_text(encoding="utf-8")
PARAMETERS = re.findall(r"^([A-Z_]+)=", EXAMPLE, re.M)
# 假的 aws 命令：角色和实例配置文件都当作不存在，记下写入的权限策略
AWS_STUB = r'''#!/bin/bash
case "$1 $2" in
  "sts get-caller-identity") echo 222222222222 ;;
  "iam get-role"|"iam get-instance-profile") exit 254 ;;
  "iam put-role-policy")
    while [ $# -gt 0 ]; do
      case "$1" in --role-name) name="$2" ;; --policy-document) document="$2" ;; esac
      shift
    done
    printf '%s' "$document" >"$POLICY_DIR/$name.json" ;;
esac
'''


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class DeployConfigTest(unittest.TestCase):
    def load(self, extra="", base="ACCOUNT_ID=222222222222\n", template=SCRIPT):
        with tempfile.TemporaryDirectory() as tmp:
            config = pathlib.Path(tmp) / "config.env"
            config.write_text(base + extra, encoding="utf-8")
            script = template.format(lib=ROOT / "deploy" / "lib.sh", config=config)
            return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)

    def test_example_file_uses_neutral_defaults(self):
        out = self.load(base=(ROOT / "deploy" / "config.env.example").read_text(encoding="utf-8"))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "us-east-1|10.200.0.0/18||10.200.39")

    def test_custom_range_control_region_and_region_list(self):
        out = self.load("VPC_CIDR=172.20.64.0/18\nCONTROL_REGION=eu-west-1\nREGIONS=us-east-1,us-west-2\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "eu-west-1|172.20.64.0/18|us-east-1 us-west-2|172.20.103")

    def options(self, extra=""):
        out = self.load(extra, template=OPTIONS)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.split("|")

    @unittest.skipUnless(shutil.which("jq"), "needs jq")
    def test_optional_settings(self):
        self.assertEqual(self.options(), ["no", "g*.* p*.* trn*.* inf*.* dl*.*", "", "22", "{}"])
        nat, families, cidrs, ports, tags = self.options(
            'ALLOWED_FAMILIES=auto\nINSTANCE_TYPES="g7e.48xlarge,t3.micro"\nNAT_GATEWAY=YES\nBASTION_CIDR="10.1.0.5,10.2.0.0/24"\n'
            'BASTION_PORTS="22 8888"\nEXTRA_TAGS="team=ai, env = 生产,note=a=b"\n')
        self.assertEqual((nat, families, cidrs, ports), ("yes", "g7e.* t3.*", "10.1.0.5/32 10.2.0.0/24 ", "22 8888"))
        self.assertEqual(json.loads(tags), {"team": "ai", "env": "生产", "note": "a=b"})
        # 默认放行全部加速机型（和控制台的 LAUNCHABLE 一致），INSTANCE_TYPES 里超出范围的机型单独补上
        self.assertEqual(self.options('INSTANCE_TYPES="t3.micro g7e.12xlarge"\n')[1],
                         "g*.* p*.* trn*.* inf*.* dl*.* t3.micro")
        sys.path.insert(0, str(ROOT / "tests"))
        import fakes  # noqa: F401
        import api
        self.assertEqual(tuple(self.options()[1].split()), api.LAUNCHABLE)
        # 自己填的放行清单只补缺的那个机型，不扩大到整个系列
        self.assertEqual(self.options('ALLOWED_FAMILIES="g7e.*"\n')[1], "g7e.* g7.48xlarge")

    @unittest.skipUnless(shutil.which("jq"), "needs jq")
    def test_rejects_bad_options(self):
        for extra in ("NAT_GATEWAY=maybe", 'EXTRA_TAGS="app=x"', 'EXTRA_TAGS="aws:x=1"', "EXTRA_TAGS=novalue",
                      "BASTION_CIDR=0.0.0.0/0", "BASTION_PORTS=70000", "PARALLEL=0", "CONSOLE_PORT=70000", "VPC_CIDR=10.0.0.0/18",
                      "VPC_CIDR=172.31.0.0/18", "LOG_RETENTION_DAYS=45", "IDLE_MINUTES=1", "EBS_KMS_KEY_ALIAS=alias/aws/ebs",
                      "INSTANCE_PROFILE_ROLE=arn:aws:iam::222222222222:role/x", "NOTIFY_TOPIC_ARNS=my-topic",
                      "PERMISSIONS_BOUNDARY=arn:aws:iam::333333333333:policy/x"):
            out = self.load(extra + "\n", template=OPTIONS)
            self.assertNotEqual(out.returncode, 0, extra)
            self.assertIn("错误", out.stderr, extra)

    @unittest.skipUnless(shutil.which("jq"), "needs jq")
    def test_missing_files_stop_the_deploy_but_not_the_teardown(self):
        for extra in ("USER_DATA_FILE=/no/such/file", "PUBLIC_KEY_FILE=/no/such/key.pub"):
            self.assertEqual(self.load(extra + "\n", template=OPTIONS).returncode, 0, extra)
            out = self.load(extra + "\n", template=OPTIONS + "\ncheck_files")
            self.assertNotEqual(out.returncode, 0, extra)
            self.assertIn("找不到", out.stderr, extra)

    def test_rejects_bad_ranges_and_regions(self):
        for extra in ("VPC_CIDR=10.200.32.0/18\n", "VPC_CIDR=10.0.0.0/16\n", "VPC_CIDR=8.8.0.0/18\n",
                      "CONTROL_REGION=mars-1\n"):
            out = self.load(extra)
            self.assertNotEqual(out.returncode, 0, extra)
            self.assertIn("错误", out.stderr, extra)


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class DefaultsTest(unittest.TestCase):
    def run_script(self, template, config, home=None, **values):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "config.env"
            path.write_text(config, encoding="utf-8")
            script = template.format(lib=ROOT / "deploy" / "lib.sh", config=path, **values)
            out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                                 env={"PATH": os.environ["PATH"], "HOME": home or tmp})
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def dump(self, config, home=None):
        out = self.run_script(DUMP, config, home, names=" ".join(PARAMETERS + ["PUBLIC_KEY_AUTO"]))
        return dict(line.split("=", 1) for line in out.splitlines())

    def test_example_shows_the_real_defaults(self):
        bare = self.dump("ACCOUNT_ID=222222222222\n")
        self.assertNotIn("__unset__", bare.values())
        self.assertEqual(self.dump(EXAMPLE), bare)

    def test_every_parameter_is_explained(self):
        lines = EXAMPLE.splitlines()
        bare = [line for number, line in enumerate(lines)
                if re.match(r"^[A-Z_]+=", line) and not lines[number - 1].startswith("#")]
        self.assertEqual(bare, [])
        self.assertEqual(len(PARAMETERS), len(set(PARAMETERS)))

    def test_console_defaults_match_the_console(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import fakes  # noqa: F401
        import configio
        import idle
        got = self.dump("ACCOUNT_ID=222222222222\n")
        self.assertEqual({"interval_seconds": int(got["POLL_INTERVAL_SECONDS"]),
                          "max_count_per_type": int(got["MAX_COUNT_PER_TYPE"]),
                          "default_expire_hours": int(got["DEFAULT_EXPIRE_HOURS"])},
                         {k: configio.DEFAULTS[k] for k in ("interval_seconds", "max_count_per_type", "default_expire_hours")})
        self.assertEqual((got["IDLE_DETECTION"] == "yes", int(got["IDLE_THRESHOLD_PERCENT"]), int(got["IDLE_MINUTES"])),
                         (idle.DEFAULTS["enabled"], idle.DEFAULTS["threshold"], idle.DEFAULTS["minutes"]))

    def merge(self, current, extra=""):
        return json.loads(self.run_script(MERGE, "ACCOUNT_ID=222222222222\n" + extra, current=json.dumps(current)))

    def test_redeploy_keeps_what_was_changed_in_the_console(self):
        fresh = self.merge({})
        self.assertEqual((fresh["interval_seconds"], fresh["idle"]), (1, {"enabled": True, "threshold": 5, "minutes": 60}))
        self.assertNotIn("bastion", fresh)
        edited = dict(fresh, interval_seconds=45, idle=dict(fresh["idle"], minutes=120))
        again = self.merge(edited)
        self.assertEqual((again["interval_seconds"], again["idle"]["minutes"]), (45, 120))
        changed = self.merge(edited, "POLL_INTERVAL_SECONDS=10\n")
        self.assertEqual((changed["interval_seconds"], changed["idle"]["minutes"]), (10, 120))
        # 之后改回默认值也要生效
        self.assertEqual(self.merge(changed)["interval_seconds"], 1)

    def test_upgrade_moves_to_the_new_default_interval_unless_it_was_edited(self):
        untouched = {"interval_seconds": 30, "applied_config": {"interval_seconds": 30}}
        self.assertEqual(self.merge(untouched)["interval_seconds"], 1)
        self.assertEqual(self.merge({"interval_seconds": 30})["interval_seconds"], 1)  # 更早的版本没记 applied_config
        edited = {"interval_seconds": 45, "applied_config": {"interval_seconds": 30}}
        self.assertEqual(self.merge(edited)["interval_seconds"], 45)
        self.assertEqual(self.merge(untouched, "POLL_INTERVAL_SECONDS=30\n")["interval_seconds"], 30)

    def test_upgrade_keeps_console_values_unless_the_config_says_otherwise(self):
        old = {"interval_seconds": 45, "max_count_per_type": 8, "bastion": {"host": "jump.example.com", "user": "ec2-user"}}
        merged = self.merge(old, "MAX_COUNT_PER_TYPE=16\nBASTION_CIDR=10.1.0.5\n")
        self.assertEqual((merged["interval_seconds"], merged["max_count_per_type"]), (45, 16))
        self.assertEqual(merged["bastion"]["host"], "jump.example.com")
        self.assertEqual(self.merge({}, "BASTION_CIDR=10.1.0.5\n")["bastion"], {"host": "10.1.0.5", "user": "ec2-user"})

    def test_public_key_is_found_when_not_configured(self):
        with tempfile.TemporaryDirectory() as home:
            ssh = pathlib.Path(home) / ".ssh"
            ssh.mkdir()
            for name in ("id_rsa.pub", "id_ed25519.pub"):
                (ssh / name).write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
            found = self.dump("ACCOUNT_ID=222222222222\n", home)
            self.assertEqual((found["PUBLIC_KEY_FILE"], found["PUBLIC_KEY_AUTO"]), (str(ssh / "id_ed25519.pub"), "1"))
            given = self.dump('ACCOUNT_ID=222222222222\nPUBLIC_KEY="ssh-ed25519 AAAA mine"\n', home)
            self.assertEqual((given["PUBLIC_KEY_FILE"], given["PUBLIC_KEY_AUTO"]), ("", ""))


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class RolePolicyTest(unittest.TestCase):
    """按最小权限检查 01-iam.sh 实际生成的策略。"""

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            stub = pathlib.Path(tmp) / "aws"
            stub.write_text(AWS_STUB, encoding="utf-8")
            stub.chmod(0o755)
            config = pathlib.Path(tmp) / "config.env"
            # 权限测试用收紧的 auto：检查限定条件确实跟着放行清单走
            config.write_text('ACCOUNT_ID=222222222222\nDEPLOYMENT_ID=t3st01\nALLOWED_FAMILIES=auto\nINSTANCE_PROFILE_ROLE=gpu-app\nEBS_KMS_KEY_ALIAS=alias/gpu-ebs\n'
                              'NOTIFY_TOPIC_ARNS=arn:aws:sns:us-east-1:222222222222:ops\n'
                              'CONSOLE_OPERATOR_ARNS=arn:aws:iam::222222222222:role/ops\n', encoding="utf-8")
            env = dict(os.environ, PATH=f"{tmp}{os.pathsep}{os.environ['PATH']}", POLICY_DIR=tmp)
            out = subprocess.run(["bash", str(ROOT / "deploy" / "01-iam.sh"), "--config", str(config), "--apply"],
                                 capture_output=True, text=True, timeout=60, env=env)
            assert out.returncode == 0, out.stderr
            cls.roles = {f.stem: json.loads(f.read_text(encoding="utf-8"))["Statement"]
                         for f in pathlib.Path(tmp).glob("gpu-hunter-*.json")}
            cls.roles = {name.replace("gpu-hunter-t3st01-", "gpu-hunter-"): found for name, found in cls.roles.items()}

    def actions(self, role, effect="Allow"):
        return {a for s in self.roles[role] if s["Effect"] == effect
                for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])}

    def statements(self, role, action, effect="Allow"):
        found = [s for s in self.roles[role] if s["Effect"] == effect
                 and action in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])]
        self.assertTrue(found, (role, action, effect))
        return found

    def test_no_role_gets_service_wide_actions(self):
        self.assertEqual(sorted(self.roles), [
            "gpu-hunter-console-control", "gpu-hunter-console-role", "gpu-hunter-control", "gpu-hunter-controller-role",
            "gpu-hunter-operator-role", "gpu-hunter-scheduler-role", "gpu-hunter-sfn-role", "gpu-hunter-worker-role"])
        for role, statements in self.roles.items():
            for statement in statements:
                actions = [statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"]
                for action in actions:
                    self.assertFalse(action == "*" or action.endswith(":*"), (role, action))

    def test_launcher_is_limited_to_our_private_network(self):
        role = "gpu-hunter-worker-role"
        instance = [s for s in self.statements(role, "ec2:RunInstances") if s["Sid"] == "Instance"][0]
        self.assertEqual(instance["Condition"]["StringLike"]["ec2:InstanceType"], ["g7e.*", "g7.*"])
        denied = {s["Sid"]: s["Condition"] for s in self.statements(role, "ec2:RunInstances", "Deny")}
        self.assertEqual(sorted(denied), ["NeverInPublicSubnet", "NeverPublicIp", "NoOtherOwnSnapshots", "RequireImdsv2"])
        images = {s["Sid"]: s["Condition"]["StringEquals"] for s in self.statements(role, "ec2:RunInstances")
                  if s["Sid"].endswith("Images")}
        self.assertEqual(images["OurTaggedImages"]["ec2:ResourceTag/app"], "gpu-hunter")
        self.assertEqual(images["AmazonImages"], {"ec2:Owner": "amazon"})
        keys = self.statements(role, "dynamodb:PutItem", "Deny")[0]["Condition"]["ForAnyValue:StringLike"]
        self.assertEqual(keys["dynamodb:LeadingKeys"], ["SETTINGS", "TYPE#*", "AUDIT", "KICK"])
        passed = self.statements(role, "iam:PassRole")[0]
        self.assertEqual(passed["Resource"], "arn:aws:iam::222222222222:role/gpu-app")
        key = self.statements(role, "kms:CreateGrant")[0]["Condition"]
        self.assertEqual(key["ForAnyValue:StringEquals"]["kms:ResourceAliases"], "alias/gpu-ebs")
        self.assertEqual(key["StringLike"]["kms:ViaService"], "ec2.*.amazonaws.com")
        for forbidden in ("ec2:TerminateInstances", "ec2:CreateNatGateway", "iam:CreateRole"):
            self.assertNotIn(forbidden, json.dumps(self.roles[role]))

    def test_console_and_controller_get_different_ec2_rights(self):
        console, controller = self.actions("gpu-hunter-console-control"), self.actions("gpu-hunter-control")
        for action in ("ec2:CreateCapacityReservation", "ec2:CancelCapacityReservation", "states:StartExecution"):
            self.assertNotIn(action, console)
        for action in ("ec2:CreateLaunchTemplateVersion", "iam:CreateServiceLinkedRole",
                       "servicequotas:RequestServiceQuotaIncrease", "ssm:GetParameter"):
            self.assertNotIn(action, controller)
        # 控制器只为释放超时未确认的超额实例终止实例，限本平台打了标签的
        release = self.statements("gpu-hunter-control", "ec2:TerminateInstances")[0]
        self.assertEqual(release["Condition"]["StringEquals"],
                         {"aws:ResourceTag/app": "gpu-hunter", "aws:ResourceTag/gpu-hunter:deployment": "t3st01"})
        operator = self.roles["gpu-hunter-operator-role"]
        self.assertNotIn("api-token", json.dumps(operator))
        self.assertNotIn("dynamodb:DeleteItem", self.actions("gpu-hunter-controller-role"))
        for role in ("gpu-hunter-operator-role", "gpu-hunter-console-role", "gpu-hunter-controller-role"):
            self.assertIn("dynamodb:DeleteItem", self.actions(role, "Deny"), role)   # 操作记录只许追加

    def test_messages_parameters_reservations_and_quotas_are_scoped(self):
        topics = ["arn:aws:sns:us-east-1:222222222222:gpu-hunter-*", "arn:aws:sns:us-east-1:222222222222:ops"]
        self.assertEqual(self.statements("gpu-hunter-controller-role", "sns:Publish")[0]["Resource"], topics)
        deny = self.statements("gpu-hunter-console-role", "ssm:GetParameter", "Deny")[0]
        self.assertIn("arn:aws:ssm:us-east-1:222222222222:parameter/gpu-hunter-t3st01/api-token", deny["NotResource"])
        reserve = self.statements("gpu-hunter-control", "ec2:CreateCapacityReservation")[0]["Condition"]
        self.assertEqual(reserve["StringLikeIfExists"]["ec2:InstanceType"], ["g7e.*", "g7.*"])
        self.assertEqual(reserve["NumericLessThanEqualsIfExists"]["ec2:InstanceCount"], "1")
        quotas = self.statements("gpu-hunter-console-control", "servicequotas:RequestServiceQuotaIncrease")[0]["Resource"]
        sys.path.insert(0, str(ROOT / "tests"))
        import fakes  # noqa: F401  把 src/common 放进路径
        import catalog
        self.assertEqual(sorted(r.rsplit("/", 1)[1] for r in quotas), sorted(c for c, _ in catalog.QUOTAS.values()))


class ScriptTextTest(unittest.TestCase):
    def test_variables_are_braced_before_non_ascii_text(self):
        # macOS 的 bash 3.2 会把紧跟在 $name 后面的中文标点当成变量名的一部分，在 set -u 下直接报错
        glued = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*(?=[^\x00-\x7f])")
        found = [f"{path.name}:{number}" for path in [*sorted((ROOT / "deploy").glob("*.sh")), ROOT / "prepare-regions.sh"]
                 for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                 if not line.lstrip().startswith("#") and glued.search(line)]
        self.assertEqual(found, [])


class UserDataTest(unittest.TestCase):
    def test_deploy_composes_user_data_like_the_console(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import fakes  # noqa: F401
        import templates
        script = "#!/bin/bash\necho hi\n"
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "boot.sh"
            path.write_text(script, encoding="utf-8")
            out = subprocess.run([sys.executable, str(ROOT / "src" / "common" / "userdata.py"), str(path)],
                                 capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(out.stdout, templates.compose_user_data(script, True))
        self.assertEqual(templates.split_user_data(out.stdout), (script, True))


if __name__ == "__main__":
    unittest.main()
