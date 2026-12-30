import html
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from .common import extract_share_urls, iso_to_cst, normalize_share_url, share_introductions, share_location


def _published(value):
    """CloudSaver 返回 Telegram ISO 时间，也兼容秒和毫秒时间戳。"""
    try:
        if type(value) in (int, float) or (isinstance(value, str) and value.isdigit()):
            seconds = float(value)
            if seconds >= 1e12:
                seconds /= 1000
            if seconds <= 0:
                return ""
            value = datetime.fromtimestamp(seconds, timezone.utc).isoformat()
        return iso_to_cst(value)
    except (ValueError, OverflowError, OSError):
        return ""


def _post_text(value):
    if not isinstance(value, str):
        return ""
    text = re.sub(r"<br\s*/?>", "\n", value[:100000], flags=re.I)
    text = re.sub(r"</?(?:mark|b|strong|em)(?:\s+[^>]*)?>", "", text, flags=re.I)
    return html.unescape(text).strip()


def _links(item, title, content):
    # 公开源码 v0.2.5 用字符串数组，同帖可含多个网盘，不能按帖级 cloudType 丢弃。
    # 较新服务的每条链接带独立 cloudType 和提取码。
    body = title + "\n" + content
    text_urls = extract_share_urls(body)
    links = item.get("cloudLinks")
    links = links if isinstance(links, list) else []
    context = content if len(links) == 1 and not re.search(r"https?://", body, re.I) else ""
    urls = []
    for link in links:
        if isinstance(link, dict):
            url = normalize_share_url(link.get("link"), link.get("password") or link.get("code"), context)
        else:
            url = normalize_share_url(link, context=context)
        if url:
            urls.append(url)
    # 结构化链接和正文常分别返回裸链接和带码链接，只在同一目录内去掉裸链接。
    unique = dict.fromkeys(urls + text_urls)
    coded = {share_location(url) for url in unique if urlsplit(url).query}
    return [url for url in unique if urlsplit(url).query or share_location(url) not in coded]


class CloudSaver:
    """CloudSaver 搜索客户端。只读取频道搜索结果，不向服务提供网盘凭据。"""

    def __init__(self, server):
        self.server = server.rstrip("/").removesuffix("/api/search").removesuffix("/api")
        self.username = None
        self.password = None
        self.token = None
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def set_auth(self, username, password, token=""):
        self.username = username
        self.password = password
        self.token = token
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"
        else:
            self.session.headers.pop("Authorization", None)

    def _request(self, path, *, params=None, credentials=None):
        login = credentials is not None
        label = "CloudSaver登录" if login else "CloudSaver搜索"
        request = self.session.post if login else self.session.get
        kwargs = {"json": credentials} if login else {"params": params}
        try:
            with request(self.server + path, **kwargs, timeout=(5, 25), stream=True,
                         allow_redirects=False) as response:
                if not login and response.status_code in (401, 403):
                    return {"success": False, "auth_error": True, "message": "CloudSaver登录已失效"}
                if response.status_code != 200:
                    return {"success": False, "message": f"{label} HTTP {response.status_code}"}
                body = bytearray()
                limit = 256 * 1024 if login else 8 * 1024 * 1024
                for chunk in response.iter_content(65536):
                    if len(body) + len(chunk) > limit:
                        return {"success": False, "message": f"{label}超过读取限制"}
                    body.extend(chunk)
            result = json.loads(body)
        except requests.RequestException as error:
            return {"success": False, "message": f"{label}失败 ({type(error).__name__})"}
        except (ValueError, RecursionError):
            return {"success": False, "message": f"{label}响应格式错误"}
        if not isinstance(result, dict):
            return {"success": False, "message": f"{label}响应格式错误"}
        if result.get("success") is not True:
            # 旧服务可能返回 HTTP 200 并在 JSON 中报告登录失效。不回显上游消息。
            if not login and (result.get("code") in (401, 403, "401", "403")
                              or result.get("message") in ("无效的 token", "未提供 token", "未登录", "登录已过期")):
                return {"success": False, "auth_error": True, "message": "CloudSaver登录已失效"}
            return {"success": False, "message": f"{label}失败"}
        return {"success": True, "data": result.get("data")}

    def login(self):
        if not self.username or not self.password:
            return {"success": False, "message": "CloudSaver 未配置用户名或密码"}
        self.set_auth(self.username, self.password)
        result = self._request("/api/user/login", credentials={"username": self.username, "password": self.password})
        if not result["success"]:
            return result
        data = result["data"]
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8192}", token):
            return {"success": False, "message": "CloudSaver登录响应格式错误"}
        self.set_auth(self.username, self.password, token)
        return {"success": True, "token": self.token}

    def search(self, keyword, last_message_id=""):
        result = self._request("/api/search", params={"keyword": keyword, "lastMessageId": last_message_id})
        if result["success"] and not isinstance(result["data"], list):
            return {"success": False, "message": "CloudSaver搜索结果格式错误"}
        return result

    def auto_login_search(self, keyword, last_message_id=""):
        # 新客户端有账号但无令牌时不需要先触发一次 401。
        if self.token or not (self.username and self.password):
            result = self.search(keyword, last_message_id)
            if not result.get("auth_error"):
                return result
            if self.token and not (self.username and self.password):
                return result
        login_result = self.login()
        if not login_result["success"]:
            return login_result
        result = self.search(keyword, last_message_id)
        if result["success"]:
            result["new_token"] = login_result["token"]
        return result

    def clean_search_results(self, search_results):
        """只保留夸克链接，按各自资源标题和来源保留候选，避免早到的频道遮住后续匹配。"""
        candidates = {}
        for channel in search_results:
            if not isinstance(channel, dict) or not isinstance(channel.get("list"), list):
                continue
            info = channel.get("channelInfo")
            channel_id = channel.get("channelId") or channel.get("id") or (info.get("id") if isinstance(info, dict) else "")
            for item in channel["list"]:
                if not isinstance(item, dict):
                    continue
                title = re.sub(r"^(?:名称|标题)\s*[:：]\s*", "", _post_text(item.get("title")), count=1)
                content = _post_text(item.get("content"))
                urls = _links(item, title, content)
                if not urls:
                    continue
                multiple = len({share_location(url) for url in urls}) > 1
                labels = (share_introductions(content) or {}) if multiple else {}
                pubdate = _published(item.get("pubDate"))
                source = item.get("channelId") or channel_id or ""
                source = str(source) if isinstance(source, (str, int)) else ""
                tags = item.get("tags")
                for url in urls:
                    heading = labels.get(share_location(url), "") if multiple else title
                    description = "" if multiple else content
                    key = (url, heading, description, source)
                    if key in candidates and candidates[key]["datetime"] >= pubdate:
                        continue
                    candidates[key] = {
                        "shareurl": url,
                        "taskname": heading,
                        "content": description,
                        "datetime": pubdate,
                        "tags": [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else [],
                        "channel": source,
                        "source": "CloudSaver",
                    }
        return sorted(candidates.values(), key=lambda row: row["datetime"], reverse=True)
