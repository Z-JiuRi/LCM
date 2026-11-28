# UniversalNet CSI 压缩反馈

基础入口支持已有 PyTorch 张量实验，以及面向地块数据的 CsiNet+、CRNet、TransNet 成对训练和评估。

## 地块清单训练

清单用 UTF-8，每行写 `train,路径`、`val,路径` 或 `test,路径`，同一集合可列多个 CSI 文件。相对路径以清单所在目录为基准。每个 `csi.npy` 用对应 `ue.npz` 中的 `feedback_usable` 过滤占位，使用 `ue_indices` 核对采样行。默认输入是本项目的归一化、参考时延对齐的频域 `[N,2,32,64]` `float32`。数据目录下已有频率网格时，程序检查其中心化顺序和兼容性。

可以从正式地块划分生成 TXT 清单，映射为 `base_train → train`、`base_select → val` 和 `final → test`。

```bash
python src/UniversalNet/scripts/make_manifest.py \
  --parcels docs/设计草案/地块实验/地块数据清单.json \
  --data-root /nfs5/zxd/Huawei/LCM/data/csi/city-1km-batch28-run01 \
  --output splits.txt
```

在项目根目录用 Conda `lcm` 执行。以下是一次普通模式的 4 bit CPU 流程示例。

```bash
conda activate lcm
python src/UniversalNet/main.py --data_manifest /path/to/splits.txt \
  --architecture crnet --mode plain --quant_bits 4 --code_dim 128 \
  --cpu --output_root exps --exp_name crnet-plain-4bit
python src/UniversalNet/main.py --data_manifest /path/to/splits.txt \
  --evaluate --pretrained exps/crnet-plain-4bit/checkpoints/best_nmse.pth \
  --cpu --output_root exps --exp_name crnet-plain-4bit-test
```

- 从头训练时显式给出 `--architecture` 和 `--code_dim` 或 `--cr`。骨干支持 `csinet_plus`、`crnet`、`transnet`。`--mode eg` 逐簇压缩，`--code_dim` 表示每簇长度，训练损失按有效簇平均，评估按整条 UE 的 CSI 计算。[CsiNet+](https://arxiv.org/abs/1906.06007) · [CRNet](https://arxiv.org/abs/1910.14322) · [TransNet](https://doi.org/10.1109/LWC.2022.3149416) · [EG-CsiNet](https://arxiv.org/abs/2512.22840)
- `--quant_bits` 支持浮点 `0` 和整数 `1–8`。三套新配置用 `tanh` 约束码字范围，整数档用均匀量化。验证和测试用整数符号反量化。CsiNet+ 在 `7×7` 粗估计保留有符号值，前四个 RefineNet 块的残差相加后用 LeakyReLU。CsiNet+ 和 CRNet 的末块采用线性输出。
- 训练读取 train 和 val 的 CSI 数组，按 val NMSE 保存最佳权重。评估读取 test 的 CSI 数组，模型从 checkpoint 配置构建。产物保存骨干变体、预处理标识、数据清单与有效行数，`metrics.json` 同时记录重建指标和适用的逻辑反馈位数。
- 清单产物使用独立的预处理配置，现有 manager 仍使用原先的观测预处理及旧结构配置。CPU 合成数据验证在仓库根运行 `python -m unittest discover -s src/UniversalNet/tests -v`。

## 既有张量入口

```text
UniversalNet/
  main.py                   基础训练/测试入口
  models/
    UniversalCSI.py         encoder/decoder组合工厂
    encoders/              原14种编码器
    decoders/              原TransNet、CNN残差、Hybrid解码器
  dataloader/
    dataloader.py          原.pt张量加载器
  utils/
    parser.py              基础参数
    init.py                设备/模型初始化、整模型权重加载
    solver.py              训练、验证、测试、保存最佳权重
    statics.py             原NMSE统计
    scheduler.py           原学习率调度
    logger.py              原日志组件
  scripts/
    train.sh               环境变量启动训练，前台运行
    test.sh                加载权重测试，前台运行
```

模型、加载器、日志、指标和调度组件沿用原代码；工厂删除adapter分支；训练入口/参数/训练器删除教师监督、部分冻结、多实验并行等分支。必要修正：按验证集NMSE保存最佳模型，测试集不参与选模；脚本不再隐藏输出和自行后台执行；新实验目录不允许覆盖。

来源为服务器UniversalCSI项目（审查时HEAD为`b200004`，工作区含未提交修改），保留原[MIT许可](LICENSE)；基础入口的精简范围见上文。旧项目及旧权重不改动。

### 张量格式和使用

与原项目相同，输入是PyTorch保存的float Tensor：`[N,2,nt,nc]`，或可reshape的展平形式。**加载器不自动加噪、归一化、划分地块或量化码字**；这里只管最基础的encoder→decoder→输入重建。正式实验如何准备数据另外处理，不塞进这个模块。

在仓库根或任意目录均可调用脚本；数据路径建议使用绝对路径。CPU示例：

```bash
PYTHON=/nfs5/zxd/.envs/miniconda3/envs/lcm/bin/python \
train_path=/path/to/train.pt val_path=/path/to/val.pt test_path=/path/to/test.pt \
output_root=/path/to/runs exp_name=basic-smoke cpu=1 \
nt=32 nc=64 cr=16 encoder=transnet decoder=transnet \
epochs=1 batch_size=4 workers=0 scheduler=const \
bash src/UniversalNet/scripts/train.sh
```

测试时保持相同模型参数，设置`pretrained=/path/to/runs/basic-smoke/checkpoints/best_nmse.pth`、新的`exp_name`，调用`src/UniversalNet/scripts/test.sh`。也可直接`python src/UniversalNet/main.py --help`查看参数。建议PyTorch 2.6或更新版本。

输出：args.json、run.log、history.json、metrics.json及checkpoints/best_nmse.pth。不同编码器/解码器可通过`encoder`和`decoder`选择，维度匹配不代表任意预训练权重可以交叉使用。

## 本次验证范围

只做真实CSI的小样本流程测试：16条训练、8条验证、8条测试，1轮4次优化，随后重载权重独立测试。真实数据提取临时脚本放服务器运行目录，未加入训练框架；无完整训练、无微调实验、不评价模型优劣。服务器记录位于`/nfs5/zxd/Huawei/WirelessTrust-runs/universalnet-basic-smoke-20261106/`；独立重载测试MSE为1.4908504486、NMSE为4.7446408272 dB，与训练末尾测试一致，仅作为流程核查记录。当前服务器已无独立SMOKE_TEST.md和SOURCE.json，不继续引用不存在的文件。

上次自行增加的扁平model/data/train框架已移出并备份，不与本目录并行维护。
