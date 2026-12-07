# 研究数字员工（Research Digital Employee）

一个可运行的最小"研究数字员工"：给它一个研究问题，它会定验收标准、自主规划、检索阅读、记录有原文依据的笔记、
写出带引用的报告，并经过校验、评审、逐条修订后交付；全过程可中断恢复、可追溯、可分叉重放。
设计说明见 [DESIGN.md](DESIGN.md)（§19 是提交版四问）。

## 快速开始

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
source .venv/bin/activate
```

**离线演示（无需任何 API key）**：确定性的 mock 模型 + 离线 mock 网页。所有平台机制（事件、恢复、子 Agent、验收闭环、追溯）都是真实运行的，只有"模型"和"互联网"是替身。

```bash
export DE_WEB=mock:experiments/fixtures/mockweb/site.json DE_LLM_PROVIDER=mock
de run researcher "对比 Alpha、Beta、Gamma 三款 Coding Agent 在任务规划、工具使用、上下文管理上的差异"
# → 先请你确认验收清单（回复“确认”或“加上 Delta”），然后自主执行，交付 report.md
de accept <task> --rating 5            # 或 de reject <task> --comment "上下文管理部分太浅" --add-budget 1
```

**真实运行**：设置 `ANTHROPIC_API_KEY` 后自动使用 Claude（main=claude-sonnet-5-5、light=claude-haiku-5-5、critic=claude-opus-5-5，见 `config/default.yaml`）。
搜索默认用 DuckDuckGo；配置 `TAVILY_API_KEY` / `BRAVE_API_KEY` 会优先使用；`GITHUB_TOKEN` 提高仓库 API 限额。

```bash
unset DE_WEB DE_LLM_PROVIDER
de run researcher "调研当前主流 Coding Agent（Claude Code、Codex CLI、Cursor、Aider、OpenHands）在任务规划、工具使用、上下文管理上的技术架构差异"
```

## 理解一个任务是怎么做出来的

```bash
de status <task>                      # 当前状态、计划、最近动作
de explain <task>                     # 一页执行叙述（每条都带事件 id）
de trace timeline <task>              # 按步：思考、工具、结果、状态转移、重试、干预、平台事件
de trace step <task> 17               # 第 17 步模型"精确地"看到了什么（重建的完整 prompt + manifest）
de trace why <task> --line 23         # 报告第 23 行从哪来：笔记 → 来源 → 抓取 → 当时的决策与上下文
de trace plan|acceptance|issues|interventions|errors|cost|tree <task>
de fork <task> --from-step 10 --override-prompt new.md --replay-tools --run   # 反事实调试
de diff <task_a> <task_b>             # 第一个分歧点 + 来源/矩阵/验收/成本对比
de analyze                            # 跨任务：状态与失败标签分布、最常不通过的验收条目
de viewer                             # 只读 Web Trace Viewer（http://127.0.0.1:8790）
```

## 其他命令

```bash
de worker [--concurrency 4] [--until-idle]      # 多个 worker 进程靠租约协调
de say <task> "重点放在上下文管理"                # 中途纠偏
de answer|approve|pause|resume|cancel <task>
de retry <task> | de budget add <task> --cost 2 | de rebuild | de materialize <task> --at-seq 120
de trigger fire ops_oncall --payload '{"service":"checkout","alert":"error_rate>5%","id":"A1"}'
de trigger serve                                # 事件 webhook：POST /trigger/<role>
de memory add --scope principal/default --text "报告用中文，篇幅控制在 3000 字内"
```

## 代码结构（与 DESIGN §3.2 模块索引一一对应）

```
de/platform/   事件存储（fencing/CAS）、状态机纯函数、租约与心跳线程、调度/看门狗/定时器、InfraHealth、
               LLM 网关（重试/降级/熔断/录制回放/故障注入）、工具框架与公共工具库（web/repo/paper/notes/files）、
               ContentGuard、隔离进程池、记忆服务（独立事件流）、Inbox、触发器、投影重建
de/runtime/    TaskState reducer、主循环（步边界提交）、Committer（唯一的状态转移入口）、PhaseManager、
               ControlTools、上下文投影 + manifest、压缩、Guards/预算、Monitor + EscalationLadder（L2）、
               Acceptance + VerifyPipeline + IssueTracker（L3）、Sanitizer、CrashGuard、PluginRegistry
