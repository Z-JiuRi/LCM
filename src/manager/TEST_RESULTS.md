# manager测试记录

> 本页 2026-11-06 首版记录写于包名还叫 `RuleManager` 时，命令里的 `src.RuleManager` 现在对应 `src.manager`，旧版平铺配置需要先用 `migrate-config` 转换。重构后的回归记录见文末。

2026-11-06，vipa-106，现有PyTorch2.6环境，CPU2线程，CUDA不可见。未安装环境、未占GPU、未启动完整训练或LLM。

## 自动测试

最终服务器回归：**62项全部通过，11.424秒**。覆盖：

- 数据清单/角色/索引hash、用户不足、分组采样、重复验证禁止、内存映射关闭。
- 观测变换可逆、测量尺度、不同来源/用途随机数、跨策略可配对、共享偏差、独立接收探测。
- 标签配对、复测替换、权重、过期/非有限标签。
- 原UniversalNet工厂导入、严格checkpoint加载、encoder参数及BN缓冲冻结、活动模型不被原地修改、真实候选步数。
- 两域验证、配对bootstrap、缺失/不确定/拒绝、噪声范围、候选版本绑定。
- 96条探测上限、原子结算、非法请求计费、请求重放、重复候选验证防护、变更模型不能上线。
- 实际权重切换、下一窗口探测、回退；此分支使用明确的单测批准凭据，**不是把真实数据验证结果伪造为通过**。
- 私有准确分数不进入公共规则观测，参考缺失正确失败，固定保留模型无更新。
- 配置类型/范围、非法布尔/seed、原子JSON写失败恢复、经验校准不足及伪造validated状态拒绝。

初次测试发现并修复了Windows mmap清理、两处集成测试对象字段不匹配；后续审查补上了预算预留、原子结算、实际权重hash校验和非法请求计费。历史失败日志保留在运行记录中，不当成首次全绿。

## 真实CSI端到端

服务器路径：

```text
/nfs5/zxd/Huawei/WirelessTrust-runs/rules-real-smoke-20261106/
```

执行链：

1. `prepare`：从基础Train抽16用户、基础Select抽8用户、开发0002服务片抽8用户，生成.pt、用户清单、模型表示说明。
2. 调用原UniversalNet `train.sh`：FFN128小模型、1轮4次优化；原模块目录和源码未修改。
3. `register-base`：验证实际张量hash、args、checkpoint和预处理，登记smoke-only权重。
4. `run --run-id smoke-final`：实际普通观测、8条训练参考＋8条独立审计参考、1个候选decoder、2步真实更新、两域各2用户×2波束＝8条探测。
5. 候选结果为 **fail**，规则保持base，继续4个服务窗口，无强行上线。

最终真实smoke费用：references16、probes8、candidates1、steps2、calls5；管理工具耗时约1.55秒。无API/token费用。目标/保留服务相对base收益均0，因为没有切换；不能用“0坏上线”声称安全提升。

详细产物：`smoke-final/config.json`、`rows.json`、`public/events.jsonl`、`receipts.jsonl`、`monitor.jsonl`、`private/scores.jsonl`、`candidates/`、`summary.json`。初轮`smoke/`也保留，未覆盖。base权重在`smoke-prepared/runs/base/`。

## 真实离线校准入口

`calibrate --run-id calibration-final`实际完成8个开发审计用户、20次独立噪声配对探测，输出`thresholds-empirical.json`。原始准确参考只在`calibration-final/private/calibration_samples.json`。

结果：单地块、8用户、20次重复；8用户组unknown率95%，4用户组因低于最小样本数全部unknown。充分性条件不满足，返回 **not_validated**。这证明程序没有把小样本诊断伪装成正式安全证书；最终模式应拒绝该校准。

## 与完整研究实验的区别

这只是代码实现/真实数据流程检查，不是完整模型训练或管理收益比较。连续码字/浮点尺度、单进程权限隔离、静态服务序列、经验bootstrap等限制见[README](README.md)。开发/最终模式还需要经过评审的基础模型和冻结校准，不应手改状态以绕过验收。

