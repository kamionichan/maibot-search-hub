"""安装 ZIP：白名单完整、能在全新目录里作为独立包导入并创建插件。"""

import importlib.util
import io
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import build_zip  # noqa: E402


def test_zip_allowlist_and_import(tmp_path):
    data = build_zip.build()
    assert data == build_zip.build()                                  # 可复现
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert sorted(z.namelist()) == sorted(build_zip.FILES)
        assert not any(n.startswith((".local", "tests", "probes", "docs", "dist")) for n in z.namelist())
        z.extractall(tmp_path / "pkg")
    spec = importlib.util.spec_from_file_location("installed_hub", tmp_path / "pkg" / "__init__.py",
                                                  submodule_search_locations=[str(tmp_path / "pkg")])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["installed_hub"] = mod
    try:
        spec.loader.exec_module(mod)
        from installed_hub.plugin import create_plugin, PLUGIN_VERSION
        p = create_plugin()
        assert PLUGIN_VERSION == build_zip.version() and p.config_widgets
        names = {c["name"] for c in p.get_components()}
        assert {"search", "read_source", "hub_context", "hub_grant", "search_status"} <= names
    finally:
        for k in [k for k in sys.modules if k == "installed_hub" or k.startswith("installed_hub.")]:
            del sys.modules[k]


def test_check_rejects_unlisted_module(tmp_path):
    import shutil
    shutil.copytree(ROOT, tmp_path / "r", ignore=shutil.ignore_patterns(".venv*", ".git", "__pycache__", "dist"))
    # 0.5.5：hub/*.py 通配会自动收进新模块；改为检查“白名单里的文件缺失”和“声明的图标不在包里”
    (tmp_path / "r" / "KEYS.md").unlink()
    with pytest.raises(ValueError, match="不是仓库里的普通文件"):
        build_zip.check(tmp_path / "r")


def test_zip_contains_icon_and_changelog():
    import json
    m = json.loads((ROOT / "_manifest.json").read_text(encoding="utf-8"))
    assert m["display"]["icon"]["value"] in build_zip.FILES
    assert m["changelog"] in build_zip.FILES
    assert not any(f.startswith(("docs/", "probes/", ".gitea/")) or f in ("AGENTS.md", "tools/private_patterns.txt")
                   for f in build_zip.read_list(ROOT)["zip"] + build_zip.read_list(ROOT)["repo"])


def test_release_check_and_stage(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    import release
    assert release.check() == []
    dest = tmp_path / "public"
    (dest / ".git").mkdir(parents=True)
    (dest / ".git" / "keep").write_text("x", encoding="utf-8")
    (dest / "old_file.txt").write_text("stale", encoding="utf-8")
    release.stage(dest, release=False)
    names = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
    assert "old_file.txt" not in names and ".git/keep" in names and ".gitignore" in names
    assert set(release.release_files()) <= set(names)
    assert release.changelog_section(build_zip.version())


def test_release_refuses_unreleased_changelog_heading():
    """D99/D101：真正发布（命令行 check、stage）时，CHANGELOG 这一版的标题不能还写着“未发布”；开发中的单测不受影响。"""
    sys.path.insert(0, str(ROOT / "tools"))
    import release
    text = "# 更新日志\n\n## 9.9.9（未发布）\n\n- x\n\n## 9.9.8（2026-12-04）\n"
    assert release.unreleased_heading(text, "9.9.9") and not release.unreleased_heading(text, "9.9.8")
    assert not release.unreleased_heading(text, "9.9")          # 不能把 9.9 当成 9.9.9 的前缀
    import pytest
    p = ROOT / "CHANGELOG.md"
    with pytest.raises(ValueError):
        release.changelog_section("0.6")                          # 同一个前缀问题：0.6 不能取到 0.6.3 那一段
    assert release.changelog_section("0.6.2").startswith("适配 MaiBot 1.4.4") and p.exists()
    import inspect
    assert inspect.signature(release.stage).parameters["release"].default is True



@pytest.mark.parametrize("heading,blocked", [("（未发布）", True), ("（2026-12-31）", False)])
def test_release_path_refuses_unreleased_heading_end_to_end(tmp_path, monkeypatch, heading, blocked):
    """R71-09：从 check() / stage() 走一遍。CHANGELOG 当前版本写“未发布”时：开发模式（单测用的 check()）照常通过；
    发布模式（命令行 check、stage 的默认值）报错，stage 一个文件都不复制。写了日期就放行。"""
    sys.path.insert(0, str(ROOT / "tools"))
    import release
    v = build_zip.version()
    monkeypatch.setattr(release, "changelog_text", lambda: f"# 更新日志\n\n## {v}{heading}\n\n- 示例\n")
    assert release.check() == []
    msgs = [p for p in release.check(release=True) if "未发布" in p]
    assert bool(msgs) is blocked
    dest = tmp_path / "public"
    (dest / ".git").mkdir(parents=True)
    if blocked:
        with pytest.raises(SystemExit, match="未发布"):
            release.stage(dest)
        assert sorted(p.name for p in dest.iterdir()) == [".git"]
    else:
        release.stage(dest)
        assert (dest / "plugin.py").is_file()


def test_release_scan_catches_private_info():
    sys.path.insert(0, str(ROOT / "tools"))
    import release
    sample = ("see " + "/ro" + "ot/workspace/x and " + ".lo" + "cal/testbed/y").encode()
    found = release.scan({"a.md": sample})
    assert len(found) == 2


def test_r61_22_stage_does_not_follow_gitignore_symlink(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    import release
    dest = tmp_path / "public"
    (dest / ".git").mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("sentinel", encoding="utf-8")
    (dest / ".gitignore").symlink_to(outside)
    release.stage(dest, release=False)
    assert outside.read_text(encoding="utf-8") == "sentinel"
    assert not (dest / ".gitignore").is_symlink() and (dest / ".gitignore").read_text(encoding="utf-8").startswith(".venv")
