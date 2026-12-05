"""拼音缩写词典（IMPROVEMENT_SURVEY_1203 第 6 节、D100、D106）。

“能不能好好说话”（nbnhhsh，itorr 开源，Apache-2.0；接口 `lab.magiconch.com/api/nbnhhsh/guess`）收录网友投稿、
人工审核的拼音首字母缩写对照（yyds→永远的神）。群聊里问“某个缩写是什么意思”时，普通网页搜索对小圈子缩写召回差。

查哪个词由模型说（D106）：search 工具的可选参数 abbr 填要查的缩写，插件只做格式检查（每一段 2–6 位小写字母或
数字、至少一个字母、最多 3 个；有一段不合格就整个不查，D110）后发给词库；不填就不查。只在新建搜索时附带查；
合并到进行中的同一搜索时不另查（D110）。以前从搜索词里自动挑缩写，四轮审查每轮都有把人名、英文引语
发出去的新反例；同类项目 52 个里没有一个这样做，做成模型工具的 13 个里 11 个让模型显式传词
（docs/ABBREV_SURVEY_1204.md）。查到的作为一条“缩写候选”结果并进结果列表，交给核查和麦麦判断；
查不到、查不通都不影响普通搜索。发出去的只有 abbr 里通过格式检查的词，不发搜索词和聊天内容。
"""

from __future__ import annotations

import re
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from .net import Outcome, SourceError
from .providers import Hit, ProviderInfo, _clip

NAME = "nbnhhsh"
API = "https://lab.magiconch.com/api/nbnhhsh/guess"
PAGE = "https://lab.magiconch.com/nbnhhsh/"
MAX_TERMS = 3
LABEL = "拼音缩写词典（能不能好好说话）"

_TERM = re.compile(r"[a-z0-9]{2,6}")
_SPLIT = re.compile(r"[\s,，、;；]+")
_WRAP = "\"'“”‘’「」『』《》()（）"


def parse_terms(value: Any) -> list[str]:
    """abbr 参数 → 要查的缩写。只接受字符串（逗号、顿号、分号、空白分隔）或字符串列表（每项一个词）；
    别的类型（布尔、数字、对象）一律当没填（R75-02）。

    整段判断（R76-01）：拆开后只要有一段不像缩写（转小写、去引号后不是 2–6 位小写字母或数字、或没有字母），
    或者去重后超过 MAX_TERMS 个，就整个不查。以前是丢掉不合格的那段、留下其余的，网址里用逗号、分号隔开的
    名字（`?names=bob,alice`、`/items;alice`）会被当成另填的缩写发出去；分不清时宁可不查。"""
    if isinstance(value, str):
        raw = [x for x in _SPLIT.split(value) if x]
    elif isinstance(value, (list, tuple)):
        if not all(isinstance(x, str) for x in value):
            return []
        raw = [x.strip() for x in value if x.strip()]
    else:
        return []
    out: list[str] = []
    for x in raw:
        t = x.strip().strip(_WRAP).lower()
        if not t and x.strip():
            continue           # R77-05：只有引号、括号的一段（“ yyds ”拆开后的“和”）是排版，不算一段内容
        if not (_TERM.fullmatch(t) and re.search(r"[a-z]", t)):
            return []
        if t not in out:
            out.append(t)
    return out if len(out) <= MAX_TERMS else []


def page_url(term: str) -> str:
    return f"{PAGE}?text={term}"


def term_of(url: str) -> str:
    """缩写候选条目的网址 → 缩写；不是这类网址时返回空串。"""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return ""
    if (p.hostname or "").lower() != "lab.magiconch.com" or p.path.rstrip("/") != "/nbnhhsh":
        return ""
    t = (parse_qs(p.query).get("text") or [""])[0]
    return t if re.fullmatch(r"[a-z0-9]{2,6}", t) and re.search(r"[a-z]", t) else ""


def _items(trans: Any) -> list[str]:
    if not isinstance(trans, list):
        return []
    out: list[str] = []
    for x in trans:
        s = _clip(x, 30) if isinstance(x, str) else ""
        if s and s not in out:
            out.append(s)
    return out[:8]


async def lookup(http: Any, terms: list[str]) -> list[Hit]:
    """查词库。返回有释义的缩写，每个一条结果；接口不通或格式不对时抛 SourceError。"""
    terms = [t for t in terms if t][:MAX_TERMS]
    if not terms:
        return []
    data = await http.post_json(API, {"text": ",".join(terms)}, read_timeout=6.0)
    if not isinstance(data, list):
        raise SourceError(Outcome.UNKNOWN, "返回格式不符")
    hits: list[Hit] = []
    for row in data:
        if not isinstance(row, dict) or row.get("name") not in terms:
            continue
        name = row["name"]
        items = _items(row.get("trans"))
        if not items:
            continue       # 没有释义（trans 为空或 null、只有“录入中”的候选）
        title = _clip(f"拼音缩写“{name}”可能是：" + "、".join(items[:5]), 120)
        snippet = _clip(f"“能不能好好说话”缩写词库（网友投稿、人工审核）里，{name} 的可能含义：" + "、".join(items)
                        + "。只是候选，不一定是这次聊天里的意思，要结合上下文和其他资料判断。", 300)
        hits.append(Hit(title=title, url=page_url(name), snippet=snippet, source=NAME, rank=len(hits) + 1))
    return hits


class AbbrevProvider:
    """作为“附带查询”跑（Plan.side），不进主来源的排序、对冲和“结果够不够”的判断。
    每次搜索按模型填的 abbr 新建一个（terms 已经过 parse_terms）。"""

    def __init__(self, http: Any, terms: list[str], allowed: Callable[[], bool] | None = None) -> None:
        self._http = http
        self.terms = list(terms)
        # R75-05：每次真正发请求（含重试）前由执行器检查；管理员中途关掉词典后，旧计划也不再发
        self.allowed: Callable[[], bool] = allowed or (lambda: True)
        self.info = ProviderInfo(name=NAME, family=NAME, latency="fast", paid=False, zero_marginal_cost=True,
                                 has_dates=False, label=LABEL)

    async def search(self, query: str, *, max_results: int) -> list[Hit]:
        return (await lookup(self._http, self.terms))[:max_results]
