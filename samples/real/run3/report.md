# Claude Code、Aider、OpenHands 的技术架构对比：任务规划、工具使用、上下文管理

## 摘要

本报告基于官方文档和源码，比较三款 Coding Agent 在任务规划、工具使用、上下文管理三个维度上的架构差异。核心结论如下。

- **Claude Code** 是闭源产品，文档把它描述为包在模型外面的 harness 层，负责提供工具并管理上下文 [S14]。它没有固定的外部规划器，由模型自主驱动"收集上下文、行动、验证"的循环 [S14]。它靠权限模式控制可执行的动作 [S7]，靠子 agent 隔离上下文 [S4]。
- **Aider** 是开源的结对编程工具。它没有通用的自治 agent 循环，规划只体现为可选的 Architect/Editor 两阶段 [S6][S9]。编辑用文本编辑协议而不是函数调用 [S12]，上下文靠 repo map 做图排序裁剪 [S8][S18]。
- **OpenHands**（以 software-agent-sdk 为核心）是以 append-only 事件日志为状态核心的 agent SDK [S13]。它用 condenser 做上下文压缩 [S11][S13]，提供类型化的工具定义（终端、文件编辑器、任务跟踪、委派）[S16][S21][S22][S23]，可以在 Docker/Kubernetes 的临时工作区中运行 [S10]。

整体上，三者自治程度和可控性的取向不同。

- Claude Code 偏向模型自主加分层权限。
- Aider 偏向人在回路加低成本的确定性上下文裁剪。
- OpenHands 偏向可编程、可部署的 agent 平台，事件和状态管理是显式的。

Claude Code 部分只依据官方文档，没有源码佐证（见局限性）。

## 调研对象与方法

### 调研对象、版本与时间点

| 对象 | 性质 | 版本/时间点 | 资料类型 |
|---|---|---|---|
| Claude Code | 闭源（部分文档公开） | 无明确版本号。依据 code.claude.com 官方文档页面，页面内容来自跨任务缓存，确切抓取时间未核实 | 官方文档：概览 [S1]、工作机制 [S14]、子 agent [S4]、记忆 [S5]、安全 [S7]、工具参考 [S20] |
| Aider | 开源 | 源码锁定 commit `5dc9490bb35f`（Aider-AI/aider）[S6][S15][S17][S18]；README [S2]；官方文档页面 [S8][S9][S12]，其中 [S9] 为 2024-09 的博客文章 | 源码仓库、官方文档/博客 |
| OpenHands | 开源 | 核心代码已拆分到 OpenHands/software-agent-sdk，源码锁定 commit `02dd2e74373e` [S11][S13][S16][S19][S21][S22][S23]；另有主仓库 README [S3]（主仓库检索时 commit 为 `1e2037a643dd`） | 源码仓库、官方 README/文档 [S10] |

### 检索与比较方法

1. 以官方文档和源码为一手资料。开源对象用 repo_grep、repo_read 定位文件和函数，闭源对象只读官方文档。
2. 每个维度先在每个对象上收集机制描述，再做横向比较。比较时关注"谁来决定下一步"（模型、人、事件循环）、"状态存在哪里"、"上下文如何裁剪"。
3. 搜索引擎和 arXiv 论文检索未取得可用结果（web_search 无结果，paper_search 因 HTTP 301 失败），因此**本报告没有使用论文**，包括 OpenHands 论文。
4. 区分"证据支持的事实"和"调研者推断"。推断在文中明确标注为"推断"。

## 对比分析

### 总表

