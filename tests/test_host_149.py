"""0.6.2：适配 MaiBot 1.4.4+（正式实例 1.4.9 上发现的两个问题）。合成数据，不联网。

1. 授权字段被 Host 删掉：1.4.4 起 Host 在 after_response Hook 之后按工具参数声明过滤调用参数
   （src/maisaka/tool_arguments.py filter_tool_call_items；src/core/tooling.py filter_tool_arguments），
   执行前在 ToolRegistry.invoke 里再过滤一次。0.6.1 的 _hub_grant 不在声明里，于是每次搜索都被拒
   （正式实例 11-23 至 12-01 共 74 次“缺少本轮授权”）。
2. 依赖上限：1.4.9 镜像自带 httpx 0.29.0，manifest 写着 <0.29，Host 拒绝启动整个 Bot。

下面的 _host_filter 是对照 1.4.9 源码改写的同一选键规则（只保留声明里有的参数；additionalProperties
为 True 或对象时放行），只覆盖本插件用到的情形（不含 $ref），用来在本地证明授权字段能穿过 Host 的过滤；
它不是 Host 工具注册、Hook 调度的完整模拟。
"""

import json
import re
import sys
from pathlib import Path

from packaging.specifiers import SpecifierSet

import plugin as P

ROOT = Path(__file__).resolve().parents[1]


def _host_filter(arguments: dict, schema: dict | None) -> dict:
    """MaiBot 1.4.9 src/core/tooling.py filter_tool_arguments 的等价实现（无 $ref 部分，本插件不用）。"""
    root = schema or {}

    def declares(name: str, node: dict) -> bool:
        if name in node.get("properties", {}):
            return True
        if any(re.search(p, name) for p in node.get("patternProperties", {})):
            return True
        additional = node.get("additionalProperties", False)
        if additional is True or isinstance(additional, dict):
            return True
        return any(declares(name, b) for k in ("allOf", "anyOf", "oneOf") for b in node.get(k, []) if isinstance(b, dict))

    return {k: v for k, v in arguments.items() if declares(k, root)}


def _tool_schema(name: str) -> dict:
    """按 SDK 的序列化（ToolParameterInfo.to_parameter_schema）拼出工具的参数 Schema。
    与 testbed-149（MaiBot 1.4.9）抓到的、实际发给模型的工具定义逐字一致，见 test_tool_schema_matches_host_wire_sample。"""
    from maibot_sdk.types import ToolParameterInfo
    comp = next(c for c in P.SearchHubPlugin().get_components() if c["name"] == name)
    params = comp["metadata"].get("parameters") or []
    props = {p["name"]: ToolParameterInfo.model_validate(p).to_parameter_schema() for p in params}
    return {"type": "object", "properties": props, "required": [p["name"] for p in params if p.get("required")]}


# testbed-149 上 Host 实际发给模型的 read_source 工具定义（2026-12-03 从规划请求里摘出，原样保留）
READ_SOURCE_WIRE = {
    "type": "object",
    "properties": {
        "ref": {"type": "string", "description": "S 编号（如 S3）或 http/https 网址"},
        "focus": {"type": "string", "description": "关心的内容，例如“新角色 上线日期”；留空返回开头部分", "default": ""},
        "_hub_grant": {"type": "string", "description": "插件内部使用，由插件自动填写；不要填"},
    },
    "required": ["ref"],
}


def test_tool_schema_matches_host_wire_sample():
    """R68-04：测试里用的 Schema 要和 Host 实际发出去的一样，而不只是“键对得上”。"""
    assert _tool_schema("read_source") == READ_SOURCE_WIRE
    search = _tool_schema("search")
    assert search["required"] == [] and search["properties"]["_hub_grant"] == READ_SOURCE_WIRE["properties"]["_hub_grant"]
    assert search["properties"]["depth"] == {"type": "string", "description": "quick 简单事实；normal 一般问题；deep 需要多方核对",
                                             "enum": ["quick", "normal", "deep"], "default": "normal"}