de/roles/      researcher（完整岗位 + 插件）、reader（子 Agent）、ops_oncall（契约测试岗位，模拟环境）
de/observability/  trace / why / explain / fork / diff / analyze / OTel 导出 / 平台日志 / viewer
tests/         状态机属性测试、存储、端到端、真实 kill -9 崩溃点、poison、infra 挂起、看门狗、契约岗位、P3 架构测试
```

## 测试

```bash
pytest -q                   # 全部（含真实子进程 kill -9 的崩溃点测试，约数分钟）
pytest -q tests/test_lifecycle.py tests/test_e2e_researcher.py   # 快速子集
```

## 实现中发现并修正的问题（设计被代码检验的地方）

- **契约测试岗位发现平台 bug**：YAML 1.1 把 `human_acceptance: off` 解析成布尔 `False`，导致 ops_oncall 交付后不能自动关闭。修在 loader（平台），岗位定义不变。
- **CrashGuard 在开发中自证**：一个"从固定 blob 加载岗位时未注册工具"的 bug 让任务每次接手都崩溃；CrashGuard 依次执行"跳过 → 收尾 → 隔离"，`de trace timeline` 直接指出了异常位置。
- **P3 架构测试抓到边界泄漏**：运行时里出现了研究专属的 coverage matrix 概念。改为运行时提供通用的"验收矩阵"机制，研究员插件把它当作覆盖矩阵使用；citation 处理移到研究员岗位。
- **闲置判定**：`--until-idle` 的 worker 把"被已死 worker 持有、尚未过期的租约"误判为无事可做；改为等待租约过期后接手。

## 真实模型运行（Claude，$3 预算）

样例见 [samples/real/](samples/real/)。同一任务"调研 Claude Code、Aider、OpenHands 在任务规划、工具使用、上下文管理上的架构差异"跑了两次：

| | 第 1 次 | 第 2 次 | 第 3 次（[samples/real/run3](samples/real/run3/)） |
|---|---|---|---|
| 结果 | FAILED(budget)，无交付物 | DELIVERED(degraded, open_issues=2)，22KB | DELIVERED(degraded, open_issues=3)，20KB |
| 来源 / 笔记 | 12 / 26 | 25 / 25 | 23 / 20 |
| 成本 | $3.05（5 个子 Agent 占 $2.59） | $2.88，39 步 | $2.88，38 步；账面与 usage 表一致 |

第 1 次失败由 `de explain` / `de trace timeline` 直接定位，暴露出 mock 测不出的问题，均已修复并加了回归测试：

- **收尾预留没有被保护**：子 Agent 在主模型上精读，完成后才计入成本，超支吃掉了 15% 收尾预留 → 进入 wrapup 即失败。现在收尾预留从进入 wrapup 时起算；子任务预算从父任务剩余工作预算中预扣；reader 改用 light 模型。
- **wrapup 阶段模型在重读资料**：wrapup 只保留写作与查笔记工具。
- **并行 repo 调用同时克隆同一仓库冲突**：按仓库加锁。
- **`repo_info` 不跟随 301**（OpenHands 仓库已改名）。
- **ContentGuard 误报**："system prompt" 字样在 Anthropic 官方文档里大量出现，规则收紧为"要求泄露系统提示"类句式。
- **模型把数组参数传成字符串**（一步 7 条笔记全部作废）：Sanitizer 自动包成数组。
- **被丢弃的截断响应未计入预算**：现在计入。

第 3 次又暴露两处：
- **干预效果的度量与动作不匹配**：L2"切换到写作"却按"新增笔记数"判定效果，被误判无效而升级到求助（委托人回答后继续完成）。现在 at_risk 与切换模式类干预按交付物进展判定。
- **研究员校验器误报**（问题单 I1、I2）：方法章节的子章节、明确标注为"推断"的段落被要求引用。只改研究员插件，平台未动；用修复后的校验器重查第 3 次报告，这两条不再出现。

剩余的真实问题是"引用的来源没有笔记"（模型读了原文但没存笔记就直接引用），以及 $3 预算对这个题目偏紧（主要成本是每步约 18k token 的上下文投影）。

## 首版只有接口、未实现（DESIGN §17）

代码执行沙箱、组织知识库、经验记忆的自动提炼（目前只有最小规则版）、跨员工委派、完整身份/PII、MCP 连接器中心、
多机部署（SQLite → Postgres）。Web Trace Viewer 为标准库实现的最小只读版。
