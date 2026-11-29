# LCMAgent · CSI 模型库的确定性生命周期管理

当前模型库有 CsiNet+、CRNet、TransNet 三种骨干，各有 plain 和 EG 两种反馈方式，以及浮点和 1–8 bit 九个档位。每个训练产物各自包含配对的 UE encoder 和基站 decoder。六个浮点版本作为离线参照，其余 48 个量化版本可由规则筛选。

调用关系、场景字段和回放输出见[代码实现说明](../../docs/代码实现/LCMAgent.md)。

## UE 进入新区域后怎样选

| 时机 | 管理动作 | 判据 |
|---|---|---|
| 首次接入 | 使用双方预装的安全档 | 示例为 CsiNet+ plain 1-bit，每份报告 256 bit。安全档也放不下时暂停 AI 反馈并记录窗口。 |
| 换区域、预算变化或连续链路告警 | 保留仍可用的在役模型，选出少量候选 | 限定双方已装版本、服务载荷、两份报告合计载荷。在同一验证集上按 NMSE 排序，优先覆盖不同骨干，默认最多试两个。预算降到在役模型无法满足时先回安全档。 |
| 候选验证 | 同一批 UE 对同一次带噪信道估计分别编码 | 两个版本各解自己的报告。由两个重建波束的带噪导频读数估计效用，按空间块做配对比较。每个候选使用新窗口。 |
| 准备和激活 | 验证通过后签发切换请求 | 请求绑定新旧权重指纹和生效窗口。下一窗口边界收到对应 ACK 才切换。缺 ACK、回执过期或区域变化都使提案失效。 |
| 上线后复核 | 新模型服务，旧模型作为影子对照 | 用另一批 UE 检验非劣性，确认后结束试用。实测退化或证据不足时回到旧版本，经过冷却期才响应下一次质量告警；同一上下文内跳过已经明确拒绝或回退的模型对。 |

固定码长 256 时，plain 每份报告用 $256b$ bit，EG 用 $3+R(256b+15)$ bit。$R$ 是该次报告的簇数，上限为 8。入围用最坏簇数，结算用每个 UE 的实际簇数。例如 2048 bit 的硬上限可容纳 plain 8-bit，EG 1-bit 的最坏情况已达 2171 bit。规则把业务码字、影子码字和下行导频分开计数。报告标识、控制信令和信道编码的开销尚未折算为空口比特。

## 代码与规则参数

- `bank/registry.py` 登记各运行的 `args.json`、`metrics.json`、`best_nmse.pth`，校验配置、网格、验证集来源及权重身份。`bank-list` 会列出完整条目和跳过的目录。排序先验来自生成数据时已按参考时延对齐的验证集；在线时延估计会引入分布差异。测试集 NMSE 只用于事后评价。
- `policies/base.py` 定义 `CandidatePolicy`。策略收到区域、触发原因、在役模型、反馈上限和可行模型卡，并返回优先验证的模型名元组，或返回空元组继续服务。`policies/rule.py` 实现当前确定性排序。
- `engine/session.py` 中的 `Session.begin` 接收区域、预算和回执，给出在役版本、影子版本及目的。`Session.finish` 只接收绑定本窗口的验证证据。入口可由回放器或其他实现了相同观测接口的环境驱动。
- `env/replay.py` 调用 UniversalNet 的 `FeedbackModel` 分别模拟 UE 和基站，`env/measurement.py` 实现波束、导频和空间块配对区间。每份报告核对模型版本和窗口。模拟器用 sidecar 撤销数据生成时的参考时延对齐，UE 从带噪频响估计最强时延抽头，并用观测 RMS 归一化。策略只看公开事件，准确 CSI 计算的 NMSE 单独保存在 `private_scores`。
- `configs/bank-replay.json` 是两个地块的可执行示例。相对 CSI 路径以配置文件所在目录为基准。`supported` 可指定 UE 和基站均已安装的版本，省略时假设整个库预装。`ack: false` 可模拟该段回执丢失，`link_bad: true` 可重放外部链路告警。
- UE 与基站分别加载模型。`deliver_delayed_report: true` 可向当前解码器递交上一窗口已发送的业务报告，过期报告在解码前丢弃，并记录丢弃数量。

