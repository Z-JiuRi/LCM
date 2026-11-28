# 城市静态 CSI：来源可追溯的 Sionna 生成流程

更新：2026-10-27。本项目实现，不是 DeepMIMO 官方脚本，也不宣称与 InSite 等价或全城收敛。沿用现有合成城市几何/材料；本轮完成物理基带、索引拓扑、配置来源、轻量回归和本机有限真实 RT smoke。

## 1. 默认行为已改变

| 维度 | 当前默认 | 说明 |
|---|---|---|
| 传播配置 | `--propagation-profile source-informed` | 参考原始资料的统一项目策略，不是逐来源切换求解规则 |
| 载频 | 3.5 GHz | 来源共同载频 |
| 深度 | 7 | 统一候选策略，不是所有选中来源的最大值，不等于严格R≤6、D≤1 |
| LOS / 镜面反射 | 开 | 由遮挡和路径搜索决定结果 |
| 绕射 / 漫散射 | 开 / 开 | 绕射有拓扑门槛；散射保留材料模型差异 |
| 自由边缘绕射 / 透射 | 关 / 关 | 当前地形分组存在假自由边；全部36原来源均关闭透射 |
| 地形散射 | `off` | S=0的显式适配；与原后端全局开关并非严格等价 |
| 路径系数 | `physical-baseband` | 调用 `paths.cir(normalize_delays=False,num_time_steps=1)` |
| 频点 | `centered` | 默认[-10 MHz,9.6875 MHz]的64个频偏，间隔312.5 kHz |
| 幅度缩放 / 延迟窗 | `unit` / `none` | 不除sqrt(N)，不裁剪绝对时延 |
| 天线 | 1×32水平ULA，0.5λ、V极化 | TX tr38901、RX isotropic；这是任务配置，不是来源原天线 |
| 搜索预算 | 100000 samples/source，候选容量200000 | 可配置启发式，未证明收敛，不能等同原InSite射线数 |
| RT分批 | 32 RX | 固定每源预算，不按RX数乘除；换批大小可能改变候选竞争 |

**旧数据与新数据不能无标记混训练。**恢复旧的传播/信道表示需显式指定四个独立选项和legacy传播配置：

```sh
--propagation-profile legacy --coefficient-mode raw-passband \
--convention deepmimo --normalization ofdm --delay-window fft
```

这恢复旧的配置定义，但新索引网格及显式法向加载仍可能改变RT结果；不承诺旧文件逐字节复现。

## 2. 文件职责与来源

- [city_geometry.py](<city_geometry.py>)：CPU几何/UE导出。v2 manifest记录共享边、材料、来源、拓扑诊断和频率警告。
- [propagation_profiles.py](<propagation_profiles.py>)：只读取当前几何实际使用的来源参数，保留标准字段、raw字段、冲突和未知值；不把所有下载场景偷偷算作当前来源。
- [generate_city_csi.py](<generate_city_csi.py>)：真实RT、路径导出、CFR、服务选择及学习预处理。
- [smoke_city_csi.py](<smoke_city_csi.py>)：必须显式运行的有限真实RT smoke；最多16 UE、2扇区、5000 samples/source。

原资料位于[DeepMIMO数据](<../../data/deepmimo/>)，信道公式和转换规范参考[官方源码](<../../reference/DeepMIMO-v4/>)。原版36来源全是InSite。来源参数不是新城市的测量真值，也不提供Sionna等价射线预算。

当前1km实际使用30个来源，ASU不在其中，其原始深度为4/5/6；统一深度7是参考全来源范围选择的项目策略，**不是错误宣称当前30个来源中有depth7**。原全局漫散射开关与材料局部模型分别记录：统一开启全局散射是适配假设；`scattering_model=none`在材料映射中仍将S置0。

## 3. 几何与材料策略

建筑在每个实例内按精确坐标建立索引，材质分组保持逐面归属；不同建筑实例即使坐标重合也不焊接。源坐标/绕序保留，只省略世界z=0共面的建筑底面。生成器显式以 `flip_normals=False, face_normals=True` 加载OBJ，再使用 `SceneObject(mi_mesh=...,remove_duplicate_vertices=False)`，避免文件加载助手默认翻法向或全局去重。

拓扑诊断包括：共享边、内部三角化边、边界、非流形、绕序冲突、跨材料/分组的共面和非共面边。绕射请求默认必须通过相关门槛；`--allow-unverified-topology`仅为显式诊断覆盖，会留下记录，不是认证。

