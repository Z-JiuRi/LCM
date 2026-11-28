"""基础重建训练、验证和测试，兼容原张量模型与地块反馈模型。"""

from collections import Counter
import json
from pathlib import Path

import torch

from .logger import logger
from .statics import evaluator, nmse_from_sums


class FeedbackMetrics:
    def __init__(self):
        self.bit_counts = []
        self.cluster_counts = Counter()
        self.sample_error_ratios = 0.
        self.endpoint_symbols = self.symbols = 0
        self.discarded_energy = 0.
        self.fallback = self.capped = 0

    def update(self, stats, estimate, target):
        power = target.square().flatten(1).sum(1)
        error = (estimate - target).square().flatten(1).sum(1)
        self.sample_error_ratios += float((error / power).sum(dtype=torch.float64))
        if stats["bits"] is not None:
            self.bit_counts.append(stats["bits"].cpu())
            self.endpoint_symbols += stats["endpoint_symbols"]
            self.symbols += stats["symbols"]
        if "clusters" in stats:
            self.cluster_counts.update(stats["clusters"].tolist())
            self.discarded_energy += float(stats["discarded_energy"])
            self.fallback += stats["fallback"]
            self.capped += stats["capped"]

    def finish(self, count, power):
        metrics = {
            "nmse_ue_mean_db": float(nmse_from_sums(
                torch.tensor(self.sample_error_ratios, dtype=torch.float64),
                torch.tensor(count, dtype=torch.float64),
            )),
            "feedback_bits": None,
        }
        if self.bit_counts:
            bits = torch.cat(self.bit_counts).to(torch.float64)
            metrics["feedback_bits"] = {
                "mean": float(bits.mean()), "p95": float(torch.quantile(bits, .95)),
                "max": int(bits.max()),
            }
            metrics["quantizer_endpoint_fraction"] = self.endpoint_symbols / self.symbols
        if self.cluster_counts:
            metrics["cluster_histogram"] = dict(sorted(self.cluster_counts.items()))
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
        error = torch.zeros((), device=self.device)
        power = torch.zeros((), device=self.device)
        loss_sum, count = 0., 0
        feedback = FeedbackMetrics() if hasattr(self.model, "evaluate_batch") else None
        for batch in loader:
            x = batch[0].to(self.device)
            if feedback is None:
                y = self.model(x)
            else:
                y, stats = self.model.evaluate_batch(x)
                feedback.update(stats, y, x)
            loss = self.criterion(y, x)
            if not torch.isfinite(loss):
                raise FloatingPointError("Nonfinite evaluation loss")
            e, p = evaluator(y, x)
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


class Trainer:
    """逐轮训练并在验证集上选最佳 NMSE 权重。"""

    def __init__(self, model, device, optimizer, criterion, scheduler, save_path,
                 checkpoint_metadata=None):
        self.model, self.device, self.optimizer = model, device, optimizer
        self.criterion, self.scheduler = criterion, scheduler
        self.save_path = Path(save_path)
        self.checkpoint_metadata = checkpoint_metadata or {}

    def loop(self, epochs, train_loader, val_loader):
        best, history = float("inf"), []
        tester = Tester(self.model, self.device, self.criterion)
        feedback = hasattr(self.model, "training_loss")
        train_metric = "train_cluster_mse" if feedback and self.model.eg is not None else "train_mse"
        for epoch in range(1, epochs + 1):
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
            val = tester(val_loader)
            record = {"epoch": epoch, train_metric: total / count, "steps": steps, "validation": val}
            history.append(record)
            logger.info(json.dumps(record))
            if val["nmse_db"] < best:
                best = val["nmse_db"]
                torch.save({
                    "epoch": epoch, "state_dict": self.model.state_dict(),
                    "optimizer": self.optimizer.state_dict(), "scheduler": self.scheduler.state_dict(),
                    "best_nmse": {"nmse": best, "epoch": epoch}, "selection_split": "validation",
                    **self.checkpoint_metadata,
                }, self.save_path / "best_nmse.pth")
        return history
