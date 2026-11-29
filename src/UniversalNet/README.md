# UniversalNet CSI 压缩反馈

从清单加载、量化训练到模型库登记的接口见[代码实现说明](../../docs/代码实现/UniversalNet.md)。

从仓库根目录运行，在 Conda `lcm` 中把已有的 TXT 路径交给脚本。

```bash
conda activate lcm
bash src/UniversalNet/scripts/train.sh /path/to/splits.txt
bash src/UniversalNet/scripts/test.sh /path/to/splits.txt
```

默认实验输出为 `src/UniversalNet/exps/`。上述两条命令分别写入 `basic/` 和 `basic-test/`，测试默认加载 `basic/checkpoints/best_nmse.pth`。自定义训练实验时，两条命令传相同的 `exp_name` 即可。也可设置 `pretrained=/path/to/weights.pth` 或 `test_exp_name`。`output_root` 可以覆盖输出位置。已有实验目录会拒绝覆盖。

## TXT 清单

每个非空行写一个集合与 CSI 文件。相对路径以 TXT 文件所在目录为基准，每个集合可以列多个文件。

```text
train,/nfs5/zxd/Huawei/LCM/data/csi/city-1km-batch28-run01/parcels/parcel-0000/csi.npy
val,/nfs5/zxd/Huawei/LCM/data/csi/city-1km-batch28-run01/parcels/parcel-0001/csi.npy
test,/nfs5/zxd/Huawei/LCM/data/csi/city-1km-batch28-run01/parcels/parcel-0002/csi.npy
```

- 地块 `.npy` 使用项目归一化、参考时延对齐后的频域 CSI，默认形状为 `[N,2,32,64]` 的 `float32`。加载器用同目录下 `ue.npz` 的 `feedback_usable` 过滤占位，检查重复 UE 和已有频率网格。
- 已预处理的 `.pt` 张量使用相同的 TXT 格式。四维 `[N,2,nt,nc]` 张量可推断尺寸，展平张量按指定尺寸或默认 `[2,32,32]` 读取。地块模型库的训练和回放使用上面的 `.npy` 地块数据。
- 旧版实验可复用现有 `.pt` 文件，按 `split,path` 写进 TXT 后调用新脚本。旧权重若缺少内嵌模型配置，读取同实验目录的 `args.json`；也可在 `main.py` 显式提供结构参数。
- 地块训练读取 `train` 和 `val`，按验证集 NMSE 保存最佳权重。独立测试读取 `test`，从权重记录恢复模型配置。兼容张量训练在清单列出 `test` 时用它完成末尾评分。

### 合成数据冒烟

本地生成的 `src/data/csi_smoke/splits.txt` 指向 10 个随机归一化 CSI 样本，每个文件为 `[1,2,32,64]`。固定随机种子为 `20261129`，训练、验证和测试各有 6、2、2 个样本。该目录是本地测试数据，自动测试自行创建临时清单。有这份本地清单时，可用以下命令跑一轮训练，再从保存的权重测试。

```bash
exp_name=csi-smoke-local epochs=1 batch_size=2 scheduler=const code_dim=64 dim_feedforward=64 \
  bash src/UniversalNet/scripts/train.sh src/data/csi_smoke/splits.txt
exp_name=csi-smoke-local bash src/UniversalNet/scripts/test.sh src/data/csi_smoke/splits.txt
```

## 模型配置

地块清单默认训练 TransNet 的普通浮点反馈，码长默认为输入实数维度的四分之一。脚本默认用 CPU，设 `cpu=0 gpu=0` 可指定 GPU。可选模型参数以环境变量传入，例如：

```bash
exp_name=crnet-eg-4bit architecture=crnet mode=eg quant_bits=4 code_dim=128 \
  bash src/UniversalNet/scripts/train.sh /path/to/splits.txt
exp_name=crnet-eg-4bit bash src/UniversalNet/scripts/test.sh /path/to/splits.txt
```

- 三套成对骨干通过 `architecture` 选择，支持 `csinet_plus`、`crnet`、`transnet`。EG 模式的 `code_dim` 为每簇码长，训练损失按有效簇平均，评估按整条 UE 计算。[CsiNet+](https://arxiv.org/abs/1906.06007) · [CRNet](https://arxiv.org/abs/1910.14322) · [TransNet](https://doi.org/10.1109/LWC.2022.3149416) · [EG-CsiNet](https://arxiv.org/abs/2512.22840)
- `quant_bits=0` 为浮点，`1–8` 为整数均匀量化。验证和测试通过整数符号反量化，EG 元数据位数单独统计。
- 也可直接运行 `python src/UniversalNet/main.py /path/to/splits.txt --cpu`，用 `--help` 查看完整参数。结果包含 `args.json`、`history.json`、`metrics.json`、`run.log` 和训练权重。
- 基础张量入口移植自服务器的 UniversalCSI，保留 [MIT 许可证](LICENSE)。本地测试命令为 `python -m unittest discover -s src/UniversalNet/tests -v`。

## 已有实验

服务器上的基础模型库已完成 3 种架构 × 2 种反馈方式 × 9 种位宽的 54 组训练。当前库按验证集 NMSE 保存各组最佳权重，LCMAgent 从训练运行的共同父目录读取模型。集群分配可用 `bash src/UniversalNet/scripts/run.sh --plan` 查看；本地执行 `python src/UniversalNet/scripts/monitor.py --once` 可查进度。[集群训练配置](scripts/run.sh) · [生命周期回放记录](../LCMAgent/TEST_RESULTS.md)