def test_abbr_param_declared_and_survives_host_filter():
    """D106：abbr 要写进参数声明（Host 会过滤掉没声明的参数，模型也看不到），可选，说明里写清只填缩写、不填人名。"""
    schema = _tool_schema("search")
    abbr = schema["properties"]["abbr"]
    assert abbr["type"] == "string" and abbr["default"] == "" and "abbr" not in schema["required"]
    assert "缩写" in abbr["description"] and "人名" in abbr["description"] and "最多 3 个" in abbr["description"]
    args = {"query": "yyds 是什么意思", "abbr": "yyds"}
    assert _host_filter(args, schema) == args


def test_grant_field_survives_host_argument_filter():
    """0.6.1 时 _hub_grant 会被过滤掉（回归：正式实例 74 次被拒）。"""
    for tool, args in (("search", {"query": "x", "depth": "quick"}), ("read_source", {"ref": "S1", "focus": "y"})):
        schema = _tool_schema(tool)
        out = _host_filter({**args, P.GRANT_FIELD: "tok"}, schema)
        assert out.get(P.GRANT_FIELD) == "tok", tool
        assert {k: out[k] for k in args} == args


def test_grant_field_declared_optional_with_do_not_fill_note():
    """授权字段要写进参数声明（才能穿过过滤；模型因此看得到这个字段），说明里写明“不要填”，不能是必填。
    模型填了也没用：hub_grant 会用插件签发的值覆盖（test_plugin.py test_grant_strips_forged_identity_and_binds_session）。"""
    for tool in ("search", "read_source"):
        schema = _tool_schema(tool)
        prop = schema["properties"].get(P.GRANT_FIELD)
        assert prop is not None and prop.get("type") == "string", tool
        assert P.GRANT_FIELD not in schema.get("required", [])
        assert "不要填" in prop.get("description", "")


def test_identity_fields_still_dropped_by_host_filter():
    """只放行授权字段一个，不能顺带把模型伪造的 stream_id 等也声明进去。"""
    schema = _tool_schema("search")
    out = _host_filter({"query": "x", "stream_id": "evil", "session_id": "evil", "chat_id": "evil"}, schema)
    assert out == {"query": "x"}
    assert schema.get("additionalProperties") in (None, False)


async def test_end_to_end_grant_through_host_filter(tmp_path):
    """签发 → Host 过滤 → 工具：授权照常生效、仍是一次性的。"""
    from types import SimpleNamespace

    from test_plugin import FakeProvider, _call, _tools   # 复用插件层测试的假来源与调用构造（tests/ 在 sys.path 上）
    p = P.SearchHubPlugin()
    p._ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path), send=SimpleNamespace(),
                             maisaka=SimpleNamespace(), logger=SimpleNamespace(warning=lambda *a, **k: None))
    p._plugin_config_instance = P.HubConfig()
    await p.on_load()
    p._providers = [FakeProvider()]
    try:
        await p.hub_context(items=[], tool_definitions=_tools("reply", "search"), session_id="sess-A")
        out = await p.hub_grant(output_items=[_call({"query": "python 最新版本", "depth": "quick"})], session_id="sess-A")
        args = out["modified_kwargs"]["output_items"][0]["tool_call"]["args"]
        filtered = _host_filter(args, _tool_schema("search"))
        res = await p.search(**filtered, stream_id="sess-A")
        assert res["success"], res
        assert not (await p.search(**filtered, stream_id="sess-A"))["success"]   # 一次性
    finally:
        await p.on_unload()


def _wire_defs(*names: str, read_schema: dict | None = None) -> list[dict]:
    """before_request 收到的工具定义（Host 用 to_openai_function_schema 序列化，带参数 Schema）。"""
    out = []
    for n in names:
        params = (read_schema or READ_SOURCE_WIRE) if n == "read_source" else {"type": "object", "properties": {}, "required": []}
        out.append({"type": "function", "function": {"name": n, "description": n, "parameters": params}})
    return out


async def _read_plugin(tmp_path, text: str):
    from types import SimpleNamespace
    p = P.SearchHubPlugin()
    p._ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path), send=SimpleNamespace(),
                             maisaka=SimpleNamespace(), logger=SimpleNamespace(warning=lambda *a, **k: None))
    p._plugin_config_instance = P.HubConfig()
    await p.on_load()
    Page = sys.modules["hubplugin.hub.reader"].Page
    read = []

    async def fake_read(url):
        read.append(url)
        return Page(url, "标题", text, "builtin")

    p._reader = SimpleNamespace(read=fake_read)
    return p, read


