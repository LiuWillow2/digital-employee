"""Deterministic test double for the researcher (used when no API key is configured, and in tests).

It sees only the structured `meta` view of the same projection the real model gets, and behaves like a
simple but disciplined researcher: plan -> search -> fetch -> delegate/notes -> coverage -> write -> revise.
The first draft intentionally leaves one paragraph without citations so the L3 loop is exercised.
"""
from __future__ import annotations

import json
import re

COL_KW = {"任务规划": ["规划", "计划", "plan"], "工具使用": ["工具", "tool"], "上下文管理": ["上下文", "context", "记忆"]}


def kws(col: str) -> list[str]:
    return COL_KW.get(col, [col[:2]])


def parse_goal(goal: str) -> tuple[list[str], list[str]]:
    rows, cols = [], []
    m = re.search(r"对比\s*(.+?)\s*(?:三款|几款|等|这些|在)", goal or "")
    if m:
        rows = [x.strip() for x in re.split(r"[、,，和与]", m.group(1)) if x.strip()]
    m = re.search(r"在(.+?)(?:上|方面)的", goal or "")
    if m:
        cols = [x.strip() for x in re.split(r"[、,，和与]", m.group(1)) if x.strip()]
    return rows, cols or ["任务规划", "工具使用", "上下文管理"]


def call(name, **args):
    return {"name": name, "args": args}


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[。！？])|\n", text or "") if len(s.strip()) > 8]


# ------------------------------------------------------------------ platform purposes the role overrides
def acceptance(meta, req):
    rows, cols = parse_goal(meta.get("goal", ""))
    fb = meta.get("feedback") or ""
    extra = re.findall(r"加上\s*([\w一-鿿]+)", fb)
    rows = rows + [x for x in extra if x not in rows]
    crit = [{"id": "C1", "text": f"明确列出调研对象（{'、'.join(rows)}）及选择理由", "check": "llm", "source": "goal"},
            {"id": "C2", "text": "包含一张横向对比表", "check": "structure", "source": "goal"}]
    return json.dumps({"criteria": crit, "matrix": {"rows": rows, "cols": cols}}, ensure_ascii=False)


def citation_check(meta, req):
    return json.dumps({"results": [{"i": i, "verdict": "supported"} for i in range(len(meta.get("pairs", [])))]})


