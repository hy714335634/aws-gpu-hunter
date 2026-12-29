"""deploy/lib.sh 读配置：网段、控制面区域和区域列表。"""
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = r'''
. "{lib}"
CONFIG_FILE="{config}"
load_config
printf '%s|%s|%s|%s\n' "$CONTROL_REGION" "$VPC_CIDR" "$REGIONS" "$(region_net af-south-1)"
'''


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class DeployConfigTest(unittest.TestCase):
    def load(self, extra="", base="ACCOUNT_ID=222222222222\n"):
        with tempfile.TemporaryDirectory() as tmp:
            config = pathlib.Path(tmp) / "config.env"
            config.write_text(base + extra, encoding="utf-8")
            script = SCRIPT.format(lib=ROOT / "deploy" / "lib.sh", config=config)
            return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)

    def test_example_file_uses_neutral_defaults(self):
        out = self.load(base=(ROOT / "deploy" / "config.env.example").read_text(encoding="utf-8"))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "us-east-1|10.200.0.0/18||10.200.39")

    def test_custom_range_control_region_and_region_list(self):
        out = self.load("VPC_CIDR=172.20.64.0/18\nCONTROL_REGION=eu-west-1\nREGIONS=us-east-1,us-west-2\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "eu-west-1|172.20.64.0/18|us-east-1 us-west-2|172.20.103")

    def test_rejects_bad_ranges_and_regions(self):
        for extra in ("VPC_CIDR=10.200.32.0/18\n", "VPC_CIDR=10.0.0.0/16\n", "VPC_CIDR=8.8.0.0/18\n",
                      "CONTROL_REGION=mars-1\n"):
            out = self.load(extra)
            self.assertNotEqual(out.returncode, 0, extra)
            self.assertIn("错误", out.stderr, extra)


if __name__ == "__main__":
    unittest.main()