本次1km建筑为6940顶点、9080三角形，0非流形/绕序冲突/跨材料楔边。普通绕射检查通过；地形有1476条因材料/角色分组断开的共面接缝，**自由边缘绕射检查不通过**，防止将其当作真实屏障边。

地形保留15个面积≤1e-6平方米的极细源三角形，其中8个源法向向下；直接翻转会破坏共享边绕序。它们被记录而非自动删掉/移动。后端float32可改变这些细片的数值方向，因此当前几何不是完整的数值稳健性/外法向认证。未来需对这些退化近邻做受控修复和差异验证。

材料保留原始记录，严格检查模型和参数，directive使用alpha_r，none显式关闭；不伪造材料频率换算。生成报告比较实际载频与材料参考频率。道路参考1GHz而运行3.5GHz时会警告，原参数保留。`--terrain-scattering off`通过S=0关闭地形漫散射并将能量返回镜面，属于明确近似；`source-material`保留来源系数。树木仍只排除UE点，**不参与传播**。

## 4. 明确的信道契约

四个选项互相独立：

- `--coefficient-mode physical-baseband|raw-passband`：系数语义。
- `--convention centered|deepmimo`：仅频点；后者为0,16,...,1008非负FFT索引对应频偏。
- `--normalization unit|ofdm`：单位信道或1/sqrt(N)。
- `--delay-window none|fft`：保留全部时延或仅在CFR中裁剪tau≥N/B，原始路径仍保存。

默认物理基带：

$$
H_{r,m}(\nu_k)=\sum_p a^{\mathrm{BB}}_{r,m,p}\exp(-j2\pi\nu_k\tau_p).
$$

CIR提供载波相位，频偏指数提供基带频率响应，两者组合不是重复计算。阵列/方向图响应已在系数中，不额外重复套阵列因子。逐128路径分块计算，在complex128中累加，最后转complex64。

`--check-native-cfr`可将输出与同一份Paths的原生CFR对照；要求物理基带且无延迟窗。默认NMSE容差1e-6，仅用于有限检查；原生频点矩阵会增加显存开销，不建议全城无条件开启。此对照不是独立RT求解器验证。

## 5. 使用命令

从仓库根执行，使用Conda `lcm`。不覆盖已有目录。

```sh
conda activate lcm
# 纯CPU导出，不RT；输出须不存在。
python scripts/CSI-generate/city_geometry.py --output data/csi/city-1km-geometry-new

# 只核对输入、拓扑/来源和容量，不导入RT、不创建结果。
python scripts/CSI-generate/generate_city_csi.py \
  --geometry data/csi/city-1km-geometry-new --dry-run

# 显式有限真实RT：自由空间解析检查 + 8UE×2扇区，非全城。
python scripts/CSI-generate/smoke_city_csi.py \
  --geometry data/csi/city-1km-geometry-new \
  --output data/csi/smoke-new --ues 8 --sectors 2 --samples 2000

# 全部CPU合成/mock/来源/拓扑测试，不运行真实RT。
python -B -m unittest discover -s scripts/CSI-generate -p 'test_*.py' -v
```

`--dry-run`仍需要有效几何输入；缺文件不是检查成功。旧manifest未声明来源或未做拓扑检查应重新导出。生产运行去掉dry-run即会RT，不会自动替用户判断GPU空闲。

### 4090 容器四卡启动脚本

新增入口（2026-10-28），使用服务器上已准备好的 Conda `lcm` 与其激活钩子，不自动安装环境、不自动重导出输入：

| 脚本 | 行为 |
|---|---|
| [prepare_1km.sh](<prepare_1km.sh>) | 显式CPU导出几何/UE/地块manifest；不运行RT，不覆盖目录，不恢复旧CSI结果。 |
| [check_1km.sh](<check_1km.sh>) | 完整输入 dry-run、磁盘预检、逐卡微型 OptiX/API 检查；不调用 RT 求解器。 |
| [preflight_1km.sh](<preflight_1km.sh>) | 显式真实 RT，128 UE × 前4扇区，使用全量搜索预算；不是之前8UE低预算smoke。 |
| [run_1km_full.sh](<run_1km_full.sh>) | 全部UE、全部扇区，默认按扇区调度；必须显式 `--yes`；不自动续跑。 |
| [run_1km_batch.sh](<run_1km_batch.sh>) | 全部UE/扇区按原UE批次细分任务，默认每卡6进程共24进程；须`--yes`，也可`--dry-run`。 |
| [csi_1km_common.sh](<csi_1km_common.sh>) | 共用参数、日志和检查实现，不单独执行。 |

