"""基础重建训练、验证和测试，兼容原张量模型与地块反馈模型。"""

from collections import Counter
import json
import os
from pathlib import Path

import torch

from .logger import logger
from .statics import evaluator, nmse_from_sums


class FeedbackMetrics:
    def __init__(self):
        self.bit_counts = []
        self.metadata_counts = []
        self.cluster_counts = Counter()
        self.sample_error_ratios = 0.
        self.endpoint_symbols = self.symbols = 0
        self.tanh_saturated = 0
        self.discarded_energy = 0.
        self.fallback = self.capped = 0

    def update(self, stats, estimate, target):
        power = target.to(torch.float64).square().flatten(1).sum(1)
        error = (estimate.to(torch.float64) - target).square().flatten(1).sum(1)
        self.sample_error_ratios += float((error / power).sum())
        self.symbols += stats["symbols"]
        self.tanh_saturated += stats["tanh_saturated"]
        if stats["bits"] is not None:
            self.bit_counts.append(stats["bits"].cpu())
            self.endpoint_symbols += stats["endpoint_symbols"]
        if "clusters" in stats:
            self.metadata_counts.append(stats["metadata_bits"].cpu())
            self.cluster_counts.update(stats["clusters"].tolist())
            self.discarded_energy += float(stats["discarded_energy"])
            self.fallback += stats["fallback"]
            self.capped += stats["capped"]
        return error.sum(), power.sum()

    @staticmethod
    def _bit_stats(chunks):
        bits = torch.cat(chunks).to(torch.float64)
        return {"mean": float(bits.mean()), "p95": float(torch.quantile(bits, .95)), "max": int(bits.max())}

    def finish(self, count, power):
        metrics = {
            "nmse_ue_mean_db": float(nmse_from_sums(
                torch.tensor(self.sample_error_ratios, dtype=torch.float64),
                torch.tensor(count, dtype=torch.float64),
            )),
            "feedback_bits": None,
            "tanh_saturation_rate": self.tanh_saturated / self.symbols,
        }
        if self.bit_counts:
            metrics["feedback_bits"] = self._bit_stats(self.bit_counts)
            metrics["quantizer_endpoint_fraction"] = self.endpoint_symbols / self.symbols
        if self.cluster_counts:
            metrics["cluster_histogram"] = dict(sorted(self.cluster_counts.items()))
            metrics["eg_metadata_bits"] = self._bit_stats(self.metadata_counts)
            metrics["rank_fallback_ues"] = self.fallback
            metrics["rank_capped_ues"] = self.capped
            metrics["svd_truncation_ratio"] = self.discarded_energy / float(power)
        return metrics


class Tester:
    """在整个 split 计算重建指标，量化反馈走整数索引和反量化路径。"""

    def __init__(self, model, device, criterion):
        self.model, self.device, self.criterion = model, device, criterion

    @torch.no_grad()
    def __call__(self, loader):
        self.model.eval()
        feedback = FeedbackMetrics() if hasattr(self.model, "evaluate_batch") else None
        dtype = torch.float32 if feedback is None else torch.float64
        error = torch.zeros((), device=self.device, dtype=dtype)
        power = torch.zeros_like(error)
        loss_sum, count = 0., 0
        for batch in loader:
            x = batch[0].to(self.device)
            if feedback is None:
                y = self.model(x)
                e, p = evaluator(y, x)
            else:
                y, stats = self.model.evaluate_batch(x)
                e, p = feedback.update(stats, y, x)
            loss = self.criterion(y, x)
            if not torch.isfinite(loss):
                raise FloatingPointError("Nonfinite evaluation loss")
            error += e
            power += p
            loss_sum += float(loss) * len(x)
            count += len(x)
        if count == 0:
            raise ValueError("Empty evaluation dataset")
        metrics = {"mse": loss_sum / count, "nmse_db": float(nmse_from_sums(error, power)), "samples": count}
        if feedback is not None:
            metrics.update(feedback.finish(count, power))
        return metrics


def save_checkpoint(path, payload):
    temporary = path.with_name(path.name + ".tmp")
    torch.save(payload, temporary)
    os.replace(temporary, path)


