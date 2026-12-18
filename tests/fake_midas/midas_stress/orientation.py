import torch


def orient_mat_to_euler(om):
    return torch.zeros((om.shape[0], 3), dtype=torch.float64)
