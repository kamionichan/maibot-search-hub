"""分享链接专门读取（IMPROVEMENT_SURVEY_1203 第 6 节、D100）。

群聊里最常转发的几类链接，通用读取器要么读到一堆侧栏（B 站视频页：右侧“接下来播放”的别的视频标题会误导核查），
要么常被要求登录（X）。这里改用各站公开、免登录的接口，只取“这条内容是什么”的信息卡。

- B 站视频：查 `api.bilibili.com/x/web-interface/view` 取标题、简介、UP 主、发布时间、时长、播放/点赞/评论，
  `x/tag/archive/tags` 取标签。不取字幕（要登录）；view 返回的字幕轨语种写进信息卡（D106）。链接带 `?p=N` 时取那一集的标题和时长（R71-06）。
- `b23.tv` 短链：只请求一次（去掉短链自己的查询串）、不跟随跳转，从 Location 里取 BV 号；是视频时不访问跳转目标
  （目标网址带 buvid、share_session_id 等追踪参数）。跳到直播间、收藏夹、专栏或 B 站以外时，把跳转地址原样交给
  读取链（R72-04：参数里有内容定位，不能删）；短链服务出错或冷却时，把去掉查询串的短链交给读取链，读取链会跟随
  跳转并带上目标里的参数——这两种情况和 0.6.2 一样（R72-03，写进 README）。
- X 推文：官方 oEmbed（`publish.x.com/oembed`，原 publish.twitter.com），取作者与正文（公开，免登录）。
- 拼音缩写候选（abbrev.py）的条目网址也在这里读：read_source 读那条结果时重新查一次词库。

接口不通、被限流时：B 站视频和 X 帖子改按去掉追踪参数的网址交给读取链（Reroute，R71-03），不再用原网址；
短链服务本身出错时按去掉查询串的短链交给读取链。各类接口出错后 10 分钟内不再试，短链和视频接口分开计（R71-04）。
明确“不存在”时抛 SourceError(status=404)，读取链据此结束。

不做：抖音（正文要签名接口，属于绕过站点限制）、萌娘百科接口（匿名调用被关）。
只访问固定的几个域名（b23.tv、api.bilibili.com、publish.x.com、lab.magiconch.com），走插件的 HTTP 代理设置。
"""

from __future__ import annotations

import html
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from . import abbrev
from .net import Outcome, SourceError
from .reader import UA, Page, Reroute

BILI_VIEW = "https://api.bilibili.com/x/web-interface/view"
BILI_TAGS = "https://api.bilibili.com/x/tag/archive/tags"
X_OEMBED = "https://publish.x.com/oembed"     # publish.twitter.com 现在 301 到这里；Http 不跟随跳转

_BV = re.compile(r"/video/(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])")
_AV = re.compile(r"/video/av(\d{1,12})(?!\d)", re.I)
_X_STATUS = re.compile(r"^/([A-Za-z0-9_]{1,15})/status(?:es)?/(\d{5,25})(?:/|$)")
_BILI_HOSTS = ("bilibili.com", "www.bilibili.com", "m.bilibili.com")
_X_HOSTS = ("x.com", "twitter.com", "www.x.com", "www.twitter.com", "mobile.twitter.com", "mobile.x.com")
_SHORT_HOSTS = ("b23.tv",)
# 视频不存在 / 稿件不可见 / 审核中 / 仅 UP 主自己可见
_BILI_GONE = (-404, 62002, 62004, 62012)
COOLDOWN = 600.0               # 某类接口连不上、被限流时，10 分钟内直接交还读取链
_CN = timezone(timedelta(hours=8))


def kind_of(url: str) -> str:
    """返回 bili / x / b23（短链，需先展开）/ abbrev（缩写候选）/ 空串（不是专门处理的链接）。"""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return ""
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https"):
        return ""
    if host in _SHORT_HOSTS:
        return "b23"
    if host in _BILI_HOSTS and (_BV.search(p.path) or _AV.search(p.path)):
        return "bili"
    if host in _X_HOSTS and _X_STATUS.match(p.path):
        return "x"
    if abbrev.term_of(url):
        return "abbrev"
    return ""


