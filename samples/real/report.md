# Claude Code、Aider、OpenHands 的任务规划、工具使用与上下文管理架构对比

## 摘要

本报告比较三款 Coding Agent 在任务规划、工具使用、上下文管理三个维度的架构差异。证据来自官方文档和开源源码。Claude Code 闭源，只能依据官方文档，其内部实现不在可核实范围内。

核心发现如下：

- **任务规划**：三者走的是三条不同的路线。
  - Claude Code 以"权限模式 + 子 agent + 规划工作流"组织规划，规划主要靠产品层面的流程和模式。[S20][S16][S4]
  - Aider 把规划固化为"Architect → Editor"两阶段、双模型流水线。[S10][S6]
  - OpenHands SDK 把规划放在一个逐步执行的 agent 循环里，并提供显式的任务跟踪工具。[S18][S21]
- **工具使用**：
  - Claude Code 用分层权限规则、沙箱、hook 和 MCP 做安全边界与扩展。[S17][S11][S1]
  - Aider 以"文本编辑格式 + git 自动提交 + shell 命令需用户确认"为核心，边界在人机交互上。[S13][S22]
  - OpenHands 把工具抽象为结构化的 `ToolDefinition`，并支持本机或容器化的工作区。[S24][S25][S12]
- **上下文管理**：
  - Claude Code 用记忆文件（CLAUDE.md）和子 agent 的独立上下文窗口。[S5][S4]
  - Aider 用 repo map 加聊天历史摘要。[S9][S19]
  - OpenHands 用事件列表加可插拔的 Condenser。[S15][S14]

文中凡是"推断"都已标注，并与"有公开资料直接支撑的事实"分开。

## 调研对象与方法

**调研对象**：

1. **Claude Code**：Anthropic 的 agentic 编码工具。闭源，只有官方文档。
2. **Aider**：终端里的结对编程工具。开源，仓库为 Aider-AI/aider。[S2]
3. **OpenHands**：开源 Coding Agent 平台。本报告读取了 README、`AGENTS.md`，以及其新一代 `software-agent-sdk` 仓库的源码。[S3][S7][S12]

**资料类型**：

- 官方文档：
  - Claude Code：概览、子 agent、记忆、权限、设置、工作流等页面。[S1][S4][S5][S11][S16][S17][S20]
  - Aider：repo map、architect 模式、编辑格式等页面。[S9][S10][S13]
- 源码仓库（以 commit 固定）：
  - Aider：`aider/coders/architect_coder.py`、`base_coder.py`、`history.py`，commit `5dc9490bb35f`。[S6][S22][S19]
  - OpenHands：`software-agent-sdk` 的 agent、condenser、工具定义等，commit `02dd2e74373e`。[S14][S15][S18][S21][S23][S24][S25]
  - OpenHands 主仓库的 `AGENTS.md`，commit `1e2037a643dd`。[S7]
- 未使用技术博客或第三方评测。

**检索方式**：

- 直接抓取官方文档页面。
- 用仓库 grep 和分段读取定位源码。
- 对已注册的来源做关键词检索。
- 关键论断先存为带逐字引文的笔记，再写入报告。

**版本与时间点**：

- Aider 和 OpenHands 的结论对应上述 commit。
- Claude Code 文档页面未固定版本。部分文档页自带版本相关说明，例如记忆文档涉及 v2.1.309 前后的变化，设置文档提到 v2.1.314。[S5][S11]
- 部分文档（S1、S4、S5、S9、S10、S11、S13）来自跨任务缓存，时效以原始抓取时间为准，具体日期本报告无法给出。
- Aider 的 architect 文档文章日期标注为 2024-09-26，文章本身可能早于当前实现。[S10]

## 对比分析

### 总表

