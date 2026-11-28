# 文献与代码索引

| 查找目的 | 入口 |
|---|---|
| 确定 CSI 监测、更新和发布应采用哪些对照 | [直接相关工作与实验含义](#直接相关工作) |
| 查找无线模型切换、部署和回退的实验对照 | [11 篇无线 LCM 工作](可信管理/论文详解/README.md#无线模型切换与部署验证11-篇) |
| 核对某篇论文的数据、指标、版本、局限及阅读深度 | [33 篇论文、2 份标准与 1 份会议材料的逐篇笔记](可信管理/论文详解/README.md) |
| 查找其他用例可借鉴的方法 | [17 篇跨用例方法对照](#跨用例方法对照) |
| 引用正式版本或固定预印本 | [52 项 BibTeX](可信管理/参考文献.md) · [文献检索与版本取舍](可信管理/联网检索与取舍.md) |
| 核对原文、页码或本地材料的身份 | [可信管理全文目录](论文pdf/可信管理/README.md) · [其他无线 Agent 原始论文](论文pdf/无线Agent调研/) · [标准原件](../标准文件/README.md) |
| 区分作者代码、第三方实现、下载与复现状态 | [论文与公开代码对应表](可信管理/公开代码.md) |
| 核对 CSI 数据生成工具及论文用过的设定 | [DeepMIMO、QuaDRiGa 与 CSI 数据来源](../设计草案/地块实验/01_数据是什么与怎么获取.md#数据生成工具与来源) |

P、W 是两批笔记的文献编号，F、R、L 等是全文库编号。同一作品可能有多个编号。按题名、DOI 和版本关联，例如 W08／F32 是工作流搜索，W09／F17 是执行前动作保障。论文报告的指标与本仓库的实验结果分别记录。

## 直接相关工作

| 研究问题 | 文献证据 | 对当前实验的约束 |
|---|---|---|
| 如何判断反馈质量？ | W03 用 UE 代理解码器估计质量。低质量样本检出接近 95% 对应 112 个反馈位、SGCS 阈值 0.7 和特定模拟数据。 | 记录阈值、误报、漏报与版本。代理和训练标签可能共享误差，另外保留独立验证用户。[W03 逐篇笔记](可信管理/论文详解/W03_CSIPerformanceMonitoring.md) |
| 何时更新，何时回退？ | W01 的环境切换例子中，绝对 SGCS 改善时仍可能存在模型失配。W36 在接收机仿真中评价监测与重训触发。 | 应比较继续服务、更新、验证后拒绝的实际后果，分别记录触发质量和激活后的收益。[W01](可信管理/论文详解/W01_InteroperableLCM.md) · [W36](可信管理/论文详解/W36_VERITAS.md) |
| 模型切换过程带来多少成本？ | W41 量化稳定性约束下的振荡和 SLA 代价，W42 测量重配置后的模型恢复时间，W47–W49 分别验证模型库选择、动态压缩率切换和移动下的分区模型。 | 同一反馈预算下比较通用模型常驻、按区域直接切换、验证后切换与回退。分别测候选评估、激活确认、服务损失和恢复时间。[无线 LCM 对照](可信管理/论文详解/README.md#无线模型切换与部署验证11-篇) |
| 多步工具调用已有何种对照？ | WirelessAgent++ 搜索可执行工作流。WirelessOpsAgent 用来源、依赖和时效决定是否授权动作，指标分母为冻结评测中的 episodes。 | 与调优过的固定流和共享门禁的规则比较；给各方相同测试信息。另测验证通过后模型实际造成的损害。[W08](可信管理/论文详解/W08_WirelessAgentPlusPlus.md) · [W09](可信管理/论文详解/W09_WirelessOpsAgent.md) |
| 有限取证或统计校准能提供什么保证？ | W19 研究受控观测下的变化检测。W37 的风险陈述区分对校准集取平均与给定校准集的条件保证。 | 匹配测量预算，交代校准集与测试集的关系。跨地块、相关样本或带偏差的反馈需要单独评价。[W19](可信管理/论文详解/W19_ControlledSensing.md) · [W37](可信管理/论文详解/W37_PostHocConformal.md) |
| 场景更新与小样本适配已有多少证据？ | W04 后一次核对仅取得书目，历史摘要中的定量改善未获全文复核。W39 的跨模拟器微调是离线比较。 | 为新旧场景分别报告结果；暂不将 W04 的数值用于定量比较。区分重建误差、速率代理与实测吞吐。[W04](可信管理/论文详解/W04_ScenarioAwareCSI.md) · [W39](可信管理/论文详解/W39_Release19Deployment.md) |

## 跨用例方法对照

以下 17 项沿用 P 编号。每项保留来源和它能支持的比较。P13、P17、P25 的方法与评估设置按本地论文补核；其余条目沿用既有笔记的阅读范围。CSI 地块实验的直接近邻、各篇实际阅读范围和书目另见[逐篇笔记](可信管理/论文详解/README.md)与[统一 BibTeX](可信管理/参考文献.md)。

### 监测、适配与验证

| 原编号与作品 | 文献结论及适用范围 |
|---|---|
| [P26 · AI Model Selection and Monitoring for Beam Management in 5G-Advanced](https://doi.org/10.1109/OJCOMS.2023.3337850) | 分别预测 AI 波束与传统波束的 RSRP，可区分环境整体恶化与当前模型相对失配。CSI 地块实验同样要观察回退是否真有收益。 |
| [P27／W27 · Model Adaptation for Lifecycle Management in AI-native 5G/6G Networks](可信管理/论文详解/W27_BeamLifecycleAdaptation.md) | 在波束仿真中，由网络发起适配、UE 测试并报告、网络指示激活。单侧模型也可能需要双方协作；其仿真阈值限于该任务。 |
| [P28 · Statistical AI/ML Model Monitoring for 5G/6G: Interference Prediction Case Study](https://doi.org/10.1109/ICCWorkshops59551.2024.10615307) | 干扰预测分别比较输入输出分布检验、反向重建检验和延迟真值的残差检验。给 CSI 监测器做对照时须匹配可观测信息，单次检验误报率不代表全运行期误报率。 |
| [P33 · Spatial and Temporal Generalization of CSI-based Neural Positioning](https://arxiv.org/abs/2606.18150) | 比较留出空间区域、连续轨迹与不同采集日期的定位泛化。地块实验借鉴按空间留出的方法；静态样本只支持空间评价。 |

### Agent、执行与故障恢复

| 原编号与作品 | 文献结论及适用范围 |
|---|---|
| [P07 · WirelessAgent: Large language model agents for intelligent wireless networks](https://doi.org/10.23919/JCC.FA.2025-0163.202603) | 无线工具调用和任务规划给出通用 Agent 对照。比较管理策略时，两方都应得到相同工具，并按动作实际生效评分。 [本地 PDF](论文pdf/无线Agent调研/2505.01074.pdf) |
| [P13 · OnlineCritic-xApp: Online Learning for LLM-Assisted RAN Slice Resource Management](https://doi.org/10.1109/INFOCOM59046.2026.11571592) | 在两个切片的非平稳仿真中，LLM 提出有限个 PRB 分配方案，在线 critic 用仿真环境返回的测量评分，另有确定性可行性检查与回退。作为 CSI 对照时，应分别统计评分器选择与门禁拦截的作用。 [本地 PDF](论文pdf/无线Agent调研/OnlineCritic-xApp_Online_Learning_for_LLM-Assisted_RAN_Slice_Resource_Management.pdf) |
| [P17 · LLM-Driven Agentic AI Approach to Enhanced O-RAN Resilience in Next-Generation Networks](https://doi.org/10.1109/INFOCOMWKSHPS65812.2025.11152722) | 作者在 OAIC 平台上评估 LLM 驱动的 xApp，处理切片资源分配。本文可作为无线控制动作和服务指标的参照；其评测对象与 CSI 解码器更新、验证和回退不同。 [本地 PDF](论文pdf/无线Agent调研/LLM-Driven_Agentic_AI_Approach_to_Enhanced_O-RAN_Resilience_in_Next-Generation_Networks.pdf) |
| [P20 · Consensus on transaction commit](https://doi.org/10.1145/1132863.1132867) | 事务提交区分各参与方对决定的一致性与崩溃后的恢复。若扩展到双端切换，还要检查在途码字与模型版本；当前单进程回退没有验证分布式提交。 |
| [P25 · Adaptive Root Cause Analysis for Self-Healing in 5G Networks](https://doi.org/10.1109/HPCS.2017.31) | ARCA 将测量和网络观测输入贝叶斯分类器估计故障根因，以分层合成数据评估诊断可行性。根因识别与修复后服务是否恢复应分别计量。 [本地 PDF](论文pdf/无线Agent调研/Adaptive_Root_Cause_Analysis_for_Self-Healing_in_5G_Networks.pdf) |

### 被管理模型与数据条件

| 原编号与作品 | 文献结论及适用范围 |
|---|---|
| [P23 · Exploring the Potential of Large Language Models for Massive MIMO CSI Feedback](https://arxiv.org/abs/2501.10630) | 此处 LLM 用于 CSI 反馈模型本身。旧笔记只核到公开摘要，可用来区分模型重建质量与管理者的决策质量。 [本地 PDF](论文pdf/无线Agent调研/2501.10630.pdf) |
| [P24 · Agentic AI for ISAC: Analysis, Framework, and Case Study](https://arxiv.org/abs/2512.15044) | 通感一体化案例涉及感知和通信目标的协调。来源支持用例背景，未核对足以迁移到 CSI 更新验收的指标。 [本地 PDF](论文pdf/无线Agent调研/2512.15044.pdf) |
| [P29 · DeepBeam: Deep Waveform Learning for Coordination-Free Beam Management in mmWave Networks](https://doi.org/10.1145/3466772.3467035) | DeepBeam 用毫米波实测波形推断波束。硬件、码本和接收配置属于输入定义，论文的波束识别率不能充当模型上线成功率。 |
| [P30 · DeepSense 6G: A Large-Scale Real-World Multi-Modal Sensing and Communication Dataset](https://arxiv.org/abs/2211.09769) | DeepSense 6G 是多模态实测资源。轨迹连续性、同步和可用模态须逐场景确认；离线波束标签不能作为在线免费观测。 |
| [P31 · Challenges of Predictive Beamforming Using Geographical Positioning: Insights from the DeepSense Dataset](https://doi.org/10.23919/WMNC67099.2025.11299263) | 在 DeepSense 的定位辅助波束预测设置中，定位歧义和数据漂移限制准确率。模型退化时，补充测量也是候选处置。 |
| [P32 · Channel Charting: Locating Users Within the Radio Environment Using Channel State Information](https://doi.org/10.1109/ACCESS.2018.2866979) | Channel Charting 从 CSI 构造保持局部邻域的相对表示。绝对定位还依赖坐标对齐与锚点，不能从相对图直接推断米级误差。 |
| [P35 · DeepWiPHY: Deep Learning-Based Receiver Design and Dataset for IEEE 802.11ax Systems](https://doi.org/10.1109/TWC.2020.3034610) | DeepWiPHY 将接收模型与 IEEE 802.11ax 的均衡和相位等补偿任务结合。仿真和实测数据各有采集条件，跨设备稳定性需另测。 |
| [P38 · Position Paper: Rethinking AI/ML for Air Interface in Wireless Networks](https://arxiv.org/abs/2506.11466) | 空口 AI 观点论文梳理数据、协作与部署约束，可帮助区分模型职责。其开放问题属于研究观点，不能代替标准条款或实验结果。 |
