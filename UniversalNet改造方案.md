# UniversalNet CSI 压缩反馈改造方案

状态：已完成与 Claude 的技术评审和口径复核，待用户确认。本文依据当前 `src/UniversalNet`、服务器 CSI 文件和模型原文给出实现方案。评审确定了清单加载、数据域隔离、EG 报告格式、量化范围和权重重载规则。

## 1. 目标与范围

支持从一个 TXT 清单按 `train`、`val`、`test` 加载多个 CSI 分片。通过同一个训练和评估入口选用下表中的任意组合，每次运行指定一个组合。

| 编解码骨干 | 普通模式 | EG-CsiNet 模式 | 两种模式均支持的码字档位 |
|---|---|---|---|
| CsiNet+ | 整条 CSI 编解码 | 簇分解、对齐、逐簇编解码及反对齐重建 | 浮点及可配置的整数位宽 |
| CRNet | 整条 CSI 编解码 | 同上 | 浮点及可配置的整数位宽 |
| TransNet | 整条 CSI 编解码 | 同上 | 浮点及可配置的整数位宽 |

功能验收覆盖整张表，第一批正式训练选哪些组合留待实验配置确定。本轮改造范围为数据接入、编解码、量化、训练、评估和权重加载。LoRA 训练、LCMAgent 决策和空口信令留待后续任务。已有实验和 `src/manager` 继续使用原接口。

## 2. TXT 清单与数据加载

**建议采用用户提出的 `split,path` 格式。** 一行声明一个文件归属，同一个 split 可以有多行。以下是现有划分的三个代表地块，可以作为清单格式示例。

```text
train,/nfs5/zxd/Huawei/LCM/data/csi/city-1km-batch28-run01/parcels/parcel-0000/csi.npy
val,/nfs5/zxd/Huawei/LCM/data/csi/city-1km-batch28-run01/parcels/parcel-0003/csi.npy
test,/nfs5/zxd/Huawei/LCM/data/csi/city-1km-batch28-run01/parcels/parcel-0001/csi.npy
```

正式清单从[地块数据清单](docs/设计草案/地块实验/地块数据清单.json)的 `splits` 生成。上面的三行只展示语法和地块归属。

本地方案依据提交 `42da88c`，`vipa-137` 上的 LCM 工作区当前为 `d3915c1`。服务器的 LCM 工作区尚无上述相对路径下的清单。可以在本地生成 TXT 后传到服务器，或者使用服务器上已核对一致的 `/nfs5/zxd/Huawei/WirelessTrust/docs/实验设计/地块数据清单.json` 生成。开始实现和开训时按实际部署的代码提交核对入口。

| TXT 标签 | 地块清单字段 | 地块数 | 有效 CSI | 用途 |
|---|---|---:|---:|---|
| `train` | `base_train` | 29 | 7,625 | 更新权重 |
| `val` | `base_select` | 5 | 1,322 | 选 checkpoint 和调训练参数 |
| `test` | `final` | 11 | 2,538 | 配置确定后单独评估 |

`base_recheck`、`develop` 和 `outside-parcels` 保留各自用途。需要开发期测试时使用单独清单，最终测试地块保持留出。

### 解析和索引

- 清单用 UTF-8，兼容 BOM 和常见换行。忽略空行和整行 `#` 注释。每行按第一个逗号拆分，允许路径含空格和逗号。标签限定为 `train`、`val`、`test`。相对路径以清单所在目录为基准。
- 启动时检查当前命令需要的 split 是否存在且有效样本非空。路径不存在、重复分片、同一文件进入多个 split、形状不匹配或掩码损坏都报错，报告清单行号和路径。同一批次内结合 `ue_indices` 检查重复 UE，避免同一采样行通过不同地块路径进入不同集合。
- 当前地块 `csi.npy` 为 `[N, 2, 32, 64]` 的 `float32`，四维依次是 UE、实虚、发射天线、频点。用同目录 `ue.npz` 的 `[N]` 布尔数组 `feedback_usable` 建索引，`ue_indices` 保留全局行号供核对。项目地块数据缺少有效掩码时直接报错。例 `parcel-0003` 应从 323 行筛出 311 行。
- 按 split 逐个映射分片文件，使用 `np.load(..., mmap_mode='r', allow_pickle=False)` 和有效行索引，将选定数据批量拷入该 split 的连续内存，复用 `TensorDataset`。当前三个 split 全部有效 CSI 合计约 179 MiB，训练入口只载入 train 和 val，约 140 MiB。每个分片在当前进程读取一次，训练中可跨分片打乱，验证和测试保持顺序。输出记录各 split 的分片数、原始行数、有效行数和清单原文。

