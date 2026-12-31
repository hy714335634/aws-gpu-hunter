"""部署标识。同一账号里可以有几套部署：资源名是 gpu-hunter-<ID>-…，EC2 资源打标签 gpu-hunter:deployment=<ID>，
各套部署只处理自己的实例、模板和安全组。旧版本部署没有 ID。部署脚本经环境变量 DEPLOYMENT_ID 传给 Lambda 和控制台。
"""
import os

APP = "gpu-hunter"
TAG = "gpu-hunter:deployment"


def deployment_id():
    return os.environ.get("DEPLOYMENT_ID", "")


def prefix():
    """资源名前缀。"""
    return f"{APP}-{deployment_id()}" if deployment_id() else APP


def tags():
    """打在本部署资源上的标签。"""
    return {"app": APP, TAG: deployment_id()} if deployment_id() else {"app": APP}


def filters():
    """describe 接口的过滤条件。旧版本部署还要用 mine() 排除带部署标签的。"""
    return [{"Name": f"tag:{key}", "Values": [value]} for key, value in tags().items()]


def mine(resource):
    """带 Tags 的描述结果是不是本部署的。"""
    found = {t["Key"]: t["Value"] for t in resource.get("Tags") or []}
    return found.get("app") == APP and found.get(TAG, "") == deployment_id()
