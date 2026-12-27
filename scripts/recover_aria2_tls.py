"""核对单条 Aria2 零进度 TLS 握手失败记录，加 --download 后通过 HTTPS 恢复视频。"""

import argparse
from contextlib import nullcontext, redirect_stdout
from dataclasses import dataclass, replace
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import stat
import sys
import time
from urllib.parse import urlsplit

import requests

if __name__ == "__main__" and __file__ != "<stdin>":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from media_files import file_size_bytes, is_video_file, video_stem
from plugins.aria2 import Aria2 as _Aria2, valid_direct_record
from scripts.publish_download import publish_download
from quark_auto_save import Config, Quark as _Quark


class RecoveryError(Exception):
    """只包含可直接展示的固定错误说明。"""


class TransportError(RecoveryError):
    """临时网络故障，允许调度器退避后重新核对。"""

    retained = None  # 尚未打开输出文件时保持原断点


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise RecoveryError("已达到恢复时限，停止本次下载")
    return seconds


class Aria2(_Aria2):
    """仅用于恢复前的队列核对，RPC 密钥不可随重定向发送。"""

    def __init__(self, *, deadline, **config):
        self.deadline = deadline
        super().__init__(**config)

    def _make_rpc_request(self, method, params=None):
        payload = {"jsonrpc": "2.0", "id": "qas-recovery", "method": method,
                   "params": [f"token:{self.secret}", *(params or [])]}
        response = requests.post(self.rpc_url, json=payload, timeout=min(10, remaining(self.deadline)),
                                 verify=True, allow_redirects=False)
        if response.status_code not in (200, 400):
            raise RecoveryError("Aria2 RPC 响应异常，未执行恢复")
        return response.json()

    def get_version(self):
        return bool(self._make_rpc_request("aria2.getVersion").get("result"))


class Quark(_Quark):
    _read_stages = {
        ("POST", _Quark.BASE_URL + "/1/clouddrive/file/info/path_list"): "夸克保存目录定位",
        ("GET", _Quark.BASE_URL + "/1/clouddrive/file/sort"): "夸克目录列表读取",
        ("POST", _Quark.BASE_URL + "/1/clouddrive/file/download"): "夸克下载信息读取",
    }

    @staticmethod
    def _read_error(response):
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        http, status, code = response.status_code, data.get("status"), data.get("code")
        if http == 200 and data.get("status", 200) == 200 and type(code) is int and code == 0:
            return "", False

        # 只记录受限数值和固定分类，不能打印接口原文或下载地址。
        codes = [f"{label}={n}" for label, n in (("HTTP", http), ("状态", status), ("业务码", code))
                 if type(n) is int and abs(n) < 10**8]
        message = str(data.get("message", "")).lower()
        retry = False
        if (any(n in (401, 403, "401", "403") for n in (http, status, code))
                or re.search(r"登录|登陆|认证|权限|未授权|login|auth|invalid token", message)):
            reason = "登录失效或权限不足"
        elif (any(n in (429, "429") for n in (http, status, code)) or isinstance(response.headers.get("Retry-After"), str)
              or re.search(r"限流|频繁|验证码|风控|captcha|too many|rate limit", message)):
            reason = "访问受限"
        elif any(type(n) is int and 300 <= n < 500 and n != 408 for n in (http, status)):
            reason = "请求被拒绝或重定向"
        elif http == 500 and message == "request error":
            # 父类将请求异常包装为固定的 500 响应。
            reason, retry = "网络请求异常", True
        elif any(n in (408, 500, 502, 503, 504) for n in (http, status)):
            reason, retry = "接口暂不可用", True
        else:
            reason = "接口拒绝请求" if type(code) is int and code else "响应格式异常"
        return "，".join([reason, *codes]), retry

    def _send_request(self, method, url, **kwargs):
        stage = self._read_stages.get((method, url))
        if not stage:
            raise RecoveryError("恢复只允许读取夸克目录和下载信息")
        for attempt in range(3):
            seconds = remaining(self.deadline)
            response = super()._send_request(method, url, verify=True, allow_redirects=False,
                                             timeout=(min(5, seconds), min(15, seconds)), **kwargs)
            reason, retry = self._read_error(response)
            seconds = remaining(self.deadline)
            if not reason:
                return response
            delay = 0.5 * 2 ** attempt
            if not retry or attempt == 2 or seconds <= delay:
                error = TransportError if retry else RecoveryError
                raise error(f"{stage}失败（{reason}）")
            print(f"{stage}（{reason}），重试 {attempt + 1}/2", file=sys.stderr, flush=True)
            time.sleep(delay)


