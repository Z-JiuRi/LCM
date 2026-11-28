# [W49] Zone-Specific CSI Feedback for Massive MIMO: A Situation-Aware Deep Learning Approach

Zhang、Alkhateeb，IEEE Wireless Communications Letters，2024。2026-11-29 核对公开 v1 的区域划分、模型更新与成本实验。[正式书目](https://doi.org/10.1109/LWC.2024.3457896) · [本地公开稿 R39](../../论文pdf/可信管理/02_无线AI生命周期与验证/R39_2024_Zhang_Zone_Specific_CSI_2401.07451v1.pdf)

- **方法**按用户位置等信息把站点划成若干区域，并为区域训练配对的 CSI 编解码模型。用户跨区时更换编码器。MPTR 衡量参数下载速率，MPUR 衡量终端模型更新频率。
- **实验**在 DeepMIMO Boston 仿真数据上比较全站单模型和分区模型，并仿真移动过程以估算模型更新成本。约 6 dB 的 NMSE 改善对应文中的 Boston 比较设置。
- **可借鉴**用位置规则作切换基线，在同一移动轨迹上分别记录下载次数、激活次数和服务中断。原文注明计划在 DeepMIMO 发布代码与数据，本轮以可核实到的实际发布内容登记。
