"""Bounded, authenticated-by-caller background runs and redacted log history."""

import atexit
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit
import uuid


STAGES = {"start", "signin", "task", "search", "verify", "gap", "transfer", "rename", "download", "finish"}
ACTIVE = {"queued", "running"}
RUN_GATE, RECOVERY_GATE = ".active.lock", ".recovery.lock"
# 主程序按文件大小限制传输，最长 24 小时，另预留校验及退出时间。
RECOVERY_TIMEOUT = 24 * 3600 + 300
ID_PATTERN = re.compile(r"[a-f0-9]{32}")
MAX_QUEUED, MAX_LINES, MAX_BYTES = 20, 1000, 512 * 1024
SUMMARY_FIELDS = {"id", "status", "trigger", "task", "task_name", "task_index", "stage", "source", "query", "discovery_id",
                  "created_at", "started_at", "finished_at", "error", "exit_code", "warning", "cursor"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _gate_name(trigger):
    return RECOVERY_GATE if trigger == "https_recovery" else RUN_GATE


def _queued(record):
    return (record.get("status") == "queued" and _gate_name(record.get("trigger")) == RUN_GATE
            and ("payload" in record or "manual_key" in record))


class _TaskChanged(ValueError):
    """可在运行记录中直接展示的任务选择错误。"""


def _manual_key(task):
    identity = [task.get(field) for field in ("taskname", "shareurl", "savepath", "resource_id")]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _manual_task(task):
    # 与页面手动运行一致。下载回执由主程序重新读取，可能远大于环境变量上限。
    from quark_auto_save import TRANSFER_STATE
    return {key: value for key, value in task.items() if key not in TRANSFER_STATE and key not in ("runweek", "enddate")}


def _saved_task(config, key):
    matches = [(index, task) for index, task in enumerate(config.get("tasklist", []))
               if isinstance(task, dict) and _manual_key(task) == key]
    if len(matches) > 1:
        raise _TaskChanged("配置中存在重复任务，无法唯一定位，请检查后重新运行")
    if not matches:
        return None, None
    index, task = matches[0]
    return index, _manual_task(task)


def history_retention_days(settings):
    if (not isinstance(settings, dict) or set(settings) - {"retention_days"}
            or type(settings.get("retention_days", 7)) is not int
            or not 1 <= settings.get("retention_days", 7) <= 365):
        raise ValueError("运行日志保留天数必须是 1–365 的整数")
    return settings.get("retention_days", 7)


def validate_payload(payload):
    allowed = {"tasklist", "quark_test", "cookie", "push_config", "discovery_id", "shareurl", "source_mode", "require_saved"}
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise ValueError("运行参数必须是 JSON 对象，且只包含允许的任务参数")
    if len(json.dumps(payload, ensure_ascii=False).encode()) > 256 * 1024:
        raise ValueError("运行参数过大")
    if "discovery_id" in payload:
        if (set(payload) - {"discovery_id", "shareurl"}
                or not isinstance(payload["discovery_id"], str)
                or not re.fullmatch(r"[\w:-]{1,120}", payload["discovery_id"])):
            raise ValueError("热门订阅参数不正确")
        if "shareurl" in payload and (not isinstance(payload["shareurl"], str) or len(payload["shareurl"]) > 2000):
            raise ValueError("分享链接不正确")
        return deepcopy(payload)
    if "shareurl" in payload or not isinstance(payload.get("quark_test", False), bool):
        raise ValueError("运行参数不正确")
    tasks = payload.get("tasklist", [])
    if (not isinstance(tasks, list) or len(tasks) > 200
            or any(not isinstance(task, dict) or not isinstance(task.get("taskname"), str)
                   or len(task["taskname"]) > 300 for task in tasks)):
        raise ValueError("任务列表格式不正确")
    manual_fields = {"tasklist", "source_mode", "require_saved"}
    if "require_saved" in payload and (payload["require_saved"] is not True
            or set(payload) - manual_fields or len(tasks) != 1):
        raise ValueError("已保存任务校验仅适用于手动运行单个任务")
    if "source_mode" in payload:
        if (payload["source_mode"] != "original" or set(payload) - manual_fields
                or len(tasks) != 1 or not isinstance(tasks[0].get("shareurl"), str) or not tasks[0]["shareurl"].strip()):
            raise ValueError("运行原链接需要选择一个带分享链接的任务")
    if "cookie" in payload and (not isinstance(payload["cookie"], list)
            or any(not isinstance(item, str) or len(item) > 20000 for item in payload["cookie"])):
        raise ValueError("Cookie 参数格式不正确")
    if "push_config" in payload and not isinstance(payload["push_config"], dict):
        raise ValueError("通知参数格式不正确")
    return deepcopy(payload)


def secret_values(value):
    values = set()
    def visit(item, sensitive=False):
        if isinstance(item, dict):
            for key, child in item.items():
                visit(child, sensitive or bool(re.search(r"cookie|password|secret|token|authorization|credential|(?:^|_)key$", str(key), re.I)))
        elif isinstance(item, list):
            for child in item:
                visit(child, sensitive)
        elif sensitive and isinstance(item, str) and len(item) >= 3:
            values.add(item)
            values.update(part for part in item.splitlines() if len(part) >= 3)
            for token in re.findall(r"(?:^|[;\s])[^=;\s]+\s*=\s*([^;\s]+)", item):
                if len(token) >= 3:
                    values.add(token)
    visit(value)
    return sorted(values, key=len, reverse=True)


def redact(text, secrets=()):
    text = str(text)
    for secret in secrets:
        text = text.replace(secret, "[已隐藏]")
    def safe_url(match):
        try:
            parsed = urlsplit(match.group())
            host = parsed.hostname or ""
            if "drive.quark.cn" in host or host.startswith("dl-"):
                return "[下载链接已隐藏]"
            return f"{parsed.scheme}://{host}/[链接已脱敏]"
        except ValueError:
            return "[链接已隐藏]"
    text = re.sub(r"https?://[^\s<>\"']+", safe_url, text, flags=re.I)
    text = re.sub(r"(?i)(cookie|authorization|password|secret|stoken|access_token|refresh_token|token|sign|signature|__puus|__pus)\s*[\"']?\s*[:=]\s*[^\r\n]+", r"\1=[已隐藏]", text)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)[:4000]


