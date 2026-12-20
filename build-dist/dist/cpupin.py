"""CPU admission + numpy dispatch pin for canonical look builds (reference: the main host i9-10900K = x86-64-v3, no AVX-512).

  cpupin.py --disable-list   (host side, no numpy needed) print the NPY_DISABLE_CPU_FEATURES value this host needs
                             ('' when it has no AVX-512): numpy may then dispatch only X86_V2 / X86_V3 kernels
  cpupin.py --check          (inside the image) exit 0 only if this host may build canonical looks:
                             x86_64, AVX2 + FMA + BMI2 (x86-64-v3) and numpy's effective dispatch == PIN; prints json
"""
import json
import platform
import sys

PIN = ["X86_V2", "X86_V3"]
NEED = {"avx2", "fma", "bmi2", "movbe", "f16c"}
NPY_V4 = ["X86_V4", "AVX512_ICL", "AVX512_SPR"]   # numpy 2.5 dispatch targets above x86-64-v3


def flags():
    try:
        for ln in open("/proc/cpuinfo"):
            if ln.startswith("flags"):
                return set(ln.split(":", 1)[1].split())
    except OSError:
        pass
    return set()


def disable_list():
    return " ".join(NPY_V4) if "avx512f" in flags() else ""


def check():
    f = flags()
    d = {"machine": platform.machine(), "missing": sorted(NEED - f), "avx512": "avx512f" in f}
    try:
        from numpy._core._multiarray_umath import __cpu_dispatch__, __cpu_features__
        d["dispatch"] = [t for t in __cpu_dispatch__ if __cpu_features__.get(t)]
    except Exception as e:   # noqa: BLE001
        d["dispatch"] = f"error {e!r}"
    try:
        for ln in open("/proc/cpuinfo"):
            if ln.startswith("model name"):
                d["cpu"] = ln.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    d["ok"] = d["machine"] == "x86_64" and not d["missing"] and d["dispatch"] == PIN
    print(json.dumps(d))
    return 0 if d["ok"] else 1


if __name__ == "__main__":
    if "--disable-list" in sys.argv:
        print(disable_list())
    else:
        sys.exit(check())