@dataclass(frozen=True)
class Target:
    gid: str
    name: str
    size: int
    fid: str
    cloud_dir: str
    relative: str
    remote_path: str
    from_tls_failure: bool = False
    partial: bool = False
    previous: dict = None
    direct_md5: str = ""

    @property
    def managed(self):
        return self.from_tls_failure or bool(self.direct_md5)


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
    managed = field == "aria2_tls_failures"
    direct = "origin" in record
    if direct and (not managed or not valid_direct_record(record)):
        raise RecoveryError("HTTPS 直下记录或指定的下载主机无效")
    if (not re.fullmatch("[0-9a-fA-F]{16}", gid) or record.get("confirmed") or record.get("cancelled") or not size
            or not is_video_file({"file_name": name}) or re.search(r"[/\\:\x00-\x1f]", name)
            or (managed and (not isinstance(fid, str) or not fid.strip() or fid == "0"))):
        raise RecoveryError("下载记录缺少可靠的文件信息、已取消或已确认完成")
    cloud_dir = "/" + task["savepath"].strip("/")
    relative = (task.get("addition", {}).get("aria2", {}).get("save_path") or cloud_dir).strip("/")
    root = config["plugins"]["aria2"]["dir"]
    for path in (cloud_dir, relative, root):
        if re.search(r"[\\:\x00-\x1f]", path) or any(part in (".", "..") for part in path.split("/")):
            raise RecoveryError("保存目录或下载路径无效")
    remote_dir = posixpath.normpath(posixpath.join(root, relative))
    if not root.startswith("/") or key != posixpath.join(remote_dir, video_stem(name)):
        raise RecoveryError("任务下载路径与历史记录不符")
    previous = record.get("previous") if managed else None
    if (previous is not None or direct) and not _Aria2._tls_history_allows(task.get("aria2_video_sizes", {}).get(key), record):
        raise RecoveryError("旧版下载记录已变化")
    return Target(gid, name, size, str(fid or ""), cloud_dir, relative, posixpath.join(remote_dir, name),
                  from_tls_failure=managed and not direct, partial=managed and record.get("partial") is True,
                  previous=previous, direct_md5=record["md5"] if direct else "")