class RunManager:
    def __init__(self, config_path, python_path, script_path, timeout):
        self.config_path = os.path.abspath(config_path)
        self.python_path, self.script_path, self.timeout = python_path, os.path.abspath(script_path), timeout
        self.directory = Path(self.config_path).parent / "runs"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.condition = threading.Condition(threading.RLock())
        self.records, self.processes, self.owned = {}, {}, set()
        self.temporary_tasks = {}
        self.queue_thread = None
        self.closed = False
        gates = {}
        try:
            # 另一个 Web 进程可能仍在执行其中一类任务，分别判断是否中断。
            for name in (RUN_GATE, RECOVERY_GATE):
                gates[name] = self._take_gate(name)
            for path in sorted(self.directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                if not ID_PATTERN.fullmatch(path.stem) or path.is_symlink():
                    continue
                try:
                    if path.stat().st_size > MAX_BYTES * 3:
                        continue
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if (record.get("id") != path.stem or not isinstance(record.get("logs"), list)
                            or record.get("status") not in ACTIVE | {"succeeded", "failed", "interrupted", "waiting"}):
                        continue
                    name = _gate_name(record.get("trigger"))
                    if record.get("status") in ACTIVE and gates[name] is not None and not _queued(record):
                        record.update(status="interrupted", finished_at=now(), error="服务已重启，上次运行已中断")
                        self._persist(record)
                    self.records[record["id"]] = record
                except (OSError, ValueError, TypeError, AttributeError):
                    logging.warning("跳过损坏的运行日志")
            self._prune()
        finally:
            for gate in gates.values():
                self._release_gate(gate)
        atexit.register(self.close)
        with self.condition:
            self._ensure_queue_worker()

    def _take_gate(self, filename=RUN_GATE, blocking=False):
        stream = open(self.directory / filename, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                if not os.fstat(stream.fileno()).st_size:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            return stream
        except OSError:
            stream.close()
            return None

    @staticmethod
    def _release_gate(stream):
        if stream is not None:
            stream.close()

    def _persist(self, record):
        path = self.directory / (record["id"] + ".json")
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                # Windows 的短暂读句柄可能阻止替换；日志读取不应中断正在转存的任务。
                if os.name != "nt" or attempt == 4:
                    raise
                time.sleep(0.02)

    def _prune(self):
        try:
            config = json.loads(Path(self.config_path).read_text(encoding="utf-8"))
            days = history_retention_days(config.get("run_history", {}))
        except (OSError, ValueError, AttributeError):
            logging.warning("运行日志保留设置不可用，本次不删除历史")
            return
        cutoff = time.time() - days * 86400
        for record in list(self.records.values()):
            if record["status"] in ACTIVE or record["id"] in self.owned:
                continue
            try:
                ended = datetime.fromisoformat(record.get("finished_at") or record["created_at"])
                if ended.tzinfo is None:
                    ended = ended.replace(tzinfo=timezone.utc)
                if ended.timestamp() >= cutoff:
                    continue
                (self.directory / (record["id"] + ".json")).unlink(missing_ok=True)
                self.records.pop(record["id"], None)
            except (OSError, ValueError, TypeError, KeyError):
                logging.warning("无法清理一条过期运行日志")

    def prune(self):
        with self.condition:
            self._refresh_other_runs()
            self._prune()

    @staticmethod
    def _summary(record):
        return {key: deepcopy(value) for key, value in record.items() if key in SUMMARY_FIELDS}

    def _refresh_other_runs(self):
        paths = {path.stem: path for path in self.directory.glob("*.json")
                 if ID_PATTERN.fullmatch(path.stem) and not path.is_symlink()}
        for run_id in set(self.records) - set(paths) - self.owned:
            self.records.pop(run_id, None)
        for run_id, path in paths.items():
            record = self.records.get(run_id)
            if run_id in self.owned or (record and record["status"] not in ACTIVE):
                continue
            try:
                if path.stat().st_size > MAX_BYTES * 3:
                    continue
                current = json.loads(path.read_text(encoding="utf-8"))
                if (current.get("id") == run_id and isinstance(current.get("logs"), list)
                        and current.get("status") in ACTIVE | {"succeeded", "failed", "interrupted", "waiting"}):
                    self.records[run_id] = current
            except (OSError, ValueError, TypeError):
                logging.warning("无法刷新另一进程的运行记录")

    def list(self):
        with self.condition:
            self._refresh_other_runs()
            self._prune()
            return [self._summary(record) for record in sorted(self.records.values(), key=lambda item: item["created_at"], reverse=True)]

    def download_logs(self):
        """一次读取最近的下载复核与恢复日志，避免逐条刷新整个运行目录。"""
        with self.condition:
            self._refresh_other_runs()
            self._prune()
            records = (item for item in self.records.values() if item.get("trigger") in ("downloads", "https_recovery"))
            recent = sorted(records, key=lambda item: item["created_at"], reverse=True)[:150]
            fields = ("id", "trigger", "task", "query", "source", "created_at", "finished_at", "status")
            return [{**{key: item.get(key) for key in fields},
                     "logs": [line["text"] for line in item["logs"]
                              if isinstance(line, dict) and isinstance(line.get("text"), str)]}
                    for item in recent]

    def get(self, run_id, after=0):
        if not ID_PATTERN.fullmatch(run_id):
            return None
        with self.condition:
            self._refresh_other_runs()
            self._prune()
            record = self.records.get(run_id)
            if record is None:
                return None
            first = record["logs"][0]["cursor"] if record["logs"] else record["cursor"] + 1
            return {**self._summary(record), "logs": deepcopy([line for line in record["logs"] if line["cursor"] > after]),
                    "first_cursor": first, "truncated": after < first - 1}

    def start(self, payload, trigger="manual"):
        payload = validate_payload(payload)
        if trigger == "https_recovery" and payload:
            raise ValueError("HTTPS 下载恢复不接受任务参数")
        if "require_saved" in payload and trigger != "manual":
            raise ValueError("已保存任务校验仅适用于手动运行单个任务")
        if payload.get("source_mode") == "original":
            if trigger != "manual":
                raise ValueError("运行原链接仅适用于手动任务")
            trigger = "manual_original"
        with self.condition:
            if ("discovery_id" in payload or (trigger in ("manual", "manual_original")
                    and len(payload.get("tasklist", [])) == 1 and not payload.get("quark_test"))):
                self._refresh_other_runs()
                return self._enqueue(payload, trigger)
            name = _gate_name(trigger)
            # 另一进程可能正在写入队首。定时任务和下载复核不能趁它尚未落盘先取得运行锁。
            admission = self._take_gate(".queue.lock") if name == RUN_GATE else None
            if name == RUN_GATE and admission is None:
                return False, None
            try:
                self._refresh_other_runs()
                active = min((item for item in self.records.values()
                              if item["status"] in ACTIVE and _gate_name(item.get("trigger")) == name),
                             key=lambda item: (item["status"] != "running", item["created_at"]), default=None)
                if active:
                    return False, self._summary(active)
                gate = self._take_gate(name)
            finally:
                self._release_gate(admission)
            if gate is None:
                return False, None
            try:
                with open(self.config_path, encoding="utf-8") as stream:
                    config = json.load(stream)
                secrets = secret_values([config, payload])
                tasks = payload.get("tasklist") or []
                title = payload.get("discovery_id") or (tasks[0]["taskname"] if tasks else "全部任务")
                if trigger == "downloads":
                    title = "Aria2 下载复核"
                elif trigger == "https_recovery":
                    title = "HTTPS 下载恢复"
                record = {"id": uuid.uuid4().hex, "status": "queued", "trigger": trigger,
                          "task": redact(title, secrets), "stage": "start", "source": "", "query": "",
                          "discovery_id": payload.get("discovery_id", ""), "created_at": now(),
                          "started_at": None, "finished_at": None, "error": "", "exit_code": None,
                          "warning": False, "cursor": 0, "logs": []}
                self.records[record["id"]] = record
                self.owned.add(record["id"])
                self._persist(record)
                self._prune()
                threading.Thread(target=self._execute, args=(record, payload, secrets, gate), daemon=True,
                                 name="qas-run-" + record["id"][:8]).start()
                return True, self._summary(record)
            except Exception as exc:
                try:
                    if "record" in locals():
                        self.owned.discard(record["id"])
                        record.update(status="failed", finished_at=now(),
                                      error=f"无法启动后台运行（{type(exc).__name__}）")
                        try:
                            self._persist(record)
                        except OSError:
                            # 启动失败后不能留下 queued，否则后续运行会一直被占用。
                            (self.directory / (record["id"] + ".json")).unlink(missing_ok=True)
                            logging.error("无法保存后台启动失败记录")
                finally:
                    self._release_gate(gate)
                raise

    def _release_temporary(self, run_id):
        temporary = self.temporary_tasks.pop(run_id, None)
        if temporary is not None:
            self._release_gate(temporary[1])
            try:
                (self.directory / f".manual-{run_id}.lock").unlink(missing_ok=True)
            except OSError:
                logging.warning("无法清理临时任务锁")

    def _enqueue(self, payload, trigger):
        # 入队只锁短暂写入，不能等正在搜索或转存的长任务结束。
        gate = self._take_gate(".queue.lock", blocking=True)
        if gate is None:
            raise ValueError("任务队列暂忙，请稍后重试")
        record = None
        try:
            self._refresh_other_runs()
            discovery = payload.get("discovery_id")
            field, key = ("discovery_id", discovery) if discovery else ("manual_key", _manual_key(payload["tasklist"][0]))
            if not discovery:
                config = json.loads(Path(self.config_path).read_text(encoding="utf-8"))
                index, saved = _saved_task(config, key)
                # 在页面等待前一条提交时，任务可能已被其他页面删除或换源。
                if payload.get("require_saved") and index is None:
                    raise _TaskChanged("任务已被删除或名称、链接、保存目录等已变更，请刷新页面后重新运行")
            duplicate = next((item for item in self.records.values()
                              if item["status"] in ACTIVE and item.get(field) == key), None)
            if duplicate:
                return True, self._summary(duplicate)
            if sum(item["status"] in ACTIVE and _gate_name(item.get("trigger")) == RUN_GATE
                   for item in self.records.values()) >= MAX_QUEUED:
                raise ValueError("任务队列已满，请等待当前任务处理完成后再添加")
            if discovery:
                title = discovery
                metadata = {"payload": payload}
            else:
                task = _manual_task(payload["tasklist"][0])
                title = redact(task["taskname"], secret_values([config, payload]))
                metadata = {"manual_key": key, "task_name": title}
                if index is not None:
                    metadata["task_index"] = index
                if saved != task:
                    metadata["temporary"] = True
            record = {"id": uuid.uuid4().hex, "status": "queued", "trigger": trigger,
                      "task": title, "stage": "start", "source": "", "query": "",
                      "discovery_id": discovery or "", "created_at": now(),
                      "started_at": None, "finished_at": None, "error": "", "exit_code": None,
                      "warning": False, "cursor": 0, "logs": [], **metadata}
            if record.get("temporary"):
                # 新增或尚未保存的编辑只在提交进程内保留。其他 Web 进程凭锁区分排队和中断。
                owner = self._take_gate(f".manual-{record['id']}.lock")
                if owner is None:
                    raise ValueError("临时任务暂时无法排队，请稍后重试")
                self.temporary_tasks[record["id"]] = (task, owner)
            self.records[record["id"]] = record
            self._persist(record)
            self._prune()
            self._ensure_queue_worker()
            self.condition.notify_all()
            return True, self._summary(record)
        except Exception as exc:
            if record is not None:
                self._release_temporary(record["id"])
                record.update(status="failed", finished_at=now(), error=f"无法加入任务队列（{type(exc).__name__}）")
                record.pop("payload", None)
                record.pop("manual_key", None)
                try:
                    self._persist(record)
                except OSError:
                    self.records.pop(record["id"], None)
                    (self.directory / (record["id"] + ".json")).unlink(missing_ok=True)
                    logging.error("无法保存任务入队失败记录")
            raise
        finally:
            self._release_gate(gate)

    def _ensure_queue_worker(self):
        if (self.closed or (self.queue_thread and self.queue_thread.is_alive())
                or not any(_queued(item) for item in self.records.values())):
            return
        self.queue_thread = threading.Thread(target=self._drain_queue, daemon=True, name="qas-queue")
        self.queue_thread.start()

    def _queued_payload(self, record, config):
        if "manual_key" not in record:
            payload = validate_payload(record["payload"])
            if "discovery_id" not in payload:
                raise ValueError("缺少热门订阅编号")
            return payload
        if record.get("trigger") not in ("manual", "manual_original"):
            raise ValueError("手动任务类型不正确")
        # 下标仅供页面标记。配置可能已重排，不能拿旧下标直接执行。
        task = None
        if "task_index" in record:
            _, task = _saved_task(config, record["manual_key"])
            if task is None:
                raise _TaskChanged("排队期间任务已删除或名称、链接、保存目录等已变更，请刷新后重新运行")
        if record.get("temporary"):
            task = self.temporary_tasks[record["id"]][0]
        if task is None or _manual_key(task) != record["manual_key"]:
            raise _TaskChanged("无法定位排队的任务，请刷新后重新运行")
        payload = {"tasklist": [task]}
        if record["trigger"] == "manual_original":
            payload["source_mode"] = "original"
        return validate_payload(payload)

    def _drain_queue(self):
        while True:
            with self.condition:
                if self.closed:
                    return
                self._refresh_other_runs()
                queued = sorted((item for item in self.records.values() if _queued(item)),
                                key=lambda item: item["created_at"])
                if not queued:
                    self.queue_thread = None
                    return
                gate = self._take_gate()
                if gate is None:
                    self.condition.wait(timeout=1)
                    continue
                # 其他 Web 进程可能刚完成同一队列项；持有运行锁后重新读取。
                self._refresh_other_runs()
                record = self.records.get(queued[0]["id"])
                if not record or not _queued(record):
                    self._release_gate(gate)
                    continue
                failure_status = "failed"
                try:
                    if record.get("temporary") and record["id"] not in self.temporary_tasks:
                        owner = self._take_gate(f".manual-{record['id']}.lock")
                        if owner is None:
                            # 仅提交进程能运行这个临时任务，让出运行锁且不越过队首。
                            self._release_gate(gate)
                            self.condition.wait(timeout=1)
                            continue
                        self.temporary_tasks[record["id"]] = (None, owner)
                        failure_status = "interrupted"
                        raise _TaskChanged("服务已重启，未保存的临时任务已中断，请重新运行")
                    config = json.loads(Path(self.config_path).read_text(encoding="utf-8"))
                    payload = self._queued_payload(record, config)
                    secrets = secret_values([config, payload])
                    self.owned.add(record["id"])
                except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                    error = str(exc) if isinstance(exc, _TaskChanged) else f"无法读取排队任务（{type(exc).__name__}）"
                    record.update(status=failure_status, finished_at=now(), error=error)
                    record.pop("payload", None)
                    record.pop("manual_key", None)
                    try:
                        self._persist(record)
                    except OSError:
                        logging.error("无法保存排队任务失败记录")
                    finally:
                        self._release_gate(gate)
                        self.condition.notify_all()
                    continue
                finally:
                    self._release_temporary(record["id"])
            self._execute(record, payload, secrets, gate)

    def _line(self, record, line, secrets):
        with self.condition:
            if line.startswith("QAS_PROGRESS: "):
                try:
                    progress = json.loads(line[len("QAS_PROGRESS: "):])
                    if isinstance(progress, dict) and progress.get("stage") in STAGES:
                        record["stage"] = progress["stage"]
                        for key in ("task", "source", "query"):
                            if key == "task" and record["trigger"] == "https_recovery":
                                continue
                            if key in progress and isinstance(progress[key], str):
                                record[key] = redact(progress[key], secrets)[:300]
                except (ValueError, TypeError):
                    pass
            else:
                line = redact(line.rstrip("\r\n"), secrets)
                record["cursor"] += 1
                record["logs"].append({"cursor": record["cursor"], "text": line})
                while len(record["logs"]) > MAX_LINES or sum(len(item["text"].encode()) for item in record["logs"]) > MAX_BYTES:
                    record["logs"].pop(0)
                if any(word in line for word in ("仍有中间缺集", "未完成", "失败", "❌", "本轮未提交", "个文件未提交",
                                                  "暂存文件未发布", "保留已有文件，停止跟踪")):
                    record["warning"] = True
                logging.info("%s", line)
            self.condition.notify_all()

    def _execute(self, record, payload, secrets, gate):
        process, timer = None, None
        timed_out = threading.Event()
        try:
            environment = os.environ.copy()
            for key in ("TASKLIST", "QUARK_TEST", "COOKIE", "PUSH_CONFIG", "QAS_RUN_PAYLOAD",
                        "QAS_MANUAL_RUN", "QAS_CHECK_DOWNLOADS", "QAS_RECOVER_TLS"):
                environment.pop(key, None)
            environment.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", QAS_RUN_PROGRESS="1")
            # 只有 Web 后台有定时下载复核。独立 CLI 不能依赖下一轮来发布新视频。
            environment.setdefault("QAS_ARIA2_STAGE_NEW", "1")
            script = self.script_path
            if "discovery_id" in payload:
                script = str(Path(__file__).resolve().parents[1] / "scripts" / "subscribe_and_run.py")
                environment["QAS_RUN_PAYLOAD"] = json.dumps(payload, ensure_ascii=False)
            elif payload.get("quark_test"):
                environment.update(QUARK_TEST="true", COOKIE=json.dumps(payload.get("cookie", [])),
                                   PUSH_CONFIG=json.dumps(payload.get("push_config", {})))
            elif payload.get("tasklist"):
                environment["TASKLIST"] = json.dumps(payload["tasklist"], ensure_ascii=False)
            timeout = self.timeout
            if record["trigger"] == "https_recovery":
                timeout = RECOVERY_TIMEOUT
                environment.pop("QUARK_COOKIE", None)
                environment["QAS_RECOVER_TLS"] = "1"
            elif record["trigger"] == "downloads":
                environment["QAS_CHECK_DOWNLOADS"] = "1"
            elif record["trigger"] == "manual_original":
                environment["QAS_MANUAL_RUN"] = "original"
            elif record["trigger"] == "manual" and not payload.get("quark_test") and "discovery_id" not in payload:
                environment["QAS_MANUAL_RUN"] = "1"
            with self.condition:
                record.update(status="running", started_at=now())
                self._persist(record)
            process = subprocess.Popen([self.python_path, "-u", script, self.config_path], stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                       encoding="utf-8", errors="replace", bufsize=1, env=environment,
                                       creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
                                       if os.name == "nt" else 0)
            with self.condition:
                self.processes[record["id"]] = process
            def expire():
                if process.poll() is None:
                    timed_out.set()
                    process.kill()
            timer = threading.Timer(timeout, expire)
            timer.daemon = True
            timer.start()
            last_write = 0
            while True:
                line = process.stdout.readline(65536)
                if not line:
                    break
                if len(line) == 65536 and not line.endswith("\n"):
                    while line and not line.endswith("\n"):
                        line = process.stdout.readline(65536)
                    line = "[过长日志行已隐藏]"
                self._line(record, line, secrets)
                if line.startswith("QAS_PROGRESS: ") or time.monotonic() - last_write >= 1:
                    with self.condition:
                        self._persist(record)
                    last_write = time.monotonic()
            code = process.wait()
            with self.condition:
                waiting = code == 75 and "discovery_id" in payload and not timed_out.is_set()
                record.update(exit_code=code, status="waiting" if waiting else "succeeded" if code == 0 and not timed_out.is_set() else "failed")
                if timed_out.is_set():
                    record["error"] = f"运行超过 {timeout} 秒，已终止；下次运行可重试"
                elif waiting:
                    record["error"] = "本轮未找到可验证资源；已加入待查找列表，按现有定时规则自动重试"
                elif code != 0:
                    record["error"] = f"运行失败，退出码 {code}；请查看日志"
        except Exception as exc:
            with self.condition:
                record.update(status="failed", error=f"运行异常（{type(exc).__name__}）")
            self._line(record, record["error"], secrets)
        finally:
            if timer:
                timer.cancel()
            if process:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
            with self.condition:
                record["finished_at"] = now()
                record.pop("payload", None)
                record.pop("manual_key", None)
                self.processes.pop(record["id"], None)
                self.owned.discard(record["id"])
                try:
                    self._persist(record)
                except OSError:
                    logging.error("无法保存运行日志")
                self._release_gate(gate)
                self.condition.notify_all()

    def stream(self, run_id):
        cursor = 0
        while True:
            result = self.get(run_id, cursor)
            if result is None:
                return
            for line in result["logs"]:
                yield f"data: {line['text']}\n\n"
            cursor = result["cursor"]
            if result["status"] not in ACTIVE:
                yield "data: [DONE]\n\n"
                return
            with self.condition:
                self.condition.wait(timeout=0.5)

    def close(self):
        with self.condition:
            self.closed = True
            for run_id in list(self.temporary_tasks):
                record = self.records.get(run_id)
                if record and record["status"] == "queued":
                    record.update(status="interrupted", finished_at=now(), error="服务关闭，未保存的临时任务已中断")
                    record.pop("manual_key", None)
                    try:
                        self._persist(record)
                    except OSError:
                        logging.error("无法保存临时任务中断记录")
                self._release_temporary(run_id)
            self.condition.notify_all()
            for process in self.processes.values():
                if process.poll() is None:
                    process.terminate()
        if self.queue_thread and self.queue_thread.is_alive() and self.queue_thread is not threading.current_thread():
            self.queue_thread.join(timeout=5)
