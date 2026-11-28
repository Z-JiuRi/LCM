"""原 UniversalCSI 的解码器（TransNet、CNN 残差、Hybrid），均为 [N,code_dim] → [N,2,nt,nc]。"""

from .cnn_residual import CNNResidualDecoder, CNNRefinementHead
from .hybrid import HybridDecoder
from .transnet import TransNetDecoder
