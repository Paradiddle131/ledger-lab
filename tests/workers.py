"""How many workers `-n auto` starts: the CPUs, capped by the memory available."""

import os
from collections.abc import Mapping
from pathlib import Path

WORKER_MEMORY = 1 << 30
VARIABLE = "PYTEST_XDIST_AUTO_NUM_WORKERS"


def available_memory(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """Bytes free without swapping, or None where the kernel does not say."""
    try:
        lines = meminfo.read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        name, _, value = line.partition(":")
        if name == "MemAvailable":
            return int(value.split()[0]) * 1024
    return None


def usable_cpus() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count() or 1


def auto_workers(cpus: int, available: int | None) -> int:
    if available is None:
        return max(1, cpus)
    return max(1, min(cpus, available // WORKER_MEMORY))


def count_set(env: Mapping[str, str]) -> bool:
    """Whether the environment sets a count xdist uses; any other value is ignored."""
    try:
        int(env.get(VARIABLE, ""))
    except ValueError:
        return False
    return True
