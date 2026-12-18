"""Stand-in for midas_diffract in tests of _forward_count_runner (not physics):
three FCC rings, spots at reproducible pseudo-random omega/eta per grain."""
import math

import torch

__version__ = "fake"
RINGS = (((1, 1, 1), 8, 0.040), ((2, 0, 0), 6, 0.046), ((2, 2, 0), 12, 0.065))


def hkls_for_forward_model(sg, lattice, wavelength_A=0.0, two_theta_max_deg=30.0):
    hk, th = [], []
    for h, m, t in RINGS:
        for _ in range(m):
            hk.append(list(h)); th.append(t)
    hi = torch.tensor(hk, dtype=torch.float64)
    return hi.clone(), torch.tensor(th, dtype=torch.float64), hi


class HEDMGeometry:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Spots:
    def __init__(self, omega, eta, valid):
        self.omega, self.eta, self.valid = omega, eta, valid


def spots_for(n, m, seed=7):
    g = torch.Generator().manual_seed(seed)
    om = (torch.rand((n, m), generator=g, dtype=torch.float64) * 2 - 1) * math.pi
    et = (torch.rand((n, m), generator=g, dtype=torch.float64) * 2 - 1) * math.pi
    omega = torch.cat([om, ((om + math.pi) % (2 * math.pi)) - math.pi])
    eta = torch.cat([et, -et])
    return omega, eta, torch.ones_like(omega)


class HEDMForwardModel:
    def __init__(self, hkls, thetas, geometry, hkls_int=None):
        self.m = hkls.shape[0]

    def __call__(self, euler, pos):
        return _Spots(*spots_for(euler.shape[0], self.m))