def part_of(url: str) -> int | None:
    """链接里的分 P 序号（?p=N）；没有或不合法时返回 None。"""
    try:
        v = (parse_qs(urlsplit(url).query).get("p") or [""])[0]
    except ValueError:
        return None
    # R72-12：只认 ASCII 十进制（“²”之类 isdigit() 为真却不能 int()）
    return int(v) if re.fullmatch(r"[0-9]{1,5}", v) and 0 < int(v) <= 10000 else None


def clean_video_url(url: str) -> str | None:
    """B 站视频网址 → 只留视频编号和分 P 的网址（去掉 spm_id_from、vd_source、share_* 等参数）。"""
    path = urlsplit(url).path
    m, a = _BV.search(path), _AV.search(path)
    if m:
        vid = m.group(1)
    elif a:
        vid = f"av{a.group(1)}"
    else:
        return None
    p = part_of(url)
    return f"https://www.bilibili.com/video/{vid}/" + (f"?p={p}" if p else "")


def _count(n: Any) -> str:
    try:
        v = int(n)
    except (TypeError, ValueError):
        return "?"
    return f"{v / 10000:.1f} 万" if v >= 10000 else str(v)


def _duration(sec: Any) -> str:
    try:
        s = int(sec)
    except (TypeError, ValueError):
        return ""
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _when(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ts), _CN).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _subtitle_langs(view: dict) -> list[str]:
    """view 接口 data.subtitle.list 里的字幕语种名（lan_doc），去重，最多 5 个。"""
    sub = view.get("subtitle")
    items = sub.get("list") if isinstance(sub, dict) else None
    out: list[str] = []
    for x in items if isinstance(items, list) else []:
        name = str(x.get("lan_doc") or x.get("lan") or "").strip()[:20] if isinstance(x, dict) else ""
        if name and name not in out:
            out.append(name)
    return out[:5] + (["等"] if len(out) > 5 else [])


def _subtitle_line(view: dict, pages: list[dict], part: dict | None) -> str:
    """D106、R75-06：view 返回的字幕轨属于 view.cid 那一集（多 P 视频是第 1 集）。只在能确认它属于卡片
    所说的那一集时才写；分享的是别的分 P、或对不上 cid 时不写（不多发请求去查那一集）。"""
    langs = _subtitle_langs(view)
    if not langs:
        return ""
    cid = str(view.get("cid") or "")
    said = f"有字幕（{'、'.join(langs).replace('、等', '等')}），但不登录读不到字幕内容。"
    if part is not None:
        return f"这一集{said}" if cid and str(part.get("cid") or "") == cid else ""
    if len(pages) > 1:
        return f"第 1 集{said}" if cid and str(pages[0].get("cid") or "") == cid else ""
    return f"这个视频{said}"


def bili_page(url: str, view: dict, tags: list[str]) -> Page:
    """把 view 接口的 data 整理成一页“视频信息卡”。只取公开展示的字段。
    url 带 ?p=N 且视频有多个分 P 时，标题、时长按那一集写，并注明整个合集的集数和总时长（R71-06）。"""
    title = str(view.get("title") or "").strip()
    owner = str((view.get("owner") or {}).get("name") or "").strip()
    stat = view.get("stat") or {}
    desc = str(view.get("desc") or "").strip()
    raw_pages = view.get("pages")
    pages = [x for x in raw_pages if isinstance(x, dict)] if isinstance(raw_pages, list) else []
    p = part_of(url)
    part = pages[p - 1] if p and len(pages) > 1 and p <= len(pages) else None
    part_name = str(part.get("part") or "").strip() if part else ""
    lines = [f"B 站视频：{title}" if title else "B 站视频"]
    meta = [x for x in (f"UP 主：{owner}" if owner else "", f"发布：{_when(view.get('pubdate'))}" if view.get("pubdate") else "",
                        f"时长：{_duration(view.get('duration'))}" if view.get("duration") and part is None else "") if x]
    if meta:
        lines.append("；".join(meta))
    lines.append(f"播放 {_count(stat.get('view'))}，点赞 {_count(stat.get('like'))}，评论 {_count(stat.get('reply'))}")
    if part is not None:
        dur = f"，时长 {_duration(part.get('duration'))}" if part.get("duration") else ""
        total = f"，合集总时长 {_duration(view.get('duration'))}" if view.get("duration") else ""
        lines.append(f"分享的是第 {p} 集：{part_name or '（这一集没有标题）'}{dur}（整个合集共 {len(pages)} 集{total}）")
    elif len(pages) > 1:
        names = "、".join(str(x.get("part") or "").strip() for x in pages[:8] if x.get("part"))
        lines.append(f"分 P（共 {len(pages)} 个）：{names}" + ("……" if len(pages) > 8 else ""))
    if tags:
        lines.append("标签：" + "、".join(tags[:12]))
    sub = _subtitle_line(view, pages, part)
    if sub:     # 放在简介前面：简介很长、摘录被截断时这句也还在（R75-06）
        lines.append(sub)
    lines.append("简介：" + (desc if desc and desc != "-" else "（UP 主没写简介）"))
    lines.append("（只有视频的文字信息，看不到视频画面和字幕。）")
    bvid = str(view.get("bvid") or "")
    base = f"https://www.bilibili.com/video/{bvid}/" if bvid else (clean_video_url(url) or url).split("?")[0]
    final = base + (f"?p={p}" if part is not None else "")
    shown = f"{title}（第 {p} 集 {part_name}）" if part is not None and part_name else title
    return Page(final, f"{shown}_哔哩哔哩_bilibili" if title else "", "\n".join(lines), "bilibili_api")


