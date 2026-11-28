# [W16] LLM-Based Net Analyzer rApp for Explainable and Safe Automation in O-RAN Non-RT RIC

> 核验/解读日期：2026-10-20。对应综述编号 `W16`，BibTeX key：`ngo2026netanalyzer`。

## 1. 文献信息与阅读边界

- 作者/机构：Ngo, Tuan V. and Ngo, Mao V. and Chen, Binbin and Quek, Tony Q. S. and Kumari, Tejaswita and Nekovee, Maziar。
- 载体与年份：公开稿 / arXiv；2026。
- 类型：system / rApp。
- 阅读深度：2026-11-05 本轮读取 [arXiv v1 官方 HTML](https://arxiv.org/html/2603.13775v1) 的 I–V 全部正文、图注和参考文献，核 GPT-4.1-mini、真实 testbed、工具流程与人工批准；未运行代码、未读取图5像素曲线。
- 原始来源：[公开论文](https://arxiv.org/abs/2603.13775)。
- 书目状态：已核对题名、作者及上述原始入口；不声称已经运行论文代码。

## 2. 问题、对象与前提

Net Analyzer rApp 研究 O-RAN Non-RT RIC 中可解释且受控的自动化，以真实网络的 ping-pong handover 问题展示日志分析和配置建议。其近邻性在于运维证据到动作的闭环，而非模型结构。

## 3. 方法与工作流程

系统实际使用 GPT-4.1-mini，经 EVENT/NEXT/HUMAN modes 串联日志检查、事件解释、工具调用与重配置建议；编排层有迭代上限（示例五轮），配置修改必须显式人工批准，LLM 无直接自由执行权。这说明解释与执行权限分离已有真实实现。人工参与是系统的一部分，不能把相同结果描述成全自动无人值守控制的证据。

## 4. 实验证据、结果与局限

§IV 是真实 O-RAN 5G testbed：两逻辑 OAI gNB 共享 Aerial High-PHY/GH200、Sera O-RUs、n78/50 MHz、robot-dog UE；通过主动误配 A3 参数制造 ping-pong，对比 baseline 与人审后更改配置的两次 trial，并以视频 FPS 展示后果。它不是纯仿真，也不是无人审批的自主修复。正文未提供大样本失败率或多故障泛化协议；图4简化对话的参数与 §IV-D/图6 更新示例的编码值不同，未映射字段编码前不能将其当成唯一可复制参数表。案例范围不能证明对所有 RAN 故障或模型发布安全。日志可解释性也不保证证据完整、没有延迟或没有隐藏状态。本次重点核验流程和控制边界，不迁移其性能数字到 UE 模型 LCM。

## 5. 对 WirelessTrust 的具体影响

WirelessTrust 可以借鉴工具化证据和审批边界，却必须明确模型版本/无线配置等额外状态。若要减少人工批准，应单独实验自动准入规则与残余风险，而不是直接删除人类步骤后沿用原论文的安全叙述。波束功能的紧急恢复仍应留在本地。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 记录人工审批触发条件、等待时间和升级比例。
- 区分日志根因解释正确与重配置实际生效两类指标。
- 注入旧日志、缺失状态和配置并发变化，评价补证据与拒绝策略。

## 7. 引用与导航

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `ngo2026netanalyzer`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