# ------------------------------------------------------------------ agent
def agent_step(meta, req):
    v = meta["view"]
    phase, mode = meta.get("phase"), meta.get("mode")
    tools = {t["name"] for t in req.tools}
    report = v["deliverable"]["path"]
    if phase == "scope":
        if v["plan"]["version"] == 0:
            m = v["acceptance"].get("matrix") or {}
            items = [{"id": "q0", "title": "确定调研对象", "status": "done", "criterion_id": "C1"}]
            items += [{"id": f"q{i}", "title": f"调研各对象的{c}", "status": "pending", "criterion_id": "C2"}
                      for i, c in enumerate(m.get("cols") or [], 1)]
            items.append({"id": "qw", "title": "撰写对比报告", "status": "pending"})
            items += [{"id": f"h{i}", "title": f"回应委托人：{m[:30]}", "status": "pending"} for i, m in enumerate(v["inbox"])]
            reason = "初始计划" + ("（含委托人新指示）" if v["inbox"] else "")
            return "根据验收清单制定初始计划。", [call("update_plan", items=items, reason=reason)]
        return "计划已就绪。", [call("report_progress", summary="计划已就绪，等待进入执行阶段")]

    if phase == "wrapup":
        if report not in v["artifacts"] or not _last_call_ok(v, "write_file"):
            return "收尾：用已有材料写报告。", [call("write_file", path=report, content=compose(meta, flaw=False, wrapup=True))]
        return "收尾交付。", [call("finish", summary="降级交付", self_assessment="部分格子未完成")]

    if phase == "revise":
        open_issues = [i for i in v["issues"].values() if i["status"] in ("opened", "reopened")]
        if not open_issues:
            return "问题已处理。", [call("finish", summary="修订完成")]
        m = v["acceptance"].get("matrix") or {}
        empty = [(r, c) for r in m.get("rows", []) for c in m.get("cols", [])
                 if (m.get("cells") or {}).get(f"{r}|{c}", {}).get("status", "empty") == "empty"]
        if empty:
            r, c = empty[0]
            q = f"{r} {c}"
            if q not in v["searches"]:
                return f"补查 {r}×{c}。", [call("web_search", query=q)]
            return f"{r}×{c} 确实找不到，如实标记。", [call("update_coverage", row=r, col=c, status="not_found",
                                                         tried_queries=[q])]
        if not _last_call_ok(v, "write_file"):
            return "逐条修订报告。", [call("write_file", path=report, content=compose(meta, flaw=False))]
        calls = [call("resolve_issue", issue_id=i["issue_id"], explanation=f"已修改：{i['description'][:40]}")
                 for i in open_issues]
        return "逐条说明修改。", calls + [call("finish", summary="修订完成")]

    # ---- work
    pre = []
    plan_titles = " ".join(i["title"] for i in v["plan"]["items"])
    for msg in v["inbox"]:
        if "回答" not in msg and msg[:20] not in plan_titles:
            items = v["plan"]["items"] + [{"id": f"h{len(v['plan']['items'])}", "title": f"回应委托人：{msg[:30]}",
                                           "status": "in_progress"}]
            pre.append(call("update_plan", items=items, reason=f"委托人新指示：{msg[:30]}"))
    m0 = v["acceptance"].get("matrix") or {}
    new_rows = [r for r in (m0.get("rows") or []) if r not in plan_titles]
    if new_rows and v["plan"]["version"] and not pre:
        items = v["plan"]["items"] + [{"id": f"r{len(v['plan']['items']) + i}", "title": f"补充调研对象 {r}",
                                       "status": "pending", "added_because": f"验收清单 v{v['acceptance']['version']} 新增"}
                                      for i, r in enumerate(new_rows)]
        pre.append(call("update_plan", items=items, reason=f"验收清单更新，新增调研对象 {new_rows}"))
    if mode == "write":
        if report not in v["artifacts"]:
            return "切换到写作：根据笔记撰写报告。", pre + [call("write_file", path=report, content=compose(meta, flaw=True))]
        return "报告初稿完成，提交校验。", pre + [call("finish", summary="初稿完成", self_assessment="Gamma 上下文资料不足")]

    m = v["acceptance"].get("matrix") or {}
    rows, cols = m.get("rows") or parse_goal(meta["goal"])[0], m.get("cols") or parse_goal(meta["goal"])[1]
    cells = m.get("cells") or {}
    sources = v["sources"]
    notes = v["notes"]
    for row in rows:
        for col in cols:
            cell = cells.get(f"{row}|{col}")
            if cell and cell["status"] != "empty":
                continue
            nids = [nid for nid, n in notes.items() if row in n.get("topics", []) and col in n.get("topics", [])]
            if nids:
                return f"{row}×{col} 已有笔记，更新覆盖矩阵。", pre + [call("update_coverage", row=row, col=col, status="covered", note_ids=nids)]
            cands = [sid for sid, s in sources.items()
                     if row.lower() in ((s.get("title") or "") + (s.get("url") or "")).lower()
                     and "injection" not in (s.get("flags") or []) and "low_quality" not in (s.get("flags") or [])]
            noted_src = {n["source_id"] for n in notes.values()}
            for sid in cands:
                sent = next((x for x in sentences(sources[sid].get("text", "")) if any(k in x for k in kws(col))), None)
                if not sent:
                    continue
                unnoted = [s for s in sources if s not in noted_src and "injection" not in (sources[s].get("flags") or [])]
                if not v["subagents"] and len(unnoted) >= 2 and "delegate_read" in tools:
                    return "有多份未读来源，派 reader 子 Agent 并行精读。", pre + [call(
                        "delegate_read", items=[{"source_id": s, "questions": cols} for s in unnoted[:4]])]
                return f"从 {sid} 记录 {row}×{col} 的发现。", pre + [call(
                    "save_note", source_id=sid, claims=[f"{row} 的{col}：{sent[:50]}"], quotes=[sent],
                    locator="正文", confidence="high", topics=[row, col])]
            q = f"{row} {col}"
            if q not in v["searches"]:
                return f"检索 {row} 的{col}。", pre + [call("web_search", query=q)]
            tried = set(v.get("attempted_urls", [])) | {s.get("url") for s in sources.values()}
            todo = [u for u in v.get("search_results", {}).get(q, []) if u not in tried][:2]
            if todo:  # independent calls in parallel
                return f"打开搜索结果 {todo}。", pre + [call("fetch_url", url=u) for u in todo]
            return f"{row}×{col} 找不到可靠资料，如实标记。", pre + [call(
                "update_coverage", row=row, col=col, status="not_found", tried_queries=[q])]
    return "覆盖矩阵已完成，切换到写作模式。", pre + [call("switch_mode", mode="write", reason="覆盖矩阵完成")]


