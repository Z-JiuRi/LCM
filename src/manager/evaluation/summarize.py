"""运行结果汇总：单轮摘要与多策略配对比较；只读日志，不调用训练或策略。"""

import json
from pathlib import Path

import numpy as np

from ..core.records import save_summary
from ..core.types import ManagerError


def summarize_episode(events, scores, receipts):
    """汇总一轮：两个域的平均服务增益、上线次数、实际有害上线、失败次数与总消耗。

    有害上线：上线后实际服务窗口中，任一域平均速率比冻结基础模型低 2% 以上。
    """
    activations = [e for e in events if e.get('tool') == 'activate' and e.get('status') == 'ok']
    domains = {}
    for domain in ('target', 'retained'):
        rows = [s for s in scores if s['domain'] == domain]
        domains[domain] = {
            'windows': len(rows),
            'mean_service_gain': float(np.mean([s['signed_service_gain'] for s in rows]))
            if rows
            else None,
            'rate_mean': float(np.mean([s['rate_mean'] for s in rows])) if rows else None,
        }
    costs = {
        k: sum(r.get('cost', {}).get(k, 0) for r in receipts)
        for k in ('references', 'probes', 'candidates', 'steps', 'calls', 'seconds')
    }
    activated_ids = {e.get('summary', {}).get('active_id') for e in activations}
    scored_ids = set()
    harmful_ids = set()
    for model_id in activated_ids:
        for domain in ('target', 'retained'):
            subset = [s for s in scores if s['active_id'] == model_id and s['domain'] == domain]
            if subset:
                scored_ids.add(model_id)
                mean_base = float(np.mean([s['base_rate_mean'] for s in subset]))
                mean_rate = float(np.mean([s['rate_mean'] for s in subset]))
                if mean_base > 0 and mean_rate < 0.98 * mean_base:
                    harmful_ids.add(model_id)
    return {
        'domains': domains,
        'activations': len(activations),
        'actual_harmful_activations': len(harmful_ids),
        'conditional_harm_rate': len(harmful_ids) / len(scored_ids) if scored_ids else None,
        'harm_note': (
            'Offline actual served-window mean loss >2% versus frozen base in either domain; '
            'unserved activations are not scored.'
        ),
        'failures': sum(e.get('status') == 'failed' for e in events),
        'cost': costs,
        'scope': 'empirical deterministic-rule run; not a statistical safety guarantee',
    }


def compare_policies(paired_runs):
    """按 (地块, 种子, 模式, 事件) 把不同策略的结果配对。"""
    groups = {}
    for run in paired_runs:
        cfg = run['config']
        options = cfg['run']
        event = json.dumps(cfg['event'], sort_keys=True)
        key = (options['parcel_id'], options['seed'], options['mode'], event)
        groups.setdefault(key, {})[options['policy']] = run['summary']
    return [{'key': list(key), 'policies': value} for key, value in sorted(groups.items())]


def resolve_run(cfg, value):
    """--runs 里的一项：先按实验名在 exps/ 下找，找不到再当作路径。"""
    from ..core.config import experiments_root

    candidate = experiments_root(cfg) / value
    path = candidate if (candidate / 'summary.json').is_file() else Path(value)
    if not (path / 'summary.json').is_file() or not (path / 'config.json').is_file():
        raise ManagerError('invalid_input', f'Not a finished run: {value}')
    return path.resolve()


def main_summarize(cfg, runs):
    """summarize 命令：读取多个运行并把配对汇总写到 exps/<exp_name>/paired_summary.json。

    不允许混合 smoke 与正式结果；只读日志，不调用训练或策略。
    """
    from ..core.config import experiment_dir

    out = experiment_dir(cfg)
    if out.exists():
        raise ManagerError('invalid_input', f'Experiment directory already exists: {out}')
    loaded = []
    paths = [resolve_run(cfg, value) for value in runs]
    for path in paths:
        loaded.append(
            {
                'config': json.loads((path / 'config.json').read_text(encoding='utf-8')),
                'summary': json.loads((path / 'summary.json').read_text(encoding='utf-8')),
            }
        )
    if len({r['config']['run']['mode'] for r in loaded}) > 1:
        raise ManagerError('invalid_input', 'Do not mix smoke and formal runs')
    out.mkdir(parents=True)
    output = out / 'paired_summary.json'
    save_summary(output, {'runs': [str(p) for p in paths], 'paired': compare_policies(loaded)})
    return output
