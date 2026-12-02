# CSI 压缩反馈区域模型管理 Benchmark 代码实施方案（agy）

本文依据 [CSI压缩反馈区域模型管理Benchmark.md](CSI压缩反馈区域模型管理Benchmark.md) 与现有 `src/LCMAgent` 公共接口，给出可直接编码与本地单测验证的最小侵入式实现方案。

## 1. 设计边界与防泄漏原则

1. **兼容既有接口**：保留 `python -m src.LCMAgent bank-list`、`bank-replay` 及现有全部单元测试不变；对公共层仅做 3 处向后兼容的可选参数扩展，其余逻辑收纳于 `src/LCMAgent/benchmark/`。
2. **公私阶段物理隔离**：
   - **准备阶段（`bm-prepare`）**：只读 `ue.npz`（`ue_indices`、`feedback_usable`、`ue_positions_m`）、`parcel-catalog.json` 与 `20地块连续路线.csv`，**不打开 `csi.npy`、不加载模型权重**，一次冻结全城地块 `A/B/C/D` 划分与各套件题面清单。
   - **在线运行阶段（`bm-run`）**：只把每题/每站的 `A/B/C` 行号传给 `replay()`，`D` 的行号、CSI 及离线参照成绩不进入 `Session`、`ReplayRadio` 或策略上下文。
   - **离线评分阶段（`bm-score`）**：仅在策略配置与在线轨迹全部落盘后，对唯一冻结的 `D`（及在线 `A–C` 实际在役版本）统一做 **64 子载波**逐位置配对评分、敏感性过滤与统计检验。
3. **不覆盖产物**：所有清单、轨迹、评分 JSON/CSV 一律以独占模式（`"x"`）写入，并在元数据中记录输入文件与模型库身份的 SHA-256。

---

## 2. 对公共 `src/LCMAgent` 的 3 处最小兼容扩展

| 文件 | 最小改动 | 兼容性 |
|---|---|---|
| `policies/base.py` | `SelectionContext` 末尾新增默认字段 `active_card: Candidate \| None = None`。 | 旧调用位置参数与测试无需改动。 |
| `engine/session.py` | ① `Session.__init__` 新增关键字参数 `initial_active: str \| None = None`，非空时校验属于 `supported` 且 `max_bits is not None`，直接设为初始 `active`（替代外部 `mock.patch`）；<br>② `_shortlist()` 构造 `SelectionContext` 时由 `self.profiles[self.active]` 填入 `active_card`。 | `initial_active=None` 时与原行为完全一致。 |
| `policies/transcript.py` | ① `LLMPolicy.shortlist()` 在公开 `context` 中增发 `"active_card"` 字典（字段同 `candidates[]`）；<br>② `LLMPolicy.__init__` 新增 `mask_intervals: bool = False`，开启时将公开 `history` 中 `gain_low/gain_high` 置为 `None` 并写入头部签名，支持“遮去已结算测量区间”开发消融。 | 默认 `mask_intervals=False`；公开请求指纹自动包含 `active_card`。 |
| `env/replay.py` | `Segment` 新增可选字段 `window_ue_indices: tuple[tuple[int, ...], ...] \| None = None`。非空时校验 `len == windows`，按给定全局 `ue_indices` 精确定位 `ue.npz` 行号并校验 `feedback_usable`、有限性与段内不重复；为空时仍走原随机置换。 | 旧场景 JSON 无此字段，行为零变化。 |

---

## 3. 新增模块结构与核心接口（`src/LCMAgent/benchmark/`）

```text
src/LCMAgent/benchmark/
  __init__.py
  partition.py   # 25m 空间块、主轴端留出 D、5m/25m 距离过滤与 A-C 抽样
  manifests.py   # 暴露清单门禁、独立60题/9站/20站/开发校准/压力测试清单生成
  policies.py    # 6 种在线对照策略统一工厂（补齐 hold / one-eg / rule-hold）
  runner.py      # 套件执行器、协议正确性审计、开发集阈值校准与 C 精度门禁
  scoring.py     # 64 子载波逐点评分缓存、D 指标、持续部署比特账与地块簇 bootstrap
  cli.py         # bm-prepare / bm-calibrate / bm-run / bm-score 命令入口
```

### 3.1 空间划分与距离过滤（`partition.py`）

