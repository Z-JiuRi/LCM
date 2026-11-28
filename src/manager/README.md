# manager：无线模型安全更新的管理框架

当前是**不含 LLM 的确定性规则版本**：负责地块数据与带噪观测、规则决策、decoder 候选更新、独立有噪验证、预算、切换/回退和私有评分。它保留了 [UniversalNet](../UniversalNet/README.md) 的原结构，没有 adapter，也不调用 LLM。以后的 LLM 策略放在 `policies/`，与规则共用同一套工具、预算和执行保护。

本包原名 `RuleManager`。2026-11-06 改名为 `manager`，并按四层框架拆成子包，详见下文“重构记录”。

## 目录结构

和[实验设计第 03 篇](../../docs/设计草案/地块实验/03_框架与代码怎么写.md)的四层框架一一对应：

```text
src/manager/
  __main__.py          命令行入口，只负责分派
  ruff.toml            代码风格（行宽 100）
  configs/             smoke.json、development.json（分组格式）
  src/manager/scripts/dev_matrix.sh  开发对照矩阵（断点续跑、并行、自动汇总）
  core/                公共基础，不依赖其他子包
    constants.py         维度、域、探测计费、默认复测人数、事件起点、错误码
    types.py             各层传递的数据记录（逐字段中文注释）与 ManagerError
    checks.py            形状、行号、正整数检查
    config.py            分组配置、校验、旧配置迁移
    thresholds.py        阈值默认值、冻结阈值加载、校准充分性
    state.py             Phase 状态机、Evidence 证据、PublicState
    records.py           运行目录、JSONL 日志、原子写摘要、哈希
  env/                 ① 数据与模拟环境（唯一能在线读准确 H 的层）
    parcels.py           地块清单、只读 CSI、用户抽样与回合分配
    transforms.py        物理信道 ↔ 网络输入的可逆变换
    measurement.py       噪声、测量误差、参考标签、波束、导频探测与效用估计
    events.py            私有事件脚本（共同偏差/标签噪声/污染/来源不可用）
    simulator.py         对外只提供测量的模拟器
  tools/               ② 数值工具（不读 H、不读事件）
    model_io.py          调用 UniversalNet 工厂、严格加载、模型哈希、候选保存
    monitoring.py        同输入一致性监测与连续窗口告警
    audit.py             标签配对/残差审计、复测替换、训练批组装
    update.py            冻结 encoder、只训练 decoder
    validation.py        两域配对探测、bootstrap 区间、pass/fail/unknown
  policies/            ③ 管理器（只读 PublicState）
    base.py              策略接口说明与工厂
    rule.py              确定性规则
    baselines.py         keep_base、fixed_workflow 对照
  engine/              ④ 执行与记录
    ledger.py            预算预留/结算、用户用途、版本、上线/回退（公共状态唯一写入方）
    executor.py          工具注册表、参数检查、统一收尾
    runner.py            服务窗口 → 监测 → 决策 → 执行 的主循环
  offline/             离线步骤（允许读 H）
    prepare.py           为原 UniversalNet 准备基础张量、登记基础模型
    calibration.py       经验阈值校准与 calibrate 命令
  evaluation/          事后私有评分（结果绝不回传策略）
    scoring.py           NMSE、速率代理、服务窗口评分
    summarize.py         单轮汇总与多策略配对
  tests/               按子包镜像组织；fixtures.py 为共用合成夹具
```

依赖方向：`core` ← `env` ← `tools` ← `engine`；`policies` 只依赖 `core`；`offline` 和 `evaluation` 依赖 `env`/`tools`。策略拿不到模型、数据集、模拟器或账本对象。

## 规则流程

1. 连续两个窗口监测异常，才开始更新流程。
2. 采集 train 参考（来源 A）和独立的 audit 参考（来源 B），然后做审计。
3. 审计冲突时，最多复测一次。
4. 训练真实的 decoder 候选，做独立验证；通过才上线。
5. 上线后的下一个窗口做上线后检查，必要时回退。

验证结果为 unknown 或 fail 时不上线。第一个候选未通过时，只有剩余资源足够支付验证和上线后检查，才训练预定的第二个候选。规则拿不到 H、污染位置或准确评分。

## 环境和测试

在仓库根运行。服务器上已有 PyTorch 2.6 环境，无需安装；smoke 用 CPU 即可：

```bash
CUDA_VISIBLE_DEVICES='' OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 \
/nfs5/zxd/.envs/miniconda3/envs/torch/bin/python -B \
  -m unittest discover -s src/manager/tests -t . -v
```

