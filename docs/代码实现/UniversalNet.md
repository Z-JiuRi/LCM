# UniversalNet · CSI 压缩反馈模型的训练与交付

UniversalNet 从地块清单读取 CSI，训练一对配套的 UE 编码器和基站解码器，并按验证集 NMSE 保存权重。当前模型库的一个条目对应一次独立训练。例如 `transnet-eg-q04` 表示 TransNet 骨干、EG 反馈、每个码字符号 4 bit。架构、反馈方式或位宽改变，都会得到新的模型对。[训练入口](../../src/UniversalNet/main.py) · [模型库使用这些产物的方式](LCMAgent.md)

## 从清单到一个训练批次

`train.sh` 只需要一个 TXT 路径。每行写 `split,path`，可以给同一集合指定多个分片；相对路径以 TXT 所在目录为基准。下面三行展示格式。集群训练使用已有的 `splits-base10-val2-test2.txt`。[清单加载器](../../src/UniversalNet/dataloader/manifest.py)

```text
train,parcels/parcel-0000/csi.npy
val,parcels/parcel-0003/csi.npy
test,parcels/parcel-0016/csi.npy
```

| 输入 | 实现约定 |
|---|---|
| 地块 `csi.npy` | `float32[N,2,nt,nc]`，通道 0、1 分别为实部和虚部。当前库使用 32 根天线、64 个子载波。文件存储已按参考时延对齐、按 UE RMS 归一化的频响。 |
| 同目录 `ue.npz` | 按 `feedback_usable` 过滤占位行，使用 `ue_indices` 检查同一数据批次内的重复 UE，包括跨 split 重复。有效行须有限且非零。 |
| 批次根目录 `association.npz` | 存在时读取 `frequencies_hz`，核对长度、间距和中心频点。记录了网格的权重在测试时要求匹配的网格。 |
| 已预处理的 `.pt` | 另有兼容张量入口，以 `model_config` 记录结构。模型库登记使用地块训练产生的 `feedback_config`。同一份清单使用一种格式。 |

地块训练加载 `train` 和 `val`，每轮用 `val` 选模。独立测试加载 `test`，从 checkpoint 重建训练时的配置。清单中保留 test 路径不会把测试数据送入地块训练。[配置恢复](../../src/UniversalNet/utils/feedback_config.py)

## 从 UE 观测到基站重建

三个骨干各自把 encoder 和 decoder 写在同一文件。模型工厂负责构造配对，`FeedbackModel` 在骨干外实现域变换、量化与 EG。UE 调用 `encode_feedback(x)` 生成 `DecodingReport`，基站调用 `decode_feedback(report)` 还原频域复信道的实虚两通道。[模型工厂](../../src/UniversalNet/models/UniversalCSI.py) · [反馈报告与两端接口](../../src/UniversalNet/models/feedback.py)

| 骨干 | 压缩和重建结构 |
|---|---|
| CsiNet+ | 编码端使用两层 7×7 卷积后做线性压缩；解码端线性展开后用五个 RefineNet 残差块逐步重建。[实现](../../src/UniversalNet/models/csinet_plus.py) |
| CRNet | 编码端融合不同感受野的卷积分支；解码端线性展开后使用两个双分支 CRBlock 细化重建。[实现](../../src/UniversalNet/models/crnet.py) |
| TransNet | 按 `d_model` 切分 token，使用两层 Transformer encoder 并线性压缩；解码端从码字重建 memory，输入两层 Transformer decoder。当前库的 4,096 个实数切为 64 个宽度为 64 的 token。[实现](../../src/UniversalNet/models/transnet.py) |

**Plain** 将整条频域 CSI 变换到角度–时延域，一名 UE 使用一个码字。**EG** 先用 SVD 分解信道，以 MDL 估计和累计能量阈值决定保留的分量数，再限制到允许的簇数。每个分量按角度峰、时延峰和量化相位对齐后，分别经过同一骨干。接收端逐簇解码、逆对齐，最后按 UE 相加。[EG 分解与还原](../../src/UniversalNet/models/eg.py)

