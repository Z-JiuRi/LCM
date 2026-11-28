"""张量加载和 CPU/GPU DataLoader 共用组件。"""

import math

import torch
from torch.utils.data import DataLoader, TensorDataset


class PreFetcher:
    """在 CUDA 流上预取下一个 batch，减少数据拷贝等待；只在 GPU 训练（pin_memory）时启用。"""

    def __init__(self, loader):
        self.ori_loader = loader
        self.len = len(loader)
        self.dataset = loader.dataset
        self.stream = torch.cuda.Stream()
        self.next_input = None

    def preload(self):
        try:
            self.next_input = next(self.loader)
        except StopIteration:
            self.next_input = None
            return

        with torch.cuda.stream(self.stream):
            for idx, tensor in enumerate(self.next_input):
                self.next_input[idx] = tensor.cuda(non_blocking=True)


    def __len__(self):
        return self.len

    def __iter__(self):
        self.loader = iter(self.ori_loader)
        self.preload()
        return self

    def __next__(self):
        torch.cuda.current_stream().wait_stream(self.stream)
        input = self.next_input
        if input is None:
            raise StopIteration
        for tensor in input:
            tensor.record_stream(torch.cuda.current_stream())
        self.preload()
        return input


def read_tensor(path):
    """读取一个实值 CSI 张量，尚不检查形状。"""
    tensor = torch.load(path, weights_only=True, map_location="cpu")
    if not isinstance(tensor, torch.Tensor) or tensor.is_complex():
        raise ValueError(f"{path}: expected a real-valued CSI tensor")
    return tensor


def shape_tensor(tensor, shape, path):
    """把 [N,C,NT,NC] 或展平的 [N,C·NT·NC] 张量核对为指定形状的 float32。"""
    if tensor.ndim == 2 and tensor.shape[1] == math.prod(shape):
        tensor = tensor.reshape(len(tensor), *shape)
    if tensor.ndim != 4 or tuple(tensor.shape[1:]) != shape:
        raise ValueError(f"{path}: expected shape [N,{shape}], got {tuple(tensor.shape)}")
    return tensor.to(torch.float32)


def make_loader(tensor, split, batch_size, workers, pin_memory):
    loader = DataLoader(
        TensorDataset(tensor), batch_size=batch_size, shuffle=split == "train",
        num_workers=workers, pin_memory=pin_memory,
    )
    return PreFetcher(loader) if pin_memory else loader