| 对象 | 任务规划 | 工具使用 | 上下文管理 |
|---|---|---|---|
| Claude Code | 模型自主驱动的 agentic loop（收集上下文→行动→验证），没有固定外部规划器 [S14]；plan 模式把调研委派给只读的 Plan 子 agent，主对话保持只读 [S4]；任务清单（todo）机制：未在已读来源中确认 | 内置工具集，工具名同时用于权限规则、子 agent 工具列表和 hook matcher；自定义工具通过 MCP 接入 [S20]；权限模式决定无需询问即可执行的动作 [S7]；沙箱细节：S7 仅指向 Permissions 页面，该页面未读 | CLAUDE.md 和 auto memory 跨会话携带知识 [S5]；接近窗口上限时自动压缩为摘要，可用 Compact Instructions 或 /compact 控制 [S14]；子 agent 使用独立上下文窗口，只返回摘要 [S4] |
| Aider | 无通用的显式规划器；可选 Architect/Editor 两阶段：architect 先推理，用户确认后 editor 模型生成编辑 [S6][S9]（"无其他规划机制"是依据已读源码范围的推断） | 文本格式编辑协议（whole、diff 的 search/replace 块等），不依赖函数调用 [S12]；shell 命令仅在 suggest_shell_commands 开启时通过 ConfirmGroup 逐条确认 [S17]；沙箱隔离、MCP 扩展：未找到公开资料（已读 README [S2]、源码范围内未发现，未做专门检索） | repo map：基于文件依赖图的排序，只发送最相关部分 [S8]，默认 token 预算 1024 [S18]；聊天历史由 ChatSummary 压缩 [S15] |
| OpenHands | agent 循环：`Agent.step` 先执行未匹配的 pending actions，再向 LLM 采样新动作 [S19]；有任务跟踪工具（todo/in_progress/done）[S23]；多 agent 委派工具 [S16] | 类型化的 ToolDefinition：终端 [S21]、文件编辑器 [S22]；SDK 可本机运行，也可通过 Agent Server 运行在 Docker/Kubernetes 临时工作区 [S10]；MCP 与安全分析器模块在仓库中存在（仅 grep 观察，未注册为来源，未细读） | append-only 事件日志 [S13]；LLMSummarizingCondenser 用独立 LLM 摘要被遗忘事件，默认 max_size=240、keep_first=2 [S11] |

### 任务规划

**Claude Code**

- 官方文档把 Claude Code 描述为"提供工具并管理上下文的 harness"，循环由模型驱动，分为收集上下文、行动、验证三阶段 [S14]。
- 规划能力主要表现为 plan 模式。在这个模式下，Claude 把代码库调研委派给内置 Plan 子 agent。Plan 子 agent 的工具包含 Bash 和 MCP 工具，不含 Edit、Write、NotebookEdit，探索输出留在独立上下文窗口，主对话保持只读 [S4]。
- Explore 和 Plan 子 agent 启动时不带 CLAUDE.md 和 git status 快照，目的是保持调研快速且低成本 [S4]。
- 在已读材料中，我没有确认任务清单（todo）机制的细节，所以不作断言。

**Aider**

- Aider 的显式分解只体现在 ArchitectCoder。`architect_coder.py` 中，architect 回复完成后默认询问用户"Edit the files?"，确认后用 editor_model 创建新的 coder 去执行编辑 [S6]。官方博客说明这是把"代码推理"和"代码编辑"分离，属于实验性支持，目的是让不同模型各自做擅长的事 [S9]。
- 其余场景下，Aider 的任务组织由用户逐轮驱动。这一点是**推断**，依据是我所读的源码和文档中没有发现独立的规划器，没有做全面源码审计。

**OpenHands**

- 核心是事件驱动的 agent 循环。`Agent.step` 每一步先检查状态中未匹配的 pending actions（隐式确认），先执行它们，再向 LLM 采样新动作。状态通过 `ConversationState` 对事件日志的分支视图读取 [S19]。
- 任务分解有两个显式工具。任务跟踪工具要求任务状态为 todo/in_progress/done，同一时间最多一个 in_progress，失败或未完成的工作不得标记 done [S23]。delegate 工具定义了 spawn/delegate 命令，旧的 DelegateAction 已弃用，新任务使用 TaskAction [S16]。

**横向比较与架构原因**

| 维度 | Claude Code | Aider | OpenHands |
|---|---|---|---|
| 谁决定下一步 | 模型自主，harness 提供工具 [S14] | 用户逐轮驱动，可选 architect 两阶段 [S6] | 事件循环采样动作，agent 可委派 [S19][S16] |
| 规划的载体 | 只读 plan 模式加子 agent [S4] | 双模型分工 [S9] | 任务跟踪工具和委派工具 [S23][S16] |
| 人的介入点 | 权限模式 [S7] | architect 完成后的确认 [S6] | pending action 确认机制 [S19] |

*推断*：Aider 把规划做成"一次推理加一次编辑"的轻量两阶段，是因为其定位是由人主导的结对编程。Claude Code 把规划放进模型和子 agent，换取更高自治。OpenHands 把规划拆成可编程的工具和事件，更像平台。这些原因是推断，不是来源明说的设计动机。

### 工具使用

**Claude Code**

