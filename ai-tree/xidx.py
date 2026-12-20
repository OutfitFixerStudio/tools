"""Build cached index of rel32 candidates: (target, site) for targets in .rdata/.data and .text call/jmp targets."""
import os, sys, numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from h3re import *
img = image()
s, t = img._text
t = t.astype(np.int64)
rel = t[:-3] | (t[1:-2] << 8) | (t[2:-1] << 16) | (t[3:] << 24)
rel = np.where(rel >= 1 << 31, rel - (1 << 32), rel)
pos = np.arange(len(rel), dtype=np.int64) + s
sites, tgts = [], []
for extra in (0, 1, 4):
    tg = pos + 4 + extra + rel
    ok = np.zeros(len(tg), bool)
    for sec in (".rdata", ".data", ".text"):
        a, n = img.sec(sec); ok |= (tg >= a) & (tg < a + n)
    sites.append(pos[ok]); tgts.append(tg[ok])
sites = np.concatenate(sites); tgts = np.concatenate(tgts)
o = np.argsort(tgts, kind="stable")
os.makedirs(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"), exist_ok=True)
np.savez(os.environ.get("H3_XIDX", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "xidx.npz")), site=sites[o], tgt=tgts[o])
print(len(sites))
