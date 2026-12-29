"""客户端缓存：全进程共用，线程池不重复建会话（区域多时会吃光 Lambda 内存）。"""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor

import boto3
from moto import mock_aws

import fakes  # noqa: F401  设置测试环境变量
import awsx


class ClientCacheTest(unittest.TestCase):
    def setUp(self):
        awsx.set_factory(None)
        awsx.configure(role=None)

    def test_threads_share_one_session_and_client(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            clients = list(pool.map(lambda _: awsx.client("ec2", "us-east-1"), range(32)))
            sessions = list(pool.map(lambda _: awsx.session(), range(32)))
        self.assertEqual(len({id(c) for c in clients}), 1)
        self.assertEqual(len({id(s) for s in sessions}), 1)
        self.assertIsNot(awsx.client("ec2", "us-west-2"), clients[0])

    def test_switching_profile_or_role_rebuilds_clients(self):
        first = awsx.client("sns", "us-east-1")
        awsx.configure(role=None)
        self.assertIsNot(awsx.client("sns", "us-east-1"), first)


class RoleSessionTest(unittest.TestCase):
    """本机控制台扮演控制台角色后，所有调用都用角色的身份。"""

    def tearDown(self):
        awsx.configure(role=None)

    def test_calls_go_through_the_base_role(self):
        with mock_aws():
            iam = boto3.client("iam", region_name="us-east-1")
            arn = iam.create_role(RoleName="gpu-hunter-console-role", AssumeRolePolicyDocument=json.dumps(
                {"Version": "2012-10-17", "Statement": []}))["Role"]["Arn"]
            awsx.set_factory(None)
            awsx.configure(base=arn)
            caller = awsx.client("sts", "us-east-1").get_caller_identity()["Arn"]
            self.assertIn(":assumed-role/gpu-hunter-console-role/", caller)


if __name__ == "__main__":
    unittest.main()
