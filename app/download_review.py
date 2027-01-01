"""按文件汇总下载复核。仅查询已跟踪的 GID，不提交、改名或清理文件。"""
import re
import threading
import time
from datetime import datetime

from app.run_manager import redact
from media_files import file_size_bytes, is_media_file, video_name_matches_task
from plugins.aria2 import Aria2, SLOW_BYTES_PER_SECOND


# 一个历史速度快照不能证明现在仍在下载。跨过较长观测间隔时重新计时。
STALL_SECONDS = 180
MAX_GAP = 35
_samples = {}
_lock = threading.Lock()
_fields = ["status", "completedLength", "totalLength", "downloadSpeed", "connections", "errorCode", "errorMessage"]
_order = ("stalled", "active", "idle", "recovering", "verifying", "waiting", "pending",
          "paused", "unknown", "failed", "confirmed", "recovered", "cancelled")


def _bytes(value):
    return 0 if value == "0" or (type(value) is int and value == 0) else file_size_bytes(value)


def _timestamp(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    if type(value) in (float, int) and 0 < value < 10**11:
        return int(value)


def _name(value):
    if not isinstance(value, str) or re.search(r"[/\\:\x00-\x1f]", value):
        return ""
    return value if is_media_file({"file_name": value}) else ""


def _item(task, name, state, note="", transport="aria2", **values):
    return {"task": redact(task), "name": redact(name), "state": state, "note": note,
            "transport": transport, "done": None, "total": None, "speed": None,
            "connections": None, "connection_limit": None, "updated": None, "run_id": "", **values}


def _query(settings, gids):
    if not settings.get("host_port") or not settings.get("secret"):
        return {}
    # 不初始化插件的写入或版本探测流程。复用子请求鉴权和分批查询。
    client = Aria2()
    client.host_port = settings["host_port"]
    client.secret = settings["secret"]
    client.rpc_url = client._get_rpc_url(client.host_port)
    result = {}
    deadline = time.monotonic() + 6
    for start in range(0, len(gids), 32):
        if time.monotonic() >= deadline:
            break
        result.update(client.statuses_by_gid(gids[start:start + 32], _fields))
    return result


def _connection_status(row, data, record, checked_at):
    """只显示本次 RPC 的连接数。上一次后台复核的处理结果可能已过时。"""
    count = _bytes(data.get("connections"))
    if count is None:
        return
    limit = file_size_bytes(record.get("slow_limit"))
    row.update(connections=count, connection_limit=limit)
    if row["speed"] is None or row["speed"] >= SLOW_BYTES_PER_SECOND:
        return
    if row["total"] and row["done"] == row["total"]:
        return
    since = _timestamp(record.get("slow_since"))
    if limit and count < limit and since and since <= checked_at:
        state = record.get("speed_recovery")
        # 只输出固定文案，不能把配置、下载地址或原始 RPC 错误带到页面。
        action = {
            "checking": "正在观察",
            "reconnected": "已请求补充连接",
            "cooldown": "冷却中，稍后复核",
            "deferred": "暂缓补充连接",
        }.get(state) if isinstance(state, str) else None
        reason = "低速且连接数不足" if count else "暂无活动连接"
        row["note"] = "，".join(filter(None, (reason, action)))
    elif count == 0 and row["speed"] == 0:
        row["note"] = "暂无活动连接"


def _live(rows, settings, checked_at):
    if not rows:
        return ""
    try:
        replies = _query(settings, list(rows))
    except (ValueError, TypeError, OSError, AttributeError):
        replies = {}
    uncertain = False
    with _lock:
        now = time.monotonic()
        for gid, (_, last, _) in list(_samples.items()):
            if now - last > MAX_GAP:
                _samples.pop(gid)
        for gid, items in rows.items():
            reply = replies.get(gid) or {}
            data = reply.get("result") or {}
            status = data.get("status") if isinstance(data, dict) else None
            previous = _samples.pop(gid, None)
            if len(items) != 1:
                uncertain = True
                continue
            row, record = items[0]
            if status not in ("active", "paused", "waiting", "complete", "removed", "error"):
                if Aria2._missing_gid(reply):
                    row["note"] = "Aria2 记录已失效，等待复核"
                else:
                    uncertain = True
                continue
            done = _bytes(data.get("completedLength"))
            speed = _bytes(data.get("downloadSpeed")) if status == "active" else None
            row.update(done=done, total=file_size_bytes(data.get("totalLength")) or row["total"],
                       speed=speed, state=status, updated=checked_at, note="")
            if status == "complete":
                row.update(state="verifying", note="Aria2 已完成，等待文件复核")
            elif status == "removed":
                row.update(state="cancelled")
            elif status == "error":
                code = _bytes(data.get("errorCode"))
                row.update(state="failed", note=f"Aria2 错误码 {code}" if code else "Aria2 返回错误")
                if code == 1 and str(data.get("errorMessage", "")).strip().casefold() == "no uri available.":
                    row["note"] += "，下载连接全部中断，需要重新获取直链"
                elif code == 5:
                    row["note"] += "，下载速度低于下限"
            elif status == "active":
                _connection_status(row, data, record, checked_at)
                if speed != 0 or done is None or done == row["total"]:
                    continue
                since = previous[0] if previous and previous[2] == done else now
                _samples[gid] = (since, now, done)
                elapsed = int(now - since)
                if elapsed >= STALL_SECONDS:
                    row.update(state="stalled", note="。".join(filter(None, (
                        f"已连续 {elapsed // 60} 分钟零速且接收量未增加", row["note"]))))
                else:
                    row.update(state="idle", note=row["note"] or "正在观察接收量变化")
    return "部分下载状态暂时无法从 Aria2 核实，请稍后刷新。" if uncertain else ""


# 只提取固定格式的复核结论，不把原始日志或下载地址传给页面。
_LOG = re.compile(
    r"Aria2下载: (已确认下载完成|已校验并换入较大的视频|已取消，停止跟踪|"
    r"下载记录已失效，(?:保留已有文件，停止跟踪|暂存文件未发布（[^）]*），保留已有文件)|"
    r"暂存任务已取消或记录已失效，停止跟踪|"
    r"下载复核未完成（.*?），保留已有文件|下载失败（错误码 \d+[^）]*）|"
    r"下载中，已接收 \d+ 字节，当前 \d+ B/s|排队中|已暂停)\s*(.+)"
)
_PROGRESS = re.compile(r"已下载 [\d.]+% · ([\d.]+) MiB / [\d.]+ MiB · ([\d.]+) KiB/s")


def _history(runs):
    snapshots = {}
    for run in runs:
        updated = _timestamp(run.get("finished_at") or run["created_at"])
        if run["trigger"] == "https_recovery":
            name = _name(run.get("query"))
            if not name or (name, "https") in snapshots:
                continue
            snapshot = dict(run_id=run["id"], updated=updated)
            if run["status"] == "running":
                for line in reversed(run["logs"]):
                    match = _PROGRESS.fullmatch(line)
                    if match:
                        try:
                            snapshot.update(done=int(float(match[1]) * 2**20), speed=int(float(match[2]) * 1024))
                        except (ValueError, OverflowError):
                            pass
                        break
            snapshots[name, "https"] = snapshot
            continue
        for line in reversed(run["logs"]):
            match = _LOG.fullmatch(line)
            if not match:
                continue
            label, name = match[1], _name(match[2].strip())
            if not name or (name, "aria2") in snapshots:
                continue
            if label.startswith(("已确认", "已校验")):
                state, note = "confirmed", "复核日志已确认完成"
            elif label.startswith("已取消"):
                state, note = "cancelled", ""
            elif label == "下载失败（错误码 1，下载连接全部中断）":
                state, note = "failed", "下载连接全部中断，需要重新获取直链"
            elif label.startswith(("下载失败", "下载复核未完成")):
                state, note = "failed", "最近一次复核未通过，请查看日志"
            elif "已失效" in label:
                state, note = "unknown", "Aria2 记录已失效，已停止跟踪"
            else:
                state, note = "unknown", "仅有历史进度，当前已无跟踪记录"
            snapshots[name, "aria2"] = dict(run_id=run["id"], updated=updated, state=state, note=note)
    return snapshots


def _remaining_part(task, name):
    try:
        options = task.get("addition", {}).get("aria2", {})
        folder = Aria2._local_directory((options.get("save_path") or task["savepath"]).strip("/"))
        if folder:
            temp = folder / (name + ".qas.part")
            return not temp.is_symlink() and temp.is_file()
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        pass
    return False


def download_review(config, runs, https_state):
    checked_at = int(time.time())
    history = _history(runs)
    items, tracked = [], {}
    tasks = config.get("tasklist") or []
    for task in tasks:
        title = task.get("taskname", "")
        files = {}
        for field in ("aria2_video_sizes", "aria2_tls_failures", "aria2_pending",
                      "aria2_tracking", "aria2_pending_upgrades"):
            for key, record in (task.get(field) or {}).items():
                if field == "aria2_pending" and isinstance(record, str):
                    record = {"path": record}
                if not isinstance(record, dict):
                    continue
                path = record.get("path")
                name = _name(record.get("name") or (path.rsplit("/", 1)[-1] if isinstance(path, str) else ""))
                if not name:
                    continue
                size = file_size_bytes(record.get("size"))
                item = _item(title, name, "unknown", total=size)
                if field == "aria2_video_sizes":
                    if record.get("transport") in ("https", "direct"):
                        item["transport"] = record["transport"]
                    if record.get("cancelled"):
                        item.update(state="cancelled")
                    elif record.get("confirmed") is True:
                        state = "recovered" if item["transport"] == "https" else "confirmed"
                        item.update(state=state, done=size)
                    else:
                        continue  # 旧版大小缓存不能证明文件已经下载
                elif field == "aria2_tls_failures":
                    state = https_state(config, task, key, record)
                    if state == "closed" and name in files:
                        continue
                    item["transport"] = "direct" if record.get("origin") == "direct" else "https"
                    if state == "closed":
                        if not record.get("cancelled") and not record.get("confirmed"):
                            continue
                        item.update(state="cancelled" if record.get("cancelled") else "confirmed")
                    elif state == "failed":
                        item.update(state="failed", note="已停止自动重试")
                    elif state == "pending":
                        item.update(state="pending", note="等待自动处理")
                    elif state == "attempted":
                        item.update(state="verifying", note="已启动，等待结果")
                    else:
                        item.update(note="未安排自动恢复")
                    item["updated"] = _timestamp(record.get("attempted_at"))
                elif field == "aria2_pending":
                    retry = file_size_bytes(record.get("attempt"))
                    item.update(state="pending", note="等待重新获取直链" if retry else "等待提交下载")
                else:
                    item.update(note="等待确认下载状态", updated=_timestamp(record.get("submitted_at")))
                    gid = record.get("gid")
                    if isinstance(gid, str) and re.fullmatch(r"[a-fA-F0-9]{16}", gid):
                        tracked.setdefault(gid, []).append((item, record))
                snapshot = history.get((name, "aria2" if item["transport"] == "aria2" else "https"))
                if snapshot and (snapshot["updated"] or 0) >= (item["updated"] or 0) - 1:
                    item.update(run_id=snapshot["run_id"], updated=snapshot["updated"])
                    if "speed" in snapshot and item["state"] == "verifying":
                        item.update(state="recovering" if item["transport"] == "https" else "active",
                                    note="最近一次进度", speed=snapshot["speed"],
                                    done=min(snapshot["done"], size) if size else snapshot["done"])
                files[name] = item
        items.extend(files.values())
    warning = _live(tracked, (config.get("plugins") or {}).get("aria2") or {}, checked_at)
    # 失败、取消或 GID 被清除后插件会移除跟踪项，仍应能从最近的复核记录定位原因。
    known = {item["name"] for item in items}
    for (name, mode), snapshot in history.items():
        if mode != "aria2" or redact(name) in known:
            continue
        owners = [task for task in tasks if video_name_matches_task(task.get("taskname", ""), name)]
        owner = owners[0] if len(owners) == 1 else {}
        item = _item(owner.get("taskname", ""), name, **snapshot)
        if item["state"] == "unknown" and owner and _remaining_part(owner, name):
            item["note"] = "跟踪已中断，仍有 .qas.part 临时文件，尚未确认完成"
        items.append(item)
    items.sort(key=lambda i: (_order.index(i["state"]), -(i["updated"] or 0), i["name"]))
    return {"items": items, "checked_at": checked_at, "warning": warning}
