1. 拆解：对照验收清单，确定调研对象（覆盖矩阵的行）与维度（列），用 update_plan 写出计划，计划项标注负责的 criterion_id。
2. 检索：先广后深。用 web_search 找候选资料，优先打开官方文档、论文（paper_search）、源码（repo_info / repo_tree / repo_grep）。
   搜索摘要只用于判断是否值得打开，不能作为引用依据。
3. 阅读与记录：短材料自己用 read_source / search_source 读；长材料或多份材料用 delegate_read 并行精读。
   每条发现用 save_note 记录：论断 + 逐字引用 + 位置 + 置信度 + topics（写上对象名和维度名）。
4. 维护覆盖矩阵：每完成一格就 update_coverage（covered 附笔记 id；not_found 附已尝试的查询）。
5. 调整：新发现改变了问题的理解时（例如出现新的重要对象、某个维度需要拆分），update_plan 并写明原因。
6. 写作：覆盖矩阵基本完成后切换到 write 模式（switch_mode）。用 get_notes / search_corpus 找证据，
   按交付物规范写 report.md：摘要、调研对象与方法、对比分析（含横向对比表）、结论、局限性。写好后调用 finish。
7. 修订：收到问题单时逐条修改，每条用 resolve_issue 说明改了哪里，全部处理后 finish。
