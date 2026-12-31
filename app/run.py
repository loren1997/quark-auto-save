# !/usr/bin/env python3
# -*- coding: utf-8 -*-
from flask import (
    json,
    Flask,
    url_for,
    session,
    jsonify,
    request,
    redirect,
    Response,
    render_template,
    send_from_directory,
    stream_with_context,
)
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sdk.discovery import configure_tv_alias_cache, get_calendar, get_premiere_year, get_search_aliases
from sdk.common import normalize_share_url
from copy import deepcopy
from datetime import datetime, timedelta
import requests
import hashlib
import logging
import base64
import sys
import os
import re
import threading
import uuid

from run_manager import RunManager, validate_payload, history_retention_days

parent_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, parent_dir)
from quark_auto_save import (Quark, Config, MagicRename, TRANSFER_STATE, resource_titles_match, apply_media_rename_defaults,
                             ambiguous_episodes, download_followups, next_tls_recovery, resource_version_conflict)
from media_files import (MEDIA_PATTERN, file_size_bytes, is_media_file, is_video_file, largest_video_versions,
                         video_name_matches_task, video_stem)
from resource_search import search_resources, pansou_server, managed_cloudsaver
from app.sdk.search_ai import api_key, web_ranking_prompt
from app.sdk.source_monitor import maintain_sources
from app.sdk.channel_registry import ChannelRegistry
from app.download_review import download_review
from app.sdk.source_health import SourceHealth
from app.sdk.telegram_web import TelegramWeb

print(
    r"""
   ____    ___   _____
  / __ \  /   | / ___/
 / / / / / /| | \__ \
/ /_/ / / ___ |___/ /
\___\_\/_/  |_/____/

-- Quark-Auto-Save --
 """
)
sys.stdout.flush()


def get_app_ver():
    """获取应用版本"""
    try:
        with open("build.json", "r") as f:
            build_info = json.loads(f.read())
            BUILD_SHA = build_info["BUILD_SHA"]
            BUILD_TAG = build_info["BUILD_TAG"]
    except Exception as e:
        BUILD_SHA = os.getenv("BUILD_SHA", "")
        BUILD_TAG = os.getenv("BUILD_TAG", "")
    if BUILD_TAG[:1] == "v":
        return BUILD_TAG
    elif BUILD_SHA:
        return f"{BUILD_TAG}({BUILD_SHA[:7]})"
    else:
        return "dev"


# 文件路径
PYTHON_PATH = sys.executable
SCRIPT_PATH = os.environ.get("SCRIPT_PATH", "./quark_auto_save.py")
CONFIG_PATH = os.environ.get("CONFIG_PATH", "./config/quark_config.json")
PLUGIN_FLAGS = os.environ.get("PLUGIN_FLAGS", "")
DEBUG = os.environ.get("DEBUG", "false").lower() == "true"
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = os.environ.get("PORT", 5005)
TASK_TIMEOUT = int(os.environ.get("TASK_TIMEOUT", 1800))

config_data = {}
task_plugins_config_default = {}


def editable_config(data):
    # 下载回执可能很大且会在后台变动。它们由服务端合并，不随页面编辑或运行请求往返。
    if "tasklist" not in data:
        return data
    tasks = [{k: v for k, v in task.items() if k not in TRANSFER_STATE} for task in data["tasklist"]]
    return {**data, "tasklist": tasks}


def _restore_version_guards(tasks, saved_tasks):
    # 版本校验记录属于既有作品。换链接时继续使用，复制、改名或切换类型时不继承。
    for task in tasks:
        task.pop("version_guard", None)
    for saved in saved_tasks:
        if not saved.get("version_guard"):
            continue
        matches = [task for task in tasks if all(task.get(k) == saved.get(k)
                   for k in ("taskname", "resource_type", "resource_id"))]
        if len(matches) > 1:
            matches = [task for task in matches if all(task.get(k) == saved.get(k)
                       for k in ("shareurl", "savepath"))]
        if matches:
            matches[0]["version_guard"] = deepcopy(saved["version_guard"])


def config_revision(data):
    data = editable_config(data)
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()

app = Flask(__name__)
app.config["APP_VERSION"] = get_app_ver()
app.secret_key = "ca943f6db6dd34823d36ab08d8d6f65d"
app.config["SESSION_COOKIE_NAME"] = "QUARK_AUTO_SAVE_SESSION"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=31)
app.json.ensure_ascii = False
app.json.sort_keys = False
app.jinja_env.variable_start_string = "[["
app.jinja_env.variable_end_string = "]]"

scheduler = BackgroundScheduler()
SOURCE_MONITOR_JOB = "source-monitor"
run_managers = {}
run_manager_lock = threading.Lock()
logging.basicConfig(
    level=logging.DEBUG if DEBUG else logging.INFO,
    format="[%(asctime)s][%(levelname)s] %(message)s",
    datefmt="%m-%d %H:%M:%S",
)
# 过滤werkzeug日志输出
if not DEBUG:
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    logging.getLogger("apscheduler").setLevel(logging.ERROR)
    sys.modules["flask.cli"].show_server_banner = lambda *x: None


def gen_md5(string):
    md5 = hashlib.md5()
    md5.update(string.encode("utf-8"))
    return md5.hexdigest()


def get_login_token():
    username = config_data["webui"]["username"]
    password = config_data["webui"]["password"]
    return gen_md5(f"token{username}{password}+-*/")[8:24]


def is_login():
    login_token = get_login_token()
    if session.get("token") == login_token or request.args.get("token") == login_token:
        return True
    else:
        return False


def source_option_enabled(config, source, option="enable"):
    return str(((config.get("source") or {}).get(source) or {}).get(option, True)).lower() == "true"


@app.route("/source_status")
def source_status():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    try:
        current = Config.read_json(CONFIG_PATH)
        health_path = Config.search_health_path(CONFIG_PATH)
        registry = ChannelRegistry(health_path).status()
        # 只返回运行状态；配置中的 Cookie、访问令牌和服务器认证信息不进入响应。
        channel_fields = ("name", "status", "reason", "last_checked", "next_check")
        source_fields = ("host", "reason", "next_check", "status")
        data = {
            "monitor_enabled": source_option_enabled(current, "monitor"),
            "auto_discover_enabled": source_option_enabled(current, "channelsearch", "auto_discover"),
            "channel_search_enabled": source_option_enabled(current, "channelsearch"),
            "registry": {key: registry.get(key) for key in ("last_discovery", "next_discovery", "discovery_reason")},
            "sources": [{key: row.get(key) for key in source_fields} for row in SourceHealth(health_path).status()],
        }
        from app.sdk.index_catalog import IndexCatalog
        ps = (current.get('source') or {}).get('pansou') or {}
        data['index_discovery_enabled'] = source_option_enabled(current, 'pansou', 'auto_discover') and source_option_enabled(current, 'pansou')
        data['indexes'] = IndexCatalog(health_path, pansou_server(ps)).status()
        data["registry"]["channels"] = [{key: row.get(key) for key in channel_fields}
                                         for row in registry.get("channels", [])]
        origins = registry.get("origins", [])
        data["registry"]["origins"] = []
        # 一个固定目录、最多三个用户文件夹及账号来源；不返回邀请地址或内部标识。
        for row in origins if isinstance(origins, list) else []:
            if not isinstance(row, dict) or row.get("kind") not in ("directory", "folder", "account"):
                continue
            data["registry"]["origins"].append({
                key: row.get(key) for key in ("kind", "last_checked", "next_check", "reason")})
            if len(data["registry"]["origins"]) == 5:
                break
        return jsonify({"success": True, "data": data})
    except (OSError, ValueError, TypeError):
        logging.warning("无法读取渠道巡检状态")
        return jsonify({"success": False, "message": "暂时无法读取渠道状态，请稍后刷新"}), 503