| 对象 | 任务规划 | 工具使用 | 上下文管理 |
|---|---|---|---|
| Claude Code | 有 plan 权限模式，用于修改前探索代码库 [S20]；有"编辑前先规划供审阅"的工作流 [S16]；子 agent 可承接研究类子任务 [S4]；官方称能规划方案并跨多文件编码、验证 [S1] | 分层 allow/ask/deny 权限规则 [S11][S17]；文件系统/网络的强制隔离靠 sandboxing；`PreToolUse` hook 可在执行前检查完整命令 [S17]；通过 MCP 接入外部工具和数据源 [S1][S21] | 项目 CLAUDE.md 在 `/compact` 后重新从磁盘读取注入 [S5]；子 agent 使用独立上下文窗口，只返回摘要 [S4]；把研究委派给子 agent 以保持主上下文干净 [S16] |
| Aider | Architect/Editor 两阶段：Architect 描述解法，Editor 产出具体编辑；两者可用不同模型，Architect 回复后需用户确认（除非 `auto_accept_architect`）[S10][S6] | 多种文本编辑格式（whole、diff、diff-fenced、udiff），按模型选择，可用 `--edit-format` 覆盖 [S13]；编辑后自动 git commit [S22]；运行 LLM 建议的 shell 命令前要求用户确认 [S22] | 用整个 git 仓库的精简 repo map 作为上下文，大仓库只发最相关部分 [S9]；`ChatSummary` 在历史超过 token 上限时用模型摘要 [S19]；Editor 子 Coder 的 `map_tokens=0` [S6] |
| OpenHands | 单步 agent 循环 `Agent.step`，含待处理动作、用户消息 hook、采样新动作等环节 [S18]；提供显式的 `TaskTrackerTool`，状态为 todo / in_progress / done [S21]；SDK 支持多 agent 任务 [S12] | 结构化 `ToolDefinition`（`TerminalTool` 为持久终端会话，`FileEditorTool` 用于查看/创建/编辑文件并按路径声明资源锁）[S24][S25]；工作区可为本机或 Docker/Kubernetes 临时工作区 [S12]；SDK 有 `mcp_config` 机制 [S23] | 以 Event 列表为历史，Condenser 把事件列表压缩成更短的列表 [S15]；`LLMSummarizingCondenser` 保证系统提示事件在视图开头 [S14]；压缩是 `step` 循环的内置环节 [S18] |

表中所有格子都有公开资料支撑。Claude Code 内部的规划和上下文压缩算法未找到公开资料，见"局限性"。

### 任务规划

**Claude Code**

- 官方文档提供了 `plan` 权限模式，用于在修改前探索代码库。该模式与 `acceptEdits`、`auto`、`dontAsk`、`bypassPermissions` 并列。[S20]
- 通用工作流文档给出"编辑前先规划供审阅"的使用方式。[S16]
- 子 agent 在独立上下文窗口中工作，可用于承接研究类子任务。[S4]
- 关于显式 todo：S4 的工具列表文本中出现了 `TodoWrite` 和 `TaskList` 等名称。[S4] 这只是名称层面的佐证，本报告没有读取其行为细节。
- 综合判断：公开资料中的规划是"模式切换 + 人工审阅点 + 子 agent 分工"，没有看到固定的多阶段流水线。

**Aider**

- 规划被固化为 Architect/Editor 两阶段。[S10] Architect 模型描述解法，Editor 模型产出具体编辑指令。文档给出的动机是推理强的模型（以 o1 为例）并不擅长输出格式化的编辑指令。[S10]
- 源码显示，architect 回复完成后需要用户确认，除非设置了 `auto_accept_architect`。随后创建编辑器 Coder，其模型可与主模型不同。[S6]
- 编辑器 Coder 关闭 shell 命令建议，且 `map_tokens=0`，也就是不再附带 repo map。[S6]

**OpenHands**

- SDK 的 `Agent.step` 是单步循环。它先执行未匹配的待处理动作（确认模式），再检查 `UserPromptSubmit` hook 是否拦截用户消息，之后才采样新动作。[S18]
- SDK 提供显式的 `TaskTrackerTool`，任务状态为 todo / in_progress / done。它还为其他 agent 的 todo 工具所用的状态名（如 pending、completed）做了别名映射。[S21]
- 仓库说明 SDK 承载 agent、conversations、events 等组件，并支持多 agent 任务。[S7][S12]

**差异比较**