在4090服务器上，从仓库根执行：

```bash
source /opt/conda/etc/profile.d/conda.sh
conda activate /nfs5/zxd/.envs/miniconda3/envs/lcm

# 仅首次或清理data/csi后缺少输入时执行；CPU导出，不RT。
bash scripts/CSI-generate/prepare_1km.sh
bash scripts/CSI-generate/check_1km.sh
bash scripts/CSI-generate/preflight_1km.sh --dry-run  # 只检查，不RT
# 以下需要明确决定启动实际计算：
bash scripts/CSI-generate/preflight_1km.sh

tmux new -s csi-1km
# 新tmux终端内再次激活上面的lcm，再运行：
bash scripts/CSI-generate/run_1km_full.sh --yes
# Ctrl+B，然后D离开；tmux attach -t csi-1km重新进入。
```

默认输入为 `data/csi/city-1km-geometry`；清空`data/csi/`会同时删除必要的输入，不只是删除CSI结果。缺失时启动脚本会给出明确准备命令，而不会自动恢复或生成。显式运行prepare会从当前原始场景重新导出（不同平台/GEOS的三角化不保证与历史OBJ逐字节一致），只创建必要输入，不恢复已删除的旧结果。脚本依据自身路径推导仓库根，不依赖当前目录；`--output` 和 `CSI_GEOMETRY` 的相对路径按调用工作目录解释。`--output PATH` 可选，默认生成不重复的仓库级 `data/csi/` 输出；日志位于相邻的 `PATH.logs/`，记录命令、pip freeze、运行日志和退出码，不覆盖已有输出/日志。pip freeze不包含私有Dr.Jit补丁，不能单独复现修复后的环境。

默认chunk32、每源100000 samples、候选容量200000、深度7；不启用额外native CFR对照。4090全量入口经2026-10-28短轮实测后默认`CSI_WORKERS_PER_GPU=5`，四卡最多并行18个独立扇区进程（5/5/4/4）；通用Python生成器及其他入口仍默认1。调度只改变并发，不改变每扇区seed/搜索选项。可用环境变量覆盖：`CSI_GPUS="0 1 2 3"`（或四个UUID）、`CSI_CHUNK`、`CSI_SAMPLES`、`CSI_MAX_PATHS`、`CSI_DISK_RESERVE_GIB`（默认100）、`CSI_WORKERS_PER_GPU`、`CSI_RAW_COMPRESSION`（compressed/stored，默认compressed）、`CSI_FLUSH_BATCHES`（默认8）。可选`CSI_TASK_GRANULARITY=sector|batch`（通用生成器和原全量入口默认sector），或直接使用批次入口。共享GPU时不支持`--cpu-sets`，`--workers`仍须1；sector模式进程数量以扇区数量为上限，batch模式以原UE批次数×扇区数为上限。每个进程独立场景/上下文，显存随并发增加。未指定CSI_GPUS时优先使用继承的CUDA_VISIBLE_DEVICES，否则0/1/2/3；必须正好四个、且满足生成器的分配约束。示例：

```bash
CSI_CHUNK=16 bash scripts/CSI-generate/preflight_1km.sh \
  --output data/csi/preflight-chunk16-new
```

**短轮调优不代表完整全城已验证或全局最优。**2026-10-28在全UE网格/默认搜索预算上进行了约1分钟一轮的真实RT对照，chunk32/每卡1进程两次约383–413链路/秒，每卡5进程两次约1308–1438链路/秒；显存采样最大约14.7GB/卡。GPU占用未达100%，但增大chunk、BLAS线程或关闭压缩未带来更好的稳定吞吐，因此不以占用率为优化目标。不同并发度同时处理的扇区集合不同，速度比是短轮作业吞吐，不是等工作量/完整全城加速认证；缓存与位置影响也存在。调优日志保留在服务器`data/csi/tuning-4090-20261028-01/`，其主动中断的partial-data不得当作完整数据或断点继续。另完成了128UE×全18扇区、18进程的真实RT端到端验证，75,145条有效路径、128可用反馈，独立路径重建CFR最大NMSE约7.97e-16；这仍不是完整29,726UE全城认证。128UE预跑用于测量更高预算的显存、耗时和路径文件增长；它默认仍只跑前4扇区，不等于18进程压力测试。chunk变化可能改变候选竞争。磁盘reserve只是启动时门槛，不会在运行中保护100GiB底线，也不包含未知原始路径。逐卡检查只证明小型内核/API可用，不证明生产显存足够；打印GPU进程供人工确认，不擅自终止或抢占其他任务。需要常驻请自行使用tmux，脚本不后台脱离。