**量化与开销。** `quant_bits=0` 传浮点潜变量，作为离线参照。1–8 bit 档先用 tanh 限幅，再均匀量化成整数符号。训练前向使用硬量化值，通过直通估计传播梯度。对当前库的码长 256、最大簇数 8、2 bit 相位，plain 每条报告为 $256b$ bit，EG 为 $3+R(256b+15)$ bit。其中 $b$ 是位宽，$R$ 是实际簇数，15 来自 13 bit 峰位和 2 bit 相位。例如 4-bit plain 为 1,024 bit，而两簇的 4-bit EG 为 2,081 bit。这里统计逻辑反馈载荷，空口报头和信道编码另计。[位数统计](../../src/UniversalNet/models/feedback.py)

## 训练、选模与文件

训练优化角度–时延域重建 MSE，EG 对有效簇计入损失。验证时走完整反馈和逆变换，按整个验证集的频域 NMSE 选最小值。该指标为 $10\log_{10}(\sum_i\|\hat H_i-H_i\|^2/\sum_i\|H_i\|^2)$；另一个字段 `nmse_ue_mean_db` 先对每个 UE 求相对误差，再取均值并转 dB。比较结果时应使用同一字段。[训练与评估](../../src/UniversalNet/utils/solver.py)

每次运行将以下文件写入 `src/UniversalNet/exps/<实验名>/`。

| 文件 | 下游用途 |
|---|---|
| `args.json` | 恢复模型配置、预处理标识、数据来源、分片计数和频率网格。 |
| `history.json`、`run.log` | 查逐轮损失、优化步数与验证指标。监控脚本从日志读取最近完成的 epoch。 |
| `checkpoints/best_nmse.pth` | 最佳验证轮的权重、优化器和调度器状态，以及选模依据与反馈配置。 |
| `metrics.json` | 重载最佳权重后评分。地块训练目录记录 `split=val`；独立测试写入另一个目录，记录 `split=test`。 |

## 运行与复核

从项目根目录使用 Conda `lcm`。集群若使用共享 PyTorch 包，先执行下方的 `export`。下面命令在服务器上用真实清单训练一个配置，再独立测试。两个脚本共用 `exp_name`，测试自动寻找该实验的最佳权重。示例只运行一轮以检查流程，已有输出目录会拒绝覆盖。[训练脚本](../../src/UniversalNet/scripts/train.sh) · [测试脚本](../../src/UniversalNet/scripts/test.sh)

```bash
export PYTHONPATH="/nfs5/zxd/.envs/lcm-packages/universalnet${PYTHONPATH:+:$PYTHONPATH}"
MANIFEST=data/csi/city-1km-batch28-run01/splits-base10-val2-test2.txt
exp_name=crnet-eg4-example architecture=crnet mode=eg quant_bits=4 code_dim=256 epochs=1 \
  bash src/UniversalNet/scripts/train.sh "$MANIFEST"
exp_name=crnet-eg4-example bash src/UniversalNet/scripts/test.sh "$MANIFEST"
```

集群脚本固定分配 vipa-106 的 GPU 0、2 和 vipa-151 的 GPU 0、1、2，每张卡设 4 个并发槽位。正式网格为 3 种骨干 × 2 种反馈方式 × 9 种位宽。每组 500 epoch，batch 32，seed 42，码长 256，TransNet 前馈宽度 256。AdamW 峰值学习率为 $2\times10^{-4}$、权重衰减 0.01，前 5 epoch 预热，随后按优化步做余弦调度，最低学习率 $10^{-5}$。这些值由集群脚本设置；直接调用单模型入口时可覆盖。[集群脚本](../../src/UniversalNet/scripts/run.sh) · [调度器](../../src/UniversalNet/utils/scheduler.py)

```bash
bash src/UniversalNet/scripts/run.sh --plan       # 只列出 54 项分配
python src/UniversalNet/scripts/monitor.py --once # 本地经 SSH 读取一次进度
python -m unittest discover -s src/UniversalNet/tests
```

`--cluster` 在指定节点检查环境后启动训练。再次执行会跳过已同时存在非空最佳权重和指标文件的任务，已有但不完整的目录会报错，需要单独处理。监控命令省略 `--once` 时每秒刷新。服务器环境路径见项目协作说明。[监控实现](../../src/UniversalNet/scripts/monitor.py) · [服务器环境](../../AGENTS.md)