class Trainer:
    """逐轮训练并在验证集上选最佳 NMSE 权重。"""

    def __init__(self, model, device, optimizer, criterion, scheduler, save_path,
                 checkpoint_metadata=None):
        self.model, self.device, self.optimizer = model, device, optimizer
        self.criterion, self.scheduler = criterion, scheduler
        self.save_path = Path(save_path)
        self.checkpoint_metadata = checkpoint_metadata or {}

    def loop(self, epochs, train_loader, val_loader, *, eval_interval=1, test_loader=None, resume=False):
        best, history = float("inf"), []
        best_slot = None
        last_path = self.save_path / "last.pth"
        cuda_devices = [self.device.index] if self.device.type == "cuda" else []
        if resume and last_path.exists():
            saved = torch.load(last_path, weights_only=True, map_location="cpu")
            self.model.load_state_dict(saved["state_dict"])
            self.optimizer.load_state_dict(saved["optimizer"])
            self.scheduler.load_state_dict(saved["scheduler"])
            best, best_slot, history = saved["best"], saved["best_slot"], saved["history"]
            if (len(history) != saved["epoch"] or best_slot not in ("best-a.pth", "best-b.pth")
                    or not (self.save_path / best_slot).is_file()):
                raise ValueError("inconsistent last checkpoint or missing validation checkpoint")
            torch.set_rng_state(saved["torch_rng"])
            if cuda_devices:
                torch.cuda.set_rng_state(saved["cuda_rng"], self.device)
        tester = Tester(self.model, self.device, self.criterion)
        feedback = hasattr(self.model, "training_loss")
        train_metric = "train_cluster_mse" if feedback and self.model.eg is not None else "train_mse"
        for epoch in range(len(history) + 1, epochs + 1):
            self.model.train()
            total, count, steps = 0., 0, 0
            for batch in train_loader:
                x = batch[0].to(self.device)
                self.optimizer.zero_grad(set_to_none=True)
                if feedback:
                    loss, units = self.model.training_loss(x)
                else:
                    loss, units = self.criterion(self.model(x), x), len(x)
                if not torch.isfinite(loss):
                    raise FloatingPointError("Nonfinite training loss")
                loss.backward()
                self.optimizer.step()
                self.scheduler.step()
                total += float(loss.detach()) * units
                count += units
                steps += 1
            if not count:
                raise ValueError("Empty training dataset")
            record = {"epoch": epoch, train_metric: total / count, "steps": steps}
            history.append(record)
            if epoch % eval_interval == 0 or epoch == epochs:
                val = record["validation"] = tester(val_loader)
                if test_loader is not None:
                    # 测试读数旁路记录，保持下一轮训练的随机状态。
                    with torch.random.fork_rng(devices=cuda_devices):
                        record["test"] = tester(test_loader)
                current = dict(epoch=epoch, state_dict=self.model.state_dict(),
                               optimizer=self.optimizer.state_dict(),
                               scheduler=self.scheduler.state_dict())
                if val["nmse_db"] < best:
                    best = val["nmse_db"]
                    if test_loader is not None:
                        # 交替保存最佳权重；last 提交前保留它引用的旧槽位。
                        best_slot = "best-b.pth" if best_slot == "best-a.pth" else "best-a.pth"
                    name = best_slot or "best_nmse.pth"
                    save_checkpoint(self.save_path / name, {
                        **current, "best_nmse": {"nmse": best, "epoch": epoch},
                        "selection_split": "validation", **self.checkpoint_metadata,
                    })
                if test_loader is not None:
                    save_checkpoint(last_path, dict(
                        current, best=best, best_slot=best_slot, history=history,
                        torch_rng=torch.get_rng_state(),
                        cuda_rng=torch.cuda.get_rng_state(self.device) if cuda_devices else None,
                    ))
            logger.info(json.dumps(record))
        if best_slot is not None:
            link = self.save_path / "best_nmse.pth.tmp"
            link.unlink(missing_ok=True)
            os.link(self.save_path / best_slot, link)
            os.replace(link, self.save_path / "best_nmse.pth")
        return history