### UE批次级并行（2026-10-28）

新增`--task-granularity batch`：保持原chunk边界、每扇区seed和每次搜索预算，把独立UE批次分配给常驻GPU进程；同一扇区不再局限一个进程串行处理。各任务只写不重叠的CSI行和唯一NPZ，父进程检查所有批次完整后才统一生成统计、哈希、元数据和服务关联。乱序批次进度是累计成功处理UE数，不是最远UE索引。metadata保留每批执行进程及worker_executions；`seconds`是共享调度耗时，各阶段是重叠进程wall时间之和，不能当作纯GPU耗时。

batch模式使用同步NPZ保存，跨进程提供重叠；`--async-write`与`--flush-batches`只对sector模式生效。batch最终统一flush/hash，没有断点续跑、崩溃恢复或多主机NFS并发写保证。输入在运行期间必须保持不变。日志/输出目录规则不变。

```bash
# 较保守的批次模式：24进程，保持chunk32/原搜索预算
bash scripts/CSI-generate/run_1km_batch.sh --yes \
  --output data/csi/city-1km-batch-new
# 较激进的28进程：每卡约20.5GB采样显存，更小的峰值余量
CSI_WORKERS_PER_GPU=7 bash scripts/CSI-generate/run_1km_batch.sh --yes \
  --output data/csi/city-1km-batch28-new
# 回退原调度
CSI_TASK_GRANULARITY=sector CSI_WORKERS_PER_GPU=5 \
  bash scripts/CSI-generate/run_1km_full.sh --yes
```

新旧真实128UE×18扇区对照通过，24个批次工作进程完成75,145条有效路径；保存CFR NMSE为0，规范排序路径/功率/关联/地块输出在容差内一致，75项CPU/mock测试通过。30秒同窗口复测：原18进程sector约1504–1525链路/秒，batch24约1568–1571（均值约+3.6%），batch28约1752–1768（约+16.2%）；显存采样最大分别约17.6/20.5GB每卡，后者余量更小。不压缩保存和双线程均未优于对应压缩单线程档。含启动的30秒总进度波动较大，不承诺整城同比加速。30秒配置对照与复测记录在服务器`data/csi/tuning-4090-batch-20261028-01/`，短轮不能证明完整全城显存峰值/吞吐/搜索收敛。保留原全量入口默认，避免将更激进的显存配置静默应用到已有使用方式。

## 6. 输出、关联和训练预处理

```text
report.json                   schema_version=3、来源证据、适配策略、实际地块、状态、容量与限制
ue_positions.npy              [U,3]实际本次位置
source_ue_indices.npy          回指完整UE网格
raw/sector-000/metadata.json   solver kwargs、版本、seed、耗时、逐批诊断与CFR检查
raw/sector-000/paths-*.npz     raw passband + channel_coefficients、coefficient_mode、绝对时延
                              mask、角度、交互类型及坐标
raw/sector-000/csi.npy         [U,1,32,64] complex64
raw/sector-000/link_stats.npz  路径功率、显著径时延、路径数/延迟窗裁剪
sector_scores.npy             [sector,U] float64磁盘映射
serving_csi.npy                [U,1,32,64]服务信道
association.npz               关联、尺度、有效性、parcel_index和分数兼容字段
parcels/parcel-XXXX/csi.npy   每个实际地块全部UE的[U_parcel,2,32,64]；无效UE为显式零占位
parcels/parcel-XXXX/ue.npz   全部UE坐标、路径状态、服务扇区、RMS和源索引
parcels/parcel-XXXX/metadata.json  地块角色、数量、可用数量、哈希
parcel-catalog.json           实际地块与outside-parcels分组规则；不再生成train/val/test

```

按天线平均逐径功率和×TX功率选择服务扇区，不是相干波束赋形增益或SINR。等分保留首扇区。首条最强路径25dB以内显著径为tau_ref，频域时延对齐后做RMS归一化；保存旁信息可逆。按源场景真实地块多边形保存，不再随机/空间块8:1:1。地块边界用covers，重叠或边界并列按原数组较小索引归属。道路、公园等不在任何地块内的UE保留在outside-parcels，不强行归最近地块、不丢弃。所有UE均有行；无效CSI为零占位，必须用feedback_usable判定，不能当作物理零信道。无路径表示“本预算没找到”，不等于物理遮蔽。

逐批诊断记录有效路径数、非零交互码统计、平均RMS时延扩展和最终路径数/容量比；**不据此声称看到了内部候选占用或不存在截断**，candidate_saturation明确为unknown。

