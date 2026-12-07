import os
import posixpath
import re
import time
import uuid
from pathlib import Path

import requests

from media_files import file_size_bytes, is_media_file, is_video_file, media_title, video_name_matches_task, video_stem
from run_progress import report_progress


def _video_stem(name):
    return video_stem(name) if is_video_file({"file_name": name}) else None


class Aria2:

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

    def _largest_pending(self, pending, account):
        groups = {}
        for fid, entry in pending.items():
            stem = _video_stem(os.path.basename(self._entry_path(entry)))
            if stem:
                groups.setdefault(stem, []).append(fid)
        held = set()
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
    def _local_versions(folder, name):
        stem = _video_stem(name)
        if not stem or any(c in name for c in "/\\:\x00"):
            raise ValueError("视频文件名无效")
        if not folder.exists():
            return {}
        versions = {}
        for path in folder.iterdir():
            if path.name.endswith(".aria2") and _video_stem(path.name[:-6]) == stem:
                raise ValueError("已有同名视频正在下载")
            if _video_stem(path.name) == stem:
                if path.is_symlink() or not path.is_file():
                    raise ValueError("同名目标文件不可安全替换")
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
    def _missing_gid(response):
        error = response.get("error") or {}
        return error.get("code") == 1 and re.search(r"\bgid\b.*not found", str(error.get("message", "")), re.I)

    @staticmethod
    def _retry_upgrade(record, temporary, pending):
        for path in (temporary, Path(str(temporary) + ".aria2")):
            if path.is_symlink():
                raise ValueError("暂存路径含符号链接")
            if path.is_file():
                path.unlink()
        attempt = min(int(record.get("attempt", 0)) + 1, 7)
        pending[record["fid"]] = {"path": record["path"], "size": record["size"], "attempt": attempt,
                                  "retry_after": time.time() + min(3600, 30 * 2 ** (attempt - 1))}
        print(f"Aria2下载: 较大版本校验或下载失败，保留原视频并延后重试 {record['name']}")

    def _finish_upgrades(self, task, folder, remote_dir, pending, shared):
        upgrades = task.get("aria2_pending_upgrades", {})
        for key, record in list(upgrades.items()):
            try:
                if folder is None:
                    print("Aria2下载: 较大版本待确认，请挂载共享下载目录后继续")
                    continue
                name, stage, size = record["name"], record["stage"], self._entry_size(record)
                if (not size or name != os.path.basename(record["path"]) or not _video_stem(name)
                        or any(c in name for c in "/\\:\x00") or not re.fullmatch(r"\.qas-[a-f0-9]{32}\.part", stage)
                        or key != posixpath.join(remote_dir, _video_stem(name) or "")):
                    raise ValueError("暂存任务与当前下载目录不符")
                response = self._make_rpc_request("aria2.tellStatus", [record["gid"], ["status", "files", "totalLength"]])
                status = response.get("result") or {}
                temporary, target = folder / stage, folder / name
                if status.get("status") in ("error", "removed") or self._missing_gid(response):
                    self._retry_upgrade(record, temporary, pending)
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
                        self._retry_upgrade(record, temporary, pending)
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
                task.setdefault("aria2_video_sizes", {})[key] = {"size": size, "name": name, "gid": record["gid"]}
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
        for fid in rename_failed:
            pending.pop(fid, None)
        save_path = (task_config.get("save_path") or task["savepath"]).strip("/")
        remote_dir = posixpath.normpath(posixpath.join(self.dir, save_path))
        shared = shared_path or save_path == "cartoon"
        try:
            folder = self._local_directory(save_path)
        except (ValueError, OSError) as exc:
            print(f"Aria2下载: 共享下载目录不可用（{exc}），保留本次队列")
            return task
        if self.is_active:
            self._finish_upgrades(task, folder, remote_dir, pending, shared)
        if not pending:
            task.pop("aria2_pending", None)
            return task
        if not self.is_active:
            print(f"Aria2下载: RPC 未连接，保留 {len(pending)} 个文件下次重试；请检查地址、密钥和网络")
            return task
        held = self._largest_pending(pending, account)
        for fid, entry in sorted(list(pending.items()), key=lambda item: self._entry_path(item[1])):
            if fid in held or (isinstance(entry, dict) and entry.get("retry_after", 0) > time.time()):
                continue
            file_path = self._entry_path(entry)
            name = os.path.basename(file_path)
            stem = _video_stem(name)
            size = self._entry_size(entry)
            key = posixpath.join(remote_dir, stem) if stem else None
            stage = None
            recovered_gid = None
            report_progress("download", task=task.get("taskname", ""), source="Aria2", query=os.path.basename(file_path))
            try:
                if key:
                    prior_stage = entry.get("stage") if isinstance(entry, dict) else None
                    if prior_stage and folder is None:
                        print(f"Aria2下载: 上次暂存提交待确认，请挂载共享下载目录 {name}")
                        continue
                    upgrade = task.get("aria2_pending_upgrades", {}).get(key)
                    if upgrade:
                        if size is not None and size <= upgrade["size"]:
                            pending.pop(fid)
                        continue
                    previous = task.get("aria2_video_sizes", {}).get(key)
                    receipt = previous
                    versions = self._local_versions(folder, name) if folder is not None else {}
                    if size and (max(versions.values(), default=0) >= size
                                 or (folder is None and previous and previous["size"] >= size)):
                        print(f"Aria2下载: 同名视频大小相同或更大，跳过 {name}")
                        pending.pop(fid)
                        continue
                    if previous:
                        response = self._make_rpc_request("aria2.tellStatus", [previous["gid"], ["status"]])
                        status = (response.get("result") or {}).get("status")
                        if status in ("error", "removed") or (folder is not None and (status == "complete" or self._missing_gid(response))):
                            previous = None
                        elif status in ("waiting", "active", "paused"):
                            print(f"Aria2下载: 等待上次已提交的同名下载结束后再比较 {name}")
                            continue
                    if versions or previous:
                        if size is None:
                            print(f"Aria2下载: 新视频大小未知，保留已有版本 {name}")
                            continue
                        if size <= max(max(versions.values(), default=0), previous["size"] if previous else 0):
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
                            if not re.fullmatch(r"\.qas-[a-f0-9]{32}\.part", stage):
                                raise ValueError("暂存文件名无效")
                            requested_gid = stage[5:21]
                            response = self._make_rpc_request("aria2.tellStatus", [requested_gid, ["status", "files"]])
                            files = (response.get("result") or {}).get("files") or []
                            if (len(files) == 1 and isinstance(files[0], dict)
                                    and posixpath.normpath(files[0].get("path", "")) == posixpath.join(remote_dir, stage)):
                                recovered_gid = requested_gid
                            elif not self._missing_gid(response):
                                print(f"Aria2下载: 上次提交结果待确认，保留暂存任务 {name}")
                                continue
                        else:
                            stage = entry["stage"] = f".qas-{uuid.uuid4().hex}.part"
                    elif folder is None and old_names:
                        print(f"Aria2下载: 将提交较大版本 {name}；远程旧文件的清理需要挂载共享下载目录")
                gid = recovered_gid or self._submit_file(account, fid, file_path, name, remote_dir, task_config, stage)
                if gid:
                    if stage:
                        task.setdefault("aria2_pending_upgrades", {})[key] = {
                            "gid": gid, "name": name, "size": size, "stage": stage, "path": file_path, "fid": fid,
                            "attempt": entry.get("attempt", 0)}
                    elif key and size:
                        task.setdefault("aria2_video_sizes", {})[key] = {"size": size, "name": name, "gid": gid}
                    pending.pop(fid)
                    print(f"📥 Aria2已提交: {file_path}（GID: {gid}）")
            except Exception as exc:
                print(f"Aria2下载: 提交失败 {file_path}（{type(exc).__name__}）；保留下次重试")
        if not pending:
            task.pop("aria2_pending", None)
        else:
            print(f"Aria2下载: 仍有 {len(pending)} 个文件未提交，下次运行自动重试")
        return task

    def _submit_file(self, account, fid, file_path, name, remote_dir, task_config, stage):
        # 逐文件取临时直链，避免接口返回乱序/部分失败导致文件名与内容错配。
        download_return, cookie = account.download([fid])
        items = download_return.get("data")
        if download_return.get("code") != 0 or not isinstance(items, list) or len(items) != 1:
            print(f"Aria2下载: 获取直链失败 {file_path}；保留下次重试")
            return None
        file_url = items[0].get("download_url")
        if not file_url or str(items[0].get("fid", fid)) != fid:
            print(f"Aria2下载: 直链缺失或文件不匹配 {file_path}；保留下次重试")
            return None
        options = {
            "header": [f"Cookie: {cookie or account.cookie}", f"User-Agent: {account.USER_AGENT}"],
            "out": stage or name, "dir": remote_dir, "pause": str(bool(task_config.get("pause", False))).lower(),
        }
        if _video_stem(name):
            options.update({"auto-file-renaming": "false", "allow-overwrite": "false", "continue": "false"})
        if stage:
            options["gid"] = stage[5:21]
        return self.add_uri([[file_url], options])

    def _make_rpc_request(self, method, params=None):
        """发出 JSON-RPC 请求."""
        jsonrpc_data = {
            "jsonrpc": "2.0",
            "id": "quark-auto-save",
            "method": method,
            "params": params or [],
        }
        if self.secret:
            jsonrpc_data["params"].insert(0, f"token:{self.secret}")
        try:
            response = requests.post(
                self.rpc_url, json=jsonrpc_data, timeout=10, verify=False
            )
            response.raise_for_status()
            return response.json()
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
            print(f"Aria2下载: 连接失败（错误码 {error.get('code', '未知')}），请检查 RPC 地址、密钥和网络")
            return False

    def add_uri(self, params=None):
        """添加 URI 下载任务."""
        response = self._make_rpc_request("aria2.addUri", params)
        if not response.get("result"):
            error = response.get("error") or {}
            print(f"Aria2下载: RPC 未接受下载任务（错误码 {error.get('code', '未知')}）；请检查 RPC 配置及下载目录权限")
        return response.get("result")
