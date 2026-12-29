"""实例用户数据：用户的启动脚本和 GPU 闲置探针分成两段 MIME。
控制台（templates.py）和部署脚本（04-compute.sh 经命令行调用）共用同一套格式，只用标准库。
"""
import os
import sys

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


if __name__ == "__main__":  # userdata.py <启动脚本文件>：合成后的用户数据写到标准输出
    try:
        with open(sys.argv[1], encoding="utf-8") as f:
            composed = compose_user_data(f.read(), True)
        if len(composed.encode()) > USER_DATA_LIMIT:
            raise Invalid("启动脚本加上探针超过 16 KB")
    except (OSError, UnicodeDecodeError, Invalid) as err:
        sys.exit(f"错误: {err}")
    sys.stdout.write(composed)
