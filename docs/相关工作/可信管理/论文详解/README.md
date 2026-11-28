# 相关工作逐篇详解

本目录保留 33 篇论文、2 份标准与 1 份会议材料。每篇分别记录所读版本、材料范围、作者结果和项目推论。W04 的定量结果仍待正文复核，STD3 的条款仍待取得所引版本核对。[全文库](../../论文pdf/可信管理/README.md) · [版本与检索记录](../联网检索与取舍.md)

## 建议阅读路径

1. **CSI 任务**：先读 W01–W06，明确生命周期、互操作、性能监测、候选更新和双端配对；再用 W22/W34 区分 CSI 反馈与接收机任务，W39 补部署背景。
2. **动作保障**：以 W09 为动作保障直接近邻，比较 W08 的工作流优化及其他 Agent、冲突管理、运行时约束和控制器测试工作，避免把工具接口或安全门本身写为首创。
3. **数值与统计**：W19/W36/W37/W40 分别约束取证、监测触发、统计校准与轻量更新；W36 不提供重训后恢复实证，W40 的版本和实验条件必须分开。
4. **标准**：先读 STD1 共性框架，再映射 STD3 管理语义；STD2 只作会议讨论背景，不作最终规范要求。
5. **模型切换**：W41 看切换与回退的稳定性取舍，W42 看提前适配后的服务恢复，W27 看端网操作顺序，再用 W47–W49 核对 CSI 场景、候选模型和转场指标。

## 无线模型切换与部署验证（11 篇）