def _read_call(args: dict) -> dict:
    return {"item_type": "FunctionCallItem", "meta": {"logical_turn_id": "t1"},
            "tool_call": {"call_id": "c1", "func_name": "read_source", "args": args}}


async def test_read_source_aliases_handled_in_tool(tmp_path):
    """0.5.3 起兼容的别名（source/keywords 等）只在工具里归一（D97）。MaiBot 1.4.3 及以前不按声明删参数，别名能到工具；
    1.4.4 起 Host 会删掉别名，这时读取失败并提示“网址只能填在 ref 里”，属于已知限制（签发时改写会删掉同名别家工具的正式参数，
    R69-02、R70-02）。
    答案放在不带关注点时读不到的位置，证明 keywords 真的当成了关注点（R69-03）。"""
    excerpt = sys.modules["hubplugin.hub.reader"].excerpt
    answer = "上线日期是 12 月 5 日。"
    text = "开头无关内容。" * 500 + answer + "结尾无关内容。" * 200
    assert answer not in excerpt(text, "", P.HubConfig().read.excerpt_chars)[0]
    p, read = await _read_plugin(tmp_path, text)
    try:
        await p.hub_context(items=[], tool_definitions=_wire_defs("reply", "read_source"), session_id="sess-A")
        out = await p.hub_grant(output_items=[_read_call({"source": "https://b.test/a", "keywords": "上线日期"})],
                                session_id="sess-A")
        args = out["modified_kwargs"]["output_items"][0]["tool_call"]["args"]
        assert {k for k in args if k != P.GRANT_FIELD} == {"source", "keywords"}   # 签发时不改业务参数
        res = await p.read_source(**args)                                         # 不过滤的旧 Host
        assert res["success"], res
        assert read == ["https://b.test/a"] and answer in res["content"]
        # 1.4.4+：Host 按声明删掉别名，只剩授权字段。失败提示要说清“网址只能填在 ref 里”，模型才有机会改对
        out = await p.hub_grant(output_items=[_read_call({"url": "https://b.test/b"})], session_id="sess-A")
        filtered = _host_filter(out["modified_kwargs"]["output_items"][0]["tool_call"]["args"], READ_SOURCE_WIRE)
        assert set(filtered) == {P.GRANT_FIELD}
        res = await p.read_source(**filtered)
        assert not res["success"] and "只能填在 ref 里" in res["error"] and "url" in res["error"]
        assert read == ["https://b.test/a"]
    finally:
        await p.on_unload()


async def test_foreign_read_source_args_left_alone(tmp_path):
    """R69-02、R70-02：另一个插件也有 read_source、且 Host 让它胜出（只给模型看先注册的那个）时，它声明的 url 等是正式参数，
    签发时不能当成本插件的别名改掉。插件分不清这一轮的 read_source 归谁，所以签发时一律不改业务参数（D97）。"""
    foreign = {"type": "object", "properties": {"url": {"type": "string", "description": "网址"}}, "required": ["url"]}
    p, _ = await _read_plugin(tmp_path, "x")
    try:
        await p.hub_context(items=[], tool_definitions=_wire_defs("reply", "search", "read_source", read_schema=foreign),
                            session_id="sess-A")
        out = await p.hub_grant(output_items=[_read_call({"url": "https://example.test/article"})], session_id="sess-A")
        args = out["modified_kwargs"]["output_items"][0]["tool_call"]["args"]
        assert _host_filter(args, foreign) == {"url": "https://example.test/article"}
    finally:
        await p.on_unload()


def test_manifest_allows_httpx_029():
    """MaiBot 1.4.9 自带 httpx 0.29.0；依赖范围要包含它，否则 Host 拒绝启动整个 Bot。"""
    m = json.loads((ROOT / "_manifest.json").read_text(encoding="utf-8"))
    deps = {d["name"]: d["version_spec"] for d in m.get("dependencies", []) if d.get("type") == "python_package"}
    spec = SpecifierSet(deps["httpx"])
    assert "0.28.1" in spec and "0.29.0" in spec
