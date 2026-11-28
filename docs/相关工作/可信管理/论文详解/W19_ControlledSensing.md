# [W19] Quickest Change Detection with Controlled Sensing

> 核验/解读日期：2026-10-20。对应综述编号 `W19`，BibTeX key：`veeravalli2024controlledsensing`。

## 1. 文献信息与阅读边界

- 作者/机构：Veeravalli, Venugopal V. and Fellouris, Georgios and Moustakides, George V.。
- 载体与年份：IEEE Journal on Selected Areas in Information Theory；2024。
- 类型：theory / proof。
- 阅读深度：2026-11-05 本轮读取官方 arXiv v1 HTML 的问题设定，并选读官方 PDF pp.4–11、17–20 的 §II、WCC 定义、推论1、仿真与限制；未逐行核 pp.12–16 证明或 pp.20–24 附录，不计为完整证明审查/全文已读，未运行仿真。
- 原始来源：[公开论文](https://arxiv.org/abs/2310.17223)；[本轮选读 v1](https://arxiv.org/pdf/2310.17223v1)。
- 书目状态：已核对题名、作者及上述原始入口；不声称已经运行论文代码。

## 2. 问题、对象与前提

Quickest Change Detection with Controlled Sensing 联合处理何时宣布变化与下一步选择哪种观测。它是“主动补测”最直接的方法基础之一：观测不是被动、同质且无成本地到达，选择会影响检测速度和误报。

## 3. 方法与工作流程

论文研究受控感知的 quickest change detection，提出窗口化 Chernoff–CuSum（WCC）：用近期窗口的最大似然估计确定变化后参数，多数步骤选择该估计下最大 KL divergence 的动作，另保留稀疏随机探索。§II 假设有限动作与有限变化后参数集合，给定动作的观测对历史条件独立，变化前后及不同后参数可由至少一个动作辨识，并有 log-likelihood ratio 二阶矩条件。目标是在 mean time to false alarm 约束下优化 Lorden 最坏条件期望时延；推论1 的一阶渐近最优还要求窗口/探索随阈值按指定速率增长，不是有限样本、任意漂移的无条件最优。

## 4. 实验证据、结果与局限

§V 为十个独立高斯分量、每步只观测一个分量的仿真，变化点设为1，对比 WCC（窗口10/20）与 greedy/oracle，按16,000次运行报告时延；不是无线硬件或 LLM 实验。§VI 明确现有设定隐含所有动作成本相同，非均匀工具成本是后续扩展，不能把本定理称为异构测量预算最优。理论结论具有严格条件，不自动覆盖状态不断漂移、UE 可拒绝、标签长期延迟、观测相关以及测量时模型又被更新的情况。2023 是公开稿首发，正式载体为 IEEE Journal on Selected Areas in Information Theory 2024；二者不应混写。

## 5. 对 WirelessTrust 的具体影响

WirelessTrust 若主张自主选择证据，不能只比固定周期采样。至少需要受控观测/序贯检测的适配基线，或者清楚说明哪些假设使直接使用不可行。Agent 的可能价值在异构工具、语义依赖和组合任务，而非重新发明已有观测选择问题。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 列出无线任务与理论模型的观测依赖、动作和变化参数映射。
- 在同一误报约束下比较检测时延与观测成本。
- 单列不满足独立性或参数假设的实验，不借原定理声称形式保证。

## 7. 引用与导航

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `veeravalli2024controlledsensing`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