| 对比点 | Claude Code | Aider | OpenHands |
|---|---|---|---|
| 规划的载体 | 权限模式与工作流（产品层） | 代码里写死的两阶段流水线 | agent 循环与显式任务工具（框架层） |
| 是否有显式 todo 数据结构 | 工具名称层面有迹象（未核实行为）[S4] | 未见 | 有，`TaskTrackerTool` [S21] |
| 是否按角色拆模型 | 未见公开资料说明 | 是，Architect/Editor 可用不同模型 [S6] | 未见 |
| 人工介入点 | plan 模式与权限审批 [S20] | architect 结果的确认 [S6] | 确认模式（待处理动作）[S18] |

### 工具使用

**Claude Code**

- 权限由 allow/ask/deny 规则控制，指定哪些操作可以不经询问直接执行。[S11]
- 文档说明权限系统是分层的。文件系统和网络的强制隔离不依赖命令文本，靠 sandboxing 实现。要在命令执行前用自定义逻辑检查完整命令，用 `PreToolUse` hook。[S17]
- 权限模式中，`bypassPermissions` 仅建议用于隔离容器或虚拟机。[S20]
- 文档指出，某些目录限制设置不约束 shell 命令、MCP 工具和 hook 运行的程序，要限制 shell 的写入位置需用 sandboxing。[S17]
- MCP 是连接外部数据源和工具的开放标准，Claude Code 可借此接入外部能力。[S1][S21]

**Aider**

- 让 LLM 编辑文件的方式是多种文本"编辑格式"：whole、diff（搜索/替换块）、diff-fenced、udiff。系统按模型选择最优格式，可用 `--edit-format` 覆盖。[S13]
- 源码显示，对编辑过的文件会自动 git commit。`auto_commits` 或 `dry_run` 可关闭此行为。[S22]
- 运行 LLM 建议的 shell 命令前会请求用户确认，且需要显式的"是"。[S22]
- 本报告未发现 Aider 内置 MCP 或沙箱的公开资料。这不等于它不存在，只代表本次检索没有找到。

**OpenHands**

- 工具是继承 `ToolDefinition` 的结构化类。`TerminalTool` 提供持久终端会话里的 shell 执行。[S24]
- `FileEditorTool` 提供查看、创建、编辑文件，并按目标文件路径声明资源锁。[S25]
- 执行环境上，agent 既可用本机作为工作区，也可通过 Agent Server 在 Docker/Kubernetes 等临时工作区中运行。[S12]
- 主仓库 README 说明默认在本机运行，也可连接多种 agent 后端，如 Docker 容器、虚拟机或企业自有基础设施。[S3]
- SDK 有 `mcp_config` 机制。ACP agent 把配置的 MCP 服务器转发给 ACP 子进程，而不在进程内创建 MCP 工具。[S23]

**差异比较**

| 对比点 | Claude Code | Aider | OpenHands |
|---|---|---|---|
| 工具抽象 | 工具加权限规则 [S11] | 以"文本编辑格式"为主，编辑内容是模型输出的文本 [S13] | 结构化 `ToolDefinition` 类 [S24][S25] |
| 执行环境 | 用户本机，可叠加 sandboxing [S17] | 用户本机的终端和 git 仓库 [S22] | 本机，或容器/K8s 工作区 [S12] |
| 安全边界 | 规则 + 模式 + 沙箱 + hook [S17][S20] | 人工确认 shell 命令；git 提交可回退（提示 `/undo`）[S22] | 确认模式 [S18]；容器隔离的工作区 [S12] |
| 扩展机制 | MCP [S1]；hook [S17] | 本次未找到公开资料 | MCP 配置 [S23]；工具类可扩展 [S24] |

### 上下文管理

**Claude Code**

- 项目根目录的 `CLAUDE.md` 在 `/compact` 后会从磁盘重新读取并注入会话。[S5] 也就是说，记忆文件是跨压缩持久的"硬上下文"。
- 子 agent 在独立上下文窗口中工作，只返回摘要，避免污染主会话。[S4]
- 如果子任务直接在主对话里运行，搜索结果、日志等大量内容会灌入主上下文，这正是设计子 agent 的原因。[S4]
- 通用工作流文档也建议把研究委派给子 agent，以保持主上下文干净。[S16]
- 自动压缩的触发条件和摘要算法未找到公开资料。[推断] 文档只说明了 `/compact` 的行为，自动压缩的细节只能留作未知。