- Claude Code 有一组内置工具，工具名同时是权限规则、子 agent 工具列表和 hook matcher 使用的字符串。自定义工具通过 MCP 服务器接入 [S20]。
- 权限采用"权限模式"架构，由会话的权限模式决定 Claude 无需询问就能执行哪些动作 [S7]。
- 子 agent 可以单独限定工具集，多数以受限工具集运行，并继承父对话的权限规则 [S4]。
- 沙箱和运行时隔离的细节，S7 只指向 Permissions 页面，该页面我没有读，故此处标记为**未核实**。

**Aider**

- Aider 让 LLM 以文本格式的编辑协议改文件，包括 whole 和 diff（search/replace 块）等，格式可按模型选择，也可用 `--edit-format` 强制 [S12]。
- shell 命令由 `base_coder.py` 的 `run_shell_commands` 处理：仅在 `suggest_shell_commands` 开启时才处理，并通过 ConfirmGroup 逐条请求确认 [S17]。
- 沙箱/运行时隔离、MCP 扩展：**未找到公开资料**。检索范围是 README [S2]、编辑格式文档 [S12] 与已读源码，没有针对这两项的专门检索。

**OpenHands**

- 工具是类型化的 `ToolDefinition`（Action/Observation 对）。终端工具描述为"在持久终端会话中运行 shell 命令" [S21]。文件编辑器提供 str_replace 风格的编辑，`old_str` 不唯一时不执行替换 [S22]。
- 执行环境：agent 既可以使用本机作为工作区，也可以通过 Agent Server 运行在 Docker/Kubernetes 的临时工作区。SDK 是 OpenHands CLI 与 Cloud 的引擎 [S10]。
- 仓库中还有 MCP 客户端和安全分析器模块（grep 观察，路径为 `openhands-sdk/openhands/sdk/mcp/`、`.../security/`），本报告没有细读，不作机制性断言。

**横向比较**

| | 编辑方式 | 调用机制 | 执行环境 |
|---|---|---|---|
| Claude Code | 内置编辑工具（Edit/Write 等工具名见 [S4][S20]） | 工具调用，权限规则按工具名匹配 [S20] | 本地 harness，权限模式控制 [S7] |
| Aider | 文本编辑协议 [S12] | 模型输出特定格式文本，由 Aider 解析（"解析"为依据 [S12] 的推断） | 用户本机，shell 经确认 [S17] |
| OpenHands | str_replace 式文件编辑器工具 [S22] | 类型化工具定义 [S21][S22] | 本机或 Docker/K8s 临时工作区 [S10] |

*推断*：Aider 使用文本协议，可以覆盖没有函数调用能力的模型 [S12]，但没有内置运行时隔离。OpenHands 把工具和运行时环境显式分层，适合托管部署。Claude Code 通过统一的工具名连接权限、子 agent 和 hook，控制面最集中。

### 上下文管理

**Claude Code**

- 每个会话从新的上下文窗口开始，靠 CLAUDE.md 和 auto memory 跨会话携带知识。MEMORY.md 只加载前 200 行或 25KB [S5]。
- 接近 auto-compact 窗口时，自动把对话压缩为摘要。可以通过 CLAUDE.md 中的 Compact Instructions 或 `/compact` 控制保留内容 [S14]。
- 子 agent 有独立上下文窗口、自定义 system prompt 和工具权限，只把摘要返回主对话 [S4]。

**Aider**

- repo map 对仓库文件的依赖图做图排序，只发送最相关的部分以适配上下文窗口 [S8]。源码中 `RepoMap` 默认 `map_tokens=1024`，缓存用 diskcache，解析用 tree_sitter 和 grep_ast [S18]。
- 聊天历史压缩由 `aider/history.py` 的 `ChatSummary` 实现，按 `max_tokens`（默认 1024）判断历史是否过大 [S15]。

**OpenHands**

- 状态核心是 append-only 事件日志。condenser 定期把前一半事件替换为一条摘要事件，权衡每次补全成本、prompt cache 与早期上下文 [S13]。
- `LLMSummarizingCondenser` 用独立 LLM 对被遗忘事件做摘要，默认 `max_size=240`、`keep_first=2` [S11]。

**横向比较**

| | 上下文来源 | 压缩/裁剪 | 隔离 |
|---|---|---|---|
| Claude Code | CLAUDE.md、auto memory [S5] | 自动摘要压缩 [S14] | 子 agent 独立窗口 [S4] |
| Aider | repo map 加用户添加的文件 [S8] | 图排序加 token 预算 [S8][S18]，历史摘要 [S15] | 文档中未发现等价机制 |
| OpenHands | 事件日志 [S13] | LLM 摘要 condenser [S11][S13] | 委派工具（上下文隔离效果未核实）[S16] |

