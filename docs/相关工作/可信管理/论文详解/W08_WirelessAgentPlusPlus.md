# [W08] WirelessAgent++: Automated Agentic Workflow Design and Benchmarking for Wireless Networks

> 核验/解读日期：2026-10-20。对应综述编号 `W08`，BibTeX key：`tong2026wirelessagentplusplus`。

## 1. 文献信息与阅读边界

- 作者/机构：Tong, Jingwen and Li, Zijian and Liu, Fang and Guo, Wei and Zhang, Jun。
- 载体与年份：公开稿 / arXiv；2026。
- 类型：method + benchmark。
- 阅读深度：2026-11-05 本轮逐页读取[本地 F32 arXiv v1](../../论文pdf/可信管理/01_Agent管理与执行近邻/F32_WirelessAgent_PlusPlus_2603.00501v1.pdf) PDF pp.1–18 的提取文本，包含附录 A–Q；核搜索、评分、LLM/规则分工与文内数值一致性。未运行代码、未对图形作像素级核读。主编号 F32 与 W08 为同一作品，不重复计数。
- 原始来源：[公开论文](https://arxiv.org/abs/2603.00501)。
- 书目状态：已核对题名、作者及上述原始入口；不声称已经运行论文代码。

## 2. 问题、对象与前提

该工作研究无线 Agent 工作流如何自动设计，而非仅凭人工固定 prompt。它将任务理解、工具调用和工作流结构优化联系起来，因此“自动规划多步无线流程”不能作为 WirelessTrust 独有能力。

## 3. 方法与工作流程

方法使用蒙特卡洛树搜索（MCTS）搜索可执行工作流，结合 penalized Boltzmann、成熟度感知 critic、成功/中性/失败三类 replay 与收敛判断。实际实验的优化器为 Claude-Opus-4.5、执行器为 Qwen-turbo-latest（PDF p.9）；但 critic 明确是规则/AST 分析器而不是 LLM（p.7），CodeLevel 工具调用也不经过 LLM（pp.3–4、附录 F–G）。最终 WCNS/WCMSA 流程把部分工具链编译为确定性调用，再用 Custom LLM 求解；不能因数值工具是规则就称整个系统未用 LLM，也不能称所有步骤都由 LLM 动态决定。

其核心对象是工作流候选及评价反馈，不是 UE/gNB 模型对提交协议。W08 的 WirelessBench/工作流设计与 W09 的 WirelessOptBench/动作保障是两个不同作品和问题；不能互换其基准名、风险率和方法贡献。

## 4. 实验证据、结果与局限

WirelessBench 包含 WCHW 1,392 项（348 validation/1,044 test）、WCNS 与 WCMSA 各 1,000 项（各 250/750）；见 PDF pp.8–9。摘要/结论报 78.37%、90.95%、97.07%，但 **不能统称为严格准确率**：WCHW 使用数值容差、单位/公式/文本多策略部分给分；WCNS 是四项加权复合分数，WCMSA 是六项加权复合分数（表 III–VI、附录 A）。它们不是安全发布率，也不是故障下可信更新成功率。

原稿存在需保留的数值不一致：Fig.3 标 WCHW 77.94%；WCNS 案例/附录报约 92.18%（Fig.5 为 0.922），WCMSA 案例/附录报 96.89%，不等同于摘要数字。WCNS 正文还写 WirelessAgent 0.985，而 Fig.5 为 0.905；本轮不擅自确定哪个是正确结果，也不混用 validation/test 或图/摘要来推导新总成绩。表 IX 报三任务搜索费用分别 4.95/0.99/1.05 USD、耗时 63/13/14 分钟，属于作者该 API 设置，不是当前复现报价。

无线部分是基于校园 OSM 几何的简化模型/合成轨迹评测，不是 OTA。所谓 ray-tracing 工具实际按少量建筑相交检测、LOS/NLOS 路损公式和 SNR→CQI 映射计算（pp.5–6）；讨论明确单小区、无小区间干扰、无 MIMO 空分复用、理想前传（p.13）。不能把真实地图、数值吞吐代理或规则 oracle 写成实网测量。

## 5. 对 WirelessTrust 的具体影响

它是工作流搜索的强近邻。WirelessTrust 可考察面对异构证据工具时，动态工作流是否比固定补测流程更省成本；但必须在同一冻结执行层上比较，并将 workflow search 开销纳入。若每个用例只有固定两步流程，工作流搜索或多 Agent 的必要性可能很弱。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 保持 benchmark 三类任务及分母分开，不把容差/复合分数混为总安全率。
- 测试固定工作流、自动搜索工作流及非 LLM 规划器。
- 计入搜索阶段与部署阶段各自的 token、工具次数和尾延迟。

## 7. 引用与导航

### 公开代码

[WirelessAgent-R2](https://github.com/jwentong/WirelessAgent-R2) 的 README 描述 MCTS 工作流搜索、WirelessBench 和项目结果，作为本论文公开代码仓库；GitHub 标注 MIT。

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `tong2026wirelessagentplusplus`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