默认验证至少需要 8 名 UE、4 个 25 米空间块。先对每个块内的 UE 取均值，再对块成对重采样。效用取导频估计的平均 $\log_2(1+\mathrm{SNR})$，增益取新旧效用之差除以旧效用。候选验证要求区间下界大于 2%，上线复核要求下界至少为 −2%。区间水平随短名单大小调整。连续两个坏窗口可触发复查，冷却期为三个窗口。每个会话默认最多花八个配对窗口，每次候选验证都预留一次上线后复核的额度。`rules.quality_floor` 可启用额外的在役波束导频监测，低于阈值的实测结果用于下一窗口，并单列监测导频成本。以上都是可配置的实验初值，仍需在开发地块标定。

## 接入其他策略

在 `policies/` 实现 `shortlist(context, candidates)`，通过 `Session(..., policy=adapter)` 或 `replay(..., policy=adapter)` 注入即可。CLI 默认使用 `RulePolicy`。模型权重、原始 CSI、私有评分和可写会话状态均由对应模块持有。执行层会检查提议是否越界、重复或超过短名单上限。策略超时则继续在役服务。合法提议也必须经过配对验证、ACK 和上线后复核。可运行的策略替换测试见 [test_policy.py](tests/test_policy.py)。

`rules.selection` 决定候选循环。默认 `queue` 保持原行为：一次取得至多 `shortlist` 个候选并依次验证。`requery` 每次触发至多试 `shortlist` 个候选，每次只向策略要一个；候选被拒或证据不足且额度未用完时，下一窗口带着已结算的公开历史重新询问，并排除本轮试过的候选。两种循环的统计门槛和区间水平相同，上线复核始终优先。策略可见的历史是 `Outcome` 记录：窗口、区域、目的、在役与影子版本、判定、配对 UE 数和效用增益区间，不含 UE 行号、位置或私有 NMSE。

### LLM 候选策略

[`policies/llm.py`](policies/llm.py) 用标准库调用 OpenAI 兼容的 `/chat/completions`，回复须为 `{"candidates": [...], "rationale": "..."}`。端点配置写在本目录的 `.env`（已被 git 忽略），使用小写键 `base_url`、`api_key`、`model`。密钥只进请求头，不写入录制、日志或回放结果。提示中的区域名按出现顺序匿名为 `R1`、`R2` 等。超时、HTTP 错误、无法解析的回复和录制缺失都记为 `policy_<原因>` 并继续在役服务，不消耗探测额度。合法 JSON 但越界、重复或超长的提议仍由 `Session` 拒为 `invalid_proposal`。

```bash
# 在线调用并录制（录制文件必须是新文件）；LLM 默认使用 requery 循环
python -m src.LCMAgent bank-replay --bank "$BANK" --scenario src/LCMAgent/configs/bank-replay.json \
  --policy llm-live --llm-record exps/llm-calls.jsonl --output exps/bank-llm-live.json
# 只读录制、不联网复现；请求或上下文不同即视为缺失
python -m src.LCMAgent bank-replay --bank "$BANK" --scenario src/LCMAgent/configs/bank-replay.json \
  --policy llm-replay --llm-record exps/llm-calls.jsonl --output exps/bank-llm-replay.json
```

录制按请求内容（提示版本、模型名、匿名化上下文、候选和历史）取哈希作为键，同一键按录制顺序依次取用。回放结果的 `settings.policy` 记录策略名、模型、提示版本、录制文件哈希和缺失次数。规则策略与 LLM 比较时，应在同一场景、种子和 `--selection requery` 下运行。

## 运行

在包含训练产物和地块数据的仓库根目录执行，Python 环境为 `lcm`。命令行固定使用 CPU 两线程，复现实验时应保持相同的线程数。输出文件名须未被使用。

```bash
BANK=src/UniversalNet/exps/base54-e500-b32-c256-s42-ff256-wu5-lr2e-4-min1e-5-wd0.01
python -m src.LCMAgent bank-list --bank "$BANK"
python -m src.LCMAgent bank-replay --bank "$BANK" \
  --scenario src/LCMAgent/configs/bank-replay.json --output exps/bank-example.json
python -m unittest discover -s src/LCMAgent/tests -t .
```

回放中每个服务窗口使用同地块内一批互不重复的 UE 位置，模拟共享本地配置的一组 UE。它可以检验地块变化、配对测量、预算收紧和回退。单个 UE 的连续移动轨迹、绝对路径损耗、模型下载、无线控制面重传和上行误码均需其他数据或协议模型。当前握手在进程内模拟。正式比较应先在开发地块固定阈值，再在独立地块用相同窗口、噪声和预算对照固定安全档、仅按预算选模、完整规则，分别统计效用、私有 NMSE、开销、切换和错误回退。
