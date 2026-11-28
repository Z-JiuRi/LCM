# [W47] Learnware for CSI Feedback: Scene-Specific Small Models Can Do Big

Li 等，IEEE Transactions on Wireless Communications，2026。2026-11-29 核对公开 v1 的 §IV–V，包括模型库、模型切换基线和开销表。[正式书目](https://doi.org/10.1109/TWC.2026.3725802) · [本地公开稿](../../论文pdf/无线Agent调研/2608.17760.pdf)

- **方法**用 QuaDRiGa 模拟 144 个局部场景并训练多组 CSI 压缩模型。基站上传信道统计指纹，模型库按接口规格和统计相似性返回候选，必要时再微调。
- **实验**比较混合训练的通用模型及其微调、四个预训练场景模型间选择、逐个评估整库和指纹检索。表 X 中的 0.71 秒是 Tesla V100 上依次评估四个候选的时间。表 VII–VIII 的 SGCS 结果各自绑定场景、压缩率、量化和训练预算。
- **可借鉴**以相同反馈预算比较通用模型、少量场景专家和模型库。把候选比较、模型交付、端网激活、恢复过程分别计时。
