# LCMAgent · CSI 模型库的生命周期管理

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

## 使用 LLM 选择下一次探测

在本机 `src/LCMAgent/.env` 设置 `base_url`、`api_key` 和 `model`。文件采用 UTF-8 的 `key=value` 格式，支持单引号、双引号和整行注释。可选的 `timeout_seconds` 默认 60 秒；`temperature` 可取 0–2，省略时沿用服务端设置。服务需支持 Chat Completions 和 Bearer 认证。`response_format` 默认取 `json_object`，可改为 `text` 或 `none`；`none` 会省略该请求字段。三种模式均解析 JSON 候选名单。只有域名时自动使用 `/v1/chat/completions`。可通过 `--env-file` 指定其他位置。

```bash
BANK=src/UniversalNet/exps/base54-e500-b32-c256-s42-ff256-wu5-lr2e-4-min1e-5-wd0.01
SCENE=src/LCMAgent/configs/bank-replay.json
python -m src.LCMAgent bank-replay --bank "$BANK" --scenario "$SCENE" \
  --policy llm-live --policy-trace exps/proposals.jsonl --output exps/live.json
python -m src.LCMAgent bank-replay --bank "$BANK" --scenario "$SCENE" \
  --policy llm-replay --policy-trace exps/proposals.jsonl --output exps/offline.json
```

`llm-live` 发送可行候选与最近 8 个已结算配对窗口和最近一次普通服务监测的公开摘要，每次返回一个候选或保持。验证拒绝或证据不足后，在本轮剩余额度内询问另一个候选；配对预算包含上线复核的预留额度。统计区间仍按整轮上限校正。超时、请求错误、无效输出和离线记录未命中分别记入 `policy_calls`。终端和结果中的 `policy_status_counts` 区分有效提议、主动保持与各类故障；模型多给的解释或动作字段均不会执行。在线记录保存公开输入、规范化提议、耗时和服务返回的模型名与 token 数；离线使用同一模型库与场景，按请求内容匹配，不需要凭据。输出和在线记录均使用新文件名。省略在线 `--policy-trace` 时默认写入 `<输出文件名>.llm.jsonl`。`--policy rule-adaptive` 以相同逐次探测机会运行规则策略；默认 `rule` 保持原有一次生成短名单的行为。


## 工具型 Agent 运行时

`rule-agent` 使用确定性规则，`llm-agent-live` 使用 Chat Completions 的原生 `tool_calls`。两者共用候选、证据、Skill、长期记忆查询，以及监测、配对验证和保持工具。无线动作每次单独提交，带 ACK 的上线和复核由 Session 与测量后端结算。CLI 场景可用 `monitor_pilot_budget` 配置独立监测导频额度，默认 4096 个符号。

```bash
python -m src.LCMAgent bank-replay --bank "$BANK" --scenario "$SCENE" \
  --policy llm-agent-live --agent-state exps/agent.sqlite \
  --policy-trace exps/agent-trace.json --output exps/agent-live.json

python -m src.LCMAgent bank-replay --bank "$BANK" --scenario "$SCENE" \
  --policy llm-agent-replay --policy-trace exps/agent-trace.json \
  --output exps/agent-replay.json
```

在线连接沿用 `base_url`、`api_key` 和 `model`，可用 `token_field=max_completion_tokens` 切换输出配额字段。短期证据与子步保存在 SQLite，当前协议状态和完整工具消息组优先占用上下文预算。规程由 `load_skill` 加载，下一个子步生效。中断后复用原 `--agent-state` 并加 `--resume-agent`，输出使用一个新文件。离线模式从轨迹读取冻结 Skill、记忆与模型回复，重新执行查询和无线结算，逐项核对工具和账单。

长期记忆由开发集 Agent 运行离线晋升。命令会先复算指定运行，再按真实地块去重并聚合已结算证据。正式评测仅接收来源与评测地块分离的记忆，在线加载使用 `--memory-snapshot`。

```bash
python -m src.LCMAgent.benchmark promote-memory --plan "$DEV_PLAN" --bank "$BANK" \
  --runs exps/dev-agent.json --out exps/dev-memory.json
```

## 区域 CSI 模型管理 benchmark

从项目根目录运行 `python -m src.LCMAgent.benchmark --help`。一次 `prepare` 为所有策略冻结同一批地块、在线窗口与留出位置。每个策略分别 `run`，收齐在线记录后统一 `score`，再用 `compare` 对同一评分包里的两个策略作配对比较。校准规则阈值使用 `dev` 套件。命令示例、套件定义和评分口径见[实现规格](../../docs/设计草案/Benchmark代码实现.md)。
