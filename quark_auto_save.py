# !/usr/bin/env python3
# -*- coding: utf-8 -*-
# Modify: 2026-02-04
# Repo: https://github.com/Cp0204/quark_auto_save
# ConfigFile: quark_config.json
"""
new Env('夸克自动追更');
0 8,18,20 * * * quark_auto_save.py
"""
import os
import posixpath
import re
import sys
import json
import hashlib
import time
import random
import platform
import requests
import importlib
import traceback
import urllib.parse
import html
import unicodedata
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from itertools import chain, islice
from natsort import natsorted
from opencc import OpenCC
from media_files import (MEDIA_PATTERN, VIDEO_EXTENSIONS, file_size_bytes, is_media_file, is_video_file,
                         largest_video_versions, media_title, video_name_matches_task, video_stem)
from run_progress import report_progress

# 兼容青龙
try:
    from treelib import Tree
except:
    print("正在尝试自动安装依赖...")
    os.system("pip3 install treelib &> /dev/null")
    from treelib import Tree


CONFIG_DATA = {}
NOTIFYS = []
GH_PROXY = os.environ.get("GH_PROXY", "https://ghproxy.net/")


def task_is_due(task):
    """Manual runs may omit runweek; scheduled tasks retain their stored limits."""
    today = datetime.now().date()
    return (
        not task.get("enddate")
        or today <= datetime.strptime(task["enddate"], "%Y-%m-%d").date()
    ) and ("runweek" not in task or today.isoweekday() in (task.get("runweek") or []))


# 发送通知消息
def send_ql_notify(title, body):
    try:
        # 导入通知模块
        import notify

        # 如未配置 push_config 则使用青龙环境通知设置
        if CONFIG_DATA.get("push_config"):
            notify.push_config.update(CONFIG_DATA["push_config"])
            notify.push_config["CONSOLE"] = notify.push_config.get("CONSOLE", True)
        notify.send(title, body)
    except Exception as e:
        if e:
            print("发送通知消息失败！")


# 添加消息
def add_notify(text):
    global NOTIFYS
    NOTIFYS.append(text)
    print("📢", text)
    return text


def is_expired_share(response):
    """Only an explicit cancelled/expired share permits changing a subscription."""
    if response.get("status") in (401, 403, 429) or str(response.get("status", "")).startswith("5"):
        return False
    message = str(response.get("message", "")).lower()
    if re.search(r"提取码|访问码|密码|验证码|登录|登陆|权限|网络|超时|繁忙|频繁|风控|认证|password|passcode|login|timeout|permission", message):
        return False
    return bool(re.search(
        r"(?:分享|链接).{0,12}(?:已取消|已被取消|取消了|已过期|已失效|不存在|已被删除)"
        r"|(?:取消|删除)了.{0,6}分享|(?:share|link).{0,20}(?:expired|cancelled|canceled|not found)",
        message,
    ))


def share_listing_complete(response):
    data = response.get("data") or {}
    files = data.get("list")
    if response.get("code") != 0 or not isinstance(files, list) or data.get("truncated"):
        return False
    # 接口的总数可能包含已隐藏文件；实际读到成功空页也代表可见列表结束。
    if data.get("listing_complete") is True:
        return True
    total = (response.get("metadata") or {}).get("_total", len(files))
    return type(total) is int and 0 <= total <= len(files)


def share_validation_error(response):
    """Report API failure categories without echoing tokens, URLs or server text."""
    if not isinstance(response, dict):
        return "夸克返回格式异常"
    message = str(response.get("message", "")).lower()
    status = response.get("status")
    if message == "invalid response":
        reason = "夸克返回格式异常"
    elif is_expired_share(response):
        reason = "分享已明确取消、过期或不存在"
    elif re.search(r"提取码|访问码|密[码碼]|passcode|password", message):
        reason = "提取码缺失或不正确"
    elif status == 401 or re.search(r"登录|登陆|认证|login|auth", message):
        reason = "夸克登录或认证失败"
    elif status == 429 or re.search(r"频繁|繁忙|风控|验证码|captcha|too many", message):
        reason = "夸克限流或访问验证"
    elif status == 403:
        reason = "夸克拒绝访问"
    elif re.search(r"request error|timeout|网络|超时", message):
        reason = "夸克网络请求失败"
    elif str(status).startswith("5"):
        reason = "夸克服务暂不可用"
    else:
        reason = "夸克未返回可用的验证结果"
    codes = [f"{label}={response[field]}" for field, label in
             (("http_status", "HTTP"), ("status", "状态"), ("code", "错误码"))
             if re.fullmatch(r"-?\d{1,8}", str(response.get(field, "")))]
    return reason + ("（" + "，".join(codes) + "）" if codes else "")


def _resource_rename_seasons(task):
    return {int(n) for n in re.findall(r"(?i)(?<![a-z])s(\d{1,2})e(?=\{)", task.get("replace") or "")}


def _resource_match_title(task):
    """A catalogued series premiere year is display metadata, not the release year of every season."""
    title = task.get("taskname", "").strip()
    year = str(task.get("discovery_premiere_year", ""))
    if (re.fullmatch(r"(?:18|19|20)[0-9]{2}", year)
            and re.fullmatch(r"(?:tvmaze:[0-9]+:s(?:[0-9]+|unknown)|bilibili:[0-9]+)", str(task.get("resource_id", "")))):
        return title.removesuffix(f" ({year})")
    return title


def _resource_headings(candidate):
    """只取当前链接的标题和明确的名称字段，不借用合集其他链接、简介和推荐。"""
    from app.sdk.common import share_introductions, share_location

    title = str(candidate.get("taskname") or "")[:500].strip().splitlines()[:1]
    body = str(candidate.get("content") or "")
    if len(body) > 100_000:
        return "", ""
    labels = share_introductions(body)
    if labels is not None:
        return labels.get(share_location(candidate.get("shareurl")), ""), ""
    first = next((line.strip() for line in body.splitlines() if line.strip()), "")
    if not re.match(r"^(?:资源名称|资源名|作品名称|片名|名称|标题)\s*[:：]", first):
        first = ""
    elif candidate.get("source") == "CloudSaver":
        first = re.split(r"(?:描述|简介|剧情介绍|资源大小|链接|标签)\s*[:：]", first, maxsplit=1)[0].strip()
    return title[0] if title else "", first


# “目标动画”一类作品名中的词不提供版本证明，独立标签和明确的版本后缀才算。
_ANIME_LABEL = r"动漫版|动画(?:版|片)|国漫(?:版)?|番剧|日漫|(?<!\w)(?:动漫|动画)(?!\w)|(?<![a-z])anime(?![a-z])"
_TV_LABEL = r"电视剧(?:版)?|电视版|真人(?:版|剧)|(?<!\w)真人(?!\w)|剧版|国产剧|陆剧|(?<![a-z])live[ ._-]*action(?![a-z])"
# 只在帖子标题末尾识别附带版本。实际文件和目录中的“剧版”仍须逐项检查。
_POST_EXTRA_VERSION = re.compile(r"[,，、;；|]\s*(?:另附|附带|附)\s*(?:电视剧版?|剧版|真人版|动画版|动漫版)\s*$")


class _ResourceVersion:
    """帖子可以确认片名，但不能覆盖分享、祖先目录或原始文件中的版本冲突。"""
    def __init__(self, task):
        guard = task.get("version_guard")
        guard = guard if isinstance(guard, dict) else {}
        self.guarded = bool(guard)
        self.kind = task.get("resource_type")
        self.enabled = self.guarded or self.kind in ("anime", "tv")
        if not self.enabled:
            return
        _, seasons, years = _resource_title_parts(_resource_match_title(task))
        # 续季可以沿用系列首播年，也可标注当季年份。明确的版本约束优先。
        later = any(n > 1 for n in seasons | _resource_rename_seasons(task))
        year = str(guard.get("year", ""))
        self.years = set() if later else years
        if re.fullmatch(r"(?:19|20)\d{2}", year):
            self.years = {year}
        rejected, samples = guard.get("reject_years"), guard.get("duration_seconds")
        self.rejected = {str(n) for n in rejected} if isinstance(rejected, list) else set()
        self.samples = {n for n in samples if type(n) is int and n > 0} if isinstance(samples, list) else set()

    def evidence(self, *labels):
        """-1 明确冲突，0 没有版本信息，1 有对应年份或类型。"""
        if not self.enabled:
            return 0
        confirmed = False
        for label in labels:
            if not isinstance(label, str) or not label:
                continue
            text = unicodedata.normalize("NFKC", re.split(r"https?://", label, maxsplit=1)[0])
            text = re.sub(r"[\u200b-\u200f\ufeff]", "", text)
            # 频道日期、资源编号、分辨率不是作品年份。
            text = re.sub(r"\d{4}[-./年]\d{1,2}[-./月]\d{1,2}日?(?!\d)|\d{3,5}\s*[x×]\s*\d{3,5}"
                          r"|\bID\s*[:#]?\s*\d+", " ", text, flags=re.I)
            years = set(re.findall(r"(?<![a-z0-9])(?:19|20)\d{2}(?!\d|p\b)", text, re.I))
            # 分集存档常以 S02E181.2023 开头，源季不一定等于保存模板的季号。
            later_archive = not self.guarded and re.match(r"(?i)^S(?:0?[2-9]|[1-9]\d)E\d", text)
            if years & self.rejected or (self.years and years - self.years and not later_archive):
                return -1
            if re.search(r"[動畫劇電視國實陸]", text):
                text = _RESOURCE_CHINESE_CONVERTER.convert(text)
            anime = bool(re.search(_ANIME_LABEL, text, re.I))
            tv = bool(re.search(_TV_LABEL, text, re.I))
            if (self.kind == "anime" and tv) or (self.kind == "tv" and anime):
                return -1
            confirmed |= bool(years & self.years or self.kind == "anime" and anime or self.kind == "tv" and tv)
        return int(confirmed)

    def candidate(self, candidate, headings):
        kind = candidate.get("resource_type")
        if self.kind in ("anime", "tv") and kind in ("anime", "tv") and kind != self.kind:
            return -1
        main = tuple(_POST_EXTRA_VERSION.sub("", label) for label in headings)
        evidence = self.evidence(*main)
        # 混合分享的年份不能证明其中每个目录都属于正片。
        return min(0, evidence) if main != tuple(headings) else evidence

    def path_evidence(self, data, fid, *, require_path=False):
        """深链以夸克返回的完整祖先路径为准，链接内的显示名称可被任意改写。"""
        share = data.get("share")
        path = data.get("full_path") if str(fid or 0) != "0" else []
        if not path and not require_path and not self.guarded:
            path = []
        if (not isinstance(path, list) or len(path) > 12
                or any(not isinstance(node, dict) or not node.get("file_name") or not node.get("fid") for node in path)
                or (path and str(path[-1]["fid"]) != str(fid))
                or (not path and str(fid or 0) != "0" and (require_path or self.guarded))):
            raise ValueError("分享目录路径不完整")
        labels = [node["file_name"] for node in path]
        if isinstance(share, dict) and isinstance(share.get("title"), str):
            labels.append(share["title"])
        return path, labels

    def check_branch(self, scan, confirmed, *labels):
        result = self.evidence(*labels)
        if result < 0:
            scan["version_blocked"] = True
            print("版本核验：分享或目录的年份、类型与目标版本冲突，跳过该分支")
            return None
        return confirmed or bool(result)

    def matches_samples(self, videos):
        """至少两个不同集号分别命中不同的样本，单个时长和集数均不能证明版本。"""
        episodes, matched = set(), set()
        for video in videos:
            info = video.get("video_info")
            duration = video.get("duration") or (info.get("duration") if isinstance(info, dict) else None)
            if not re.fullmatch(r"\d{1,9}(?:\.\d+)?", str(duration)):
                continue
            seconds = float(duration)
            if seconds >= 100000:
                seconds /= 1000
            sample = next((n for n in self.samples if abs(seconds - n) <= 2), None)
            if sample and (episode := MagicRename._strict_episode(video["file_name"])):
                episodes.add(int(episode))
                matched.add(sample)
                if min(len(episodes), len(matched)) >= 2:
                    return True
        return False

    def filter_files(self, files, confirmed, scan):
        if not self.enabled:
            return files
        media = [(item, self.evidence(item["file_name"]) if is_media_file(item) else None) for item in files]
        videos = [(item, label) for item, label in media if is_video_file(item)]
        # 同层存在明确错版时，不把匿名集、字幕借给另一版。目录名由各自分支检查。
        if any(label < 0 for _, label in videos):
            scan["version_blocked"] = True
            print("版本核验：已排除年份或类型冲突的视频，同层仅保留明确匹配的媒体")
            return [item for item, label in media if label is None or label > 0]
        if (self.guarded and not confirmed and not any(label > 0 for _, label in videos)
                and not self.matches_samples(item for item, _ in videos)):
            if videos:
                scan["version_blocked"] = True
                print("版本核验：同名资源缺少目标年份、类型或多集时长样本佐证，跳过")
            return [item for item, label in media if label is None]
        return [item for item, label in media if label is None or label >= 0]


def resource_version_conflict(task, candidate):
    """手动搜索与自动验证共用，只排除明确冲突，缺少年份时继续查目录。"""
    if not isinstance(candidate, dict):
        return False
    if not task.get("version_guard") and re.fullmatch(r"(?:19|20)\d{2}", str(task.get("year", ""))):
        task = dict(task, version_guard={"year": task["year"]})
    return _ResourceVersion(task).candidate(candidate, _resource_headings(candidate)) < 0


def resource_description_matches(task, candidate, aliases):
    """Match the title attached to this link; body mentions may refer to other works."""
    title, first = _resource_headings(candidate)
    if _ResourceVersion(task).candidate(candidate, (title, first)) < 0:
        return False
    names = {_resource_title_parts(value)[0] for value in [task["taskname"], *aliases]} - {""}
    seasons = _resource_title_parts(task["taskname"])[1]
    rename_seasons = _resource_rename_seasons(task)

    generic = {"网站资源", "资源介绍", "资源", "简介", "资源链接", "链接", "夸克网盘", "资源名称"}
    def heading_matches(line):
        line = unicodedata.normalize("NFKC", re.sub(r"[\u200b-\u200f\ufeff]", "", line)).strip()
        if not line or line.strip(": ") in generic or re.fullmatch(r"网站资源下载(?:\s*-\s*今日更新)?", line):
            return None
        line = re.split(r"https?://", line, maxsplit=1)[0].strip()
        line = _POST_EXTRA_VERSION.sub("", line)
        line = re.sub(r"^[^\w\[【《#]+", "", line)
        line = re.sub(r"^(?:[\[【]\s*(?:[^\w]*\s*(?:动漫|动画|剧集|电影|电视剧|国漫|番剧)|\d{4}-\d\d-\d\d)\s*[\]】]\s*)+", "", line)
        line = re.sub(r"^(?:(?:资源名称|资源名|作品名称|名称|片名|标题|资源推荐)\s*:\s*|今天分享\s*)", "", line)
        if task.get("resource_type") in ("anime", "tv") and _resource_title_parts(line)[0] not in names:
            label = _ANIME_LABEL if task["resource_type"] == "anime" else _TV_LABEL
            line = re.sub(rf"^(?:{label})\s+|(?:{label})(?=$|[\W_]|\d{{4}})", "", line, flags=re.I)
        claimed = _resource_title_parts(line)[1]
        if claimed and any(expected and claimed != expected for expected in (seasons, rename_seasons)):
            return False
        if line.startswith("#"):
            return False
        # Telegram resource cards append the display status and a bot resource ID to the title.
        line = re.sub(r"(?:\s+|\s*[·|]\s*)ID\s*[:#]?\s*\d{1,20}\s*$", "", line, flags=re.I)
        line = re.sub(r"(?:\s+|\s*[·|]\s*)更新中\s*$", "", line)
        label = re.sub(r"(?:\s+0\d{1,2}|资源网页)$", "", line)
        # 仅清理资源帖中独立的发布标签，保留未知括号内容和片名里的数字。
        label = re.sub(
            r"(?<!\w)(?:1080p高码率|SDR增强|无标|10bit|DDP2\.0\+HiFi|HiFi声|中字|臻彩MAX|"
            r"(?:更新至?|更至)\s*EP\d{1,3}|\d{1,3}集全|(?:已|超前)完结)(?!\w)",
            " ", label, flags=re.I,
        )
        heading = _resource_title_parts(re.sub(r"更\s*\d+\s*集", "", label))[0]
        if heading in names or any(heading == a + b for a in names for b in names if a != b):
            return True
        heading = re.sub(r"(?:国漫|动漫|全集|夸克网盘|点击获取资源|4k臻彩max)+$", "", heading)
        expected = rename_seasons or seasons or claimed
        suffix = "最终季" + (f"|{next(iter(expected))}" if len(expected) == 1 else "")
        # Channel headings repeat the same work with different season labels.
        return any(re.fullmatch(rf"(?:{re.escape(name)}(?:{suffix})?){{1,6}}", heading) for name in names)

    if first and not heading_matches(first):
        return False
    match = heading_matches(title) if title else None
    return bool(first) if match is None else match


_RESOURCE_SEASON_PATTERN = r"第\s*([\d零一二三四五六七八九十两]+)\s*[季部]|\bseason\s*(\d{1,2})\b|(?<![a-z])s(\d{1,2})(?=e\d|\b)"
_RESOURCE_CHINESE_CONVERTER = OpenCC("t2s")
_RESOURCE_RELEASE_SUFFIX = re.compile(
    r"[ ._-]+(?:2160p|1080p|720p|4k)(?:[ ._-]+\d{1,3}(?:\.\d{1,3})?fps)?"
    r"(?:[ ._-]+YK)?(?:[ ._-]+HQ)?[ ._-]+(?:WEB[- .]?DL|WEBRIP|BDRIP|BLURAY)"
    r"[ ._-]+(?:HEVC|AVC|[hx]\.?26[45])"
    r"(?:[ ._-]+(?:(?:DDP?|E?AC3|AAC|DTS)(?:[ ._-]?[1257]\.[01])?|FLAC|[2-9]Audios|"
    r"10bit|8bit|HDR10|HDR|SDR|DV|CHS|CHT|ENG)){0,8}"
    r"(?:-(?P<group>[A-Za-z][A-Za-z0-9]{1,31}))?\s*$", re.I,
)


def _resource_release_suffix(value):
    """只识别完整的分辨率/来源/编码尾缀，不截断片名或未知标签。"""
    match = _RESOURCE_RELEASE_SUFFIX.search(value)
    group = (match.group("group") or "") if match else ""
    if (not match or re.search(_RESOURCE_SEASON_PATTERN, group, re.I)
            or re.search(r"(?:19|20)\d{2}|^EP?\d", group, re.I)):
        return value
    return value[:match.start()].rstrip()


def _resource_title_parts(title):
    title = _resource_release_suffix(unicodedata.normalize("NFKC", str(title))).casefold()
    # 日文中的汉字保留原写法；这里只统一中文匹配，不改保存名称。
    if not re.search(r"[\u3040-\u30ff]", title):
        title = _RESOURCE_CHINESE_CONVERTER.convert(title)
    seasons = []

    def season_number(match):
        value = next(value for value in match.groups() if value)
        if value.isdigit():
            seasons.append(int(value))
        else:
            digits = {char: i for i, char in enumerate("零一二三四五六七八九")}
            value = value.replace("两", "二")
            if "十" in value:
                tens, ones = value.split("十", 1)
                seasons.append(digits.get(tens, 1) * 10 + digits.get(ones, 0))
            else:
                seasons.append(digits.get(value, -1))
        return " "

    title = re.sub(_RESOURCE_SEASON_PATTERN, season_number, title)
    years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", title))
    title = re.sub(r"(?<!\d)(?:19|20)\d{2}(?!\d)", " ", title)
    # shortcut: only known release labels are stripped; ambiguous names stay manual.
    title = re.sub(r"(?:更新至?|更至|全)\s*第?\s*\d+\s*集?|第\s*\d+(?:\s*[-~至]\s*\d+)?\s*集|\be\d{1,3}\b", " ", title)
    title = re.sub(r"^\s*#(?:动漫|动画|番剧|电视剧)\s*", " ", title)
    title = re.sub(r"\b(?:2160p|1080p|720p|4k|hdr|hdr10|sdr|bluray|web[- .]?dl|h\.?26[45]|x26[45])\b|中文字幕|中英双字|简繁字幕|国语中字|高码率|高码|杜比视界|内[嵌封][简繁](?:中|繁)?|高清|超清|完结|持续更新|连载中", " ", title)
    title = re.sub(r"\b\d+(?:\.\d+)?\s*[gm]b\s*/\s*集", " ", title)
    return re.sub(r"[\W_]+", "", title), set(seasons), years


def _resource_seasons_match(expected, actual, years):
    return expected == actual or (bool(years) and not expected and actual == {1})


def _resource_candidate_parts(expected, candidate):
    name, seasons, _ = _resource_title_parts(expected)
    other_name, other_seasons, other_years = _resource_title_parts(candidate)
    # Only a task with an explicit season can interpret its exact base name + number.
    if len(seasons) == 1 and not other_seasons:
        numbered = re.fullmatch(re.escape(name) + r"(\d{1,2})", other_name)
        if numbered:
            other_name, other_seasons = name, {int(numbered.group(1))}
    return other_name, other_seasons, other_years


def _resource_release_labels(value):
    """只移除独立发布组和明确编码标签，保留年份、季数和片名数字。"""
    value = _resource_release_suffix(unicodedata.normalize("NFKC", html.unescape(value)).strip())
    value = re.sub(r"^\s*[\[【]\s*(?:0?[1-9]|1[0-2])月(?:新番)?\s*[\]】]\s*", "", value)
    for _ in range(2):
        group = re.match(r"^[\[【]([^\]】]{1,60})[\]】]\s*(.+)$", value)
        if not group or re.search(_RESOURCE_SEASON_PATTERN, group[1], re.I) or re.search(r"\d{4}|^\d+$", group[1]):
            break
        value = group[2].strip()
    label = (r"完全无修版|无修版|未删减版|无删减版|修正版|WEB[- .]?DL|WEBRIP|BDRIP|BLURAY|"
             r"ABEMA|HIDIVE|BAHA|2160p|1080p|720p|4k|1920x1080|1280x720|3840x2160|"
             r"HEVC|AVC|[hx]\.?26[45]|AAC|FLAC|E?AC3|DDP?|MKV|MP4|10bit|8bit|CHS|CHT|ENG|JPN|(?=[a-f0-9]*[a-f])[a-f0-9]{8}")
    for _ in range(8):
        suffix = re.search(r"\s*[\[【(]([^\]】)]{1,120})[\]】)]\s*$", value)
        if not suffix or re.sub(r"[\s._+\-]+", "", re.sub(label, "", suffix[1], flags=re.I)):
            break
        value = value[:suffix.start()].strip()
    return re.sub(r"[ ._-]+(?:2160p|1080p|720p|4k)\s*$", "", value, flags=re.I).strip()


def _resource_video_title(filename):
    """识别视频发布标签；不猜测被替换的片名字词，也不删除片名自带的数字。"""
    title = _resource_release_labels(re.sub(r"\.[^.]+$", "", filename))
    # shortcut: bare episode numbers need zero padding; ambiguous sequel numbers stay intact.
    return re.sub(r"(?:\s+|\s*[-_]\s*)0\d{1,2}\s*$", "", title).strip()


def _owned_video_name(f):
    # 仅识别含该文件真实 fid 的同扩展替换备份，供中断后重试。
    return f["file_name"].removesuffix(f".qas-{f['fid']}.bak") if f.get("fid") else f["file_name"]


def _discard_superseded_downloads(task, rootpath, by_name):
    """丢弃失去原文件的旧升级队列项，不据此补交另一个文件。"""
    pending = task.get("aria2_pending")
    if not isinstance(pending, dict) or not pending:
        return
    by_id = {str(f["fid"]): f for f in by_name.values() if f.get("fid")}
    for fid, entry in list(pending.items()):
        if not isinstance(entry, dict) or not entry.get("replaced_video_names") or entry.get("stage"):
            continue
        path, _, name = entry.get("path", "").rpartition("/")
        saved = by_name.get(name)
        old = by_id.get(fid)
        size = file_size_bytes(entry.get("size"))
        if (path == rootpath and saved and saved.get("fid") and is_video_file(saved)
                and size and (file_size_bytes(saved.get("size")) or 0) > size
                and (old is None or old["file_name"] == f"{name}.qas-{fid}.bak")
                and video_name_matches_task(task["taskname"], name)):
            pending.pop(fid)
            print(f"Aria2下载: 网盘已有更大同名版本，移除失效的旧版排队记录 {name}")
    if not pending:
        task.pop("aria2_pending", None)


def ambiguous_episodes(files):
    """同目录出现一组重复数字占位名时，不把它们当作几百集的连续剧。"""
    stems = {os.path.splitext(f["file_name"])[0] for f in files if is_video_file(f)}
    repeated = {s for s in stems if re.fullmatch(r"([1-9])\1{2,}", s)}
    if len(repeated) < 2 or not any(len(s) >= 4 for s in repeated):
        return set()
    return {s for s in repeated if str(int(s) - 1) not in stems and str(int(s) + 1) not in stems}


def _strip_episode_date(stem):
    """仅处理独立的月.日-集号。无效日期或可能的同月日期区间不提供集号。"""
    match = re.fullmatch(r"([0-9]{1,2})\.([0-9]{2})-([0-9]{1,2})", stem)
    if not match:
        return stem
    try:
        date = datetime(2000, int(match[1]), int(match[2]))
    except ValueError:
        return ""
    return match[3] if 0 < int(match[3]) < date.day else ""


