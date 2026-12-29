"""GPU 闲置检测、探针脚本和启动模板里的用户数据组合。"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

import fakes
from fakes import E
from moto import mock_aws

import idle
import store
import templates

controller = fakes.load_lambda("controller")
CONF = {"enabled": True, "threshold": 5, "minutes": 60}


def line(t, util, mem=None, procs=0):
    mem = mem or [1] * len(util)
    return f"[  123.4] GPUH1 t={t} u={','.join(map(str, util))} m={','.join(map(str, mem))} p={procs} end"


class EvaluateTest(unittest.TestCase):
    base = 1_790_000_000

    def samples(self, spec):
        """spec: [(分钟, 利用率), ...]"""
        return idle.parse("\n".join(line(self.base + m * 60, u) for m, u in spec))

    def test_forged_probe_values_are_ignored(self):
        line = "GPUH1 t=1700000000 u={} m=1 p=1 end"
        self.assertEqual(idle.parse(line.format("9" * 39)), [])
        self.assertEqual(idle.parse(line.format(",".join(["1"] * 200))), [])
        future = idle.parse("GPUH1 t=9999999999 u=99 m=1 p=1 end")
        result = idle.evaluate(None, future, 1700000000, idle.DEFAULTS, 1699999000)
        self.assertIsNone(result["sample_at"])

    def test_parse_skips_cut_lines(self):
        text = "H1 t=1790000000 u=1 m=1 p=0 end\nGPUH1 t=1790000060 nogpu end\nGPUH1 t=1790000120 u=3,-1 m=4,0 p=2 end\nGPUH1 t=1790000180 u=9"
        found = idle.parse(text)
        self.assertEqual([s["t"] for s in found], [1_790_000_060, 1_790_000_120])
        self.assertIsNone(found[0]["util"])
        self.assertEqual((found[1]["util"], found[1]["procs"]), ([3, -1], 2))

    def test_idle_after_the_configured_minutes(self):
        spec = [(m, [90, 0]) for m in range(10)] + [(m, [0, 3]) for m in range(10, 75)]
        result = idle.evaluate(None, self.samples(spec), self.base + 75 * 60, CONF, self.base - 600)
        self.assertEqual(result["state"], "idle")
        self.assertEqual(result["idle_since"], self.base + 600)
        self.assertEqual(result["last_busy_at"], self.base + 540)
        self.assertEqual(result["history"][0], [self.base - self.base % 300, 90])

    def test_one_busy_card_keeps_the_node_busy(self):
        spec = [(m, [0, 0, 80]) for m in range(90)]
        result = idle.evaluate(None, self.samples(spec), self.base + 90 * 60, CONF, self.base)
        self.assertEqual((result["state"], result["idle_since"]), ("busy", None))

    def test_accumulates_across_calls_and_resets_after_a_gap(self):
        first = idle.evaluate(None, self.samples([(m, [0]) for m in range(30)]), self.base + 30 * 60, CONF, self.base)
        self.assertEqual(first["state"], "quiet")
        second = idle.evaluate(first, self.samples([(m, [0]) for m in range(20, 65)]), self.base + 65 * 60, CONF, self.base)
        self.assertEqual((second["state"], second["idle_since"]), ("idle", self.base))
        third = idle.evaluate(second, self.samples([(120, [0])]), self.base + 121 * 60, CONF, self.base)
        self.assertEqual((third["state"], third["idle_since"]), ("quiet", self.base + 120 * 60))

    def test_stale_missing_and_no_gpu(self):
        launched = self.base
        self.assertEqual(idle.evaluate(None, [], launched + 300, CONF, launched)["state"], "waiting")
        self.assertEqual(idle.evaluate(None, [], launched + 3600, CONF, launched)["state"], "no_data")
        fresh = idle.evaluate(None, self.samples([(1, [0])]), launched + 3600, CONF, launched)
        self.assertEqual(fresh["state"], "no_data")
        nogpu = idle.parse(f"GPUH1 t={self.base + 60} nogpu end")
        self.assertEqual(idle.evaluate(None, nogpu, launched + 120, CONF, launched)["state"], "no_gpu")

    def test_unreadable_utilisation_falls_back_to_processes(self):
        busy = idle.parse(line(self.base + 60, [-1, -1], procs=3))
        self.assertEqual(idle.evaluate(None, busy, self.base + 90, CONF, self.base)["state"], "busy")


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        self.aws = fakes.FakeAWS()
        fakes.install(self.aws)
        fakes.seed()
        self.ec2 = self.aws.region("us-east-1")

    def tearDown(self):
        fakes.uninstall()
        self.mock.stop()

    def test_console_output_marks_idle_and_alerts_once_per_episode(self):
        now = store.now()
        iid = "i-0123456789abcdef0"
        store.put(store.node_item({"instance_id": iid, "instance_type": E, "region": "us-east-1", "state": "running",
                                   "launched_at": store.iso(now - 7200), "owner": "alice"}))
        self.ec2.console[iid] = "\n".join(line(t, [0, 0]) for t in range(now - 5400, now, 60))
        sent = []
        original, controller.publish = controller.publish, lambda arn, subject, text: sent.append((subject, text))
        store.update("SETTINGS", "GLOBAL", {"notify": {"topic_arn": "arn:aws:sns:us-east-1:1:t"}})
        try:
            self.assertEqual(controller.idle_check(now), [iid])
            self.assertEqual(controller.idle_check(now + 60), [])
        finally:
            controller.publish = original
        probe = store.get_node(iid)["probe"]
        self.assertEqual(probe["state"], "idle")
        self.assertEqual(len(sent), 1)
        self.assertIn("idle GPU", sent[0][0])
        self.assertIn(iid, sent[0][1])

    def test_disabled_detection_reads_nothing(self):
        store.update("SETTINGS", "GLOBAL", {"idle": {"enabled": False}})
        self.assertEqual(idle.check([{"instance_id": "i-0", "state": "running", "region": "us-east-1"}]), [])


class UserDataTest(unittest.TestCase):
    def test_probe_alone_and_with_user_script_round_trip(self):
        probe_only = templates.compose_user_data("", True)
        self.assertTrue(probe_only.startswith("#!/bin/bash\n# gpu-hunter-probe"))
        self.assertEqual(templates.split_user_data(probe_only), ("", True))
        for user in ("#!/bin/bash\necho hi\n", "#cloud-config\npackages: [htop]", "echo no shebang"):
            composed = templates.compose_user_data(user, True)
            self.assertIn("GPUH1", composed)
            self.assertEqual(templates.split_user_data(composed), (user, True))
        self.assertIn("text/cloud-config", templates.compose_user_data("#cloud-config\n", True))
        self.assertEqual(templates.compose_user_data("#!/bin/sh\n", False), "#!/bin/sh\n")
        self.assertEqual(templates.split_user_data("#!/bin/sh\n"), ("#!/bin/sh\n", False))

    def test_multipart_is_valid_mime(self):
        import email
        composed = templates.compose_user_data("#!/bin/bash\necho user\n", True)
        parts = email.message_from_string(composed).get_payload()
        self.assertEqual([p.get_filename() for p in parts], ["00-gpu-hunter-probe", "50-user"])
        self.assertTrue(parts[0].get_payload().startswith("#!/bin/bash\n# gpu-hunter-probe"))
        self.assertLess(len(composed.encode()), templates.USER_DATA_LIMIT)

    def test_existing_multipart_cannot_take_the_probe(self):
        with self.assertRaises(templates.Invalid):
            templates.compose_user_data('Content-Type: multipart/mixed; boundary="x"\n', True)


class ProbeScriptTest(unittest.TestCase):
    """把探针主循环放到临时目录里，用假 nvidia-smi 跑一轮。"""

    def run_probe(self, smi):
        script = templates.probe_script()
        body = script.split("<<'PROBE'\n", 1)[1].split("\nPROBE\n", 1)[0]
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work)
        out = os.path.join(work, "console")
        body = body.replace("out=/dev/ttyS0", f"out={out}").replace("[ -w \"$out\" ] || out=/dev/console", "")
        body = body.replace("sleep 10", "sleep 0").replace("while :; do", "for _round in 1; do").replace("timeout 8 ", "")
        if smi is not None:
            path = os.path.join(work, "nvidia-smi")
            with open(path, "w") as f:
                f.write("#!/bin/sh\n" + smi)
            os.chmod(path, 0o755)
        subprocess.run(["bash", "-c", body], check=True, env=dict(os.environ, PATH=f"{work}:/usr/bin:/bin"))
        with open(out) as f:
            return idle.parse(f.read())

    def test_reports_per_gpu_peak_memory_and_processes(self):
        smi = ('case "$1" in --query-gpu*) printf "0, 100, 1000\\n87, 500, 1000\\n[N/A], 0, 0\\n" ;;'
               ' *) printf "101\\n102\\n" ;; esac\n')
        sample = self.run_probe(smi)[0]
        self.assertEqual((sample["util"], sample["mem"], sample["procs"]), ([0, 87, -1], [10, 50, 0], 2))

    def test_reports_no_gpu_when_the_driver_fails(self):
        self.assertIsNone(self.run_probe("exit 9\n")[0]["util"])

    def test_script_is_valid_bash(self):
        subprocess.run(["bash", "-n", templates.PROBE_FILE], check=True)


if __name__ == "__main__":
    unittest.main()