@app.after_request
def telegram_response_headers(response):
    if request.path.startswith("/api/telegram/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


def telegram_web_payload(action):
    origin = request.headers.get("Origin")
    if request.headers.get("Sec-Fetch-Site") == "cross-site" or (
            origin is not None and origin != request.host_url.rstrip("/")):
        return None, (jsonify(success=False, message="不允许跨站账户操作"), 403)
    if not request.is_json:
        return None, (jsonify(success=False, message="账户参数必须是 JSON 对象"), 400)
    if request.content_length and request.content_length > 8192:
        return None, (jsonify(success=False, message="账户参数过大"), 413)
    raw = request.stream.read(8193)
    if len(raw) > 8192:
        return None, (jsonify(success=False, message="账户参数过大"), 413)
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        payload = None
    valid = isinstance(payload, dict)
    if valid and action in ("start", "logout"):
        valid = not payload
    elif valid and action in ("poll", "password"):
        valid = (set(payload) == ({"id", "password"} if action == "password" else {"id"})
                 and isinstance(payload.get("id"), str)
                 and re.fullmatch(r"[a-f0-9]{32}", payload["id"]) is not None)
        if action == "password":
            valid = valid and isinstance(payload.get("password"), str) and 1 <= len(payload["password"]) <= 1024
    if not valid:
        return None, (jsonify(success=False, message="账户参数格式错误，请检查必填项、类型和长度"), 400)
    return payload, None


def telegram_web_api(action):
    global config_data
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    payload = {}
    if action != "status":
        payload, error = telegram_web_payload(action)
        if error:
            return error
    try:
        result = getattr(TelegramWeb(Config.search_health_path(CONFIG_PATH)), action)(**payload)
        state = result.get("data") or {}
        data = {key: state.get(key) for key in (
            "available", "authorized", "state", "reason", "retry_after", "archived_count")}
        data["scope"] = "archived"
        if state.get("scope") != "archived":
            raise ValueError("Invalid Telegram Web scope")
        enabled = True if action in ("start", "poll", "password") and result.get("success") is True and data["authorized"] is True else (
            False if action == "logout" and result.get("success") is True and data["authorized"] is False else None)
        previous_revision = revision = None
        with Config.locked(CONFIG_PATH):
            current = Config.read_json(CONFIG_PATH)
            if enabled is not None:
                previous_revision = config_revision(current)
                current.setdefault("source", {}).setdefault("telegram_web", {})["enable"] = enabled
                Config.write_json(CONFIG_PATH, current)
                config_data = current
                revision = config_revision(current)
            data["enabled"] = str(current.get("source", {}).get("telegram_web", {}).get("enable", False)).lower() == "true"
        response = {"success": result.get("success") is True, "data": data}
        if revision is not None:
            response.update(config_revision=revision, previous_config_revision=previous_revision)
        attempt = result.get("attempt_id")
        if action != "status" and isinstance(attempt, str) and re.fullmatch(r"[a-f0-9]{32}", attempt):
            response["attempt_id"] = attempt
        qr = result.get("qr")
        if action in ("start", "poll") and isinstance(qr, dict):
            identifier, picture = qr.get("id"), qr.get("image")
            if (isinstance(identifier, str) and re.fullmatch(r"[a-f0-9]{32}", identifier)
                    and isinstance(picture, str) and len(picture) <= 2 * 1024 * 1024
                    and (picture == "" or re.fullmatch(r"data:image/png;base64,[A-Za-z0-9+/]+={0,2}", picture))):
                response["qr"] = {"id": identifier, "image": picture}
        return jsonify(response)
    except Exception:
        logging.warning("Telegram Web 账户操作暂未完成")
        return jsonify(success=False, message="Telegram Web 账户操作暂未完成，请稍后重试"), 503


@app.route("/api/telegram/web/status")
def telegram_web_status():
    return telegram_web_api("status")


@app.route("/api/telegram/web/start", methods=["POST"])
def telegram_web_start():
    return telegram_web_api("start")


@app.route("/api/telegram/web/poll", methods=["POST"])
def telegram_web_poll():
    return telegram_web_api("poll")


@app.route("/api/telegram/web/password", methods=["POST"])
def telegram_web_password():
    return telegram_web_api("password")


@app.route("/api/telegram/web/session", methods=["DELETE"])
def telegram_web_session():
    return telegram_web_api("logout")


@app.route("/api/telegram/status")
def telegram_legacy_status():
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    return jsonify(success=False, data={
        "available": False, "authorized": False, "state": "unavailable", "enabled": False,
        "credentials_saved": False, "retry_after": 0, "reason": "旧 Telegram API 接入已停用，请使用 Telegram Web 浏览器接入"})


@app.route("/api/telegram/code", methods=["POST"])
@app.route("/api/telegram/signin", methods=["POST"])
@app.route("/api/telegram/qr", methods=["POST"])
@app.route("/api/telegram/qr/poll", methods=["POST"])
@app.route("/api/telegram/session", methods=["DELETE"])
def telegram_legacy_unavailable():
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    return jsonify(success=False, message="旧 Telegram API 接入已停用，请使用 Telegram Web；已有会话文件保留"), 410


# 设置icon
@app.route("/favicon.ico")
def favicon():
    return send_from_directory(
        os.path.join(app.root_path, "static"),
        "favicon.ico",
        mimetype="image/vnd.microsoft.icon",
    )


# 登录页面
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = config_data["webui"]["username"]
        password = config_data["webui"]["password"]
        # 验证用户名和密码
        if (username == request.form.get("username")) and (
            password == request.form.get("password")
        ):
            logging.info(f">>> 用户 {username} 登录成功")
            session.permanent = True
            session["token"] = get_login_token()
            return redirect(url_for("index"))
        else:
            logging.info(f">>> 用户 {username} 登录失败")
            return render_template("login.html", message="登录失败")

    if is_login():
        return redirect(url_for("index"))
    return render_template("login.html", error=None)


# 退出登录
@app.route("/logout")
def logout():
    session.pop("token", None)
    return redirect(url_for("login"))


# 管理页面
@app.route("/")
def index():
    if not is_login():
        return redirect(url_for("login"))
    return render_template(
        "index.html", version=app.config["APP_VERSION"], plugin_flags=PLUGIN_FLAGS
    )


# 获取配置数据
@app.route("/data")
def get_data():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    data = editable_config(Config.read_json(CONFIG_PATH))
    revision = config_revision(data)
    features = {"cloudsaver": bool(managed_cloudsaver({})), "ai_key": bool(api_key(data)),
                "ai_env": bool(os.getenv("QAS_OPENROUTER_API_KEY"))}
    (data.get("source", {}).get("search_ai") or {}).pop("api_key", None)
    del data["webui"]
    data["config_revision"] = revision
    data["api_token"] = get_login_token()
    data["task_plugins_config_default"] = task_plugins_config_default
    return jsonify({"success": True, "data": data, "search_features": features})


# 更新数据
@app.route("/update", methods=["POST"])
def update():
    global config_data
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    # 使用允许列表防止批量赋值攻击
    allowed_keys = ["cookie", "crontab", "push_config", "tasklist",
                    "magic_regex", "plugins", "source", "auto_repair", "discovery", "run_history"]
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(success=False, message="配置必须是 JSON 对象"), 400
    if "run_history" in payload:
        try:
            history_retention_days(payload["run_history"])
        except ValueError as error:
            return jsonify(success=False, message=str(error)), 400
    if "auto_repair" in payload and not isinstance(payload["auto_repair"], bool):
        return jsonify(success=False, message="自动换源必须是开关值"), 400
    if "discovery" in payload and (not isinstance(payload["discovery"], dict)
            or not valid_discovery_path(payload["discovery"].get("savepath"))
            or not isinstance(payload["discovery"].get("auto_download", False), bool)):
        return jsonify(success=False, message="热门订阅保存路径必须是以 / 开头的夸克网盘目录"), 400
    if "source" in payload and (not isinstance(payload["source"], dict)
            or any(not isinstance(value, dict) for value in payload["source"].values())):
        return jsonify(success=False, message="搜索配置格式错误"), 400
    if "telegram_web" in payload.get("source", {}):
        browser = payload["source"]["telegram_web"]
        if set(browser) - {"enable"} or not isinstance(browser.get("enable", False), bool):
            return jsonify(success=False, message="Telegram Web 配置仅支持启用开关；连接凭据单独保存"), 400
    if "search_ai" in payload.get("source", {}):
        ai = payload["source"]["search_ai"]
        if (set(ai) - {"enable", "api_key", "clear_key"} or type(ai.get("enable", False)) is not bool
                or type(ai.get("clear_key", False)) is not bool or not isinstance(ai.get("api_key", ""), str)
                or (ai.get("api_key") and not re.fullmatch(r"[!-~]{12,512}", ai["api_key"]))):
            return jsonify(success=False, message="请检查 AI 辅助排序开关及密钥格式"), 400
    if "plugins" in payload and (not isinstance(payload["plugins"], dict)
            or any(not isinstance(value, dict) for value in payload["plugins"].values())):
        return jsonify(success=False, message="插件配置格式错误"), 400
    try:
        if "crontab" in payload:
            CronTrigger.from_crontab(payload["crontab"])
    except (TypeError, ValueError):
        return jsonify(success=False, message="定时规则格式错误"), 400
    with Config.locked(CONFIG_PATH):
        current = Config.read_json(CONFIG_PATH)
        if payload.get("config_revision") and payload["config_revision"] != config_revision(current):
            return jsonify(success=False, message="配置已被任务或其他页面更新，请刷新后重新编辑，避免覆盖自动换源结果"), 409
        updated = deepcopy(current)
        if "tasklist" in payload:
            if not isinstance(payload["tasklist"], list) or not all(isinstance(t, dict) for t in payload["tasklist"]):
                return jsonify(success=False, message="任务列表格式错误"), 400
            _restore_version_guards(payload["tasklist"], current.get("tasklist", []))
            # 换季时下载编号和网盘文件只对原下载器、原账号有效。
            Config.restore_transfer_state(payload["tasklist"], current.get("tasklist", []),
                                          allow_source_change=Config.same_download_environment(current, {**current, **payload}))
            Config.remember_resources(Config.resource_history_path(CONFIG_PATH), current.get("tasklist", []))
        for key, value in payload.items():
            if key in allowed_keys:
                updated[key] = value
        if "source" in payload:
            previous = current.get("source", {})
            if "search_ai" in payload["source"]:
                ai = updated["source"]["search_ai"]
                secret = ai.pop("api_key", "") or previous.get("search_ai", {}).get("api_key")
                if not ai.pop("clear_key", False) and secret:
                    ai["api_key"] = secret
                if ai.get("enable") and not api_key(updated):
                    return jsonify(success=False, message="请填写 OpenRouter 密钥，或关闭 AI 辅助排序"), 400
            elif "search_ai" in previous:
                updated["source"]["search_ai"] = previous["search_ai"]
            if previous.get("cloudsaver", {}).get("managed_initialized") and "cloudsaver" in updated["source"]:
                updated["source"]["cloudsaver"]["managed_initialized"] = True
        # 自动加入频道已取消；旧页面和历史配置不得重新启用它。
        telegram = (updated.get("source") or {}).get("telegram")
        if isinstance(telegram, dict):
            telegram["auto_join"] = False
        if "discovery" in payload:
            auto_download = updated["discovery"].get("auto_download", False)
            if auto_download and not aria2_download_configured(updated):
                return jsonify(success=False, message="请先启用并配置 Aria2 插件的地址、密钥和下载目录"), 400
            for task in updated.get("tasklist", []) + [item["task"] for item in updated.get("pending_subscriptions", [])]:
                if not task.get("resource_id"):
                    continue
                addition = task.setdefault("addition", {})
                aria2 = addition.setdefault("aria2", {})
                was_enabled = aria2.get("auto_download", False)
                aria2["auto_download"] = auto_download
                if auto_download:
                    aria2["download_subdir"] = True
                    if not was_enabled:
                        aria2["download_existing"] = True
                else:
                    aria2.pop("download_existing", None)
        config_data = updated
        Config.write_json(CONFIG_PATH, config_data)
    # 重新加载任务
    if reload_tasks():
        logging.info(f">>> 配置更新成功")
        return jsonify({"success": True, "message": "配置更新成功", "config_revision": config_revision(config_data)})
    else:
        logging.info(f">>> 配置更新失败")
        return jsonify({"success": False, "message": "配置更新失败"})


def get_run_manager():
    key = (os.path.abspath(CONFIG_PATH), PYTHON_PATH, os.path.abspath(SCRIPT_PATH), TASK_TIMEOUT)
    with run_manager_lock:
        if key not in run_managers:
            run_managers[key] = RunManager(*key)
        return run_managers[key]


def start_requested_run():
    try:
        if request.content_length and request.content_length > 256 * 1024:
            return None, (jsonify(success=False, message="运行参数过大"), 413)
        payload = validate_payload(request.get_json(silent=True))
        if payload.get("tasklist"):
            _restore_version_guards(payload["tasklist"], Config.read_json(CONFIG_PATH).get("tasklist", []))
        if payload.get("shareurl"):
            normalized = normalize_share_url(payload["shareurl"])
            if not normalized:
                raise ValueError("请提供有效的夸克分享链接")
            payload["shareurl"] = normalized
        started, record = get_run_manager().start(payload, trigger="discovery" if "discovery_id" in payload else "manual")
        if not started:
            return None, (jsonify(success=False, data=record, message="已有任务运行中，请在运行日志查看进度"), 409)
        return record, None
    except ValueError as exc:
        return None, (jsonify(success=False, message=str(exc)), 400)
    except OSError:
        return None, (jsonify(success=False, message="无法启动后台任务，请检查配置目录权限"), 500)


def _https_state(config, task, key, receipt):
    if not isinstance(receipt, dict):
        return "inactive"
    # 单条套用实际调度条件，等待退避的续传按到期时判断，不改动原始回执。
    candidate = dict(receipt, retry_after=0) if "retry_after" in receipt else receipt
    single = {**task, "aria2_tls_failures": {key: candidate}}
    if next_tls_recovery({**config, "tasklist": [single]}):
        claimed = "attempt_timeout" in receipt and "retry_after" not in receipt
        return "attempted" if claimed else "pending"
    previous = (task.get("aria2_video_sizes") or {}).get(key)
    if (receipt.get("confirmed") or receipt.get("cancelled")
            or (isinstance(previous, dict) and (previous.get("cancelled")
                or (previous.get("confirmed") and not receipt.get("previous"))))):
        return "closed"
    if receipt.get("failed"):
        return "failed"
    # 已领取的记录可能正在处理，也可能已中断并等待续传。
    return "attempted" if "attempt_timeout" in receipt else "inactive"


def tls_recovery_counts(config):
    """直下与握手中断回执共用队列，分别统计，避免将直下误报为下载失败。"""
    empty = dict(pending=0, attempted=0, failed=0, closed=0, inactive=0)
    tls, direct = empty.copy(), empty.copy()
    for task in config.get("tasklist", []):
        for key, receipt in (task.get("aria2_tls_failures") or {}).items():
            counts = direct if isinstance(receipt, dict) and receipt.get("origin") == "direct" else tls
            counts[_https_state(config, task, key, receipt)] += 1
    summary = {"tls_failures": sum(tls.values()), **{"tls_" + k: v for k, v in tls.items()}}
    if any(direct.values()):
        summary["direct"] = direct
    return summary


DOWNLOAD_LINE = re.compile(
    r"(?:📥 )?(?:(?P<direct>HTTPS已排队)|Aria2已提交|Aria2提交响应丢失，等待复核): "
    r"(?P<path>.+)（(?(direct)编号|GID): (?P<id>[a-fA-F0-9]{16})）"
)


def run_download_results(logs):
    """仅补充本轮脱敏日志里出现过的下载结果，提交行、原始日志和游标保持不变。"""
    requested = {}
    for line in logs:
        match = DOWNLOAD_LINE.fullmatch(line["text"])
        if match:
            name = match["path"].rsplit("/", 1)[-1]
            requested[match["id"].lower()] = (name, bool(match["direct"]))
    if not requested:
        return []
    matched = {}
    try:
        config = Config.read_json(CONFIG_PATH)
        for task in config.get("tasklist", []):
            for field in ("aria2_video_sizes", "aria2_tls_failures", "aria2_tracking", "aria2_pending_upgrades"):
                for key, row in (task.get(field) or {}).items():
                    if not isinstance(row, dict) or not isinstance(row.get("gid"), str):
                        continue
                    gid = row["gid"].lower()
                    if gid not in requested:
                        continue
                    name, direct = requested[gid]
                    if name != row.get("name") or direct != (row.get("origin") == "direct" or row.get("transport") == "direct"):
                        continue
                    if gid in matched:
                        matched[gid] = None  # 多条同编号回执不能唯一确认
                        continue
                    if row.get("cancelled"):
                        state = "cancelled"
                    elif field == "aria2_video_sizes":
                        if not row.get("confirmed"):
                            continue
                        state = "recovered" if row.get("transport") == "https" else "confirmed"
                    elif field == "aria2_tls_failures":
                        state = _https_state(config, task, key, row)
                    else:
                        state = "tracking"
                    matched[gid] = dict(id=gid, name=name, direct=direct, state=state)
    except (OSError, ValueError, TypeError, AttributeError):
        # 配置短暂不可读时原始日志仍须可用。
        return []
    return [matched[gid] for gid in requested if matched.get(gid)]


def download_summary():
    """仅显示队列计数与当前容器的目录权限，不在日志接口返回路径或凭据。"""
    try:
        current = Config.read_json(CONFIG_PATH)
        if not aria2_download_configured(current):
            return None
        local = os.environ.get("QAS_ARIA2_LOCAL_DIR", "")
        access = "未配置"
        if local:
            access = ("可读写" if os.path.isdir(local) and not os.path.islink(local)
                      and os.access(local, os.R_OK | os.W_OK | os.X_OK) else "不可用")
        def count(field):
            return sum(len(t.get(field) or {}) for t in current.get("tasklist", []))
        return {"local": access, "pending": count("aria2_pending"),
                "tracking": count("aria2_tracking") + count("aria2_pending_upgrades"),
                **tls_recovery_counts(current)}
    except (OSError, ValueError, TypeError, AttributeError):
        return None


@app.route("/api/download-review")
def review_downloads():
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    try:
        config = Config.read_json(CONFIG_PATH)
        review = download_review(config, get_run_manager().download_logs(), _https_state)
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return jsonify(success=False, message="下载复核暂不可用，请稍后刷新"), 503
    return jsonify(success=True, data=review), 200, {"Cache-Control": "no-store"}


@app.route("/api/runs", methods=["GET", "POST"])
def runs():
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    if request.method == "GET":
        return jsonify(success=True, data=get_run_manager().list(), downloads=download_summary())
    record, error = start_requested_run()
    return error if error else (jsonify(success=True, data=record), 202)


@app.route("/api/runs/<run_id>")
def run_detail(run_id):
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    after = request.args.get("after", "0")
    if not re.fullmatch(r"\d{1,12}", after):
        return jsonify(success=False, message="日志游标必须是非负整数"), 400
    # 后续复核不再往已结束的原日志写入。以完整的保留窗口关联提交，再按游标仅发送新增行。
    record = get_run_manager().get(run_id)
    if record is None:
        return jsonify(success=False, message="运行记录不存在"), 404
    record["download_results"] = run_download_results(record["logs"])
    cursor = int(after)
    record["truncated"] = cursor < record["first_cursor"] - 1
    record["logs"] = [line for line in record["logs"] if line["cursor"] > cursor]
    return jsonify(success=True, data=record)


@app.route("/run_script_now", methods=["POST"])
def run_script_now():
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    record, error = start_requested_run()
    if error:
        return error
    return Response(stream_with_context(get_run_manager().stream(record["id"])),
                    content_type="text/event-stream;charset=utf-8",
                    headers={"X-Run-ID": record["id"], "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _manual_version(params):
    # 仅透传明确指定的类型与年份，搜索服务仍按原来的片名查询。
    ranking = {}
    if params.get("resource_type") in ("anime", "tv"):
        ranking["resource_type"] = params["resource_type"]
    if re.fullmatch(r"(?:18|19|20)[0-9]{2}", str(params.get("year", ""))):
        ranking["year"] = int(params["year"])
    query = params.get("q", params.get("taskname", ""))
    title = _discovery_task_name(query if isinstance(query, str) else "", ranking.get("year"))
    return {"taskname": title, "resource_type": ranking.get("resource_type")}, ranking


@app.route("/task_suggestions")
def get_task_suggestions():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    from urllib.parse import urlsplit

    query = request.args.get("q", "")
    task, ranking = _manual_version(request.args)
    config = Config.read_json(CONFIG_PATH)
    result = search_resources(
        query, config,
        refresh=request.args.get("d") == "1",
        health_path=Config.search_health_path(CONFIG_PATH),
        **ranking,
    )
    rows = result.get("data") or []
    if ranking:
        rows = [row for row in rows if not resource_version_conflict(task, row)]
    history = []
    if query.strip() and len(query) <= 200:
        for item in Config.resource_history(Config.resource_history_path(CONFIG_PATH)):
            title = item.get("taskname", "")
            link = normalize_share_url(item.get("shareurl", ""))
            if (link and resource_titles_match(task["taskname"], title, allow_missing_year=True)
                    and not (ranking and resource_version_conflict(task, item))):
                history.append({"taskname": title, "shareurl": link, "source": "历史资源（待验证）",
                                "content": "本机保存的分享线索，使用前仍需验证有效性", "datetime": ""})
    if not history:
        return jsonify({**result, "data": rows, **web_ranking_prompt(query, rows, config, **ranking)})
    unique = {}
    for item in rows + history:
        parts = urlsplit(item["shareurl"])
        key = (parts.path.rstrip("/"), parts.fragment)
        previous = unique.get(key)
        if previous is None or (not urlsplit(previous["shareurl"]).query and parts.query):
            unique[key] = item
    rows = list(unique.values())
    return jsonify({**result, "success": True, "data": rows, **web_ranking_prompt(query, rows, config, **ranking)})


@app.route("/api/discovery")
def discovery():
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    return jsonify(success=True, data=get_calendar(background=True, refresh=request.args.get("refresh") == "1"))


@app.route("/api/discovery/subscribe", methods=["POST"])
def subscribe_discovery():
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    return subscribe_discovery_payload(request.get_json(silent=True))


@app.route("/api/discovery/pending")
def pending_discovery():
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    current = Config.read_json(CONFIG_PATH)
    return jsonify(success=True, data=[Config.pending_summary(item)
                                      for item in current.get("pending_subscriptions", [])])


@app.route("/api/discovery/pending/<path:resource_id>", methods=["DELETE"])
def cancel_pending_discovery(resource_id):
    if not is_login():
        return jsonify(success=False, message="未登录"), 401
    if not re.fullmatch(r"[\w:-]{1,120}", resource_id):
        return jsonify(success=False, message="资源 ID 不正确"), 400
    with Config.locked(CONFIG_PATH):
        current = Config.read_json(CONFIG_PATH)
        before = current.get("pending_subscriptions", [])
        after = [item for item in before if item["task"]["resource_id"] != resource_id]
        if len(after) != len(before):
            current["pending_subscriptions"] = after
            Config.write_json(CONFIG_PATH, current)
    return jsonify(success=True, removed=len(after) != len(before))


_TITLE_YEAR = re.compile(r"[(（]\s*((?:18|19|20)[0-9]{2})\s*[)）]")


def _discovery_task_name(name, year):
    if re.fullmatch(r"(?:18|19|20)[0-9]{2}", str(year)) and not _TITLE_YEAR.search(name):
        return f"{name} ({year})"
    return name


def subscribe_discovery_payload(payload):
    global config_data
    if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
        return jsonify(success=False, message="缺少资源 ID"), 400
    shareurl = None
    if "shareurl" in payload:
        value = payload["shareurl"]
        shareurl = normalize_share_url(value) if isinstance(value, str) and len(value) <= 2000 else ""
        if not shareurl:
            return jsonify(success=False, message="请粘贴有效的夸克分享链接，可包含提取码"), 400
    current = Config.read_json(CONFIG_PATH)
    pending = next((item for item in current.get("pending_subscriptions", [])
                    if item["task"]["resource_id"] == payload["id"]), None)
    if pending and shareurl is None:
        return jsonify(success=False, pending=True, existing=True, data=Config.pending_summary(pending),
                       message="已保留自动查找订阅，将在现有定时规则执行时继续查找资源"), 202
    entry = next((dict(item, resource_type="anime" if kind == "donghua" else kind)
                  for day in get_calendar(resource_id=payload["id"])["days"]
                  for kind in ("donghua", "anime", "tv") for item in day.get(kind, [])
                  if item["id"] == payload["id"]), None)
    if entry is None:
        return jsonify(success=False, message="该资源不在本周列表中，请刷新后重试"), 404
    name = entry["search_title"]
    embedded_year = _TITLE_YEAR.search(name)
    year = embedded_year[1] if embedded_year else entry.get("year") or entry.get("premiere_year")
    title = _discovery_task_name(name, year)
    from run_progress import report_progress
    report_progress("task", task=title)
    existing = existing_subscription(current.get("tasklist", []), entry["id"], title, entry["resource_type"])
    if existing:
        return jsonify(success=True, existing=True, data=existing, message="已经订阅")
    settings = current.get("discovery", {})
    base = settings.get("savepath", "/cartoon") if isinstance(settings, dict) else None
    if not valid_discovery_path(base):
        return jsonify(success=False, message="热门订阅保存路径必须是以 / 开头的夸克网盘目录"), 400
    base = base.rstrip("/") or "/"
    auto_download = settings.get("auto_download", True)
    if auto_download and not aria2_download_configured(current):
        return jsonify(success=False, message="请先启用并配置 Aria2 插件的地址、密钥和下载目录"), 400
    cookies = current.get("cookie") or []
    cookie = cookies[0] if isinstance(cookies, list) and cookies else cookies
    if not isinstance(cookie, str) or not cookie.strip() or cookie.startswith("Your "):
        return jsonify(success=False, message="请先在系统配置中保存有效的夸克 Cookie"), 400
    aliases = get_search_aliases(entry)
    if entry["id"].startswith("tvmaze:") and aliases:
        name = aliases[0]
    year = year or get_premiere_year(entry)
    resolved_title = _discovery_task_name(name, year)
    if resolved_title != title:
        title = resolved_title
        report_progress("task", task=title)
        existing = existing_subscription(current.get("tasklist", []), entry["id"], title, entry["resource_type"])
        if existing:
            return jsonify(success=True, existing=True, data=existing, message="已经订阅")
    task = {"taskname": title, "resource_type": entry["resource_type"]}
    if title != name and not embedded_year and not entry.get("year") and entry["id"].startswith(("tvmaze:", "bilibili:")):
        # A series premiere identifies the library title; a later season may air in another year.
        task["discovery_premiere_year"] = str(year)
    if aliases:
        task["search_aliases"] = aliases
    task.update({
        "savepath": base, "pattern": MEDIA_PATTERN, "replace": "", "update_subdir": ".*",
        "resource_id": entry["id"], "runweek": list(range(1, 8)),
        "addition": deepcopy(task_plugins_config_default),
    })
    if pending is not None:
        # 手动补充链接时沿用创建待查找订阅时的命名规则。
        task["pattern"] = pending["task"].get("pattern", MEDIA_PATTERN)
        task["replace"] = pending["task"].get("replace", "")
    apply_media_rename_defaults(task, subscription=entry if pending is None else None)
    if pending is None and not task["replace"]:
        return jsonify(success=False, message="无法确认唯一季号，请选择单季条目或在任务列表手动指定季号"), 400
    task["addition"].setdefault("aria2", {})["save_path"] = base.strip("/")
    task["addition"]["aria2"]["auto_download"] = auto_download
    if auto_download:
        task["addition"]["aria2"]["download_subdir"] = True
    account = Quark(cookie)
    account.resource_history_path = Config.resource_history_path(CONFIG_PATH)
    account.search_health_path = Config.search_health_path(CONFIG_PATH)
    result = (account.verify_resource_link(task, shareurl) if shareurl is not None
              else account.find_valid_resource(task, current))
    if not result.get("success") or not result.get("candidate"):
        if shareurl is None and not result.get("success"):
            with Config.locked(CONFIG_PATH):
                config_data = Config.read_json(CONFIG_PATH)
                existing = existing_subscription(config_data.get("tasklist", []), entry["id"], title, entry["resource_type"])
                if existing:
                    return jsonify(success=True, existing=True, data=existing, message="已经订阅")
                records = config_data.setdefault("pending_subscriptions", [])
                pending = next((item for item in records if item["task"]["resource_id"] == entry["id"]), None)
                if pending is None:
                    timestamp = datetime.now().isoformat(timespec="seconds")
                    pending = {"id": uuid.uuid4().hex, "task": task, "created_at": timestamp,
                               "last_attempt_at": timestamp, "last_error": "尚未找到经视频文件验证的匹配资源"}
                    records.append(pending)
                    Config.write_json(CONFIG_PATH, config_data)
            return jsonify(success=False, pending=True, data=Config.pending_summary(pending),
                           code=result.get("code", "no_match"), queries=result.get("queries", []),
                           source_errors=result.get("source_errors", []),
                           search_complete=result.get("search_complete", False),
                           message=result.get("error") or "尚未找到经视频文件验证的匹配资源"), 202
        return jsonify(success=False, code=result.get("code", "no_match"),
                       queries=result.get("queries", []), source_errors=result.get("source_errors", []),
                       search_complete=result.get("search_complete", False),
                       message=result.get("error") or "未找到可验证的匹配资源，请在任务列表手动搜索"), 422
    task["shareurl"] = result["candidate"]["shareurl"]
    if result["candidate"].get("search_aliases"):
        task["search_aliases"] = result["candidate"]["search_aliases"]
    with Config.locked(CONFIG_PATH):
        config_data = Config.read_json(CONFIG_PATH)
        if pending and not any(item["id"] == pending["id"] for item in config_data.get("pending_subscriptions", [])):
            return jsonify(success=False, message="待查找订阅已取消，本次结果不会重新创建任务"), 409
        existing = existing_subscription(config_data.get("tasklist", []), entry["id"], title, entry["resource_type"])
        if existing:
            return jsonify(success=True, existing=True, data=existing, message="已经订阅")
        config_data.setdefault("tasklist", []).append(task)
        if "pending_subscriptions" in config_data:
            config_data["pending_subscriptions"] = [item for item in config_data["pending_subscriptions"]
                                                     if item["task"]["resource_id"] != entry["id"]]
        Config.write_json(CONFIG_PATH, config_data)
        Config.remember_resources(account.resource_history_path, [task])
    return jsonify(success=True, existing=False, data=task, message="订阅已保存，正在开始转存")


def aria2_download_configured(config):
    plugins = config.get("plugins") or {}
    aria2 = plugins.get("aria2") if isinstance(plugins, dict) else None
    return ("-aria2" not in PLUGIN_FLAGS.split(",") and isinstance(aria2, dict)
            and all(aria2.get(key) for key in ("host_port", "secret", "dir")))


def valid_discovery_path(path):
    return (isinstance(path, str) and path.startswith("/") and len(path) <= 500
            and not re.search(r'[\\\x00-\x1f]', path)
            and not any(part in (".", "..") for part in path.split("/")))


def existing_subscription(tasks, resource_id, title, resource_type=None):
    return Config.existing_subscription(tasks, resource_id, title, resource_type)

@app.route("/get_share_detail", methods=["POST"])
def get_share_detail():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    shareurl = request.json.get("shareurl", "")
    stoken = request.json.get("stoken", "")
    account = Quark()
    pwd_id, passcode, pdir_fid, paths = account.extract_url(shareurl)
    if not stoken:
        get_stoken = account.get_stoken(pwd_id, passcode)
        if get_stoken.get("status") == 200:
            stoken = get_stoken["data"]["stoken"]
        else:
            return jsonify(
                {"success": False, "data": {"error": get_stoken.get("message")}}
            )
    share_detail = account.get_detail(
        pwd_id, stoken, pdir_fid, _fetch_share=1, fetch_share_full_path=1
    )

    if share_detail.get("code") != 0:
        return jsonify(
            {"success": False, "data": {"error": share_detail.get("message")}}
        )

    data = share_detail["data"]
    version = request.json.get("version", request.json.get("task"))
    if isinstance(version, dict):
        task, ranking = _manual_version(version)
        # 只信任夸克返回的目录信息，分享 URL 片段中的显示名称可以被修改。
        labels = [(data.get("share") or {}).get("title", "")]
        labels.extend(node.get("file_name") for node in data.get("full_path") or [] if isinstance(node, dict))
        if ranking and any(resource_version_conflict(task, {"taskname": name}) for name in labels if name):
            return jsonify(success=False, data={"error": "分享标题或目录与任务的作品类型或年份不符"})
    data["paths"] = [
        {"fid": i["fid"], "name": i["file_name"]}
        for i in share_detail["data"].get("full_path", [])
    ] or paths
    data["stoken"] = stoken

    # 过滤 01x.mp4 类型无效视频格式
    if os.getenv("FILTER_INVALID_VIDEO", "true") == "true":
        for share_file in data["list"]:
            if (
                share_file["file_name"].lower().endswith((".mp4", ".mkv"))
                and not share_file["dir"]
                and share_file["obj_category"] != "video"
            ):
                return jsonify({"success": False, "data": {"error": "无效视频格式"}})

    # 正则处理预览
    def preview_regex(data):
        task = request.json.get("task", {})
        ambiguous = ambiguous_episodes(data["list"])
        magic_regex = request.json.get("magic_regex", {})
        mr = MagicRename(magic_regex)
        mr.set_taskname(task.get("taskname", ""))
        account = Quark(config_data["cookie"][0])
        get_fids = account.get_fids([task.get("savepath", "")])
        if get_fids:
            dir_file_list = account.ls_dir(get_fids[0]["fid"])["data"]["list"]
            dir_filename_list = [dir_file["file_name"] for dir_file in dir_file_list]
        else:
            dir_file_list = []
            dir_filename_list = []
        saved_videos = {}
        for item in dir_file_list:
            if is_video_file(item):
                saved_videos.setdefault(video_stem(item["file_name"]), []).append(item)

        pattern, replace = mr.magic_regex_conv(
            task.get("pattern", ""), task.get("replace", "")
        )
        for share_file in data["list"]:
            if not share_file["dir"] and not is_media_file(share_file):
                continue
            is_subtitle = not share_file["dir"] and not is_video_file(share_file)
            search_pattern = (
                task["update_subdir"]
                if share_file["dir"] and task.get("update_subdir")
                else pattern
            )
            matched = re.search(search_pattern, share_file["file_name"])
            if matched or is_subtitle:
                if not share_file["dir"] and mr.ambiguous_number(replace, share_file["file_name"], ambiguous):
                    share_file["preview_skipped"] = "集号无法确认，跳过以避免错误命名或覆盖"
                    continue
                # 文件名重命名，目录不重命名
                file_name_re = (
                    share_file["file_name"]
                    if share_file["dir"] or not matched
                    else mr.media_name(pattern, replace, share_file["file_name"])
                )
                if not is_video_file(share_file) and (file_name_saved := mr.is_exists(file_name_re, dir_filename_list)):
                    share_file["file_name_saved"] = file_name_saved
                else:
                    share_file["file_name_re"] = file_name_re

        # 文件列表排序
        if re.search(r"\{I+\}", replace):
            mr.set_dir_file_list(dir_file_list, replace)
            mr.sort_file_list(data["list"])

        videos = [item for item in data["list"] if item.get("file_name_re") and is_video_file(item)]
        winners = {video_stem(item["file_name_re"]): item for item in largest_video_versions(videos)}
        rootpath = re.sub(r"/{2,}", "/", "/" + task.get("savepath", ""))
        shared_path = rootpath.rstrip("/") == "/cartoon" or sum(
            other.get("savepath", "").rstrip("/") == rootpath.rstrip("/") for other in config_data.get("tasklist", [])
        ) > 1
        for item in videos:
            stem = video_stem(item["file_name_re"])
            winner = winners[stem]
            if item is not winner:
                item["preview_skipped"] = "同名视频，本批优先 " + winner["file_name"]
                del item["file_name_re"]
                continue
            size = file_size_bytes(item.get("size"))
            for saved in saved_videos.get(stem, ()):
                existing_size = file_size_bytes(saved.get("size"))
                if size is None or existing_size is None or size <= existing_size:
                    item["file_name_saved"] = saved["file_name"]
                    del item["file_name_re"]
                    break
                if shared_path and not video_name_matches_task(task.get("taskname", ""), item["file_name_re"]):
                    recorded = task.get("rename_pending", {}).get(str(saved.get("fid")), {})
                    if recorded.get("path") != rootpath or saved["file_name"] not in (recorded.get("original"), recorded.get("renamed")):
                        item["preview_skipped"] = "共享目录内同名视频的归属待确认"
                        del item["file_name_re"]
                        break

    if request.json.get("task"):
        preview_regex(data)

    return jsonify({"success": True, "data": data})


@app.route("/get_savepath_detail")
def get_savepath_detail():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        if fid := request.args.get("fid", None):
            file_list = _get_file_list(fid=fid)
        elif path := request.args.get("path", "/"):
            file_list = _get_file_list(path=path)
        return jsonify({"success": True, "data": file_list})
    except Exception as e:
        return jsonify({"success": False, "data": {"error": str(e)}})


def _get_file_list(fid: str = None, path: str = None):
    account = Quark(config_data["cookie"][0])
    paths = []
    if path and not fid:
        path = re.sub(r"/+", "/", path)
        if path == "/":
            fid = 0
        else:
            dir_names = path.split("/")
            if dir_names[0] == "":
                dir_names.pop(0)
            path_fids = []
            current_path = ""
            for dir_name in dir_names:
                current_path += "/" + dir_name
                path_fids.append(current_path)
            if get_fids := account.get_fids(path_fids):
                fid = get_fids[-1]["fid"]
                paths = [
                    {"fid": get_fid["fid"], "name": dir_name}
                    for get_fid, dir_name in zip(get_fids, dir_names)
                ]
            else:
                raise FileNotFoundError("获取fid失败")
    file_list = {
        "fid": fid,
        "list": account.ls_dir(fid)["data"]["list"],
        "paths": paths,
    }
    return file_list


def _path_to_fid(path):
    """根据路径获取文件的fid"""
    if not path:
        raise ValueError("路径不能为空")
    path = re.sub(r"/+", "/", path)
    if path == "/":
        return 0
    file_list = _get_file_list(None, os.path.dirname(path))
    for file in file_list["list"]:
        if file["file_name"] == os.path.basename(path):
            return file["fid"]
    raise FileNotFoundError(f"未找到文件: {path}")


@app.route("/delete_file", methods=["POST"])
def delete_file():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        fid = request.json.get("fid") or _path_to_fid(request.json.get("path"))
        if fid:
            account = Quark(config_data["cookie"][0])
            response = account.delete([fid])
            response["success"] = response["code"] == 0
            return jsonify(response)
        else:
            raise ValueError("缺失必要字段: fid 或 path")
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/rename_file", methods=["POST"])
def rename_file():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        fid = request.json.get("fid") or _path_to_fid(request.json.get("path"))
        file_name = request.json.get("file_name")
        if fid and file_name:
            account = Quark(config_data["cookie"][0])
            response = account.rename(fid, file_name)
            response["success"] = response["code"] == 0
            return jsonify(response)
        else:
            raise ValueError("缺失必要字段: fid, file_name")
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


# 添加任务接口
@app.route("/api/add_task", methods=["POST"])
def add_task():
    global config_data
    # 验证token
    if not is_login():
        return jsonify({"success": False, "code": 1, "message": "未登录"}), 401
    # 必选字段
    request_data = request.json
    required_fields = ["taskname", "shareurl", "savepath"]
    for field in required_fields:
        if field not in request_data or not request_data[field]:
            return (
                jsonify(
                    {"success": False, "code": 2, "message": f"缺少必要字段: {field}"}
                ),
                400,
            )
    request_data.pop("version_guard", None)
    Config.restore_transfer_state([request_data], [])
    if not request_data.get("addition"):
        request_data["addition"] = deepcopy(task_plugins_config_default)
    request_data["addition"].setdefault("aria2", {}).setdefault("auto_download", True)
    # 添加任务
    with Config.locked(CONFIG_PATH):
        config_data = Config.read_json(CONFIG_PATH)
        config_data["tasklist"].append(request_data)
        Config.write_json(CONFIG_PATH, config_data)
    logging.info(f">>> 通过API添加任务: {request_data['taskname']}")
    return jsonify(
        {"success": True, "code": 0, "message": "任务添加成功", "data": request_data}
    )


# 定时任务执行的函数
def run_python(args):
    try:
        started, record = get_run_manager().start({}, trigger="scheduled")
        if not started and record and record.get("trigger") == "downloads":
            # 下载复核从不运行转存任务，不能把本次定时转存合并掉。
            scheduler.add_job(run_python, "date", run_date=datetime.now() + timedelta(seconds=30),
                              args=[args], id="transfer-after-downloads", replace_existing=True)
            logging.info("正在复核下载，定时转存延后 30 秒")
        else:
            logging.info("定时任务已后台启动" if started else "已有任务运行，本次定时检查合并到当前运行")
        return record
    except (OSError, ValueError):
        logging.error("无法启动定时后台任务，请检查配置及日志目录")


def run_source_monitor():
    """独立后台巡检，不创建转存任务或运行历史。"""
    try:
        current = Config.read_json(CONFIG_PATH)
        if source_option_enabled(current, "monitor"):
            maintain_sources(current, Config.search_health_path(CONFIG_PATH))
    except Exception as error:
        # 网络和配置故障不能终止之后的巡检，也不将认证信息写入日志。
        logging.warning("渠道巡检暂未完成 (%s)", type(error).__name__)


def run_download_monitor():
    """空闲时只读检查 GID。只有需要处理的状态变化才占用运行锁并记入历史。"""
    from plugins.aria2 import Aria2
    try:
        current = Config.read_json(CONFIG_PATH)
        if not aria2_download_configured(current) or not current.get("cookie"):
            return
        if next_tls_recovery(current):
            get_run_manager().start({}, trigger="https_recovery")
        gids = set()
        for task, retries in download_followups(current):
            if retries:
                break
            for field in ("aria2_tracking", "aria2_pending_upgrades"):
                if field == "aria2_pending_upgrades" and not os.getenv("QAS_ARIA2_LOCAL_DIR"):
                    continue
                gids.update(record["gid"] for record in task.get(field, {}).values()
                            if isinstance(record, dict) and isinstance(record.get("gid"), str))
        else:
            if not gids:
                return
            plugin = Aria2(**current["plugins"]["aria2"])
            if not plugin.is_active:
                return
            statuses = plugin.statuses_by_gid(sorted(gids), ["status"])
            if not any((response.get("result") or {}).get("status") in ("complete", "error", "removed")
                       or plugin._missing_gid(response) for response in statuses.values()):
                return
        get_run_manager().start({}, trigger="downloads")
    except Exception as error:
        logging.warning("下载状态检查未完成 (%s)", type(error).__name__)


def prune_run_history():
    try:
        get_run_manager().prune()
    except (OSError, ValueError):
        logging.warning("运行日志自动清理未完成，下次继续重试")


# 重新加载任务
def reload_tasks():
    crontab = config_data.get("crontab")
    trigger = CronTrigger.from_crontab(crontab) if crontab else None
    if scheduler.state == 1:
        scheduler.pause()
    if trigger:
        scheduler.add_job(
            run_python,
            trigger=trigger,
            args=[[SCRIPT_PATH, CONFIG_PATH]],
            id=SCRIPT_PATH,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
            replace_existing=True,
        )
    elif scheduler.get_job(SCRIPT_PATH):
        scheduler.remove_job(SCRIPT_PATH)
    monitor_job = scheduler.get_job(SOURCE_MONITOR_JOB)
    if source_option_enabled(config_data, "monitor"):
        if not monitor_job:
            scheduler.add_job(
                run_source_monitor, "interval", minutes=5,
                id=SOURCE_MONITOR_JOB, max_instances=1, coalesce=True,
                misfire_grace_time=300, next_run_time=datetime.now() + timedelta(seconds=25),
            )
    elif monitor_job:
        scheduler.remove_job(SOURCE_MONITOR_JOB)
    if not scheduler.get_job("aria2-downloads"):
        scheduler.add_job(run_download_monitor, "cron", minute="*/2", second=10,
                          id="aria2-downloads", max_instances=1, coalesce=True)
    if not scheduler.get_job("run-history-cleanup"):
        scheduler.add_job(prune_run_history, "interval", minutes=5,
                          id="run-history-cleanup", max_instances=1, coalesce=True,
                          misfire_grace_time=300)
    # 重载转存定时不会清除巡检任务，也不会推迟已经排好的下一次巡检。
    if scheduler.state == 0 and scheduler.get_jobs():
        scheduler.start()
    elif scheduler.state == 2:
        scheduler.resume()
    logging.info(">>> 重载调度器，定时规则: %s，渠道巡检: %s", crontab or "未设置",
                 "启用" if source_option_enabled(config_data, "monitor") else "停用")
    return bool(crontab)


def init():
    global config_data, task_plugins_config_default
    logging.info(">>> 初始化配置")
    os.makedirs(os.path.dirname(os.path.abspath(CONFIG_PATH)), exist_ok=True)
    configure_tv_alias_cache(CONFIG_PATH)
    with Config.locked(CONFIG_PATH):
        # 检查配置文件是否存在
        new_config = not os.path.exists(CONFIG_PATH)
        if new_config:
            with open("quark_config.json", "rb") as src, open(CONFIG_PATH, "wb") as dest:
                dest.write(src.read())

        # 读取配置
        config_data = Config.read_json(CONFIG_PATH)
        Config.breaking_change_update(config_data)
        Config.remember_resources(Config.resource_history_path(CONFIG_PATH), config_data.get("tasklist", []))
        if not config_data.get("magic_regex"):
            config_data["magic_regex"] = MagicRename().magic_regex

        # 默认管理账号
        config_data["webui"] = {
            "username": os.environ.get("WEBUI_USERNAME")
            or config_data.get("webui", {}).get("username", "admin"),
            "password": os.environ.get("WEBUI_PASSWORD")
            or config_data.get("webui", {}).get("password", "admin123"),
        }

        # 默认定时规则
        if not config_data.get("crontab"):
            config_data["crontab"] = "0 8,18,20 * * *"
        config_data.setdefault("auto_repair", True)
        config_data.setdefault("run_history", {"retention_days": 7})
        config_data.setdefault("discovery", {"savepath": "/cartoon"})
        source = config_data.setdefault("source", {})
        source.setdefault("pansou", {"enable": True, "server": pansou_server({})})
        cs = source.setdefault("cloudsaver", {"enable": False, "server": "", "username": "", "password": ""})
        if not cs.get("managed_initialized") and managed_cloudsaver(cs):
            cs.update(enable=True, managed_initialized=True)
        source.setdefault("search_ai", {"enable": False})
        source.setdefault("websearch", {"enable": True})
        source.setdefault("monitor", {"enable": True})
        source['pansou'].setdefault('auto_discover', True)
        source.setdefault("telegram", {}).setdefault("enable", False)
        source["telegram"]["auto_join"] = False
        source.setdefault("telegram_web", {}).setdefault("enable", False)
        source.setdefault("channelsearch", {"enable": True, "auto_discover": False,
                                            "telegram_channels": [],
                                            "qq_channels": ["pd26778899"]})
        source["channelsearch"].setdefault("telegram_folders", [])
        if new_config and os.getenv("PANSOU_SERVER"):
            source["pansou"]["server"] = os.environ["PANSOU_SERVER"]

        # 初始化插件配置
        _, plugins_config_default, task_plugins_config_default = Config.load_plugins()
        for name, config in plugins_config_default.items():
            for key, value in config.items():
                config[key] = (
                    config_data.setdefault("plugins", {})
                    .setdefault(name, {})
                    .get(key, value)
                )
        config_data["plugins"] = plugins_config_default

        # 更新配置
        Config.write_json(CONFIG_PATH, config_data)


if __name__ == "__main__":
    init()
    get_run_manager()
    reload_tasks()
    logging.info(">>> 启动Web服务")
    logging.info(f"运行在: http://{HOST}:{PORT}")
    app.run(
        debug=DEBUG,
        host=HOST,
        port=PORT,
    )