### 已生成结果的地块重导出（不重跑RT）

[export_parcels.py](<export_parcels.py>)只读取已完成的逐扇区CFR和统计，写入新的地块数据目录；原始路径不复制、不修改，来源目录必须保留。旧几何manifest没有内嵌地块时，会核对原始场景哈希后读取真实地块。

```sh
python scripts/CSI-generate/export_parcels.py \
  --source data/csi/smoke-source-informed-final/city \
  --output data/csi/parcel-export-new
```

实际1km地图61地块、29726UE；15803UE在地块内，13923UE在地块外。`parcels/`中包括61地块目录和一个outside-parcels目录；空地块也保留空数组与元数据。每个地块保存全部UE，不能把零占位的无效行当成可训练信道。

## 7. 性能与验证边界

1 km 场景有 18 个扇区和 29,726 个候选位置，地块分组只改变输出组织。评估运行时间需记录实际硬件、搜索预算、每批 RX 数、并发进程、求解耗时和写盘耗时。按目标机器的可用 GPU、显存及输出盘余量设置并发；4 km 仅全扇区 CFR 约需 1.45 TiB，原始路径另计。启动入口与预检条件见上文「4090 容器四卡启动脚本」。

2026-10-27 的记录中，71 项 CPU合成/mock/拓扑/来源/地块/RT可视化接口测试通过。当时在 Sionna RT2.2.0/Mitsuba3.9.1/Metal 已完成实际小规模RT：

- 10/20m自由空间Friis幅度、时延及载波相位公式检查通过。
- 完整1km几何、8UE×2扇区、每批2UE、深度7、2000 samples/source、容量20000，绕射与漫散射开启，透射/自由边缘关闭。
- 端到端生成4个有效反馈样本；其余4UE只是本次低预算未找到路径。
- 同路径物理CFR与Sionna原生CFR对照通过；这不是搜索收敛或全城覆盖验证。

结果汇总见[真实smoke摘要](<../../data/csi/smoke-source-informed-final/smoke-summary.json>)。本次没有跑全城，没有改服务器环境；仍有Sionna一次绕射/无散射-绕射混合路径、薄板透射近似、植被缺失、synthetic-array近场假设、地形细片/材料参考频率等边界。

## 历史数据与几何检查

2026-11-05 的检查针对原 WirelessTrust 工作树。该次完整 CSI 测试运行 66 项，54 项通过，12 项报错（11 项缺 Shapely，1 项缺 Windows 符号链接权限）。几何 dry-run 在拓扑检查停止。547 项数据检查通过，逐路径 CFR 重建 NMSE 约为 6.1–7.0 × 10⁻¹⁶，反映了已存数据的数值一致性。

- 374个数据文件（145JSON、3gzip、80NPY、83NPZ、33OBJ、30MAT）全解析，NumPy `allow_pickle=False`，全部有限性/索引/来源检查；MAT用完整v5 tag/zlib/数值读取，非只看magic。原始数据全hash不变。
- 三城29,726/114,688/449,988是候选位置。本地只有同一8UE×2扇区RT、25条有效路径、**4个有效独立UE**；parcels/旧train3-test1-val0为副本，不加样本。正式split下Train1/Val1，其余无有效样本，不能统计训练/管理收益。
- **1km地形5个细三角形float64转float32后法向z实际翻号**，源地形4km也有薄片/向下片；未改原网格或虚称修复。后端普通绕射开关不等于float32稳健，正式重生成前必须独立诊断/受控修复并版本化。
- 原始36套源objects存在27,497个少于3顶点条目、4,564个重复面；索引/材料可读不等于可直接当闭合三角mesh。不能批量删原源文件。
- 历史smoke记录的geometry manifest文件哈希与现文件不等，但内嵌JSON逐字段相等、相关UE/mesh等hash相符：是字节级来源快照缺口，不能改旧报告“补正确hash”或指控几何必坏。
- 导出报告保留旧绝对路径，搬目录/跨机可能失效。默认geometry路径当前不存在，需显式指向实际`city-1km-geometry-v2-final`，未擅改默认。四GPU shell是Linux入口且缺预检超时保护，不是Windows本机就绪命令。
- 当次未重连服务器核对29,712个有效位置。后续服务器批次与划分见[地块数据说明](../../docs/设计草案/地块实验/01_数据是什么与怎么获取.md)。旧clean时延/RMS派生数组不能直接用于在线噪声实验，实验设计已要求物理H先造观测。