## 重构后回归（2026-11-06，`src/RuleManager` → `src/manager`）

环境：vipa-106，PyTorch 2.6，CPU，CUDA 不可见。没有任何需要 GPU 的步骤，也没有占用 GPU。

**自动测试：70 项全部通过**（原 62 项，加上状态机 2 项、P5 边界 3+2 项、配置迁移 1 项）；`src/data` 地块检查 4 项通过。命令：

```bash
CUDA_VISIBLE_DEVICES='' OMP_NUM_THREADS=2 /nfs5/zxd/.envs/miniconda3/envs/torch/bin/python -B \
  -m unittest discover -s src/manager/tests -t .
```

**真实数据逐位对比**：基线与比对工具在

```text
/nfs5/zxd/Huawei/WirelessTrust-runs/refactor-baseline-20261106/
  tools/        make_configs.py、run_baseline.sh、compare_runs.py
  legacy*/      旧代码（src.RuleManager）基线，连跑 3 次互相完全一致
  p1 p4 p5 p7 final/   各阶段新代码的输出
  old-2threads/ 最初的 2 线程尝试（发现多线程浮点抖动，弃用）
```

基线共 11 组，都基于 0002 地块的 smoke 权重，并设为单线程：rule、fixed_workflow、keep_base、label_noise、pollution、unavailable、shared_bias、calibrate、带冻结阈值运行、prepare、summarize。比对内容包括事件、回执、监测、私有评分、候选权重张量、阈值文件和 prepare 张量。比对时忽略三项：耗时、候选 uuid，以及由 uuid 派生的 report_id。

P1、P4、P5、P7 以及最终版本与基线逐项一致，唯一差异是 `train_base.sh` 里的仓库路径。

注意：用 2 线程跑时，同一份旧代码在 shared_bias 场景下两次运行的候选权重就有约 1e-7 的浮点差异，所以基线改用单线程。

**P5 新行为的真实数据检查**：

- 旧平铺配置被拒绝，返回码 2，并提示 `migrate-config`。
- 在 smoke 中设 `event.start_window=2`、`pollution_fraction=1`：审计判为冲突（valid 0/8），通过 `subset_input` 复测 8 个用户（参考标签共 24 条，调用 6 次），之后训练、验证，结果为 fail，保持 base。旧代码的事件起点写死为 11，在 4 窗口的 smoke 里这条路径永远触发不了。

## 结果目录统一到 exps/（2026-11-06）

每条命令的全部结果都改为写到 `<仓库根>/exps/<实验名>/`，由 `--exp-name` 指定，不覆盖已有目录。同时新增了以下功能：

- 配置项 `paths.base_exp` / `paths.calibration_exp`，按实验名引用基础模型和冻结阈值。
- 命令行 `--set 字段=值`，临时覆盖配置字段。
- 命令 `accept-base`，用于人工验收基础模型。
- 脚本 [当前开发矩阵脚本](scripts/dev_matrix.sh)，跑开发对照矩阵。

自动测试：**78 项全部通过**。新增 8 项：实验名展开与冲突、覆盖解析、运行目录不可覆盖、calibrate/summarize 写入实验目录、train_base.sh 可覆盖参数、accept-base 规则。

服务器真实数据检查（临时工作区，数据通过符号链接接入）：

- smoke 全流程依次通过：prepare → train_base.sh → register-base → calibrate → run（rule、fixed_workflow、keep_base、带 pollution 事件）→ summarize。所有产物都在 `exps/` 下。
- 两项保护正常生效：smoke 权重的 `accept-base` 被拒绝，返回码 2；对已有实验名再次运行被拒绝，返回码 2。
- `cpu=0 gpu=0 bash train_base.sh` 在 GPU 0 上完成 1 轮训练，args 中记录为 `cpu=False gpu=0`。这只是路径检查，不是正式训练。
- `dev_matrix.sh` 用 smoke 配置跑了 2 地块 × 2 情况 × 1 种子 × 3 策略 = 12 轮：3 路并行耗时约 23 秒，全部完成并自动汇总；再次运行时已完成的轮次全部跳过。
