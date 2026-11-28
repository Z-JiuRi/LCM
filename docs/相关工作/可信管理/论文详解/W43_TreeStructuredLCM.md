# [W43] An Effective Tree-Structured AI Model for Reducing Overhead of Life Cycle Management in Wireless Communication

Bai 等，IEEE Open Journal of Vehicular Technology，2025。2026-11-29 核对作者稿中的网络结构、波束仿真设定和表 II。[正式书目](https://doi.org/10.1109/OJVT.2025.3560189) · [作者公开稿](https://www.researchgate.net/publication/390711216_An_Effective_Tree-Structured_AI_Model_for_Reducing_Overhead_of_Life_Cycle_Management_in_Wireless_Communication)

- **方法**把不同行驶速度和场景下的波束预测网络组织成共享 CNN 主干与场景分支。主干和选定分支共同参与训练与推理，控制器在检测到性能下降时选择分支。
- **实验**为波束预测仿真。表 II 的 float32 权重存储合计由三个独立模型的 2.71 MB 降到树结构的 1.32 MB。开销结论对应论文配置。
- **可借鉴**直接比较多份完整模型与共享主干的存储、分发量和切换成本。若用于双端 CSI，仍需用实际码字验证各分支的编解码配对。
