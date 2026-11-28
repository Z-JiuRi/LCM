"""运行配置：按用途分组的严格 JSON，路径相对 workspace 解析。

配置文件结构（每组都可省略，省略时用默认值；未知字段一律报错）：

    {
      "workspace": "../../..",          仓库根；相对路径以配置文件所在目录解析
      "paths":    {...},  数据、清单路径；基础模型实验名 base_exp、校准实验名 calibration_exp
      "run":      {...},  模式、策略、地块、实验名 exp_name、种子、设备
      "budget":   {...},  用户数与资源预算（参考标签、探测、候选、步数、调用、时限）
      "schedule": {...},  服务窗口数与允许管理的起始窗口
      "update":   {...},  decoder 微调的 batch 与学习率
      "probe":    {...},  验证探测的频点数、导频符号数、bootstrap 次数
      "noise":    {...},  普通测量与数据接收的 SNR（dB）
      "prepare":  {...},  离线准备基础张量时的抽样上限（0 表示全量）
      "event":    {...},  模拟器私有事件脚本，见 env/events.py
      "model":    {...},  UniversalNet 结构参数
      "transform_id": "angle_delay_observed_rms_v1"
    }

输出位置固定：每条命令的全部结果只写到 <workspace>/exps/<exp_name>/，目录已存在则拒绝。
exp_name 通常由命令行 --exp-name 给出；其他字段可用 --set 字段=值 临时覆盖（会写进快照）。

基础模型和冻结阈值也按实验名引用：
    paths.base_exp = "X"         →  exps/X/base/args.json、exps/X/base/checkpoints/best_nmse.pth、
                                     exps/X/model-manifest.json
    paths.calibration_exp = "C"  →  exps/C/thresholds.json
也可以直接写 model_args / base_checkpoint / model_manifest / thresholds_file 的显式路径，
但同一项不能既给实验名又给不一致的显式路径。

旧版平铺配置可用 `python -m src.manager migrate-config --config 旧.json --output 新.json` 转换。
"""

import copy
import json
import math
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .constants import (
    CHANNELS,
    CR,
    DEFAULT_REPAIR_USERS,
    EXPS_DIR,
    NC,
    NT,
    TRANSFORM_ID,
    probe_records,
)
from .types import ManagerError

# smoke 模式只用于流程检查：最多 1 个候选、2 步更新、16 个训练用户。
SMOKE_MAX_TRAIN_USERS = 16
SMOKE_MAX_UPDATE_STEPS = 2


@dataclass
class PathsConfig:
    """所有路径；load_config 会把相对路径解析成以 workspace 为根的绝对路径。"""

    data_root: str = 'data/csi/city-1km-batch28-run01'  # 完整 CSI 批次目录
    split_manifest: str = 'docs/设计草案/地块实验/地块数据清单.json'  # 地块划分清单
    base_exp: str = ''  # 基础模型所在的实验名（prepare/训练/register-base 的那个实验）
    calibration_exp: str = ''  # 冻结阈值所在的实验名（calibrate 的那个实验）
    model_args: str = ''  # 基础模型训练时的 args.json（给了 base_exp 时自动推出）
    base_checkpoint: str = ''  # 基础模型权重（同上）
    model_manifest: str = ''  # register-base 生成的模型说明（同上）
    thresholds_file: str = ''  # 冻结阈值（给了 calibration_exp 时自动推出）；smoke 可为空


@dataclass
class RunOptions:
    """这一轮"跑什么"。"""

    mode: str = 'development'  # smoke | development | final
    policy: str = 'rule'  # rule | keep_base | fixed_workflow
    parcel_id: str = 'parcel-0002'  # 目标地块（development 只能用开发组）
    exp_name: str = ''  # 实验名：结果写到 exps/<exp_name>/，通常由 --exp-name 给出
    seed: int = 17  # 根种子；所有测量噪声由它和用户/用途派生
    device: str = 'cpu'
    threads: int = 2  # torch CPU 线程数
    allow_final: bool = False  # final 模式必须显式打开


