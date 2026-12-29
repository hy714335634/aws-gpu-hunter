"""仓库里附带的全球配置文件要能直接导入。"""
import json
import pathlib
import unittest

import fakes  # noqa: F401  把 src/ 加进导入路径
import configio

DEFAULT_REGIONS = ("us-east-1 us-east-2 us-west-1 us-west-2 ca-central-1 sa-east-1 ap-northeast-1 ap-northeast-2 "
                   "ap-northeast-3 ap-south-1 ap-southeast-1 ap-southeast-2 eu-central-1 eu-west-1 eu-west-2 "
                   "eu-west-3 eu-north-1").split()
CONFIGS = pathlib.Path(__file__).resolve().parents[1] / "configs"


class ConfigFileTest(unittest.TestCase):
    def test_bundled_configs_import_into_a_default_account(self):
        files = sorted(CONFIGS.glob("*.json"))
        self.assertTrue(files)
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(configio.validate(data, {}, DEFAULT_REGIONS), [], path.name)
            self.assertEqual(set(data["regions"]), set(configio.REGIONS), path.name)
            skipped = configio.skipped_regions(data, DEFAULT_REGIONS)
            self.assertEqual(len(skipped), len(configio.REGIONS) - len(DEFAULT_REGIONS))


if __name__ == "__main__":
    unittest.main()