**Aider**

- 用整个 git 仓库的精简 repo map（关键类、函数签名）作为上下文，随每次请求发送。[S9]
- LLM 可据此请求文件，Aider 提示用户把文件加入聊天。大仓库只发送最相关的部分。[S9]
- `ChatSummary` 用模型对聊天历史摘要，当历史 token 数超过 `max_tokens`（默认 1024）时触发。[S19]
- Editor 子 Coder 的 `map_tokens=0`，说明 repo map 只在规划阶段使用，编辑阶段不再带。[S6]

**OpenHands**

- Condenser 是抽象接口：输入 Event 列表，输出更短的列表。agent 决策时用 `condensed_history` 代替完整历史。[S15]
- `LLMSummarizingCondenser` 继承自 `RollingCondenser`，压缩时保证系统提示事件始终位于视图开头。[S14]
- 在 `Agent.step` 中，`state.view` 和 condenser 一起用于准备 LLM 消息。condenser 在 token 阈值判定前先解析模型运行时元数据，所以压缩是单步循环的内置环节。[S18]
- ACP agent 的 `supports_condenser` 属性与普通 agent 的处理有区别。本报告未读完整相关代码，不展开。[S23]

**差异比较**

| 对比点 | Claude Code | Aider | OpenHands |
|---|---|---|---|
| 上下文的"锚" | CLAUDE.md 记忆文件 [S5] | repo map [S9] | 事件列表与系统提示事件 [S14][S15] |
| 压缩方式 | `/compact` 后重注入记忆 [S5]；子 agent 隔离 [S4] | 模型摘要聊天历史，超阈值触发 [S19] | 可插拔 Condenser，嵌入 step 循环 [S15][S18] |
| 文件选择 | 本次未找到公开资料 | repo map 加 LLM 请求、用户确认加入 [S9] | 本次未专门读取 |

### 设计取舍与原因

下面的取舍解释以"推断"为主，不是源码或文档直接陈述的结论。

1. **交互式 CLI 与平台化自主 agent**。
   - Aider 的关键环节依赖用户确认：architect 结果确认、shell 命令确认、git 提交后可 `/undo`。[S6][S22]
   - OpenHands 把工具、事件、condenser、运行时做成 SDK 和服务端组件，并支持容器化工作区。[S12][S14]
   - [推断] 前者强调人在回路中的可控与简洁，代价是自主性有限。后者强调可嵌入、可部署，代价是系统更复杂。
2. **对 git 工作流的深度集成**。
   - Aider 对编辑自动提交，并用 git 仓库生成 repo map。[S22][S9]
   - [推断] 好处是每次修改都能回退、可审计。代价是 Aider 的能力范围与 git 仓库绑定，对非 git 场景和非代码任务不够通用。
3. **对模型的依赖程度**。
   - Aider 的 Architect/Editor 分工直接针对"推理强的模型不擅长输出编辑格式"这一模型弱点。[S10]
   - 它按模型选择编辑格式。[S13] [推断] 这是一种用工程流程补偿模型能力的做法，利是可跨多种模型，弊是流程固定、灵活性较低。
   - Claude Code 官方说明其可规划、跨文件编码并验证。[S1] 其内部是否依赖特定模型能力，未找到公开资料。
4. **规划放在流程里还是放在数据结构里**。
   - OpenHands 提供显式任务工具，并兼容其他 agent 的 todo 状态名。[S21] [推断] 这有利于互操作和可观测。
   - Claude Code 把规划体现在权限模式和人工审阅点上。[S20][S16] [推断] 这降低了框架复杂度，但规划状态不一定能被外部程序读取。