def _episode_stem(filename):
    stem = _resource_release_labels(_strip_episode_date(os.path.splitext(filename)[0]))
    # 连写的画质、帧率与发布组标签只允许跟在明确季集号后，避免把未知后缀当作画质。
    stem = re.sub(
        r"(s\d{1,2}e\d{1,3})[ ._-]+(?:4k|2160p|1080p|720p)(?:HQ)?(?:HDR(?:10\+?)?|SDR|DV)?"
        r"(?:\d{1,3}(?:\.\d{1,3})?fps)?(?:-GyWEB)?$", r"\1", stem, flags=re.I)
    # 仅在明确的季集号后剥离整串技术标签。裸数字、第二个集号和未知后缀留给严格判断。
    stem = re.sub(
        r"(s\d{1,2}e\d{1,3})(?:[ ._-]+(?:4k|2160p|1080p|720p|hdr(?:10\+?)?|sdr|dv|"
        r"\d{1,3}(?:\.\d{1,3})?fps|hevc|avc|[hx]\.?26[45]|10bit|8bit)){1,8}$",
        r"\1", stem, flags=re.I)
    # 有的片源省略 WEB-DL 标签。只剥离紧接明确季集号的编码参数。
    stem = re.sub(
        r"(s\d{1,2}e\d{1,3})[ ._-]+(?:2160p|1080p|720p|4k)[ ._-]+"
        r"(?:[hx]\.?26[45]|hevc|avc)(?:[ ._-]+(?:aac|flac|ddp?|e?ac3|hdr10?|sdr|10bit|chs|cht))"
        r"(?:-[a-z][a-z0-9]{1,30})?$", r"\1", stem, flags=re.I)
    # 例如“03-第3话 副标题-4K WEB-2026-12-24”。数字前缀与集号必须一致。
    numbered = re.fullmatch(r"(\d{1,3})\s*[-~～._、 ]\s*第(\d{1,3})[集话](?:\s+|[-._])(.+)", stem)
    if (numbered and int(numbered[1]) == int(numbered[2])
            and not re.search(r"第?\s*\d{1,3}[集话]|S\d{1,2}E|EP?\d{1,3}|^\s*\d{1,3}\b", numbered[3], re.I)):
        return numbered[1]
    return re.sub(r"(s\d{1,2}e\d{1,3})[ ._-]+(?:19|20)\d{2}$", r"\1", stem, flags=re.I)


def _resource_episode_number(task, filename, *, title_matched=False, source_season=None):
    """只识别单作品目录中的明确集号，不用重命名规则里的任意数字兜底。"""
    if not is_video_file({"file_name": filename}):
        return None
    title = _resource_match_title(task)
    name, seasons, years = _resource_title_parts(title)
    season = next(iter(seasons)) if len(seasons) == 1 else (1 if not seasons and years else None)
    rename_seasons = _resource_rename_seasons(task)
    if len(rename_seasons) == 1:
        configured = next(iter(rename_seasons))
        if seasons and seasons != {configured}:
            return None
        season = configured or None
    if source_season is not None and title_matched:
        if seasons and seasons != {source_season}:
            return None
        season = source_season
    if not name or not season:
        return None
    stem = _episode_stem(filename)
    prefix, number = "", None
    match = re.fullmatch(r"(.*?)s(\d{1,2})e(\d{1,3})", stem, re.I)
    if match:
        if int(match[2]) != season:
            return None
        prefix, number = match[1], int(match[3])
    else:
        match = re.fullmatch(r"(.*?)(?:第\s*(\d{1,3})\s*[集话]|(?:ep?|episode)[ ._-]*(\d{1,3}))", stem, re.I)
        if match:
            prefix, number = match[1], int(match[2] or match[3])
        elif re.fullmatch(r"\d{1,3}", stem):
            number = int(stem)
        elif match := re.fullmatch(r"(.+?)(?:\s+|[._-])0(\d{1,2})", stem):
            prefix, number = match[1], int(match[2])
    if number is None or number < 1:
        return None
    if re.search(r"s\d{1,2}e\d|\be(?:p)?\d|第\s*\d+\s*[集话]", prefix, re.I):
        return None
    other_name, other_seasons, other_years = _resource_title_parts(prefix)
    if title_matched:
        return number if not other_seasons or other_seasons == {season} else None
    names = {name} | {_resource_title_parts(alias)[0] for alias in task.get("search_aliases", []) if isinstance(alias, str)}
    names |= {first + second for first in names for second in names if first != second}
    if (other_name and other_name not in names) or (other_seasons and other_seasons != {season}) or (years and other_years and years != other_years):
        return None
    return number


def _episode_repair_files(task, files, required_episodes, *, title_matched=False, source_season=None):
    mr = MagicRename(CONFIG_DATA.get("magic_regex", {}))
    mr.set_taskname(task["taskname"])
    pattern, replace = mr.magic_regex_conv(task.get("pattern", ""), task.get("replace", ""))
    selected, numbers = {}, set()
    ambiguous = ambiguous_episodes(files)
    for item in files:
        if not is_video_file(item):
            continue
        filename = item.get("file_name", "")
        if os.path.splitext(filename)[0] in ambiguous:
            continue
        episode = _resource_episode_number(task, filename, title_matched=title_matched, source_season=source_season)
        if episode not in required_episodes or episode in numbers or not re.search(pattern, filename):
            continue
        renamed = mr.media_name(pattern, replace, filename)
        if _resource_episode_number(task, renamed) != episode:
            continue
        selected[item["fid"]] = episode
        numbers.add(episode)
    return selected


def _last_video_episode(task, videos, *, source_season=None):
    pattern = ""
    if source_season is not None:
        # Across a current directory and its archives, count only episodes this task can actually save.
        pattern, _ = MagicRename(CONFIG_DATA.get("magic_regex", {})).magic_regex_conv(task.get("pattern", ""), "")
    ambiguous = ambiguous_episodes(videos)
    return max((n for v in videos if os.path.splitext(v["file_name"])[0] not in ambiguous
                and re.search(pattern, v["file_name"]) and (n := _resource_episode_number(
        task, v["file_name"], title_matched=True, source_season=source_season))), default=0)


def _episode_archive_range(name):
    match = re.fullmatch(r"(?:第\s*)?([0-9]{1,3})\s*[-~–—至]\s*([0-9]{1,3})\s*(?:集|话)?",
                         unicodedata.normalize("NFKC", name).strip())
    if match and 0 < int(match[1]) <= int(match[2]):
        return int(match[1]), int(match[2])


def _episode_archives(task, files, read, *, startfid=None):
    """Recognize a directory with current videos beside numbered archives such as 149-180."""
    videos = [item for item in files if is_video_file(item)]
    if not videos:
        return None
    folders = []
    for item in files:
        if item.get("dir") and (bounds := _episode_archive_range(item["file_name"])):
            folders.append((item, *bounds))
    if not folders or not any(MagicRename._strict_episode(v["file_name"]) for v in videos):
        return None
    # A season explicitly encoded on the source files can differ from the user's output template.
    source_seasons = set().union(*(_resource_title_parts(v["file_name"])[1] for v in videos))
    named_seasons = _resource_title_parts(task["taskname"])[1]
    if len(source_seasons) > 1 or (source_seasons and named_seasons and source_seasons != named_seasons):
        raise ValueError("分集目录的源文件季号不一致")
    seasons = source_seasons or named_seasons or _resource_rename_seasons(task)
    pattern = task.get("update_subdir") or ".*"
    extensions = re.fullmatch(r"(?:\(\?i\))?\^?(?:\.\*)?\\\.\((?:\?:)?([\w|]+)\)\$?", pattern)
    file_filter = pattern == MEDIA_PATTERN or (extensions and set(extensions[1].lower().split("|")) <= set(VIDEO_EXTENSIONS))
    archives = []
    for folder, start, end in folders:
        if not file_filter and not re.search(pattern, folder["file_name"]):
            continue
        if not re.fullmatch(r"[A-Za-z0-9_]{32}", str(folder.get("fid", ""))):
            raise ValueError("分集目录缺少有效标识")
        children = read(folder["fid"])
        if children is None:
            raise ValueError("分集目录读取不完整")
        if startfid:
            stop = next((i + 1 for i, item in enumerate(children) if item.get("fid") == startfid), len(children))
            children = children[:stop]
        media = []
        for item in children:
            if is_media_file(item):
                number = MagicRename._strict_episode(item["file_name"])
                marked = _resource_title_parts(item["file_name"])[1]
                if number and start <= int(number) <= end and (not marked or not seasons or marked == seasons):
                    media.append((int(number), item))
        episodes = {n for n, item in media if is_video_file(item)}
        archives.append((folder, [item for n, item in media if n in episodes]))
    return next(iter(source_seasons), None), archives


def _order_search_candidates(task, rows, aliases, config):
    """验证名额有限。先让各来源的最新同名候选进入首批，最终仍以核实的集数和时间决定。"""
    from app.sdk.search_ai import rerank

    if not any(r.get("source") == "CloudSaver" for r in rows if isinstance(r, dict)) and not (
            (config.get("source") or {}).get("search_ai") or {}).get("enable"):
        return rows
    by_source, rest, unmatched = {}, [], []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not resource_description_matches(task, row, aliases):
            unmatched.append(row)
            continue
        url = row.get("shareurl")
        if not isinstance(url, str) or url in seen:
            continue
        seen.add(url)
        source = ("Telegram归档" if row.get("source_type") == "telegram_web" else
                  "CloudSaver" if row.get("source") == "CloudSaver" else "其他索引")
        # 单个频道会成批发布同名的失效分享，轮流给各来源的前几条留出验证位置。
        batch = by_source.setdefault(source, [])
        (batch if len(batch) < 8 else rest).append(row)
    preferred = [batch[i] for i in range(8) for batch in by_source.values() if i < len(batch)]
    seasons = _resource_title_parts(task["taskname"])[1] | _resource_rename_seasons(task)
    options = {}
    if task.get("resource_type") in ("anime", "tv"):
        options["resource_type"] = task["resource_type"]
        guard = task.get("version_guard")
        if isinstance(guard, dict) and guard.get("year"):
            options["year"] = guard["year"]
    ordered, note = rerank(_resource_match_title(task), preferred + rest, config,
                           season=next(iter(seasons)) if len(seasons) == 1 else None, **options)
    if note:
        print(f"AI 辅助排序：{note}")
    return ordered + unmatched