def _last_call_ok(v, name) -> bool:
    last = v.get("last") or {}
    return any(c["name"] == name and c.get("ok") for c in last.get("calls", []))


def compose(meta, flaw: bool, wrapup: bool = False) -> str:
    v = meta["view"]
    m = v["acceptance"].get("matrix") or {}
    rows, cols = m.get("rows") or [], m.get("cols") or []
    cells = m.get("cells") or {}
    notes = v["notes"]

    def cite(row, col):
        c = cells.get(f"{row}|{col}") or {}
        ns = [notes[n] for n in c.get("note_ids", []) if n in notes]
        return ns

    table = "| 对象 | " + " | ".join(cols) + " |\n|---|" + "---|" * len(cols) + "\n"
    for r in rows:
        tds = []
        for c in cols:
            ns = cite(r, c)
            tds.append("见 " + "".join(f"[{n['source_id']}]" for n in ns) if ns else "未找到公开资料")
        table += f"| {r} | " + " | ".join(tds) + " |\n"
    paras = []
    for i, r in enumerate(rows):
        parts = []
        for c in cols:
            ns = cite(r, c)
            if ns:
                parts.append("；".join(f"{n['claims'][0]} [{n['source_id']}]" for n in ns[:2]))
        if not parts:
            continue
        if flaw and i == 0:
            paras.append(f"**{r}** 在三个维度上整体设计较为成熟，各机制之间配合紧密，适合需要长时间自主运行的复杂工程任务场景。")
        else:
            paras.append(f"**{r}**：" + "。".join(parts) + "。")
    missing = [k.replace("|", " 的") for k, c in cells.items() if c["status"] in ("not_found", "empty")]
    extra = ""
    human = [i for i in v["issues"].values() if i.get("origin") == "human"]
    if human and not flaw:
        cited = [n for n in notes.values() if "上下文" in "".join(n["claims"])]
        extra = "\n## 补充分析\n\n" + "针对委托人的意见补充：" + "；".join(
            f"{n['claims'][0]} [{n['source_id']}]" for n in cited[:3]) + "。\n"
    lim = "；".join(f"{x}：未找到公开资料" for x in missing) or "无明显缺口"
    return (f"# 调研报告：{meta['goal'][:40]}\n\n## 摘要\n\n本报告比较了 {'、'.join(rows)} 在{'、'.join(cols)}上的差异。"
            f"{'（收尾交付：部分内容未完成）' if wrapup else ''}\n\n"
            f"## 调研对象与方法\n\n调研对象为 {'、'.join(rows)}。方法：检索官方文档、博客与论文，摘录原文为笔记后归纳。\n\n"
            f"## 对比分析\n\n{table}\n" + "\n\n".join(paras) + "\n" + extra +
            f"\n## 结论\n\n三者在任务规划上分别采用待办清单、分层规划与单循环决策；上下文管理差异最大。\n\n"
            f"## 局限性\n\n{lim}。信息以来源获取时间为准，可能随产品更新而过时。\n")