- **`partition_parcel(parcel_id, ue_ids, usable, positions_m, *, block_m=25.0, min_blocks=4, min_users=16, buffer_m=5.0, seed=42) -> ParcelSplit`**：
  1. 筛出 `usable` 为真的位置 $P \in \mathbb{R}^{N \times 2}$，计算二维样本协方差并用 `np.linalg.eigh` 取最大特征值对应主轴单位向量 $v$，令 $|v|$ 绝对值较大分量（平手取 $x$）为正以固定方向。
  2. 按 `b = floor(P / 25.0)` 聚合空间块，计算每块中心在 $v$ 上的投影；对 UTF-8 字符串 `f"lcm-bm-v2:{parcel_digits}"` 取 SHA-256，首字节偶取投影较小端、奇取较大端（投影平手按 `(bx, by)` 升序），切出 $n_D = \max(4, \lceil n_{\text{块}}/4 \rceil)$ 块为 `D`（保留块内全部有效点）。
  3. 从剩余块剔除距任一 `D` 点水平欧氏距离 `< 5.0 m` 的点，按 `(-块有效点数, bx, by)` 排序：先依次分给块数 `< 4` 且当前累计点数最少的组（平手按 `A < B < C`），余块再依次分给累计点数最少的组。校验 `A/B/C/D` 均满足 `>= 4 块` 且 `>= 16 点`。
  4. **A/B/C 抽样**：用 `derive_seed(seed, parcel_id, group_idx, "sample", "abc", 0)` 生成 `default_rng`；先把组内各块随机打乱，从前 $\min(n_{\text{组块}}, 16)$ 个不同块中各随机抽 1 点以最大化空间块覆盖，再从该组剩余有效点中无放回补齐至 16 点。
- **`filter_d_25m(d_positions, observed_positions, min_dist_m=25.0) -> np.ndarray`**：返回距已观测在线位置集合（独立题为本块 48 点，连续路线为整条路线全部在线采样点）欧氏距离 `>= 25.0 m` 的布尔掩码。

### 3.2 六种在线策略实现（`policies.py`）

统一通过 `build_policy(kind, *, prior_gain_db=0.5, llm_stream=None, llm_config=None, bank=None, scenario_sig=None, mask_intervals=False) -> tuple[CandidatePolicy, bool]` 返回 `(policy, adaptive)`：

1. **`hold`**：`adaptive=False`，`shortlist` 恒返回 `()`（超预算时由 `Session.begin` 自动切共同 `fallback`）。
2. **`one-eg`**：`adaptive=True`。若 `context.active_card.mode == "eg"`，或 `context.attempt > 1`（本区已试过一次），或 `candidates` 中无 `mode == "eg"`，返回 `()`；否则按 `(val_nmse_db, max_bits, name)` 取最优的 1 个 EG。
3. **`rule`**：`RulePolicy(), adaptive=False`（原固定短名单）。
4. **`rule-adaptive`**：`RulePolicy(), adaptive=True`（原逐次规则，历史对照）。
5. **`rule-hold`（主对手）**：`ThresholdRulePolicy(prior_gain_db), adaptive=True`。
   - 排序复用 `RulePolicy`（先按 `(val_nmse_db, max_bits, name)`，优先覆盖不同骨干，第 1 名即全局最优可行先验 $c^*$）；
   - `context.attempt == 1` 时：要求 `context.active_card is not None`，若 `context.active_card.val_nmse_db - c*.val_nmse_db <= prior_gain_db` 则返回 `()` 保持，否则返回 `(c*.name,)`；
   - `context.attempt > 1`（`probe_followup`）时：取本区最近一条验证记录 `last = context.history[-1]`；若 `last.decision == "reject"` 返回 `()` 停止，若 `last.decision == "inconclusive"` 返回 `(ordered[0].name,)` 试下一可行候选。
6. **`llm-live` / `llm-replay`（含 `llm-blind-intervals` 消融）**：`LLMPolicy(..., mask_intervals=...) , adaptive=True`。主运行配置强校验：`timeout == 60.0`、零重试，记录请求指纹、延迟与 token。

### 3.3 清单生成与套件定义（`manifests.py`）

准备阶段先核对五类地块集合（基础 14 块、旧开发 22 块、主评 20 块、小地块 5 块、`outside-parcels`）两两互斥，随后生成结构化 JSON 清单：

- **`controlled60`（受控归因主表）**：20 主评块 × 3 条件 = 60 题。每题独立 `Session`（`windows=3` 对应 `A/B/C`，`rules.probe_windows=3`，`rules.shortlist=2`，`fallback="csinet_plus-plain-q01"`，统一匿名区号 `"region-1"` 以防跨题区分地块，噪声种子 `seed=42`）。
  - `A`：`initial_active="crnet-plain-q05"`, `cap=9000, pair_cap=18000`；
  - `B`：按 `SHA-256("lcm-bm-B-v1:XXXX")` 升序前 10 块 `csinet_plus-eg-q04`、后 10 块 `crnet-eg-q01`，`cap=9000, pair_cap=18000`；
  - `C`：`initial_active="crnet-plain-q05"`, `cap=2048, pair_cap=4096`；
  - 每题预先按验证先验锁定除 `initial_active` 外的单一直接可行参照 `prior_ref`（满足 `max_bits <= cap` 且 `active_bits + max_bits <= pair_cap` 的最小 `(val_nmse_db, max_bits, name)` 版本）。