2026-11-29 核对。W05 沿用已有笔记，W27 对应原跨用例对照中的 P27。代码入口与下载状态见[公开代码](../公开代码.md#无线模型切换论文的代码核对)。

| 论文 | 控制动作与实验 |
|---|---|
| [W46 · SlicePlanner，2026-11](W46_SlicePlanner.md) | O-RAN 空口测试床上复核生效并回退切片配置，可借鉴上线后检查。 |
| [W41 · STABLE-RAN，2026-09](W41_STABLE_RAN.md) | O-RAN 受控仿真中选择专家模型、切换、回退，评价振荡和 SLA 取舍。 |
| [W05 · Toward a Layer-2 Trigger，2026-09](W05_L2Trigger.md) | PPO 代理仿真测纠正动作延迟，另提出双端配对与确认机制。 |
| [W45 · OpenTwin，2026-08 修订](W45_OpenTwin.md) | 仿真与测试床中验证 xApp 动作准入，识别控制回执与实际状态不一致。 |
| [W47 · Learnware for CSI Feedback，IEEE TWC 2026](W47_LearnwareCSI.md) | 比较通用模型、场景模型切换、模型库检索和微调。 |
| [W48 · RL-Guided Autoencoder Switching，2026-08 修订](W48_RLAdaptiveCSISwitching.md) | CDL 时序仿真中切换不同压缩率的模型，测转场恢复。 |
| [W42 · RANPilot，ACM SIGCOMM 2026](W42_RANPilot.md) | 5G 测试床上在已知重配置前适配模型，测变更后的模型功能恢复。 |
| [W27 · Model Adaptation for Lifecycle Management，IEEE ICTC 2025](W27_BeamLifecycleAdaptation.md) | 波束预测仿真中由 UE 评估候选，网络指示激活，另设计临时恢复传统方案。 |
| [W43 · Tree-Structured AI Model，IEEE OJVT 2025](W43_TreeStructuredLCM.md) | 对照独立波束预测模型与共享主干的可切换分支，核算参数存储。 |
| [W49 · Zone-Specific CSI Feedback，IEEE WCL 2024](W49_ZoneSpecificCSI.md) | 在 DeepMIMO Boston 中按位置选模型，估算参数下载速率和模型更新频率。 |
| [W44 · Drift Handling Framework for Open RAN，Computer Networks 2024](W44_OpenRANDriftHandling.md) | 在 QoS、CQI、流量预测上评价检测、分析与适配，并考察流程延迟。 |

## CSI、接收机与部署（9 篇）

- [W01 · AI/ML Life-Cycle Management for Interoperable AI-Native RAN](W01_InteroperableLCM.md) — UMi 到 UMa 的 CSI 模型切换仿真。绝对 SGCS 与模型相对适用性可能向不同方向变化。
- [W02 · Demonstrating Interoperable Channel State Feedback Compression With Machine Learning](W02_InteroperableCSI.md) — 跨厂商 CSI 训练与 OTA 原型。吞吐比较同时改变了预编码粒度，收益归因需保留该条件。
- [W03 · Performance Monitoring-Enabled Reliable AI-Based CSI Feedback](W03_CSIPerformanceMonitoring.md) — 正式版 16 页提取文本。检出低质量样本的比例取决于反馈位数与 SGCS 阈值。
- [W04 · Scenario-Aware Framework for DL-Based CSI Feedback With Unified Training, Monitoring, and Updating](W04_ScenarioAwareCSI.md) — 后一次仅核到出版社书目。历史摘要中的方法细节与 4.65 dB 数值尚待正文核对。
- [W05 · Toward a Layer-2 Trigger for AI/ML Lifecycle Management in 6G](W05_L2Trigger.md) — PPO 替代控制环境中比较硬切换、混合过渡与延迟。实验步数没有无线时延标定。
- [W06 · Deep Learning for CSI Feedback: One-Sided Model and Joint Multi-Module Learning Perspectives](W06_OneSidedCSI.md) — 比较单侧增强与多模块协作；两组 FDD 仿真的反馈符号数与信道假设不同。
- [W22 · Deep Learning for Massive MIMO CSI Feedback](W22_CsiNet.md) — COST 2100 下的 CSI 压缩重建，报告 NMSE 和余弦相似性。可用作功能基线。
- [W34 · DeepRx: Fully Convolutional Deep Learning Receiver](W34_DeepRx.md) — 链路级 PUSCH 仿真中的神经接收机；可借鉴导频与监督的定义，任务指标为 BER。
- [W39 · AI/ML for Mobile Networks: Release 19 Status and Future Challenges](W39_Release19Deployment.md) — 跨模拟器零样本与目标域微调比较。重建误差与设备资源开销分别报告。

## 动作保障（10 篇）

- [W08 · WirelessAgent++: Automated Agentic Workflow Design and Benchmarking for Wireless Networks](W08_WirelessAgentPlusPlus.md) — WirelessBench 上用 MCTS 搜索可执行工作流。调优开销也应计入比较。
- [W09 · WirelessOpsAgent: A Benchmark and Agent Design for Action Assurance in Wireless Networks](W09_WirelessOpsAgent.md) — 冻结 episodes 上评估执行前授权与有限证据修复。unsafe 比例以全部 episodes 为分母。
- [W10 · AgentRAN: An Agentic AI Architecture for Autonomous Control of Open 6G Networks](W10_AgentRAN.md) — 真实 5G OTA 原型展示分层控制。在迁移结论前需核对控制对象与接口。
- [W11 · Agentic Open RAN: A Deterministic and Auditable Framework for Intent-Driven Radio Control](W11_AgenticOpenRAN.md) — 在 ns3-oran 的 LTE/LENA 仿真中，类型化意图与确定性优先级控制共同生效。
- [W12 · Demo: Human-in-the-Loop Agentic Reconfiguration of Edge 5G Networks via Dual-MCP and LLM Reasoning](W12_DualMCP.md) — 两页实机演示，执行前保留人工批准；正文未提供重复故障注入试验。
- [W14 · Open RAN Conflict Agents: Detecting and Mitigating xApp Conflicts with Generative Agents](W14_OpenRANConflictAgents.md) — 作者 PDF 的 MATLAB 5G Toolbox 仿真研究 xApp 冲突；正式 DOI 和页码尚待核实。
- [W15 · PACIFISTA: Conflict Evaluation and Management in Open RAN](W15_PACIFISTA.md) — Colosseum 射频硬件仿真评估 xApp 冲突。用于比较共享资源仲裁的非 LLM 方法。
- [W16 · LLM-Based Net Analyzer rApp for Explainable and Safe Automation in O-RAN Non-RT RIC](W16_NetAnalyzer.md) — O-RAN 试验床上以两次 trial 比较配置，人审后改动参数，视频 FPS 体现服务后果。
- [W18 · AgentSpec: Customizable Runtime Enforcement for Safe and Reliable LLM Agents](W18_AgentSpec.md) — 运行时规则在代码、具身与驾驶任务上评价。手工规则与自动生成规则需分别归因。
- [W21 · Invariant-Guided Logical Testing of Open RAN Controllers](W21_InvaRAN.md) — 用控制器软件与测试环境发现逻辑问题。可借鉴不变量检查，不能从软件测试推出空口表现。

## 数值与统计（4 篇）

- [W19 · Quickest Change Detection with Controlled Sensing](W19_ControlledSensing.md) — 高斯分量受控观测下比较探测时延；理论保证依赖观测与变化模型。
- [W36 · VERITAS: Verifying the Performance of AI-native Transceiver Actions in Base-Stations](W36_VERITAS.md) — Sionna 信道仿真检验监测与重训触发。比较器判对的比例只评价触发决定。
- [W37 · Post-Hoc Conformal Prediction for Reliable Wireless Communications](W37_PostHocConformal.md) — 区分平均风险与给定校准集的保证，标明独立同分布假设后才能解释无线任务中的覆盖率。
- [W40 · LightTune: Lightweight Forward-Only Online Fine-Tuning with Applications to Link Adaptation](W40_LightTune.md) — 前向微调用于链路适配。会议稿、扩展 v1 与 v2 需按版本和信道条件引用。

## 标准（3 份）

- [STD1 · Study on Artificial Intelligence (AI)/Machine Learning (ML) for NR air interface](STD1_TR38843.md) — TR 38.843 V19.0.0，研究报告；此前仅核本地专题页，不是 303 页全文重读。
- [STD3 · Artificial Intelligence/Machine Learning (AI/ML) management](STD3_TS28105.md) — ETSI TS 128 105 V18.4.0，管理规范；此前入口获取失败、本地无 PDF，历史条款未重核。
- [STD2 · Moderator summary #4 on AI/ML for 6GR](STD2_R12508811.md) — R1-2508811，会议讨论材料；此前核首页、第三章与相关页，#4 不等于已核修订号，不代表最终规范或全部后续决定。

## 与全文主索引对应

W01→R10、W03→R5、W08→F32、W09→F17、W34→L4、W36→R8、W37→R29、W39→F9，同作品不能重复统计。R10 当前仅保留 IEEE early-access 本地版；旧 arXiv 页码仍对应官方外部版本，不能机械迁移。此映射只覆盖可信管理全文库。另一批本地原文还包括 [W14](../../论文pdf/无线Agent调研/ORCA_INFOCOM26.pdf)、[W16](../../论文pdf/无线Agent调研/2603.13775.pdf) 和 [W22](../../论文pdf/无线Agent调研/1712.08919.pdf)；文件所在目录及笔记阅读深度分别记录。[当前全文与版本](../../论文pdf/可信管理/README.md)。

## 使用边界

解读中的“可研究”“建议测试”是本项目的推导，不是原论文的实验结论，不能据此宣称新颖性已经成立。未取得全文或未覆盖相关章节不等于原文没有相应机制；直接竞争者应优先补读，而不是认定不重合。工具的统计保证不自动成为 LLM 管理流程的保证；工作流优化、动作保障、监测触发和可信更新也不能相互替代。

[统一 BibTeX](../参考文献.md) · [研究假设与实验设计](../../../设计草案/地块实验设计.md#可信更新的判定)

## 原编号对照

原库 P 编号与这里的 W 编号数字相同，例如 P03 与 W03 都是 Guo 等的 CSI 监测论文。两个标准编号 S01、S02 分别对应 STD1、STD3，会议材料 D01 对应 STD2。其余 17 篇的用途与原始来源见[跨用例方法对照](../../README.md#跨用例方法对照)。
