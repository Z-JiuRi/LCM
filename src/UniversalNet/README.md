# UniversalNet：UniversalCSI基础encoder/decoder训练

按原UniversalCSI目录结构移植，只保留基础重建训练与整模型测试。不含adapter、教师码字、LoRA、微调管理器或地块实验框架。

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

## 数据和使用

与原项目相同，输入是PyTorch保存的float Tensor：`[N,2,nt,nc]`，或可reshape的展平形式。**加载器不自动加噪、归一化、划分地块或量化码字**；这里只管最基础的encoder→decoder→输入重建。正式实验如何准备数据另外处理，不塞进这个模块。

在仓库根或任意目录均可调用脚本；数据路径建议使用绝对路径。CPU示例：

```bash
PYTHON=/nfs5/zxd/.envs/miniconda3/envs/torch/bin/python \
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