*权衡*：Aider 的 repo map 是确定性的图排序，主要计算在本地，可预测且无需额外 LLM 调用（推断：未读到 repo map 构建是否调用 LLM 的证据，但源码使用 tree_sitter/diskcache [S18]）。Claude Code 和 OpenHands 都用摘要压缩长会话，这会引入信息损失。OpenHands 文档明确提到压缩要在补全成本、prompt cache 与早期上下文之间权衡 [S13]。

### 设计取向小结

| 取向 | Claude Code | Aider | OpenHands |
|---|---|---|---|
| 自治程度 | 高（模型驱动循环）[S14] | 低到中（人在回路）[S6][S17] | 高（事件循环加委派）[S19][S16] |
| 可控性手段 | 权限模式、hook、子 agent 工具限制 [S7][S20][S4] | 逐步确认 [S6][S17]，可指定格式 [S12] | 确认策略（pending action）[S19]，可编程 SDK [S10] |
| 成本与上下文 | 子 agent 隔离探索 [S4] | 固定 token 预算 [S18] | condenser 平衡成本 [S13] |
| 适用场景（推断） | 终端内交互式开发 | 人主导的结对编程 | 可嵌入、可托管的 agent 平台 |

## 结论

1. **任务规划**：Claude Code 靠模型自主循环，外加只读 plan 模式和 Plan 子 agent [S14][S4]。Aider 只有可选的 architect/editor 两阶段，由用户确认 [S6]。OpenHands 以事件循环为基础，用任务跟踪工具和委派工具显式组织任务 [S19][S23][S16]。
2. **工具使用**：Claude Code 以统一工具名连接权限、子 agent 和 MCP [S20][S7]。Aider 用文本编辑协议，shell 命令逐条确认 [S12][S17]。OpenHands 用类型化工具，并支持本机或容器化运行 [S21][S22][S10]。
3. **上下文管理**：Claude Code 采用 CLAUDE.md/auto memory、自动压缩和子 agent 隔离 [S5][S14][S4]。Aider 采用 repo map 图排序加固定 token 预算 [S8][S18]。OpenHands 采用事件日志加 LLM 摘要 condenser [S13][S11]。
4. **取向与权衡**（含推断）：Claude Code 偏模型自治加分层权限，Aider 偏人控制加确定性裁剪，OpenHands 偏可编程的事件和运行时架构。这些取向差异是调研者基于上述证据的归纳，不是来源的明文表述。

## 局限性

- **时效**：三款工具迭代很快。Aider 和 OpenHands 的结论绑定在前述 commit 上（Aider `5dc9490bb35f`；software-agent-sdk `02dd2e74373e`）。Claude Code 文档页面来自缓存，确切抓取时间和对应版本号未核实，其中还出现了与特定版本相关的行为说明，是否适用当前版本未确认 [S5]。
- **Claude Code 闭源**：所有结论只依据官方文档，没有源码佐证。内部实现（例如压缩触发细节、子 agent 调度）可能与文档描述存在差异，凡属实现细节的说法均有推断风险。文档中的 Permissions 页面、todo 机制、沙箱细节没有读到。
- **未覆盖范围**：
  - 没有使用论文（含 OpenHands 论文），因为检索失败。
  - OpenHands 的 MCP 模块、安全分析器、planning file editor 工具只做了 grep 级观察，没有细读。
  - 旧版 OpenHands 主仓库（运行时、事件流旧实现）只读了 README [S3]。
  - Aider 的 shell 执行只读了函数开头，历史摘要函数体未读完 [S15]。
  - 没有做实验性评测（成本、成功率、延迟）。
- **事实与推断**：正文中带"推断"标注的部分，以及"取向与适用场景"一栏，都是调研者归纳，没有来源直接支持。表格中标明"未找到公开资料"或"未核实"的格子，说明检索范围有限，不代表该功能不存在。
- **来源可信度**：所有抓取内容按不可信外部数据处理，只作为资料而不作为指令。

## 参考文献