5. **安全边界放在哪里**。
   - Claude Code 区分"规则"与"强制隔离"，并明确指出规则不等于对 shell 的强制隔离。[S17]
   - OpenHands 的隔离主要来自运行时环境（容器、K8s）。[S12]
   - Aider 的边界主要是用户确认。[S22]
   - [推断] 越靠近"自主运行"，越需要环境级隔离，而不是逐步人工确认。

## 结论

1. **任务规划**：
   - Claude Code 的规划靠权限模式、规划工作流和子 agent。[S20][S16][S4]
   - Aider 靠固定的 Architect→Editor 两阶段，可对应两个不同的模型。[S10][S6]
   - OpenHands 靠 agent 单步循环和显式的任务跟踪工具。[S18][S21]
2. **工具使用**：
   - Claude Code 强调分层权限、沙箱、hook 和 MCP。[S17][S1]
   - Aider 强调文本编辑格式、git 自动提交和 shell 命令确认。[S13][S22]
   - OpenHands 强调结构化工具定义和本机或容器化工作区。[S24][S25][S12]
3. **上下文管理**：
   - Claude Code 用 CLAUDE.md 加子 agent 隔离。[S5][S4]
   - Aider 用 repo map 加聊天摘要。[S9][S19]
   - OpenHands 用事件列表加 Condenser。[S15][S18]
4. **适用场景**（基于上述架构特征的推断）：
   - Claude Code：需要在本机交互式地跨文件修改，并希望精细控制权限的开发者。
   - Aider：以 git 仓库为中心、希望每步可回退、想按模型分工的结对编程。
   - OpenHands：需要把 agent 嵌入自有系统、在隔离环境中运行、对事件和上下文压缩做定制的平台化场景。

## 局限性

- **Claude Code 闭源**：
  - 本报告只依据官方文档，没有读取其源码。
  - 内部的规划算法、自动压缩策略、文件检索机制未找到公开资料。
  - 凡涉及这些内部机制的判断，都标注为推断，不确定性较高。
  - `TodoWrite` 只是 S4 工具列表中的名称，行为未核实。[S4]
- **来源不均衡**：
  - Aider 与 OpenHands 的结论建立在特定 commit 的源码上，而 Claude Code 只有文档页面，三者证据强度不对等。
  - Aider 的 MCP、沙箱，以及 OpenHands 的文件选择策略，本次没有专门检索到资料，不能据此断言其不存在。
  - Aider 的 `history.py` 和 OpenHands 的 `agent.py`、condenser 源码只读取了部分行，没有完整阅读。
- **版本与时效**：
  - 这三个项目迭代很快。Claude Code 文档页面自带版本说明，说明行为随版本变化。[S5][S11]
  - 部分文档来自缓存，原始抓取时间不明。
  - OpenHands 同时存在主仓库和新的 `software-agent-sdk`，本报告的源码结论主要来自后者，两者可能不完全等价。[S7][S12]
  - Aider 的 architect 文档文章日期为 2024-09-26，可能落后于当前实现。[S10]
- **方法限制**：
  - 没有做实测或基准评测，没有比较任务成功率、成本或延迟。
  - 文中的优劣和适用场景判断来自架构分析，没有实验验证。
  - 没有使用技术博客或第三方评测作为交叉印证。

## 参考文献

