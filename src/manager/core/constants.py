"""首版固定的维度与协议常量，各层共用，避免在代码里散落魔法数。

维度：CSI 为 NT=32 天线 × NC=64 子载波，实虚两通道；压缩率 CR=16，码字长度 CODE_DIM=256。
探测计费：一次验证在两个域（target、retained）各测若干用户，每个用户测旧、新两个波束，
所以探测记录数 = 2 × 2 × 每域用户数（见 probe_records）。
"""

TRANSFORM_ID = 'angle_delay_observed_rms_v1'  # 预处理编号，模型与数据必须一致

# 所有实验结果的目录：<workspace>/exps/<exp_name>/
EXPS_DIR = 'exps'

CHANNELS = 2
NT = 32
NC = 64
CR = 16
CODE_DIM = CHANNELS * NT * NC // CR

DOMAINS = ('target', 'retained')  # 目标地块 / 保留检查地块
BEAMS_PER_USER = 2  # 配对探测：旧模型波束 + 新模型波束
SOURCES = ('A', 'B')  # 测量来源声明；声明独立不代表内容独立
REFERENCE_PURPOSES = ('train', 'audit', 'repair')
# budget.repair_users 的默认值：审计冲突后最多可复测一次的训练用户数。
DEFAULT_REPAIR_USERS = 16
# 配置未给 event.start_window 时的默认事件起点（设计：前 10 个窗口只监测）。
DEFAULT_EVENT_START_WINDOW = 11

# 预算的六个维度，与 types.Cost 字段一一对应
BUDGET_KEYS = ('references', 'probes', 'candidates', 'steps', 'calls', 'seconds')

# ManagerError.code 的取值
ERROR_CODES = (
    'invalid_input',
    'split_mismatch',
    'insufficient_users',
    'insufficient_budget',
    'incompatible_model',
    'stale_evidence',
    'nonfinite',
    'training_failed',
    'timeout',
    'io_error',
)


def probe_records(users_per_domain):
    """一次配对探测（两个域、每用户旧/新两束）消耗的探测记录条数。"""
    return len(DOMAINS) * BEAMS_PER_USER * users_per_domain