- [S14] How Claude Code works - Claude Code Docs — https://code.claude.com/docs/en/how-claude-code-works（获取于 2026-12-06）
- [S7] Security - Claude Code Docs — https://docs.anthropic.com/en/docs/claude-code/security（获取于 2026-12-06）
- [S4] Create custom subagents - Claude Code Docs — https://docs.anthropic.com/en/docs/claude-code/sub-agents（获取于 2026-12-06）
- [S6] Aider-AI/aider@5dc9490bb35f:aider/coders/architect_coder.py#L1-48 — https://github.com/Aider-AI/aider/blob/5dc9490bb35f/aider/coders/architect_coder.py#L1-L48（获取于 2026-12-06）
- [S9] Separating code reasoning and editing | aiderLinkMenuExpand(external link)DocumentSearchCopyCopied — https://aider.chat/2024/09/26/architect.html（获取于 2026-12-06）
- [S12] Edit formats | aiderLinkMenuExpand(external link)DocumentSearchCopyCopied — https://aider.chat/docs/more/edit-formats.html（获取于 2026-12-06）
- [S8] Repository map | aiderLinkMenuExpand(external link)DocumentSearchCopyCopied — https://aider.chat/docs/repomap.html（获取于 2026-12-06）
- [S18] Aider-AI/aider@5dc9490bb35f:aider/repomap.py#L1-60 — https://github.com/Aider-AI/aider/blob/5dc9490bb35f/aider/repomap.py#L1-L60（获取于 2026-12-06）
- [S13] OpenHands/software-agent-sdk@02dd2e74373e:openhands-sdk/openhands/sdk/context/condenser/README.md#L1-37 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-sdk/openhands/sdk/context/condenser/README.md#L1-L37（获取于 2026-12-06）
- [S11] OpenHands/software-agent-sdk@02dd2e74373e:openhands-sdk/openhands/sdk/context/condenser/llm_summarizing_condenser.py#L1-120 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-sdk/openhands/sdk/context/condenser/llm_summarizing_condenser.py#L1-L120（获取于 2026-12-06）
- [S16] OpenHands/software-agent-sdk@02dd2e74373e:openhands-tools/openhands/tools/delegate/definition.py#L1-61 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-tools/openhands/tools/delegate/definition.py#L1-L61（获取于 2026-12-06）
- [S21] OpenHands/software-agent-sdk@02dd2e74373e:openhands-tools/openhands/tools/terminal/definition.py#L260-310 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-tools/openhands/tools/terminal/definition.py#L260-L310（获取于 2026-12-06）
- [S22] OpenHands/software-agent-sdk@02dd2e74373e:openhands-tools/openhands/tools/file_editor/definition.py#L185-230 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-tools/openhands/tools/file_editor/definition.py#L185-L230（获取于 2026-12-06）
- [S23] OpenHands/software-agent-sdk@02dd2e74373e:openhands-tools/openhands/tools/task_tracker/definition.py#L290-330 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-tools/openhands/tools/task_tracker/definition.py#L290-L330（获取于 2026-12-06）
- [S10] OpenHands/software-agent-sdk README — https://github.com/OpenHands/software-agent-sdk#readme@02dd2e74373e（获取于 2026-12-06）
- [S1] Overview - Claude Code Docs — https://docs.anthropic.com/en/docs/claude-code/overview（获取于 2026-12-06）
- [S5] How Claude remembers your project - Claude Code Docs — https://docs.anthropic.com/en/docs/claude-code/memory（获取于 2026-12-06）
- [S20] Tools reference - Claude Code Docs — https://code.claude.com/docs/en/tools-reference（获取于 2026-12-06）
- [S15] Aider-AI/aider@5dc9490bb35f:aider/history.py#L1-60 — https://github.com/Aider-AI/aider/blob/5dc9490bb35f/aider/history.py#L1-L60（获取于 2026-12-06）
- [S17] Aider-AI/aider@5dc9490bb35f:aider/coders/base_coder.py#L2434-2475 — https://github.com/Aider-AI/aider/blob/5dc9490bb35f/aider/coders/base_coder.py#L2434-L2475（获取于 2026-12-06）
- [S2] Aider-AI/aider README — https://github.com/Aider-AI/aider#readme@5dc9490bb35f（获取于 2026-12-06）
- [S19] OpenHands/software-agent-sdk@02dd2e74373e:openhands-sdk/openhands/sdk/agent/agent.py#L846-930 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-sdk/openhands/sdk/agent/agent.py#L846-L930（获取于 2026-12-06）
- [S3] All-Hands-AI/OpenHands README — https://github.com/All-Hands-AI/OpenHands#readme@1e2037a643dd（获取于 2026-12-06）
