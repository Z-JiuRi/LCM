# [W11] Agentic Open RAN: A Deterministic and Auditable Framework for Intent-Driven Radio Control

> 核验/解读日期：2026-10-20。对应综述编号 `W11`，BibTeX key：`li2026agenticopenran`。

## 1. 文献信息与阅读边界

- 作者/机构：Li, Hengxu and Xu, Dongkuan and Chen, Mingzhe and Liu, Yuchen。
- 载体与年份：ICC 2026 - IEEE International Conference on Communications；2026。
- 类型：system / framework。
- 阅读深度：2026-11-05 本轮完整读取官方 arXiv v1 PDF pp.1–6 的提取文本，核算法1–4、实际 Gemini 调用、ns3-oran 设置与结果；未运行代码、未像素级核读各图。正式 DOI 出版记录沿用历史核验，不以预印本替代最终版。
- 原始来源：[正式 DOI](https://doi.org/10.1109/ICC59461.2026.11586905)；[公开论文](https://arxiv.org/abs/2604.13384)；[本轮读取 v1](https://arxiv.org/pdf/2604.13384v1)。
- 书目状态：已核对题名、作者及上述原始入口；不声称已经运行论文代码。

## 2. 问题、对象与前提

该工作针对自然语言意图驱动 RAN 控制中的可审计性与执行不确定性，提出 Agentic Open RAN / A1gent。它直接挑战“LLM 负责慢规划、确定性逻辑负责执行就是新贡献”的说法。

## 3. 方法与工作流程

Non-RT 侧将意图转成类型化 A1 表达，固定优先级 merger（Energy→QoE→Load）、clamp、cooldown、dwell 与预算约束保护执行。但不能把 Near-RT 简写成“完全不使用 LLM”：PDF pp.4–5 算法2–4 明确带 non-blocking LLM prompts，影响邻居选择、负载排序或 sleep/wake 提议，超时/无效时回退规则；p.5 指实际使用 Gemini 2.5 Flash 做 intent translation 与 xApp decision proposals。这里确定性的是固定 cadence 和守卫/回退边界，不意味着所有提议与结果确定。需要区分类型正确、规则可审计以及所有并发/故障下有形式证明，这三者并不等价。

## 4. 实验证据、结果与局限

公开稿 §IV 是扩展 ns3-oran 的 LTE/LENA 仿真：3-site×3-sector（9 cells）、20 UEs、PF scheduler，比较 A2/A4 原生 handover 基线，RLF-based reselection 被禁用；并非 OTA 或硬件在环，p.6 把硬件在环列为未来工作。控制 tick 为 1 Hz，APT 概念周期 30–60 s，不能由引言“milliseconds”泛称推出 LLM 毫秒闭环。已有 ICC 2026 正式出版信息，但本轮方法证据来自公开稿，不据此宣布其对 UE 崩溃、消息重排或配对 CSI 更新具有完整保障；仿真 envelope 内未违规不是这些性质的形式证明。

## 5. 对 WirelessTrust 的具体影响

确定性执行器、权限与动作合并应作为 WirelessTrust 的共享基础设施。新问题可在于前置证据如何生成及失效、多个 UE 的资源如何预留，以及激活结果是否真的进入数据路径。对单侧波束模型，固定优先级规则还须与测量/码本配置变更顺序结合。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 记录意图到 A1 的字段与约束，禁止直接把自由文本转命令。
- 用同一动作合并器测试固定规则和 LLM 策略。
- 测试并发模型更新、资源撤销和配置 epoch 变更，区分已有能力与新增扩展。

## 7. 引用与导航

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `li2026agenticopenran`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
