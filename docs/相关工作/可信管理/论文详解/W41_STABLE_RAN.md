# [W41] STABLE-RAN: Counterfactual Drift Attribution and Stability-Aware Agentic Deep Learning for Verified Model Switching in Open Ran

Kumar 等，*International Journal of Artificial Intelligence and Machine Learning*，2026-09。2026-11-29 核对摘要、表 V、讨论和部署边界。[正式书目](https://doi.org/10.51483/IJAIML.6.10s.2026.352-368) · [本地全文 R31](../../论文pdf/可信管理/02_无线AI生命周期与验证/R31_2026_Kumar_STABLE_RAN.pdf)

- **方法**对漂移分组归因，从不同运行条件训练的 MLP 专家中选择候选，经孪生评分、最小收益和驻留门槛后激活，再观察并按需恢复稳定版本。
- **实验**用归一化 O-RAN 服务管理模拟器，覆盖五种顺序变化和合成候选偏差。相对无稳定性约束的切换器，平均振荡次数由 1.6 降到 0.4，SLA 违约率高 4.76 个百分点。文中的时延和 BLER 是模拟器输出。
- **可借鉴**以同一批候选和轨迹对照直接切换、带驻留门槛的切换及上线后回退。分别报告延迟、误切、振荡和服务损失。
