"""转存、候选验证和下载共用的文件类型白名单。"""

import os
import re

VIDEO_EXTENSIONS = ("mp4", "mkv", "mov", "m4v", "avi", "ts", "m2ts", "mts", "wmv", "flv", "webm", "mpg", "mpeg", "rmvb", "rm", "vob", "ogv", "3gp")
SUBTITLE_EXTENSIONS = ("srt", "ass", "ssa", "vtt", "sub", "idx", "sup", "smi", "sami", "ttml", "dfxp", "scc")
MEDIA_PATTERN = r"(?i).*\.(?:" + "|".join(VIDEO_EXTENSIONS + SUBTITLE_EXTENSIONS) + r")$"


def media_title(title):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title).strip(" .")


def file_size_bytes(value):
    """网盘和下载器均以字节计数，缺失或无效的大小不能用于覆盖文件。"""
    if isinstance(value, str):
        if not re.fullmatch(r"[0-9]{1,20}", value):
            return None
        value = int(value)
    return value if type(value) is int and value > 0 else None


def video_stem(name):
    # 仅比较时统一 S01E4 与 S01E04，保留用户实际设置的重命名格式。
    return re.sub(r"(s\d{1,2}e)([1-9])$", r"\g<1>0\2", os.path.splitext(name)[0].casefold())


def video_name_matches_task(taskname, filename):
    title = media_title(taskname)
    return bool(title and re.search(r"(?:^|[\W_])" + re.escape(title) + r"(?=$|[\W_]|S\d+E)", filename, re.I))


def largest_video_versions(items):
    """按最终片名选择视频；相同大小保留第一次出现的版本，字幕独立保留。"""
    winners = {}
    for item in items:
        if is_video_file(item):
            stem = video_stem(item.get("file_name_re") or item["file_name"])
            size = file_size_bytes(item.get("size")) or 0
            if stem not in winners or size > winners[stem][0]:
                winners[stem] = (size, item)
    return [item for item in items if not is_video_file(item)
            or winners[video_stem(item.get("file_name_re") or item["file_name"])][1] is item]


def is_video_file(item):
    name, dot, extension = str(item.get("file_name", "")).rpartition(".")
    return not item.get("dir", item.get("is_dir", False)) and bool(name and dot) and extension.casefold() in VIDEO_EXTENSIONS


def is_media_file(item):
    name, dot, extension = str(item.get("file_name", "")).rpartition(".")
    return not item.get("dir", item.get("is_dir", False)) and bool(name and dot) and extension.casefold() in VIDEO_EXTENSIONS + SUBTITLE_EXTENSIONS
