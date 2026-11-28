"""基础训练用的工具：日志、设备/模型初始化、训练与测试循环、学习率调度。"""

from .logger import logger, setup_logging
from .init import init_device, init_model, load_weights, read_checkpoint
from .solver import Trainer, Tester
from .scheduler import FakeLR, WarmUpCosineAnnealingLR