def check_aria2(plugin, target, *, automatic=False):
    fields = ["gid", "status", "errorCode", "errorMessage", "completedLength", "files"]
    folder = posixpath.dirname(target.remote_path)
    stem = video_stem(target.name)

    def same_video(path):
        directory, name = posixpath.split(posixpath.normpath(path))
        name = name.removesuffix(".qas.part")
        return directory == folder and is_video_file({"file_name": name}) and video_stem(name) == stem

    def failed(item):
        files = item.get("files") or []
        expected = target.remote_path + (".qas.part" if target.partial else "")
        return _Aria2._tls_interrupted(item) and files[0].get("path") == expected

    def completed_previous(item):
        old = target.previous
        files = item.get("files") or []
        if (not automatic or not old or item.get("gid") != old["gid"]
                or item.get("status") != "complete" or len(files) != 1):
            return False
        path = posixpath.join(folder, old["name"])
        return (files[0].get("path") in (path, path + ".qas.part")
                and file_size_bytes(item.get("completedLength")) == file_size_bytes(files[0].get("completedLength"))
                == file_size_bytes(old["size"]))

    if target.direct_md5:
        # 直下没有 Aria2 GID。仅允许后台执行，仍须在下载前及发布前分别核对三个队列。
        if not automatic:
            raise RecoveryError("HTTPS 直下只能由后台下载队列执行")
    else:
        reply = plugin._make_rpc_request("aria2.tellStatus", [target.gid, fields])
        if not isinstance(reply, dict):
            raise RecoveryError("无法核对 Aria2 任务状态")
        status, error = reply.get("result"), reply.get("error")
        # 旧下载历史的 fid 在 fresh_link 后也可能存在，不能据此推断曾发生握手中断。
        missing = (automatic and target.from_tls_failure and target.fid and "result" not in reply
                   and isinstance(error, dict) and type(error.get("code")) is int and error["code"] == 1
                   and error.get("message") == f"GID {target.gid} is not found")
        if missing:
            print("Aria2 已无该任务记录，依据已保存的零进度 TLS 握手中断回执继续核对队列和文件",
                  file=sys.stderr, flush=True)
        elif ("error" in reply or not isinstance(status, dict) or status.get("gid") != target.gid or not failed(status)):
            raise RecoveryError("指定 GID 并非可恢复的零进度 TLS 握手失败任务")
    for method in ("aria2.tellStopped", "aria2.tellWaiting", "aria2.tellActive"):
        offset = 0
        while True:
            params = [fields] if method == "aria2.tellActive" else [offset, 100, fields]
            reply = plugin._make_rpc_request(method, params)
            if not isinstance(reply, dict) or "error" in reply or not isinstance(reply.get("result"), list):
                raise RecoveryError("无法核对 Aria2 队列")
            items = reply["result"]
            for item in items:
                if ((not target.direct_md5 and item.get("gid") == target.gid)
                        or any(same_video(f["path"]) for f in item["files"])):
                    if method != "aria2.tellStopped" or not (completed_previous(item) or (not target.direct_md5 and failed(item))):
                        raise RecoveryError("下载器中已有同目录同名视频任务")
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


def cloud_directory(account, target):
    if target.cloud_dir == "/":
        return "0"
    folders = account.get_fids([target.cloud_dir])
    if len(folders) != 1 or folders[0].get("file_path") != target.cloud_dir or not folders[0].get("fid"):
        raise RecoveryError("无法确认任务保存目录")
    return folders[0]["fid"]


def cloud_file(account, target, folder_id):
    listing = account.ls_dir(folder_id)
    if listing.get("code") != 0:
        raise RecoveryError("夸克保存目录读取失败")
    matches = [f for f in listing["data"]["list"] if f["file_name"] == target.name and not f.get("dir")]
    if (len(matches) != 1 or not matches[0].get("fid") or file_size_bytes(matches[0].get("size")) != target.size
            or (target.fid and str(matches[0]["fid"]) != target.fid)):
        raise RecoveryError("夸克保存目录中的视频与下载记录不符")
    return matches[0]


def fresh_link(account, target, expected_md5=None):
    folder_id = cloud_directory(account, target)
    saved = None if target.fid else cloud_file(account, target, folder_id)
    fid = target.fid or saved["fid"]
    response, cookie = account.download([fid])
    items = response.get("data")
    if response.get("code") != 0 or not isinstance(items, list) or len(items) != 1:
        raise RecoveryError("夸克未返回唯一的下载信息")
    item = items[0]
    parent = item.get("pdir_fid")
    if parent not in (None, ""):
        if str(parent) != str(folder_id):
            raise RecoveryError("夸克文件已移出任务保存目录")
    elif target.fid:
        saved = cloud_file(account, target, folder_id)
    md5 = str(item.get("md5", "")).lower()
    if (str(item.get("fid")) != str(fid) or item.get("file_name") != target.name
            or file_size_bytes(item.get("size")) != target.size or not re.fullmatch("[a-f0-9]{32}", md5)
            or (saved and saved.get("md5") and str(saved["md5"]).lower() != md5)
            or (expected_md5 and expected_md5 != md5)):
        raise RecoveryError("夸克下载信息与视频不符或缺少 MD5")
    url = item["download_url"]
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or re.search(r"[\\\x00-\x20]", url)
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)+(?:drive|pds)\.quark\.cn(?::443)?", parsed.netloc, re.I | re.ASCII)):
        raise RecoveryError("夸克下载地址未通过校验")
    return replace(target, fid=str(fid)), (url, cookie or account.cookie, md5)


