"""Code repository tools (DESIGN §11.4): shallow clone + git grep; citations pinned to a commit."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path

import httpx

from ..registry import PURE, ToolError, ToolResult, obj, tool
from .sources import register_source

_SKIP_DIRS = {".git", "node_modules", "vendor", "dist", "build", "target", "__pycache__", ".venv", ".next"}
MAX_CLONE_MB = 500


def _repo_name(repo: str) -> str:
    repo = repo.strip().removeprefix("https://").removeprefix("http://").removeprefix("github.com/")
    repo = repo.removesuffix(".git").strip("/")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ToolError("bad_repo", f"仓库名应为 owner/repo：{repo}")
    return repo


async def _run(*cmd, cwd=None, timeout=180) -> tuple[int, str]:
    p = await asyncio.create_subprocess_exec(*cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        p.kill()
        raise ToolError("timeout", f"{' '.join(cmd[:3])} 超时", retriable=True)
    return p.returncode, out.decode("utf-8", errors="replace")


_CLONE_LOCKS: dict[str, asyncio.Lock] = {}


async def ensure_clone(ctx, repo: str) -> tuple[Path, str]:
    """Clone once per repo into the shared cache; within a task always use the first commit seen."""
    lock = _CLONE_LOCKS.setdefault(repo, asyncio.Lock())  # parallel calls on the same repo share one clone
    async with lock:
        return await _ensure_clone(ctx, repo)


async def _ensure_clone(ctx, repo: str) -> tuple[Path, str]:
    if os.environ.get("DE_WEB", "").startswith("mock:"):
        raise ToolError("offline", "离线模式下不可用", hint="使用 fetch_url 读取官方文档")
    pinned = None
    for s in ctx.state.sources.values():
        if (s.get("meta") or {}).get("repo") == repo:
            pinned = s["meta"].get("commit")
            break
    cache = Path(ctx.cfg["data_dir"]) / "repo_cache" / repo.replace("/", "__")
    if not (cache / ".git").exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(cache.name + f".tmp{os.getpid()}_{os.urandom(3).hex()}")
        shutil.rmtree(tmp, ignore_errors=True)
        code, out = await _run("git", "clone", "--depth", "1", "--filter=blob:limit=5m",
                               f"https://github.com/{repo}.git", str(tmp), timeout=300)
        if code != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            if "not found" in out.lower() or "repository" in out.lower() and "exist" in out.lower():
                raise ToolError("repo_not_found", f"仓库 {repo} 不存在或不可访问")
            raise ToolError("clone_failed", out[-300:], retriable=True)
        size_mb = sum(f.stat().st_size for f in tmp.rglob("*") if f.is_file()) / 1e6
        if size_mb > MAX_CLONE_MB:
            shutil.rmtree(tmp, ignore_errors=True)
            raise ToolError("repo_too_large", f"仓库超过 {MAX_CLONE_MB}MB", hint="改用 repo_info / fetch_url 读取关键文件")
        os.replace(tmp, cache)
    code, commit = await _run("git", "rev-parse", "HEAD", cwd=str(cache))
    commit = commit.strip()[:12]
    if pinned and pinned != commit:
        await _run("git", "fetch", "--depth", "1", "origin", pinned, cwd=str(cache))
        commit = pinned
    return cache, commit


@tool("repo_info", "GitHub 仓库概况：简介、star、语言、许可证、默认分支与当前 commit、README（README 注册为来源）。",
      obj({"repo": {"type": "string", "description": "owner/repo"}}, ["repo"]), timeout_s=60,
      permissions=("network.read",), acquires=True)
async def repo_info(args, ctx):
    repo = _repo_name(args["repo"])
    if os.environ.get("DE_WEB", "").startswith("mock:"):
        raise ToolError("offline", "离线模式下不可用")
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    async with httpx.AsyncClient(timeout=20, headers=headers, follow_redirects=True) as c:  # renamed repos 301
        r = await c.get(f"https://api.github.com/repos/{repo}")
        if r.status_code == 404:
            raise ToolError("repo_not_found", f"{repo} 不存在")
        if r.status_code == 403:
            raise ToolError("rate_limited", "GitHub API 限流", retriable=False, hint="配置 GITHUB_TOKEN 或改用 repo_tree/repo_read")
        r.raise_for_status()
        info = r.json()
        rd = await c.get(f"https://api.github.com/repos/{repo}/readme", headers={**headers, "Accept": "application/vnd.github.raw"})
        cm = await c.get(f"https://api.github.com/repos/{repo}/commits/{info.get('default_branch', 'main')}")
    commit = cm.json().get("sha", "")[:12] if cm.status_code == 200 else ""
    summary = (f"{repo}: {info.get('description')}\nstars={info.get('stargazers_count')} language={info.get('language')} "
               f"license={(info.get('license') or {}).get('spdx_id')} pushed_at={info.get('pushed_at')} "
               f"default_branch={info.get('default_branch')} commit={commit}")
    sid = None
    if rd.status_code == 200 and rd.text.strip():
        sid, _ = register_source(ctx, url=f"https://github.com/{repo}#readme@{commit}", title=f"{repo} README",
                                 text=rd.text, kind="repo", meta={"repo": repo, "commit": commit, "path": "README"})
    return ToolResult(True, summary + (f"\nREADME 已注册为 {sid}" if sid else ""), data={"commit": commit, "source_id": sid})


@tool("repo_tree", "列出仓库目录（自动过滤 vendor / node_modules / 构建产物）。",
      obj({"repo": {"type": "string"}, "path": {"type": "string"}, "depth": {"type": "integer"}}, ["repo"]),
      timeout_s=320, permissions=("network.read",), acquires=True, max_result_chars=6000)
async def repo_tree(args, ctx):
    repo = _repo_name(args["repo"])
    root, commit = await ensure_clone(ctx, repo)
    base = (root / args.get("path", "")).resolve()
    if not str(base).startswith(str(root.resolve())) or not base.exists():
        raise ToolError("not_found", f"路径不存在：{args.get('path')}")
    depth = min(4, int(args.get("depth", 2)))
    lines = []
    for dirpath, dirnames, filenames in os.walk(base):
        rel = Path(dirpath).relative_to(base)
        lvl = len(rel.parts)
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith("."))
        if lvl >= depth:
            dirnames[:] = []
        for f in sorted(filenames)[:60]:
            lines.append(str(rel / f) if str(rel) != "." else f)
        if len(lines) > 400:
            break
    return ToolResult(True, f"{repo}@{commit}:{args.get('path', '/')}\n" + "\n".join(lines))


@tool("repo_read", "读取仓库文件的指定行并注册为来源（locator 固定到 commit）。",
      obj({"repo": {"type": "string"}, "path": {"type": "string"}, "start_line": {"type": "integer"},
           "end_line": {"type": "integer"}}, ["repo", "path"]),
      timeout_s=320, permissions=("network.read",), acquires=True, max_result_chars=9000)
async def repo_read(args, ctx):
    repo = _repo_name(args["repo"])
    root, commit = await ensure_clone(ctx, repo)
    f = (root / args["path"]).resolve()
    if not str(f).startswith(str(root.resolve())) or not f.is_file():
        raise ToolError("not_found", f"文件不存在：{args['path']}", hint="先用 repo_tree 查看目录")
    lines = f.read_text(errors="replace").splitlines()
    a = max(1, int(args.get("start_line", 1)))
    b = min(len(lines), int(args.get("end_line", a + 199)))
    seg = "\n".join(f"{i}: {lines[i - 1]}" for i in range(a, b + 1))
    loc = f"{repo}@{commit}:{args['path']}#L{a}-{b}"
    sid, _ = register_source(ctx, url=f"https://github.com/{repo}/blob/{commit}/{args['path']}#L{a}-L{b}",
                             title=loc, text=seg, kind="repo",
                             meta={"repo": repo, "commit": commit, "path": args["path"], "lines": [a, b]})
    return ToolResult(True, f"{sid} = {loc}（共 {len(lines)} 行）\n{seg}", data={"source_id": sid})


@tool("repo_grep", "在仓库中搜索代码（git grep），返回匹配行。",
      obj({"repo": {"type": "string"}, "pattern": {"type": "string"}, "glob": {"type": "string"}}, ["repo", "pattern"]),
      timeout_s=320, permissions=("network.read",), acquires=True, max_result_chars=6000)
async def repo_grep(args, ctx):
    repo = _repo_name(args["repo"])
    root, commit = await ensure_clone(ctx, repo)
    cmd = ["git", "grep", "-n", "-I", "-i", "-E", args["pattern"]]
    if args.get("glob"):
        cmd += ["--", args["glob"]]
    code, out = await _run(*cmd, cwd=str(root), timeout=60)
    if code == 1:
        return f"{repo}@{commit} 中没有匹配 {args['pattern']}"
    lines = out.splitlines()
    return f"{repo}@{commit}（{len(lines)} 处匹配，显示前 60）\n" + "\n".join(l[:240] for l in lines[:60])
