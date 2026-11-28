# [W03] Performance Monitoring-Enabled Reliable AI-Based CSI Feedback

> 核验/解读日期：2026-10-20。对应综述编号 `W03`，BibTeX key：`guo2025csimonitoring`。

## 1. 文献信息与阅读边界

- 作者/机构：Guo, Jiajia and Ma, Shaodan and Wen, Chao-Kai and Jin, Shi。
- 载体与年份：IEEE Transactions on Wireless Communications，24(1):197–212，2025；2024-11-11 在线发表。
- 类型：pure method。
- 阅读深度：2026-11-05 本轮完整读取[本地 R5 正式版](../../论文pdf/可信管理/03_诊断校准与参考工具/R5_2025_Guo_Performance_Monitoring_Enabled_Reliable_AI_CSI_Feedback.pdf) PDF pp.1–16 的提取文本（印刷 pp.197–212），核方法、数据、指标和复杂度文字；未运行代码、未逐点读取图形曲线。
- 原始来源：[正式 DOI](https://doi.org/10.1109/TWC.2024.3490600)；[原始材料/作者入口](https://researchportal.hkust.edu.hk/en/publications/performance-monitoring-enabled-reliable-ai-based-csi-feedback/)。
- 书目状态：本地 PDF p.1 与作者机构记录均确认正式 DOI 为 `10.1109/TWC.2024.3490600`。PDF p.1 注明 FCN 2023 早期版本 DOI `10.1109/FCN60432.2023.10543881`，两者不能混写或作为独立方法证据重复计数；不声称运行论文代码。

## 2. 问题、对象与前提

CSI 反馈质量在传输前不易获知：BS 才能用完整 decoder 重建，而 UE 要决定本次压缩反馈是否可靠。仅靠 BS 长窗口 KPI 检测过于间接，也可能来不及拦截低质量样本。该工作直接研究低开销、样本级性能监测，而非仅优化平均重构精度。

## 3. 方法与工作流程

已核验的机制是在 UE 放置经知识蒸馏训练的轻量 proxy decoder，近似 BS 端重建行为，让 UE 在发送 codeword 之前估计质量。proxy 是对当前实际 decoder 的近似，因此其训练对象、版本一致性和近似误差都影响监测是否可信；不能把它等同于真实重构标签。

## 4. 实验证据、结果与局限

PDF pp.12–14（印刷 pp.208–210）给出的是 3GPP TR 38.901 信道数据上的仿真，不是 OTA 或 LLM 实验。Dataset A 为 UMi、600,000 样本，按 80%/10%/10% 划分；分布失配分析使用 UMa NLOS 的 Dataset B 中 60,000 样本。所反馈的是子带主特征向量组成的隐式 CSI，不是整个物理信道矩阵。

“接近 95%”具体对应 112 feedback bits、$t_{\mathrm{SGCS}}=0.7$ 时对低质量重构的检测；$t_{\mathrm{SGCS}}=0.5$ 时文字报告超过 85%，不能当作不依赖阈值的部署安全率。原文 p.11 将高质量标为 True，但式(17)写 $R=TN/(TN+FN)$ 并用于低质量检测，不能不说明正负类就照搬为常规正类 recall。原 decoder 用六个 Transformer blocks、proxy 用一个，p.14 给出约 14% 的复杂度估计；这不是 UE 实测能耗或端到端时延。策略切换只给基础框架，具体阈值选择和进一步策略设计仍列为后续问题（p.14）。

## 5. 对 WirelessTrust 的具体影响

“UE 本地先验证”“只发紧凑质量证据”已有直接先例。WirelessTrust 可以把 proxy 结果作为一种证据动作，研究何时调用、何时过期及何时需要更昂贵的 BS 复核。若 decoder 更新而 proxy 未更新，证据可能失效；这一管理问题是项目分析，不是声称原论文已经给出的结论。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 进一步核对阈值下的混淆矩阵与原文正负类约定，补测 proxy 的参数/FLOPs、UE 能耗及端到端时延；本轮全文文本阅读不等于完成这些复现。
- 用完全相同 decoder 版本比较 proxy、完整 shadow 重构及固定规则。
- 注入 proxy 与 decoder 版本不一致，检查监测证据能否被撤销。

## 7. 引用与导航

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `guo2025csimonitoring`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
