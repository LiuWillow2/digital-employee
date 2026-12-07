# 实验结果（离线替身：mock 模型 + mock 网页；2026-12-06 21:51）

所有平台机制真实运行；只有模型与互联网是确定性替身。复现：`python experiments/run_experiments.py`

### E1 崩溃恢复（真实 kill -9）

| 崩溃点 | 注入 | 最终状态 | 重复的模型决策 | 重复的工具结果 | crash_detected | 总耗时 |
|---|---|---|---|---|---|---|
| llm.requested:4 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 1 | 3.7s |
| llm.responded:5 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 1 | 3.6s |
| tool.invoked:6 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 1 | 3.7s |
| tool.succeeded:7 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 1 | 3.6s |
| step.completed:9 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 1 | 3.7s |
| source.registered:2 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 1 | 3.6s |
| note.created:3 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 1 | 3.7s |
| subagent.spawned:1 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 0 | 0.9s |
| artifact.written:1 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 1 | 3.7s |
| issue.opened:1 | kill -9 | DELIVERED(degraded=False,open_issues=0) | 0 | 0 | 1 | 3.7s |

（耗时 34.1s）

### E2 模型故障注入

| 故障率 | 最终状态 | 成功模型调用 | 失败（已重试） | 降级 | 步数 |
|---|---|---|---|---|---|
| 0% | DELIVERED(degraded=False,open_issues=0) | 34 | 0 | 0 | 31 |
| 10% | DELIVERED(degraded=False,open_issues=0) | 34 | 5 | 0 | 31 |
| 30% | DELIVERED(degraded=False,open_issues=0) | 34 | 14 | 0 | 31 |

（耗时 1.2s）

### E6 契约测试岗位 ops_oncall

| 指标 | 结果 |
|---|---|
| 审批前状态 | WAITING(approval->work) |
| 重启执行中 kill -9 | 是 |
| 恢复后 outcome_unknown 事件 | 1 |
| 实际重启次数（应为 1） | 1 |
| 环境验收 C1 | pass |
| 最终状态 | CLOSED(acceptance_off) |
| 平台/运行时为该岗位新增代码 | 0 行（P3 架构测试 tests/test_ops_contract.py 强制） |

（耗时 3.7s）

### E7 并发与 fencing（SIGSTOP 冻结一个 worker）

| 任务 | 最终状态 | attempts | 重复决策 | 重复结果 |
|---|---|---|---|---|
| w2nane02 | DELIVERED(degraded=False,open_issues=0) | 2 | 0 | 0 |
| w70s608z | DELIVERED(degraded=False,open_issues=0) | 2 | 0 | 0 |
| wbytzqry | DELIVERED(degraded=False,open_issues=0) | 2 | 0 | 0 |
| 被 fencing 拒绝的僵尸写入 | 4 |  |  |  |

（耗时 10.3s）

### E12 反复崩溃（poison task）

| 指标 | 结果 |
|---|---|
| worker 启动次数 | 3 |
| CrashGuard 动作 | ['skip_call'] |
| 崩溃次数 | 2 |
| 最终状态 | DELIVERED(degraded=False,open_issues=0) |

（耗时 6.8s）

### E14 分叉重放

| 指标 | 结果 |
|---|---|
| 分叉点状态逐字段一致 | True |
| 比较字段 | plan, notes, sources, acceptance, issues, subagents, lc, steps_completed |
| 分叉任务最终状态 | DELIVERED(degraded=False,open_issues=0) |
| diff 首行 | 第一个分歧点：第 10 步 |

（耗时 0.6s）
