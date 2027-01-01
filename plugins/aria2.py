import hashlib
import os
import posixpath
import re
import stat
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import requests

from media_files import file_size_bytes, is_media_file, is_video_file, media_title, video_name_matches_task, video_stem
from run_progress import report_progress
from scripts.publish_download import publish_download

SLOW_BYTES_PER_SECOND = 1024 * 1024


def _video_stem(name):
    return video_stem(name) if is_video_file({"file_name": name}) else None


def quark_download_host(host):
    return (isinstance(host, str) and len(host) <= 253
            and bool(re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:drive|pds)\.quark\.cn", host)))


def _quark_https_host(url):
    if not isinstance(url, str) or re.search(r"[\\\x00-\x20]", url):
        return None
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
    except ValueError:
        return None
    if (parsed.scheme == "https" and quark_download_host(host)
            and parsed.netloc.lower() in (host, host + ":443")):
        return host
    return None


def direct_host_enabled(host):
    """仅对明确配置的夸克下载主机启用后台直下。"""
    return quark_download_host(host) and host in {
        s.strip().lower() for s in os.getenv("QAS_HTTPS_DIRECT_HOSTS", "").split(",")}


def valid_direct_record(record):
    return (record.get("origin") == "direct" and record.get("partial") is True
            and direct_host_enabled(record.get("host")) and isinstance(record.get("md5"), str)
            and bool(re.fullmatch("[a-f0-9]{32}", record["md5"])))


class Aria2:

    # 只为超时、低速、连接中断、DNS 和 HTTP 直链错误重新取链。
    _retryable_errors = {"2", "5", "6", "19", "22", "24", "29"}
    _max_refreshes = 2

    default_config = {
        "host_port": "172.17.0.1:6800",  # Aria2 RPC地址，填入格式支持：host:port 或 http(s)://host:port
        "secret": "",  # Aria2 RPC 密钥
        "dir": "/downloads",  # 下载目录，需要Aria2有权限访问
    }
    default_task_config = {
        "auto_download": True,  # 默认自动添加下载任务，可逐任务关闭
        "download_existing": False,  # 下次运行时补交保存目录内的文件，完成扫描后自动关闭
        "download_subdir": False,  # 是否递归下载子目录和文件
        "download_subtitles": False,  # 默认只下载视频；开启后同时下载字幕
        "save_path": "",  # 留空时使用任务保存目录，文件直接放入此目录，不复制源子目录结构
        "pause": False,  # 添加任务后为暂停状态，不自动开始（手动下载）
    }
    is_active = False
    rpc_url = None

    def __init__(self, **kwargs):
        self.plugin_name = self.__class__.__name__.lower()
        for key, value in self.default_config.items():
            setattr(self, key, kwargs.get(key, value))
        if kwargs:
            for key, _ in self.default_config.items():
                if key in kwargs:
                    setattr(self, key, kwargs[key])
                else:
                    print(f"{self.plugin_name} 模块缺少必要参数: {key}")
            if self.host_port and self.secret:
                self.rpc_url = self._get_rpc_url(self.host_port)
                if self.get_version():
                    self.is_active = True

    def _get_rpc_url(self, endpoint):
        """获取 RPC URL"""
        if "://" in endpoint:
            scheme, url_part = endpoint.split("://", 1)
            parts = url_part.split("/", 1)
            host_port = parts[0]
            path = parts[1] if len(parts) > 1 and parts[1] else "jsonrpc"
            return f"{scheme.lower()}://{host_port}/{path}"
        else:
            # 默认使用 HTTP
            return f"http://{self.host_port}/jsonrpc"

    def _recursive_dir(self, account, fid, parent_path, pending, recursive=True, download_subtitles=False):
        """递归遍历目录，获取所有文件和子目录"""
        print(f"Aria2下载: 递归目录 {parent_path}")
        response = account.ls_dir(fid)
        if response.get("code") != 0:
            raise RuntimeError("读取保存目录失败")
        for item in response["data"]["list"]:
            item_fid = item["fid"]
            item_name = item["file_name"]
            item_path = f"{parent_path}/{item_name}" if parent_path else item_name

            if item["dir"]:
                if recursive and not re.fullmatch(r"\.qas-upgrade-[a-f0-9]{24}", item_name):
                    self._recursive_dir(account, item_fid, item_path, pending,
                                        download_subtitles=download_subtitles)
            elif is_video_file(item) or (download_subtitles and is_media_file(item)):
                pending[str(item_fid)] = self._queue_entry(item_path, item)

    @staticmethod
    def _queue_entry(path, item):
        size = file_size_bytes(item.get("size"))
        if not _video_stem(os.path.basename(path)) or size is None:
            return path
        return {"path": path, "size": size, **({"replaced_video_names": item["replaced_video_names"]}
                if item.get("replaced_video_names") else {})}

    @staticmethod
    def _entry_path(entry):
        return entry["path"] if isinstance(entry, dict) else entry

    @staticmethod
    def _entry_size(entry):
        return file_size_bytes(entry.get("size")) if isinstance(entry, dict) else None

    def _update_pending(self, pending, additions):
        for fid, entry in additions.items():
            old = pending.get(fid)
            if isinstance(old, dict) and self._entry_path(entry) == old["path"]:
                if isinstance(entry, str):
                    continue
                if old.get("size") == entry.get("size"):
                    entry = {**old, **entry}
            pending[fid] = entry

    def _largest_pending(self, pending, account, *, held=None):
        groups = {}
        held = set(held or ())
        for fid, entry in pending.items():
            if fid in held:
                continue
            stem = _video_stem(os.path.basename(self._entry_path(entry)))
            if stem:
                groups.setdefault(stem, []).append(fid)
        for group in groups.values():
            if len(group) < 2:
                continue
            # 旧版本待重试队列仅存路径；有冲突时再补查字节数。
            for fid in group:
                if self._entry_size(pending[fid]) is None:
                    try:
                        response, _ = account.download([fid])
                        items = response.get("data")
                        if response.get("code") == 0 and isinstance(items, list) and len(items) == 1 and str(items[0].get("fid", fid)) == fid:
                            pending[fid] = self._queue_entry(self._entry_path(pending[fid]), items[0])
                    except Exception as exc:
                        print(f"Aria2下载: 读取旧队列文件大小失败（{type(exc).__name__}）")
            if any(self._entry_size(pending[fid]) is None for fid in group):
                held.update(group)
                print("Aria2下载: 同名视频大小尚未确认，保留队列下次比较")
                continue
            winner = max(group, key=lambda fid: self._entry_size(pending[fid]))
            for fid in group:
                if fid != winner:
                    pending.pop(fid)
        return held

    @staticmethod
    def _local_directory(relative):
        root = os.environ.get("QAS_ARIA2_LOCAL_DIR")
        if not root:
            return None
        folder = Path(root).resolve(strict=True)
        if not folder.is_dir():
            raise ValueError("下载根目录不可用")
        for component in relative.split("/"):
            if not component:
                continue
            if component in (".", "..") or any(c in component for c in "\\:\x00"):
                raise ValueError("下载目录无效")
            folder = folder / component
            if folder.is_symlink() or folder.resolve() != folder:
                raise ValueError("下载目录含符号链接")
        return folder

    @staticmethod
    def _local_versions(folder, name, retry=False, publishing=False):
        stem = _video_stem(name)
        if not stem or any(c in name for c in "/\\:\x00"):
            raise ValueError("视频文件名无效")
        if not folder.exists():
            return {}
        versions = {}
        for path in folder.iterdir():
            partial = path.name.removesuffix(".aria2")
            if partial.endswith(".qas.part") and _video_stem(partial.removesuffix(".qas.part")) == stem:
                if (partial == name + ".qas.part" and not path.is_symlink() and path.is_file()
                        and (retry or (publishing and path.name == partial))):
                    continue
                raise ValueError("同集仍有暂存视频或下载控制文件")
            if path.name.endswith(".aria2") and _video_stem(path.name[:-6]) == stem:
                if retry and path.name == name + ".aria2" and not path.is_symlink() and path.is_file():
                    continue
                raise ValueError("已有同名视频正在下载")
            if _video_stem(path.name) == stem:
                if path.is_symlink() or not path.is_file():
                    raise ValueError("同名目标文件不可安全替换")
                if retry and path.name == name and (folder / (name + ".aria2")).is_file():
                    # 预分配的残片可能与成品等大，交由 Aria2 读取自己的控制文件。
                    continue
                versions[path] = path.stat().st_size
        return versions

    @staticmethod
    def _can_replace_local(task, name, versions, previous, shared):
        if not shared or not versions:
            return True
        if video_name_matches_task(task.get("taskname", ""), name):
            return True
        return bool(previous and all(path.name == previous["name"] and size == previous["size"]
                                     for path, size in versions.items()))

    @staticmethod
    def _missing_gid(response, gid=None):
        if not isinstance(response, dict) or "result" in response:
            return False
        error = response.get("error") or {}
        if not isinstance(error, dict) or type(error.get("code")) is not int or error["code"] != 1:
            return False
        if gid is not None:
            return error.get("message") == f"GID {gid} is not found"
        return re.search(r"\bgid\b.*not found", str(error.get("message", "")), re.I)

    @staticmethod
    def _error_code(value):
        return str(value) if re.fullmatch(r"-?[0-9]{1,6}", str(value)) else "未知"

    @staticmethod
    def _tls_interrupted(status):
        # 仅识别已知的零字节握手失败。重新申请直链仍须严格验证证书和域名。
        files = status.get("files") or []
        return (status.get("status") == "error" and str(status.get("errorCode")) == "1"
                and str(status.get("completedLength")) == "0"
                and len(files) == 1 and str(files[0].get("completedLength", 0)) == "0"
                and str(status.get("errorMessage", "")).strip().casefold()
                in ("ssl/tls handshake failure: ssl i/o error",
                    "ssl/tls handshake failure: hostname does not match"))

    @staticmethod
    def _upgrade_prefix(name):
        if not isinstance(name, str) or re.search(r"[\\/:\x00-\x1f]", name) or not _video_stem(name):
            raise ValueError("视频文件名无效")
        raw = name.encode("utf-8")
        if len(raw) > 255:
            raise ValueError("目标文件名过长")
        # 给唯一编号、.part 和 Aria2 控制文件留出空间。长片名保留开头和末尾的集号。
        if len(raw) <= 192:
            return name
        head = raw[:128].decode("utf-8", "ignore")
        tail = raw[-48:].decode("utf-8", "ignore")
        return f"{head}-{hashlib.sha256(raw).hexdigest()[:12]}-{tail}"

    @classmethod
    def _upgrade_stage(cls, name):
        return f"{cls._upgrade_prefix(name)}.qas-{uuid.uuid4().hex}.part"

    @classmethod
    def _upgrade_gid(cls, name, stage):
        # 旧任务没有片名前缀，沿用原路径和断点。新任务的前缀必须与目标文件对应。
        match = re.fullmatch(r"(.*)\.qas-([a-f0-9]{32})\.part", stage) if isinstance(stage, str) else None
        if not match or match[1] not in ("", cls._upgrade_prefix(name)):
            raise ValueError("暂存文件名无效")
        return match[2][:16]

    @staticmethod
    def _output_name(record):
        # 修复已提交任务的成品名时，Aria2 仍持有原来的暂存文件和断点。
        if "partial_source" in record:
            source = record["partial_source"]
            if (record.get("partial") is not True or "stage" in record or not isinstance(source, str)
                    or re.search(r"[\\/:\x00-\x1f]", source) or not _video_stem(source)
                    or Path(source).suffix.casefold() != Path(record["name"]).suffix.casefold()):
                raise ValueError("原暂存文件名无效")
            return source + ".qas.part"
        return record.get("stage") or record["name"] + (".qas.part" if record.get("partial") else "")

    def _publication_temp(self, folder, record):
        temp = folder / self._output_name(record)
        if "partial_source" in record:
            if (self._local_versions(folder, record["partial_source"], publishing=True)
                    or os.path.lexists(folder / (record["name"] + ".qas.part"))):
                raise ValueError("原暂存文件仍在使用或已有同名视频")
        return temp

    @staticmethod
    def _tls_retryable(receipt):
        # 已领取的恢复任务在后台运行期间保持独占，进程中断后由用户手动重排。
        started = receipt.get("attempted_at")
        timeout = receipt.get("attempt_timeout", 7200)
        return (receipt.get("failed") is True or
                (type(started) in (float, int) and started > 0 and type(timeout) is int
                 and time.time() - started > timeout + 400))

    def _same_tls_video(self, receipt, fid, name, size):
        return (bool(size) and receipt.get("fid") == fid and receipt.get("name") == name
                and self._entry_size(receipt) == size)

    @staticmethod
    def _tls_history_allows(history, record):
        """只放行本次握手失败时明确绑定的较小旧版本，历史回执不自动补交。"""
        if not isinstance(record, dict) or record.get("confirmed") or record.get("cancelled"):
            return False
        if history is None:
            return "previous" not in record
        if not isinstance(history, dict) or history.get("cancelled"):
            return False
        if not history.get("confirmed"):
            return "previous" not in record
        if (record.get("partial") is not True or history.get("confirmed") is not True
                or record.get("previous") != {k: history.get(k) for k in ("gid", "name", "size")}):
            return False
        for item in (history, record):
            name, gid = item.get("name"), item.get("gid")
            if (not isinstance(name, str) or re.search(r"[/\\:\x00-\x1f]", name) or not _video_stem(name)
                    or not isinstance(gid, str) or not re.fullmatch(r"[a-fA-F0-9]{16}", gid)):
                return False
        old_size = file_size_bytes(history.get("size"))
        return (history["gid"].lower() != record["gid"].lower()
                and video_stem(history["name"]) == video_stem(record["name"])
                and old_size is not None and old_size < (file_size_bytes(record.get("size")) or 0))

    def _tls_ready(self, task, record, folder, remote_dir):
        """HTTPS 恢复只支持保存目录直属的普通文件，不能覆盖本地文件或接管分片。"""
        root = os.environ.get("QAS_ARIA2_LOCAL_DIR")
        fid, name = record.get("fid"), record["name"]
        cloud_dir = task["savepath"]
        previous = task.get("aria2_video_sizes", {}).get(posixpath.join(remote_dir, video_stem(name)))
        if not self._tls_history_allows(previous, record):
            return False
        if (folder is None or not root or not self._entry_size(record)
                or not isinstance(fid, str) or not fid.strip()
                or not isinstance(record.get("gid"), str) or not re.fullmatch(r"[a-fA-F0-9]{16}", record["gid"])
                or record.get("stage") or task.get("addition", {}).get("aria2", {}).get("pause")
                or not remote_dir.startswith("/") or not cloud_dir
                or re.search(r"[\\:\x00-\x1f]", cloud_dir + remote_dir + name)
                or any(part in (".", "..") for part in (cloud_dir + "/" + remote_dir).split("/"))):
            return False
        try:
            return (Path(root).resolve(strict=True) == Path(root) and folder.is_dir()
                    and os.access(folder, os.R_OK | os.W_OK | os.X_OK)
                    and not self._local_versions(folder, name))
        except (OSError, ValueError):
            return False

    def _queue_direct(self, task, folder, remote_dir, key, fid, entry, item, *, new_file):
        """已知有握手故障的节点直接排入校验下载队列。只存身份信息，不持久化临时链接。"""
        host = _quark_https_host(item["download_url"])
        if not host:
            raise ValueError("下载地址未通过核验")
        if not direct_host_enabled(host):
            return False
        path = self._entry_path(entry)
        name = posixpath.basename(path)
        size = self._entry_size(entry)
        md5 = str(item.get("md5", "")).lower()
        if (not size or self._entry_size(item) != size or str(item.get("fid")) != fid
                or item.get("file_name") != name or not re.fullmatch("[a-f0-9]{32}", md5)):
            raise ValueError("下载信息与新转存的文件不符")
        if not new_file or path != posixpath.join(task["savepath"], name) or key in task.get("aria2_tls_failures", {}):
            return False
        # 与握手中断共用互斥锁和续传状态。此编号仅供本地关联，不能用作 Aria2 RPC 参数。
        receipt = {"origin": "direct", "host": host, "md5": md5, "gid": uuid.uuid4().hex[:16],
                   "fid": fid, "name": name, "size": size, "partial": True}
        history = task.get("aria2_video_sizes", {}).get(key)
        if history:
            if not history.get("confirmed"):
                return False
            receipt["previous"] = {k: history.get(k) for k in ("gid", "name", "size")}
        if not self._tls_ready(task, receipt, folder, remote_dir):
            return False
        task.setdefault("aria2_tls_failures", {})[key] = receipt
        print(f"📥 HTTPS已排队: {path}（编号: {receipt['gid']}）")
        print("该下载节点已配置 HTTPS 直下，进度和校验结果见运行日志，不会在 AriaNG 创建任务")
        return True

    @staticmethod
    def _stage_checkpoint(temporary, size):
        control = Path(str(temporary) + ".aria2")
        if not any(os.path.lexists(p) for p in (temporary, control)):
            return False
        # 预分配的文件可能已与成品等大，唯有 Aria2 的配套控制文件能确定已完成的分片。
        for path in (temporary, control):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size <= 0:
                raise ValueError("暂存文件或下载断点不完整")
        if temporary.stat().st_size > size:
            raise ValueError("暂存文件超过目标大小")
        return True

    def _retry_download(self, record, pending, temporary=None):
        attempt = record.get("attempt", 0) + 1
        if attempt > self._max_refreshes:
            print(f"Aria2下载: 已达换链重试上限，保留已有文件 {record['name']}")
            return
        entry = {
            "path": record["path"], "size": record["size"], "attempt": attempt,
            "retry_after": record.get("submitted_at", time.time()) + 30 * attempt,
            "retry_dir": record.get("dir"), "retry_stage": temporary is not None,
        }
        if temporary is not None and not record.get("size_mismatch"):
            if self._stage_checkpoint(temporary, record["size"]):
                # 原 GID 可能仍在停止列表，续传使用新 GID，但必须复用原路径和断点。
                entry.update(stage=temporary.name, resume_gid=uuid.uuid4().hex[:16])
                print(f"Aria2下载: 已保留暂存文件和断点，换链后续传 {record['name']}")
        if record.get("partial"):
            entry["partial"] = True
        pending[record["fid"]] = entry
        print(f"Aria2下载: 待重新获取直链（第 {attempt}/{self._max_refreshes} 次）{record['name']}")

    def _download_statuses(self, task, remote_dir, pending):
        records = list(task.get("aria2_tracking", {}).values())
        records.extend(task.get("aria2_pending_upgrades", {}).values())
        for entry in pending.values():
            stem = _video_stem(os.path.basename(self._entry_path(entry)))
            if stem:
                previous = task.get("aria2_video_sizes", {}).get(posixpath.join(remote_dir, stem))
                if isinstance(previous, dict) and not previous.get("confirmed"):
                    records.append(previous)
        gids = list(dict.fromkeys(r["gid"] for r in records
                                  if isinstance(r, dict) and isinstance(r.get("gid"), str) and r["gid"]))
        fields = ["status", "files", "totalLength", "errorCode", "errorMessage", "completedLength", "downloadSpeed",
                  "connections"]
        return self.statuses_by_gid(gids, fields)

    def statuses_by_gid(self, gids, fields):
        statuses = {}
        for offset in range(0, len(gids), 32):
            batch = gids[offset:offset + 32]
            if len(batch) == 1:
                statuses[batch[0]] = self._make_rpc_request("aria2.tellStatus", [batch[0], fields])
                continue
            # system.multicall 的认证参数属于各子调用。
            auth = [f"token:{self.secret}"] if self.secret else []
            calls = [{"methodName": "aria2.tellStatus", "params": [*auth, gid, fields]} for gid in batch]
            response = self._make_rpc_request("system.multicall", [calls])
            results = response.get("result")
            if not isinstance(results, list) or len(results) != len(batch):
                print("Aria2下载: 批量复核暂不可用，下次重试")
                continue
            for gid, result in zip(batch, results):
                if isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict):
                    statuses[gid] = {"result": result[0]}
                elif isinstance(result, dict):
                    statuses[gid] = {"error": result}
        return statuses

    @staticmethod
    def _connection_gap(status, path, size, limit):
        files = status.get("files") or []
        if (status.get("status") != "active" or len(files) != 1 or files[0].get("path") != path
                or not size or file_size_bytes(status.get("totalLength")) != size
                or int(status["downloadSpeed"]) >= SLOW_BYTES_PER_SECOND
                or not 0 < int(status["completedLength"]) <= size - 32 * 1024 * 1024):
            return 0
        uris = files[0].get("uris") or []
        if not uris or not all(_quark_https_host(u.get("uri")) for u in uris):
            return 0
        # 仍可调度的地址留给 Aria2，不能每次复核都往队列追加地址。
        return max(0, limit - int(status["connections"]) - sum(u.get("status") == "waiting" for u in uris))

    def _recover_connections(self, record, status, account, path):
        """只给持续低速且丢失连接的活动下载补充同文件地址，不中止原 GID。"""
        if account is None or "connections" not in status or record.get("cancelled"):
            return
        now = time.time()
        gid, size = record["gid"], self._entry_size(record)
        try:
            if not self._connection_gap(status, path, size, record.get("slow_limit", 4)):
                record.pop("slow_since", None)
                record.pop("speed_recovery", None)
                return
            if record.get("slow_attempts", 0) >= 3:
                record["speed_recovery"] = "deferred"
                return
            if now - record.get("slow_last", 0) < 300:
                record["speed_recovery"] = "cooldown"
                return
            options = self._make_rpc_request("aria2.getOption", [gid]).get("result") or {}
            limit = min(4, int(options["split"]), int(options["max-connection-per-server"]))
            record["slow_limit"] = limit
            if (options.get("out") != posixpath.basename(path) or options.get("dir") != posixpath.dirname(path)
                    or int(options.get("max-download-limit", 0))
                    or not self._connection_gap(status, path, size, limit)):
                record.pop("slow_since", None)
                record.pop("speed_recovery", None)
                return
            if now - record.setdefault("slow_since", now) < 90:
                record["speed_recovery"] = "checking"
                return
            record["speed_recovery"] = "deferred"
            record["slow_last"] = now
            global_options = self._make_rpc_request("aria2.getGlobalOption").get("result")
            # Aria2 1.36 的 getOption 可能省略证书设置。只在该字段缺失时读取全局值。
            if (not global_options or int(global_options["max-overall-download-limit"])
                    or options.get("check-certificate", global_options.get("check-certificate")) != "true"):
                return
            record["slow_attempts"] = record.get("slow_attempts", 0) + 1
            item, _ = self._download_info(account, record["fid"], record, record["name"], True)
            url = item and item.get("download_url")
            host = _quark_https_host(url)
            if not host or (record.get("md5") and str(item.get("md5")).lower() != record["md5"]):
                return
            fields = ["status", "files", "connections", "totalLength", "downloadSpeed", "completedLength"]
            fresh = self._make_rpc_request("aria2.tellStatus", [gid, fields]).get("result") or {}
            gap = self._connection_gap(fresh, path, size, limit)
            if not gap or not all(_quark_https_host(u["uri"]) == host
                                  and urlsplit(u["uri"]).path == urlsplit(url).path
                                  for u in fresh["files"][0]["uris"]):
                return
            added = self._make_rpc_request("aria2.changeUri", [gid, 1, [], [url] * gap, 0]).get("result")
            if isinstance(added, list) and len(added) == 2 and added[0] == 0 and 0 < added[1] <= gap:
                record["speed_recovery"] = "reconnected"
                print(f"Aria2下载: 低速，已请求补充 {added[1]} 个连接，保留原下载进度 {record['name']}")
        except Exception as exc:
            record["speed_recovery"] = "deferred"
            print(f"Aria2下载: 暂缓补充连接（{type(exc).__name__}），保持原下载 {record['name']}")

    def _poll_download(self, record, remote_dir, pending, statuses, temporary=None, account=None):
        """只复核本程序提交的 GID。只有明确的临时失败才允许换链。"""
        response = statuses.get(record["gid"], {})
        status = response.get("result")
        if not isinstance(status, dict):
            status = {}
        state = status.get("status")
        name = record["name"]
        if self._missing_gid(response):
            if not record.get("partial") or temporary is not None:
                print(f"Aria2下载: 下载记录已失效，保留已有文件，停止跟踪 {name}")
            return {"status": "missing"}
        if not state:
            print(f"Aria2下载: 下载状态暂不可查询，下次复核 {name}")
            return {}
        files = status.get("files") or []
        expected = posixpath.join(remote_dir, self._output_name(record))
        if files and (not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict)
                      or posixpath.normpath(files[0].get("path", "")) != expected):
            raise ValueError("下载记录路径与提交时不符")
        if state == "removed":
            print(f"Aria2下载: 已取消，停止跟踪 {name}")
        elif state == "error":
            code = self._error_code(status.get("errorCode"))
            tls_io = self._tls_interrupted(status)
            reason = "，TLS 握手时连接中断，未收到数据" if tls_io else ""
            message = str(status.get("errorMessage", "")).strip().casefold()
            disconnected = code == "1" and message.rstrip(".") in ("no uri available", "got eof from the server")
            if disconnected:
                reason = "，下载连接全部中断"
            elif message == "ssl/tls handshake failure: hostname does not match":
                reason = "，TLS 证书域名不匹配，已拒绝连接"
            print(f"Aria2下载: 下载失败（错误码 {code}{reason}）{name}")
            if temporary is not None and not files and (temporary.exists() or Path(str(temporary) + ".aria2").exists()):
                print(f"Aria2下载: 失败记录缺少文件路径，保留暂存文件 {name}")
            # 普通下载的 TLS 失败由 _finish_downloads 决定走 HTTPS 还是重新取链。
            elif code in self._retryable_errors or (tls_io and temporary is not None) or (disconnected and files):
                self._retry_download(record, pending, temporary)
                if tls_io and record["fid"] in pending:
                    pending[record["fid"]]["tls_retry"] = True
        elif state in ("paused", "waiting"):
            record.pop("slow_since", None)
            record.pop("speed_recovery", None)
            label = "已暂停" if state == "paused" else "排队中"
            print(f"Aria2下载: {label} {name}")
        elif state == "active":
            speed = file_size_bytes(status.get("downloadSpeed")) or 0
            done = file_size_bytes(status.get("completedLength")) or 0
            print(f"Aria2下载: 下载中，已接收 {done} 字节，当前 {speed} B/s {name}")
            self._recover_connections(record, status, account, expected)
        return status

    @staticmethod
    def _managed_partial(task, record):
        name, fid = record["name"], record["fid"]
        cloud_dir = task.get("savepath")
        return (record.get("partial") is True and "stage" not in record and not record.get("cancelled")
                and not task.get("addition", {}).get("aria2", {}).get("pause")
                and isinstance(fid, str) and fid.strip() and fid != "0"
                and isinstance(cloud_dir, str) and cloud_dir.startswith("/")
                and record["path"] == posixpath.join(cloud_dir, name)
                and not re.search(r"[\\:\x00-\x1f]", record["path"])
                and not any(part in (".", "..") for part in cloud_dir.split("/")))

    def _tracking_md5(self, task, record, item, account):
        """只绑定本次网盘下载信息，不能从文件名或历史记录补猜摘要。"""
        md5, parent = item.get("md5"), item.get("pdir_fid")
        folders = getattr(account, "savepath_fid", None)
        if parent not in (None, "") and (not isinstance(folders, dict)
                                          or str(parent) != str(folders.get(task.get("savepath"), ""))):
            return None
        if (self._managed_partial(task, record) and self._entry_size(item) == record["size"]
                and item.get("file_name") == record["name"] and item.get("fid") == record["fid"]
                and all(item.get(field, record["path"]) == record["path"] for field in ("path", "file_path"))
                and isinstance(md5, str) and re.fullmatch(r"[a-fA-F0-9]{32}", md5) and md5 != "0" * 32):
            return md5.lower()

    @staticmethod
    def _partial_identity(info, size):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
            raise ValueError("暂存文件类型或大小不符")
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    @staticmethod
    def _verify_multipart(source, task, record, account):
        # 仅复用只读目录/文件核验与两个单字节探测，不启动 HTTPS 下载或续传。
        cookie = getattr(account, "cookie", None)
        if not isinstance(cookie, str) or not cookie.strip():
            raise ValueError("与网盘 MD5 不符，缺少核对分片所需的账号")
        try:
            from scripts.recover_aria2_tls import Quark, Target, verify_multipart

            relative = (task.get("addition", {}).get("aria2", {}).get("save_path") or task["savepath"]).strip("/")
            target = Target(record["gid"], record["name"], record["size"], record["fid"], task["savepath"],
                            relative, posixpath.join(record["dir"], record["name"]), partial=True)
            verifier = Quark(cookie)
            verifier.deadline = time.monotonic() + 55
            verify_multipart(source, verifier, target, record["md5"], verifier.deadline)
        except Exception:
            # 请求异常可能包含带签名的临时链接。只能向外传递固定说明。
            raise ValueError("与网盘 MD5 不符，分片 CRC64 未通过或无法核对") from None

    def _publish_missing(self, task, record, response, folder, key, account):
        """仅在本次 GID 已回收时，以网盘 MD5 和稳定的本地文件补证下载完成。"""
        gid, name, size = record["gid"], record["name"], self._entry_size(record)
        md5, stem = record.get("md5"), _video_stem(name)
        if (not self._managed_partial(task, record) or not size or not re.fullmatch(r"[a-fA-F0-9]{16}", gid)
                or not self._missing_gid(response, gid) or not isinstance(md5, str)
                or not re.fullmatch(r"[a-f0-9]{32}", md5) or md5 == "0" * 32):
            raise ValueError("缺少可信的下载记录或网盘 MD5")
        if (any(key in task.get(field, {}) for field in ("aria2_pending_upgrades", "aria2_tls_failures", "aria2_video_sizes"))
                or any(other is not record and _video_stem(other["name"]) == stem
                       for other in task["aria2_tracking"].values())):
            raise ValueError("已有其他同集记录")
        if folder is None or not folder.is_dir():
            raise ValueError("共享下载目录不可用")
        temp = self._publication_temp(folder, record)

        def check_file():
            if (folder.resolve(strict=True) != folder or self._publication_temp(folder, record) != temp
                    or self._local_versions(folder, name, publishing=True)):
                raise ValueError("下载目录已变化或已有同名视频")
            return self._partial_identity(temp.lstat(), size)

        identity = check_file()
        stems = {stem, _video_stem(record.get("partial_source", name))}
        if any(self._queue_conflict(record["dir"], item, gid) for item in stems):
            raise ValueError("下载器队列存在冲突或无法核对")
        print(f"Aria2下载: 下载记录已失效，正在校验暂存文件 MD5 {name}", flush=True)
        flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with open(temp, "rb", opener=lambda path, mode: os.open(path, mode | flags)) as source:
            if self._partial_identity(os.fstat(source.fileno()), size) != identity:
                raise ValueError("暂存文件已变化")
            digest = hashlib.md5(usedforsecurity=False)
            remaining = size
            while remaining:
                chunk = source.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError("暂存文件读取不完整")
                digest.update(chunk)
                remaining -= len(chunk)
            if source.read(1) or self._partial_identity(os.fstat(source.fileno()), size) != identity:
                raise ValueError("校验期间暂存文件已变化")
            algorithm = "MD5"
            if digest.hexdigest() != md5:
                self._verify_multipart(source, task, record, account)
                algorithm = "CRC64"
                if self._partial_identity(os.fstat(source.fileno()), size) != identity:
                    raise ValueError("校验期间暂存文件已变化")
        # 大文件计算摘要期间，可能又有人提交、取消或改写了同集文件。
        reply = self._make_rpc_request("aria2.tellStatus", [gid, ["status"]])
        if not self._missing_gid(reply, gid) or any(self._queue_conflict(record["dir"], item, gid) for item in stems):
            raise ValueError("校验后无法确认下载器状态")
        if check_file() != identity:
            raise ValueError("校验后暂存文件已变化")
        self._publish_partial(temp, folder / name)
        print(f"Aria2下载: 暂存文件 {algorithm} 校验通过，已安全发布 {name}")
        return size

    def _publish_new(self, record, status, folder, size):
        """只发布本程序跟踪、Aria2 已完成且大小一致的本地临时文件。"""
        name = record["name"]
        if folder is None or not folder.is_dir():
            raise ValueError("共享下载目录不可用")
        temp, target = self._publication_temp(folder, record), folder / name
        files = status.get("files") or []
        if (len(files) != 1 or not record.get("size") or size != record["size"]
                or str(status.get("errorCode", "0")) != "0" or record.get("cancelled")
                or file_size_bytes(status.get("completedLength")) != size
                or file_size_bytes(files[0].get("completedLength")) != size
                or os.path.lexists(str(temp) + ".aria2")):
            raise ValueError("完成记录或文件大小不符")
        self._partial_identity(temp.lstat(), size)
        if self._local_versions(folder, name, publishing=True):
            raise ValueError("目录已有同名视频")
        self._publish_partial(temp, target)

    @staticmethod
    def _publish_partial(temp, target):
        publish_download(temp, target)
        if temp.exists() and not temp.is_symlink() and target.is_file() and temp.samefile(target):
            temp.unlink()

    def _finish_downloads(self, task, folder, remote_dir, pending, statuses, account=None):
        tracking = task.get("aria2_tracking", {})
        for fid, record in list(tracking.items()):
            try:
                name = record["name"]
                if record["dir"] != remote_dir:
                    print(f"Aria2下载: 下载目录已调整，停止跟踪旧目录 {name}")
                    tracking.pop(fid)
                    continue
                if (record["fid"] != fid or name != os.path.basename(record["path"])
                        or not _video_stem(name) or any(c in name for c in "/\\:\x00")):
                    raise ValueError("下载记录与当前视频不符")
                pending.pop(fid, None)
                status = self._poll_download(record, remote_dir, pending, statuses, account=account)
                state = status.get("status")
                key = posixpath.join(remote_dir, _video_stem(name))
                if (state in ("complete", "missing") and record.get("partial")
                        and record.get("publish_retry_after", 0) > time.time()):
                    continue
                if self._tls_interrupted(status):
                    receipt = {k: record[k] for k in ("gid", "name", "size", "fid", "partial") if k in record}
                    history = task.get("aria2_video_sizes", {}).get(key)
                    if receipt.get("partial") is True and isinstance(history, dict) and history.get("confirmed"):
                        receipt["previous"] = {k: history.get(k) for k in ("gid", "name", "size")}
                    direct = (not record.get("stage") and record["path"] == posixpath.join(task["savepath"], name)
                              and status["files"][0]["path"] == posixpath.join(remote_dir, self._output_name(record))
                              and key not in task.get("aria2_pending_upgrades", {})
                              and self._tls_ready(task, receipt, folder, remote_dir))
                    if not direct:
                        receipt.pop("previous", None)
                        self._retry_download(record, pending)
                        if fid in pending:
                            pending[fid]["tls_retry"] = True
                    if direct or (self._entry_size(record) and record.get("attempt", 0) >= self._max_refreshes):
                        task.setdefault("aria2_tls_failures", {}).setdefault(key, receipt)
                        if direct:
                            print(f"Aria2下载: 已安排后台 HTTPS 下载恢复 {name}")
                        else:
                            print(f"Aria2下载: TLS 换链已达上限，可按 GID 尾号 {record['gid'][-5:]} 单独核验恢复 {name}")
                if state == "complete" or (state == "missing" and record.get("partial")):
                    try:
                        if state == "missing":
                            size = self._publish_missing(task, record, statuses.get(record["gid"]), folder, key, account)
                        else:
                            size = file_size_bytes(status.get("totalLength"))
                            if not size or (record["size"] and size != record["size"]):
                                raise ValueError("完成记录大小与网盘不符")
                            if record.get("partial"):
                                self._publish_new(record, status, folder, size)
                    except (ValueError, OSError) as exc:
                        if state == "missing":
                            reason = exc.strerror if isinstance(exc, OSError) else str(exc)
                            print(f"Aria2下载: 下载记录已失效，暂存文件未发布（{reason}），保留已有文件 {name}")
                        else:
                            print(f"Aria2下载: 下载复核未完成（{exc}），保留已有文件 {name}")
                        if record.get("partial"):
                            # 共享挂载及控制文件可能延迟多轮才就绪。仅复核原 GID，不重复提交下载。
                            failures = min(record.get("publish_failures", 0) + 1, 7)
                            record["publish_failures"] = failures
                            if failures > 1:
                                record["publish_retry_after"] = time.time() + min(3600, 120 * 2 ** (failures - 2))
                            continue
                    else:
                        task.setdefault("aria2_video_sizes", {})[key] = {
                            "size": size, "name": name, "gid": record["gid"], "confirmed": True}
                        print(f"Aria2下载: 已确认下载完成 {name}")
                if state in ("complete", "removed", "error", "missing"):
                    tracking.pop(fid)
            except (ValueError, KeyError, TypeError):
                print("Aria2下载: 下载记录无法确认，保留现有文件")
        if not tracking:
            task.pop("aria2_tracking", None)

    def _finish_upgrades(self, task, folder, remote_dir, pending, shared, statuses, account=None):
        upgrades = task.get("aria2_pending_upgrades", {})
        for key, record in list(upgrades.items()):
            try:
                name, stage, size = record["name"], record["stage"], self._entry_size(record)
                self._upgrade_gid(name, stage)
                if (not size or name != os.path.basename(record["path"])
                        or key != posixpath.join(remote_dir, _video_stem(name) or "")):
                    raise ValueError("暂存任务与当前下载目录不符")
                pending.pop(record["fid"], None)
                if folder is None:
                    response = statuses.get(record["gid"], {})
                    if (response.get("result") or {}).get("status") == "removed" or self._missing_gid(response):
                        upgrades.pop(key)
                        print(f"Aria2下载: 暂存任务已取消或记录已失效，停止跟踪 {name}")
                    else:
                        print("Aria2下载: 较大版本待确认，请挂载共享下载目录后继续")
                    continue
                temporary, target = folder / stage, folder / name
                status = self._poll_download(record, remote_dir, pending, statuses, temporary, account)
                if status.get("status") in ("error", "removed", "missing"):
                    upgrades.pop(key)
                    continue
                if status.get("status") != "complete":
                    continue
                files = status.get("files") or []
                if (not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict)
                        or posixpath.normpath(files[0].get("path", "")) != posixpath.join(remote_dir, stage)):
                    raise ValueError("RPC 完成记录与暂存文件不符")
                versions = self._local_versions(folder, name)
                if temporary.is_symlink() or Path(str(temporary) + ".aria2").exists():
                    raise ValueError("暂存文件状态不符")
                if (file_size_bytes(status.get("totalLength")) != size
                        or (temporary.exists() and (not temporary.is_file() or temporary.stat().st_size != size))
                        or (not temporary.exists() and versions.get(target) != size)):
                    if record.get("size_mismatch"):
                        self._retry_download(record, pending, temporary)
                        upgrades.pop(key)
                    else:
                        record["size_mismatch"] = True
                        print(f"Aria2下载: 暂存大小未通过验证，保留原视频并在下次运行复核 {name}")
                    continue
                if temporary.exists():
                    if max(versions.values(), default=-1) >= size:
                        temporary.unlink()
                        upgrades.pop(key)
                        continue
                smaller = {path: old_size for path, old_size in versions.items() if old_size < size}
                previous = task.get("aria2_video_sizes", {}).get(key)
                if not self._can_replace_local(task, name, smaller, previous, shared):
                    raise ValueError("共享目录已有同名视频，无法确认归属")
                if temporary.exists():
                    os.replace(temporary, target)
                # 中断后可从已经原子换入的目标重试清理。
                if target.is_symlink() or not target.is_file() or target.stat().st_size != size:
                    raise ValueError("目标文件未通过验证")
                for path, previous_size in smaller.items():
                    if path != target and not path.is_symlink() and path.stat().st_size == previous_size:
                        path.unlink()
                task.setdefault("aria2_video_sizes", {})[key] = {
                    "size": size, "name": name, "gid": record["gid"], "confirmed": True}
                upgrades.pop(key)
                print(f"Aria2下载: 已校验并换入较大的视频 {name}")
            except (OSError, ValueError, TypeError, KeyError) as exc:
                print(f"Aria2下载: 暂存升级尚未完成（{exc}），下次运行继续")
        if not upgrades:
            task.pop("aria2_pending_upgrades", None)

    @staticmethod
    def _belongs_to_task(task, path):
        """共享目录只补交当前任务默认规则已生成的文件，不猜测原始标题。"""
        template = re.fullmatch(r"\{TASKNAME\}([ ._-]S\d{2,3}E)\{EXX\}\.\{EXT\}", task.get("replace", ""))
        title = media_title(task.get("taskname", ""))
        if not template or not title:
            return False
        stem = os.path.splitext(os.path.basename(path))[0]
        prefix = title + template[1]
        if not stem.startswith(prefix):
            return False
        episode, *suffixes = stem[len(prefix):].split(".")
        return bool(re.fullmatch(r"\d{2,3}", episode) and int(episode) > 0
                    and (not suffixes or (not is_video_file({"file_name": path})
                         and all(re.fullmatch(r"[\w-]+", suffix) for suffix in suffixes))))

    def _queue_conflict(self, remote_dir, stem, gid=None):
        """旧 GID 丢失时还要排除同一集在其他 GID 下已提交、已完成或已取消的情况。"""
        fields = ["status", "files", "gid"]
        for method in ("aria2.tellStopped", "aria2.tellWaiting", "aria2.tellActive"):
            for offset in range(0, 5000, 100):
                params = [fields] if method == "aria2.tellActive" else [offset, 100, fields]
                reply = self._make_rpc_request(method, params)
                if not isinstance(reply, dict) or "error" in reply or not isinstance(reply.get("result"), list):
                    return "unknown"
                rows = reply["result"]
                for row in rows:
                    if not isinstance(row, dict) or not isinstance(row.get("files"), list):
                        return "unknown"
                    if gid and (row.get("gid") == gid or not row["files"]):
                        return row.get("status") or "unknown"
                    for item in row["files"]:
                        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"]:
                            return "unknown"
                        path = posixpath.normpath(item["path"])
                        if (posixpath.dirname(path) == remote_dir
                                and _video_stem(posixpath.basename(path).removesuffix(".qas.part")) == stem):
                            return row.get("status") or "unknown"
                if method == "aria2.tellActive" or len(rows) < 100:
                    break
            else:
                return "unknown"
        return None

    def _manual_missing(self, task, latest, folder, remote_dir, pending, statuses):
        """仅允许本轮手动核准的一条旧提交在共享目录缺失时重建，不能将授权带到下次定时运行。"""
        name, fid, size = latest["name"], latest["fid"], self._entry_size(latest)
        stem = _video_stem(name)
        if not stem or not size or not fid or not video_name_matches_task(task["taskname"], name):
            return
        key = posixpath.join(remote_dir, stem)
        if (key in task.get("aria2_pending_upgrades", {})
                or any(_video_stem(r["name"]) == stem for r in task.get("aria2_tracking", {}).values())):
            return
        if key in task.get("aria2_tls_failures", {}):
            receipt = task["aria2_tls_failures"][key]
            if (isinstance(receipt, dict) and self._same_tls_video(receipt, fid, name, size)
                    and self._tls_retryable(receipt) and self._tls_ready(task, receipt, folder, remote_dir)):
                if receipt.get("failed") is True and receipt.get("resume_ready") is not True:
                    # 旧版失败时可能已清理临时文件，只复用明确保留的断点。
                    receipt.pop("checkpoint", None)
                for field in ("attempted_at", "attempt_timeout", "failed", "resume_ready", "retry_count",
                              "retry_after", "resumed"):
                    receipt.pop(field, None)
                print(f"Aria2下载: 已重新安排 HTTPS 下载恢复 {name}")
            return
        old = task.get("aria2_video_sizes", {}).get(key)
        if (not isinstance(old, dict) or old.get("confirmed") or old.get("cancelled")
                or old.get("name") != name or self._entry_size(old) != size
                or not re.fullmatch(r"[a-fA-F0-9]{16}", str(old.get("gid", "")))):
            return
        path = posixpath.join(task["savepath"], name)
        for other, entry in pending.items():
            if other == fid:
                if (self._entry_path(entry) != path or self._entry_size(entry) != size
                        or entry.get("attempt") or entry.get("stage")):
                    return
            elif _video_stem(posixpath.basename(self._entry_path(entry))) == stem:
                return
        gid = old["gid"]
        if gid not in statuses:
            statuses.update(self.statuses_by_gid([gid], ["status", "files"]))
        response = statuses.get(gid, {})
        if not self._missing_gid(response):
            if (response.get("result") or {}).get("status") == "removed":
                old["cancelled"] = True
            return
        if folder is None or not folder.is_dir() or not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
            print(f"Aria2下载: 下载未完成，无法核对共享下载目录 {name}")
            return
        if self._local_versions(folder, name):
            print(f"Aria2下载: 共享目录已有同名视频，跳过补交 {name}")
            return
        conflict = self._queue_conflict(remote_dir, stem)
        if conflict:
            if conflict == "removed":
                old["cancelled"] = True
            if conflict == "unknown":
                print(f"Aria2下载: 下载未完成，无法核对下载器队列 {name}")
            else:
                print(f"Aria2下载: 下载器已有同集记录，跳过补交 {name}")
            return
        pending[fid] = {"path": path, "size": size}
        print(f"Aria2下载: 原下载编号已失效，已核对最新一集，准备补交 {name}")
        return fid

    def run(self, task, **kwargs):
        task_config = task.get("addition", {}).get(self.plugin_name, self.default_task_config)
        allowed_file = is_media_file if task_config.get("download_subtitles") else is_video_file
        tree = kwargs.get("tree")
        rename_failed = {str(node.data["fid"]) for node in tree.all_nodes_itr()
                         if node.data.get("rename_failed") and node.data.get("fid")} if tree else set()
        rename_failed.update(str(fid) for fid in task.get("rename_pending", {}))
        shared_path = kwargs.get("shared_path") or task.get("savepath", "").strip("/") == "cartoon"
        # 先移除旧队列中的禁用文件和未成功重命名的文件。
        pending = task.get("aria2_pending", {})
        for fid, entry in list(pending.items()):
            path = self._entry_path(entry)
            if fid in rename_failed or not allowed_file({"file_name": path, "dir": False}):
                pending.pop(fid)
        if not pending:
            task.pop("aria2_pending", None)
        if not task_config.get("auto_download", self.default_task_config["auto_download"]):
            if kwargs.get("tree"):
                print("Aria2下载: 此任务未开启 auto_download；仅转存到网盘")
            return
        account = kwargs.get("account")
        if not account:
            return
        pending = task.setdefault("aria2_pending", {})
        pending_dirs = task.setdefault("aria2_pending_dirs", {})
        existing_pending = set(pending)
        new_files = set()
        try:
            if task_config.get("download_existing"):
                savepath = re.sub(r"/{2,}", "/", f"/{task['savepath']}")
                fid = account.savepath_fid.get(savepath)
                if not fid:
                    raise RuntimeError("保存目录尚未就绪")
                # 先完整扫描再入队，避免子目录失败后重复提交已扫描的文件。
                existing = {}
                self._recursive_dir(account, fid, savepath, existing,
                                    task_config.get("download_subdir", False),
                                    task_config.get("download_subtitles", False))
                if shared_path:
                    existing = {fid: entry for fid, entry in existing.items() if self._belongs_to_task(task, self._entry_path(entry))}
                self._update_pending(pending, existing)
                task_config["download_existing"] = False
                print(f"Aria2下载: 已补入 {len(existing)} 个已转存文件")
            if tree:
                # 按文件路径排序添加下载任务
                for node in sorted(tree.all_nodes_itr(), key=lambda n: n.data.get("path", "")):
                    if not node.data.get("is_dir", True):
                        if (str(node.data["fid"]) not in rename_failed
                                and allowed_file({"file_name": node.data["path"], "dir": False})):
                            if str(node.data["fid"]) not in existing_pending:
                                new_files.add(str(node.data["fid"]))
                            self._update_pending(pending, {str(node.data["fid"]): self._queue_entry(node.data["path"], node.data)})
                    elif not node.is_root() and task_config.get("download_subdir") and node.data.get("fid"):
                        pending_dirs[str(node.data["fid"])] = node.data["path"]
        except Exception as exc:
            print(f"Aria2下载: 扫描失败（{type(exc).__name__}），保留下次补交")
            return task
        for fid, path in list(pending_dirs.items()):
            try:
                files = {}
                self._recursive_dir(account, fid, path, files,
                                    download_subtitles=task_config.get("download_subtitles", False))
                if shared_path:
                    files = {file_id: entry for file_id, entry in files.items()
                             if self._belongs_to_task(task, self._entry_path(entry))}
                self._update_pending(pending, files)
                pending_dirs.pop(fid)
            except Exception as exc:
                print(f"Aria2下载: 目录扫描失败 {path}（{type(exc).__name__}），下次重试此目录")
        if not pending_dirs:
            task.pop("aria2_pending_dirs", None)
        save_path = (task_config.get("save_path") or task["savepath"]).strip("/")
        # Windows 版 aria2c 的 RPC 文件路径使用正斜线。
        root = self.dir.replace("\\", "/") if re.match(r"^[A-Za-z]:[\\/]", self.dir) else self.dir
        remote_dir = posixpath.normpath(posixpath.join(root, save_path))
        # 旧版按原始集号建索引。E4 的回执也要保护 E04 的后续提交。
        for field in ("aria2_video_sizes", "aria2_pending_upgrades"):
            records = task.get(field, {})
            for key, record in list(records.items()):
                if not isinstance(record, dict) or not record.get("name"):
                    continue
                old_stem = os.path.splitext(record["name"])[0].casefold()
                if key == posixpath.join(remote_dir, old_stem):
                    normalized = posixpath.join(remote_dir, video_stem(record["name"]))
                    if normalized not in records:
                        records[normalized] = records.pop(key)
        shared = shared_path or save_path == "cartoon"
        try:
            folder = self._local_directory(save_path)
        except (ValueError, OSError) as exc:
            print(f"Aria2下载: 共享下载目录不可用（{exc}），保留本次队列")
            return task
        manual_fid = None
        if self.is_active:
            statuses = self._download_statuses(task, remote_dir, pending)
            latest = kwargs.get("manual_latest")
            if latest and latest["fid"] not in rename_failed and not task_config.get("pause"):
                try:
                    manual_fid = self._manual_missing(task, latest, folder, remote_dir, pending, statuses)
                except (KeyError, OSError, TypeError, ValueError) as exc:
                    print(f"Aria2下载: 最新一集下载核对未完成，跳过补交（{type(exc).__name__}）")
            self._finish_downloads(task, folder, remote_dir, pending, statuses, account)
            self._finish_upgrades(task, folder, remote_dir, pending, shared, statuses, account)
        for fid in rename_failed:
            pending.pop(fid, None)
        # 已交给 HTTPS 的文件不能被旧重试队列或同轮转存再次提交。
        tls_held = set()
        failures = task.get("aria2_tls_failures", {})
        if failures:
            for fid, entry in list(pending.items()):
                name = posixpath.basename(self._entry_path(entry))
                stem = _video_stem(name)
                receipt = failures.get(posixpath.join(remote_dir, stem)) if stem else None
                if not isinstance(receipt, dict):
                    continue
                if self._same_tls_video(receipt, fid, name, self._entry_size(entry)):
                    pending.pop(fid)
                elif not self._tls_retryable(receipt):
                    tls_held.add(fid)
                    print(f"Aria2下载: 同集正在等待或执行 HTTPS 恢复，保留待提交文件 {name}")
        if not pending:
            task.pop("aria2_pending", None)
            return task
        if not self.is_active:
            print(f"Aria2下载: RPC 未连接，保留 {len(pending)} 个文件下次重试；请检查地址、密钥和网络")
            return task
        held = self._largest_pending(pending, account, held=tls_held)
        running = {_video_stem(record["name"]): record for record in task.get("aria2_tracking", {}).values()
                   if isinstance(record, dict) and isinstance(record.get("name"), str)}
        for fid, entry in sorted(list(pending.items()), key=lambda item: self._entry_path(item[1])):
            if fid in held or (isinstance(entry, dict) and entry.get("retry_after", 0) > time.time()):
                continue
            file_path = self._entry_path(entry)
            name = os.path.basename(file_path)
            stem = _video_stem(name)
            size = self._entry_size(entry)
            key = posixpath.join(remote_dir, stem) if stem else None
            attempt = entry.get("attempt", 0) if isinstance(entry, dict) else 0
            # 旧队列可能来自不识别发布标签的版本。只挡住尚未提交的裸集号，不干扰已提交的断点。
            template = task.get("replace") or ""
            subscription_template = task.get("resource_id") and re.fullmatch(
                r"\{TASKNAME\}\.S\d{2}E\{E\}\.\{EXT\}", template)
            if (stem and not attempt and not (isinstance(entry, dict) and entry.get("stage"))
                    and "{TASKNAME}" in template and ("{EXX}" in template or subscription_template)
                    and re.match(r"^\s*S\d{1,2}E\d+", name, re.I)
                    and not video_name_matches_task(task.get("taskname", ""), name)):
                print(f"Aria2下载: 重命名未完成，暂不提交无片名视频 {name}")
                continue
            stage = None
            recovered_gid = None
            report_progress("download", task=task.get("taskname", ""), source="Aria2", query=os.path.basename(file_path))
            try:
                if key:
                    if attempt and entry.get("retry_dir") not in (None, remote_dir):
                        print(f"Aria2下载: 下载目录已调整，停止旧队列的换链重试 {name}")
                        pending.pop(fid)
                        continue
                    prior_stage = entry.get("stage") if isinstance(entry, dict) else None
                    if (prior_stage or (attempt and (entry.get("retry_stage") or entry.get("partial")))) and folder is None:
                        print(f"Aria2下载: 上次暂存提交待确认，请挂载共享下载目录 {name}")
                        continue
                    upgrade = task.get("aria2_pending_upgrades", {}).get(key) or running.get(stem)
                    if upgrade:
                        if fid == upgrade["fid"] or (size and size <= (self._entry_size(upgrade) or 0)):
                            pending.pop(fid)
                        continue
                    previous = task.get("aria2_video_sizes", {}).get(key)
                    if previous is not None and not isinstance(previous, dict):
                        print(f"Aria2下载: 旧版下载记录格式不明，等待核对 {name}")
                        continue
                    receipt = previous
                    if previous:
                        response = statuses.get(previous.get("gid"), {})
                        status = "complete" if previous.get("confirmed") else (response.get("result") or {}).get("status")
                        same_name = previous.get("name", name).casefold() == name.casefold()
                        previous_size = self._entry_size(previous)
                        same_version = same_name and (not size or not previous_size or size == previous_size)
                        if (status == "removed" or previous.get("cancelled")) and same_version:
                            previous["cancelled"] = True
                            print(f"Aria2下载: 已取消旧版同名下载，移出待提交队列 {name}")
                            pending.pop(fid)
                            continue
                        if self._missing_gid(response) and same_version and fid != manual_fid:
                            print(f"Aria2下载: 旧版下载记录已失效，本轮未提交 {name}")
                            pending.pop(fid)
                            continue
                        if status in ("waiting", "active", "paused"):
                            print(f"Aria2下载: 等待上次已提交的同名下载结束后再比较 {name}")
                            continue
                        if not status and not self._missing_gid(response):
                            print(f"Aria2下载: 上次提交状态待确认 {name}")
                            continue
                        if status in ("error", "removed") or folder is not None:
                            previous = None
                    resume = bool(attempt and not entry.get("retry_stage") and entry.get("retry_dir") == remote_dir)
                    versions = self._local_versions(folder, name, retry=resume) if folder is not None else {}
                    if fid == manual_fid and versions:
                        print(f"Aria2下载: 共享目录已有同名视频，跳过补交 {name}")
                        pending.pop(fid)
                        continue
                    if versions or previous:
                        if size is None or (previous and self._entry_size(previous) is None):
                            print(f"Aria2下载: 同名视频大小未知，保留已有版本 {name}")
                            continue
                        if size <= max(max(versions.values(), default=0), self._entry_size(previous) or 0):
                            print(f"Aria2下载: 同名视频大小相同或更大，跳过 {name}")
                            pending.pop(fid)
                            continue
                    old_names = entry.get("replaced_video_names", []) if isinstance(entry, dict) else []
                    if previous:
                        old_names = [*old_names, previous["name"]]
                    if folder is None and any(old.casefold() == name.casefold() for old in old_names):
                        print(f"Aria2下载: 同扩展升级等待挂载共享下载目录，原文件已保留 {name}")
                        continue
                    if folder is not None and (versions or previous or prior_stage):
                        if not self._can_replace_local(task, name, versions, receipt, shared):
                            print(f"Aria2下载: 共享目录内无法确认同名视频归属，保留原文件 {name}")
                            continue
                        stage = prior_stage
                        if stage:
                            requested_gid = self._stage_request_gid(name, stage, entry)
                            response = self._make_rpc_request("aria2.tellStatus", [requested_gid, ["status", "files"]])
                            files = (response.get("result") or {}).get("files") or []
                            if (len(files) == 1 and isinstance(files[0], dict)
                                    and posixpath.normpath(files[0].get("path", "")) == posixpath.join(remote_dir, stage)):
                                recovered_gid = requested_gid
                            elif not self._missing_gid(response):
                                print(f"Aria2下载: 上次提交结果待确认，保留暂存任务 {name}")
                                continue
                            elif entry.get("resume_gid"):
                                if (not self._missing_gid(response, requested_gid)
                                        or not self._stage_checkpoint(folder / stage, size)):
                                    raise ValueError("无法核实原下载断点")
                                if self._stage_in_use(posixpath.join(remote_dir, stage)):
                                    print(f"Aria2下载: 暂存路径可能仍在写入，下次复核 {name}")
                                    continue
                        else:
                            stage = entry["stage"] = self._upgrade_stage(name)
                    elif folder is None and old_names:
                        print(f"Aria2下载: 将提交较大版本 {name}；远程旧文件的清理需要挂载共享下载目录")
                if attempt and not recovered_gid:
                    # 即使取链接口失败，本次尝试也计入上限。
                    if attempt < self._max_refreshes:
                        pending[fid] = {**entry, "attempt": attempt + 1, "retry_after": time.time() + 60}
                    else:
                        pending.pop(fid)
                gid, confirmed = recovered_gid, True
                partial = bool(key and folder is not None and size and not stage
                               and (entry.get("partial") if attempt else os.getenv("QAS_ARIA2_STAGE_NEW") == "1"))
                if not recovered_gid:
                    verify_identity = fid == manual_fid or (
                        isinstance(entry, dict) and (entry.get("tls_replacement_attempted") is True
                                                     or bool(entry.get("resume_gid"))))
                    item, cookie = self._download_info(account, fid, entry, name, verify_identity)
                    if item:
                        if (partial and os.getenv("QAS_HTTPS_DIRECT_HOSTS")
                                and self._queue_direct(task, folder, remote_dir, key, fid, entry, item,
                                                       new_file=fid in new_files and not attempt
                                                       and fid != manual_fid and not task_config.get("pause"))):
                            pending.pop(fid)
                            continue
                        gid, confirmed = self._submit_file(item["download_url"], cookie or account.cookie,
                                                           account.USER_AGENT, entry, name, remote_dir,
                                                           task_config, stage, partial=partial)
                if gid:
                    if fid == manual_fid:
                        # 跟踪新 GID，禁止后续手动运行借旧回执反复重建已取消的下载。
                        task["aria2_video_sizes"].pop(key)
                    if key and task.get("aria2_tls_failures"):
                        task["aria2_tls_failures"].pop(key, None)
                        if not task["aria2_tls_failures"]:
                            task.pop("aria2_tls_failures")
                    record = {"gid": gid, "name": name, "size": size, "path": file_path, "fid": fid,
                              "attempt": attempt, "submitted_at": time.time(), "dir": remote_dir}
                    if stage:
                        task.setdefault("aria2_pending_upgrades", {})[key] = {**record, "stage": stage}
                    elif key:
                        if partial:
                            record["partial"] = True
                            md5 = self._tracking_md5(task, record, item, account)
                            if md5:
                                record["md5"] = md5
                        task.setdefault("aria2_tracking", {})[fid] = record
                    pending.pop(fid, None)
                    label = "📥 Aria2已提交" if confirmed else "Aria2提交响应丢失，等待复核"
                    print(f"{label}: {file_path}（GID: {gid}）")
                elif attempt >= self._max_refreshes:
                    print(f"Aria2下载: 重新获取直链次数已达上限 {name}")
            except Exception as exc:
                print(f"Aria2下载: 提交失败 {file_path}（{type(exc).__name__}）")
        if not pending:
            task.pop("aria2_pending", None)
        else:
            print(f"Aria2下载: 仍有 {len(pending)} 个文件未提交，下次运行自动重试")
        return task

    def _download_info(self, account, fid, entry, name, verify_identity):
        # 逐文件取临时直链，避免接口返回乱序/部分失败导致文件名与内容错配。
        file_path = self._entry_path(entry)
        download_return, cookie = account.download([fid])
        items = download_return.get("data")
        if download_return.get("code") != 0 or not isinstance(items, list) or len(items) != 1:
            print(f"Aria2下载: 获取直链失败 {file_path}")
            return None, None
        file_url = items[0].get("download_url")
        if verify_identity and (str(items[0].get("fid")) != fid or items[0].get("file_name") != name
                                or self._entry_size(items[0]) != self._entry_size(entry)):
            print(f"Aria2下载: 补交未完成，网盘文件编号、名称或大小不匹配 {file_path}")
            return None, None
        if not file_url or str(items[0].get("fid", fid)) != fid:
            print(f"Aria2下载: 直链缺失或文件不匹配 {file_path}")
            return None, None
        if isinstance(entry, dict) and (entry.get("replaced_video_names") or entry.get("attempt")):
            current = items[0]
            if ((current.get("file_name") and current["file_name"] != name)
                    or (self._entry_size(entry) and current.get("size") is not None
                        and self._entry_size(current) != self._entry_size(entry))):
                print(f"Aria2下载: 网盘文件名称或大小已变更，等待核对 {file_path}")
                return None, None
        return items[0], cookie

    def _stage_in_use(self, path):
        for method, params in (("aria2.tellWaiting", [0, 1000, ["files"]]), ("aria2.tellActive", [["files"]])):
            rows = self._make_rpc_request(method, params).get("result")
            if not isinstance(rows, list) or len(rows) >= 1000:
                return True
            for row in rows:
                if not row.get("files") or any(not f.get("path") or posixpath.normpath(f["path"]) == path
                                               for f in row["files"]):
                    return True
        return False

    @classmethod
    def _stage_request_gid(cls, name, stage, entry):
        gid = cls._upgrade_gid(name, stage)
        if "resume_gid" in entry:
            if (not entry.get("retry_stage") or not entry.get("attempt") or entry.get("stage") != stage
                    or not re.fullmatch("[a-f0-9]{16}", entry["resume_gid"]) or entry["resume_gid"] == "0" * 16):
                raise ValueError("续传编号无效")
            return entry["resume_gid"]
        return gid

    def _submit_file(self, file_url, cookie, user_agent, entry, name, remote_dir, task_config, stage, *, partial):
        options = {
            "header": [f"Cookie: {cookie}", f"User-Agent: {user_agent}"],
            "out": stage or (name + ".qas.part" if partial else name),
            "dir": remote_dir, "pause": str(bool(task_config.get("pause", False))).lower(),
        }
        if _video_stem(name):
            options.update({
                "auto-file-renaming": "false", "allow-overwrite": "false", "continue": "false",
                "check-certificate": "true",
                "max-connection-per-server": "4", "split": "4", "connect-timeout": "15",
                "timeout": "30", "lowest-speed-limit": "1024", "max-tries": "3", "retry-wait": "5",
                "gid": self._stage_request_gid(name, stage, entry) if stage else uuid.uuid4().hex[:16],
            })
            # 夸克部分节点对超长 Range 响应很慢。按 Aria2 现有分片请求，保留断点布局。
            # 换链重试沿用原下载方式，兼容不支持流水线的节点。
            if _quark_https_host(file_url) and not (isinstance(entry, dict) and entry.get("attempt")):
                options["enable-http-pipelining"] = "true"
            if isinstance(entry, dict) and entry.get("tls_retry") and entry.get("attempt") == self._max_refreshes:
                # 保留下载器的 DNS 设置。部分容器关闭异步解析后无法解析下载域名。
                options.update({"split": "1", "max-connection-per-server": "1"})
        try:
            return self.add_uri([[file_url], options]), True
        except ConnectionError:
            # 连接中断时下载器可能已经受理；按本次分配的 GID 复核，避免重复提交。
            return options.get("gid"), False

    def _make_rpc_request(self, method, params=None):
        """发出 JSON-RPC 请求."""
        jsonrpc_data = {
            "jsonrpc": "2.0",
            "id": "quark-auto-save",
            "method": method,
            "params": params or [],
        }
        if self.secret and method != "system.multicall":
            jsonrpc_data["params"].insert(0, f"token:{self.secret}")
        try:
            response = requests.post(
                self.rpc_url, json=jsonrpc_data, timeout=10, verify=False
            )
            # Aria2 将部分 JSON-RPC 错误（如 GID 已回收）放在 HTTP 400 响应中。
            if response.status_code == 400:
                body = response.json()
                if isinstance(body, dict) and isinstance(body.get("error"), dict):
                    return {"error": body["error"]}
            response.raise_for_status()
            body = response.json()
            return body if isinstance(body, dict) else {}
        except Exception as e:
            print(f"Aria2下载: RPC 请求失败（{type(e).__name__}）")
        return {}

    def get_version(self):
        """检查与 Aria2 的连接."""
        response = self._make_rpc_request("aria2.getVersion")
        if response.get("result"):
            print(f"Aria2下载: v{response['result']['version']}")
            return True
        else:
            error = response.get("error") or {}
            print(f"Aria2下载: 连接失败（错误码 {self._error_code(error.get('code'))}），请检查 RPC 地址、密钥和网络")
            return False

    def add_uri(self, params=None):
        """添加 URI 下载任务."""
        response = self._make_rpc_request("aria2.addUri", params)
        if not response:
            raise ConnectionError("RPC 提交响应丢失")
        if not response.get("result"):
            error = response.get("error") or {}
            print(f"Aria2下载: RPC 未接受下载任务（错误码 {self._error_code(error.get('code'))}）；请检查 RPC 配置及下载目录权限")
        return response.get("result")
