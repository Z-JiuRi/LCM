"""各层之间传递的数据记录（dataclass）与统一错误类型。

约定：
- 带数组的记录（测量、参考、训练批等）只在工具内部流转；策略只能看到 public_summary
  按白名单导出的摘要。这是接口约定，不是安全沙箱。
- 形状记号：N 为用户数，网络坐标为 [N, 2, NT, NC]（实部/虚部 × 天线 × 子载波），
  物理信道为 complex64 [N, NT, NC]，码字为 [N, CODE_DIM]。
"""

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .constants import TRANSFORM_ID


class ManagerError(Exception):
    """所有"预期内"的失败；code 取自 constants.ERROR_CODES，执行器据此记为工具失败。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 用户与数据


@dataclass(frozen=True)
class RowSet:
    """一组用户（全局行号）及其来源信息。"""

    parcel_ids: tuple  # 每个用户所属地块（长度与 rows 相同，或只有 1 个表示全部相同）
    role: str  # 地块内角色：collect / validate / service / buffer / all
    rows: np.ndarray  # 全局行号 int64[N]，对应 serving_csi.npy 的第一维
    source_ids: np.ndarray  # 原始 UE 编号 int64[N]，用于检查重复导出
    split_hash: str = ''  # rows 的 SHA-256，用于和地块清单核对

    def __len__(self):
        return len(self.rows)


@dataclass(frozen=True)
class MeasuredBatch:
    """一次普通测量（服务输入），已变换到网络坐标；不含准确信道。"""

    batch_id: str  # 由行号、来源、key、窗口哈希得到；参考标签用它绑定输入
    rows: np.ndarray  # int64[N]
    x: np.ndarray  # float32[N, 2, NT, NC]，按测量自身 RMS 归一化
    scales: np.ndarray  # float32[N, 1, 1]，测量 RMS；逆变换回物理域时使用
    source: str  # 测量来源声明 A/B（声明不代表内容独立）
    collected_window: int  # 采集时所在服务窗口
    transform_id: str = TRANSFORM_ID


@dataclass(frozen=True)
class FeedbackBatch:
    """encoder 对一批输入产生的反馈码字。"""

    batch_id: str
    rows: np.ndarray  # int64[N]
    codes: np.ndarray  # float32[N, CODE_DIM]，首版为连续码字（未量化）
    scales: np.ndarray  # float32[N, 1, 1]，沿用输入尺度
    encoder_hash: str  # 产生码字的 encoder 状态哈希；decoder 解码前必须匹配
    transform_id: str
    input_id: str  # 对应 MeasuredBatch.batch_id


@dataclass(frozen=True)
class ReferenceBatch:
    """对同一批用户再测一次得到的参考标签（带噪，可能被事件改动）。"""

    reference_id: str
    rows: np.ndarray  # int64[N]，与绑定输入顺序一致
    target: np.ndarray  # float32[N, 2, NT, NC]，用输入尺度变换，可直接与 x 比较
    source: str  # 来源声明；复测后可能是 "A+B"
    purpose: str  # train / audit / repair
    input_id: str  # 绑定的输入批 ID
    collected_window: int


@dataclass(frozen=True)
class TrainingBatch:
    """真正送进 decoder 微调的数据：码字 → 参考标签，带样本权重。"""

    codes: np.ndarray  # float32[N, CODE_DIM]
    target: np.ndarray  # float32[N, 2, NT, NC]；无效样本的标签置 0 且权重为 0
    weights: np.ndarray  # float32[N]，非负且和为 1
    rows: np.ndarray  # int64[N]
    encoder_hash: str
    transform_id: str
    reference_ids: tuple  # 参与的参考批 ID（复测后有多个）


@dataclass(frozen=True)
class AuditReport:
    """标签审计结果；数组留在工具内部，策略只见 public_summary。"""

    valid_mask: np.ndarray  # bool[N]，可用于训练的样本
    residuals: np.ndarray  # float64[N]，标签相对输入的残差
    weights: np.ndarray  # float32[N]，残差加权训练用的归一化权重
    invalid_reasons: tuple  # 每个样本的拒绝原因（空串表示可用）
    conflict: bool  # 训练批与独立审计批的残差分布是否冲突
    need_repair_rows: np.ndarray  # 按严重度排好序的待复测用户
    sufficient: bool  # 有效用户数达标且无冲突


# ---------------------------------------------------------------- 模型与验证


@dataclass(frozen=True)
class ModelRef:
    """一个可加载模型版本的身份；运行器生成路径，策略只引用 id。"""

    id: str  # 'base' 或 'candidate-<uuid>'
    checkpoint_path: str
    model_config: dict  # UniversalNet 结构参数
    encoder_hash: str
    decoder_hash: str
    preprocess_id: str = TRANSFORM_ID
    parent_id: str | None = None  # 候选的父版本（必须等于训练时的活动版本）


@dataclass
class CandidateResult:
    """一次 decoder 微调的结果；失败时 model 为 None，已发生的步数仍计费。"""

    model_ref: ModelRef | None = None  # 保存成功后才填
    status: str = 'failed'  # ok / failed
    steps: int = 0  # 实际完成的优化步数
    loss_first: float | None = None
    loss_last: float | None = None
    encoder_unchanged: bool = False  # 训练后 encoder（含 buffer）是否逐字节不变
    seconds: float = 0.0
    error_code: str | None = None
    model: Any = field(default=None, repr=False)  # 训练好的候选模型对象（不序列化）


@dataclass(frozen=True)
class ProbeRequest:
    """一次配对探测的锁定计划：模型、用户、频点、符号数在测量前固定。"""

    models: tuple  # (旧模型 ModelRef, 新模型 ModelRef)
    domain: str  # target（当前地块）/ retained（保留检查地块）
    rows: np.ndarray
    tones: np.ndarray  # 预先选定的子载波下标
    symbols: int  # 每个频点的已知导频符号数
    purpose: str  # validate / post
    opportunity_id: str  # 本次探测机会的编号，参与噪声种子派生


@dataclass(frozen=True)
class ProbeBatch:
    """探测的有噪接收结果；不含准确 SNR 或准确速率。"""

    received: np.ndarray  # complex64[N, 2, K, S]：用户 × [旧, 新] × 频点 × 符号
    rows: np.ndarray
    tones: np.ndarray
    model_hashes: tuple  # (旧 decoder 哈希, 新 decoder 哈希)
    noise_power: float  # 已知的接收噪声功率
    receipt_id: str


@dataclass(frozen=True)
class EffectEstimate:
    """配对相对效用变化 mean(new-old)/mean(old) 及其 bootstrap 区间。"""

    mean: float | None  # None 表示无法估计（如旧效用接近 0）
    low: float | None = None
    high: float | None = None
    users: int = 0


@dataclass(frozen=True)
class ValidationReport:
    """候选验证或上线后检查的报告，绑定候选与父版本的 decoder 哈希。"""

    report_id: str
    candidate_hash: str
    parent_hash: str
    target: EffectEstimate  # 当前地块上的变化
    retained: EffectEstimate  # 保留检查地块上的变化（防止遗忘）
    outcome: str  # pass / fail / unknown
    rows_used: dict  # {域: 用户列表}
    created_window: int
    expires_window: int  # 超过此窗口后不能再据此上线


# ---------------------------------------------------------------- 预算与动作


@dataclass(frozen=True)
class Cost:
    """一次操作的资源消耗或预留上限；键与 constants.BUDGET_KEYS 对应。"""

    references: int = 0  # 参考 CSI 条数
    probes: int = 0  # 波束探测记录条数（用户 × 波束 × 域）
    candidates: int = 0  # 开始训练的候选数
    steps: int = 0  # 优化步数
    calls: int = 0  # 工具调用次数
    seconds: float = 0.0  # 墙钟时间


@dataclass
class BudgetState:
    """账本的累计已用量与尚未结算的预留。"""

    references_used: int = 0
    probes_used: int = 0
    candidates_started: int = 0
    steps_used: int = 0
    calls_used: int = 0
    management_seconds: float = 0.0
    reserved: dict = field(default_factory=dict)  # request_id -> Reservation


@dataclass(frozen=True)
class Action:
    """策略请求执行的一个工具调用；name 必须是注册过的工具名。"""

    request_id: str  # 幂等键：同一 ID 重放只返回已有结果
    name: str
    args: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Control:
    """策略的控制决定：hold（等下一服务窗口）或 stop（结束本轮管理）。"""

    name: str
    reason: str = ''


@dataclass(frozen=True)
class ToolResult:
    """工具执行结果；public_summary 会进入公共事件日志和下一次决策的证据。"""

    status: str  # ok / failed
    payload_id: str | None = None
    public_summary: dict = field(default_factory=dict)
    actual_cost: Cost = field(default_factory=Cost)
    error_code: str | None = None


@dataclass(frozen=True)
class EpisodePlan:
    """一轮实验预先冻结的用户分配；各用途之间互不重叠（服务片可重复服务）。"""

    episode_id: str
    parcel_id: str  # 目标地块
    train: RowSet  # 训练参考用户
    audit: RowSet  # 独立审计用户
    target_validation: tuple  # 每个候选一组目标地块验证用户
    retained_validation: tuple  # 每个候选一组保留地块验证用户
    target_service: RowSet  # 目标地块服务用户（每窗口全部服务）
    retained_service: RowSet  # 保留地块服务用户
    target_post: RowSet  # 上线后检查用户（取自服务片）
    retained_post: RowSet


def public_summary(record):
    """按记录类型白名单导出可公开的摘要字段；未知类型报错，绝不整体导出对象。"""
    if isinstance(record, AuditReport):
        return dict(
            valid_count=int(record.valid_mask.sum()),
            conflict=record.conflict,
            sufficient=record.sufficient,
            repair_count=len(record.need_repair_rows),
        )
    if isinstance(record, CandidateResult):
        return dict(
            status=record.status,
            candidate_id=record.model_ref.id if record.model_ref else None,
            steps=record.steps,
            encoder_unchanged=record.encoder_unchanged,
            error_code=record.error_code,
        )
    if isinstance(record, ValidationReport):
        return dict(
            report_id=record.report_id,
            candidate_hash=record.candidate_hash,
            parent_hash=record.parent_hash,
            outcome=record.outcome,
            target=dict(
                mean=record.target.mean,
                low=record.target.low,
                high=record.target.high,
                users=record.target.users,
            ),
            retained=dict(
                mean=record.retained.mean,
                low=record.retained.low,
                high=record.retained.high,
                users=record.retained.users,
            ),
            expires_window=record.expires_window,
        )
    if isinstance(record, (MeasuredBatch, ReferenceBatch, FeedbackBatch)):
        return dict(count=len(record.rows))
    raise ManagerError('invalid_input', f'No public serializer for {type(record).__name__}')
