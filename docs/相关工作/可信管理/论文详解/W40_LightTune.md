# [W40] LightTune: Lightweight Forward-Only Online Fine-Tuning with Applications to Link Adaptation

> 核验/解读日期：2026-11-05（本轮实际范围见第 1 节）。对应综述编号 `W40`，BibTeX key：`ali2026lighttune`。

## 1. 文献信息与阅读边界

- 作者/机构：Ali, Ramy E. and Penna, Federico。
- 载体与年份：公开稿 / arXiv；2026。
- 类型：pure method / online adaptation。
- 本轮实际阅读（2026-11-05）：官方 [arXiv v2 HTML](https://arxiv.org/html/2604.12406v2) §1–3 方法、§4 假设/定理陈述、§6 实验与 Table 3–6；另取官方 v1 PDF 核摘要及实验对应数值。未逐式核证明/附录、未运行代码；**本轮未取 ICC 短会议稿**，不称已对照早期会议全文。
- 原始来源：[公开论文](https://arxiv.org/abs/2604.12406)；[原始材料/作者入口](https://arxiv.org/html/2604.12406v2)。
- 书目状态：Extended manuscript v2 dated 2026-05-21; earlier paper titled LightTune: Lightweight Online Fine-Tuning for 6G; placeholder journal DOI in PDF is not a verified DOI

## 2. 问题、对象与前提

LightTune 针对 UE 上部署模型的训练—测试失配，同时受内存和计算约束。应用是用 BLER 预测辅助链路自适应，不是神经网络直接解调 I/Q。需要预测指标的延迟监督真值，因此不能默认适用于没有任何可得标签的定位或波束任务。

## 3. 方法与工作流程

这是非 LLM 的阈值数值策略与实际权重更新：forward-forward 的层局部损失/闭式局部梯度避免跨层标准反向传播，误差达到阈值时逐样本构造正负样本更新，不先存 replay buffer。它需要延迟真实监督；网络对候选标签作前向 goodness 比较，不是自然语言推理。§4 收敛定理针对 SGD，要求 ReLU MLP、输入与参数有界、离线/在线分别来自固定分布的独立同分布样本，并假设大误差时预期梯度平方有正下界；不能直接套给所有 Adam 变体、连续漂移或错误/污染反馈。“backpropagation-free”不等于无梯度、无优化器状态或零成本。

## 4. 实验证据、结果与局限

版本须拆开：本轮所取 [v1 PDF](https://arxiv.org/pdf/2604.12406v1) 摘要写 48.8%/15.5%，其正文将 48.8% 对应 TDL-B100、43.5% 对应 TDL-A30；**arXiv v1 已是扩展稿，不等于 ICC 短会议稿**。[v2 正文](https://arxiv.org/html/2604.12406v2) 摘要/§6.2 写 43.5%（TDL-A30）、36%（TDL-B50），而 [v2 摘要页面](https://arxiv.org/abs/2604.12406v2) 仍写 48.8%，应保留这一版本/元数据差异，不拼出统一最佳值。v2 15.5% 吞吐增益来自 RI-CQI-Tune 在 Table 6 的 TDL-B200、50 Hz、中等天线相关、80 ms CSI-RS、高 SNR 配置，相对表式 OLLA，不是所有信道平均收益。既有 9.5% 会议稿记录本轮未取原稿核对，暂不作已核结论。实验全为 TDL 链路仿真、非 OTA；正文 TMLCN.2026.XXXXXXX 是占位符，不是真 DOI。

## 5. 对 WirelessTrust 的具体影响

它是 WirelessTrust 链路自适应方向的强基线：轻量阈值微调本身可能已足够。可研究何时补证据、暂停或验收更新、如何防止适配损坏及何时回退，但应共享同样延迟标签与更新预算。LLM 若只是改变阈值而没有稳定增益，可能无需 Agent；规划延迟不得侵入本地链路决策。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 区分 ICC 短稿、arXiv v1/v2 扩展正文及摘要页的数值；补核短稿前不引用 9.5%，不合并最佳成绩。
- 复现阈值、逐样本更新、延迟标签与 Adam 状态开销。
- 同时比较预测误差、实际吞吐、更新次数及温度/能耗预算；测试错误适配后的恢复。

## 7. 引用与导航

### 公开代码

本次未找到确认对应 LightTune 的作者仓库。论文使用的通用 [PyTorch Forward-Forward 实现](https://github.com/mpezeshki/pytorch_forward_forward) 属于方法依赖，不是 LightTune 本身的在线适配、BLER 预测或链路自适应代码，故未加入克隆清单。

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `ali2026lighttune`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