def recovery_timeout(size):
    # 给大文件预留低速传输时间，独立的连接与读取超时仍会中断无响应请求。
    return min(24 * 3600, 7200 + (size // (48 * 1024)))


# 大文件逐段确认范围和长度，始终只开一条下载连接。
RANGE_SIZE = 16 * 1024 * 1024
RETRY_PROGRESS = 8 * 1024 * 1024
MAX_RETRIES = 32


def file_crc64(output, deadline):
    """从实际文件重新读取全部字节，按 OSS 的 CRC64 约定计算。"""
    if not sys.platform.startswith("linux"):
        raise RecoveryError("当前系统无法复核整文件 CRC64")
    try:
        import ctypes
        crc = ctypes.CDLL("liblzma.so.5").lzma_crc64
        crc.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint64]
        crc.restype = ctypes.c_uint64
    except (ImportError, OSError, AttributeError):
        raise RecoveryError("缺少 liblzma，无法复核整文件 CRC64") from None
    if crc(b"123456789", 9, 0) != 0x995DC9BBDF1939FA:
        raise RecoveryError("CRC64 自检失败")
    output.seek(0)
    value = 0
    while chunk := output.read(4 * 1024**2):
        remaining(deadline)
        value = crc(chunk, len(chunk), value)
    return value


def verify_multipart(output, account, target, expected_md5, deadline):
    # 部分分片对象的网盘 MD5 与下载字节不同。仍要求文件 ID、目录、大小及元数据全部未变。
    if not getattr(target, "fid", "") or target.size < 2:
        raise RecoveryError("下载内容未通过 MD5 校验")
    _, (url, cookie, _) = fresh_link(account, target, expected_md5)
    identity = None
    for pos in (0, target.size - 1):
        seconds = remaining(deadline)
        headers = {"Cookie": cookie, "User-Agent": account.USER_AGENT, "Accept-Encoding": "identity",
                   "Range": f"bytes={pos}-{pos}"}
        with requests.get(url, headers=headers, allow_redirects=False, verify=True, stream=True,
                          timeout=(min(10, seconds), min(30, seconds))) as response:
            h = response.headers
            etag = h.get("ETag", "")
            crc = h.get("x-oss-hash-crc64ecma", "")
            if (response.status_code != 206 or h.get("Content-Length") != "1"
                    or h.get("Content-Encoding", "identity").lower() != "identity"
                    or h.get("Content-Range") != f"bytes {pos}-{pos}/{target.size}"
                    or h.get("x-oss-object-type", "").lower() != "multipart"
                    or not re.fullmatch(r'"[0-9A-Fa-f]{32}-[1-9][0-9]{0,5}"', etag)
                    or not re.fullmatch(r"[0-9]{1,20}", crc) or int(crc) >= 2**64):
                raise RecoveryError("MD5 不一致，无法确认分片对象的整文件 CRC64")
            if identity is not None and identity != (etag, crc):
                raise RecoveryError("分片对象或整文件 CRC64 发生变化")
            identity = (etag, crc)
            data = iter(response.iter_content(1))
            byte = next(data, b"")
            if len(byte) != 1 or next(data, None) is not None:
                raise RecoveryError("分片对象校验响应长度异常")
        output.seek(pos)
        if output.read(1) != byte:
            raise RecoveryError("下载内容与分片对象的首尾字节不符")
    if file_crc64(output, deadline) != int(crc) or output.tell() != target.size:
        raise RecoveryError("下载内容未通过整文件 CRC64 校验")
    print("网盘 MD5 与下载内容不同，已复核同一分片对象的首尾字节和整文件 CRC64", file=sys.stderr, flush=True)


def stream_video(output, account, target, link, deadline, digest, check_current=None):
    # 同一个已验证直链的各段复用连接，换链即关闭，避免每 16 MiB 都重新握手。
    with (requests.Session() if target.size > RANGE_SIZE else nullcontext(requests)) as transport:
        _stream_video(output, account, target, link, deadline, digest, check_current, transport)


def _stream_video(output, account, target, link, deadline, digest, check_current, transport):
    url, cookie, expected = link
    initial = last_size = output.tell()
    last_update = time.monotonic()
    milestone = (initial * 10 // target.size + 1) * 10
    segmented = target.size > RANGE_SIZE
    while output.tell() < target.size:
        end = min(output.tell() + RANGE_SIZE, target.size)
        headers = {"Cookie": cookie, "User-Agent": account.USER_AGENT, "Accept-Encoding": "identity"}
        offset = output.tell()
        if segmented:
            headers["Range"] = f"bytes={offset}-{end - 1}"
        elif offset:
            headers["Range"] = f"bytes={offset}-"
        seconds = remaining(deadline)
        with transport.get(url, headers=headers, allow_redirects=False, verify=True, stream=True,
                           timeout=(min(10, seconds), min(30, seconds))) as response:
            if response.status_code in (408, 500, 502, 503, 504) and "Retry-After" not in response.headers:
                raise TransportError(f"下载服务暂不可用（HTTP {response.status_code}）")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise RecoveryError("视频响应编码异常，停止写入")
            if (offset or segmented) and response.status_code == 206:
                if response.headers.get("Content-Range") != f"bytes {offset}-{end - 1}/{target.size}":
                    raise RecoveryError("续传响应范围与已下载内容不符")
                if offset == initial and offset:
                    print(f"已确认续传位置，保留 {offset} 字节", file=sys.stderr, flush=True)
            elif response.status_code == 200 and "Content-Range" not in response.headers:
                end = target.size
                if offset:
                    print("服务器返回完整文件，重新校验并从头下载", file=sys.stderr, flush=True)
                    output.seek(0)
                    output.truncate()
                    offset = 0
                    digest = hashlib.md5(usedforsecurity=False)
                    milestone, last_size = 10, 0
            else:
                raise RecoveryError(f"下载响应状态异常（HTTP {response.status_code}）")
            length = response.headers.get("Content-Length")
            if length is not None and file_size_bytes(length) != end - offset:
                raise RecoveryError("下载响应大小与网盘文件不符")
            for chunk in response.iter_content(128 * 1024):
                remaining(deadline)
                done = output.tell() + len(chunk)
                if done > end:
                    raise RecoveryError("下载响应超出预期大小")
                output.write(chunk)
                digest.update(chunk)
                progress = done * 10000 // target.size
                now = time.monotonic()
                if progress >= milestone * 100 or now - last_update >= 20:
                    if check_current is not None:
                        check_current()
                    rate = (done - last_size) / max(now - last_update, 0.001) / 1024
                    percent = f"{progress / 100:.2f}" if progress < 10000 else "100"
                    print(f"已下载 {percent}% · {done / 2**20:.2f} MiB / {target.size / 2**20:.2f} MiB · {rate:.1f} KiB/s",
                          file=sys.stderr, flush=True)
                    last_update, last_size, milestone = now, done, (progress // 1000 + 1) * 10
        if output.tell() != end:
            raise requests.exceptions.ChunkedEncodingError("下载响应提前结束")
    if output.tell() != target.size:
        raise RecoveryError("下载内容未通过大小校验")
    if digest.hexdigest() != expected:
        try:
            verify_multipart(output, account, target, expected, deadline)
        finally:
            # 复核失败不能把探测位置当作断点并重写原有内容。
            output.seek(0, os.SEEK_END)


def copy_checkpoint(checkpoint, target, md5, folder, output, digest, deadline):
    """仅从本次回执绑定的普通文件读取前缀。绝不猜测或覆盖其他残留文件。"""
    name = checkpoint.get("part")
    if (not isinstance(name, str) or not re.fullmatch(r"\.qas-tls-[a-f0-9]{32}\.part", name)
            or checkpoint.get("md5") != md5 or checkpoint.get("gid") != target.gid
            or checkpoint.get("fid") != target.fid or checkpoint.get("size") != target.size):
        raise RecoveryError("续传记录与网盘文件不符")
    source = folder / name
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not 0 <= info.st_size <= target.size or os.path.samestat(info, os.fstat(output.fileno()))):
        raise RecoveryError("续传临时文件类型或大小异常")
    with open(source, "rb", opener=lambda p, flags: os.open(p, flags | getattr(os, "O_NOFOLLOW", 0))) as saved:
        if not os.path.samestat(info, os.fstat(saved.fileno())):
            raise RecoveryError("续传临时文件发生变化")
        while output.tell() < info.st_size:
            remaining(deadline)
            chunk = saved.read(min(1024**2, info.st_size - output.tell()))
            if not chunk:
                raise RecoveryError("续传临时文件长度不足")
            output.write(chunk)
            digest.update(chunk)
        if os.fstat(saved.fileno()).st_size != info.st_size:
            raise RecoveryError("续传临时文件仍在写入")
    print(f"已重新读取并计算 {info.st_size} 字节的摘要，等待完整文件校验", file=sys.stderr, flush=True)
    return source, info


def discard_previous(previous):
    if previous is None:
        return
    source, info = previous
    try:
        latest = source.lstat()
        if (os.path.samestat(info, latest) and info.st_size == latest.st_size
                and info.st_mtime_ns == latest.st_mtime_ns):
            source.unlink()
    except OSError:
        print("旧续传临时文件未清理", file=sys.stderr, flush=True)


def recover(config, suffix, download, *, before_publish=None, deadline=None, checkpoint=None, remember=None,
            check_current=None):
    """成功返回已核对的 Target。deadline 使用 time.monotonic() 的绝对时间。"""
    try:
        if deadline is None:
            deadline = time.monotonic() + recovery_timeout(select_target(config, suffix).size)
        remaining(deadline)
        return _recover(config, suffix, download, before_publish, deadline, checkpoint, remember, check_current)
    except RecoveryError:
        raise
    except requests.RequestException as exc:
        raise TransportError(f"网络请求失败（{type(exc).__name__}）") from None
    except OSError as exc:
        raise RecoveryError(f"共享目录读取或写入失败（{type(exc).__name__}）") from None
    except Exception as exc:
        raise RecoveryError(f"恢复检查未通过（{type(exc).__name__}）") from None


def _recover(config, suffix, download, before_publish, deadline, checkpoint, remember, check_current):
    target = select_target(config, suffix)
    plugin = Aria2(deadline=deadline, **config["plugins"]["aria2"])
    if not plugin.is_active:
        raise RecoveryError("Aria2 连接失败")
    automatic = download and callable(before_publish)
    check_aria2(plugin, target, automatic=automatic)
    destination = check_destination(target)
    cookies = Config.get_cookies(config.get("cookie"))
    if not cookies or not cookies[0]:
        raise RecoveryError("未配置夸克账号")
    account = Quark(cookies[0])
    account.deadline = deadline
    if check_current is not None:
        check_current()
    target, link = fresh_link(account, target, target.direct_md5 or None)
    remaining(deadline)
    if not download:
        return target
    print(f"核对通过，开始下载 {target.size} 字节", file=sys.stderr, flush=True)
    # 独占创建并沿用容器 umask，避免发布后播放器无权读取 0600 的文件。
    temporary = destination.parent / f".qas-tls-{secrets.token_hex(16)}.part"
    binding = {"part": temporary.name, "md5": link[2], "gid": target.gid, "fid": target.fid, "size": target.size}
    previous = None
    retain = False
    with temporary.open("x+b") as output:
        identity = os.fstat(output.fileno())
        try:
            digest = hashlib.md5(usedforsecurity=False)
            if automatic and target.managed:
                if checkpoint is not None:
                    previous = copy_checkpoint(checkpoint, target, link[2], destination.parent, output,
                                               digest, deadline)
                elif remember is not None:
                    remember(binding)
            initial = best_size = output.tell()
            stalled = 0
            for attempt in range(MAX_RETRIES + 1):
                try:
                    stream_video(output, account, target, link, deadline, digest, check_current)
                    break
                except (requests.RequestException, TransportError) as exc:
                    seconds = remaining(deadline)
                    done = output.tell()
                    # 服务器可能忽略 Range 从头返回，重复写入旧前缀不算进展。
                    stalled = 0 if done > best_size else stalled + 1
                    best_size = max(best_size, done)
                    # 有实质进展才追加机会，同时限制连续停滞、总请求次数和总时限。
                    max_retries = min(MAX_RETRIES, 5 + (best_size - initial) // RETRY_PROGRESS)
                    if stalled >= 2 or attempt >= max_retries or done >= target.size:
                        raise
                    delay = 0.5 * 2 ** min(attempt, 4) if best_size else 0
                    if seconds <= delay:
                        raise RecoveryError("剩余恢复时限不足以重试") from None
                    print(f"连接中断（{type(exc).__name__}），{delay:g} 秒后重新取链重试 {attempt + 1}/{max_retries}",
                          file=sys.stderr, flush=True)
                    if delay:
                        time.sleep(delay)
                        remaining(deadline)
                    if check_current is not None:
                        check_current()
                    _, link = fresh_link(account, target, link[2])
                    # 上一请求可能忽略 Range 并从头开始，按真实临时文件重算摘要。
                    output.seek(0)
                    digest = hashlib.md5(usedforsecurity=False)
                    while chunk := output.read(1024**2):
                        remaining(deadline)
                        digest.update(chunk)
            remaining(deadline)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            remaining(deadline)
            fresh_link(account, target, link[2])
            check_aria2(plugin, target, automatic=automatic)
            remaining(deadline)
            if before_publish is not None:
                before_publish()
            if check_destination(target) != destination or not os.path.samestat(identity, temporary.lstat()):
                raise RecoveryError("目标在下载过程中发生变化")
            remaining(deadline)
            try:
                publish_download(temporary, destination)
            except FileExistsError:
                raise RecoveryError("目标文件已存在，未覆盖原文件") from None
            except OSError as exc:
                retain = True
                raise RecoveryError(f"共享目录无法安全生成正式文件（错误码 {exc.errno}），已保留校验通过的临时文件") from None
            discard_previous(previous)
        except (requests.RequestException, TransportError) as exc:
            error = exc if isinstance(exc, TransportError) else TransportError(f"网络请求失败（{type(exc).__name__}）")
            if automatic and target.managed and remember is not None:
                # 网络中断时始终保留最长的已绑定前缀。即使只差发布前的网络复核，
                # 下一轮仍会重新计算完整摘要，不能仅凭文件长度确认完成。
                if not output.closed:
                    output.flush()
                    os.fsync(output.fileno())
                info = temporary.lstat()
                if (not os.path.samestat(identity, info) or info.st_nlink != 1
                        or not 0 <= info.st_size <= target.size):
                    raise RecoveryError("续传临时文件已变化") from None
                error.retained = previous is not None
                if info.st_size > (previous[1].st_size if previous else 0):
                    if check_current is not None:
                        check_current()
                    if previous:
                        remember(binding)
                    retain = error.retained = True
                    discard_previous(previous)
                    print(f"网络中断，已保留 {info.st_size} 字节供核验续传", file=sys.stderr, flush=True)
            raise error from None
        finally:
            output.close()
            if not retain and temporary.exists() and os.path.samestat(identity, temporary.lstat()):
                temporary.unlink()
    return target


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
        print("视频已通过大小与整文件校验并写入下载目录。AriaNg 仍保留原失败记录。")
    else:
        print("只读核对通过。加 --download 即可恢复该视频。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