def _resource_search_queries(title, aliases):
    queries, seen = [], set()

    def add(name):
        name = unicodedata.normalize("NFKC", name)
        name = re.sub(r"(?<!\d)(?:19|20)\d{2}(?!\d)", " ", name)
        query = re.sub(r"[^\w\s/']+", " ", name.replace("’", "'"))
        query = re.sub(r"\s+", " ", query).strip()
        key = re.sub(r"[\W_]+", "", query.casefold())
        if key and key not in seen:
            seen.add(key)
            queries.append(query)

    # Give every official name a turn before spending requests on season spellings.
    for name in [title] + aliases:
        add(name)
    _, seasons, _ = _resource_title_parts(title)
    if len(seasons) == 1:
        season = next(iter(seasons))
        if 0 < season < 100:
            number = "零一二三四五六七八九"
            chinese = number[season] if season < 10 else (
                (number[season // 10] if season >= 20 else "") + "十"
                + (number[season % 10] if season % 10 else "")
            )
            initial = len(queries)
            for label in (f"第{season}季", f"第{chinese}季", f"S{season:02d}"):
                add(re.sub(_RESOURCE_SEASON_PATTERN, label, title, flags=re.I))
                if len(queries) - initial == 2:
                    break
            # Broaden only the lookup; verification still requires the original season.
            add(re.sub(_RESOURCE_SEASON_PATTERN, " ", title, flags=re.I))
    return queries


def resource_titles_match(expected, candidate, allow_missing_year=False, aliases=()):
    name, seasons, years = _resource_title_parts(expected)
    other_name, other_seasons, other_years = _resource_candidate_parts(expected, candidate)
    names = {name}
    for alias in aliases[:8] if isinstance(aliases, (list, tuple)) else ():
        if not isinstance(alias, str) or len(alias) > 200:
            continue
        alias_name, alias_seasons, alias_years = _resource_title_parts(alias)
        if alias_name and (not alias_seasons or _resource_seasons_match(seasons, alias_seasons, years)) and (not years or not alias_years or alias_years == years):
            names.add(alias_name)
    # A bilingual release may join two names supplied by the same catalogue entry.
    title_matches = other_name in names or any(
        other_name == first + second for first in names for second in names if first != second
    )
    return bool(name and title_matches and _resource_seasons_match(seasons, other_seasons, years)
                and len(seasons) <= 1 and (not years or years == other_years
                or (allow_missing_year and not other_years)))


def _resource_source_post(task, candidate, aliases):
    """只接受解析器从同一公开帖正文绑定的片名与分享，不使用推荐或发布日期。"""
    from app.sdk.common import normalize_share_url

    post = candidate.get("source_post")
    if not isinstance(post, dict) or not isinstance(post.get("title"), str) or not 1 <= len(post["title"]) <= 300:
        return None
    try:
        page = urllib.parse.urlsplit(post.get("page_url", ""))
        if (page.scheme != "https" or page.netloc != "meijusou.com" or page.query or page.fragment
                or not re.fullmatch(r"/post/[A-Za-z0-9_-]{1,100}", page.path)):
            return None
        source = normalize_share_url(post.get("shareurl", ""))
        target = normalize_share_url(candidate.get("shareurl", ""))
        if not source or not target or urllib.parse.urlsplit(source).path != urllib.parse.urlsplit(target).path:
            return None
    except (TypeError, ValueError):
        return None
    title = _resource_match_title(task)
    _, seasons, years = _resource_title_parts(title)
    _, post_seasons, post_years = _resource_title_parts(post["title"])
    if (post_years and years != post_years) or (post_seasons and not _resource_seasons_match(seasons, post_seasons, years)):
        return None
    # 双语主标题中允许一个完整名称独立出现，不接受片名子串。
    if not any(resource_titles_match(title, value, allow_missing_year=True, aliases=aliases)
               for value in [post["title"], *re.split(r"\s+", post["title"])]):
        return None
    return {"page_url": page.geturl(), "title": post["title"], "shareurl": source}


def _title_receipt(task, url):
    from app.sdk.common import normalize_share_url

    title = task["taskname"].strip()
    seasons = _resource_title_parts(title)[1] | _resource_rename_seasons(task)
    value = json.dumps([title.casefold(), sorted(seasons), normalize_share_url(url)], ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()


def _version_receipt(task, url):
    """单独记住真实帖子确认过的版本。历史中的 taskname 是目标名，不能补作来源年份。"""
    value = json.dumps([_title_receipt(task, url), task.get("resource_type"), task.get("version_guard")],
                       sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()


def _has_title_evidence(task, record, aliases=()):
    from app.sdk.common import normalize_share_url, share_location

    link = normalize_share_url(record.get("shareurl"))
    if not link or resource_version_conflict(task, record):
        return False
    post = record.get("source_post")
    if (isinstance(post, dict) and share_location(post.get("shareurl")) == share_location(link)
            and _ResourceVersion(task).evidence(post.get("title")) < 0):
        return False
    if record.get("title_receipt") == _title_receipt(task, link):
        return True
    post = _resource_source_post(task, record, aliases)
    return bool(post and share_location(post["shareurl"]) == share_location(link)
                and resource_description_matches(task, {"taskname": post["title"]}, aliases))


# 这些记录由运行进程生成。网页提交的任务副本可能过期，也不能作为文件操作凭据。
TRANSFER_STATE = ("aria2_pending", "aria2_pending_dirs", "aria2_video_sizes",
                  "aria2_pending_upgrades", "aria2_tracking", "aria2_tls_failures", "upgrade_cleanup", "upgrade_pending")


_SEASON_RANGE = re.compile(r"第\s*[\d零一二三四五六七八九十两]+\s*[-~～至到、]\s*[\d零一二三四五六七八九十两]+\s*季")


def _subscription_season(task, entry):
    """标题未注明季号时，只从所选卡片的排期和标题信息补充，不用集数或网盘文件名猜测。"""
    match = re.fullmatch(r"tvmaze:[0-9]+:s([1-9][0-9]?)", str(task["resource_id"]))
    if match:
        return int(match[1])
    seasons = {item["season"] for item in entry.get("episodes") or []
               if isinstance(item, dict) and type(item.get("season")) is int and 1 <= item["season"] <= 99}
    if seasons:
        return next(iter(seasons)) if len(seasons) == 1 else None
    # 排期分号后可能有延期说明，不能把说明中提到的其他季度当作当前季。
    note = re.split(r"[；;]", entry.get("schedule_note") or "", maxsplit=1)[0]
    for labels in ((entry.get("title"), entry.get("search_title")), (note,), task.get("search_aliases") or []):
        for label in labels:
            if not isinstance(label, str):
                continue
            if _SEASON_RANGE.search(label):
                return None
            seasons.update(_resource_title_parts(label)[1])
        if seasons:
            return next(iter(seasons)) if len(seasons) == 1 else None
    return 1


def apply_media_rename_defaults(task, *, subscription=None):
    if not task.get("resource_id"):
        return task
    title = task.get("taskname", "")
    safe_title = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title).strip(" .")[:180]
    migrated_path = task.get("savepath") in ("/追更", "/追更/" + safe_title)
    if migrated_path:
        task["savepath"] = "/cartoon"
        for field in TRANSFER_STATE:
            task.pop(field, None)
    if task.get("savepath") == "/cartoon":
        aria2 = task.setdefault("addition", {}).setdefault("aria2", {})
        if migrated_path or aria2.get("save_path") in (None, "", "cartoon", "追更/" + safe_title):
            aria2["save_path"] = "cartoon"
        if migrated_path and aria2.get("auto_download"):
            aria2["download_existing"] = True
    legacy_pattern = r"(?i).*\.(mp4|mkv|mov|m4v|avi|ts)$"
    if (task.get("replace")
            or task.get("pattern") not in (None, "", legacy_pattern, MEDIA_PATTERN)):
        return task
    _, seasons, _ = _resource_title_parts(title)
    if len(seasons) > 1 or _SEASON_RANGE.search(title):
        return task
    season = next(iter(seasons)) if seasons else 1
    if subscription is not None and not seasons:
        season = _subscription_season(task, subscription)
    if season is None or season < 1 or (subscription is not None and season > 99):
        return task
    task["pattern"] = MEDIA_PATTERN
    # 新订阅采用点号和原集号。旧配置缺少模板时仍按原来的规则补齐。
    if subscription is not None:
        task["replace"] = f"{{TASKNAME}}.S{season:02d}E{{E}}.{{EXT}}"
    else:
        task["replace"] = f"{{TASKNAME}} S{season:02d}E{{EXX}}.{{EXT}}"
    return task


class Config:
    _thread_lock = threading.RLock()
    _locked_paths = threading.local()

    @staticmethod
    @contextmanager
    def locked(config_path):
        """同目录锁文件跨进程协调读改写；同线程允许嵌套调用。"""
        path = os.path.normcase(os.path.realpath(os.path.abspath(config_path)))
        with Config._thread_lock:
            held = getattr(Config._locked_paths, "paths", set())
            if path in held:
                yield
                return
            with open(path + ".lock", "a+b") as lock:
                if os.name == "nt":
                    import msvcrt

                    lock.seek(0, os.SEEK_END)
                    if not lock.tell():
                        lock.write(b"\0")
                        lock.flush()
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                Config._locked_paths.paths = held
                held.add(path)
                try:
                    yield
                finally:
                    held.remove(path)
                    if os.name == "nt":
                        lock.seek(0)
                        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    # 下载配置
    def download_file(url, save_path):
        response = requests.get(url)
        if response.status_code == 200:
            with open(save_path, "wb") as file:
                file.write(response.content)
            return True
        else:
            return False

    # 读取 JSON 文件内容
    def read_json(config_path):
        with Config.locked(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        return data

    # 将数据写入 JSON 文件
    def write_json(config_path, data):
        config_path = os.path.realpath(os.path.abspath(config_path))
        with Config.locked(config_path):
            fd, temporary = tempfile.mkstemp(prefix=".quark-config-", suffix=".tmp", dir=os.path.dirname(config_path))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, sort_keys=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                if os.path.exists(config_path):
                    os.chmod(temporary, os.stat(config_path).st_mode & 0o777)
                os.replace(temporary, config_path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)

    def _merge_changes(current, original, updated):
        """仅写入运行期间改变、且磁盘仍保留原值的字段。"""
        missing = object()
        for key in original.keys() | updated.keys():
            before = original.get(key, missing)
            after = updated.get(key, missing)
            latest = current.get(key, missing)
            if before == after:
                continue
            if isinstance(after, dict) and isinstance(latest, dict) and (isinstance(before, dict) or before is missing):
                Config._merge_changes(current[key], {} if before is missing else before, after)
            elif latest == before:
                if after is missing:
                    current.pop(key, None)
                else:
                    current[key] = deepcopy(after)

    def resource_history_path(config_path):
        return os.path.splitext(os.path.abspath(config_path))[0] + ".resources.json"

    def search_health_path(config_path):
        return os.path.splitext(os.path.abspath(config_path))[0] + ".search-health.sqlite3"

    def existing_subscription(tasks, resource_id, title, resource_type=None):
        return next((task for task in tasks if task.get("resource_id") == resource_id
                     or (not (resource_type in ("anime", "tv") and task.get("resource_type") in ("anime", "tv")
                              and resource_type != task["resource_type"])
                         and resource_titles_match(title, task.get("taskname", ""))
                         and resource_titles_match(task.get("taskname", ""), title))), None)

    def pending_summary(record):
        task = record["task"]
        return {"resource_id": task["resource_id"], "taskname": task["taskname"],
                **{key: record.get(key, "") for key in ("created_at", "last_attempt_at", "last_error")}}

    def resource_history(path):
        if not path or not os.path.exists(path):
            return []
        try:
            data = Config.read_json(path)
            return [item for item in data if isinstance(item, dict)][:256] if isinstance(data, list) else []
        except (OSError, ValueError) as exc:
            print(f"资源记录读取失败（{type(exc).__name__}），继续查询其他来源")
            return []

    def remember_resources(path, tasks, *, matched_task=None, version_confirmed=False):
        """仅记录作品与分享线索；删除订阅不会删线索，使用前仍必须实时验证。"""
        from app.sdk.common import normalize_share_url

        if not path or not tasks:
            return
        try:
            with Config.locked(path):
                old = Config.resource_history(path)
                records, seen, counts = [], set(), {}
                tasks = list(tasks)
                for i, task in enumerate(tasks + old):
                    if not isinstance(task, dict):
                        continue
                    title, link = task.get("taskname"), task.get("shareurl")
                    if not isinstance(title, str) or not title.strip() or len(title) > 200:
                        continue
                    link = normalize_share_url(link) if isinstance(link, str) and len(link) <= 4096 else ""
                    if not link:
                        continue
                    title = title.strip()
                    key = (title.casefold(), link)
                    if key in seen or counts.get(key[0], 0) >= 5:
                        continue
                    seen.add(key)
                    counts[key[0]] = counts.get(key[0], 0) + 1
                    record = {"taskname": title, "shareurl": link}
                    aliases = task.get("search_aliases", [])
                    if isinstance(aliases, list):
                        aliases = list(dict.fromkeys(value.strip() for value in aliases
                                                     if isinstance(value, str) and value.strip() and len(value) <= 200))[:8]
                        if aliases:
                            record["search_aliases"] = aliases
                    post = (_resource_source_post(task, task, aliases if isinstance(aliases, list) else [])
                            if i < len(tasks) and matched_task else None)
                    for previous in old:
                        old_title, old_link = previous.get("taskname"), previous.get("shareurl")
                        if (isinstance(old_title, str) and len(old_title) <= 200
                                and old_title.strip().casefold() == key[0]
                                and isinstance(old_link, str) and len(old_link) <= 4096
                                and normalize_share_url(old_link) == link):
                            post = post or _resource_source_post(task, previous, aliases if isinstance(aliases, list) else [])
                            receipt = previous.get("title_receipt")
                            if isinstance(receipt, str) and re.fullmatch(r"[0-9a-f]{64}", receipt):
                                record["title_receipt"] = receipt
                            version_receipt = previous.get("version_receipt")
                            if isinstance(version_receipt, str) and re.fullmatch(r"[0-9a-f]{64}", version_receipt):
                                record["version_receipt"] = version_receipt
                            break
                    if i < len(tasks) and matched_task and matched_task["taskname"].strip().casefold() == key[0]:
                        record["title_receipt"] = _title_receipt(matched_task, link)
                        if matched_task.get("version_guard"):
                            record.pop("version_receipt", None)
                            if version_confirmed:
                                record["version_receipt"] = _version_receipt(matched_task, link)
                    if post:
                        record["source_post"] = post
                    records.append(record)
                    if len(records) == 256:
                        break
                if records != old:
                    Config.write_json(path, records)
        except (OSError, ValueError) as exc:
            print(f"资源记录保存失败（{type(exc).__name__}），本次转存与搜索继续")

    def _same_download_location(*tasks):
        paths = set()
        for task in tasks:
            addition = task.get("addition") or {}
            if not isinstance(addition, dict):
                return False
            settings = addition.get("aria2", {})
            if not isinstance(settings, dict):
                return False
            path = settings.get("save_path") or task.get("savepath")
            if not isinstance(path, str):
                return False
            paths.add(path.strip("/"))
        return len(paths) == 1

    def _is_download_retry(task, fid, record):
        # 只续接已经尝试过且有明确断点路径的换链重试，不补交历史待办或旧版换版任务。
        path, directory = record.get("path"), record.get("retry_dir")
        if (type(record.get("attempt")) is not int or record["attempt"] <= 0
                or record.get("retry_stage") is not False or record.get("partial") is not True
                or not isinstance(record.get("retry_after"), (int, float))
                or not isinstance(directory, str) or not posixpath.isabs(directory)
                or not isinstance(path, str) or not is_video_file({"file_name": path})
                or not file_size_bytes(record.get("size")) or fid in task.get("aria2_tracking", {})):
            return False
        key = posixpath.join(directory, video_stem(posixpath.basename(path)))
        return not any(key in task.get(field, {}) for field in
                       ("aria2_video_sizes", "aria2_pending_upgrades", "aria2_tls_failures"))

    def _submitted_downloads(task):
        # 保留已确认和已取消的保护记录，未确认的旧版回执不能成为新分享的补交依据。
        for field in ("aria2_video_sizes", "aria2_tracking", "aria2_pending_upgrades", "aria2_tls_failures",
                      "aria2_pending"):
            records = task.get(field)
            if not isinstance(records, dict):
                continue
            for key, record in records.items():
                if not isinstance(record, dict):
                    continue
                closed = record.get("confirmed") or record.get("cancelled")
                if field == "aria2_video_sizes":
                    if not closed:
                        continue
                elif closed or record.get("failed"):
                    continue
                elif field == "aria2_pending":
                    if not Config._is_download_retry(task, key, record):
                        continue
                elif not record.get("gid"):
                    continue
                # 在旧状态中被待办或旧版回执阻止的恢复，清除旧队列后也不能重新激活。
                if field == "aria2_tls_failures" and not _can_recover_tls(task, key, record):
                    continue
                yield field, key, record

    def restore_transfer_state(tasks, saved_tasks, *, allow_source_change=True):
        """换源时仅接续服务器已提交的下载，不能把原分享的转存队列带到新一季。"""
        def same(a, b, keys):
            return all(a.get(key) == b.get(key) for key in keys)

        identity = ("taskname", "shareurl", "savepath", "resource_id")
        pair = ("taskname", "savepath")
        for task in tasks:
            fields = (*TRANSFER_STATE, "rename_pending")
            for field in fields:
                task.pop(field, None)
            matches = [saved for saved in saved_tasks if same(saved, task, identity)]
            if matches:
                if len(matches) == 1 and sum(same(other, task, identity) for other in tasks) == 1:
                    for field in fields:
                        if field in matches[0]:
                            task[field] = deepcopy(matches[0][field])
                continue
            if not allow_source_change or not all(isinstance(task.get(k), str) and task[k].strip() for k in pair):
                continue
            matches = [saved for saved in saved_tasks if same(saved, task, pair)]
            if len(matches) != 1 or sum(same(other, task, pair) for other in tasks) != 1:
                continue
            saved = matches[0]
            if ((saved.get("resource_id") or "") != (task.get("resource_id") or "")
                    or not all(isinstance(t.get("shareurl"), str) and t["shareurl"].strip() for t in (saved, task))):
                continue
            task.pop("shareurl_ban", None)
            task.pop("repair_history", None)
            if task.get("startfid") == saved.get("startfid"):
                task.pop("startfid", None)
            if Config._same_download_location(saved, task):
                for field, key, record in Config._submitted_downloads(saved):
                    task.setdefault(field, {})[key] = deepcopy(record)

    def same_download_environment(original, current):
        if not all(isinstance(c.get("cookie"), (str, list)) and isinstance(c.get("plugins"), dict)
                   for c in (original, current)):
            return False
        cookies = Config.get_cookies(original.get("cookie")) or []
        other = Config.get_cookies(current.get("cookie")) or []
        aria2 = original.get("plugins", {}).get("aria2")
        return bool(cookies and isinstance(cookies[0], str) and cookies[0].strip() and other and cookies[0] == other[0]
                    and isinstance(aria2, dict) and aria2 and aria2 == current["plugins"].get("aria2"))

    def _merge_late_submissions(target, original, updated):
        # 任务启动后页面已换季。按整条记录做三方比较，不能拼接不同下载的 GID、路径或断点。
        tasks = (original, updated, target)
        if (not all(isinstance(t.get(k), str) and t[k].strip() for t in tasks
                    for k in ("taskname", "savepath", "shareurl"))
                or not all((t.get("resource_id") or "") == (original.get("resource_id") or "") for t in tasks)
                or not Config._same_download_location(*tasks)):
            return False
        before, after, live = ({(field, key): row for field, key, row in Config._submitted_downloads(task)}
                               for task in tasks)

        def related(slot):
            field, key = slot
            ids = {("fid", key)} if field in ("aria2_tracking", "aria2_pending") else {("path", key)}
            for records in (before, after, live):
                row = records.get(slot, {})
                ids.update((k, row[k]) for k in ("gid", "fid") if isinstance(row.get(k), str) and row[k])
            return ids

        # 复核可能把同一 GID 从 tracking 移到完成回执、HTTPS 或重试队列。
        # 任一端已有并发修改时跳过整个交接，避免复活已取消的任务或丢弃仍在跟踪的文件。
        blocked = set()
        for slot in before.keys() | after.keys() | live.keys():
            field, key = slot
            if before.get(slot) != target.get(field, {}).get(key):
                blocked.update(related(slot))
        changed = False
        for slot in before.keys() | after.keys():
            if before.get(slot) == after.get(slot) or not blocked.isdisjoint(related(slot)):
                continue
            field, key = slot
            if slot in after:
                target.setdefault(field, {})[key] = deepcopy(after[slot])
            else:
                del target[field][key]
                if not target[field]:
                    del target[field]
            changed = True
        return changed

    def merge_task_state(config_data, original, updated, *, run_start=None):
        matches = [task for task in config_data.get("tasklist", []) if all(
            task.get(key) == original.get(key) for key in ("taskname", "shareurl", "savepath")
        )]
        if not matches and run_start is not None and Config.same_download_environment(run_start, config_data):
            def same_path(task):
                return all(task.get(k) == original.get(k) for k in ("taskname", "savepath"))

            targets = [task for task in config_data.get("tasklist", []) if same_path(task)]
            if (len(targets) == 1 and same_path(updated)
                    and sum(map(same_path, run_start.get("tasklist", []))) == 1):
                return Config._merge_late_submissions(targets[0], original, updated)
        if (len(matches) != 1 or updated.get("taskname") != original.get("taskname")
                or not (matches[0].get("resource_id") == original.get("resource_id") == updated.get("resource_id"))):
            return False
        fields = ("shareurl", "shareurl_ban", "startfid", "repair_history", "search_aliases", "addition",
                  "pattern", "replace", "savepath", "rename_pending", *TRANSFER_STATE)
        Config._merge_changes(matches[0], {key: original[key] for key in fields if key in original},
                             {key: updated[key] for key in fields if key in updated})
        return True

    def merge_runtime_state(current, original, updated):
        originals = original.get("tasklist", [])
        groups = (originals, updated.get("tasklist", []), current.get("tasklist", []))
        for task in originals:
            identity = ("taskname", "shareurl", "savepath")
            if sum(all(other.get(key) == task.get(key) for key in identity) for other in originals) != 1:
                continue
            matches = [other for other in updated.get("tasklist", []) if all(
                other.get(key) == task.get(key) for key in identity)]
            def same_path(other):
                return other.get("taskname") == task.get("taskname") and other.get("savepath") == task.get("savepath")

            if not matches:
                # 复制订阅可能保留相同的 resource_id。只换源时先按三份配置中均唯一的片名和路径配对。
                if all(sum(map(same_path, tasks)) == 1 for tasks in groups):
                    matches = [other for other in groups[1] if same_path(other)]
                elif task.get("resource_id"):
                    # 同时迁移保存目录时，资源编号仍须在三份配置中均唯一。
                    resource_id = task["resource_id"]
                    if all(sum(other.get("resource_id") == resource_id for other in tasks) == 1 for tasks in groups):
                        matches = [other for other in groups[1] if other.get("resource_id") == resource_id]
            if len(matches) == 1:
                eligible = (sum(map(same_path, groups[1])) == 1
                            and Config.same_download_environment(original, updated))
                Config.merge_task_state(current, task, matches[0], run_start=original if eligible else None)
        Config._merge_changes(current, {"plugins": original["plugins"]} if "plugins" in original else {},
                             {"plugins": updated["plugins"]} if "plugins" in updated else {})
        return current

    def tracked_gids(tasks):
        return {record["gid"] for task in tasks for field in ("aria2_tracking", "aria2_pending_upgrades")
                if isinstance(task.get(field), dict) for record in task[field].values()
                if isinstance(record, dict) and isinstance(record.get("gid"), str) and record["gid"]}

    # 读取CK
    def get_cookies(cookie_val):
        if isinstance(cookie_val, list):
            return cookie_val
        elif cookie_val:
            if "\n" in cookie_val:
                return cookie_val.split("\n")
            else:
                return [cookie_val]
        else:
            return False

    def load_plugins(plugins_config={}, plugins_dir="plugins"):
        PLUGIN_FLAGS = os.environ.get("PLUGIN_FLAGS", "").split(",")
        plugins_available = {}
        task_plugins_config = {}
        # 获取所有模块
        sys_ext = "pyd" if platform.system() == "Windows" else "so"
        module_ext = [".py", f".{sys_ext}"]
        all_modules = [
            f.replace(ext, "")
            for f in os.listdir(plugins_dir)
            for ext in module_ext
            if f.endswith(ext)
        ]
        # 调整模块优先级
        priority_path = os.path.join(plugins_dir, "_priority.json")
        try:
            with open(priority_path, encoding="utf-8") as f:
                priority_modules = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            priority_modules = []
        if priority_modules:
            all_modules = [
                module for module in priority_modules if module in all_modules
            ] + [module for module in all_modules if module not in priority_modules]
        # 加载模块
        for module_name in all_modules:
            if f"-{module_name}" in PLUGIN_FLAGS:
                continue
            try:
                module = importlib.import_module(f"{plugins_dir}.{module_name}")
                ServerClass = getattr(module, module_name.capitalize())
                # 检查配置中是否存在该模块的配置
                if module_name in plugins_config:
                    plugin = ServerClass(**plugins_config[module_name])
                    plugins_available[module_name] = plugin
                else:
                    plugin = ServerClass()
                    plugins_config[module_name] = plugin.default_config
                # 检查插件是否支持单独任务配置
                if hasattr(plugin, "default_task_config"):
                    task_plugins_config[module_name] = plugin.default_task_config
            except (ImportError, AttributeError) as e:
                print(f"载入模块 {module_name} 失败: {e}")
        return plugins_available, plugins_config, task_plugins_config

    def breaking_change_update(config_data):
        from app.sdk.channel_search import DEFAULT_TELEGRAM_CHANNELS

        source = config_data.get("source")
        if isinstance(source, dict) and isinstance(source.get('pansou'), dict):
            from resource_search import pansou_server
            source['pansou']['server'] = pansou_server(source['pansou'])
            source['pansou'].setdefault('auto_discover', True)
        channelsearch = source.get("channelsearch") if isinstance(source, dict) else None
        if isinstance(channelsearch, dict):
            channels = channelsearch.get("telegram_channels")
            if isinstance(channels, str):
                channels = [item.lstrip("@") for item in re.split(r"[,，\s]+", channels.strip()) if item]
            # 旧默认频道已改作钱包验证，只迁移原厂名单，保留用户自定义频道。
            if channels == ["Q_dongman", "guoman4K", "kuakedongman"]:
                channelsearch["telegram_channels"] = list(DEFAULT_TELEGRAM_CHANNELS)
        discovery = config_data.setdefault("discovery", {})
        if isinstance(discovery, dict) and discovery.get("savepath") in (None, "/追更"):
            discovery["savepath"] = "/cartoon"
        plugins = config_data.get("plugins")
        aria2 = plugins.get("aria2") if isinstance(plugins, dict) else None
        if isinstance(aria2, dict) and aria2.get("dir") == "/Downloads":
            aria2["dir"] = "/downloads"
        # 🔼 Update config v0.5.x to 0.6.0
        for task in config_data.get("tasklist", []):
            if "$TASKNAME" in task.get("replace", ""):
                task["replace"] = task["replace"].replace("$TASKNAME", "{TASKNAME}")
            apply_media_rename_defaults(task)
        # One-time opt-in, without requesting backfill; later explicit opt-outs survive restarts.
        if config_data.get("download_defaults_version", 0) < 1:
            if isinstance(discovery, dict):
                discovery["auto_download"] = True
            pending = [item["task"] for item in config_data.get("pending_subscriptions", [])]
            for task in config_data.get("tasklist", []) + pending:
                task.setdefault("addition", {}).setdefault("aria2", {})["auto_download"] = True
            config_data["download_defaults_version"] = 1


class MagicRename:

    magic_regex = {
        "$TV": {
            "pattern": r".*?([Ss]\d{1,2})?(?:[第EePpXx\.\-\_\( ]{1,2}|^)(\d{1,3})(?!\d).*?\.(mp4|mkv)",
            "replace": r"\1E\2.\3",
        },
        "$BLACK_WORD": {
            "pattern": r"^(?!.*纯享)(?!.*加更)(?!.*超前企划)(?!.*训练室)(?!.*蒸蒸日上).*",
            "replace": "",
        },
    }

    magic_variable = {
        "{TASKNAME}": "",
        "{I}": 1,
        "{EXT}": [r"(?<=\.)\w+$"],
        "{CHINESE}": [r"[\u4e00-\u9fa5]{2,}"],
        "{DATE}": [
            r"(18|19|20)?\d{2}[\.\-/年]\d{1,2}[\.\-/月]\d{1,2}",
            r"(?<!\d)[12]\d{3}[01]?\d[0123]?\d",
            r"(?<!\d)[01]?\d[\.\-/月][0123]?\d",
        ],
        "{YEAR}": [r"(?<!\d)(18|19|20)\d{2}(?!\d)"],
        "{S}": [r"(?<=[Ss])\d{1,2}(?=[EeXx])", r"(?<=[Ss])\d{1,2}"],
        "{SXX}": [r"[Ss]\d{1,2}(?=[EeXx])", r"[Ss]\d{1,2}"],
        "{E}": [
            r"(?<=[Ss]\d\d[Ee])\d{1,3}",
            r"(?<=[Ee])\d{1,3}",
            r"(?<=[Ee][Pp])\d{1,3}",
            r"(?<=第)\d{1,3}(?=[集期话部篇])",
            r"(?<!\d)\d{1,3}(?=[集期话部篇])",
            r"(?!.*19)(?!.*20)(?<=[\._])\d{1,3}(?=[\._])",
            r"^\d{1,3}(?=\.\w+)",
            r"(?<!\d)\d{1,3}(?!\d)(?!$)",
        ],
        "{EXX}": [],  # 严格识别真实集号，最少补齐两位；不使用 {E} 的任意数字兜底。
        "{PART}": [
            r"(?<=[集期话部篇第])[上中下一二三四五六七八九十]",
            r"[上中下一二三四五六七八九十]",
        ],
        "{VER}": [r"[\u4e00-\u9fa5]+版"],
    }

    priority_list = [
        "上",
        "中",
        "下",
        "一",
        "二",
        "三",
        "四",
        "五",
        "六",
        "七",
        "八",
        "九",
        "十",
        "百",
        "千",
        "万",
    ]

    def __init__(self, magic_regex={}, magic_variable={}):
        self.magic_regex = {**self.magic_regex, **magic_regex}
        self.magic_variable = {**self.magic_variable, **magic_variable}
        self.dir_filename_dict = {}

    def set_taskname(self, taskname):
        """设置任务名称"""
        self.magic_variable["{TASKNAME}"] = media_title(taskname)

    def magic_regex_conv(self, pattern, replace):
        """魔法正则匹配"""
        keyword = pattern
        if keyword in self.magic_regex:
            pattern = self.magic_regex[keyword]["pattern"]
            if replace == "":
                replace = self.magic_regex[keyword]["replace"]
        return pattern, replace

    subtitle_suffix = r"(?:\.(?:zh(?:[-_](?:hans|hant|cn|tw|hk))?|chs|cht|chi|zho|en|eng|ja|jpn|ko|kor|简体|繁体|中英|简英|繁英|forced|sdh|default))+$"

    @classmethod
    def _strict_episode(cls, file_name):
        stem = _episode_stem(file_name)
        stem = re.sub(r"^\s*(?:[\[【](?:0?[1-9]|1[0-2])月(?:新番)?[\]】]\s*)+", "", stem)
        while True:
            clean = re.sub(
                r"\s*[\[【(（](?:完全无修版|无修版|未删减版|无删减版|修正版|2160p|1080p|720p|4k)[\]】)）]\s*$",
                "", stem, flags=re.I,
            )
            clean = re.sub(r"[ ._-]+(?:2160p|1080p|720p|4k)\s*$", "", clean, flags=re.I).strip()
            if clean == stem:
                break
            stem = clean
        stem = re.sub(cls.subtitle_suffix, "", stem, flags=re.I)
        if re.search(r"(?<!\d)\d{1,3}\s*[-~～]\s*\d{1,3}$", stem):
            return None
        match = re.fullmatch(
            r"(.*?)(?:(?<![A-Za-z0-9])s\d{1,2}e(\d{1,3})|(?<![A-Za-z0-9])(?:ep?|episode)[ ._-]*(\d{1,3})|第\s*(\d{1,3})\s*[集话])",
            stem, re.I,
        )
        if match:
            prefix, *numbers = match.groups()
            number = next(value for value in numbers if value is not None)
        elif re.fullmatch(r"\d{1,3}", stem):
            prefix, number = "", stem
        elif match := re.fullmatch(r"(.+?)[ ._-]+(0\d{1,2})", stem):
            prefix, number = match.groups()
        else:
            return None
        if (int(number) < 1 or re.search(r"s\d{1,2}e\d|(?<![A-Za-z])e(?:p)?\d|第\s*\d+\s*[集话]", prefix, re.I)
                or re.search(r"(?:^|[ ._-])(?:sp|ova|oad|op|ed|pv)\s*$", prefix, re.I)
                or re.search(r"(?:^|[ ._-])\d{1,3}\s*[-~～]\s*$", prefix)):
            return None
        return number

    def sub(self, pattern, replace, file_name):
        """魔法正则、变量替换"""
        if not replace:
            return file_name
        if re.fullmatch(r"\{TASKNAME\}\.S\d{2}E\{E\}\.\{EXT\}", replace):
            # 第 2 季 第 30 集中的 2 不能进入 {E} 的数字兜底。仍按模板指定的季号输出。
            stem = os.path.splitext(file_name)[0]
            marker = re.search(_RESOURCE_SEASON_PATTERN, stem, re.I)
            if marker and not re.match(r"e\d", stem[marker.end():], re.I):
                numbers = re.findall(r"第\s*(\d{1,3})\s*[集话期]|(?:s\d{1,2}|(?<![a-z]))e(?:p(?:isode)?)?[ ._-]*(\d{1,3})(?!\d)",
                                     stem, re.I)
                digits = [chinese or latin for chinese, latin in numbers]
                if not digits:
                    bare = re.fullmatch(r"[ ._-]*(\d{1,3})", _resource_release_labels(stem[marker.end():]))
                    if bare:
                        digits.append(bare[1])
                if len({int(value) for value in digits}) != 1 or not int(digits[0]):
                    return file_name
                replace = replace.replace("{E}", digits[0])
        if "{EXX}" in replace:
            episode = self._strict_episode(file_name)
            if episode is None:
                return file_name
            replace = replace.replace("{EXX}", episode.zfill(2))
        # 预处理替换变量
        for key, p_list in self.magic_variable.items():
            if key in replace:
                match = None
                # 正则类替换变量
                if p_list and isinstance(p_list, list):
                    source_name = file_name
                    if key == "{E}":
                        stem, extension = os.path.splitext(file_name)
                        stem = _strip_episode_date(stem)
                        if not stem:
                            return file_name
                        source_name = stem + extension
                        # 发布月份不是集号；只去掉明确的开头月份标签。
                        source_name = re.sub(
                            r"^\s*(?:[\[【](?:0?[1-9]|1[0-2])月(?:新番)?[\]】]\s*)+",
                            "", source_name,
                        )
                    for p in p_list:
                        match = re.search(p, source_name)
                        if match:
                            # 匹配成功，替换为匹配到的值
                            value = match.group()
                            # 日期格式处理：补全、格式化
                            if key == "{DATE}":
                                value = "".join(
                                    [char for char in value if char.isdigit()]
                                )
                                value = (
                                    str(datetime.now().year)[: (8 - len(value))] + value
                                )
                            replace = replace.replace(key, value)
                            break
                # 非正则类替换变量
                if key == "{TASKNAME}":
                    replace = replace.replace(key, self.magic_variable["{TASKNAME}"])
                elif key == "{E}" and not match:
                    return file_name
                elif key == "{SXX}" and not match:
                    replace = replace.replace(key, "S01")
                elif key == "{I}":
                    continue
                else:
                    # 清理未匹配的 magic_variable key
                    replace = replace.replace(key, "")
        if pattern and replace:
            file_name = re.sub(pattern, replace, file_name)
        else:
            file_name = replace
        return file_name

    @staticmethod
    def ambiguous_number(replace, name, ambiguous):
        stem = os.path.splitext(name)[0]
        return ("{E}" in replace or "{EXX}" in replace) and (stem in ambiguous or bool(re.fullmatch(r"\d{4,}", stem)))

    def media_name(self, pattern, replace, file_name):
        """保留媒体类型和安全文件名；不适用的字幕规则保留原名。"""
        original = {"file_name": file_name, "dir": False}
        if not is_media_file(original):
            return file_name
        try:
            pattern, replace = self.magic_regex_conv(pattern, replace)
            if pattern and not re.search(pattern, file_name):
                return file_name
            renamed = self.sub(pattern, replace, file_name)
        except (re.error, IndexError):
            return file_name
        if not is_video_file(original) and renamed != file_name:
            if suffix := re.search(self.subtitle_suffix, os.path.splitext(file_name)[0], re.I):
                stem, extension = os.path.splitext(renamed)
                if not stem.casefold().endswith(suffix.group().casefold()):
                    renamed = stem + suffix.group() + extension
        if (not renamed or renamed != renamed.strip() or renamed.endswith(".")
                or ".." in renamed or re.search(r'[\\/:*?"<>|]', renamed)
                or any(unicodedata.category(char).startswith("C") for char in renamed)):
            return file_name
        result = {"file_name": renamed, "dir": False}
        if not is_media_file(result) or is_video_file(result) != is_video_file(original):
            return file_name
        return renamed

    def _custom_sort_key(self, name):
        """自定义排序键"""
        for i, keyword in enumerate(self.priority_list):
            if keyword in name:
                name = name.replace(keyword, f"_{i:02d}_")  # 替换为数字，方便排序
        return name

    def sort_file_list(self, file_list, dir_filename_dict={}):
        """文件列表统一排序，给{I+}赋值"""
        filename_list = [
            # 强制加入`文件修改时间`字段供排序，效果：1无可排序字符时则按修改时间排序，2和目录已有文件重名时始终在其后
            f"{f['file_name_re']}_{f['updated_at']}"
            for f in file_list
            if f.get("file_name_re") and not f["dir"]
        ]
        # print(f"filename_list_before: {filename_list}")
        dir_filename_dict = dir_filename_dict or self.dir_filename_dict
        # print(f"dir_filename_list: {dir_filename_list}")
        # 合并目录文件列表
        filename_list = list(set(filename_list) | set(dir_filename_dict.values()))
        filename_list = natsorted(filename_list, key=self._custom_sort_key)
        filename_index = {}
        for name in filename_list:
            if name in dir_filename_dict.values():
                continue
            i = filename_list.index(name) + 1
            while i in dir_filename_dict.keys():
                i += 1
            dir_filename_dict[i] = name
            filename_index[name] = i
        for file in file_list:
            if file.get("file_name_re"):
                if match := re.search(r"\{I+\}", file["file_name_re"]):
                    i = filename_index.get(
                        f"{file['file_name_re']}_{file['updated_at']}", 0
                    )
                    file["file_name_re"] = re.sub(
                        match.group(),
                        str(i).zfill(match.group().count("I")),
                        file["file_name_re"],
                    )

    def set_dir_file_list(self, file_list, replace):
        """设置目录文件列表"""
        self.dir_filename_dict = {}
        filename_list = [f["file_name"] for f in file_list if not f["dir"]]
        filename_list.sort()
        if not filename_list:
            return
        if match := re.search(r"\{I+\}", replace):
            # 由替换式转换匹配式
            magic_i = match.group()
            pattern_i = r"\d" * magic_i.count("I")
            pattern = replace.replace(match.group(), "🔢")
            for key, _ in self.magic_variable.items():
                if key in pattern:
                    pattern = pattern.replace(key, "🔣")
            pattern = re.sub(r"\\[0-9]+", "🔣", pattern)  # \1 \2 \3
            pattern = f"({re.escape(pattern).replace('🔣', '.*?').replace('🔢', f')({pattern_i})(')})"
            # print(f"pattern: {pattern}")
            # 获取起始编号
            if match := re.match(pattern, filename_list[-1]):
                self.magic_variable["{I}"] = int(match.group(2))
            # 目录文件列表
            for filename in filename_list:
                if match := re.match(pattern, filename):
                    self.dir_filename_dict[int(match.group(2))] = (
                        match.group(1) + magic_i + match.group(3)
                    )
            # print(f"filename_list: {self.filename_list}")

    def is_exists(self, filename, filename_list, ignore_ext=False):
        """判断文件是否存在，处理忽略扩展名"""
        # print(f"filename: {filename} filename_list: {filename_list}")
        if ignore_ext:
            filename = os.path.splitext(filename)[0]
            filename_list = [os.path.splitext(f)[0] for f in filename_list]
        # {I+} 模式，用I通配数字序号
        if match := re.search(r"\{I+\}", filename):
            magic_i = match.group()
            pattern_i = r"\d" * magic_i.count("I")
            pattern = re.escape(filename).replace(re.escape(magic_i), pattern_i)
            for filename in filename_list:
                if re.match(pattern, filename):
                    return filename
            return None
        else:
            return filename if filename in filename_list else None


class Quark:
    BASE_URL = "https://drive-pc.quark.cn"
    BASE_URL_APP = "https://drive-m.quark.cn"
    USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"

    def __init__(self, cookie="", index=0):
        self.cookie = cookie.strip()
        self.resource_history_path = None
        self.search_health_path = None
        self.index = index + 1
        self.is_active = False
        self.nickname = ""
        self.mparam = self._match_mparam_form_cookie(cookie)
        self.savepath_fid = {"/": "0"}

    def _match_mparam_form_cookie(self, cookie):
        mparam = {}
        kps_match = re.search(r"(?<!\w)kps=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        sign_match = re.search(r"(?<!\w)sign=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        vcode_match = re.search(r"(?<!\w)vcode=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        if kps_match and sign_match and vcode_match:
            mparam = {
                "kps": kps_match.group(1).replace("%25", "%"),
                "sign": sign_match.group(1).replace("%25", "%"),
                "vcode": vcode_match.group(1).replace("%25", "%"),
            }
        return mparam

    def _send_request(self, method, url, **kwargs):
        headers = {
            "cookie": self.cookie,
            "content-type": "application/json",
            "user-agent": self.USER_AGENT,
        }
        if "headers" in kwargs:
            headers = kwargs["headers"]
            del kwargs["headers"]
        if self.mparam and "share" in url and self.BASE_URL in url:
            url = url.replace(self.BASE_URL, self.BASE_URL_APP)
            kwargs["params"].update(
                {
                    "device_model": "M2011K2C",
                    "entry": "default_clouddrive",
                    "_t_group": "0%3A_s_vp%3A1",
                    "dmn": "Mi%2B11",
                    "fr": "android",
                    "pf": "3300",
                    "bi": "35937",
                    "ve": "7.4.5.680",
                    "ss": "411x875",
                    "mi": "M2011K2C",
                    "nt": "5",
                    "nw": "0",
                    "kt": "4",
                    "pr": "ucpro",
                    "sv": "release",
                    "dt": "phone",
                    "data_from": "ucapi",
                    "kps": self.mparam.get("kps"),
                    "sign": self.mparam.get("sign"),
                    "vcode": self.mparam.get("vcode"),
                    "app": "clouddrive",
                    "kkkk": "1",
                }
            )
            del headers["cookie"]
        try:
            kwargs.setdefault("timeout", (5, 15))
            response = requests.request(method, url, headers=headers, **kwargs)
            # print(f"{response.text}")
            # response.raise_for_status()  # 检查请求是否成功，但返回非200也会抛出异常
            return response
        except Exception as e:
            print(f"_send_request error: {type(e).__name__}")
            fake_response = requests.Response()
            fake_response.status_code = 500
            fake_response._content = (
                b'{"status": 500, "code": 1, "message": "request error"}'
            )
            return fake_response

    def init(self):
        account_info = self.get_account_info()
        if account_info:
            self.is_active = True
            self.nickname = account_info["nickname"]
            return account_info
        else:
            return False

    def get_account_info(self):
        url = "https://pan.quark.cn/account/info"
        querystring = {"fr": "pc", "platform": "pc"}
        response = self._send_request("GET", url, params=querystring).json()
        if response.get("data"):
            return response["data"]
        else:
            return False

    def get_growth_info(self):
        url = f"{self.BASE_URL_APP}/1/clouddrive/capacity/growth/info"
        querystring = {
            "pr": "ucpro",
            "fr": "android",
            "kps": self.mparam.get("kps"),
            "sign": self.mparam.get("sign"),
            "vcode": self.mparam.get("vcode"),
        }
        headers = {
            "content-type": "application/json",
        }
        response = self._send_request(
            "GET", url, headers=headers, params=querystring
        ).json()
        if response.get("data"):
            return response["data"]
        else:
            return False

    def get_growth_sign(self):
        url = f"{self.BASE_URL_APP}/1/clouddrive/capacity/growth/sign"
        querystring = {
            "pr": "ucpro",
            "fr": "android",
            "kps": self.mparam.get("kps"),
            "sign": self.mparam.get("sign"),
            "vcode": self.mparam.get("vcode"),
        }
        payload = {
            "sign_cyclic": True,
        }
        headers = {
            "content-type": "application/json",
        }
        response = self._send_request(
            "POST", url, json=payload, headers=headers, params=querystring
        ).json()
        if response.get("data"):
            return True, response["data"]["sign_daily_reward"]
        else:
            return False, response["message"]

    # 可验证资源是否失效
    def get_stoken(self, pwd_id, passcode=""):
        url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/token"
        querystring = {"pr": "ucpro", "fr": "pc"}
        payload = {"pwd_id": pwd_id, "passcode": passcode}
        http = self._send_request(
            "POST", url, json=payload, params=querystring, timeout=(5, 15)
        )
        try:
            response = http.json()
        except ValueError:
            response = None
        if not isinstance(response, dict):
            response = {"status": 503, "code": 1, "message": "invalid response"}
        if response.get("data") is not None and not isinstance(response["data"], dict):
            response = {**response, "data": None}
        if type(http.status_code) is int:
            response["http_status"] = http.status_code
            if http.status_code >= 400:
                response["status"] = http.status_code
        return response

    def get_detail(
        self, pwd_id, stoken, pdir_fid, _fetch_share=0, fetch_share_full_path=0,
        max_pages=None,
    ):
        temporary_error = {"code": 1, "status": 503, "message": "分享服务暂不可用或返回格式异常，请稍后重试"}
        list_merge = []
        share_info = None
        full_path = None
        complete = False
        page = 1
        while True:
            url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/detail"
            querystring = {
                "pr": "ucpro",
                "fr": "pc",
                "pwd_id": pwd_id,
                "stoken": stoken,
                "pdir_fid": pdir_fid,
                "force": "0",
                "_page": page,
                "_size": "50",
                "_fetch_banner": "0",
                "_fetch_share": _fetch_share,
                "_fetch_total": "1",
                "_sort": "file_type:asc,updated_at:desc",
                "ver": "2",
                "fetch_share_full_path": fetch_share_full_path,
            }
            try:
                http = self._send_request(
                    "GET", url, params=querystring, timeout=(5, 15)
                )
                if http.status_code in (401, 403, 429):
                    return {"code": 1, "status": http.status_code}
                response = http.json()
            except (requests.RequestException, ValueError) as exc:
                print(f"读取分享暂时失败：{type(exc).__name__}")
                return temporary_error
            if not isinstance(response, dict) or "code" not in response:
                return temporary_error
            if str(response.get("status", "")).startswith("5"):
                return temporary_error
            if response["code"] != 0:
                return response
            data = response.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("list"), list):
                return temporary_error
            files = data["list"]
            if page == 1:
                share_info = data.get("share")
                full_path = data.get("full_path")
            if any(not isinstance(item, dict) or not isinstance(item.get("file_name"), str)
                   or "fid" not in item or not isinstance(item.get("dir"), bool) for item in files):
                return temporary_error
            if files:
                metadata = response.get("metadata")
                total = metadata.get("_total") if isinstance(metadata, dict) else None
                if type(total) is not int or total < 0:
                    return temporary_error
                list_merge += files
                page += 1
            else:
                complete = True
                break
            if len(list_merge) >= total or (max_pages and page > max_pages):
                complete = len(list_merge) >= total
                if len(list_merge) < total:
                    response["data"]["truncated"] = True
                break
        response["data"]["list"] = list_merge
        response["data"]["listing_complete"] = complete
        if isinstance(share_info, dict):
            response["data"]["share"] = share_info
        if isinstance(full_path, list):
            response["data"]["full_path"] = full_path
        return response

    def get_fids(self, file_paths):
        fids = []
        while True:
            url = f"{self.BASE_URL}/1/clouddrive/file/info/path_list"
            querystring = {"pr": "ucpro", "fr": "pc"}
            payload = {"file_path": file_paths[:50], "namespace": "0"}
            response = self._send_request(
                "POST", url, json=payload, params=querystring
            ).json()
            if response["code"] == 0:
                fids += response["data"]
                file_paths = file_paths[50:]
            else:
                print(f"获取目录ID：失败, {response['message']}")
                break
            if len(file_paths) == 0:
                break
        return fids

    def _read_dir_page(self, params):
        """只返回完整的单页或固定错误分类，禁止将服务端正文带进日志。"""
        http_status = None
        try:
            http = self._send_request("GET", f"{self.BASE_URL}/1/clouddrive/file/sort", params=params)
            http_status = getattr(http, "status_code", None)
            response = http.json()
        except ValueError:
            response = {}
        except requests.RequestException:
            return None, "网络请求异常", True
        if not isinstance(response, dict):
            response = {}
        status, code = response.get("status", 200), response.get("code")
        statuses = [n for n in (http_status, status) if type(n) is int]
        if type(code) is int and code == 0 and status == 200 and all(n == 200 for n in statuses):
            return response, "", False
        message = str(response.get("message", "")).lower()
        retry = False
        if any(n in (401, 403) for n in statuses) or re.search(r"登录|登陆|认证|权限|login|auth", message):
            reason = "登录失效或权限不足"
        elif 429 in statuses or re.search(r"限流|频繁|验证码|风控|captcha|too many", message):
            reason = "访问受限"
        elif any(400 <= n < 500 and n != 408 for n in statuses):
            reason = "目录请求被拒绝"
        elif 408 in statuses or message == "request error":
            reason, retry = "网络请求异常", True
        elif any(500 <= n < 600 for n in statuses):
            reason, retry = "网盘服务暂不可用", True
        elif type(code) is int and code != 0:
            reason = "目录接口拒绝请求"
        else:
            reason, retry = "响应格式异常", True
        codes = [f"{label}={n}" for label, n in (("HTTP", http_status), ("状态", response.get("status")), ("错误码", code))
                 if type(n) is int and abs(n) < 10**8]
        return None, reason + ("（" + "，".join(codes) + "）" if codes else ""), retry

    def ls_dir(self, pdir_fid, **kwargs):
        # 只重试读取操作。单页最多重试两次，限制整次扫描的额外请求数。
        page_size, retries_left, restarted = 50, 4, False
        list_merge, seen, expected, page = [], set(), None, 1

        def incomplete(reason):
            print(f"网盘目录读取未完成：第 {page} 页，{reason}")
            return {"code": 1, "status": 503, "message": "网盘目录读取不完整"}

        while True:
            querystring = {
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "pdir_fid": pdir_fid,
                "_page": page,
                "_size": str(page_size),
                "_fetch_total": "1",
                "_fetch_sub_dirs": "0",
                "_sort": "file_type:asc,updated_at:desc",
                "_fetch_full_path": kwargs.get("fetch_full_path", 0),
                "fetch_all_file": 1,  # 跟随Web端，作用未知
                "fetch_risk_file_name": 1,  # 如无此参数，违规文件名会被变 ***
            }
            retries = 0
            while True:
                response, reason, retry = self._read_dir_page(querystring)
                if response is not None:
                    break
                if not retry or retries >= 2 or not retries_left:
                    return incomplete(reason)
                print(f"网盘目录第 {page} 页：{reason}，重试本页 {retries + 1}/2")
                time.sleep(0.5 * 2 ** retries)
                retries += 1
                retries_left -= 1
            data, metadata = response.get("data"), response.get("metadata")
            files = data.get("list") if isinstance(data, dict) else None
            total = metadata.get("_total") if isinstance(metadata, dict) else None
            if (not isinstance(files, list) or type(total) is not int or total < 0
                    or data.get("truncated") or data.get("listing_complete") is False):
                return incomplete("目录列表或总数异常")
            if expected is not None and expected != total:
                reason = "翻页时目录总数变化"
            elif len(list_merge) + len(files) > total or (not files and total):
                reason = "实际条目数与总数不符"
            else:
                for entry in files:
                    fid = entry.get("fid") if isinstance(entry, dict) else None
                    if type(fid) not in (str, int) or not fid:
                        return incomplete("目录条目标识异常")
                    if str(fid) in seen:
                        reason = "目录条目重复"
                        break
                    seen.add(str(fid))
            if reason:
                # 按修改时间排序时，目录在翻页期间变化会令条目错位，不能拼接两轮结果。
                if not restarted and max(expected or 0, total) > page_size:
                    print(f"网盘目录第 {page} 页：{reason}，丢弃本轮结果并从首页重读一次")
                    restarted = True
                    list_merge, seen, expected, page = [], set(), None, 1
                    time.sleep(0.5)
                    continue
                return incomplete(reason)
            expected = total
            list_merge.extend(files)
            if len(list_merge) == total:
                break
            page += 1
        response["data"]["list"] = list_merge
        return response

    def save_file(self, fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken):
        url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/save"
        querystring = {
            "pr": "ucpro",
            "fr": "pc",
            "uc_param_str": "",
            "app": "clouddrive",
            "__dt": int(random.uniform(1, 5) * 60 * 1000),
            "__t": datetime.now().timestamp(),
        }
        payload = {
            "fid_list": fid_list,
            "fid_token_list": fid_token_list,
            "to_pdir_fid": to_pdir_fid,
            "pwd_id": pwd_id,
            "stoken": stoken,
            "pdir_fid": "0",
            "scene": "link",
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def query_task(self, task_id):
        deadline = time.monotonic() + 120
        # 解压插件将 code=1 视为仍在处理，查询失败必须返回终止状态。
        failure = {"status": 503, "code": 503, "message": "夸克任务查询失败"}
        for retry_index in range(240):
            url = f"{self.BASE_URL}/1/clouddrive/task"
            querystring = {
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "task_id": task_id,
                "retry_index": retry_index,
                "__dt": int(random.uniform(1, 5) * 60 * 1000),
                "__t": datetime.now().timestamp(),
            }
            try:
                response = self._send_request("GET", url, params=querystring).json()
            except (requests.RequestException, ValueError):
                response = None
            if not isinstance(response, dict):
                return failure
            if response.get("status") != 200 or response.get("code") != 0:
                return response if response.get("code") not in (0, 1, None) else failure
            data = response.get("data")
            if not isinstance(data, dict) or data.get("status") not in (0, 1, 2):
                return failure
            if data["status"] == 2:
                if retry_index > 0:
                    print()
                return response
            if time.monotonic() >= deadline:
                break
            if retry_index == 0:
                print(f"正在等待[{data.get('task_title', '夸克任务')}]执行结果", end="", flush=True)
            else:
                print(".", end="", flush=True)
            time.sleep(0.5)
        print("夸克任务查询超时，结果尚未确认")
        return {"status": 504, "code": 504, "message": "夸克任务查询超时"}

    def download(self, fids):
        url = f"{self.BASE_URL}/1/clouddrive/file/download"
        querystring = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        payload = {"fids": fids}
        response = self._send_request("POST", url, json=payload, params=querystring)
        set_cookie = response.cookies.get_dict()
        cookie_str = "; ".join([f"{key}={value}" for key, value in set_cookie.items()])
        return response.json(), cookie_str

    def mkdir(self, dir_path):
        url = f"{self.BASE_URL}/1/clouddrive/file"
        querystring = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        payload = {
            "pdir_fid": "0",
            "file_name": "",
            "dir_path": dir_path,
            "dir_init_lock": False,
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def rename(self, fid, file_name):
        url = f"{self.BASE_URL}/1/clouddrive/file/rename"
        querystring = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        payload = {"fid": fid, "file_name": file_name}
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def delete(self, filelist):
        url = f"{self.BASE_URL}/1/clouddrive/file/delete"
        querystring = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        payload = {"action_type": 2, "filelist": filelist, "exclude_fids": []}
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def recycle_list(self, page=1, size=30):
        url = f"{self.BASE_URL}/1/clouddrive/file/recycle/list"
        querystring = {
            "_page": page,
            "_size": size,
            "pr": "ucpro",
            "fr": "pc",
            "uc_param_str": "",
        }
        response = self._send_request("GET", url, params=querystring).json()
        return response["data"]["list"]

    def recycle_remove(self, record_list):
        url = f"{self.BASE_URL}/1/clouddrive/file/recycle/remove"
        querystring = {"uc_param_str": "", "fr": "pc", "pr": "ucpro"}
        payload = {
            "select_mode": 2,
            "record_list": record_list,
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def unarchive(self, fid, to_pdir_fid):
        url = f"{self.BASE_URL}/1/clouddrive/archive/unarchive"
        querystring = {"uc_param_str": "", "fr": "pc", "pr": "ucpro"}
        payload = {
            "fid": fid,
            "to_pdir_fid": to_pdir_fid,
            "conflict_mode": 3,
            "suffix_type": 0,
            "pwd": "",
            "select_mode": 0,
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def move_files(self, fids, to_pdir_fid):
        url = f"{self.BASE_URL}/1/clouddrive/file/move"
        querystring = {"uc_param_str": "", "fr": "pc", "pr": "ucpro"}
        payload = {
            "filelist": fids,
            "to_pdir_fid": to_pdir_fid,
            "exclude_fids": [],
            "action_type": 1,
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    # ↑ 请求函数
    # ↓ 操作函数

    def extract_url(self, url):
        # pwd_id
        match_id = re.search(r"/s/(\w+)", url)
        pwd_id = match_id.group(1) if match_id else None
        # passcode
        match_pwd = re.search(r"pwd=(\w+)", url)
        passcode = match_pwd.group(1) if match_pwd else ""
        # path: fid-name
        # Legacy 20250905
        paths = []
        matches = re.findall(r"/(\w{32})-?([^/]+)?", url)
        for match in matches:
            fid = match[0]
            name = urllib.parse.unquote(match[1]).replace("*101", "-")
            paths.append({"fid": fid, "name": name})
        pdir_fid = paths[-1]["fid"] if matches else 0
        return pwd_id, passcode, pdir_fid, paths

    def update_savepath_fid(self, tasklist):
        dir_paths = [
            re.sub(r"/{2,}", "/", f"/{item['savepath']}")
            for item in tasklist
            if not item.get("enddate")
            or (
                datetime.now().date()
                <= datetime.strptime(item["enddate"], "%Y-%m-%d").date()
            )
        ]
        if not dir_paths:
            return False
        dir_paths_exist_arr = self.get_fids(dir_paths)
        dir_paths_exist = [item["file_path"] for item in dir_paths_exist_arr]
        # 比较创建不存在的
        dir_paths_unexist = list(set(dir_paths) - set(dir_paths_exist) - set(["/"]))
        for dir_path in dir_paths_unexist:
            mkdir_return = self.mkdir(dir_path)
            if mkdir_return["code"] == 0:
                new_dir = mkdir_return["data"]
                dir_paths_exist_arr.append(
                    {"file_path": dir_path, "fid": new_dir["fid"]}
                )
                print(f"创建文件夹：{dir_path}")
            else:
                print(f"创建文件夹：{dir_path} 失败, {mkdir_return['message']}")
        # 储存目标目录的fid
        for dir_path in dir_paths_exist_arr:
            self.savepath_fid[dir_path["file_path"]] = dir_path["fid"]
        # print(dir_paths_exist_arr)

    def do_save_check(self, shareurl, savepath):
        try:
            pwd_id, passcode, pdir_fid, _ = self.extract_url(shareurl)
            stoken = self.get_stoken(pwd_id, passcode)["data"]["stoken"]
            share_file_list = self.get_detail(pwd_id, stoken, pdir_fid)["data"]["list"]
            share_file_list = [item for item in share_file_list if is_media_file(item)]
            if not any(is_video_file(item) for item in share_file_list):
                print("转存测试已跳过：当前目录没有可转存的视频")
                return False
            fid_list = [item["fid"] for item in share_file_list]
            fid_token_list = [item["share_fid_token"] for item in share_file_list]
            get_fids = self.get_fids([savepath])
            to_pdir_fid = (
                get_fids[0]["fid"] if get_fids else self.mkdir(savepath)["data"]["fid"]
            )
            save_file = self.save_file(
                fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken
            )
            print(f"转存文件: {save_file}")
            if save_file["code"] == 0:
                task_id = save_file["data"]["task_id"]
                query_task = self.query_task(task_id)
                print(f"查询转存: {query_task}")
                if query_task["code"] == 0:
                    del_list = query_task["data"]["save_as"]["save_as_top_fids"]
                    if del_list:
                        delete_return = self.delete(del_list)
                        print(f"删除转存: {delete_return}")
                        recycle_list = self.recycle_list()
                        record_id_list = [
                            item["record_id"]
                            for item in recycle_list
                            if item["fid"] in del_list
                        ]
                        recycle_remove = self.recycle_remove(record_id_list)
                        print(f"清理转存: {recycle_remove}")
                        print(f"✅ 转存测试成功")
                        return True
            print(f"❌ 转存测试失败: 中断")
            return False
        except Exception as e:
            print(f"❌ 转存测试失败: {str(e)}")
            traceback.print_exc()

    def verify_resource_link(self, task, shareurl):
        from app.sdk.common import normalize_share_url

        normalized = normalize_share_url(shareurl) if isinstance(shareurl, str) and len(shareurl) <= 4096 else ""
        if not normalized or not task.get("taskname", "").strip():
            return {"success": False, "candidate": None, "code": "invalid_link",
                    "error": "请填写有效的夸克分享链接和作品名称"}
        aliases = task.get("search_aliases", [])
        aliases = [value.strip() for value in aliases if isinstance(value, str) and value.strip() and len(value) <= 200][:8] if isinstance(aliases, list) else []
        return self._find_verified_resource(
            task, [{"taskname": task["taskname"], "shareurl": normalized}], set(), aliases,
            max_checked=1, verify_index_title=False,
        )

    def find_valid_resource(self, task, config, required_episodes=None, exclude_candidates=None, latest=False):
        from resource_search import search_resources, search_web_resources, search_telegram_resources, search_error_reason, candidate_timestamp

        title = _resource_match_title(task)
        if not title:
            return {"success": False, "candidate": None, "code": "no_results", "error": "缺少资源名称"}
        report_progress("search", task=task["taskname"], source="最新资源查询" if latest else "历史资源记录", query=title)
        aliases = task.get("search_aliases", [])
        aliases = list(dict.fromkeys(alias.strip() for alias in aliases
                                    if isinstance(alias, str) and alias.strip() and len(alias) <= 200))[:8] if isinstance(aliases, list) else []
        queries = _resource_search_queries(title, aliases)
        old_id = self.extract_url(task.get("shareurl", ""))[0]
        seen = {old_id} | {
            entry.get("from_id") for entry in task.get("repair_history", [])
            if isinstance(entry, dict)
        }
        if latest:
            seen = set()  # A freshly indexed current/previous share may still be the newest valid result.
        visited = set(exclude_candidates or ())
        repair_context = {}
        history = [item for item in Config.resource_history(self.resource_history_path)
                   if resource_titles_match(title, item.get("taskname", ""), allow_missing_year=True, aliases=aliases)
                   and _has_title_evidence(task, item, aliases)]
        history_result = None
        if history:
            # 已保存的同名同季作品别名用于复验，避免目录服务暂时丢失别名时误拒旧分享。
            for item in history:
                names = item.get("search_aliases", [])
                if isinstance(names, list):
                    aliases.extend(value.strip() for value in names
                                   if isinstance(value, str) and value.strip() and len(value) <= 200)
            aliases = list(dict.fromkeys(aliases))[:8]
            task = dict(task, search_aliases=aliases)
            queries = _resource_search_queries(title, aliases)
            if not latest:
                history_result = self._find_described_video_resource(
                    task, history, seen, aliases, visited, 5, required_episodes, from_history=True)
                if history_result["success"]:
                    print("已从本地资源记录重新验证到可用分享")
                    return history_result
        attempted, source_errors = [], []
        failed_sources = set()
        failed_web_engines = set()
        index_deadline = 0
        interrupted = False

        def record_error(source, message):
            source = source if isinstance(source, str) and re.fullmatch(r"[\w @-]{1,40}", source) else "搜索源"
            error = {"source": source, "message": search_error_reason(message)}
            if error not in source_errors:
                source_errors.append(error)

        def search_candidates(words, web=False):
            nonlocal interrupted
            consecutive_errors = 0
            deferred = []
            for query in words:
                if not web and time.monotonic() >= index_deadline:
                    interrupted = True
                    break
                attempted.append(("web" if web else "index", query))
                report_progress("search", task=task["taskname"], source="网页搜索" if web else "网盘索引", query=query)
                try:
                    result = search_web_resources(query, config, refresh=latest, failed_engines=failed_web_engines,
                                                  health_path=self.search_health_path, include_archive=False) if web else search_resources(
                        query, config, refresh=latest, include_web=False, failed_sources=failed_sources,
                        health_path=self.search_health_path, preserve_titles=True
                    )
                except (requests.RequestException, ValueError, TypeError) as exc:
                    record_error("网页搜索" if web else "索引搜索", type(exc).__name__)
                    consecutive_errors += 1
                    if not web and consecutive_errors == 2:
                        interrupted = True
                        break
                    continue
                errors = result.get("errors") or []
                for error in errors:
                    if isinstance(error, dict):
                        record_error(error.get("source"), error.get("message"))
                if not result.get("success"):
                    if not errors:
                        record_error("网页搜索" if web else "索引搜索", result.get("message", ""))
                    consecutive_errors += 1
                    if not web and consecutive_errors == 2:
                        interrupted = True
                        break
                    continue
                consecutive_errors = 0
                entries = result.get("data", [])
                # Different providers can attach different headings to one share. Keep the relevant evidence before the per-query cap.
                if len(entries) > 50:
                    matches = (row for row in entries if isinstance(row, dict) and resource_description_matches(task, row, aliases))
                    entries = list(islice(matches, 50)) or entries[:1]
                checked_before = len(visited)
                for index, candidate in enumerate(entries[:50]):
                    # 已返回的结果继续验证；截止线只阻止发起下一轮查询。
                    yield candidate
                    if required_episodes and len(visited) - checked_before >= 2:
                        deferred.extend(entries[index + 1:50])
                        break  # 先给其他译名机会，再用剩余名额验证本次余下候选。
            yield from deferred

        title_queries = _resource_search_queries(title, [])
        web_queries = title_queries[:1]
        # Some web indexes distinguish 第3季 from 第三季 even for the same work.
        if re.search(r"[\u4e00-\u9fff]", _resource_title_parts(title)[0]):
            chinese_season = next((word for word in title_queries[1:]
                                   if re.search(r"第[零一二三四五六七八九十]+季", word)), None)
            if chinese_season:
                web_queries.append(chinese_season)
        for alias in aliases:
            if re.search(r"[\u4e00-\u9fff]", alias) and not re.search(r"[\u3040-\u30ff]", alias):
                words = _resource_search_queries(alias, [])
                if words and words[0] not in web_queries:
                    web_queries.append(words[0])
                    break
        web_queries = web_queries[:2]
        if required_episodes:
            episode = min(required_episodes)
            # 先找最早的缺集，再查整季合集；其他缺集仍从同一候选中一并补齐。
            focused = [f"{word} {episode:02d}" for word in web_queries]
            queries = list(dict.fromkeys(focused + web_queries
                                        + [f"{word} 第{episode}集" for word in web_queries] + queries))
            # 网页通常收录整季帖子，先用片名找到合集，再在真实文件中筛选缺集。
            web_queries = list(dict.fromkeys(web_queries + focused))
        failures = [history_result] if history_result else []
        latest_candidates = []
        if str(((config.get("source") or {}).get("telegram_web") or {}).get("enable", False)).lower() == "true":
            archive_deadline = time.monotonic() + 75

            def archive_candidates():
                nonlocal interrupted, archive_deadline
                active_queries = list(web_queries)
                refreshed_queries = set()
                seasons = _resource_title_parts(title)[1] | _resource_rename_seasons(task)
                season = next(iter(seasons)) if len(seasons) == 1 else None
                season_hint = {"target_season": season} if season is not None and 0 <= season <= 99 else {}
                retried_wait = False
                extended = False
                checked_start = len(visited)
                # Filtered introductions do not consume the 24-share verification allowance.
                for page in range(40):
                    if not active_queries or time.monotonic() >= archive_deadline:
                        interrupted = bool(active_queries)
                        return
                    allowance = 24 - (len(visited) - checked_start)
                    if allowance <= 0:
                        interrupted = True
                        print("Telegram归档：本轮已校验 24 条分享；其余候选保留到下次继续查询")
                        return
                    query = active_queries.pop(0)
                    attempted.append(("telegram", query))
                    response = search_telegram_resources(query, config, health_path=self.search_health_path,
                                                         limit=40 if latest else min(6, allowance), deadline=archive_deadline,
                                                         **season_hint,
                                                         **({"refresh": True} if latest and query not in refreshed_queries else {}))
                    refreshed_queries.add(query)
                    rows = response.get("data", [])
                    matched = sum(isinstance(row, dict) and resource_description_matches(task, row, aliases) for row in rows)
                    checked_before = len(visited)
                    yield from rows
                    if latest:
                        print(f"Telegram归档：本批标题匹配 {matched}/{len(rows)} 条，汇总后按帖子发布或编辑时间验证")
                    else:
                        print(f"Telegram归档：本批标题匹配 {matched}/{len(rows)} 条，新增校验 {len(visited) - checked_before} 条分享；重复或已排除的候选不重复校验")
                    wait = response.get("retry_after", 0)
                    code = response.get("code")
                    remaining = archive_deadline - time.monotonic()
                    if (latest and not extended and response.get("partial") and code in (None, "BUDGET_EXHAUSTED")
                            and 0 < response.get("pending_buttons", 0) <= 2 and remaining < 5 and page + 1 < 40):
                        # Give the last bot replies one bounded window without restarting the search.
                        archive_deadline += 20
                        extended = True
                        print("Telegram归档：还有少量资源按钮待处理，最多再等 20 秒")
                    resume_batch = (code == "BUDGET_EXHAUSTED" and response.get("partial") and page + 1 < 40
                                    and time.monotonic() + 2 < archive_deadline)
                    retry_now = (response.get("code") == "FLOOD_WAIT" and not retried_wait and 0 < wait <= 10
                                 and page + 1 < 40 and time.monotonic() + wait + 2 < archive_deadline)
                    for error in response.get("errors", []):
                        if not (retry_now or resume_batch) or error.get("source") != "Telegram归档":
                            record_error(error.get("source"), error.get("message"))
                    if resume_batch:
                        print("Telegram归档：单批读取超时，从上一批的位置续查")
                        active_queries.append(query)
                        continue
                    if retry_now:
                        print(f"Telegram归档：等待 {wait} 秒冷却后继续当前查询")
                        time.sleep(wait)
                        retried_wait = True
                        active_queries.insert(0, query)
                        continue
                    if response.get("partial") and response.get("success") and not response.get("code"):
                        active_queries.append(query)
                    if response.get("code") or not response.get("success"):
                        interrupted = True
                        return
                if active_queries:
                    interrupted = True
                    print("Telegram归档：本轮候选筛选达到 40 批，未读取的候选将在下次运行继续查询")

            if latest:
                latest_candidates.extend(row for row in archive_candidates()
                                         if isinstance(row, dict) and resource_description_matches(task, row, aliases))
            else:
                archive_result = self._find_verified_resource(
                    task, archive_candidates(), seen, aliases, visited=visited, max_checked=24,
                    verify_index_title=False, required_episodes=required_episodes, repair_context=repair_context,
                    description_only=True)
                if archive_result["success"]:
                    print("已从 Telegram归档 验证到可用分享")
                    return archive_result
                failures.append(archive_result)
                print("Telegram归档：本轮候选未通过夸克文件验证，继续查询其他来源")
        else:
            print("Telegram归档：未启用，跳过归档搜索")
        index_deadline = time.monotonic() + 60
        for web, words in ((False, queries), (True, web_queries)):
            try:
                if latest:
                    latest_candidates.extend(search_candidates(words, web))
                    continue
                result = self._find_verified_resource(task, search_candidates(words, web), seen, aliases,
                                                      visited=visited, max_checked=(8 if web else 12) if required_episodes else (3 if web else 5),
                                                      verify_index_title=not web, required_episodes=required_episodes,
                                                      repair_context=repair_context, description_only=True)
            except (requests.RequestException, ValueError, TypeError) as exc:
                record_error("网页搜索" if web else "索引搜索", type(exc).__name__)
                result = {"success": False, "candidate": None, "code": "unavailable",
                          "error": "搜索源暂不可用，请检查搜索配置或稍后重试"}
            if result["success"]:
                return result
            failures.append(result)
            if not web:
                print("索引未找到可验证资源，继续查询网页来源")
        if latest:
            latest_candidates.sort(key=candidate_timestamp, reverse=True)
            latest_candidates = _order_search_candidates(task, latest_candidates, aliases, config)
            print(f"已获取 {len(latest_candidates)} 条候选，先复核原目录，再验证候选并比较同季视频进度和帖子时间")
            if interrupted:
                print("本轮搜索尚未读完，只在已返回的候选及原目录中选择")
            result = self._find_described_video_resource(
                task, latest_candidates, seen, aliases, visited, 32, required_episodes, latest=True, history=history)
            if result["success"]:
                return result
            failures.append(result)
        result = next((result for result in failures if result["code"] == "no_match"),
                      next((result for result in failures if result["code"] == "unavailable"), failures[0]))
        result["queries"] = list(dict.fromkeys(query for _, query in attempted))
        result["source_errors"] = source_errors
        result["missing_in_candidates"] = sum(item.get("missing_in_candidates", 0) for item in failures)
        result["search_complete"] = not (source_errors or interrupted or any(item.get("validation_limited") for item in failures))
        if source_errors or interrupted:
            summary = "；".join(f"{error['source']}：{error['message']}" for error in source_errors[:3])
            prefix = f"部分来源查询失败（{summary}）" if summary else "索引查询已达到时间预算，部分关键词尚未查询"
            result["error"] = prefix + "；本轮未找到可验证的匹配资源"
            if result["code"] == "no_results":
                result["code"] = "unavailable"
        return result

    def _video_leaf_folders(self, pwd_id, stoken, start_fid, scan, task, aliases=()):
        leaves, visited = [], set()
        version = _ResourceVersion(task)
        deadline = min(time.monotonic() + 25, scan.get("deadline", float("inf")))
        title_seasons = _resource_title_parts(task["taskname"])[1]
        seasons = title_seasons or _resource_rename_seasons(task)
        # 已选季度的订阅不能因分享里只剩另一季就退回错误目录。手动任务仍可指定输出季号。
        selected_season = bool(task.get("resource_id") and len(seasons) == 1
                               and (title_seasons or re.fullmatch(r"tvmaze:\d+:s[1-9]\d?", str(task["resource_id"]))))

        def read(fid, depth, first=False):
            if str(fid) in visited or len(visited) >= 32 or depth > 12 or time.monotonic() >= deadline:
                scan["limited"] = True
                return None
            visited.add(str(fid))
            report_progress("verify", source="夸克视频目录", query=f"第 {len(visited)} 个目录，深度 {depth}")
            for attempt in range(2):
                detail = self.get_detail(pwd_id, stoken, fid, max_pages=3,
                                         _fetch_share=int(first and version.enabled),
                                         fetch_share_full_path=int(first and str(fid) != "0"))
                if (attempt or not scan.get("latest") or scan.get("retried_read") or detail.get("status") != 503
                        or time.monotonic() + 5 >= deadline):
                    break
                scan["retried_read"] = True
                print("夸克目录读取暂不可用，本候选重试一次")
            if detail.get("code") != 0:
                print("读取候选目录失败：" + share_validation_error(detail))
                if first and is_expired_share(detail):
                    scan["expired_message"] = detail.get("message") or "分享已失效"
                scan["limited"] = True
                return None
            if not share_listing_complete(detail):
                scan["limited"] = True
                return None
            return detail["data"]

        def folders(data):
            children = [item for item in data["list"] if item.get("dir")]
            # Season labels only route within a post's share, e.g. S03 and S04 siblings.
            marked = [(_resource_title_parts(item["file_name"])[1], item) for item in children]
            has_target = any(s & seasons for s, _ in marked)
            return [(int(bool(s & seasons)), item) for s, item in marked
                    if not s or s & seasons or (not selected_season and not has_target)]

        def visit(fid, data, depth, score, confirmed):
            files = version.filter_files(data["list"], confirmed, scan)
            videos = [item for item in files if is_video_file(item)]
            def archive_files(child_fid):
                child = read(child_fid, depth + 1)
                return version.filter_files(child["list"], confirmed, scan) if child is not None else None
            archives = _episode_archives(task, files, archive_files)
            if archives is not None:
                source_season, archives = archives
                scan.setdefault("archive_seasons", {})[str(fid)] = source_season
                if scan.get("latest"):
                    for folder, items in archives:
                        scan.setdefault("archive_progress", {})[str(folder["fid"])] = _last_video_episode(
                            task, items, source_season=source_season)
                leaves.append((score, fid, videos + [v for _, items in archives for v in items if is_video_file(v)]))
                return True, True
            child_video, complete = False, True
            children = folders(data)
            for evidence, folder in sorted(children, key=lambda entry: -entry[0]):
                child_confirmed = version.check_branch(scan, confirmed, folder["file_name"])
                if child_confirmed is None:
                    continue
                if not re.fullmatch(r"[A-Za-z0-9_]{32}", str(folder.get("fid", ""))):
                    scan["limited"] = True
                    complete = False
                    continue
                child = read(folder["fid"], depth + 1)
                if child is None:
                    complete = False
                    continue
                found, child_complete = visit(folder["fid"], child, depth + 1, score | evidence, child_confirmed)
                child_video |= found
                complete &= child_complete
            # Empty/image-only children do not hide a folder's direct video files.
            if videos and not child_video and complete:
                leaves.append((score, fid, videos))
            return bool(videos) or child_video, complete

        data = read(start_fid, 0, first=True)
        if data is None:
            return []
        try:
            path, labels = version.path_evidence(data, start_fid, require_path=True)
        except ValueError:
            scan["limited"] = True
            return []
        confirmed = version.check_branch(scan, scan.get("version_confirmed", False), *labels)
        if confirmed is None:
            return []
        if selected_season and any(labels and not labels & seasons
                                   for labels in (_resource_title_parts(node["file_name"])[1] for node in path)):
            return []
        # An indexed link may already point at an archive. Its nested recommendations are outside that range.
        if path and _episode_archive_range(path[-1]["file_name"]):
            videos = [v for v in version.filter_files(data["list"], confirmed, scan) if is_video_file(v)]
            return [(start_fid, videos)] if videos else []
        visit(start_fid, data, len(path), 0, confirmed)
        if scan.get("latest") and len(leaves) > 1:
            # For equally identified sibling editions, prefer the one containing the newer episode.
            leaves.sort(key=lambda leaf: _last_video_episode(task, leaf[2], source_season=scan.get(
                "archive_seasons", {}).get(str(leaf[1]))), reverse=True)
        return [(fid, videos) for score, fid, videos in sorted(leaves, key=lambda leaf: -leaf[0])]

    def _find_described_video_resource(self, task, candidates, seen, aliases, visited,
                                       max_checked, required_episodes, from_history=False, *, latest=False, history=()):
        from app.sdk.common import normalize_share_url
        from resource_search import candidate_timestamp

        visited = visited if visited is not None else set()
        checked, missing, found_results = 0, 0, False
        scan = {"limited": False}
        version = _ResourceVersion(task)
        best = furthest = baseline = None
        archive_progress = {}
        target_seasons = _resource_title_parts(task["taskname"])[1]
        confirmed_season = False
        best_stamp, best_episode, furthest_rank = -1, None, (0, -1)
        deadline = time.monotonic() + 75 if latest else float("inf")
        if latest and candidates and task.get("shareurl"):
            # Reserve a comparison with the current directory even if its post dropped out of the index.
            current = self.extract_url(task["shareurl"])[:3]
            indexed = next((r for r in candidates if isinstance(r, dict) and isinstance(r.get("shareurl"), str)
                            and r["shareurl"].startswith("https://pan.quark.cn/s/")
                            and self.extract_url(r["shareurl"])[:3] == current
                            and resource_description_matches(task, r, aliases)), None)
            if indexed is None:
                current_url = normalize_share_url(task["shareurl"])
                baseline = next((r for r in history if normalize_share_url(r.get("shareurl")) == current_url
                                 and _has_title_evidence(task, r, aliases)), None)
            if indexed or baseline:
                candidates = chain([indexed or baseline], candidates)
        for candidate in candidates:
            found_results = True
            if not isinstance(candidate, dict) or not resource_description_matches(task, candidate, aliases):
                continue
            shareurl = candidate.get("shareurl", "")
            try:
                parsed = urllib.parse.urlsplit(shareurl)
                if parsed.scheme != "https" or parsed.netloc != "pan.quark.cn":
                    continue
                pwd_id, passcode, pdir_fid, _ = self.extract_url(shareurl)
            except (ValueError, TypeError):
                continue
            if from_history and not _has_title_evidence(task, candidate, aliases):
                continue
            version_confirmed = False
            if version.guarded:
                if from_history or candidate is baseline:
                    version_confirmed = candidate.get("version_receipt") == _version_receipt(task, shareurl)
                else:
                    version_confirmed = version.candidate(candidate, _resource_headings(candidate)) > 0
            # 旧记录仅有目标名称，同一链接后来获得带版本的真实帖子时允许重新核验。
            attempt = (pwd_id, pdir_fid, passcode, "description", version_confirmed)
            if not pwd_id or pwd_id in seen or attempt in visited or (pwd_id, pdir_fid, passcode) in visited:
                continue
            if checked >= max_checked or (latest and time.monotonic() >= deadline):
                scan["limited"] = True
                break
            visited.add(attempt)
            checked += 1
            source = ("Telegram归档" if candidate.get("source_type") == "telegram_web" else
                      "CloudSaver" if candidate.get("source") == "CloudSaver" else "夸克分享")
            report_progress("verify", task=task["taskname"], source=source, query=f"候选 {checked}：定位视频目录")
            if candidate is baseline:
                print(f"{source}：原目录已有匹配的资源帖标题，复核视频进度")
            elif from_history:
                print(f"{source}：历史候选 {checked} 已有匹配的资源帖标题，复核视频目录")
            else:
                print(f"{source}：资源帖标题匹配，验证候选 {checked} 的有效性并定位最内层视频目录")
            try:
                token = self.get_stoken(pwd_id, passcode)
                stoken = (token.get("data") or {}).get("stoken")
                if token.get("status") != 200 or not stoken:
                    print(f"{source}：跳过候选，{share_validation_error(token)}")
                    continue
                candidate_scan = {"limited": False, "deadline": deadline, "latest": latest,
                                  "version_confirmed": version_confirmed}
                leaves = self._video_leaf_folders(pwd_id, stoken, pdir_fid, candidate_scan, task, aliases)
                archive_progress.update({(pwd_id, passcode, fid): number
                                         for fid, number in candidate_scan.get("archive_progress", {}).items()})
                scan["limited"] |= candidate_scan["limited"]
                if not leaves:
                    if candidate_scan.get("version_blocked"):
                        scan["version_blocked"] = True
                        continue
                    reason = "目录路径或列表读取未完成" if candidate_scan["limited"] else "分享内未找到视频文件"
                    print(f"{source}：跳过候选，{reason}")
                for fid, videos in leaves:
                    if (pwd_id, fid, passcode) in visited:
                        continue
                    source_season = candidate_scan.get("archive_seasons", {}).get(str(fid))
                    episode_fids = (_episode_repair_files(task, videos, required_episodes,
                                    title_matched=True, source_season=source_season)
                                    if required_episodes is not None else None)
                    if required_episodes is not None and not episode_fids:
                        missing += 1
                        continue
                    leaf_url = urllib.parse.urlunsplit(parsed._replace(
                        fragment=f"/list/share/{fid}" if str(fid) != "0" else ""))
                    basis = "按资源帖标题匹配，已排除明确冲突的版本" if version.enabled else "按资源帖标题匹配"
                    if str(fid) in candidate_scan.get("archive_seasons", {}):
                        print(f"{source}：已定位连载目录，本层与集段中共有 {len(videos)} 个视频；{basis}")
                    else:
                        print(f"{source}：已定位直接含 {len(videos)} 个视频的最内层目录；{basis}")
                    verified = {**candidate, "shareurl": leaf_url,
                            "pwd_id": pwd_id, "passcode": passcode, "pdir_fid": fid, "stoken": stoken,
                            "archive_source_season": source_season,
                            "search_aliases": aliases, **({"episode_fids": episode_fids} if episode_fids is not None else {})}
                    if version.guarded:
                        verified["version_confirmed"] = version_confirmed
                    if not latest:
                        best = verified
                        break
                    # 同名旧帖可能是上一季全集。任务明确指定续季且已验证到该季时，
                    # 不让未标季数的旧版凭集数较多取代已确认的续季。
                    if len(target_seasons) == 1 and next(iter(target_seasons)) > 1:
                        claimed = _resource_title_parts(str(candidate.get("taskname") or "")[:500].split("\n", 1)[0])[1]
                        if confirmed_season and claimed != target_seasons:
                            break
                        if not confirmed_season and claimed == target_seasons and candidate is not baseline:
                            best = furthest = None
                            best_stamp, best_episode, furthest_rank = -1, None, (0, -1)
                            confirmed_season = True
                    stamp = candidate_timestamp(candidate)
                    episode = _last_video_episode(task, videos, source_season=source_season)
                    when = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if stamp > 0 else "未知"
                    progress = f"最高可确认第 {episode} 集" if episode else "无可确认的集号"
                    print(f"{source}：候选 {checked} 验证通过，帖子时间 {when}，{progress}")
                    if candidate is not baseline and (best is None or stamp > best_stamp):
                        best, best_stamp, best_episode = verified, stamp, episode
                    if episode and (episode, stamp) > furthest_rank:
                        furthest, furthest_rank = verified, (episode, stamp)
                    break  # The directory verifier orders eligible leaves by work/season evidence.
                if best and not latest:
                    break
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                scan["limited"] = True
                print(f"候选目录验证暂未完成：{type(exc).__name__}")
        if best:
            if latest:
                if not best_episode and furthest:
                    best_episode = archive_progress.get((best["pwd_id"], best["passcode"], str(best["pdir_fid"])))
                    if best_episode and (best_episode, best_stamp) > furthest_rank:
                        furthest, furthest_rank = best, (best_episode, best_stamp)
                if best_episode:
                    best = furthest
                    print(f"本轮已核验的同季目录中，选用最高可确认第 {furthest_rank[0]} 集的资源；同集优先较新帖子")
                elif best_stamp > 0:
                    print("较新有效帖的视频无可确认集号，本轮按来源时间选择")
                else:
                    print("有效帖无可比较的集号和发布时间，本轮按来源返回顺序选择")
                if scan["limited"]:
                    print("部分候选或目录未完成验证，本次选择仅覆盖已核验的结果")
            Config.remember_resources(self.resource_history_path, [{"taskname": task["taskname"],
                                      "shareurl": best["shareurl"], "search_aliases": aliases}], matched_task=task,
                                      version_confirmed=best.get("version_confirmed", False))
            return {"success": True, "candidate": best, "error": ""}
        return {"success": False, "candidate": None, "code": "no_match" if found_results else "no_results",
                "validation_limited": scan["limited"], "missing_in_candidates": missing,
                "error": "目录读取达到上限或暂不可用，尚未完整确认视频目录" if scan["limited"] else
                "候选版本冲突或同名版本证据不足，未找到可确认的目标版本" if scan.get("version_blocked") else
                "尚未找到帖子标题匹配且可读取视频目录的资源"}

    def _find_verified_resource(self, task, candidates, seen, aliases, visited=None,
                                max_checked=5, verify_index_title=True, required_episodes=None,
                                repair_context=None, description_only=False):
        if description_only:
            return self._find_described_video_resource(task, candidates, seen, aliases, visited,
                                                       max_checked, required_episodes)
        title = _resource_match_title(task)
        version = _ResourceVersion(task)
        checked, found_results, missing_in_candidates = 0, False, 0
        limited = False
        visited = visited if visited is not None else set()
        repair_context = repair_context if repair_context is not None else {}
        pending_paths = []
        name, seasons, years = _resource_title_parts(title)
        names = {name} | {_resource_title_parts(alias)[0] for alias in aliases}
        names |= {first + second for first in names for second in names if first != second}

        def listing_is_complete(detail):
            nonlocal limited
            complete = share_listing_complete(detail)
            if not complete:
                limited = True
            return complete

        candidates = iter(candidates)
        while checked < max_checked:
            try:
                candidate, verified_path, path_depth = pending_paths.pop(0) if pending_paths else (next(candidates), [], 0)
            except StopIteration:
                break
            found_results = True
            if not isinstance(candidate, dict):
                continue
            if verify_index_title and resource_version_conflict(task, candidate):
                continue
            candidate_title = candidate.get("taskname", "")
            candidate_file = candidate_title if is_video_file({"file_name": candidate_title}) else f"{candidate_title}.mp4"
            if verify_index_title and not resource_titles_match(
                title, candidate_title, allow_missing_year=True, aliases=aliases
            ) and not (required_episodes and isinstance(candidate_title, str)
                       and _resource_episode_number(task, candidate_file) in required_episodes):
                continue
            shareurl = candidate.get("shareurl", "")
            if not isinstance(shareurl, str):
                continue
            try:
                parsed = urllib.parse.urlsplit(shareurl)
            except ValueError:
                continue
            if parsed.scheme != "https" or parsed.netloc != "pan.quark.cn":
                continue
            pwd_id, passcode, pdir_fid, _ = self.extract_url(shareurl)
            identity = (pwd_id, pdir_fid, passcode)
            # 三元组保留显式排除；同一分享后来取得有效正文证据时可再验证一次。
            attempt_key = identity + (bool(_resource_source_post(task, candidate, aliases)),)
            if (not pwd_id or pwd_id in seen or identity in visited
                    or attempt_key in visited or identity + (True,) in visited):
                continue
            visited.add(attempt_key)
            checked += 1
            candidate_source = "Telegram归档" if candidate.get("source_type") == "telegram_web" else "夸克分享"
            report_progress("verify", task=task["taskname"], source=candidate_source, query=f"候选 {checked}")
            if candidate_source == "Telegram归档":
                print(f"Telegram归档：验证候选 {checked} 的有效性、视频、片名、季度和年份")
            try:
                token = self.get_stoken(pwd_id, passcode)
                stoken = (token.get("data") or {}).get("stoken")
                if token.get("status") != 200 or not stoken:
                    if candidate_source == "Telegram归档":
                        print("Telegram归档：跳过候选，" + share_validation_error(token))
                    continue
                detail = self.get_detail(pwd_id, stoken, pdir_fid, _fetch_share=1, max_pages=3,
                                         fetch_share_full_path=int(version.enabled and bool(pdir_fid)))
                files = (detail.get("data") or {}).get("list", [])
                if detail.get("code") != 0 or not listing_is_complete(detail) or not files:
                    if candidate_source == "Telegram归档":
                        print("Telegram归档：跳过候选，分享文件为空或文件列表读取未完成")
                    continue
                directory_evidence = list(verified_path)
                _, path_labels = version.path_evidence(detail["data"], pdir_fid if version.enabled else 0)
                directory_evidence.extend(path_labels)
                if version.evidence(*directory_evidence) < 0:
                    continue
                selected_fid, ambiguous, queued_groups = None, False, False
                verified_pdir_fid = pdir_fid
                base_title = re.sub(_RESOURCE_SEASON_PATTERN, " ", title, flags=re.I)
                # Follow one verified path; sibling seasons are neither evidence nor a save target.
                for depth in range(path_depth, 3):
                    folders = [item for item in files if item.get("dir")]
                    if folders and not any(is_video_file(item) for item in files):
                        parent_named = any(resource_titles_match(title, value, allow_missing_year=True, aliases=aliases)
                                           for value in directory_evidence)
                        grouped = [folder for folder in folders if
                                   re.match(r"^[\[【][^\]】]+[\]】]", folder.get("file_name", ""))
                                   and (resource_titles_match(title, _resource_release_labels(folder["file_name"]),
                                                              allow_missing_year=True, aliases=aliases)
                                        or (parent_named and re.fullmatch(
                                            r"(?:\[[^\]\r\n]{1,60}\]){2,6}(?:[（(]\d{1,4}[）)])?",
                                            folder["file_name"])
                                            and re.search(r"1080|720|2160|4K|简|繁|CHS|CHT", folder["file_name"], re.I)))
                                   and re.fullmatch(r"[A-Za-z0-9_]{32}", str(folder.get("fid", "")))]
                        if grouped and (len(grouped) == len(folders) or parent_named and not any(
                            re.match(r"^[\[【][^\]】]+[\]】]", folder.get("file_name", ""))
                            for folder in folders if folder not in grouped
                        )):
                            # 发布组各自验证和补存，不能把不同组的视频混成一个目录。
                            limited = limited or len(grouped) > 4
                            for folder in grouped[:4]:
                                child_url = urllib.parse.urlunsplit(parsed._replace(fragment=f"/list/share/{folder['fid']}"))
                                pending_paths.append(({**candidate, "shareurl": child_url},
                                                      directory_evidence + [_resource_release_labels(folder["file_name"])], depth + 1))
                            queued_groups = True
                            break
                    named_single_folder = len(folders) == 1 and not any(is_video_file(item) for item in files) and resource_titles_match(
                        title, folders[0]["file_name"], allow_missing_year=True, aliases=aliases)
                    if len(files) == 1 and files[0].get("dir"):
                        folder = files[0]
                    elif named_single_folder:
                        folder = folders[0]
                        if not re.fullmatch(r"[A-Za-z0-9_]{32}", str(folder.get("fid", ""))):
                            ambiguous = True
                            break
                        selected_fid = folder["fid"]
                    else:
                        parent_named = any(resource_titles_match(base_title, value, allow_missing_year=True, aliases=aliases)
                                           or resource_titles_match(title, value, allow_missing_year=True, aliases=aliases)
                                           for value in directory_evidence)
                        matching = []
                        for item in files:
                            if not item.get("dir"):
                                continue
                            child_name, child_seasons, child_years = _resource_candidate_parts(title, item["file_name"])
                            if resource_titles_match(title, item["file_name"], allow_missing_year=True, aliases=aliases) or (
                                len(seasons) == 1 and parent_named and not child_name and child_seasons == seasons
                                and (not years or not child_years or child_years == years)
                            ):
                                matching.append(item)
                        if len(matching) > 1:
                            ambiguous = True
                            break
                        if not matching:
                            break
                        folder = matching[0]
                        if not re.fullmatch(r"[A-Za-z0-9_]{32}", str(folder.get("fid", ""))):
                            ambiguous = True
                            break
                        selected_fid = folder["fid"]
                    directory_evidence.append(folder["file_name"])
                    if version.evidence(folder["file_name"]) < 0:
                        ambiguous = True
                        break
                    verified_pdir_fid = folder["fid"]
                    detail = self.get_detail(pwd_id, stoken, folder["fid"], max_pages=3)
                    files = (detail.get("data") or {}).get("list", [])
                    if detail.get("code") != 0 or not listing_is_complete(detail) or not files:
                        break
                else:
                    if any(item.get("dir") for item in files) and not any(is_video_file(item) for item in files):
                        limited = True
                if queued_groups or ambiguous or detail.get("code") != 0 or not listing_is_complete(detail) or not files:
                    continue
                files = version.filter_files(files, version.evidence(*directory_evidence) > 0, {})
                video_files = [item for item in files if is_video_file(item)]
                if not video_files:
                    if candidate_source == "Telegram归档":
                        print("Telegram归档：跳过候选，未找到视频文件")
                    continue
                evidence = directory_evidence + [item.get("file_name", "") for item in files
                                                  if item.get("dir") or is_video_file(item)]
                video_names = {item["file_name"] for item in video_files}
                evidence = [_resource_video_title(value) if value in video_names else value for value in evidence]
                if any(other_name in names | {""} and (
                    (other_seasons and not _resource_seasons_match(seasons, other_seasons, years))
                    or (years and other_years and years != other_years)
                ) for other_name, other_seasons, other_years in (_resource_candidate_parts(title, value) for value in evidence)):
                    continue
                exact = any(
                    resource_titles_match(title, name, aliases=aliases)
                    for name in evidence
                )
                numbered_episodes = [re.fullmatch(
                    r"s(\d{1,2})e\d{1,4}(?:[ ._-]+(?:2160p|1080p|720p|4k))?(?:-[a-z0-9]{1,20})?",
                    re.sub(r"\.[^.]+$", "", item.get("file_name", "")).strip(), re.I,
                ) for item in video_files]
                episode_seasons = {int(match.group(1)) for match in numbered_episodes if match}
                declared_seasons = {int(match.group(1)) for item in video_files
                                    if (match := re.match(r"s(\d{1,2})e\d{1,4}(?=\b|[._-])", item["file_name"], re.I))}
                if declared_seasons and not _resource_seasons_match(seasons, declared_seasons, years):
                    continue
                # A named directory and its plain SxxExx video files describe the same show.
                path_seasons = set().union(*(other_seasons for other_name, other_seasons, _ in
                                            (_resource_candidate_parts(title, value) for value in directory_evidence) if not other_name))
                combined = bool(seasons and (episode_seasons | path_seasons) == seasons and any(
                    resource_titles_match(base_title, value, aliases=aliases)
                    for value in directory_evidence
                ))
                # The actual named video and its enclosing directory can supply title and year separately.
                path_years = set().union(*(_resource_title_parts(value)[2] for value in directory_evidence))
                if selected_fid and years and path_years and path_years != years:
                    continue
                matched_videos = [
                    resource_titles_match(title, _resource_video_title(item["file_name"]), allow_missing_year=True, aliases=aliases)
                    for item in video_files
                ]
                if verified_path and not all(matched_videos):
                    continue
                consistent_videos = all(matched or numbered_episodes[index] or re.fullmatch(
                    r"\d{1,3}", _resource_video_title(video_files[index]["file_name"])
                ) for index, matched in enumerate(matched_videos))
                # 季度合集的年份与唯一选中作品目录共同约束数字集名，不能借用同级视频。
                named_directory = selected_fid and any(
                    resource_titles_match(title, value, allow_missing_year=True, aliases=aliases)
                    for value in directory_evidence
                )
                combined = combined or bool(years and path_years == years and consistent_videos
                                            and (any(matched_videos) or named_directory))
                # 手动验证的候选名来自任务本身。无年份时必须在真实目录核实片名、版本及集号。
                if (version.enabled and not path_years and consistent_videos
                        and (version.guarded or version.evidence(*directory_evidence) > 0)
                        and any(resource_description_matches(task, {"taskname": value}, aliases)
                                for value in directory_evidence)):
                    combined = True
                source_post = _resource_source_post(task, candidate, aliases)
                post_identity = bool(
                    source_post and task.get("resource_type") == "anime"
                    and str(task.get("resource_id", "")).startswith("bangumi:")
                    and len(years) == 1 and seasons in (set(), {1})
                    and not path_years and all(matched_videos)
                    and all(not _resource_title_parts(value)[2] for value in evidence)
                    and all(_resource_episode_number(task, item["file_name"]) is not None for item in video_files)
                    and any(resource_titles_match(title, value, allow_missing_year=True, aliases=aliases)
                            for value in directory_evidence)
                )
                supplement_without_year = False
                if (not exact and not combined and required_episodes and len(years) == 1
                        and seasons in (set(), {1}) and task.get("resource_id")
                        and task.get("resource_type") in ("anime", "tv") and task.get("shareurl")
                        and not path_years and all(matched_videos)
                        and all(_resource_episode_number(task, item["file_name"]) is not None for item in video_files)
                        and all(not _resource_title_parts(value)[2] for value in evidence)
                        and any(resource_titles_match(title, value, allow_missing_year=True, aliases=aliases)
                                for value in directory_evidence)):
                    if "primary_verified" not in repair_context:
                        # 年份缺省只用于补集，且必须现场严格复验原分享；一次查找只复验一次。
                        primary = self._find_verified_resource(
                            task, [{"taskname": title, "shareurl": task["shareurl"]}], set(), aliases,
                            max_checked=1, verify_index_title=False,
                        )
                        repair_context["primary_verified"] = primary["success"]
                    supplement_without_year = repair_context["primary_verified"]
                if not exact and not combined and not supplement_without_year and not post_identity:
                    if candidate_source == "Telegram归档":
                        print("Telegram归档：跳过候选，实际文件中的片名、季度或年份信息不足以确认匹配")
                    continue
                # 历史保留验证入口，复查时才能重新取得祖先年份与作品目录；任务仍限定所选子目录。
                Config.remember_resources(self.resource_history_path, [{"taskname": task["taskname"], "shareurl": shareurl,
                                                                       "search_aliases": aliases,
                                                                       **({"source_post": source_post} if source_post else {})}],
                                          matched_task=task if source_post and resource_description_matches(
                                              task, {"taskname": source_post["title"]}, aliases) else None)
                if post_identity and not exact and not combined:
                    print("分享未注明年份：同一资源帖、目录和全部视频完整片名及首季信息一致；年份未确认")
                episode_fids = None
                if required_episodes is not None:
                    episode_fids = _episode_repair_files(task, video_files, required_episodes)
                    if not episode_fids:
                        missing_in_candidates += 1
                        continue
                    pdir_fid = verified_pdir_fid
                    if supplement_without_year:
                        print("补集候选未标年份：原分享已通过年份验证；按候选视频完整片名和集号补集")
                if selected_fid:
                    pdir_fid = verified_pdir_fid if required_episodes is not None else selected_fid
                    shareurl = urllib.parse.urlunsplit(parsed._replace(fragment=f"/list/share/{selected_fid}"))
                return {"success": True, "candidate": {
                    **candidate, "shareurl": shareurl, "pwd_id": pwd_id, "passcode": passcode,
                    "pdir_fid": pdir_fid, "stoken": stoken,
                    "search_aliases": aliases,
                    **({"episode_fids": episode_fids} if episode_fids is not None else {}),
                }, "error": ""}
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                print(f"候选分享验证失败：{type(exc).__name__}")
        else:
            limited = True
        return {"success": False, "candidate": None, "code": "no_match" if found_results else "no_results", "validation_limited": limited,
                "missing_in_candidates": missing_in_candidates,
                "error": "候选验证达到数量、分页或目录深度上限，尚未完整确认可用视频" if limited else
                "未找到经夸克视频文件验证的同名、同季、同年份资源，请尝试其他译名或手动选择链接" if found_results
                else "已查询的来源未返回该名称的夸克资源，请尝试其他译名或手动搜索"}

    def repair_share(self, task, reason="分享已失效", latest=False):
        if not latest and not task.get("auto_repair", CONFIG_DATA.get("auto_repair", True)):
            return None
        if not task_is_due(task):
            print(f"《{task['taskname']}》待换源：未到任务运行日或已过截止日期，保留原链接和任务设置")
            return None
        if task.get("update_subdir_resave_mode"):
            print("自动换源已跳过：此任务开启了删除子目录后重存，请手工检查新资源")
            return None
        print(f"🔎《{task['taskname']}》{reason}，查找同名同季资源")
        try:
            result = self.find_valid_resource(task, CONFIG_DATA, **({"latest": True} if latest else {}))
        except (requests.RequestException, ValueError, TypeError) as exc:
            if not latest:
                raise
            print(f"最新资源查询暂不可用，保留原链接（{type(exc).__name__}）")
            return None
        if not result["success"]:
            print(f"未找到最新有效链接，保留原链接。{result['error']}" if latest else f"自动换源未完成：{result['error']}")
            return None
        candidate = result["candidate"]
        if latest and self.extract_url(task["shareurl"])[:3] == self.extract_url(candidate["shareurl"])[:3]:
            task.pop("shareurl_ban", None)
            print("本轮已核验结果中选用原分享，继续运行")
            return candidate
        old_id = self.extract_url(task["shareurl"])[0]
        task["shareurl"] = candidate["shareurl"]
        task.pop("shareurl_ban", None)
        # The old file boundary belongs to the old share and cannot be reused.
        task.pop("startfid", None)
        task["repair_history"] = (task.get("repair_history", []) + [{
            "time": datetime.now().isoformat(timespec="seconds"),
            "from_id": old_id, "to_id": candidate["pwd_id"],
            "source": candidate.get("source", ""),
        }])[-10:]
        add_notify(f"🔄《{task['taskname']}》已自动换源：{old_id} → {candidate['pwd_id']}；保留转存规则")
        return candidate

    def repair_episode_gaps(self, task, tree):
        if (not task.get("resource_id") or task.get("resource_type") not in ("anime", "tv")
                or not task.get("auto_repair", CONFIG_DATA.get("auto_repair", True))
                or task.get("shareurl_ban") or tree.root is None or not task_is_due(task)):
            return
        mr = MagicRename(CONFIG_DATA.get("magic_regex", {}))
        mr.set_taskname(task["taskname"])
        pattern, replace = mr.magic_regex_conv(task.get("pattern", ""), task.get("replace", ""))
        if (task.get("startfid") or task.get("update_subdir_resave_mode")
                or re.search(r"\{I+\}", replace) or _resource_episode_number(task, "01.mkv") is None):
            print("缺集检查已跳过：订阅边界、重新编号或季数无法安全确认")
            return
        try:
            savepath = re.sub(r"/{2,}", "/", f"/{task['savepath']}")
            target_fid = self.savepath_fid.get(savepath)
            if not target_fid:
                return
            response = self.ls_dir(target_fid)
            files = (response.get("data") or {}).get("list")
            if response.get("code") != 0 or not isinstance(files, list):
                print("缺集检查暂不可用：无法读取保存目录，下次运行重试")
                return
            tree_fids = {str(node.data.get("fid")) for node in tree.all_nodes() if node.data}
            version = _ResourceVersion(task)
            for item in files:
                fid = str(item.get("fid"))
                pending = task.get("rename_pending", {}).get(fid, {})
                if (fid not in tree_fids and is_media_file(item)
                        and pending.get("original") == item.get("file_name") and pending.get("path") == savepath
                        and version.evidence(item.get("file_name")) >= 0
                        and (not is_video_file(item) or re.search(pattern, item["file_name"]))):
                    # 补集文件可能不在主分享中，仅凭已记录的目标文件身份恢复改名和下载。
                    renamed = mr.media_name(pattern, replace, item["file_name"])
                    tree.create_node(self._get_file_icon(item) + renamed, f"episode-repair:pending:{fid}",
                                     parent=tree.root, data={"file_name": item["file_name"], "file_name_re": renamed,
                                                           "fid": fid, "path": f"{savepath}/{item['file_name']}",
                                                           "size": file_size_bytes(item.get("size")),
                                                           "is_dir": False, "obj_category": item.get("obj_category", "")})
                    tree_fids.add(fid)
            shared_path = savepath == "/cartoon" or sum(
                other.get("savepath", "").rstrip("/") == savepath.rstrip("/")
                for other in CONFIG_DATA.get("tasklist", [])
            ) > 1
            folders = [] if shared_path else [item for item in files if item.get("dir")]
            if len(folders) > 3:
                print("缺集检查已跳过：保存目录子目录较多，请先确认同一季的目录")
                return
            for folder in folders:
                children = self.ls_dir(folder["fid"])
                child_list = (children.get("data") or {}).get("list")
                if children.get("code") != 0 or child_list != [] or (children.get("metadata") or {}).get("_total", 0):
                    print("缺集检查已跳过：子目录非空或读取失败，请先确认同一季的目录")
                    return
            names = [item["file_name"] for item in files if is_video_file(item)]
            if shared_path:
                titles = [_resource_title_parts(task["taskname"])[0]] + [
                    _resource_title_parts(alias)[0] for alias in task.get("search_aliases", []) if isinstance(alias, str)
                ]
                # 共用目录中纯数字文件无法确定作品，仅具名视频参与该订阅的缺集检查。
                names = [name for name in names if any(
                    title and title in re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", name).casefold())
                    for title in titles
                )]
            names += [node.data.get("file_name_re") if node.data.get("renamed") else node.data.get("file_name", "")
                      for node in tree.all_nodes()
                      if node.data and is_video_file(node.data)]
            episodes = {_resource_episode_number(task, filename) for filename in names}
            if None in episodes:
                print("缺集检查已跳过：存在无法可靠识别集号的视频，不推测缺集")
                return
            if len(episodes) < 2:
                return
            missing = set(range(min(episodes), max(episodes) + 1)) - episodes
            if not missing:
                return
            print(f"🔎《{task['taskname']}》检测到中间缺集 {sorted(missing)[:20]}，查找其他同作品同季分享")
            report_progress("gap", task=task["taskname"], query="缺少集数 " + ", ".join(map(str, sorted(missing)[:20])))
            remaining, attempted = set(missing), set()
            deadline = time.monotonic() + 120
            for _ in range(3):
                if not remaining or time.monotonic() >= deadline:
                    break
                result = self.find_valid_resource(
                    task, CONFIG_DATA, required_episodes=set(remaining),
                    exclude_candidates=set(attempted),
                )
                if not result["success"]:
                    print(f"补集未完成：{result['error']}；原订阅和已有文件保留")
                    for error in result.get("source_errors", []):
                        print(f"补集来源：{error['source']}：{error['message']}")
                    if result.get("queries"):
                        print("补集已查询关键词：" + "、".join(result["queries"]))
                    if result.get("missing_in_candidates"):
                        print(f"已验证 {result['missing_in_candidates']} 个同作品候选，但其中没有符合转存规则的缺失集视频")
                    break
                candidate = result["candidate"]
                candidate_aliases = candidate.get("search_aliases", [])
                if isinstance(candidate_aliases, list):
                    aliases = task.get("search_aliases", [])
                    aliases = aliases if isinstance(aliases, list) else []
                    aliases = list(dict.fromkeys(value.strip() for value in aliases + candidate_aliases
                                                if isinstance(value, str) and value.strip() and len(value) <= 200))[:8]
                    if aliases:
                        task["search_aliases"] = aliases
                identity = (candidate["pwd_id"], candidate["pdir_fid"], candidate.get("passcode", ""))
                if identity in attempted:
                    break
                attempted.add(identity)
                if candidate.get("shareurl"):
                    pwd_id, passcode, pdir_fid, _ = self.extract_url(candidate["shareurl"])
                    attempted.add((pwd_id, pdir_fid, passcode))
                supplement_task = dict(task)
                try:
                    supplement = self.dir_check_and_save(
                        supplement_task, candidate["pwd_id"], candidate["stoken"], candidate["pdir_fid"],
                        allowed_episode_fids=candidate["episode_fids"],
                        **({"scan_state": {"version_confirmed": candidate.get("version_confirmed", False)}}
                           if task.get("version_guard") else {}),
                    )
                finally:
                    # 备用分享失效不能封禁主订阅；已保存文件的待更名状态仍须持久化。
                    if supplement_task.get("rename_pending"):
                        task.setdefault("rename_pending", {}).update(supplement_task["rename_pending"])
                saved = set()
                for node in supplement.all_nodes():
                    if node.identifier == supplement.root or not node.data or node.data.get("is_dir"):
                        continue
                    episode = _resource_episode_number(task, node.data.get("file_name", ""), title_matched=True,
                                                       source_season=candidate.get("archive_source_season"))
                    if episode in remaining or (is_media_file(node.data) and not is_video_file(node.data)):
                        tree.create_node(node.tag, f"episode-repair:{candidate['pwd_id']}:{node.identifier}",
                                         parent=tree.root, data=node.data)
                        if episode in remaining:
                            saved.add(episode)
                if saved:
                    print(f"补集转存成功：{sorted(saved)}；保留原订阅继续追更")
                remaining -= saved
            if remaining:
                print(f"仍有中间缺集 {sorted(remaining)[:20]}；本轮补搜结束，下次运行继续自动查找")
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f"补集暂未完成（{type(exc).__name__}）；保留原订阅和已有文件")

    def do_save_task(self, task, latest=False, *, original_only=False, manual_latest=None):
        if not task_is_due(task):
            print("任务不在运行周期内，跳过；失效分享将在任务运行日复查并自动换源")
            return
        apply_media_rename_defaults(task)
        if original_only:
            print("手动运行原链接：使用任务当前的分享链接和转存规则")
        replacement = self.repair_share(task, reason="查找最新有效资源", latest=True) if latest and not original_only else None
        report_progress("verify", task=task.get("taskname", ""), source="搜索结果" if replacement else "当前分享")
        # Recheck historical bans: older versions also banned temporary login errors.
        repaired = latest or original_only
        shareurl = task["shareurl"]
        if original_only:
            from app.sdk.common import normalize_share_url
            shareurl = normalize_share_url(shareurl)
            if not shareurl:
                print("原链接验证失败：请检查任务中的夸克分享链接")
                return
        pwd_id, passcode, pdir_fid, _ = self.extract_url(shareurl)
        try:
            token = {"status": 200, "data": {"stoken": replacement["stoken"]}} if replacement else self.get_stoken(pwd_id, passcode)
        except (requests.RequestException, ValueError) as exc:
            print(f"分享验证失败（{type(exc).__name__}），保留原链接，下次重试")
            return
        stoken = (token.get("data") or {}).get("stoken")
        if token.get("status") != 200 or not stoken:
            message = str(token.get("message") or "分享验证失败，请稍后重试")
            if is_expired_share(token):
                if task.get("shareurl_ban") != message:
                    add_notify(f"❌《{task['taskname']}》：{message}\n")
                task["shareurl_ban"] = message
                if original_only:
                    print(f"原链接验证失败：{message}")
                    return
                replacement = None if latest else self.repair_share(task)
                if not replacement:
                    return
                pwd_id, pdir_fid, stoken = (
                    replacement["pwd_id"], replacement["pdir_fid"], replacement["stoken"]
                )
                repaired = True
            else:
                print(f"分享验证失败：{message}；保留原订阅，下次重试")
                return
        else:
            task.pop("shareurl_ban", None)

        scan_state = {}
        if original_only and manual_latest is not None:
            scan_state["manual_latest"] = manual_latest
        auto_selected = task.get("resource_id") or any(
            isinstance(entry, dict) and entry.get("to_id") == pwd_id for entry in task.get("repair_history", [])
        )
        check_current = (not original_only and not replacement and (latest or auto_selected)
                         and not task.get("update_subdir_resave_mode"))
        if check_current and auto_selected:
            from app.sdk.common import normalize_share_url
            current_url = normalize_share_url(task["shareurl"])
            if not any(normalize_share_url(r.get("shareurl")) == current_url
                       and _has_title_evidence(task, r, task.get("search_aliases") or [])
                       for r in Config.resource_history(self.resource_history_path)):
                print("旧自动链接尚无匹配的资源帖标题记录，保留原链接，等待重新查帖确认")
                replacement = None if latest else self.repair_share(task, reason="重新核对资源帖标题")
                if not replacement:
                    return False
                pwd_id, pdir_fid, stoken = replacement["pwd_id"], replacement["pdir_fid"], replacement["stoken"]
                check_current, repaired = False, True
        if replacement and task.get("version_guard"):
            scan_state["version_confirmed"] = replacement.get("version_confirmed", False)
        updated_tree = self.dir_check_and_save(task, pwd_id, stoken, pdir_fid, scan_state=scan_state,
                                              check_current=bool(check_current), direct_only=bool(replacement))
        if scan_state.get("destination_failed"):
            return
        no_video = scan_state.get("complete") and not scan_state.get("has_video")
        if original_only and (not scan_state.get("complete") or no_video):
            reason = ("分享版本冲突或证据不足" if scan_state.get("version_blocked") else
                      task.get("shareurl_ban") or ("分享内没有视频文件" if no_video else "无法完整读取分享目录"))
            print(f"原链接转存未完成：{reason}")
            return
        if not repaired and (no_video or is_expired_share({"message": task.get("shareurl_ban", "")})):
            reason = ("分享版本冲突或证据不足" if scan_state.get("version_blocked") else
                      "分享不含视频" if no_video else "分享已失效")
            replacement = self.repair_share(task, reason=reason)
            if replacement:
                scan_state = {"version_confirmed": replacement.get("version_confirmed", False)}
                updated_tree = self.dir_check_and_save(
                    task, replacement["pwd_id"], replacement["stoken"], replacement["pdir_fid"],
                    scan_state=scan_state, direct_only=True
                )
                if scan_state.get("destination_failed"):
                    return
        if scan_state.get("version_blocked") and not scan_state.get("has_video"):
            print("本次没有可确认的目标版本，跳过转存及改名")
            return
        self.do_rename(updated_tree, task=task)
        if not original_only:
            self.repair_episode_gaps(task, updated_tree)
        if updated_tree.size(1) > 0:
            self.do_rename(updated_tree, task=task)
            print()
            add_notify(f"✅《{task['taskname']}》添加追更：\n{updated_tree}")
            return updated_tree
        else:
            print(f"任务结束：没有新的转存任务")
            return False

    def _scan_share_media(self, task, pwd_id, stoken, pdir_fid, subdir_path="", direct_only=False, *, version_confirmed=False):
        state = {"complete": False, "has_video": False, "directories": []}
        visited, count = set(), 0
        version = _ResourceVersion(task)

        def read(fid, depth, confirmed):
            nonlocal count
            report_progress("verify", task=task.get("taskname", ""), source="读取分享视频目录")
            if depth > 8 or len(visited) >= 100 or str(fid) in visited:
                raise ValueError("目录检查达到限制")
            visited.add(str(fid))
            options = {}
            if depth == 0 and version.enabled:
                options = {"_fetch_share": 1, "fetch_share_full_path": int(str(fid or 0) != "0")}
            response = self.get_detail(pwd_id, stoken, fid, max_pages=20, **options)
            if response.get("code") != 0:
                if is_expired_share(response):
                    task["shareurl_ban"] = response["message"]
                raise ValueError("分享目录读取失败")
            data = response.get("data") or {}
            files = data.get("list")
            if not share_listing_complete(response):
                raise ValueError("分享目录未完整读取")
            count += len(files)
            if count > 10000:
                raise ValueError("文件检查达到限制")
            if depth == 0 and version.enabled:
                _, labels = version.path_evidence(data, fid)
                confirmed = version.check_branch(state, confirmed, *labels)
                if confirmed is None:
                    return [], False
            filtered = version.filter_files(files, confirmed, state)
            # 即使边界文件被排除，也不得穿过用户指定的起始位置。
            start = task.get("startfid")
            if start and len(filtered) < len(files) and not any(item["fid"] == start for item in filtered):
                boundary = next((i for i, item in enumerate(files) if item["fid"] == start), len(files))
                before = {item["fid"] for item in files[:boundary]}
                filtered = [item for item in filtered if item["fid"] in before or item.get("dir")]
            return filtered, confirmed

        def visit(fid, path, confirmed, depth=0, include=True):
            files, confirmed = read(fid, depth, confirmed)
            archives = (_episode_archives(task, files, lambda child_fid: read(child_fid, depth + 1, confirmed)[0],
                                          startfid=task.get("startfid")) if include else None)
            if archives is not None and (direct_only or archives[1]):
                source_season, archives = archives
                for origin_fid in [fid, *(folder["fid"] for folder, _ in archives)]:
                    state.setdefault("archive_seasons", {})[str(origin_fid)] = source_season
                state["has_video"] = True
                state["directories"].append((fid, path, [item for item in files if not item.get("dir")]))
                state["directories"].extend((folder["fid"], path + "/" + folder["file_name"], items)
                                            for folder, items in archives)
                return
            if direct_only:
                files = [item for item in files if not item.get("dir")]
            # 延续单层包装目录直接展开到任务保存路径的行为。
            if depth == 0 and not path and len(files) == 1 and files[0].get("dir"):
                child_confirmed = version.check_branch(state, confirmed, files[0]["file_name"])
                if child_confirmed is not None:
                    visit(files[0]["fid"], path, child_confirmed, depth + 1, include)
                return
            state["has_video"] |= any(is_video_file(item) for item in files)
            if include:
                state["directories"].append((fid, path, files))
            for item in files:
                if item.get("dir"):
                    name = item["file_name"]
                    if name in (".", "..") or re.search(r"[\\/\x00-\x1f]", name):
                        raise ValueError("目录名称不安全")
                    folder_pattern = task.get("update_subdir") or ".*"
                    if folder_pattern in (MEDIA_PATTERN, task.get("pattern")):
                        folder_pattern = ".*"
                    selected = include and bool(re.search(folder_pattern, name))
                    child_confirmed = version.check_branch(state, confirmed, name)
                    if child_confirmed is not None:
                        visit(item["fid"], path + "/" + name, child_confirmed, depth + 1, selected)

        try:
            visit(pdir_fid, subdir_path, version_confirmed)
            state["complete"] = True
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f"媒体检查未完成（{type(exc).__name__}）；本次不转存，也不据此判断分享无视频")
        return state

    def _save_media_batch(self, items, destination_fid, pwd_id, stoken):
        response = self.save_file([f["fid"] for f in items], [f["share_fid_token"] for f in items],
                                  destination_fid, pwd_id, stoken)
        if response.get("code") == 0 and (response.get("data") or {}).get("task_id") is not None:
            response = self.query_task(response["data"]["task_id"])
            if response.get("code") == 0:
                return ((response.get("data") or {}).get("save_as") or {}).get("save_as_top_fids") or []
        return []

    def _checked_file_operation(self, response, message):
        if not isinstance(response, dict) or response.get("code") != 0:
            raise ValueError(message)
        data = response.get("data")
        task_id = data.get("task_id") if isinstance(data, dict) else None
        if task_id is not None and self.query_task(task_id).get("code") != 0:
            raise ValueError(message)

    def _recycle_upgrade_stage(self, task, stage_fid, stage_name):
        # 直到下次父目录确认消失才忘记此目录，避免缓存中的旧目录触发重复下载。
        task.setdefault("upgrade_cleanup", {})[str(stage_fid)] = stage_name
        try:
            response = self.ls_dir(stage_fid)
            data = response.get("data") if isinstance(response, dict) else None
            if not isinstance(data, dict) or response.get("code") != 0 or data.get("list") != []:
                raise ValueError("暂存目录非空或未能确认")
            self._checked_file_operation(self.delete([stage_fid]), "空暂存目录回收失败")
        except (requests.RequestException, ValueError, KeyError, TypeError):
            print("升级暂存目录尚未回收，下次运行将再次确认目录为空后清理")

    def _upgrade_video(self, task, item, rootpath, destination_fid, pwd_id, stoken, stage, stage_name, previous_ids, resume):
        target = item["file_name_re"]
        size = file_size_bytes(item.get("size"))

        def contents(fid, confirm=None, message="目录读取失败"):
            # 夸克的目录列表可能晚于写操作完成。
            for delay in (0, 0.5, 1) if confirm else (0,):
                if delay:
                    time.sleep(delay)
                response = self.ls_dir(fid)
                data = response.get("data") if isinstance(response, dict) else None
                files = data.get("list") if isinstance(data, dict) else None
                if isinstance(files, list) and response.get("code") == 0 and (not confirm or confirm(files)):
                    return files
            raise ValueError(message)

        def matches_source(f):
            return (not f.get("dir") and file_size_bytes(f.get("size")) == size
                    and not (item.get("md5") and f.get("md5") and item["md5"] != f["md5"]))

        def versions(files):
            matches = []
            for f in files:
                original = _owned_video_name(f)
                if is_video_file(dict(f, file_name=original)) and (
                        video_stem(original) == video_stem(target)
                        or (f["fid"] in previous_ids and original == item["file_name"])):
                    matches.append((f, original))
            return matches

        def winner_visible(files):
            return any(f["fid"] == winner["fid"] and f["file_name"] == target and matches_source(f)
                       for f in files)

        held = []
        unused_stage = None
        try:
            current = contents(destination_fid)
            winner = next((f for f in current if f["file_name"] == target and matches_source(f)), None)
            if resume:
                if not winner or winner["fid"] != resume["fid"] or not isinstance(resume.get("old"), dict):
                    raise ValueError("无法确认上次换入的视频")
                replaced = resume["old"]
                stage_name = resume["stage_name"]
                if (not re.fullmatch(r"\.qas-upgrade-[a-f0-9]{24}", stage_name)
                        or str(resume["stage_fid"]) in ("0", str(destination_fid))):
                    raise ValueError("上次暂存目录记录无效")
                stage_fid = next((f["fid"] for f in current if f.get("dir") is True
                                  and f["fid"] == resume["stage_fid"] and f["file_name"] == stage_name), None)
            else:
                if winner:
                    raise ValueError("目标目录已有等大的视频")
                if stage:
                    if stage.get("dir") is not True:
                        raise ValueError("暂存位置被占用")
                    stage_fid = stage["fid"]
                else:
                    result = self.mkdir(rootpath.rstrip("/") + "/" + stage_name)
                    if result.get("code") != 0:
                        raise ValueError("无法创建暂存目录")
                    stage_fid = result["data"]["fid"]
                if (not isinstance(stage_fid, (str, int)) or not stage_fid
                        or str(stage_fid) in ("0", str(destination_fid)) or stage_fid in previous_ids):
                    raise ValueError("暂存目录 ID 不符")
                if not stage:
                    unused_stage = stage_fid
                stage_files = contents(stage_fid)
                if not stage_files:
                    unused_stage = stage_fid
                    saved = self._save_media_batch([item], stage_fid, pwd_id, stoken)
                    if len(saved) != 1:
                        raise ValueError("未取得新文件 ID")
                    stage_files = contents(stage_fid, bool, "未能确认新文件已转存")
                    if (len(stage_files) != 1 or str(stage_files[0]["fid"]) != str(saved[0])
                            or stage_files[0]["fid"] in previous_ids):
                        raise ValueError("新文件 ID 未经目录确认")
                    if not matches_source(stage_files[0]):
                        self._checked_file_operation(self.delete(saved), "无法回收大小不符的暂存副本")
                        raise ValueError("暂存大小或校验值不符，下次重新转存")
                if (len(stage_files) != 1 or stage_files[0]["file_name"] not in (item["file_name"], target)
                        or not matches_source(stage_files[0])):
                    raise ValueError("暂存文件的名称或大小不符")
                unused_stage = None
                winner = stage_files[0]
                if winner["file_name"] != target:
                    self._checked_file_operation(self.rename(winner["fid"], target), "新文件更名失败")
                    contents(stage_fid, winner_visible, "新文件更名未确认")
                current = contents(destination_fid)
                old = versions(current)
                if any(f["fid"] not in previous_ids or file_size_bytes(f.get("size")) is None
                       or file_size_bytes(f["size"]) >= size for f, _ in old):
                    raise ValueError("目标目录已有更大、等大或大小未知的视频")
                # 旧任务遗留的 .bak 只参与大小比较，不能当成本次新建的备份回收或恢复。
                replaced = {str(f["fid"]): original for f, original in old if f["file_name"] == original}
                for f, original in old:
                    if f["file_name"] != original or original.casefold() != target.casefold():
                        continue
                    held.append((f["fid"], original))
                    self._checked_file_operation(self.rename(f["fid"], f"{original}.qas-{f['fid']}.bak"), "无法暂保同名旧版")
                task.setdefault("upgrade_pending", {})[target] = {
                    "fid": winner["fid"], "size": size, "old": replaced,
                    "stage_name": stage_name, "stage_fid": stage_fid}
                self._checked_file_operation(self.move_files([winner["fid"]], destination_fid), "移动新文件失败")
                current = contents(destination_fid, winner_visible, "目标目录中的新文件未确认")
            held.clear()
            if any(f["fid"] != winner["fid"] and
                   (file_size_bytes(f.get("size")) is None or file_size_bytes(f["size"]) >= size)
                   for f, _ in versions(current)):
                raise ValueError("目标目录版本已变更")
            old = [f["fid"] for f, original in versions(current) if f["fid"] != winner["fid"]
                   and replaced.get(str(f["fid"])) == original and file_size_bytes(f.get("size")) < size]
            if old:
                self._checked_file_operation(self.delete(old), "较小旧版回收失败")
            for fid in replaced:
                for field in ("aria2_pending", "rename_pending", "aria2_tracking"):
                    task.get(field, {}).pop(fid, None)
            if stage_fid:
                self._recycle_upgrade_stage(task, stage_fid, stage_name)
            task["upgrade_pending"].pop(target)
            if not task["upgrade_pending"]:
                task.pop("upgrade_pending")
            print(f"已更新较大视频：{target}，新版本 {format_bytes(size)}")
            return winner["fid"], list(replaced.values()) or [target]
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            if unused_stage:
                # 转存请求可能稍后完成，留到下一轮先尝试接续，换源后仅清理空目录。
                task.setdefault("upgrade_cleanup", {})[str(unused_stage)] = stage_name
            reason = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, requests.RequestException) else type(exc).__name__
            print(f"视频升级待重试：{target}（{reason}）")
        finally:
            for fid, original in held:
                try:
                    current = contents(destination_fid)
                    if (not any(f["file_name"] == original for f in current)
                            and any(f["fid"] == fid and f["file_name"] == f"{original}.qas-{fid}.bak" for f in current)):
                        self._checked_file_operation(self.rename(fid, original), "旧版还原失败")
                except (requests.RequestException, ValueError, KeyError, TypeError):
                    print(f"旧版仍保留在网盘：{original}，下次运行重试")

    def dir_check_and_save(self, task, pwd_id, stoken, pdir_fid="", subdir_path="", allowed_episode_fids=None,
                           scan_state=None, *, check_current=False, direct_only=False):
        tree = Tree()
        version_confirmed = (scan_state or {}).get("version_confirmed")
        if task.get("version_guard") and version_confirmed is None:
            url = task.get("shareurl", "")
            current, _, folder, _ = self.extract_url(url)
            if current == pwd_id and str(folder) == str(pdir_fid or 0):
                receipt = _version_receipt(task, url)
                version_confirmed = any(record.get("version_receipt") == receipt
                                        for record in Config.resource_history(self.resource_history_path))
        if check_current:
            scan = {"version_confirmed": bool(version_confirmed)}
            try:
                leaves = self._video_leaf_folders(pwd_id, stoken, pdir_fid or 0, scan, task)
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                print(f"原分享目录核验未完成（{type(exc).__name__}），本轮跳过转存")
                return tree
            if not leaves:
                if scan.get("expired_message"):
                    task["shareurl_ban"] = scan["expired_message"]
                if scan_state is not None:
                    scan_state.update(scan, complete=not scan.get("limited"), has_video=False)
                reason = ("版本冲突或证据不足" if scan.get("version_blocked") else
                          "目录核验未完成" if scan.get("limited") else "没有找到视频目录")
                print(f"原分享{reason}，保留任务链接，本轮跳过转存")
                return tree
            pdir_fid = leaves[0][0]
        state = self._scan_share_media(task, pwd_id, stoken, pdir_fid, subdir_path,
                                       direct_only=check_current or direct_only or allowed_episode_fids is not None,
                                       version_confirmed=bool(version_confirmed))
        if scan_state is not None:
            scan_state.update(state)
        if not state["complete"]:
            return tree
        if not state["has_video"]:
            if not state.get("version_blocked"):
                print("分享内没有视频文件，跳过其中的字幕和其他文件")
            return tree
        rootpath = re.sub(r"/{2,}", "/", f"/{task['savepath']}")
        tree.create_node(rootpath, pdir_fid, data={"is_dir": True})
        mr = MagicRename(CONFIG_DATA.get("magic_regex", {}))
        mr.set_taskname(task["taskname"])
        pattern, replace = mr.magic_regex_conv(task.get("pattern", ""), task.get("replace", ""))
        if task.get("update_subdir_resave_mode"):
            print("媒体白名单模式按文件检查子目录，不整目录删除重存")
        eligible = []
        skipped_2160p = 0
        for source_fid, _, source_files in state["directories"]:
            ambiguous = ambiguous_episodes(source_files)
            verified = (_episode_repair_files(task, source_files, set(allowed_episode_fids.values()), title_matched=True,
                                              source_season=state.get("archive_seasons", {}).get(str(source_fid)))
                        if allowed_episode_fids is not None else None)
            for item in source_files:
                if is_media_file(item):
                    video = is_video_file(item)
                    allowed = not video or re.search(pattern, item["file_name"])
                    if not allowed and "4k" in pattern.casefold() and "2160p" in item["file_name"].casefold():
                        skipped_2160p += 1
                    if video and verified is not None:
                        allowed = item["fid"] in verified and verified[item["fid"]] == allowed_episode_fids.get(item["fid"])
                    if allowed and mr.ambiguous_number(replace, item["file_name"], ambiguous):
                        print(f"集号无法确认，跳过 {item['file_name']}，避免错误命名或覆盖")
                    elif allowed:
                        renamed = mr.media_name(pattern, replace, item["file_name"])
                        # 严格模板解析失败时不能把无片名的发布文件直接转存、下载到公共目录。
                        if (video and renamed == item["file_name"] and "{TASKNAME}" in replace
                                and "{EXX}" in replace and re.match(r"^\s*S\d{1,2}E\d+", renamed, re.I)
                                and not video_name_matches_task(task["taskname"], renamed)):
                            print(f"重命名未完成：无法可靠识别集号，跳过无片名视频 {renamed}")
                            continue
                        eligible.append(dict(item, file_name_re=renamed))
                if item.get("fid") == task.get("startfid", ""):
                    break
        if skipped_2160p:
            print(f"保存规则跳过 {skipped_2160p} 个标有 2160p 的视频。若 4K 和 2160p 都要转存，请检查保存规则是否匹配两种写法。")
        if not eligible and not task.get("upgrade_cleanup"):
            return tree

        def destination_error(reason):
            if scan_state is not None:
                scan_state["destination_failed"] = True
            print(f"转存未完成：{reason}，本轮停止转存，下次运行重试")
            return tree

        destination_fid = self.savepath_fid.get(rootpath)
        if rootpath not in self.savepath_fid:
            try:
                existing = self.get_fids([rootpath])
                if existing:
                    destination_fid = existing[0]["fid"]
                else:
                    created = self.mkdir(rootpath)
                    if created.get("code") != 0:
                        return destination_error("无法创建媒体目录")
                    destination_fid = created["data"]["fid"]
            except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
                return destination_error("无法定位保存目录")
        if (type(destination_fid) not in (str, int) or not str(destination_fid).strip()
                or (str(destination_fid) == "0" and rootpath != "/")):
            return destination_error("保存目录标识异常")
        self.savepath_fid[rootpath] = destination_fid
        listing = self.ls_dir(destination_fid)
        if not isinstance(listing, dict) or listing.get("code") != 0 or not isinstance(listing.get("data"), dict):
            return destination_error("无法读取保存目录")
        existing_files = listing["data"].get("list")
        if (not isinstance(existing_files, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("file_name"), str) or not item["file_name"]
                for item in existing_files)):
            return destination_error("无法读取保存目录")
        if re.search(r"\{I+\}", replace):
            mr.set_dir_file_list(existing_files, replace)
            mr.sort_file_list(eligible)
        by_name = {item["file_name"]: item for item in existing_files}
        _discard_superseded_downloads(task, rootpath, by_name)
        cleanup = task.pop("upgrade_cleanup", {})
        if not isinstance(cleanup, dict):
            cleanup = {}
        if not isinstance(task.get("upgrade_pending"), dict):
            task.pop("upgrade_pending", None)
        names = by_name.keys()
        shared_path = rootpath == "/cartoon" or sum(
            other.get("savepath", "").rstrip("/") == rootpath.rstrip("/")
            for other in CONFIG_DATA.get("tasklist", [])
        ) > 1

        # 仅手动原链接提供本次分享的最新一集，不从历史下载记录反推应下载的集数。
        eligible = largest_video_versions(eligible)
        manual_latest = (scan_state or {}).get("manual_latest")
        latest_name = None
        if manual_latest is not None:
            title = re.escape(media_title(task["taskname"]))
            episode = re.compile(title + r"[ ._-]S(\d{1,3})E(\d{1,4})\.[^.]+", re.I)
            numbered = [(int(m[1]), int(m[2]), item["file_name_re"]) for item in eligible
                        if is_video_file(item) and (m := episode.fullmatch(item["file_name_re"])) and int(m[2])]
            if numbered:
                latest_name = max(numbered)[2]

        def add_saved(item, fid, replaced_names=()):
            fid = str(fid)
            if tree.contains(fid):
                return
            original, renamed = item["file_name"], item["file_name_re"]
            if original != renamed:
                task.setdefault("rename_pending", {})[fid] = {
                    "original": original, "renamed": renamed, "path": rootpath}
            data = {"file_name": original, "file_name_re": renamed, "fid": fid, "path": f"{rootpath}/{original}",
                    "is_dir": False, "obj_category": item.get("obj_category", "")}
            if size := file_size_bytes(item.get("size")):
                data["size"] = size
                if renamed == latest_name:
                    manual_latest.update(fid=fid, name=renamed, size=size)
            if replaced_names:
                data["replaced_video_names"] = list(replaced_names)
            tree.create_node(self._get_file_icon(item) + renamed, fid, parent=pdir_fid, data=data)

        videos = {}
        for existing in existing_files:
            old_name = _owned_video_name(existing)
            if is_video_file(dict(existing, file_name=old_name)):
                videos.setdefault(video_stem(old_name), []).append(existing)
        def recorded_video(f):
            record = task.get("rename_pending", {}).get(str(f["fid"]), {})
            return record.get("path") == rootpath and _owned_video_name(f) in (
                record.get("renamed"), record.get("original"))

        reserved = set()
        pending = []
        skipped_size = 0
        for item in eligible:
            original, renamed = item["file_name"], item["file_name_re"]
            video = is_video_file(item)
            versions = videos.get(video_stem(renamed), []) if video else []
            present = by_name.get(original)
            if present and present.get("dir"):
                present = None
            if present and renamed not in names and not versions:
                if shared_path and not ((item.get("md5") and item["md5"] == present.get("md5")) or recorded_video(present)):
                    print(f"保存目录已有同名文件 {original}，无法确认属于《{task['taskname']}》；跳过，避免改名或覆盖其他作品")
                    continue
                old_size = file_size_bytes(present.get("size"))
                if video and old_size and (file_size_bytes(item.get("size")) or 0) > old_size:
                    versions = [present]
            stage_key = f"{pwd_id}/{item['fid']}/{renamed}/{item.get('size')}"
            stage_name = ".qas-upgrade-" + hashlib.sha256(stage_key.encode()).hexdigest()[:24]
            if video and (versions or stage_name in names):
                incoming = file_size_bytes(item.get("size"))
                sizes = [file_size_bytes(v.get("size")) for v in versions]
                stage = by_name.get(stage_name)
                resume = task.get("upgrade_pending", {}).get(renamed)
                if (not isinstance(resume, dict) or not resume.get("fid")
                        or resume["fid"] != by_name.get(renamed, {}).get("fid")
                        or resume.get("size") != incoming):
                    resume = None
                if incoming is None or None in sizes:
                    print(f"保留已有视频：{renamed}，无法确认新旧文件的字节数")
                elif incoming > max(sizes, default=0) or (resume and incoming == max(sizes)):
                    if (shared_path and not video_name_matches_task(task["taskname"], renamed)
                            and not all(recorded_video(v) for v in versions)):
                        print(f"保留已有视频：共享目录中无法确认 {renamed} 属于《{task['taskname']}》")
                        continue
                    if stage:
                        cleanup.pop(str(stage["fid"]), None)
                    result = self._upgrade_video(task, item, rootpath, destination_fid, pwd_id, stoken,
                                                 stage, stage_name, {v["fid"] for v in versions}, resume)
                    if result:
                        fid, previous = result
                        add_saved(dict(item, file_name=renamed), fid, previous)
                else:
                    skipped_size += 1
                    saved = by_name.get(renamed)
                    if (renamed == latest_name and saved and saved.get("fid") and is_video_file(saved)
                            and incoming == max(sizes) == file_size_bytes(saved.get("size"))
                            and not stage and renamed not in task.get("upgrade_pending", {})):
                        manual_latest.update(fid=str(saved["fid"]), name=renamed, size=incoming)
                continue
            if renamed in reserved:
                continue
            if present and renamed not in names:
                add_saved(dict(item, size=present.get("size")), present["fid"])
            elif original in names or renamed in names:
                continue
            else:
                pending.append(item)
            reserved.add(renamed)

        for fid, name in cleanup.items():
            if not isinstance(name, str) or not re.fullmatch(r"\.qas-upgrade-[a-f0-9]{24}", name):
                continue
            stage = by_name.get(name)
            if (stage and stage.get("dir") is True and stage.get("fid") and str(stage["fid"]) == fid
                    and fid not in ("0", str(destination_fid))):
                self._recycle_upgrade_stage(task, stage["fid"], name)

        if skipped_size:
            print(f"跳过 {skipped_size} 个同名视频，已有版本大小相同或更大")
        for offset in range(0, len(pending), 100):
            batch = pending[offset:offset + 100]
            report_progress("transfer", task=task["taskname"], source="夸克网盘", query=f"本批 {len(batch)} 个媒体文件")
            saved = self._save_media_batch(batch, destination_fid, pwd_id, stoken)
            if len(saved) == len(batch):
                for item, fid in zip(batch, saved):
                    add_saved(item, fid)
            else:
                add_notify(f"❌《{task['taskname']}》媒体转存失败或结果不完整，下次重试")
        return tree

    def do_rename(self, tree, node_id=None, task=None):
        report_progress("rename", task=(task or {}).get("taskname", ""), source="夸克网盘")
        for node in tree.all_nodes():
            file = node.data or {}
            if file.get("is_dir", True) or not file.get("file_name_re"):
                continue
            original, renamed = file["file_name"], file["file_name_re"]
            if original != renamed:
                if file.get("renamed") or file.get("rename_failed"):
                    continue
                try:
                    response = self.rename(file["fid"], renamed)
                except (requests.RequestException, ValueError):
                    response = {"code": 1}
                if response.get("code") != 0:
                    file["rename_failed"] = True
                    print(f"重命名失败：{original} → {renamed}；保留原文件，下次运行重试")
                    continue
                print(f"重命名：{original} → {renamed}")
                file["renamed"] = True
            file["path"] = file["path"].rsplit("/", 1)[0] + "/" + renamed
            node.tag = self._get_file_icon({"obj_category": file.get("obj_category")}) + renamed
            if task is not None:
                task.get("rename_pending", {}).pop(str(file["fid"]), None)
                if not task.get("rename_pending"):
                    task.pop("rename_pending", None)

    def _get_file_icon(self, f):
        if f.get("dir"):
            return "📁"
        ico_maps = {
            "video": "🎞️",
            "image": "🖼️",
            "audio": "🎵",
            "doc": "📄",
            "archive": "📦",
            "default": "",
        }
        return ico_maps.get(f.get("obj_category"), "")


def verify_account(account):
    # 验证账号
    print(f"▶️ 验证第{account.index}个账号")
    if "__uid" not in account.cookie:
        print(f"💡 不存在cookie必要参数，判断为仅签到")
        return False
    else:
        account_info = account.init()
        if not account_info:
            add_notify(f"👤 第{account.index}个账号登录失败，cookie无效❌")
            return False
        else:
            print(f"👤 账号昵称: {account_info['nickname']}✅")
            return True


def format_bytes(size_bytes: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")
    i = 0
    while size_bytes >= 1024 and i < len(units) - 1:
        size_bytes /= 1024
        i += 1
    return f"{size_bytes:.2f} {units[i]}"


def do_sign(account):
    if not account.mparam:
        print("⏭️ 移动端参数未设置，跳过签到")
        print()
        return
    # 每日领空间
    growth_info = account.get_growth_info()
    if growth_info:
        VIP_MAP = {
            "NORMAL": "普通用户",
            "EXP_SVIP": "88VIP",
            "SUPER_VIP": "SVIP",
            "Z_VIP": "SVIP+",
        }
        growth_message = f"💾 {VIP_MAP.get(growth_info['member_type'], growth_info['member_type'])} 总空间：{format_bytes(growth_info['total_capacity'])}，签到累计获得：{format_bytes(growth_info['cap_composition'].get('sign_reward', 0))}"
        if growth_info["cap_sign"]["sign_daily"]:
            sign_message = f"📅 签到记录: 今日已签到+{int(growth_info['cap_sign']['sign_daily_reward']/1024/1024)}MB，连签进度({growth_info['cap_sign']['sign_progress']}/{growth_info['cap_sign']['sign_target']})✅"
            message = f"{sign_message}\n{growth_message}"
            print(message)
        else:
            sign, sign_return = account.get_growth_sign()
            if sign:
                sign_message = f"📅 执行签到: 今日签到+{int(sign_return/1024/1024)}MB，连签进度({growth_info['cap_sign']['sign_progress']+1}/{growth_info['cap_sign']['sign_target']})✅"
                message = f"{sign_message}\n{growth_message}"
                if (
                    str(
                        CONFIG_DATA.get("push_config", {}).get("QUARK_SIGN_NOTIFY")
                    ).lower()
                    == "false"
                    or os.environ.get("QUARK_SIGN_NOTIFY") == "false"
                ):
                    print(message)
                else:
                    message = message.replace("今日", f"[{account.nickname}]今日")
                    add_notify(message)
            else:
                print(f"📅 签到异常: {sign_return}")
    else:
        print("⏭️ 签到进度读取异常，可能登录失效，跳过签到")
    print()


def retry_pending_subscriptions(account, config_path):
    """Only verified pending intents become transfer tasks; cancellation wins over search results."""
    promoted = []
    records = Config.read_json(config_path).get("pending_subscriptions", [])
    due = [item for item in records if task_is_due(item["task"])]
    if len(due) < len(records):
        print(f"待查找订阅中 {len(records) - len(due)} 部未到运行日或已过截止日期，保留设置并跳过")
    if len(due) > 3:
        print(f"本日到期待查找订阅共 {len(due)} 部，本轮先重试最久未查找的 3 部，其余保留到下次定时运行")
    for snapshot in sorted(due, key=lambda item: item.get("last_attempt_at", ""))[:3]:
        with Config.locked(config_path):
            current = Config.read_json(config_path)
            records = current.get("pending_subscriptions", [])
            pending = next((item for item in records if item["id"] == snapshot["id"]), None)
            if pending is None:
                continue
            task = deepcopy(pending["task"])
            if not task_is_due(task):
                print(f"《{task['taskname']}》运行周期已修改，保留待查找订阅，等待任务运行日")
                continue
            if Config.existing_subscription(current.get("tasklist", []), task["resource_id"], task["taskname"], task.get("resource_type")):
                current["pending_subscriptions"] = [item for item in records if item["id"] != pending["id"]]
                Config.write_json(config_path, current)
                continue
            pending["last_attempt_at"] = datetime.now().isoformat(timespec="seconds")
            aria2 = current.get("plugins", {}).get("aria2", {})
            if task.get("addition", {}).get("aria2", {}).get("auto_download") and (
                    "-aria2" in os.getenv("PLUGIN_FLAGS", "").split(",")
                    or not isinstance(aria2, dict) or not all(aria2.get(key) for key in ("host_port", "secret", "dir"))):
                pending["last_error"] = "Aria2 配置不完整，待查找订阅已保留，请修复下载配置"
                Config.write_json(config_path, current)
                print(f"《{task['taskname']}》{pending['last_error']}")
                continue
            Config.write_json(config_path, current)
        report_progress("search", task=task["taskname"], source="自动重试待查找订阅")
        print(f"🔎《{task['taskname']}》继续自动查找可验证的资源")
        try:
            result = account.find_valid_resource(task, current)
        except (requests.RequestException, ValueError, TypeError) as exc:
            result = {"success": False, "error": f"本轮搜索异常（{type(exc).__name__}）"}
        with Config.locked(config_path):
            latest = Config.read_json(config_path)
            records = latest.get("pending_subscriptions", [])
            pending = next((item for item in records if item["id"] == snapshot["id"]), None)
            if pending is None:
                print(f"《{task['taskname']}》待查找订阅已取消，本次结果已丢弃")
                continue
            if not task_is_due(pending["task"]):
                print(f"《{task['taskname']}》运行周期已修改，本次不创建转存任务，等待任务运行日")
                continue
            candidate = result.get("candidate") or {}
            if not result.get("success") or not candidate.get("shareurl"):
                pending["last_error"] = "尚未找到经视频文件验证的匹配资源，将在下次定时运行继续查找"
                Config.write_json(config_path, latest)
                print(f"《{task['taskname']}》自动订阅未完成：{result.get('error') or pending['last_error']}")
                print("待查找订阅已保留，下次定时运行继续自动搜索")
                continue
            if not Config.existing_subscription(latest.get("tasklist", []), task["resource_id"], task["taskname"], task.get("resource_type")):
                task = deepcopy(pending["task"])
                task["shareurl"] = candidate["shareurl"]
                if candidate.get("search_aliases"):
                    task["search_aliases"] = candidate["search_aliases"]
                latest.setdefault("tasklist", []).append(task)
                promoted.append(task)
            latest["pending_subscriptions"] = [item for item in records if item["id"] != snapshot["id"]]
            Config.write_json(config_path, latest)
            Config.remember_resources(Config.resource_history_path(config_path), [task])
            print(f"《{task['taskname']}》已验证资源并保存订阅，将继续转存")
    return promoted


def do_save(account, tasklist=[], latest=False, *, scheduled=False, original_only=False):
    print(f"🧩 载入插件")
    plugins, CONFIG_DATA["plugins"], task_plugins_config = Config.load_plugins(
        CONFIG_DATA.get("plugins", {})
    )
    print()
    print(f"转存账号: {account.nickname}")
    # 获取全部保存目录fid
    due_tasks = [task for task in tasklist if task_is_due(task)]
    for task in due_tasks:
        apply_media_rename_defaults(task)
    account.update_savepath_fid(due_tasks)

    for plugin_name, plugin in plugins.items():
        if plugin.is_active and hasattr(plugin, "task_before"):
            tasklist = (
                plugin.task_before(tasklist=tasklist, account=account) or tasklist
            )

    # 执行任务
    for index, task in enumerate(tasklist):
        report_progress("task", task=task.get("taskname", ""), query=f"任务 {index + 1}/{len(tasklist)}")
        print()
        print(f"#{index+1}------------------")
        print(f"任务名称: {task['taskname']}")
        print(f"分享链接: {task['shareurl']}")
        print(f"保存路径: {task['savepath']}")
        if task.get("pattern"):
            print(f"正则匹配: {task['pattern']}")
        if task.get("replace"):
            print(f"正则替换: {task['replace']}")
        if task.get("update_subdir"):
            print(f"更子目录: {task['update_subdir']}")
        if task.get("runweek") or task.get("enddate"):
            print(
                f"运行周期: WK{task.get('runweek',[])} ~ {task.get('enddate','forever')}"
            )
        print()
        # 判断任务周期
        if not task_is_due(task):
            print("任务不在运行周期内，跳过" + ("；已失效分享待换源，等待任务运行日" if task.get("shareurl_ban") else ""))
        else:
            refresh = latest or (scheduled and task.get("auto_repair", CONFIG_DATA.get("auto_repair", True)))
            manual_latest = {}
            save_options = {"original_only": True} if original_only else {"latest": refresh}
            if original_only and "aria2" in plugins and (task.get("aria2_video_sizes") or task.get("aria2_tls_failures")):
                save_options["manual_latest"] = manual_latest
            is_new_tree = account.do_save_task(task, **save_options)
            if (original_only or task.get("version_guard")) and is_new_tree is None:
                continue

            # 补充任务的插件配置
            def merge_dicts(a, b):
                result = a.copy()
                for key, value in b.items():
                    if (
                        key in result
                        and isinstance(result[key], dict)
                        and isinstance(value, dict)
                    ):
                        result[key] = merge_dicts(result[key], value)
                    elif key not in result:
                        result[key] = value
                return result

            task["addition"] = merge_dicts(
                task.get("addition", {}), task_plugins_config
            )
            # 调用插件
            aria2_config = task["addition"].get("aria2", {})
            retry_download = aria2_config.get("auto_download") and (
                aria2_config.get("download_existing") or task.get("aria2_pending") or task.get("aria2_pending_dirs")
                or task.get("aria2_pending_upgrades") or task.get("aria2_tracking")
                or (manual_latest and "aria2" in plugins)
            )
            if is_new_tree or retry_download:
                print(f"🧩 调用插件")
                if aria2_config.get("auto_download") and "aria2" not in plugins:
                    print("Aria2下载: 插件未加载，请检查全局 Aria2 配置和 PLUGIN_FLAGS；下次运行将补交")
                    aria2_config["download_existing"] = True
                for plugin_name, plugin in plugins.items():
                    if hasattr(plugin, "run") and (
                        plugin_name == "aria2" or (is_new_tree and plugin.is_active)
                    ):
                        options = {}
                        report_progress("download" if plugin_name == "aria2" else "task", task=task["taskname"], source=plugin_name)
                        if plugin_name == "aria2":
                            if manual_latest:
                                options["manual_latest"] = manual_latest
                            options["shared_path"] = task["savepath"].rstrip("/") == "/cartoon" or sum(
                                other.get("savepath", "").rstrip("/") == task["savepath"].rstrip("/")
                                for other in CONFIG_DATA.get("tasklist", tasklist)
                            ) > 1
                        task = (
                            plugin.run(task, account=account, tree=is_new_tree, **options) or task
                        )
    print()
    print(f"===============插件收尾===============")
    for plugin_name, plugin in plugins.items():
        if plugin.is_active and hasattr(plugin, "task_after"):
            data = plugin.task_after(tasklist=tasklist, account=account)
            if data.get("tasklist"):
                CONFIG_DATA["tasklist"] = data["tasklist"]
            if data.get("config"):
                CONFIG_DATA["plugins"][plugin_name] = data["config"]
    print()


def _can_recover_tls(task, key, record):
    from plugins.aria2 import Aria2, valid_direct_record

    settings = task.get("addition", {}).get("aria2", {})
    if not settings.get("auto_download", True) or settings.get("pause"):
        return False
    if (not isinstance(record, dict) or record.get("cancelled") or record.get("confirmed")
            or not isinstance(record.get("fid"), str) or not record["fid"]
            or not isinstance(record.get("name"), str) or not is_video_file({"file_name": record["name"]})
            or not file_size_bytes(record.get("size"))
            or not isinstance(record.get("gid"), str) or not re.fullmatch(r"[a-fA-F0-9]{16}", record["gid"])):
        return False
    if "origin" in record and not valid_direct_record(record):
        return False
    previous = task.get("aria2_video_sizes", {}).get(key)
    if not Aria2._tls_history_allows(previous, record):
        return False
    return (key not in task.get("aria2_pending_upgrades", {})
            and record["fid"] not in task.get("aria2_pending", {})
            and record["fid"] not in task.get("aria2_tracking", {}))


def _tls_replacements(config, task, record):
    """仅匹配转存升级已明确替换的旧文件，不把同名历史待办当成换版。"""
    from scripts.recover_aria2_tls import RecoveryError, select_target

    try:
        target = select_target(config, record["gid"])
    except (RecoveryError, KeyError, TypeError, AttributeError):
        return
    if not target.managed:
        return
    for fid, entry in task.get("aria2_pending", {}).items():
        if (not isinstance(entry, dict) or not isinstance(entry.get("path"), str)
                or not isinstance(fid, str) or not fid.strip() or fid in ("0", target.fid)
                or not isinstance(entry.get("replaced_video_names"), list)
                or target.name not in entry["replaced_video_names"]
                or (file_size_bytes(entry.get("size")) or 0) <= target.size):
            continue
        folder, name = posixpath.split(entry["path"])
        if (folder == target.cloud_dir and not re.search(r"[\\:\x00-\x1f]", name)
                and is_video_file({"file_name": name}) and video_stem(name) == video_stem(target.name)):
            yield fid, entry


def next_tls_recovery(config):
    """只处理本程序明确排队的直下视频和零字节握手中断，不从旧下载历史推断。"""
    if (not os.environ.get("QAS_ARIA2_LOCAL_DIR") or "-aria2" in os.environ.get("PLUGIN_FLAGS", "").split(",")
            or not config.get("cookie") or not config.get("plugins", {}).get("aria2")):
        return None
    for task in config.get("tasklist", []):
        for key, record in task.get("aria2_tls_failures", {}).items():
            if isinstance(record, dict) and "retry_after" in record:
                due = record["retry_after"]
                if type(due) not in (int, float) or not 0 <= due <= time.time():
                    continue
            # 旧版没有 attempt_timeout 时可重新领取。新版仅允许已绑定临时文件的
            # 记录在恢复进程意外退出后续传一次。运行管理器和子进程分别持有互斥锁。
            if (_can_recover_tls(task, key, record) and not record.get("failed")
                    and ("attempt_timeout" not in record or
                         (isinstance(record.get("checkpoint"), dict) and not record.get("resumed")))):
                return task, key, record
    return None


def recover_tls_download(config_path):
    # 管理进程意外退出时，仍须等正在写入的下载子进程释放锁。
    with Config.locked(os.fspath(config_path) + ".tls-worker"):
        return _recover_tls_download(config_path)


def _recover_tls_download(config_path):
    from scripts.recover_aria2_tls import RecoveryError, TransportError, recover, recovery_timeout

    with Config.locked(config_path):
        config = Config.read_json(config_path)
        selected = next_tls_recovery(config)
        if not selected:
            return True
        task, key, record = selected
        deferred = record.pop("retry_after", None)
        interrupted = "attempted_at" in record
        checkpoint = record.get("checkpoint")
        if checkpoint is not None:
            record["resumed"] = True
        record["attempted_at"] = time.time()
        record["attempt_timeout"] = recovery_timeout(file_size_bytes(record["size"]))
        Config.write_json(config_path, config)

    def claimed_task(current):
        matches = [other for other in current.get("tasklist", [])
                   if other.get("aria2_tls_failures", {}).get(key) == record]
        return matches[0] if len(matches) == 1 else None

    def remember(binding):
        with Config.locked(config_path):
            current = Config.read_json(config_path)
            other = claimed_task(current)
            if not other or not _can_recover_tls(other, key, record):
                raise RecoveryError("下载记录已变化，停止写入")
            record["checkpoint"] = binding
            other["aria2_tls_failures"][key] = record
            Config.write_json(config_path, current)

    name = record["name"]
    direct = record.get("origin") == "direct"
    label = "HTTPS 直下" if direct else "HTTPS 下载恢复"
    report_progress("download", task=task.get("taskname", ""), source=label, query=name)
    if checkpoint is not None:
        print("上次恢复已中断，正在核对已绑定的临时文件和网盘摘要")
    elif deferred is not None:
        print("网络重试等待已结束，重新核对网盘文件和下载队列")
    elif interrupted:
        print("上版恢复任务已中断，重新核对，不复用旧版临时文件")
    print(f"{label}：正在核对 {name}，{'编号' if direct else 'GID'} 尾号 {record['gid'][-5:]}")
    try:
        # 网络传输不占配置锁。最后核对、发布本地文件和写入完成记录期间阻止并发配置修改。
        with ExitStack() as stack:
            def check_current():
                current = Config.read_json(config_path)
                other = claimed_task(current)
                if (not other or any(other.get(k) != task.get(k) for k in ("taskname", "savepath"))
                        or other.get("addition", {}).get("aria2", {}).get("save_path")
                        != task.get("addition", {}).get("aria2", {}).get("save_path")
                        or current.get("cookie") != config.get("cookie")
                        or current.get("plugins", {}).get("aria2") != config["plugins"]["aria2"]
                        or not _can_recover_tls(other, key, record)):
                    raise RecoveryError("任务、账号或下载状态已变化，停止写入")
                if any(_tls_replacements(current, other, record)):
                    raise RecoveryError("网盘已有更大版本待下载，停止发布旧版")

            def before_publish():
                stack.enter_context(Config.locked(config_path))
                check_current()

            target = recover(config, record["gid"], True, before_publish=before_publish,
                             checkpoint=checkpoint, remember=remember, check_current=check_current,
                             deadline=time.monotonic() + record["attempt_timeout"])
            current = Config.read_json(config_path)
            other = claimed_task(current)
            del other["aria2_tls_failures"][key]
            if not other["aria2_tls_failures"]:
                del other["aria2_tls_failures"]
            other.setdefault("aria2_video_sizes", {})[key] = {
                "name": target.name, "size": target.size, "gid": target.gid, "confirmed": True,
                "transport": "direct" if direct else "https"}
            Config.write_json(config_path, current)
        print(f"{label}：已通过大小和整文件校验，已保存到 {target.remote_path}")
        return True
    except Exception as exc:
        reason = str(exc) if isinstance(exc, RecoveryError) else type(exc).__name__
        retry = None
        with Config.locked(config_path):
            current = Config.read_json(config_path)
            other = claimed_task(current)
            if other:
                receipt = other["aria2_tls_failures"][key]
                if isinstance(exc, TransportError):
                    if exc.retained is False:
                        receipt.pop("checkpoint", None)
                    if receipt.get("checkpoint"):
                        receipt["resume_ready"] = True
                    count = receipt.get("retry_count", 0)
                    if type(count) is int and 0 <= count < 2:
                        retry = (120, 600)[count]
                        receipt.update(retry_count=count + 1, retry_after=time.time() + retry)
                        receipt.pop("attempt_timeout", None)
                        receipt.pop("resumed", None)
                if retry is None:
                    receipt["failed"] = True
                Config.write_json(config_path, current)
        if retry is not None:
            print(f"{label}未完成：{reason}。已安排 {retry // 60} 分钟后重新核验（第 {count + 1}/2 次）")
        else:
            print(f"{label}未完成：{reason}。已停止自动重试，保留已有文件")
        return False


def download_followups(config):
    """复核已提交的下载，并放行因旧版 HTTPS 恢复而暂挂的明确换版。"""
    if "-aria2" in os.environ.get("PLUGIN_FLAGS", "").split(","):
        return
    has_mount = bool(os.environ.get("QAS_ARIA2_LOCAL_DIR"))
    now = time.time()
    for task in config.get("tasklist", []):
        if not task.get("addition", {}).get("aria2", {}).get("auto_download", True):
            continue
        pending = task.get("aria2_pending", {})
        if not isinstance(pending, dict):
            continue
        retries = {fid: entry for fid, entry in pending.items()
                   if isinstance(entry, dict) and entry.get("attempt") and "retry_stage" in entry
                   and (not entry["retry_stage"] or has_mount) and entry.get("retry_after", 0) <= now}
        if has_mount and pending:
            tracking = task.get("aria2_tracking", {})
            for key, record in task.get("aria2_tls_failures", {}).items():
                if (not _can_recover_tls(task, key, record) or record.get("failed") is not True
                        or any(isinstance(row, dict) and isinstance(row.get("name"), str)
                               and video_stem(row["name"]) == video_stem(record["name"]) for row in tracking.values())):
                    continue
                replacements = list(_tls_replacements(config, task, record))
                if len(replacements) != 1:
                    continue
                fid, entry = replacements[0]
                if (fid not in tracking and fid not in task.get("rename_pending", {})
                        and not any(entry.get(k) for k in ("cancelled", "confirmed", "stage", "attempt",
                                                         "tls_replacement_attempted"))):
                    retries[fid] = entry
        tracking_due = any(not isinstance(row, dict) or row.get("publish_retry_after", 0) <= now
                           for row in task.get("aria2_tracking", {}).values())
        if retries or tracking_due or (has_mount and task.get("aria2_pending_upgrades")):
            yield task, retries


def check_downloads(config_path):
    from plugins.aria2 import Aria2
    config = Config.read_json(config_path)
    cookies = Config.get_cookies(config.get("cookie")) or []
    settings = config.get("plugins", {}).get("aria2", {})
    if not cookies or not settings:
        return
    plugin = Aria2(**settings)
    if not plugin.is_active:
        print("Aria2下载: RPC 连接失败，下次继续复核")
        return
    account = Quark(cookies[0])
    for task, retries in download_followups(config):
        work = deepcopy(task)
        work["aria2_pending"] = deepcopy(retries)
        # 换版暂挂项尚未提交过。若本次补交失败，保留它等原任务运行，不再每两分钟尝试。
        for entry in work["aria2_pending"].values():
            if not entry.get("attempt"):
                entry["tls_replacement_attempted"] = True
        work.pop("aria2_pending_dirs", None)
        work.setdefault("addition", {}).setdefault("aria2", {})["download_existing"] = False
        shared = sum(other.get("savepath", "").rstrip("/") == task["savepath"].rstrip("/")
                     for other in config["tasklist"]) > 1
        report_progress("download", task=task["taskname"], source="Aria2")
        plugin.run(work, account=account, tree=None, shared_path=shared)
        # 逐任务保存回执，不能用筛选后的重试队列覆盖其余待提交文件。
        pending = {fid: entry for fid, entry in task.get("aria2_pending", {}).items() if fid not in retries}
        for receipt in work.get("aria2_tls_failures", {}).values():
            # 复核时隐藏了普通待办。同一文件的旧待办不能挡住刚交接给 HTTPS 的任务。
            if isinstance(receipt, dict) and receipt.get("fid") in pending:
                fid = receipt["fid"]
                entry = pending[fid]
                if (os.path.basename(plugin._entry_path(entry)) == receipt.get("name")
                        and plugin._entry_size(entry) == plugin._entry_size(receipt)):
                    del pending[fid]
        pending.update(work.get("aria2_pending", {}))
        if pending:
            work["aria2_pending"] = pending
        updated = task.copy()
        for field in ("aria2_pending", "aria2_tracking", "aria2_pending_upgrades", "aria2_video_sizes", "aria2_tls_failures"):
            if field in work:
                updated[field] = work[field]
            else:
                updated.pop(field, None)
        if task != updated:
            with Config.locked(config_path):
                current = Config.read_json(config_path)
                if Config.merge_task_state(current, task, updated, run_start=config):
                    Config.write_json(config_path, current)


def main():
    report_progress("start", task="读取配置")
    global CONFIG_DATA
    start_time = datetime.now()
    print(f"===============程序开始===============")
    print(f"⏰ 执行时间: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print()
    # 读取启动参数
    config_path = sys.argv[1] if len(sys.argv) > 1 else "quark_config.json"
    if os.environ.get("QAS_RECOVER_TLS") == "1":
        if not recover_tls_download(config_path):
            raise SystemExit(1)
        report_progress("finish")
        return
    if os.environ.get("QAS_CHECK_DOWNLOADS") == "1":
        check_downloads(config_path)
        report_progress("finish")
        return
    # 推送测试
    if os.environ.get("QUARK_TEST", "").lower() == "true":
        print(f"===============通知测试===============")
        CONFIG_DATA["push_config"] = json.loads(os.environ.get("PUSH_CONFIG"))
        send_ql_notify(
            "【夸克自动转存】",
            f"通知测试\n\n{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        )
        print()
        if cookies := json.loads(os.environ.get("COOKIE", "[]")):
            print(f"===============转存测试===============")
            accounts = Quark(cookies[0])
            accounts.do_save_check("https://pan.quark.cn/s/1ed94d530d63", "/来自：分享")
            print()
        return
    # 从环境变量中获取 TASKLIST
    tasklist_from_env = []
    if tasklist_json := os.environ.get("TASKLIST"):
        try:
            tasklist_from_env = json.loads(tasklist_json)
        except Exception as e:
            print(f"从环境变量解析任务列表失败 {e}")
    manual_mode = os.environ.get("QAS_MANUAL_RUN")
    if manual_mode == "original" and (not isinstance(tasklist_from_env, list) or len(tasklist_from_env) != 1
                                      or not isinstance(tasklist_from_env[0], dict)
                                      or not isinstance(tasklist_from_env[0].get("shareurl"), str)
                                      or not tasklist_from_env[0]["shareurl"].strip()):
        print("运行原链接失败：请选择一个带分享链接的任务")
        return
    # 检查本地文件是否存在，如果不存在就下载
    if not os.path.exists(config_path):
        if os.environ.get("QUARK_COOKIE"):
            print(
                f"⚙️ 读取到 QUARK_COOKIE 环境变量，仅签到领空间。如需执行转存，请删除该环境变量后配置 {config_path} 文件"
            )
            cookie_val = os.environ.get("QUARK_COOKIE")
            cookie_form_file = False
        else:
            print(f"⚙️ 配置文件 {config_path} 不存在❌，正远程从下载配置模版")
            config_url = f"{GH_PROXY}https://raw.githubusercontent.com/Cp0204/quark_auto_save/main/quark_config.json"
            if Config.download_file(config_url, config_path):
                print("⚙️ 配置模版下载成功✅，请到程序目录中手动配置")
            return
    else:
        print(f"⚙️ 正从 {config_path} 文件中读取配置")
        with Config.locked(config_path):
            CONFIG_DATA = Config.read_json(config_path)
            original_config = deepcopy(CONFIG_DATA)
            Config.breaking_change_update(CONFIG_DATA)
            if original_config.get("download_defaults_version") != CONFIG_DATA.get("download_defaults_version"):
                Config.write_json(config_path, CONFIG_DATA)
                original_config = deepcopy(CONFIG_DATA)
        cookie_val = CONFIG_DATA.get("cookie")
        cookie_form_file = True
    # 获取cookie
    cookies = Config.get_cookies(cookie_val)
    if not cookies:
        print("❌ cookie 未配置")
        return
    accounts = [Quark(cookie, index) for index, cookie in enumerate(cookies)]
    if cookie_form_file:
        history_path = Config.resource_history_path(config_path)
        Config.remember_resources(history_path, CONFIG_DATA.get("tasklist", []))
        for account in accounts:
            account.resource_history_path = history_path
            account.search_health_path = Config.search_health_path(config_path)
    # 签到
    report_progress("signin", task="账号检查与签到")
    print(f"===============签到任务===============")
    if tasklist_from_env:
        verify_account(accounts[0])
    else:
        for account in accounts:
            verify_account(account)
            do_sign(account)
    print()
    # 转存
    if accounts[0].is_active and cookie_form_file:
        print(f"===============转存任务===============")
        # 任务列表
        if tasklist_from_env:
            # 临时运行不能凭同名任务接管另一条未保存分享的下载。
            Config.restore_transfer_state(tasklist_from_env, CONFIG_DATA.get("tasklist", []), allow_source_change=False)
            originals = deepcopy(tasklist_from_env)
            if manual_mode == "original":
                tasklist_from_env[0].pop("runweek", None)
                tasklist_from_env[0].pop("enddate", None)
                do_save(accounts[0], tasklist_from_env, original_only=True)
            else:
                do_save(accounts[0], tasklist_from_env, **({"latest": True} if manual_mode == "1" else {}))
            for original, updated in zip(originals, tasklist_from_env):
                Config.merge_task_state(CONFIG_DATA, original, updated)
        else:
            retry_pending_subscriptions(accounts[0], config_path)
            with Config.locked(config_path):
                CONFIG_DATA = Config.read_json(config_path)
                original_config = deepcopy(CONFIG_DATA)
                Config.breaking_change_update(CONFIG_DATA)
            latest_cookies = Config.get_cookies(CONFIG_DATA.get("cookie")) or []
            if (latest_cookies and isinstance(latest_cookies[0], str)
                    and latest_cookies[0].strip() == cookies[0].strip()):
                run_options = {"latest": True} if manual_mode == "1" else {"scheduled": True}
                do_save(accounts[0], CONFIG_DATA.get("tasklist", []), **run_options)
            else:
                print("运行期间 Cookie 已修改，本轮停止转存，下次运行将重新验证账号")
        print()
    # 通知
    if NOTIFYS:
        notify_body = "\n".join(NOTIFYS)
        print(f"===============推送通知===============")
        send_ql_notify("【夸克自动转存】", notify_body)
        print()
    if cookie_form_file:
        # 网络任务执行期间用户可能新增或修改订阅，仅合并未发生冲突的运行状态。
        with Config.locked(config_path):
            latest = Config.read_json(config_path)
            Config.merge_runtime_state(latest, original_config, CONFIG_DATA)
            Config.write_json(config_path, latest)
            if accounts[0].is_active:
                before = originals if tasklist_from_env else original_config.get("tasklist", [])
                submitted = Config.tracked_gids(tasklist_from_env or CONFIG_DATA.get("tasklist", [])) - Config.tracked_gids(before)
                missing = submitted - Config.tracked_gids(latest.get("tasklist", []))
                if missing:
                    print(f"Aria2下载: {len(missing)} 个新下载的跟踪记录保存失败，任务可能未保存、已变更或重复。"
                          "请保留 Aria2 记录和临时文件，按本次提交的 GID 核对，避免重复下载")
            CONFIG_DATA = latest

    report_progress("finish")
    print(f"===============程序结束===============")
    duration = datetime.now() - start_time
    print(f"😃 运行时长: {round(duration.total_seconds(), 2)}s")
    print()


if __name__ == "__main__":
    main()