_TAG = re.compile(r"<[^>]+>")
_BR = re.compile(r"<br\s*/?>", re.I)


def x_page(url: str, data: dict) -> Page | None:
    """oEmbed 的 html 是一段 blockquote：<p> 里是正文，后面是“— 作者 (@账号) 日期”。"""
    raw = str(data.get("html") or "")
    m = re.search(r"<p[^>]*>(.*?)</p>", raw, re.S | re.I)
    if not m:
        return None
    body = html.unescape(_TAG.sub("", _BR.sub("\n", m.group(1)))).strip()
    body = re.sub(r"\s*pic\.(?:twitter|x)\.com/\S+", "（附图）", body)
    tail = re.search(r"&mdash;(.*?)</blockquote>", raw, re.S)
    when = ""
    if tail:
        dates = re.findall(r"<a[^>]*>([^<]+)</a>", tail.group(1))
        when = html.unescape(dates[-1]).strip() if dates else ""
    author = str(data.get("author_name") or "").strip()
    handle = urlsplit(str(data.get("author_url") or "")).path.strip("/")
    who = f"{author}（@{handle}）" if handle else author
    lines = [f"X（推特）帖子 · {who}" + (f" · {when}" if when else ""), body or "（没有文字）",
             "（只有帖子正文，看不到图片、视频和回复。）"]
    return Page(url, f"{author} 在 X 上的帖子" if author else "X 上的帖子", "\n".join(lines), "x_oembed")


