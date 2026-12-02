"""Overlay predicted LaB6 rings on the caked image (excerpt)."""
import numpy as np
from apexa_lib import read_params

p = read_params("refined_params.txt")
lsd, px = p["Lsd"], p["px"]
# detector centre for the cake transform (y, z) in pixels
center = (962.83, 1002.46)


def cake(img, center, r_bins, eta_bins):
    yc, zc = center
    yy, zz = np.meshgrid(np.arange(img.shape[1]), np.arange(img.shape[0]))
    r = np.hypot(yy - yc, zz - zc)
    eta = np.degrees(np.arctan2(yy - yc, zz - zc))
    return np.histogram2d(r.ravel(), eta.ravel(), [r_bins, eta_bins], weights=img.ravel())[0]