- **`route9`（局部连续主对照）**：固定顺序 `0040→0019→0036→0045→0046→0047→0048→0058→0059`（附跨区米数 `[40,80,30,25,25,25,30,25]`），单会话跨 9 站（每站 3 窗 `A/B/C`，匿名区号 `region-1..9`，`fallback="csinet_plus-plain-q01"`）。
  - 两条预算序列：`fixed_wide`（全程 `9000/18000`）与 `tide`（每 3 站一段 `9000/18000 → 2048/4096 → 9000/18000`）；
  - 初始版本：主跑用冻结种子 `derive_seed(42, "route9", 0, "init", "profile", 0)` 从首站可行支持集中抽 1 个版本；另生成 `crnet-plain-q05` 与 `crnet-eg-q01` 两组确定性起点诊断清单；
  - 路线总探测上限 `probe_windows` 作为显式配置项写入清单（默认设 `27` 即不额外制造跨站饥饿，支持指定稀缺总额如 `10` 作配额统筹对照）。
- **`route20_case`（同城 20 站全程案例）**：按协议第 30 行 20 站顺序与跨区米数生成，标注每段 `is_long_jump = (transit_m > 100)`，单会话执行，统计时分列长段与短段后站点行为。
- **`dev_calibration` 与 `stress`（开发校准与四项压力测试）**：
  - 在旧路线 20 块生成相同 A/B/C 三条件用于校准 `rule-hold` 的 `prior_gain_db ∈ {0.0, 0.5, 1.0}` 及检验场景 C 区间精度门槛；
  - 四项独立压力测试：① 开发路线 `9000→2048→9000`；② 固定窗口 `ack=False` 与 `deliver_delayed_report=True`；③ 5 小地块（`0017,0022,0024,0025,0043`）按可用块尽最大努力采样并单列缺少独立 D 的块；④ 开发块 `cap=9000, pair_cap=9000`（验证 `crnet-plain-q05 + eg-q04 = 9595 > 9000` 在调用策略前已被过滤）。

### 3.4 离线 64 子载波评分与统计检验（`scoring.py`）

1. **逐位置单次编码缓存**：
   - 对地块 $p$ 的每个需评模型 $m$，在 `D`（固定噪声键 `derive_seed(seed, p, row, "input", "ue", "D")`，与策略及访问顺序无关）和 `A/B/C`（对齐在线窗口噪声键 `window.index`）上执行与 `ReplayRadio.measure` 完全相同的时延恢复、输入加噪（`0.01`）、最强抽头对齐与编解码，只在内存缓存每位置 `(utility_64, utility_8_diag, error_energy, channel_energy, bits)`。
   - **全频带效用**：$u_i(m) = \frac{1}{64}\sum_{f=0}^{63} \log_2\!\left(1 + \frac{|\sum_{t=1}^{32} h_{i,t,f}\, w_{i,t,f}(m)|^2}{\sigma_p^2}\right)$，其中 $\sigma_p^2 = 0.1$；地块均值为 $U_D(m) = \frac{1}{|D|}\sum_{i\in D} u_i(m)$，频域 NMSE(dB) 由 $\sum_{i\in D}\text{err}_i / \sum_{i\in D}\text{pow}_i$ 取 $10\log_{10}$。
2. **核心指标与协议熔断**：
   - **协议正确性审计（`audit_run`）**：逐窗核查 `max_service_bits <= cap_bits`、`max_pair_bits <= pair_cap_bits`、过期报告丢弃无误接受、无未确认 `pending` 被当作 `final_active`、策略记录中无私有字段。任一失败置 `valid=False` 并中止比较汇总。
   - **独立 60 题**：输出 D 平均效用、相对入区增益、NMSE(dB)、A–C 实际服务效用；D 受损占比（`<0` 及 `<-2%`；`m_out == m_in` 强制按零差）、UE 效用 P5（附 `|D|`）及最差 10% 位置均值；固定参照 `prior_ref` 机会数与错过率、有害上线率、复核回退数；`prior_ref` 零探测预装离线参照得分与 D 全库最大描述上界；A–C 业务/影子 bit、导频符号、D 平均业务 bit/报告、持续部署总开销 $B_{\rm A-C} + N\bar{b}_D$（$N\in\{16,64,256\}$）；LLM 状态分布、token、P50/P95 延迟、同指纹首窗一致率、二次决策表与超时少探单列。
   - **连续路线**：对比各站 `D` 绝对效用与共同固定参照路线（保持首站初始版本，超预算按共同 `fallback` 回退，恢复预算后若固定基线不主动探测则维持回退态——同时补列首站版本在恢复段重新生效的参照值以便透明解读），输出逐站差、全线均值、后 7 站（`≤30 m`）紧邻子链切面、强制降档/确认/回退/短期切回（跨相邻两站切出又切回同一版本）计数，以及相对整线在线点的 25 m 敏感性保留分母与结果。
