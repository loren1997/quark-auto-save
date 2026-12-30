"""Install the private, search-only CloudSaver sidecar alongside QAS."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

IMAGE = "ghcr.io/jiangrui1994/cloudsaver@sha256:aba5ef1fc259debaa104434dafe4a914b754b5c4a784a419a917858d2dfbbe81"
SERVICE = "quark-auto-save"
AUTH = "/run/secrets/qas-cloudsaver.json"


def _write_once(path, data):
    if path.exists():
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
            raise RuntimeError("请先检查 CloudSaver 凭据文件类型及访问权限")
        return
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        stream.write(data)


def _prepare(command, cfg):
    if "cloudsaver" in cfg["services"]:
        raise RuntimeError("已有独立 CloudSaver 服务，请使用手动配置，跳过托管安装")
    root = Path.cwd() / ".qas-cloudsaver"
    if root.is_symlink() or (root.exists() and root.stat().st_mode & 0o077):
        raise RuntimeError("请检查 CloudSaver 目录类型及访问权限")
    root.mkdir(exist_ok=True, mode=0o700)
    for name in ("config", "data"):
        directory = root / name
        if directory.is_symlink():
            raise RuntimeError("CloudSaver 数据目录不可为符号链接")
        directory.mkdir(exist_ok=True, mode=0o700)
    _write_once(root / "config/env", f"JWT_SECRET={secrets.token_hex(48)}\nTELEGRAM_BASE_URL=https://t.me/s\n")
    _write_once(root / "login.json", json.dumps({
        "username": "qas" + secrets.token_hex(5), "password": "Qas7" + secrets.token_hex(12)
    }))
    service = {
        "image": IMAGE, "restart": "unless-stopped",
        "volumes": [str(root / name) + ":/app/" + name for name in ("config", "data")],
        "environment": {"TZ": "Asia/Shanghai"},
        "mem_limit": "512m", "cpus": 1.0,
        "logging": {"driver": "json-file", "options": {"max-size": "5m", "max-file": "2"}},
        "labels": {"io.qas.managed": "search-cloudsaver"},
    }
    overlay = json.dumps({"services": {"cloudsaver": service}})
    cmd = ["docker", *command, "-f", "-"]
    result = subprocess.run([*cmd, "ps", "-aq", "cloudsaver"], input=overlay, capture_output=True,
                            check=True, text=True).stdout.strip()
    if result:
        mark = subprocess.check_output(["docker", "inspect", "--format",
                                        '{{index .Config.Labels "io.qas.managed"}}', result], text=True)
        if mark.strip() != "search-cloudsaver":
            raise RuntimeError("已有其他 CloudSaver 服务，请检查配置")
    subprocess.run([*cmd, "up", "-d", "--no-deps", "cloudsaver"], input=overlay, text=True, check=True)
    return root

# 仅在运行中的主程序容器内访问私有服务。登录数据经标准输入传递，不出现在进程参数中。
BOOTSTRAP = r"""
import json, sys, time, requests
credentials, initialized, channels = json.load(sys.stdin)
client = requests.Session()
client.trust_env = False

def call(path, body=None, *, starting=False):
    for attempt in range(30 if starting else 1):
        try:
            res = client.request("GET" if body is None else "POST",
                                 "http://cloudsaver:8008/api/" + path,
                                 json=body, timeout=(3, 10), allow_redirects=False)
            if res.status_code not in (502, 503, 504):
                if res.is_redirect:
                    raise SystemExit("CloudSaver 服务意外重定向，停止安装")
                return res.json()
        except requests.ConnectionError:
            if not starting:
                raise
        time.sleep(1)
    raise SystemExit("CloudSaver 服务尚未就绪，请稍后重新运行安装器")

def setup():
    session = call("user/login", credentials, starting=True)
    if not session.get("success") and not initialized:
        call("user/register", dict(credentials, registerCode="230713"))
        session = call("user/login", credentials)
    if not session.get("success"):
        raise SystemExit("CloudSaver 独立账号无法登录，请检查 .qas-cloudsaver 的数据和凭据是否成套保留")
    client.headers["Authorization"] = "Bearer " + session["data"]["token"]
    settings = call("setting/get")["data"]
    if settings["globalSetting"]["registrationMode"] != "closed":
        if not call("admin/registration-mode", {"mode": "closed"}).get("success"):
            raise SystemExit("CloudSaver 无法关闭注册，请核对服务版本")
        settings = call("setting/get")["data"]
    if not initialized and not settings["searchChannels"]:
        prefs = dict(settings["globalSetting"], enableCloudLinkValidityCheck=False, useAllChannelSearch=True)
        data = {"globalSetting": prefs, "userSettings": settings["userSettings"],
                "searchChannels": [dict(name=name, channelId=name, isEnabled=True) for name in channels]}
        if not call("setting/save", data).get("success"):
            raise SystemExit("CloudSaver 频道初始化失败")
        settings = call("setting/get")["data"]
    if settings["globalSetting"]["registrationMode"] != "closed":
        raise SystemExit("CloudSaver 尚未关闭注册")
    count = sum(bool(ch.get("isEnabled")) for ch in settings["searchChannels"])
    if not count:
        raise SystemExit("CloudSaver 暂无启用的搜索频道，请检查设置")
    print("CloudSaver 内网服务已就绪，已启用", count, "个公开频道，注册已关闭。")

try:
    setup()
except Exception as error:
    raise SystemExit("CloudSaver 初始化异常（" + type(error).__name__ + "），请检查服务状态")
"""


def prepare_cloudsaver(command, cfg, overlay):
    settings = json.loads(Path("config/quark_config.json").read_text(encoding="utf-8"))
    cs = settings.get("source", {}).get("cloudsaver") or {}
    if any(cs.get(k) for k in ("server", "username", "password", "token")):
        print("沿用已有 CloudSaver 设置，跳过托管安装。")
        return
    app = subprocess.check_output(["docker", *command, "ps", "-q", SERVICE], text=True).strip()
    if not app or "\n" in app:
        sys.exit("请先确认只运行一个主程序实例。")
    root = _prepare(command, cfg)
    path, marker = root / "login.json", root / "initialized"
    credentials = json.loads(path.read_text(encoding="utf-8"))
    channels = ["guoman4K", "kuakedongman", "Quark_Movies", "ucquark", "Netdisk_Movies", "Aliyun_4K_Movies", "leoziyuan"]
    subprocess.run(["docker", "exec", "-i", app, "python", "-c", BOOTSTRAP],
                   input=json.dumps([credentials, marker.exists(), channels]), text=True, check=True)
    _write_once(marker, "ready\n")
    overlay["services"][SERVICE].setdefault("volumes", []).append({
        "type": "bind", "source": str(path), "target": AUTH, "read_only": True
    })
