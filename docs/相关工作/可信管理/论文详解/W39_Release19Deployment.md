# [W39] AI/ML for Mobile Networks: Release 19 Status and Future Challenges

> 核验/解读日期：2026-11-05（本轮实际范围见第 1 节）。对应综述编号 `W39`，BibTeX key：`gao2026release19`。

## 1. 文献信息与阅读边界

- 作者/机构：Gao, Yuan and Wu, Xinyi and Jiang, Jun and Hu, Bintao and Du, Jianbo and Ye, Qiang (John) and Zhang, Shunqing and Yu, F. Richard and Xu, Shugong。
- 载体与年份：IEEE Network；2026。
- 类型：survey + empirical case study。
- 本轮实际阅读（2026-11-05）：优先本地 [F9 v2 PDF](../../论文pdf/可信管理/02_无线AI生命周期与验证/F9_2026_Gao_AI_ML_Mobile_Networks_Rel19_Challenges_2603.14317.pdf)（8 页）pypdf 提取后阅读 p.1–7 正文、p.5–6 训练预算/Table III；p.8 作者简介未作研究证据。未独立复现、未逐条回查标准，IEEE Network DOI/最终卷期本轮未再联网确认。
- 原始来源：[正式 DOI](https://doi.org/10.1109/MNET.2026.3730405)；[公开论文](https://arxiv.org/abs/2603.14317)。
- 书目状态：Journal DOI verified; final volume, issue, and pagination not independently verified

## 2. 问题、对象与前提

当前版本题名为 AI/ML for Mobile Networks: Release 19 Status and Future Challenges。其重点不仅是标准进度综述，还包括数据构造、跨场景/跨模拟器泛化及联合性能—成本评价。版本更新后题名和作者需按当前原文核对，不能沿用检索摘要的错误作者表。

## 3. 方法与工作流程

IV 的非 LLM CSI 案例：DeepMIMO O1/I3 射线追踪与 QuaDRiGa InF/Highway 随机信道上比较 CsiNet、MNet、DCRNet、TransNet、StarCANet。所谓微调是从源域最佳 checkpoint 初始化，**完整目标域训练集、编码器和解码器全部参数可训练，仍训练 1,000 epochs、batch 512，与初训同优化设置**（本地 PDF p.5），并非少样本/参数高效在线适配。O1/I3 为 62,910/65,493 个有效样本且 4:1 训练/验证；InF/Highway 各 50,000 训练与 5,000 测试。应将这些标签与算力算入预算；这里是 CSI 内跨场景/模拟器迁移，不是 CSI→波束/定位统一策略迁移或无线模型运行管理。

## 4. 实验证据、结果与局限

Table III（PDF p.6）报告压缩比 1/4 的 NMSE 与 RTX 3090 上 FLOPs、模型大小、时延/峰值内存；跨模拟器零样本常退化，完整目标域微调多数改善，但并非每个源目标对都改善，也没有表明少标签时依然成立。它是模拟数据离线训练/推理比较，不是 OTA、在线触发/回退或实测吞吐。p.7 明说能耗和系统吞吐仍需扩展；不能由 NMSE 推吞吐。p.4 对 DeepSense“无 indoor”及射线追踪“不能时变”的概括不宜泛化为资料事实（W30 本文已有 indoor 场景；生成器能力与所用静态资产应区分）。期刊 DOI 沿用既有记录 10.1109/MNET.2026.3730405，最终卷期页码未新核。

## 5. 对 WirelessTrust 的具体影响

WirelessTrust 的证据应记录生成器/场景、训练与校准来源；不能因模型在一个模拟器通过就放行另一环境。跨模拟器、跨场景与跨用例必须分别定义。该文还促使比较不只是准确率，而是数据采集、微调计算、推理延迟和性能的联合代价。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 固定 CSI 预处理、反馈预算与评价指标后复查跨模拟器矩阵。
- 把目标域标注及微调成本计入，不与零标签方法不公平比较。
- 核对最终出版信息并合并预印本，避免同一论文计作两篇。

## 7. 引用与导航

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `gao2026release19`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
