"""核对单条 Aria2 零进度 TLS 握手失败记录，加 --download 后通过 HTTPS 恢复视频。"""

import argparse
from contextlib import redirect_stdout
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import sys
import time
from urllib.parse import urlsplit

import requests

if __name__ == "__main__" and __file__ != "<stdin>":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from media_files import file_size_bytes, is_video_file, video_stem
from plugins.aria2 import Aria2
from quark_auto_save import Config, Quark


class RecoveryError(Exception):
    """只包含可直接展示的固定错误说明。"""


@dataclass(frozen=True)
class Target:
    gid: str
    name: str
    size: int
    fid: str
    cloud_dir: str
    relative: str
    remote_path: str


def select_target(config, suffix):
    if not re.fullmatch(r"[a-f0-9]{5}|[a-f0-9]{16}", suffix, re.I):
        raise RecoveryError("请指定 GID 的末 5 位或完整 16 位十六进制编号")
    matches = []
    for task in config.get("tasklist", []):
        for field in ("aria2_video_sizes", "aria2_tls_failures"):
            for key, record in task.get(field, {}).items():
                gid = record.get("gid", "") if isinstance(record, dict) else ""
                if isinstance(gid, str) and gid.lower().endswith(suffix.lower()):
                    matches.append((task, field, key, record))
    if len(matches) != 1:
        raise RecoveryError("本机下载记录未唯一匹配，请核对 GID")
    task, field, key, record = matches[0]
    gid, name = record["gid"], record.get("name", "")
    size, fid = file_size_bytes(record.get("size")), record.get("fid")
    if (not re.fullmatch("[0-9a-fA-F]{16}", gid) or record.get("confirmed") or not size
            or not is_video_file({"file_name": name}) or re.search(r"[/\\:\x00-\x1f]", name)
            or (field == "aria2_tls_failures" and not fid)):
        raise RecoveryError("下载记录缺少可靠的文件信息或已确认完成")
    cloud_dir = "/" + task["savepath"].strip("/")
    relative = (task.get("addition", {}).get("aria2", {}).get("save_path") or cloud_dir).strip("/")
    root = config["plugins"]["aria2"]["dir"]
    for path in (cloud_dir, relative, root):
        if re.search(r"[\\:\x00-\x1f]", path) or any(part in (".", "..") for part in path.split("/")):
            raise RecoveryError("保存目录或下载路径无效")
    remote_dir = posixpath.normpath(posixpath.join(root, relative))
    if not root.startswith("/") or key != posixpath.join(remote_dir, video_stem(name)):
        raise RecoveryError("任务下载路径与历史记录不符")
    return Target(gid, name, size, str(fid or ""), cloud_dir, relative, posixpath.join(remote_dir, name))


def check_aria2(plugin, target):
    fields = ["gid", "status", "errorCode", "errorMessage", "completedLength", "files"]

    def failed(item):
        files = item.get("files") or []
        return (item.get("status") == "error" and str(item.get("errorCode")) == "1"
                and str(item.get("errorMessage", "")).strip().casefold() == "ssl/tls handshake failure: ssl i/o error"
                and str(item.get("completedLength")) == "0" and len(files) == 1
                and str(files[0].get("completedLength", 0)) == "0" and files[0].get("path") == target.remote_path)

    status = plugin._make_rpc_request("aria2.tellStatus", [target.gid, fields]).get("result") or {}
    if status.get("gid") != target.gid or not failed(status):
        raise RecoveryError("指定 GID 并非可恢复的零进度 TLS 握手失败任务")
    for method in ("aria2.tellStopped", "aria2.tellWaiting", "aria2.tellActive"):
        offset = 0
        while True:
            params = [fields] if method == "aria2.tellActive" else [offset, 100, fields]
            items = plugin._make_rpc_request(method, params).get("result")
            if not isinstance(items, list):
                raise RecoveryError("无法核对 Aria2 队列")
            for item in items:
                if any(posixpath.normpath(f["path"]) == target.remote_path for f in item["files"]):
                    if method != "aria2.tellStopped" or not failed(item):
                        raise RecoveryError("下载器中已有同路径的其他任务")
            if method == "aria2.tellActive" or len(items) < 100:
                break
            offset += len(items)
            if offset > 100000:
                raise RecoveryError("Aria2 队列过长，无法完整核对")


def check_destination(target):
    root = os.getenv("QAS_ARIA2_LOCAL_DIR")
    if not root or Path(root).resolve(strict=True) != Path(root):
        raise RecoveryError("请先安全挂载 Aria2 下载根目录并配置 QAS_ARIA2_LOCAL_DIR")
    try:
        folder = Aria2._local_directory(target.relative)
        if not folder.is_dir() or Aria2._local_versions(folder, target.name):
            raise RecoveryError("共享下载目录缺失，或已有同名视频")
    except ValueError as exc:
        raise RecoveryError("下载目录或文件不安全，或存在同名下载控制文件") from exc
    return folder / target.name