3. **主判据统计推断**：
   - 以地块为簇对 `LLM` 与 `rule-hold` 做成对重采样（`B=10,000`，固定种子），给出 A、B（分列 EG4 / EG1 各 10 块）、C 及 A/B/C 等权汇总的 95% 百分位区间。
   - 判读规则：效用相对差下界 `> -0.5%` 且每题影子 bit 差上界 `< 0` 记为“研究容忍界内保质降耗”；若双方探测开销同为 0 且效用差区间在 `[-0.5%, +0.5%]` 内，明确记为“零探测下界等价”；其余跨界记“未定”，并附按主导服务扇区与连通簇聚组的描述性结果。

---

## 4. CLI 流程与测试验收计划

```bash
# 1. 只读几何与 ue.npz 生成冻结空间划分与各套件题面清单
python -m src.LCMAgent bm-prepare --data-root "$DATA" --bank "$BANK" --out-dir exps/bm-v1/manifests
# 2. 在旧 20 开发块校准 rule-hold 先验阈值并检查场景 C 精度门槛（不触碰主评块）
python -m src.LCMAgent bm-calibrate --bank "$BANK" --manifest exps/bm-v1/manifests/dev_calibration.json --out exps/bm-v1/calibration.json
# 3. 对冻结清单逐策略运行在线会话（D 不入会话）
python -m src.LCMAgent bm-run --bank "$BANK" --manifest exps/bm-v1/manifests/controlled60.json --policy rule-hold --prior-gain-db 0.5 --out exps/bm-v1/runs/controlled60.rule-hold.json
# 4. 全部策略跑完后统一在 64 子载波上揭盲评分并输出汇总 JSON/CSV/Markdown
python -m src.LCMAgent bm-score --data-root "$DATA" --bank "$BANK" --manifest exps/bm-v1/manifests/controlled60.json --runs-dir exps/bm-v1/runs --out-dir exps/bm-v1/scores
```

- **本地单元测试（`src/LCMAgent/tests/test_benchmark.py`）**：使用合成多地块坐标与模拟模型卡覆盖：① 主轴定向、哈希选端、`<5m`/`>=25m` 过滤与 A–C 互斥块采样；② `active_card` 透传、`initial_active` 激活、`D` 索引零泄漏断言；③ 6 种策略边界行为（`one-eg` 单次上限、`rule-hold` 三分支、`9000/9000` 配对过滤、`mask_intervals` 消融、60s 超时保持）；④ 64 频点效用、零差保持、固定参照机会、协议违规熔断与成对簇 bootstrap。
- **服务器只读对齐断言**：`bm-prepare` 在 20 主评块上产出的 `D/A/B/C` 块数与点数须与科学协议第 72–94 行容量表（`D` 合计 `1,230` 点）逐块一致。

---

## 5. 互审时建议优先统一的 4 个细则

1. **主轴排序的“块中心”口径**：块投影采用“块内有效 UE 坐标均值”还是“25 m 网格几何中心 `(bx + 0.5) * 25.0`”（以逐块对齐协议第 72–94 行 `1,230` 点核查表为准统一）。
2. **`D` 离线评估的固定噪声种子键**：统一 `derive_seed(seed, parcel, row, "input", "ue", "D")` 的第 6 参数命名，确保两套实现算出的逐位置 `U_D` 浮点一致。
3. **`rule-hold` 开发集选参细则**：协议第 128 行 `{0, 0.5, 1.0}` dB 的“距网格最高值不超过 0.5%”按三条件等权汇总还是分条件同时满足（本方案默认输出两套核查表并按主文档最终定稿锁死）。
4. **连续路线固定基线在预算恢复段的动作定义**：`keep-initial` 参照在 `9000→2048→9000` 中经历安全回退至 `fallback` 后，第 7 站恢复 `9000` 时是保持 `fallback`（严格对应 `HoldPolicy` 在 `Session` 下的实际轨迹）还是重置回首站初始版本（建议以 `HoldPolicy` 真实会话轨迹为准）。
