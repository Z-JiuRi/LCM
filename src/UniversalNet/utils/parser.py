"""基础训练的命令行参数（已删除 adapter、教师监督等分支）。"""
import argparse


def parse_args():
    p = argparse.ArgumentParser(description='UniversalCSI basic encoder/decoder training')
    for name in ('train_path', 'val_path', 'test_path'):
        p.add_argument('--' + name, required=True)
    p.add_argument('--exp_name', default='basic')
    p.add_argument('--output_root', default='exps')
    p.add_argument('--encoder', default='transnet', choices=['csinet', 'cnn', 'cbam_cnn', 'crnet', 'clnet', 'transnet', 'resnet', 'dscnn', 'convnext', 'mlp_mixer', 'attention_cnn', 'swin', 'mlp_ae', 'sparse_resnet'])
    p.add_argument('--decoder', default='transnet', choices=['transnet', 'cnn_residual', 'hybrid'])
    for name, default in [('channel', 2), ('nt', 32), ('nc', 32), ('cr', 4), ('d_model', 64), ('dim_feedforward', 2048), ('hidden', 16), ('num_blocks', 2), ('epochs', 200), ('batch_size', 256), ('workers', 0), ('seed', 42), ('torch_num_threads', 4)]:
        p.add_argument('--' + name, type=int, default=default)
    p.add_argument('--lr_init', type=float, default=2e-4)
    p.add_argument('--weight_decay', type=float, default=1e-3)
    p.add_argument('--scheduler', choices=['const', 'cosine'], default='cosine')
    p.add_argument('--cpu', action='store_true')
    p.add_argument('--gpu', type=int, default=0)
    p.add_argument('--evaluate', action='store_true')
    p.add_argument('--pretrained')
    args = p.parse_args()
    for name in ('channel', 'nt', 'nc', 'cr', 'd_model', 'dim_feedforward', 'hidden', 'num_blocks', 'epochs', 'batch_size', 'torch_num_threads'):
        if getattr(args, name) <= 0:
            p.error(name + ' must be positive')
    if args.workers < 0:
        p.error('workers must be nonnegative')
    if args.evaluate and not args.pretrained:
        p.error('--evaluate requires --pretrained')
    return args