def cloud_file(account, target):
    if target.cloud_dir == "/":
        folder_id = "0"
    else:
        folders = account.get_fids([target.cloud_dir])
        if len(folders) != 1 or folders[0].get("file_path") != target.cloud_dir or not folders[0].get("fid"):
            raise RecoveryError("无法确认任务保存目录")
        folder_id = folders[0]["fid"]
    listing = account.ls_dir(folder_id)
    if listing.get("code") != 0:
        raise RecoveryError("夸克保存目录读取失败")
    matches = [f for f in listing["data"]["list"] if f["file_name"] == target.name and not f.get("dir")]
    if (len(matches) != 1 or not matches[0].get("fid") or file_size_bytes(matches[0].get("size")) != target.size
            or (target.fid and str(matches[0]["fid"]) != target.fid)):
        raise RecoveryError("夸克保存目录中的视频与下载记录不符")
    return matches[0]


def fresh_link(account, target, saved):
    response, cookie = account.download([saved["fid"]])
    items = response.get("data")
    if response.get("code") != 0 or not isinstance(items, list) or len(items) != 1:
        raise RecoveryError("夸克未返回唯一的下载信息")
    item = items[0]
    md5 = str(item.get("md5", "")).lower()
    if (str(item.get("fid")) != str(saved["fid"]) or item.get("file_name") != target.name
            or file_size_bytes(item.get("size")) != target.size or not re.fullmatch("[a-f0-9]{32}", md5)
            or (saved.get("md5") and str(saved["md5"]).lower() != md5)):
        raise RecoveryError("夸克下载信息与视频不符或缺少 MD5")
    url = item["download_url"]
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or re.search(r"[\\\x00-\x20]", url)
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)+(?:drive|pds)\.quark\.cn(?::443)?", parsed.netloc, re.I | re.ASCII)):
        raise RecoveryError("夸克下载地址未通过校验")
    return url, cookie or account.cookie, md5


def stream_video(output, account, target, link):
    url, cookie, expected = link
    headers = {"Cookie": cookie, "User-Agent": account.USER_AGENT, "Accept-Encoding": "identity"}
    digest = hashlib.md5(usedforsecurity=False)
    deadline = time.monotonic() + 7200
    milestone = 25
    with requests.get(url, headers=headers, allow_redirects=False, verify=True, stream=True, timeout=(10, 30)) as response:
        length = response.headers.get("Content-Length")
        if response.status_code != 200 or (length is not None and file_size_bytes(length) != target.size):
            raise RecoveryError("下载响应状态或大小异常")
        for chunk in response.iter_content(256 * 1024):
            if time.monotonic() > deadline or output.tell() + len(chunk) > target.size:
                raise RecoveryError("下载超时或响应超出预期大小")
            output.write(chunk)
            digest.update(chunk)
            while milestone < 100 and output.tell() * 100 >= target.size * milestone:
                print(f"已下载 {milestone}%", file=sys.stderr, flush=True)
                milestone += 25
    if output.tell() != target.size or digest.hexdigest() != expected:
        raise RecoveryError("下载内容未通过大小和 MD5 校验")


def recover(config, suffix, download):
    target = select_target(config, suffix)
    plugin = Aria2(**config["plugins"]["aria2"])
    if not plugin.is_active:
        raise RecoveryError("Aria2 连接失败")
    check_aria2(plugin, target)
    destination = check_destination(target)
    cookies = Config.get_cookies(config.get("cookie"))
    if not cookies or not cookies[0]:
        raise RecoveryError("未配置夸克账号")
    account = Quark(cookies[0])
    saved = cloud_file(account, target)
    link = fresh_link(account, target, saved)
    if not download:
        return
    print(f"核对通过，开始下载 {target.size} 字节", file=sys.stderr, flush=True)
    saved = dict(saved, md5=link[2])
    # 独占创建并沿用容器 umask，避免发布后播放器无权读取 0600 的文件。
    temporary = destination.parent / f".qas-tls-{secrets.token_hex(16)}.part"
    with temporary.open("xb") as output:
        identity = os.fstat(output.fileno())
        try:
            for attempt in range(2):
                try:
                    stream_video(output, account, target, link)
                    break
                except requests.RequestException as exc:
                    if attempt:
                        raise
                    print(f"连接中断（{type(exc).__name__}），重新取链后重试一次", file=sys.stderr, flush=True)
                    output.seek(0)
                    output.truncate()
                    link = fresh_link(account, target, saved)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            if cloud_file(account, target)["fid"] != saved["fid"]:
                raise RecoveryError("源文件在下载过程中发生变化")
            check_aria2(plugin, target)
            if check_destination(target) != destination or not os.path.samestat(identity, temporary.lstat()):
                raise RecoveryError("目标在下载过程中发生变化")
            # 同目录硬链接保证目标已存在时发布失败，绝不覆盖旧文件。
            os.link(temporary, destination, follow_symlinks=False)
        finally:
            output.close()
            if temporary.exists() and os.path.samestat(identity, temporary.lstat()):
                temporary.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--gid-suffix", required=True, help="末 5 位或完整 16 位 GID")
    parser.add_argument("--download", action="store_true", help="核验后下载并写入共享目录")
    args = parser.parse_args(argv)
    try:
        with redirect_stdout(io.StringIO()):
            config = json.loads(Path("config/quark_config.json").read_text(encoding="utf-8-sig"))
            recover(config, args.gid_suffix, args.download)
    except RecoveryError as exc:
        print(f"恢复已停止，{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"恢复已停止（{type(exc).__name__}），请检查连接、配置及共享目录", file=sys.stderr)
        return 1
    if args.download:
        print("视频已通过大小与 MD5 校验并写入下载目录。AriaNg 仍保留原失败记录。")
    else:
        print("只读核对通过。加 --download 即可恢复该视频。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
