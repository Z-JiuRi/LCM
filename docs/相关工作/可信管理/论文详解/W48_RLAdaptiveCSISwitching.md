# [W48] System-Aware Adaptive CSI Feedback via RL-Guided Autoencoder Switching in Multi-User MIMO System

Ansarifard 等，arXiv v2，2026-08。2026-11-29 核对 §III–V、Fig. 6 与作者固定源码的文件树。[固定公开稿](https://arxiv.org/abs/2607.25588v2) · [本地公开稿](../../论文pdf/无线Agent调研/2607.25588.pdf) · [作者仓库快照](../../codes/P48_RL_Guided_Adaptive_CSI_Compression/README.md)

- **方法**先训练四个不同压缩率的自编码器并冻结，由强化学习策略按用户、按时隙选择。目标包含下行速率、NMSE、反馈成本和切换固定惩罚。
- **实验**用 CDL 信道时序评估传播条件突变后立即下降幅度与恢复时间。决策状态包含历史 NMSE，移植到实测时需要解释参考量的可获性和开销。切换惩罚和恢复时隙对应仿真设定。
- **可借鉴**保留一致的转场时间轴，比较触发前后链路效果、恢复时间和切换次数。若研究等反馈预算的场景专家，固定码字载荷后再比较策略。
