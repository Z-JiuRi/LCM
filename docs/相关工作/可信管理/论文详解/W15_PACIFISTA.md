# [W15] PACIFISTA: Conflict Evaluation and Management in Open RAN

> 核验/解读日期：2026-10-20。对应综述编号 `W15`，BibTeX key：`brachdelprever2025pacifista`。

## 1. 文献信息与阅读边界

- 作者/机构：Brach del Prever, Pietro and D'Oro, Salvatore and Bonati, Leonardo and Polese, Michele and Tsampazi, Maria and Lehmann, Heiko and Melodia, Tommaso。
- 载体与年份：IEEE Transactions on Mobile Computing；2025。
- 类型：system / conflict management。
- 阅读深度：2026-11-05 本轮取得官方 arXiv v1 PDF，选读 pp.4–11（§4–10）的 profiling、图/统计冲突检测、阈值缓解与 Colosseum 实验；不是全部12页逐页审读，未重推全部公式、未逐点读曲线、未运行代码。最终期刊版与 v1 的差异本轮未逐项比对。
- 原始来源：[正式 DOI](https://doi.org/10.1109/TMC.2025.3570632)；[公开论文](https://arxiv.org/abs/2405.04395)；[本轮选读 v1](https://arxiv.org/pdf/2405.04395v1)。
- 书目状态：已核对题名、作者及上述原始入口；不声称已经运行论文代码。

## 2. 问题、对象与前提

PACIFISTA 研究 Open RAN 多应用间的冲突评估和管理，不依赖通用 LLM。多个 xApp/rApp 对同一网络状态产生相互作用时，只做单应用性能评估不足以发现组合退化。

## 3. 方法与工作流程

核心路线是按 operational conditions 在 sandbox profiling，提取参数/KPM 的经验累积分布（ECDF）；层次图识别 direct/indirect/implicit 冲突，数值量用 Kolmogorov–Smirnov 与 Integral Area 距离、分类量用 $1-p$（Pearson chi-square）刻画，再按 operator priority 和 tolerance threshold 选择可共存应用（公开 v1 §4–8）。这是非 LLM 的统计/规则管理器；被管理 xApp 包含 stochastic 与 DRL 两类，不能把其 DRL agent 称为 LLM。其作用对象是应用行为及共享网络控制，不应误写为专门解决 encoder/decoder 兼容性。

## 4. 实验证据、结果与局限

公开稿有 2024 首稿、2025 修订和 IEEE Transactions on Mobile Computing 2025 的出版记录。公开 v1 §9 的原型是 OpenRAN Gym/SCOPE/ColO-RAN 上的 Colosseum RF 硬件仿真（emulation），一个 softwarized BS、6 UEs、10 MHz/50 PRBs、三 slices，重放 Rome 场景；不是生产公网 OTA。正文给出应用冲突下吞吐与 buffer 变化及 tolerance 部署示例，不能将它们合并为一个普遍冲突降低率。当前未重审全部图表，不引用单一改善百分比；测试平台存在也不意味着本地已成功运行。冲突推断的覆盖范围取决于沙箱中实际探索的状态和负载。

## 5. 对 WirelessTrust 的具体影响

这是 WirelessTrust 不可省略的非 LLM 系统基线。模型生命周期的多 UE 资源竞争可采用 profiling 和确定性仲裁，不必全部交给 Agent。真正要比较的是在相同资源仲裁器上，证据选择和候选规划是否更有效，而不是有冲突管理与无冲突管理的差别。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 明确 sandbox 是否包含目标无线功能的算力、测量与激活开销。
- 在共享仲裁器下比较规则、统计策略和 LLM。
- 留出未见应用组合及负载，避免只复测已经 profiling 的配置。

## 7. 引用与导航

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `brachdelprever2025pacifista`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
