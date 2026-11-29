# LCM · 无线 AI 模型生命周期管理

本项目研究 LLM Agent 怎样根据网络环境和模型表现，决定无线 AI 模型何时部署、补测、更新或回退。当前用例是 CSI 反馈模型进入训练时未见的地块。UE 与基站分别加载候选编解码对，通过配对导频验证后切换，再用另一批位置复核。

| 要查的问题 | 入口 |
|---|---|
| 管理者能看到什么，如何检验补测或更新是否值得？ | [地块实验设计与强基线](docs/设计草案/地块实验设计.md) · [实验预算与评价](docs/设计草案/地块实验/04_实验怎么做.md) |
| 静态 CSI 来自哪里，如何划分训练和验证用户？ | [数据与通信链路](docs/设计草案/地块实验/01_数据是什么与怎么获取.md) · [地块划分](docs/设计草案/地块实验/02_数据怎么用.md) |
| 两个模块的代码怎样衔接？ | [UniversalNet 训练与交付](docs/代码实现/UniversalNet.md) · [LCMAgent 验证与切换](docs/代码实现/LCMAgent.md) |
| 哪些部分已运行？ | [UniversalNet 基础训练](src/UniversalNet/README.md) · [规则与 LLM 候选策略](src/LCMAgent/README.md) · [测试条件与结果](src/LCMAgent/TEST_RESULTS.md) |
| 怎样查找论文的结论、局限、原文与代码？ | [文献与方法对照](docs/相关工作/README.md) · [标准与讨论材料](docs/标准文件/README.md) |
| 如何生成静态信道或查看城市？ | [CSI 生成脚本](scripts/CSI-generate/README.md) · [三城可视化](visualizer/scene-web/README.md) |

已训练的 54 对 CSI 编解码器由同一生命周期执行器管理。规则或 LLM 提议候选，执行器通过配对验证、双端回执和上线复核决定切换与回退。小规模回放用于核验流程，跨地块效益需要在冻结阈值后按相同预算评测。
