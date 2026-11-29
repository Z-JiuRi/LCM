# LCMAgent · 模型库的验证、切换与回退

LCMAgent 管理已训练的 UE encoder 与基站 decoder。一个版本绑定整对权重、反馈配置和数据来源。同样长度的两个码字可能来自不同 encoder，因此验证候选时，UE 要对同一观测分别编码，基站也要分别解码。默认入口使用确定性规则，也可选择在线 LLM 或重放已记录的提议。每个服务窗口抽取同一地块的一批 UE 位置，模拟共享配置的区域服务会话。[模型如何训练](UniversalNet.md) · [端到端回放](../../src/LCMAgent/env/replay.py)

## 模块与调用顺序

| 模块 | 输入、输出和职责 |
|---|---|
| [模型库](../../src/LCMAgent/bank/registry.py) | `Bank.discover(root)` 扫描每个直接子目录的 `args.json`、`metrics.json`、`checkpoints/best_nmse.pth`。核对反馈配置、验证集指标、样本数、张量形状和频率网格，形成 `Profile`。缺文件的目录列入 `skipped`；文件齐全但互相矛盾会报错。`Bank.load(name)` 再核对权重身份，返回 CPU 上的 eval 模型。 |
| [策略接口](../../src/LCMAgent/policies/base.py) 与 [规则策略](../../src/LCMAgent/policies/rule.py) | `CandidatePolicy.shortlist(context, candidates)` 只读取区域、在役模型、触发原因、反馈上限和可行候选卡片，返回有序的名称元组。空元组表示保持当前服务。 |
| [会话执行](../../src/LCMAgent/engine/session.py) | `Session.begin()` 打开窗口、处理预算与 ACK，给出在役模型、影子模型和用途。`Session.finish(evidence)` 检查证据归属、样本量和增益区间，决定准备切换、拒绝、确认或回退。 |
| [回放器](../../src/LCMAgent/env/replay.py) 与 [测量函数](../../src/LCMAgent/env/measurement.py) | 按种子选取互不重复的位置，为 UE 和基站分别加载模型，产生真实编码报告，模拟有噪波束导频，结算反馈比特和导频消耗。准确 CSI 计算的分数只进入 `private_scores`。 |

## 一次切换怎样发生

| 时机 | 判据与动作 |
|---|---|
| 首次接入或在役模型超预算 | 使用预协商的量化 plain 安全档，示例为 `csinet_plus-plain-q01`。安全档也无法满足预算时，暂停本窗口的 AI 反馈。 |
| 进入新地块、预算改变、质量持续偏低 | 建立候选名单。在役模型仍可行就继续服务。筛选只考虑双方支持的量化版本，已知硬上限按最坏簇数核算。候选单份报告须满足 `cap_bits`，在役与候选合计须满足 `pair_cap_bits`。 |
| 多个模型可行 | 在同一验证来源上，先按验证集 NMSE、最坏比特数、名称排序，然后优先覆盖不同骨干。默认每次最多提议两个，每个窗口验证一个。 |
| 窗口内验证 | 根据新旧波束的成对导频得到相对效用增益区间 $[L,U]$。默认 $L>2\%$ 才签发切换请求；$U\le 2\%$ 则拒绝；其余情况记为证据不足。 |
| 下一窗口边界 | 核对绑定父版本、候选版本和生效窗口的 ACK，匹配才试用新版本。区域或预算改变会使待生效请求失效。每份反馈报告也绑定权重身份、窗口和代次，过期报告在解码前丢弃。 |
| 上线后复核 | 新模型服务，旧模型作为影子，对另一批位置测量。默认 $L\ge-2\%$ 时确认保留，退化或证据不足时回退。在相同区域和预算下跳过已明确拒绝或回退的同一模型对。 |

`Rules` 默认每个会话最多使用 8 个配对窗口。试候选前需留出候选验证和上线复核两个窗口的额度。名单用尽、ACK 缺失或复核结束后设置 3 个窗口的冷却间隔。质量告警默认需要连续 2 个坏窗口；`quality_floor` 默认关闭，只有配置该值才会额外测量在役波束，按阈值产生告警。给定示例靠区域和预算变化触发。以上阈值是可修改的实验初值。[会话规则和默认值](../../src/LCMAgent/engine/session.py) · [示例场景](../../src/LCMAgent/configs/bank-replay.json)