### 与现有入口衔接

当前 `MyDataLoader` 直接用 `torch.load` 读取每个 split 的单个张量，也接受内存 tensor。新增 TXT 到 tensor 的读入路径，复用 `DataLoader` 和 `(x,)` 样本接口，让默认 collate 生成 CUDA `PreFetcher` 可处理的 tensor 列表。EG 的变长字段在模式层构造。现有 `--train_path/--val_path/--test_path` 与新 `--data_manifest` 互斥。 [现有加载器](src/UniversalNet/dataloader/dataloader.py#L53)

清单模式训练时构造 `train` 和 `val` loader，按验证 NMSE 保存最佳权重。`--evaluate` 从 checkpoint 恢复配置，只加载 `test`。现有 `.pt` 模式的参数和行为保持兼容。 [当前训练入口](src/UniversalNet/main.py#L18) · [当前参数解析](src/UniversalNet/utils/parser.py#L5)

## 3. 输入域与三个编解码器

清单里的 `csi.npy` 是归一化频域 CSI。生成时用了射线真值中最早显著路径的时延做相位对齐，并按逐 UE RMS 归一化。新配置在 `args.json` 和 checkpoint 中都写入独立预处理标识 `parcel_cfr_aligned_rms_v1`。现有 manager 的 `angle_delay_observed_rms_v1` 以原始频响构造观测，按观测 RMS 归一化，不使用真实路径时延。两条数据链的权重和指标分别使用各自的预处理标识。 [CSI 生成与对齐](scripts/CSI-generate/generate_city_csi.py#L308) · [manager 的变换](src/manager/env/transforms.py#L35)

普通模式用一个固定变换函数，先沿频率维做 `ifftshift` 和单位化 IFFT，再沿天线维做单位化 FFT，在重建后逆变换。EG 模式先在复数天线–频率域分解，再将对齐后的簇转为模型输入。两条链路均保留 64 个频点，并在同一归一化频域计算整条 CSI 的评估指标。已抽查服务器频率网格，下标 32 的频偏为 0 Hz，16 条样本的往返最大绝对误差约为 $7.2\times10^{-7}$。后续加入角度–时延域和频域 NMSE 一致性断言。 [数据说明与变换约定](docs/设计草案/地块实验/02_数据怎么用.md#25-模型输入怎么处理)

当前批次的发射阵列是 `1×32` 水平阵列，EG 的角度扫描按该阵列排列做一维特例。训练过程保留簇间相对幅度。后续若模拟 UE 估计误差，从 `serving_csi.npy` 用全局行号取原始复数信道，从带噪观测计算尺度和对齐量。 [场景阵列配置](scripts/CSI-generate/generate_city_csi.py#L350)

| 骨干 | 已有实现 | 拟改法 |
|---|---|---|
| **CsiNet+** | `csinet` 编码器只有一层 `3×3` 卷积。现有通用 CNN 解码器是另一套残差结构。 | 新增成对的 `csinet_plus` 编解码器。前端两层 `7×7` 卷积，解码端按论文图 2 实现初始估计和 5 个改进 RefineNet 块。现有 `csinet` 仍按原名工作。 [现有 CsiNet 编码器](src/UniversalNet/models/encoders/csinet.py#L35) · [CsiNet+ 图 2](https://arxiv.org/pdf/1906.06007#page=7) |
| **CRNet** | 已有多分支 `CRNetEncoder`，解码器工厂当前只有 `transnet`、`cnn_residual`、`hybrid`。 | 复用现有编码器，新增配套多尺度 CRNet 解码器，采用粗重建及两个残差 CRBlock。 [现有编码器](src/UniversalNet/models/encoders/crnet.py#L69) · [CRNet §III](https://arxiv.org/html/1910.14322v2#S3) |
| **TransNet** | 已有成对的 Transformer 编解码器。瓶颈维度由 `input_dim // reduction` 计算，`d_model` 决定 token 切分。 | 复用原有模块与初始化，核对 `[2,32,64]` 和码字长度校验，保证共享变换输出可供其 reshape。 [现有 TransNet 编码器](src/UniversalNet/models/encoders/transnet.py#L53) · [现有解码器](src/UniversalNet/models/decoders/transnet.py#L59) · [TransNet 论文](https://doi.org/10.1109/LWC.2022.3149416) |

用 `--architecture` 选择成对骨干，TransNet 沿用原初始化，其余两套走现有 typed 初始化。新模式允许显式指定 `--code_dim`，范围从 1 到输入实数维度，直接传给两端的全连接瓶颈。普通模式以它作为每条 CSI 的码字长度，EG 模式以它作为每簇码字长度。旧接口继续由 `--cr` 推导维度。两个参数均显式提供时校验一致性。TransNet 选择显式码字长度时仍检查 token 切分的整除关系，压缩比整除检查只用于由 `--cr` 推导长度的路径。已有 `UniversalCSIModel.forward()` 和 `encode()` 的形状和语义保持兼容。 [模型工厂](src/UniversalNet/models/UniversalCSI.py#L124)

本批次角度–时延输入含正负分量。新 CsiNet+ 和 CRNet 配对版本采用支持有符号重建的最终输出，分别处理原图末端的 ReLU 和 Sigmoid，保留内部块的拓扑。将此输出约定记录在配置中，论文原数据上的数值复现单独表述。

## 4. EG 与普通模式共用一条训练入口

在成对骨干外组装反馈流程。普通模式形成一条码字。EG 模式按论文先对复数 CSI 做 SVD，按 MDL 和能量阈值选取有效秩一成分。逐簇扫描过采样的角度和时延峰值，按量化相位对齐，在角度–时延域用同一个神经骨干逐簇编解码。基站使用收到的峰值索引和相位索引反对齐，再在频域求和恢复整条 CSI。簇分解和对齐参数由 UE 的输入估计，使用现有有效链路 CSI 即可构造，射线路径文件不进入这条训练链。 [EG-CsiNet 原文 §III–IV](https://arxiv.org/html/2512.22840v1#S3)

- `R` 为每条 CSI 的有效簇数。当前数据按 `feedback_usable` 过滤，并检查每条 CSI 的有限性和正能量。对有效输入取 MDL 估计和能量阈值估计的较小值，再将 `R` 限定在 `[1, R_max]`。若 MDL 估计为 0，保留最强秩一分量。分别统计最强分量保底与簇数被上限截断的次数。`R_max`、过采样率、能量阈值和相位位宽均由配置记录。每个 batch 只将有效簇打包给骨干，保留各簇所属 UE 的索引。BN、损失和位数均按有效簇处理。
- EG 用对齐后有效簇的 MSE 训练，将训练项记为 `train_cluster_mse`。验证和测试用反对齐、求和后的整条 CSI 计算 NMSE。另计算理想 SVD 截断基线，按 split 累计直接用所选 SVD 分量求和时的残差能量，再除以该 split 的总信道能量。普通模式用整条信道自重建。`Trainer` 增加取本模式训练损失的入口，`Tester` 两种模式都接收同形状的频域重建。 [EG-CsiNet 原文 §IV-A](https://arxiv.org/html/2512.22840v1#S4.SS1) · [现有训练与评估循环](src/UniversalNet/utils/solver.py#L12)
- EG 处理与量化放在模式层，骨干只处理固定形状 tensor。普通与 EG 各用对应数据表示训练权重。EG 原文评估过 CsiNet+ 和 TransNet，EG + CRNet 属于本项目新增组合，需单独验收。 [EG-CsiNet 骨干比较](https://arxiv.org/html/2512.22840v1#S5)

## 5. 量化和反馈比特

- 用 `--quant_bits 0` 表示浮点码字，整数档先覆盖 `1–8` bit。三套新配置共用 `tanh` 有界码字头，浮点档也使用同一范围约定。整数档在 `[-1, 1]` 上做均匀逐元素量化，量化范围固定，随配置保存。QAT 和推理共用同一个裁剪、舍入和反量化实现，训练时为舍入提供直通梯度，验证和测试走整数索引到反量化的重建路径。检查各位宽的索引范围、端点，记录码字饱和率。
- 每档保存编解码权重、码字长度、量化方式和配置版本。各位宽可独立从头训练，也可用配置兼容的浮点权重初始化后做 QAT。CsiNet+ 原文使用 μ-law 和基站补偿模块，另有共享 UE 编码器、为各位宽训练基站侧的做法，作为独立对照保留。 [CsiNet+ 论文 §III-B](https://arxiv.org/pdf/1906.06007#page=9)
- 普通模式的每报告逻辑反馈量为 $Mb$，EG 为 $B_{\mathrm{count}}+R(Mb+B_{\mathrm{peak}}+B_{\mathrm{phase}})$。其中 $M$ 是当前模式的单码字长度，$b$ 是码字位宽。簇数按 `R-1` 编码，占 $\lceil\log_2 R_{\max}\rceil$ 比特。以 `R_max=8`、当前 `1×32` 阵列、64 频点、角度与时延各 2 倍过采样和 2 bit 相位为例，簇数占 3 bit，峰值索引占 13 bit，每簇元数据合计 15 bit，总量为 $3+R(Mb+15)$。实际位数以运行配置为准。汇报 EG 每报告位数的均值、P95 和最大值，以及簇数分布。浮点档单独报告重建精度，EG 的峰值和相位仍按其配置处理。 [EG-CsiNet 反馈开销分析](https://arxiv.org/html/2512.22840v1#S4.SS2)
- 评估时将报告逻辑分为 UE 生成和 gNB 消费两步。普通模式交付码字，EG 按报告交付簇数、峰值与相位索引及逐簇码字，基站根据匹配的配置解量化并重建。逻辑比特统计以这些字段为准，容器填充和空口编码不在统计范围内。比较 EG 开关时按同一总反馈预算选配置，把元数据计入，并允许两种模式取不同的 `code_dim`。本地 TR 38.843 §7.1.2、§7.2.2 讨论了反馈格式、消息大小对齐以及双边模型配对与同步管理。 [本地 TR 38.843](docs/标准文件/38843-j00.pdf)

## 6. 命令入口和产物

拟新增的参数示例如下，具体组合和长度由实验选择。

```bash
python src/UniversalNet/main.py \
  --data_manifest /path/to/parcel_splits.txt \
  --architecture csinet_plus --mode eg --quant_bits 4 --code_dim 128 \
  --nt 32 --nc 64 --exp_name example
```

评估通过 `--evaluate --pretrained <checkpoint>` 加载已训练组合。新增配置的结构参数以 checkpoint 为准，CLI 显式给出的同名参数必须一致，参数默认值在完成合并后应用。保留 `args.json`、`history.json`、`metrics.json` 和 `checkpoints/best_nmse.pth`。新增模式的 checkpoint 保存版本化配置，包含成对骨干、输入域与尺寸、码字长度、量化参数、EG 阵列与元数据规则。配置使用 JSON 原生类型，记录清单原文、有效样本数和选模 split。重载先核对配置，再严格加载 `state_dict`。训练时使用预训练权重属于热启动，本期不提供中断续训。 [现有权重加载](src/UniversalNet/utils/init.py#L23)

保留现有按总误差功率比累计的 `nmse_db`，另记录逐 UE 归一化后在线性域平均再转 dB 的结果。当前有效 CSI 逐 UE 归一为等功率，两种口径在浮点容差内一致，原始或带噪数据可以不同。 [现有 NMSE 实现](src/UniversalNet/utils/statics.py#L34)

现有 manager 读取 legacy 的 `encoder`、`decoder`、`cr` 等字段，从 `model.encoder(...)` 取定长浮点码字。新产物用 `architecture`、`mode`、`code_dim` 和版本化量化配置，避免生成可被 legacy 登记流程误收的结构字段。验收时检查现有 manager 可以重载原模型、拒绝登记新配置。新模式的变长报告和整数符号通过独立反馈入口交付。 [manager 配置校验](src/manager/tools/model_io.py#L39) · [manager 编码入口](src/manager/tools/model_io.py#L195)

## 7. 实现顺序与验收

1. **接入清单和输入变换。** 验证同组多个分片、无效行过滤、跨 split 重复、坏路径和维度错误。用服务器地块抽查实际读盘，正式清单计数应复现 7,625 / 1,322 / 2,538。旧 `.pt` 和内存 tensor 调用仍可用。
2. **配齐三种骨干并接入统一量化。** 验证共同的 `[B,2,32,64]` 输入、可配置潜变量长度、负值重建、量化位宽边界、反向传播和 checkpoint 严格重载。对每档比较 QAT 的量化前向和整数索引再反量化的结果，确认同一输入下重建码字一致。
3. **接入 EG。** 用已知角度、时延和相位且位于扫描网格的单径合成信道，验证对齐后峰值位置及逆变换误差。覆盖 `R=1`、`R_max`、零能量输入拒绝和 MDL 估计为 0 时的保底，确认填充槽不进入骨干。核对重组顺序、每报告位数及接收端仅凭码字和已传元数据可重建。用真实小样本确认阵列和频率坐标约定。
4. **验证整张组合表。** 每种骨干在两种模式下各做浮点、代表量化位宽的 CPU 小训练、验证、重载和独立评估。量化模块测试覆盖全部声明的位宽。完整数据训练由用户之后确定模型和档位。服务器执行使用项目规定的 `/nfs5/zxd/.envs/miniconda3/envs/lcm`，开训前核对 PyTorch 和 CUDA 可用性。
