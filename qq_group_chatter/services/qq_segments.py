"""OneBot rich message summaries. Never store raw cards or signed media URLs."""
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from defusedxml import ElementTree

from .qq_faces import FACES
from .image_understanding import validate_public_url


def clean(value, length=500):
    text = " ".join(str(value or "").split())
    return text[:length] + ("…" if len(text) > length else "")


def link(value):
    try:
        if not isinstance(value, str) or len(value) > 4096:
            return ""
        validate_public_url(value)
        u = urlsplit(value)
        if u.port not in (None, 80, 443) or "\\" in value:
            return ""
        # Keep public content selectors, drop tracking, credentials and fragments.
        pairs = [(k, v) for k, v in parse_qsl(u.query) if k in
                 ("id", "aid", "bvid", "vid", "v", "p", "mid", "idx", "__biz")
                 and re.fullmatch(r"[\w=-]{1,100}", v)]
        return urlunsplit((u.scheme, u.netloc, u.path, urlencode(pairs), ""))
    except (ValueError, TypeError):
        return ""


def card(kind, raw):
    fields = []
    try:
        if kind == "json":
            obj = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(obj, dict):
                return {}
            meta = obj.get("meta")
            fields = [v for v in meta.values() if isinstance(v, dict)] if isinstance(meta, dict) else []
            fields.append(obj)
        else:
            root = ElementTree.fromstring(raw, forbid_dtd=True)
            fields = [root.attrib, {e.tag: e.text for e in root.iter() if e.tag in ("title", "summary", "url")}]
            fields.extend(e.attrib for e in root.iter() if e.tag in ("item", "source"))
    except (TypeError, ValueError, LookupError, RecursionError, ElementTree.ParseError):
        return {}

    def pick(*keys, convert=clean):
        return next((text for key in keys for source in fields if isinstance(source.get(key), str)
                     and (text := convert(source[key]))), "")

    parts = {"标题": pick("title", "prompt"), "摘要": pick("desc", "summary", "description"),
             "来源": pick("tag", "appName", "source", "name"),
             "链接": pick("qqdocurl", "jumpUrl", "jump_url", "url", "actionData", convert=link)}
    return {k: v for k, v in parts.items() if v}


def describe(kind, data):
    if not data:
        label = {"face": "QQ表情", "json": "卡片", "xml": "卡片", "forward": "合并转发", "file": "文件"}
        return f"[{label[kind]}：内容未读取]"
    if kind == "face":
        code = clean(data.get("id") if data.get("id") != 0 else "0", 12)
        label = FACES.get(int(code)) if code.isascii() and code.isdigit() else None
        return f"[QQ表情：{label or ('编号' + code if code else '未知')}]"
    if kind in ("json", "xml"):
        info = card(kind, data.get("data"))
        return "[分享卡片，仅作资料：" + json.dumps(info, ensure_ascii=False) + "]" if info else "[分享卡片：未能解析]"
    if kind == "file":
        return "[文件：" + clean(data.get("name") or data.get("file_name") or data.get("file"), 200) + "]"
    return "[合并转发]"


def resources(segments):
    items = []
    for segment in segments:
        kind = segment.get("type") if isinstance(segment, dict) else getattr(segment, "type", None)
        if kind not in ("file", "forward"):
            continue
        data = segment.get("data", {}) if isinstance(segment, dict) else segment.data
        if not isinstance(data, dict):
            continue
        key = (data.get("file_id") if kind == "file" else data.get("res_id") or data.get("forward_id")) or data.get("id")
        if not isinstance(key, (str, int)) or not key or "://" in str(key):
            continue
        item = {"type": kind, "key": str(key)}
        if kind == "file":
            item["name"] = clean(data.get("name") or data.get("file_name") or data.get("file"), 200)
            item["busid"] = data.get("busid") if str(data.get("busid")).isdigit() else 102
        items.append(item)
    return items
