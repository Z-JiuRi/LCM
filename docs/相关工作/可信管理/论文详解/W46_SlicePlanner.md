# [W46] SlicePlanner: Logic-Guided Agentic AI for Online QoS-Aware Network Slicing in Open RAN

Al-Chaab、Younis、Pompili，IEEE MASS 2026。2026-11-29 核对 arXiv v1（2026-11-25）的闭环设计和空口评估。[固定公开稿](https://arxiv.org/abs/2611.33664v1) · [本地公开稿 R38](../../论文pdf/可信管理/02_无线AI生命周期与验证/R38_2026_AlChaab_SlicePlanner_2611.33664v1.pdf)

- **方法**先依据实时 KPI 与 SLA 条件评估切片重配置。改变生效后继续观察 KPI，根据实际响应保留或恢复此前稳定配置，漂移时重新评估规则。
- **实验**用 OpenAirInterface、FlexRIC 和商用 5G 终端进行空口测试。恢复的对象是切片配置，论文以 SLA 时延违规和吞吐评价服务。
- **可借鉴**固定上线后检查窗口并保留可恢复的稳定版本。模型切换对照可沿用动作验证思路，另用版本与推理输出核对生效。