@dataclass
class BudgetConfig:
    """用户分配与资源上限；所有策略共享同一套预算。"""

    train_users: int = 32  # 训练参考标签用户数
    audit_users: int = 16  # 独立审计用户数（不进梯度）
    repair_users: int = DEFAULT_REPAIR_USERS  # 审计冲突时最多复测的训练用户数
    validation_users: int = 8  # 每次候选验证、每个域的用户数
    post_users: int = 8  # 上线后检查、每个域的用户数
    min_train_users: int = 16  # 审计后有效训练用户少于此数则不更新
    candidate_limit: int = 2  # 最多训练几个候选（上限 2）
    update_steps: int = 50  # 每个候选的优化步数
    reference_limit: int = 64  # 参考 CSI 条数上限
    probe_limit: int = 96  # 波束探测记录条数上限
    call_limit: int = 16  # 工具调用次数上限（含失败请求）
    management_seconds: float = 600.0  # 管理操作累计墙钟上限


@dataclass
class ScheduleConfig:
    """服务时间安排。"""

    windows: int = 20  # 服务窗口总数
    management_start: int = 11  # 从第几个窗口起允许更新；之前只监测


@dataclass
class UpdateConfig:
    """decoder 微调超参（开发阶段固定后冻结）。"""

    batch_size: int = 32
    learning_rate: float = 3e-5


@dataclass
class ProbeConfig:
    """验证探测的规模。"""

    tones: int = 8  # 每个用户探测的频点数（均匀取自 NC 个）
    symbols: int = 8  # 每个频点的已知导频符号数
    bootstrap_repeats: int = 1000  # 配对 bootstrap 重采样次数


@dataclass
class NoiseConfig:
    """噪声水平；噪声参考功率来自基础模型说明。"""

    measurement_snr_db: float = 20.0  # 普通 CSI 测量相对噪声参考功率的 SNR
    data_snr_db: float = 10.0  # 数据/探测接收的 SNR


@dataclass
class PrepareConfig:
    """离线 prepare 的抽样上限。"""

    train_limit: int = 0  # 基础训练组抽样上限，0 = 全部
    val_limit: int = 0  # 模型选择组抽样上限
    test_limit: int = 0  # 开发服务片抽样上限


def _default_model():
    """默认模型结构：TransNet 编码器 + TransNet 解码器。"""
    return dict(
        encoder='transnet',
        decoder='transnet',
        channel=CHANNELS,
        nt=NT,
        nc=NC,
        cr=CR,
        d_model=64,
        dim_feedforward=2048,
        hidden=16,
        num_blocks=2,
    )


@dataclass
class RunConfig:
    """一次运行的完整配置；各组字段名互不重复。"""

    workspace: str
    paths: PathsConfig = field(default_factory=PathsConfig)
    run: RunOptions = field(default_factory=RunOptions)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    update: UpdateConfig = field(default_factory=UpdateConfig)
    probe: ProbeConfig = field(default_factory=ProbeConfig)
    noise: NoiseConfig = field(default_factory=NoiseConfig)
    prepare: PrepareConfig = field(default_factory=PrepareConfig)
    event: dict = field(default_factory=lambda: {'kind': 'normal'})
    model: dict = field(default_factory=_default_model)
    transform_id: str = TRANSFORM_ID


SECTIONS = {
    'paths': PathsConfig,
    'run': RunOptions,
    'budget': BudgetConfig,
    'schedule': ScheduleConfig,
    'update': UpdateConfig,
    'probe': ProbeConfig,
    'noise': NoiseConfig,
    'prepare': PrepareConfig,
}
TOP_LEVEL = ('workspace', *SECTIONS, 'event', 'model', 'transform_id')
# 字段名在各组之间唯一，因此可以用"字段名 → 组名"做覆盖与迁移。
FIELD_SECTION = {f.name: name for name, cls in SECTIONS.items() for f in fields(cls)}