`-t .` 必须写，因为测试按子包放在多层目录里。本地没有 torch 时，可以先跑 `tests/env`、`tests/core`、`tests/offline`。完整的训练和集成测试需要 torch。

代码风格检查：`ruff format src/manager && ruff check src/manager`。

## 结果放在哪里

**每条命令的全部结果只写到 `<仓库根>/exps/<实验名>/`**。在服务器上就是 `/home/zxd/zxd/Huawei/WirelessTrust/exps/<实验名>/`。实验名用 `--exp-name` 指定，目录已存在时会拒绝，不会覆盖旧结果。`exps/` 已加入 `.gitignore`。UniversalNet 的 `train.sh`/`test.sh` 单独使用时，默认也输出到仓库根的 `exps/`。

| 命令 | 实验目录里有什么 |
|---|---|
| `prepare` | `train.pt`、`val.pt`、`test.pt`、`prepared.json`、`train_base.sh`；运行 `train_base.sh` 后多出 `base/`（`args.json`、`checkpoints/best_nmse.pth`、`history.json`、`metrics.json`、`run.log`） |
| `register-base` / `accept-base` | 在同一个基础模型实验里写/更新 `model-manifest.json`，不新建目录 |
| `calibrate` | `thresholds.json`、`config.json`、`rows.json`、`private/calibration_samples.json` |
| `run` | `config.json`、`rows.json`、`public/`（events、receipts、monitor）、`private/scores.jsonl`、`candidates/`、`summary.json` |
| `summarize` | `paired_summary.json` |

后续实验按名字引用前面的实验：配置里写 `paths.base_exp` 和 `paths.calibration_exp`，也可以在命令行用 `--set base_exp=… --set calibration_exp=…` 覆盖。

## 配置格式

配置按用途分组，所有组都可以省略，省略时取默认值；出现未知字段直接报错。完整说明见 `core/config.py` 顶部注释。

```json
{
  "workspace": "../../..",
  "paths":    {"base_exp": "base-s17", "calibration_exp": "calib-s17"},
  "run":      {"mode": "development", "policy": "rule", "parcel_id": "parcel-0002", "seed": 17},
  "budget":   {"train_users": 32, "audit_users": 16, "repair_users": 16, "validation_users": 8, "post_users": 8, "...": "..."},
  "schedule": {"windows": 20, "management_start": 11},
  "update":   {"batch_size": 32, "learning_rate": 3e-5},
  "probe":    {"tones": 8, "symbols": 8, "bootstrap_repeats": 1000},
  "noise":    {"measurement_snr_db": 20.0, "data_snr_db": 10.0},
  "prepare":  {"train_limit": 0, "val_limit": 0, "test_limit": 0},
  "event":    {"kind": "label_noise", "label_noise_multiplier": 10.0, "start_window": 11},
  "model":    {"encoder": "transnet", "decoder": "transnet", "...": "..."}
}
```

- `workspace` 以配置文件所在目录为基准解析，其他相对路径再以 `workspace` 为基准。
- 两个模板：[development.json](configs/development.json) 是正式开发用的完整预算和全量数据；[smoke.json](configs/smoke.json) 是极小规模，只用来检查流程。
- `--set 字段=值` 可以临时覆盖任意组内字段，值按 JSON 解析，例如 `--set seed=29`、`--set 'event={"kind":"normal"}'`。覆盖后的值会写进 `config.json` 快照。路径只允许改 `base_exp`/`calibration_exp`。
- **旧的平铺配置**现在会被拒绝，并提示迁移命令：`python -m src.manager migrate-config --config 旧.json --output 新.json`。迁移时 `run_id` 会改名为 `exp_name`，`output_root` 会被丢弃。

## 完整流程（不含 LLM）

从 LCM 仓库根目录运行，使用已安装项目依赖的 Python。完整地块数据的历史服务器位置见[数据说明](../../docs/设计草案/地块实验/01_数据是什么与怎么获取.md)。

```bash
export PYTHON="${PYTHON:-python3}"
M="$PYTHON -B -m src.manager"
DEV=src/manager/configs/development.json
```

### 第 0 步：用 smoke 跑一遍流程（几分钟，CPU）

```bash
S=src/manager/configs/smoke.json
$M prepare       --config $S --exp-name smoke-base
bash exps/smoke-base/train_base.sh                      # 1 轮 4 步
$M register-base --config $S --exp-name smoke-base
$M calibrate     --config $S --exp-name smoke-calib
$M run           --config $S --exp-name smoke-rule --set calibration_exp=smoke-calib
```