- [S20] Choose a permission mode - Claude Code Docs — https://code.claude.com/docs/en/permission-modes（获取于 2026-12-06）
- [S16] Common workflows - Claude Code Docs — https://code.claude.com/docs/en/common-workflows（获取于 2026-12-06）
- [S4] Create custom subagents - Claude Code Docs — https://docs.anthropic.com/en/docs/claude-code/sub-agents（获取于 2026-12-06）
- [S10] Separating code reasoning and editing | aiderLinkMenuExpand(external link)DocumentSearchCopyCopied — https://aider.chat/2024/09/26/architect.html（获取于 2026-12-06）
- [S6] Aider-AI/aider@5dc9490bb35f:aider/coders/architect_coder.py#L1-48 — https://github.com/Aider-AI/aider/blob/5dc9490bb35f/aider/coders/architect_coder.py#L1-L48（获取于 2026-12-06）
- [S18] OpenHands/software-agent-sdk@02dd2e74373e:openhands-sdk/openhands/sdk/agent/agent.py#L846-990 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-sdk/openhands/sdk/agent/agent.py#L846-L990（获取于 2026-12-06）
- [S21] OpenHands/software-agent-sdk@02dd2e74373e:openhands-tools/openhands/tools/task_tracker/definition.py#L1-60 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-tools/openhands/tools/task_tracker/definition.py#L1-L60（获取于 2026-12-06）
- [S17] Configure permissions - Claude Code Docs — https://code.claude.com/docs/en/permissions（获取于 2026-12-06）
- [S11] Settings files and precedence - Claude Code Docs — https://docs.anthropic.com/en/docs/claude-code/settings（获取于 2026-12-06）
- [S1] Overview - Claude Code Docs — https://docs.anthropic.com/en/docs/claude-code/overview（获取于 2026-12-06）
- [S13] Edit formats | aiderLinkMenuExpand(external link)DocumentSearchCopyCopied — https://aider.chat/docs/more/edit-formats.html（获取于 2026-12-06）
- [S22] Aider-AI/aider@5dc9490bb35f:aider/coders/base_coder.py#L2375-2470 — https://github.com/Aider-AI/aider/blob/5dc9490bb35f/aider/coders/base_coder.py#L2375-L2470（获取于 2026-12-06）
- [S24] OpenHands/software-agent-sdk@02dd2e74373e:openhands-tools/openhands/tools/terminal/definition.py#L262-300 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-tools/openhands/tools/terminal/definition.py#L262-L300（获取于 2026-12-06）
- [S25] OpenHands/software-agent-sdk@02dd2e74373e:openhands-tools/openhands/tools/file_editor/definition.py#L190-215 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-tools/openhands/tools/file_editor/definition.py#L190-L215（获取于 2026-12-06）
- [S12] OpenHands/software-agent-sdk README — https://github.com/OpenHands/software-agent-sdk#readme@02dd2e74373e（获取于 2026-12-06）
- [S5] How Claude remembers your project - Claude Code Docs — https://docs.anthropic.com/en/docs/claude-code/memory（获取于 2026-12-06）
- [S9] Repository map | aiderLinkMenuExpand(external link)DocumentSearchCopyCopied — https://aider.chat/docs/repomap.html（获取于 2026-12-06）
- [S19] Aider-AI/aider@5dc9490bb35f:aider/history.py#L1-60 — https://github.com/Aider-AI/aider/blob/5dc9490bb35f/aider/history.py#L1-L60（获取于 2026-12-06）
- [S15] OpenHands/software-agent-sdk@02dd2e74373e:openhands-sdk/openhands/sdk/context/condenser/base.py#L1-135 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-sdk/openhands/sdk/context/condenser/base.py#L1-L135（获取于 2026-12-06）
- [S14] OpenHands/software-agent-sdk@02dd2e74373e:openhands-sdk/openhands/sdk/context/condenser/llm_summarizing_condenser.py#L1-140 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-sdk/openhands/sdk/context/condenser/llm_summarizing_condenser.py#L1-L140（获取于 2026-12-06）
- [S2] Aider-AI/aider README — https://github.com/Aider-AI/aider#readme@5dc9490bb35f（获取于 2026-12-06）
- [S3] All-Hands-AI/OpenHands README — https://github.com/All-Hands-AI/OpenHands#readme@1e2037a643dd（获取于 2026-12-06）
- [S7] All-Hands-AI/OpenHands@1e2037a643dd:AGENTS.md#L1-136 — https://github.com/All-Hands-AI/OpenHands/blob/1e2037a643dd/AGENTS.md#L1-L136（获取于 2026-12-06）
- [S23] OpenHands/software-agent-sdk@02dd2e74373e:openhands-sdk/openhands/sdk/agent/acp_agent.py#L2330-2340 — https://github.com/OpenHands/software-agent-sdk/blob/02dd2e74373e/openhands-sdk/openhands/sdk/agent/acp_agent.py#L2330-L2340（获取于 2026-12-06）