# 旧版平铺字段 → (组, 新字段名)；None 表示该字段已废弃（旧版从未被使用）。
LEGACY_FIELDS = {
    **{name: (section, name) for name, section in FIELD_SECTION.items()},
    'probe_tones': ('probe', 'tones'),
    'probe_symbols': ('probe', 'symbols'),
    'noise_snr_db': ('noise', 'measurement_snr_db'),
    'prepare_train_limit': ('prepare', 'train_limit'),
    'prepare_val_limit': ('prepare', 'val_limit'),
    'prepare_test_limit': ('prepare', 'test_limit'),
    'run_id': ('run', 'exp_name'),
    'noise_reference_power': None,
    'output_root': None,  # 输出位置已固定为 <workspace>/exps/<exp_name>
}
for _renamed in (
    'tones',
    'symbols',
    'measurement_snr_db',
    'train_limit',
    'val_limit',
    'test_limit',
    'exp_name',
    'base_exp',
    'calibration_exp',
):
    LEGACY_FIELDS.pop(_renamed)  # 这些是新名字，旧版里不存在


def migrate_legacy(data):
    """把旧版平铺配置字典转换为分组格式；返回 (新字典, 被丢弃的字段列表)。"""
    if not isinstance(data, dict):
        raise ManagerError('invalid_input', 'Config must be a JSON object')
    result, dropped = {}, []
    for key, value in data.items():
        if key in ('workspace', 'event', 'model', 'transform_id'):
            result[key] = value
        elif key in LEGACY_FIELDS:
            target = LEGACY_FIELDS[key]
            if target is None:
                dropped.append(key)
                continue
            section, name = target
            result.setdefault(section, {})[name] = value
        else:
            raise ManagerError('invalid_input', f'Unknown legacy config field: {key}')
    return result, dropped


def with_changes(cfg, **changes):
    """返回改了若干字段的新配置；字段名可直接写组内字段名（如 policy=、train_users=）。"""
    cfg = copy.deepcopy(cfg)
    for name, value in changes.items():
        if name in ('workspace', 'event', 'model', 'transform_id'):
            setattr(cfg, name, value)
        elif name in FIELD_SECTION:
            setattr(getattr(cfg, FIELD_SECTION[name]), name, value)
        else:
            raise ManagerError('invalid_input', f'Unknown config field: {name}')
    return cfg


def parse_override(text):
    """解析命令行的 字段=值；值按 JSON 解析（解析失败时当作字符串），返回 (字段名, 值)。"""
    if '=' not in text:
        raise ManagerError('invalid_input', f'--set expects field=value, got {text!r}')
    name, raw = text.split('=', 1)
    name = name.strip()
    linkable = ('base_exp', 'calibration_exp')
    if name in ('workspace', 'exp_name') or (
        FIELD_SECTION.get(name) == 'paths' and name not in linkable
    ):
        raise ManagerError('invalid_input', f'{name} cannot be overridden with --set')
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw
    return name, value


def experiments_root(cfg):
    """所有实验结果的根目录 <workspace>/exps。"""
    return Path(cfg.workspace) / EXPS_DIR


def experiment_dir(cfg, name=None):
    """某个实验的目录 <workspace>/exps/<name>（默认用 run.exp_name）；只做路径计算，不创建。"""
    name = cfg.run.exp_name if name is None else name
    _require_plain_name(name, 'exp_name')
    return experiments_root(cfg) / name