class ShareReader:
    """专门读取。read() 返回：
    - Page：接口读到了；
    - Reroute(网址)：读取链改读这个网址（视频、帖子接口用不了时是去掉追踪参数的网址；短链跳到别的页面时是跳转地址）；
    - None：不是专门链接、开关关着，或缩写词条查不了（按原网址交还读取链）。
    明确“视频/帖子不存在”时抛 SourceError(status=404)，读取链据此结束（换读取方式也读不到）。

    links：B 站、X、b23 走接口（配置“B 站视频、X 帖子用公开接口读取”）；abbrev_on：缩写条目重新查词库
    （配置“问缩写时查拼音缩写词典”）。两者分开开关。冷却按 b23 / bili / x / abbrev 分开记。"""

    def __init__(self, http: Any, *, links: bool = True, abbrev_on: bool = True) -> None:
        self._http = http          # hub.net.Http（走插件代理设置，不跟随跳转）
        self._links = links
        self._abbrev = abbrev_on
        self._off_until: dict[str, float] = {}

    def _enabled(self, kind: str) -> bool:
        return self._abbrev if kind == "abbrev" else self._links

    def _ready(self, kind: str) -> bool:
        return time.monotonic() >= self._off_until.get(kind, 0.0)

    def _cool(self, kind: str) -> None:
        self._off_until[kind] = time.monotonic() + COOLDOWN

    async def read(self, url: str) -> Page | Reroute | None:
        kind = kind_of(url)
        if not kind or not self._enabled(kind):
            return None
        if kind == "b23":
            return await self._short(url)
        if kind == "bili":
            return await self._video(url)
        if kind == "x":
            return await self._x(url)
        if kind == "abbrev" and self._ready("abbrev"):
            return await self._abbrev_page(url)
        return None

    async def _short(self, url: str) -> Page | Reroute:
        p = urlsplit(url.strip())
        bare = f"https://{(p.hostname or '').lower()}{p.path}"     # 不带短链自己的查询串（share_source 等）
        if not self._ready("b23"):
            return Reroute(bare)
        try:
            loc = await self._http.redirect_target(bare)
        except SourceError as err:
            if err.status in (404, 410):
                raise SourceError(Outcome.REJECTED, "短链接不存在或已失效", status=404) from None
            self._cool("b23")          # 短链服务限流、出错：10 分钟内不再解析短链（视频接口不受影响）
            return Reroute(bare)
        if not loc:
            return Reroute(bare)
        target = urljoin(bare, loc)
        if kind_of(target) == "bili":
            return await self._video(clean_video_url(target) or target)
        # 直播间、收藏夹、专栏、B 站以外等：按跳转地址原样交给读取链（R72-04：参数里可能有 fid、keyword 等内容定位，
        # 不能删；这和 0.6.2 读短链时跟随跳转访问的是同一个地址，只是少请求一次短链）
        if urlsplit(target).scheme in ("http", "https"):
            return Reroute(target)
        return Reroute(bare)

    async def _video(self, url: str) -> Page | Reroute:
        page = await self._bili(url) if self._ready("bili") else None
        return page if page is not None else Reroute(clean_video_url(url) or url)

    async def _bili(self, url: str) -> Page | None:
        path = urlsplit(url).path
        m, a = _BV.search(path), _AV.search(path)
        params = {"bvid": m.group(1)} if m else {"aid": a.group(1)} if a else None
        if params is None:
            return None
        headers = {"Referer": "https://www.bilibili.com/", "User-Agent": UA}
        try:
            data = await self._http.get_json(BILI_VIEW, params, headers=headers, read_timeout=6.0)
        except SourceError:
            self._cool("bili")
            return None
        code = data.get("code") if isinstance(data, dict) else None
        if code in _BILI_GONE:
            raise SourceError(Outcome.REJECTED, "视频不存在、已删除或不公开", status=404)
        view = data.get("data") if isinstance(data, dict) and code == 0 else None
        if not isinstance(view, dict) or not view.get("title"):
            if code not in (0, None):
                self._cool("bili")     # -412、-352 等风控：先别再试
            return None
        tags: list[str] = []
        try:
            t = await self._http.get_json(BILI_TAGS, params, headers=headers, read_timeout=4.0)
            if isinstance(t, dict) and t.get("code") == 0 and isinstance(t.get("data"), list):
                tags = [str(x.get("tag_name")) for x in t["data"] if isinstance(x, dict) and x.get("tag_name")]
        except SourceError:
            pass                              # 标签可有可无
        return bili_page(url, view, tags)

    async def _x(self, url: str) -> Page | Reroute | None:
        m = _X_STATUS.match(urlsplit(url).path)
        if not m:
            return None
        canon = f"https://x.com/{m.group(1)}/status/{m.group(2)}"
        if not self._ready("x"):
            return Reroute(canon)
        try:
            data = await self._http.get_json(X_OEMBED, {"url": canon, "omit_script": "1", "dnt": "true"},
                                             headers={"User-Agent": UA}, read_timeout=6.0)
        except SourceError as err:
            if err.status == 404:
                raise SourceError(Outcome.REJECTED, "帖子不存在、已删除或不公开", status=404) from None
            self._cool("x")
            return Reroute(canon)
        page = x_page(canon, data) if isinstance(data, dict) else None
        return page if page is not None else Reroute(canon)

    async def _abbrev_page(self, url: str) -> Page | None:
        term = abbrev.term_of(url)
        try:
            hits = await abbrev.lookup(self._http, [term])
        except SourceError:
            self._cool("abbrev")
            return None
        if not hits:
            return Page(url, f"缩写 {term}", f"“能不能好好说话”缩写词库里没有 {term} 的解释。", "nbnhhsh")
        return Page(url, hits[0].title, hits[0].snippet, "nbnhhsh")
