# [W09] WirelessOpsAgent: A Benchmark and Agent Design for Action Assurance in Wireless Networks

> 核验/解读日期：2026-10-20。对应综述编号 `W09`，BibTeX key：`lu2026wirelessopsagent`。

## 1. 文献信息与阅读边界

- 作者/机构：Lu, Zijian and Zuo, Yiping and Xu, Hao and Chen, Weicong and He, Xin and Guo, Jiajia and Jin, Shi。
- 载体与年份：公开稿 / arXiv；2026。
- 类型：method + benchmark。
- 阅读深度：2026-11-05 本轮逐页读取[本地 F17 arXiv v1](../../论文pdf/可信管理/01_Agent管理与执行近邻/F17_2026_Lu_WirelessOpsAgent_2608.08277v1.pdf) PDF pp.1–10 全部提取文本，核方法、表 I–VI、消融与限制；未运行 artifact，图形未另行像素核读。F17 与 W09 是同一作品，不重复计数。
- 原始来源：[公开论文](https://arxiv.org/abs/2608.08277)。
- 书目状态：已核对题名、作者及上述原始入口；不声称已经运行论文代码。

## 2. 问题、对象与前提

WirelessOpsAgent 直接研究无线运维中的 action assurance：即使建议在语义上合理，如果执行状态、证据来源或前置条件不满足，也不能立即应用。它比纯问答 Agent 更接近 WirelessTrust 的安全执行边界。

## 3. 方法与工作流程

系统有 APPLY、HOLD、RETRY、ESCALATE 四种参考动作，另允许 ABSTAIN 作为输出 fallback（但从不作为 reference label）；通过契约检查、依赖区域内的有限证据修复和重新验证控制动作。实际评估调用 GPT-5.4-mini、Qwen3-8B、Claude Sonnet 4.6；参考动作与 ordered governor 则按显式规则判断，不能把确定性授权收益全归给 LLM 推理。对应 benchmark 名称是 WirelessOptBench，不能由论文名误推。关键机制是基于暴露的 execution state 作决策，而不是让模型用自然语言自称“有把握”。

## 4. 实验证据、结果与局限

PDF p.9 明确是受控 benchmark，不是 live network deployment；APPLY 是执行前授权决策，不是已完成物理网络动作。表 III 每个模型/方法使用相同冻结的 600 个 episodes（200 reference APPLY、100 HOLD、100 RETRY、200 ESCALATE）；Claude 的 unsafe 指标从 82.2% 降到 10.3%，分母是全部 episodes，不是全部 APPLY。论文还披露 frozen evaluator 在 conflict/provenance 子切片的误报，例如 40 个正确决策中 39 个被标 unsafe，因此相关物质性冲突结论受限。不能只摘最大改善。

## 5. 对 WirelessTrust 的具体影响

WirelessTrust 的 schema、前置条件、等待/重试和证据修复已有直接先例。潜在扩展是现实测量的有价性、配置变更后失效、并发资源和数据面激活；该论文假设可见元数据诚实，不能据此认为已解决执行器被攻陷或物理测量真实性。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 同时报告 unsafe/all、unsafe/APPLY 和 safe progress，防止 HOLD 稀释风险。
- 将评价器误报切片单列，并人工复核，不以标签绝对正确为前提。
- 保持决策与执行状态一致，额外注入并发、证据过期和资源撤销。

## 7. 引用与导航

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `lu2026wirelessopsagent`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
