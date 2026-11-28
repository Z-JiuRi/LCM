# [W21] Invariant-Guided Logical Testing of Open RAN Controllers

> 核验/解读日期：2026-11-05（本轮实际范围见第 1 节）。对应综述编号 `W21`，BibTeX key：`yang2026invaran`。

## 1. 文献信息与阅读边界

- 作者/机构：Yang, Tianchang and Ranjbar, Ali and Tan, Gang and Hussain, Syed Rafiul。
- 载体与年份：35th USENIX Security Symposium (USENIX Security 26)；2026。
- 类型：system / testing。
- 本轮实际阅读（2026-11-05）：USENIX 官方书目/摘要与官方预出版 PDF（20 页）选章核验，阅读 PDF p.1–3 的身份/威胁模型、p.6–7 的流程、p.11–15 的实现/评估/局限；未逐项审查 p.8–10 的分类推导与末尾附录，未运行 artifact。不是全文证明复核。
- 本轮原文：[USENIX 官方预出版 PDF](https://www.usenix.org/system/files/conference/usenixsecurity26/sec26_prepub_yang-tianchang.pdf)；页码从 PDF 第 1 页起计，不能与正式 proceedings 的 711–730 混用。
- 原始来源：[原始材料/作者入口](https://www.usenix.org/conference/usenixsecurity26/presentation/yang-tianchang)。
- 书目状态：已核对题名、作者及上述原始入口；不声称已经运行论文代码。

## 2. 问题、对象与前提

InvaRAN 针对 Open RAN 控制器的逻辑错误进行不变量引导测试。安全执行器和 validator 并非天然正确；规则遗漏、状态组合和异常顺序会使“确定性”程序仍然违反实际控制约束。

## 3. 方法与工作流程

工作是程序分析与模糊测试，不是 LLM Agent。先在良性运行下记录变量轨迹，以 Daikon 推断标量不变量，并补充跨程序点/消息/会话的变量关联；用上游校验和后续处理启发式划分 critical/non-critical，再把断言插回被测组件，以不变量违反引导 fuzzing。critical 违反仅为待人工分类的候选缺陷，非 critical 违反也可作探索反馈（预出版 PDF p.6–7、11）。动态不变量来自有限已观察运行，不是覆盖所有状态的数学真理；原文明确需源代码访问，漏覆盖与误报都可能存在（p.3、7、13–15）。

## 4. 实验证据、结果与局限

USENIX Security 2026 正式书目页码 711–730。官方预出版正文在 SD-RAN、O-RAN-SC 的真实控制器/xApp 软件上测试，RAN 节点和 UE 行为由受控模拟输入产生，不是商业网 OTA 实验：良性阶段用 10 个模拟 RAN 节点运行 24 小时，fuzzing 比较每工具 5 次、每次 24 小时（PDF p.6–7、14）。Table 2 报告 9 个新问题（7 个逻辑问题、2 个崩溃/内存问题），状态分别为 Reported/Confirmed/Patched，不能统称全部修补；p.13–14 的人工审计仍发现不变量误报，且未穷尽假阴性。本文核对了汇总表与评估范围，未重放各攻击触发、未运行 artifact，不将缺陷数量当无线吞吐收益。

## 5. 对 WirelessTrust 的具体影响

WirelessTrust 应测试守卫自身：比如忘记码本版本、同一资源重复预留、超时后仍接受旧授权、回退资源已释放等。只测 Agent 输出是否为合法 JSON 会错过根本风险。测试提供反例证据，不自动成为协议形式验证。

## 6. 精读/复现与实验检查项

以下是后续工作建议，不是本次已经完成的复现，也不是原论文额外报告的结论。

- 为功能配置、资源和证据时效建立候选不变量并寻找反例。
- 对 validator 做状态机和并发故障注入，而非仅做输入格式测试。
- 保留 artifact 版本和复现条件，运行前不声称确认原文缺陷。

## 7. 引用与导航

### 公开代码

[INVARAN artifact](https://github.com/SyNSec-den/INVARAN) README 描述轨迹插桩、关键不变量分类、关联分析、断言插桩及 fuzzing。仓库注明部分 trace 为便于普通内存设备运行而缩减，结果可能与论文略有不同；GitHub 未检测到 SPDX 许可证。本次未运行 artifact。

- 本文只解读已说明阅读层级的材料；未核验处不作“原文没有”的否定判断。
- [统一 BibTeX 与条目索引](../参考文献.md)：检索 `yang2026invaran`。
- [可信更新的实验假设](../../../设计草案/地块实验设计.md#可信更新的判定) · [详解目录](README.md)。