smoke 基础模型不能 `accept-base`，所以只能跑 smoke 模式，结论不能当成实验结果。

### 第 1 步：训练基础模型（全量数据，用 GPU）

每份基础权重是一个独立的实验。开发阶段先做 1 份（种子 17）；最终比较要 17/29/43 三份。

```bash
$M prepare --config $DEV --exp-name base-s17                         # 7,625 训练 / 1,322 选模 / 0002 服务片
cpu=0 gpu=0 bash exps/base-s17/train_base.sh                         # 默认 200 轮、batch 128、种子 17
# 其他种子：$M prepare --config $DEV --exp-name base-s29 --set seed=29，再运行它的 train_base.sh
```

- `train_base.sh` 可以用环境变量覆盖这些参数：`cpu`、`gpu`、`epochs`、`batch_size`、`lr_init`、`scheduler`、`torch_num_threads`、`seed`。例如 `cpu=0 gpu=2 epochs=300 bash …`。
- 训练前先用 `nvidia-smi` 选一张空闲的卡。
- 最佳权重按验证集 NMSE 选择。曲线和指标在 `exps/base-s17/base/history.json`、`metrics.json`、`run.log`。

### 第 2 步：登记并人工验收基础模型

```bash
$M register-base --config $DEV --exp-name base-s17
# 看过 base/history.json 和 metrics.json，确认验证 NMSE 收敛、没有明显过拟合后：
$M accept-base   --config $DEV --exp-name base-s17 --note "验证NMSE在第N轮收敛到X dB，测试Y dB"
```

development 和 final 模式只接受 `accepted` 的基础模型。验收说明、时间和指标会写进 `model-manifest.json`。smoke 准备的权重，以及登记后被改动过的权重，都会被拒绝。

### 第 3 步：经验校准（每份基础权重一次）

```bash
$M calibrate --config $DEV --exp-name calib-s17                      # 使用 paths.base_exp=base-s17
# 换基础权重：--set base_exp=base-s29 --exp-name calib-s29
```

校准得到监测、审计等阈值，结果在 `exps/calib-s17/thresholds.json`。它和这份基础模型的 checkpoint 哈希绑定，换了基础模型就必须重新校准。

### 第 4 步：单地块检查（对应 04 篇 4.1）

先确认模型在新地块上确实退化，并且普通微调有收益。如果微调本身没有收益，后面比较管理策略也没有意义。

```bash
for pol in keep_base fixed_workflow rule; do
  $M run --config $DEV --exp-name dev-check-0002-$pol --set policy=$pol
done
$M summarize --config $DEV --exp-name dev-check-0002 \
  --runs dev-check-0002-keep_base dev-check-0002-fixed_workflow dev-check-0002-rule
```

每轮的结果在 `exps/dev-check-0002-<策略>/summary.json`：两个域的服务增益、上线次数、实际有害上线、消耗和结束原因。逐窗口的准确评分在 `private/scores.jsonl`，每一步决策在 `public/events.jsonl`。

### 第 5 步：开发矩阵（对应 04 篇 4.8 第 3 条）

规模是 10 个开发地块 × 4 种情况（normal / label_noise / shared_bias / pollution）× 3 个测量种子 × 3 种策略 = 360 轮。

```bash
BASE=base-s17 CALIB=calib-s17 JOBS=4 bash src/manager/scripts/dev_matrix.sh
```

- 每轮写到 `exps/dev-base-s17-p<地块>-<情况>-s<种子>-<策略>/`。日志在 `exps/dev-base-s17-logs/`。
- 全部跑完后，脚本会自动新建汇总实验 `exps/dev-base-s17-summary-<时间>/paired_summary.json`。
- 中断后重新运行同一条命令即可续跑：已完成的轮次会跳过，失败的轮次只列出、不覆盖。
- 范围可以用 `PARCELS`、`EVENTS`、`SEEDS`、`POLICIES` 缩小。
- `parcel-0024` 的采集和验证用户不足，不在默认列表里。可以用 `PARCELS=0024` 单独跑，作为“容量不足”的失败案例，预期报 `insufficient_users`。
- 事件参数：共享相位偏差 10°、污染 10% 位置且扰动为标签范数的 10%，取自 04 篇 4.3 节的开发起点；标签噪声方差 ×10 是代码默认值，04 篇没有给具体倍数。这些参数在开发阶段确定后再冻结，改动入口在脚本的 `event_json`。
- 管理运行默认用 CPU（`run.device=cpu`），每轮 2 个线程。`JOBS` 按空闲 CPU 核数设置。

