# [W18] AgentSpec: Customizable Runtime Enforcement for Safe and Reliable LLM Agents

> 核验/解读日期：2026-10-20。对应综述编号 `W18`，BibTeX key：`wang2026agentspec`。

## 1. 文献信息与阅读边界

- 作者/机构：Wang, Haoyu and Poskitt, Christopher M. and Sun, Jun。
- 载体与年份：Proceedings of the 2026 IEEE/ACM 48th International Conference on Software Engineering；2026。
- 类型：system / runtime enforcement。
- 阅读深度：2026-11-05 本轮读取官方 arXiv v1 HTML 的问题/规则部分，并从官方 PDF 选读 pp.4–10（§3–5）的语义、LangChain 实现与评价；不是全部12页逐页审读。未运行代码、未核最终 ICSE 版逐项变化，出版页码沿用既有记录。
- 原始来源：[正式 DOI](https://doi.org/10.1145/3744916.3764546)；[公开论文](https://arxiv.org/abs/2503.18666)；[本轮选读 v1](https://arxiv.org/pdf/2503.18666v1)。
- 书目状态：已核对题名、作者及上述原始入口；不声称已经运行论文代码。

## 2. 问题、对象与前提

AgentSpec 研究如何对 LLM Agent 的工具行为施加可定制运行时约束。自然语言计划看似合理，不代表它满足应用权限或安全条件；运行时规则因此不能只寄托于 prompt 中的“请谨慎”。

## 3. 方法与工作流程

机制将触发、谓词和处置表达为结构化规则，在动作前、观察返回与任务结束等边界执行检查（§3–4）；处置包括 stop、user_inspection、invoke_action 和 llm_self_examine。谓词可手工实现或由 LLM 生成，因此规则运行时不等于所有语义条件都有独立形式证明。关键是将决策提议与允许执行分离，方便领域人员调整策略。规则执行与证据获取是两个问题：谓词需要真实、当前的状态，给旧状态做再严格检查也可能得出错误放行。

## 4. 实验证据、结果与局限

公开稿 2025 年发布，已有 ICSE 2026 页码 2938–2950。公开 v1 §5 分别评价 CodeAct/RedCode-Exec、具身任务/SafeAgentBench 与 Apollo/FixDrive 八类驾驶场景，并区分手工规则和 OpenAI o1 自动生成规则；不能把手工规则结果转述为 LLM 自动生成规则的普遍保证。代码场景的 user_inspection 含作者人工核查，安全任务完成也有代价（表4 safe 58.62%→54.26%）。§5.5 的毫秒开销主要是解析/谓词计算；人工批准与 LLM 自检延迟另取决于人/模型响应，不能称全部端到端执行仅毫秒。未独立审查这些数据集/模拟器的物理真实性，不把案例成功率当成无线模型发布的保障。通用运行时约束不等于实时无线配置正确、跨端提交原子或传感器测量真实。

## 5. 对 WirelessTrust 的具体影响

WirelessTrust 的 schema、权限、预算和动作白名单应视为基建与共享基线，而非主要创新。可研究的是证据何时过期、哪些检查必须重新测量、何时选择升级人工，以及模型配置变化如何撤销旧许可。LLM 不应有权关闭这些守卫来提高完成率。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 把每项硬约束写成可测试谓词，标明状态来源和失效条件。
- 与相同规则系统比较，隔离 Agent 选择证据的新增价值。
- 测试规则本身遗漏状态或错误信任旧工具结果的情况。

## 7. 引用与导航

### 公开代码

[AgentSpec 项目仓库](https://github.com/haoyuwang99/AgentSpec) 公开了规则运行时和示例。GitHub 未检测到 SPDX 许可证；代码公开可访问不自动授权再发布或商用。

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `wang2026agentspec`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
