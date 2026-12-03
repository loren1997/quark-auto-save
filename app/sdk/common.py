from datetime import datetime, timezone, timedelta
import html
import re
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit


class SearchError(Exception):
    """搜索源不可用或返回不受支持的数据，区别于正常的零结果。"""


def normalize_share_url(value, password="", context=""):
    """仅接受夸克分享链接，将独立提取码合并到下载器识别的 pwd 参数。"""
    if not isinstance(value, str):
        return ""
    match = re.search(r"https?://[^\s<>\"'，。；）)\]]+", html.unescape(value))
    if not match:
        return ""
    try:
        parts = urlsplit(match.group(0))
        if (parts.hostname or "").lower() != "pan.quark.cn" or parts.username or parts.port:
            return ""
        if not re.match(r"^/s/[a-zA-Z0-9]+(?:/|$)", parts.path):
            return ""
        query = parse_qs(parts.query)
        code = (query.get("pwd") or query.get("passcode") or [password or ""])[0]
        if not code:
            code_match = re.search(r"(?:提取码|提取碼|访问码|密[码碼])\s*[:：]?\s*([a-zA-Z0-9]{4,8})(?![a-zA-Z0-9])", value + " " + str(context))
            code = code_match.group(1) if code_match else ""
        code = str(code).strip()
        if code and not re.fullmatch(r"[a-zA-Z0-9]{4,8}", code):
            code = ""
        return urlunsplit(("https", "pan.quark.cn", parts.path, urlencode({"pwd": code}) if code else "", parts.fragment))
    except ValueError:
        return ""


_SHARE_URL = re.compile(r"https?://pan\.quark\.cn/s/([A-Za-z0-9]+)(?:/[A-Za-z0-9/_-]*)?(?:\?[A-Za-z0-9%_=&.-]+)?(?:#[A-Za-z0-9/_?=&%-]+)?")


def share_location(url):
    parts = urlsplit(normalize_share_url(url))
    return parts.path, parts.fragment.rstrip("/")


def share_introductions(text):
    """On multi-share pages scope each title to its link, before truncating the page."""
    text = html.unescape(text)
    matches = [(match, share_location(match[0])) for match in _SHARE_URL.finditer(text)]
    if len({key for _, key in matches}) < 2:
        return None
    labels, start = {}, 0
    for link, key in matches:
        block = text[start:link.start()].rsplit("\x1e", 1)[-1]
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        # A synopsis or recommendation can mention another work directly above the URL.
        for i, line in enumerate(lines):
            if re.match(r"^(?:#|(?:简介|描述|标签|剧情介绍|相关推荐|同类推荐)\s*[:：])", line):
                lines = lines[:i]
                break
        if lines and re.fullmatch(r"(?:夸克(?:网盘)?|下载(?:地址)?|(?:资源)?链接)\s*[:：]?", lines[-1]):
            lines.pop()
        # Keep the entry heading; a later body line may itself be another exact film title.
        label = next((line for line in lines if not re.fullmatch(
            r"(?:资源合集|资源清单|合集|(?:提取码|访问码)\s*[:：]\s*[A-Za-z0-9]{4})", line)), "")
        if label and key not in labels:
            labels[key] = label
        start = link.end()
    return labels


def extract_share_urls(text):
    """从公开搜索结果正文提取链接；提取码只关联其后、下一链接前的短文本。"""
    if not isinstance(text, str):
        return []
    text = html.unescape(text[:100000])
    matches = list(_SHARE_URL.finditer(text))[:50]
    urls = []
    for match in matches:
        following = text[match.end():match.end() + 120]
        following = re.split(r"https?://", following, maxsplit=1)[0]
        url = normalize_share_url(match.group(), context=following)
        if url and url not in urls:
            urls.append(url)
    return urls


def iso_to_cst(iso_time_str: str) -> str:
    """将 ISO 格式的时间字符串转换为 CST(China Standard Time) 时间并格式化为 %Y-%m-%d %H:%M:%S 格式

    Args:
        iso_time_str (str): ISO 格式时间字符串

    Returns:
        str: CST(China Standard Time) 时间字符串
    """
    try:
        dt = datetime.fromisoformat(str(iso_time_str).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    tz = timezone(timedelta(hours=8))
    dt_cst = dt.astimezone(tz)
    return dt_cst.strftime("%Y-%m-%d %H:%M:%S") if dt_cst.year >= 1970 else ""