### 第 6 步：最终测试（目前还不能跑）

final 模式要求两个条件：显式设置 `--set allow_final=true`；冻结阈值来自**通过充分性条件**的校准，即至少 3 个开发地块、每地块至少 100 次重复、覆盖率和误判率达标。现在的 `calibrate` 只在 1 个地块上做 20 次重复，结果一定是 `not_validated`，所以 final 模式会被拒绝。这是有意的保护，不要手改 status 绕过。要跑最终的 990 轮，需要先补多地块的校准研究。

## 输入、结果与成本

- 原始 H 只在 Simulator、离线准备和评分中持有。在线训练用的 Dataset 只返回码字、带噪标签、权重和用户 ID。
- 预处理 `angle_delay_observed_rms_v1` 与模型绑定。普通输入先加噪再算尺度，参考标签沿用同一个输入尺度。离线基础自重建允许使用准确 H，这与在线带噪标签是两回事。
- 运行输出见上文“结果放在哪里”；`config.json` 含完整配置和 manager 全部源码的哈希。
- 只有实际完成的优化步和测量才计费。非法请求（参数名或类型不对、缺少前置数据）也占一次调用额度；同一个请求 ID 重放不会重复生效。
- 执行器只把 `ManagerError` 记为工具失败。其他异常属于程序 bug，直接抛出，本轮失败，不会混进实验统计。
- 候选从活动模型深拷贝而来，encoder 的参数和 BatchNorm 等 buffer 都保持不变。上线前会重新校验实际权重的 hash 并做一次有限值前向检查。回退会真正换回保存的父模型，不只是改一个字符串。

## 重构记录（2026-11-06）

从 `src/RuleManager` 重构为 `src/manager`，每个阶段单独提交：

| 阶段 | 内容 | 行为 |
|---|---|---|
| P6 | 改名，按四层拆分子包；observation、evaluate、policy 拆成多个文件；`RuleError` 改名为 `ManagerError` | 不变 |
| P1 | ruff 格式化，行宽 100，去掉分号串行和单行 if | 不变 |
| P3 | 新增 `core/constants.py`、`checks.py`、`thresholds.py`；合并 4 份重复的行号检查；去掉魔法数；阈值默认值只在一处定义 | 不变 |
| P4 | `summaries` 字典改为有类型的 `Evidence`；`phase` 改为枚举，转移合法性集中检查 | 不变 |
| P5 | 事件脚本拆到 `env/events.py`，起点可配置；去掉 `Simulator.inputs` 别名，repair 改走 `subset_input`；执行器校验参数类型与前置条件；异常捕获收窄 | **有变化** |
| P7 | 配置分组；新增 `budget.repair_users`；`calibrate` 逻辑移出入口；新增 `migrate-config` | 配置格式变化 |
| P2 | 全部中文注释；用 AST 比对确认只改了注释 | 不变 |

验证方法：在 vipa-106 上用旧代码跑 11 组真实数据 smoke 作为基线（7 种策略和事件组合、calibrate、带阈值运行、prepare、summarize），并设为单线程以排除 CPU 多线程归约带来的浮点抖动；旧代码连跑 3 次结果完全一致。之后每个阶段都和基线逐项比对：事件、回执、监测、私有评分、候选权重张量、阈值文件、prepare 张量。结果全部一致，只有 `train_base.sh` 里的仓库路径不同。P5 的行为变化只在这些情况下才会出现：设置了 `event.start_window` 或 `management_start != 11`；工具参数非法；出现程序 bug。基线配置都没有触发这些情况。

## 限制，不能夸大

- 码字是连续 float32，观测尺度也是 float32。8bit/16bit 通信量化尚未实现，不报告 2048bit 反馈。
- 管理是单进程串行代码，不是防恶意 Python 代码的安全沙箱，也不支持跨进程崩溃后的事务续跑。
- 校准包含真实数值的经验检查，但单地块 20 次重复远远不够证明统计安全。小样本的 unknown 结果要如实保留。
- 现有真实 smoke 只做 2 步 decoder 更新，允许不更新或拒绝候选，不能拿它当作管理收益或模型性能的结论。
- 管理等待时间统一冻结在模拟服务窗口里，墙钟时间单独记录。这不是移动轨迹实验，也不是实时空口实验。
- 暂无攻击优化、完整的 LLM 比较，也没有跑完全部 990 轮正式实验。原始数据和 UniversalNet 的模型文件没有改动。