## 验证证据来自哪里

1. 回放器根据地块的 `feedback_usable` 与 `ue_indices` 抽取不重叠的有效位置，核对 `association.npz` 的频率网格。每次验证和上线后复核使用新的位置。
2. 模拟器用 `ue.npz` 中的 `tau_ref_s` 撤销保存 CSI 时的参考时延对齐。UE 从带噪频响估计最强时延抽头并按观测 RMS 归一化，同一输入送给新旧 encoder。
3. 基站根据两份报告重建 CSI，为各子载波形成单位范数共轭波束。当前设置在 64 个子载波中每隔 8 个取一个频点，每个频点发 4 个导频符号。链路效用为根据有噪接收估计的频点平均 $\log_2(1+\mathrm{SNR})$。
4. 用 `ue_positions_m` 的平面坐标划分 25 m 空间块，各块先对 UE 求均值，再将新旧值成对重采样 1,000 次。增益取平均效用差除以旧模型平均效用。默认至少需要 8 个 UE 和 4 个块；默认短名单上限为 2 时，区间水平为 $1-0.05/2=97.5\%$。代码分别记录业务反馈、影子反馈和导频符号。[测量与重采样](../../src/LCMAgent/env/measurement.py)

## 运行、读结果和扩展策略

从服务器项目根目录运行。两条命令均使用 Conda `lcm`。若该环境依赖集群共享的 PyTorch 包，先在当前 shell 执行 `export PYTHONPATH="/nfs5/zxd/.envs/lcm-packages/universalnet${PYTHONPATH:+:$PYTHONPATH}"`。回放的输出文件需使用新名称。[命令入口](../../src/LCMAgent/__main__.py)

```bash
BANK=src/UniversalNet/exps/base54-e500-b32-c256-s42-ff256-wu5-lr2e-4-min1e-5-wd0.01
python -m src.LCMAgent bank-list --bank "$BANK"
python -m src.LCMAgent bank-replay --bank "$BANK" \
  --scenario src/LCMAgent/configs/bank-replay.json --output exps/bank-example.json
python -m unittest discover -s src/LCMAgent/tests -t .
```

回放按场景 JSON 的 `segments` 顺序推进。每段指定地块路径、窗口数、单份报告上限和配对报告总上限。相对 CSI 路径以场景 JSON 所在目录为基准。`supported` 可限制双方都已安装的版本；省略时假设整库预装。`ack: false`、`link_bad: true`、`deliver_delayed_report: true` 分别用于回放回执丢失、外部告警和旧报告延迟抵达。

读输出时，先在 `events` 里找 `trigger` 和 `purpose`，确认触发原因及窗口用途。再比较 `active`、`peer`、`decision` 和 `next_active`；`prepare` 表示已提议，实际激活要看下一窗口。用 `gain_low/gain_high`、`paired_users` 和 `spatial_blocks` 复核切换依据。`private_scores[].nmse_linear` 是该窗口在役模型的离线线性误差比，换为 dB 时取 $10\log_{10}$。顶层另存 `profile_versions`、`settings`、`final_active` 和仍待确认的 `pending`。[已核验的窗口记录与结果](../../src/LCMAgent/TEST_RESULTS.md)

CLI 支持默认规则、逐次选择的规则对照、在线 LLM 和离线提议回放。逐次模式让策略在首次验证失败后读取已结算的区间与成本，再决定是否使用剩余探测机会。系统在调用前按位数筛选，收到提议后复核身份与额度，模型激活仍须经过配对验证、ACK 和上线后复核。运行命令和本地配置见[管理器使用说明](../../src/LCMAgent/README.md#使用-llm-选择下一次探测)。[在线适配器](../../src/LCMAgent/policies/llm.py) · [记录与重放](../../src/LCMAgent/policies/transcript.py)