def _require_plain_name(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ManagerError('invalid_input', f'{name} is required (use --exp-name)')
    if value in ('.', '..') or '/' in value or '\\' in value or '\x00' in value:
        raise ManagerError('invalid_input', name + ' must be a plain directory name')


def relink_experiments(cfg, changed):
    """--set 改了 base_exp / calibration_exp 后，丢掉旧的推导路径并重新展开。"""
    if 'base_exp' in changed:
        cfg.paths.model_args = cfg.paths.base_checkpoint = cfg.paths.model_manifest = ''
    if 'calibration_exp' in changed:
        cfg.paths.thresholds_file = ''
    _link_experiments(cfg)


def _link_experiments(cfg):
    """把 base_exp / calibration_exp 展开成具体文件路径；与显式路径不一致时报错。"""
    links = {}
    if cfg.paths.base_exp:
        base = experiment_dir(cfg, cfg.paths.base_exp)
        links.update(
            model_args=base / 'base' / 'args.json',
            base_checkpoint=base / 'base' / 'checkpoints' / 'best_nmse.pth',
            model_manifest=base / 'model-manifest.json',
        )
    if cfg.paths.calibration_exp:
        links['thresholds_file'] = (
            experiment_dir(cfg, cfg.paths.calibration_exp) / 'thresholds.json'
        )
    for key, derived in links.items():
        derived = str(derived.resolve())
        explicit = getattr(cfg.paths, key)
        if explicit and explicit != derived:
            raise ManagerError(
                'invalid_input', f'paths.{key} conflicts with the experiment named for it'
            )
        setattr(cfg.paths, key, derived)


def load_config(path):
    """读取、解析路径并校验配置；旧版平铺格式给出迁移提示。"""
    path = Path(path).resolve()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except OSError as exc:
        raise ManagerError('io_error', str(exc)) from exc
    except (ValueError, UnicodeError) as exc:
        raise ManagerError('invalid_input', 'Config must be valid UTF-8 JSON') from exc
    if not isinstance(data, dict):
        raise ManagerError('invalid_input', 'Config must be a JSON object')
    unknown = set(data) - set(TOP_LEVEL)
    if unknown & set(LEGACY_FIELDS):
        raise ManagerError(
            'invalid_input',
            'Legacy flat config; convert it with: '
            'python -m src.manager migrate-config --config OLD --output NEW',
        )
    if unknown:
        raise ManagerError('invalid_input', f'Unknown config fields: {sorted(unknown)}')
    if not isinstance(data.get('workspace'), str) or not data['workspace'].strip():
        raise ManagerError('invalid_input', 'workspace must be a non-empty path string')
    if '\x00' in data['workspace']:
        raise ManagerError('invalid_input', 'workspace must be a path string')
    sections = {}
    for name, cls in SECTIONS.items():
        raw = data.get(name, {})
        if not isinstance(raw, dict):
            raise ManagerError('invalid_input', f'{name} must be a JSON object')
        extra = set(raw) - {f.name for f in fields(cls)}
        if extra:
            raise ManagerError('invalid_input', f'Unknown {name} fields: {sorted(extra)}')
        sections[name] = cls(**raw)
    for key, value in asdict(sections['paths']).items():
        if not isinstance(value, str) or '\x00' in value:
            raise ManagerError('invalid_input', key + ' must be a path string')
    workspace = Path(data['workspace'])
    if not workspace.is_absolute():
        workspace = path.parent / workspace
    workspace = workspace.resolve()
    cfg = RunConfig(
        workspace=str(workspace),
        event=data.get('event', {'kind': 'normal'}),
        model=data.get('model', _default_model()),
        transform_id=data.get('transform_id', TRANSFORM_ID),
        **sections,
    )
    for f in fields(PathsConfig):
        value = getattr(cfg.paths, f.name)
        if value and f.name not in ('base_exp', 'calibration_exp'):
            p = Path(value)
            setattr(cfg.paths, f.name, str((p if p.is_absolute() else workspace / p).resolve()))
    _link_experiments(cfg)
    validate_config(cfg)
    return cfg


def _require_int(value, name, minimum):
    """要求整数（bool 不算）且不小于 minimum。"""
    if type(value) is not int or value < minimum:
        raise ManagerError('invalid_input', f'{name} must be an integer >= {minimum}')


def _require_number(value, name):
    """要求有限的 int/float（bool 不算）。"""
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ManagerError('invalid_input', name + ' must be a finite number')


def validate_config(cfg, manifest=None):
    """检查类型、取值范围和各项预算是否自洽；传入 manifest 时再检查地块是否允许。"""
    p, r, b, s = cfg.paths, cfg.run, cfg.budget, cfg.schedule
    # --- 字符串与路径
    strings = {'workspace': cfg.workspace, 'transform_id': cfg.transform_id}
    strings.update(asdict(p))
    strings.update(mode=r.mode, policy=r.policy, parcel_id=r.parcel_id, exp_name=r.exp_name)
    strings.update(device=r.device)
    for name, value in strings.items():
        if not isinstance(value, str) or chr(0) in value:
            raise ManagerError('invalid_input', name + ' must be a string without NUL')
    required = ('workspace', 'data_root', 'split_manifest')
    for name in (*required, 'parcel_id', 'device'):
        if not strings[name].strip():
            raise ManagerError('invalid_input', name + ' must not be empty')
    # 实验名可以暂时为空（由 --exp-name 补上）；非空时必须是普通目录名
    for name in ('parcel_id', 'exp_name', 'base_exp', 'calibration_exp'):
        if strings[name] and (
            strings[name] in ('.', '..') or '/' in strings[name] or '\\' in strings[name]
        ):
            raise ManagerError('invalid_input', name + ' must be a plain identifier')
    # --- 运行选项
    if type(r.allow_final) is not bool:
        raise ManagerError('invalid_input', 'allow_final must be a JSON boolean')
    if type(r.seed) is not int or not 0 <= r.seed < 2**64:
        raise ManagerError('invalid_input', 'seed must be a nonnegative uint64 integer')
    if r.mode not in ('smoke', 'development', 'final') or r.policy not in (
        'rule',
        'keep_base',
        'fixed_workflow',
    ):
        raise ManagerError('invalid_input', 'Unknown mode/policy')
    _require_int(r.threads, 'threads', 1)
    # --- 整数与数值
    for f in fields(PrepareConfig):
        _require_int(getattr(cfg.prepare, f.name), f.name, 0)
    for section in (b, s, cfg.probe):
        for f in fields(section):
            if f.type is int or f.type == 'int':
                _require_int(getattr(section, f.name), f.name, 1)
    _require_int(cfg.update.batch_size, 'batch_size', 1)
    _require_number(b.management_seconds, 'management_seconds')
    _require_number(cfg.update.learning_rate, 'learning_rate')
    _require_number(cfg.noise.measurement_snr_db, 'measurement_snr_db')
    _require_number(cfg.noise.data_snr_db, 'data_snr_db')
    if b.management_seconds <= 0 or cfg.update.learning_rate <= 0:
        raise ManagerError('invalid_input', 'Invalid numeric range')
    if cfg.probe.tones > NC or not 1 <= s.management_start <= s.windows:
        raise ManagerError('invalid_input', 'Invalid tones/window')
    # --- 预算自洽
    if b.candidate_limit > 2 or b.min_train_users > b.train_users:
        raise ManagerError('invalid_input', 'Invalid candidate/minimum train count')
    if r.mode == 'smoke' and (
        b.candidate_limit != 1
        or b.update_steps > SMOKE_MAX_UPDATE_STEPS
        or b.train_users > SMOKE_MAX_TRAIN_USERS
    ):
        raise ManagerError(
            'invalid_input', 'Smoke requires one candidate, <=2 steps, <=16 train users'
        )
    if r.mode == 'final' and (not r.allow_final or not p.thresholds_file):
        raise ManagerError(
            'invalid_input', 'Final needs explicit authorization and frozen calibration'
        )
    if b.reference_limit < b.train_users + b.audit_users:
        raise ManagerError('insufficient_budget', 'Cannot collect initial train and audit')
    if b.probe_limit < probe_records(b.validation_users + b.post_users):
        raise ManagerError('insufficient_budget', 'Must afford one validation and postcheck')
    if cfg.transform_id != TRANSFORM_ID:
        raise ManagerError('invalid_input', 'Unsupported transform')
    _validate_model(cfg.model)
    _validate_event(cfg.event, s.windows)
    if manifest is not None:
        group = 'final' if r.mode == 'final' else 'develop'
        if r.parcel_id not in manifest['splits'][group]['parcels']:
            raise ManagerError('split_mismatch', 'Parcel not allowed for this mode')
    return None


# UniversalNet 工厂支持的结构名
ENCODERS = {
    'csinet',
    'cnn',
    'cbam_cnn',
    'crnet',
    'clnet',
    'transnet',
    'resnet',
    'dscnn',
    'convnext',
    'mlp_mixer',
    'attention_cnn',
    'swin',
    'mlp_ae',
    'sparse_resnet',
}
DECODERS = {'transnet', 'cnn_residual', 'hybrid'}
MODEL_FIELDS = {
    'encoder',
    'decoder',
    'channel',
    'nt',
    'nc',
    'cr',
    'd_model',
    'dim_feedforward',
    'hidden',
    'num_blocks',
}


def _validate_model(model):
    """检查模型字段齐全、结构名受支持、整数合法，且维度为首版的 [2,32,64]、cr16。"""
    required = MODEL_FIELDS - {'hidden', 'num_blocks'}
    if not isinstance(model, dict) or set(model) - MODEL_FIELDS or required - set(model):
        raise ManagerError('invalid_input', 'Missing or unknown model fields')
    for name, supported in (('encoder', ENCODERS), ('decoder', DECODERS)):
        value = model[name]
        if not isinstance(value, str) or value.lower() not in supported:
            raise ManagerError('invalid_input', 'Unknown model architecture: ' + name)
    for name in MODEL_FIELDS - {'encoder', 'decoder'}:
        value = model.get(name, 16 if name == 'hidden' else 2)
        if type(value) is not int or value < (0 if name == 'num_blocks' else 1):
            raise ManagerError('invalid_input', 'Invalid model integer: ' + name)
    if tuple(model[k] for k in ('channel', 'nt', 'nc', 'cr')) != (CHANNELS, NT, NC, CR):
        raise ManagerError('invalid_input', 'First version requires [2,32,64], cr16')


EVENT_FIELDS = {
    'kind',
    'phase_std_deg',
    'label_noise_multiplier',
    'pollution_fraction',
    'pollution_norm',
    'unavailable_source',
    'start_window',
}
EVENT_KINDS = ('normal', 'label_noise', 'shared_bias', 'pollution', 'unavailable')


def _validate_event(event, windows):
    """检查事件字段与取值范围；start_window 必须落在 [1, windows]。"""
    if not isinstance(event, dict) or set(event) - EVENT_FIELDS:
        raise ManagerError('invalid_input', 'Unknown event fields')
    if event.get('kind') not in EVENT_KINDS:
        raise ManagerError('invalid_input', 'Unknown event kind')
    for name in ('phase_std_deg', 'label_noise_multiplier', 'pollution_fraction', 'pollution_norm'):
        if name in event:
            value = event[name]
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ManagerError('invalid_input', 'Invalid event magnitude: ' + name)
    if event.get('pollution_fraction', 0.0) > 1:
        raise ManagerError('invalid_input', 'pollution_fraction must be in [0,1]')
    if event.get('unavailable_source', 'B') not in ('A', 'B'):
        raise ManagerError('invalid_input', 'unavailable_source must be A or B')
    if 'start_window' in event and (
        type(event['start_window']) is not int or not 1 <= event['start_window'] <= windows
    ):
        raise ManagerError('invalid_input', 'event.start_window must be an integer in [1, windows]')


def resolve_config(cfg):
    """保存到运行目录的完整配置快照（含全部默认值与实现声明）。"""
    return {
        **asdict(cfg),
        'codeword': 'continuous-float32',
        'scale': 'observed-float32',
        'implementation': 'single-process deterministic rules, no LLM',
    }
