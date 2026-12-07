"""Lightweight host and Ollama resource telemetry for Clankr."""
from __future__ import annotations

import glob
import os
import subprocess
import threading
import time

import psutil
import requests

from . import ollama

_CACHE_SECONDS = 0.8
_lock = threading.Lock()
_cached_at = 0.0
_cached_payload = None


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _nvidia_gpu():
    command = [
        "nvidia-smi",
        "--query-gpu=name,utilization.gpu,memory.total,memory.used,temperature.gpu",
        "--format=csv,noheader,nounits",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=1.5, check=True)
        line = next((line for line in result.stdout.splitlines() if line.strip()), "")
        columns = [part.strip() for part in line.split(",")]
        if len(columns) < 5:
            return None
        return {
            "available": True, "vendor": "NVIDIA", "name": columns[0],
            "utilization": _number(columns[1]),
            "memory_total": _number(columns[2]), "memory_used": _number(columns[3]),
            "temperature": _number(columns[4]), "memory_unit": "MiB",
        }
    except (OSError, subprocess.SubprocessError):
        return None


def _amd_gpu():
    """Read Linux amdgpu sysfs counters without invoking a heavyweight utility."""
    for device in sorted(glob.glob("/sys/class/drm/card[0-9]/device")):
        try:
            with open(os.path.join(device, "vendor"), encoding="ascii") as stream:
                vendor = stream.read().strip().lower()
            if vendor != "0x1002":
                continue

            def read_int(filename):
                try:
                    with open(os.path.join(device, filename), encoding="ascii") as stream:
                        return int(stream.read().strip())
                except (OSError, ValueError):
                    return None

            used = read_int("mem_info_vram_used")
            total = read_int("mem_info_vram_total")
            return {
                "available": True, "vendor": "AMD", "name": "AMD GPU",
                "utilization": read_int("gpu_busy_percent"),
                "memory_total": round(total / (1024 ** 2), 1) if total is not None else None,
                "memory_used": round(used / (1024 ** 2), 1) if used is not None else None,
                "temperature": None, "memory_unit": "MiB",
            }
        except OSError:
            continue
    return None


def _gpu_metrics():
    return _nvidia_gpu() or _amd_gpu() or {
        "available": False, "vendor": None, "name": None, "utilization": None,
        "memory_total": None, "memory_used": None, "temperature": None,
        "memory_unit": "MiB",
    }


def _model_metrics():
    """Use Ollama's /api/ps size and size_vram fields for memory placement."""
    try:
        response = requests.get(f"{ollama.OLLAMA_BASE}/api/ps", timeout=1.5)
        response.raise_for_status()
        payload = response.json()
        models = []
        for model in payload.get("models", []):
            size = max(0, int(model.get("size") or 0))
            size_vram = max(0, int(model.get("size_vram") or 0))
            size_vram = min(size_vram, size) if size else size_vram
            models.append({
                "name": str(model.get("name") or model.get("model") or "Unknown model"),
                "size": size,
                "size_vram": size_vram,
                "size_cpu": max(0, size - size_vram),
                "gpu_percent": round(100 * size_vram / size, 1) if size else None,
            })
        return models, True
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        return [], False


def _collect():
    per_core = psutil.cpu_percent(interval=None, percpu=True)
    cpu = {
        "percent": round(sum(per_core) / len(per_core), 1) if per_core else 0.0,
        "cores": [round(value, 1) for value in per_core],
        "logical_count": len(per_core),
    }
    memory = psutil.virtual_memory()
    models, ollama_available = _model_metrics()
    return {
        "cpu": cpu,
        "memory": {
            "total": int(memory.total), "used": int(memory.used),
            "available": int(memory.available), "percent": round(memory.percent, 1),
        },
        "gpu": _gpu_metrics(),
        "models": models,
        "ollama_available": ollama_available,
    }


def get_metrics():
    """Return a short-lived process-local snapshot to coalesce browser polling."""
    global _cached_at, _cached_payload
    now = time.monotonic()
    with _lock:
        if _cached_payload is not None and now - _cached_at < _CACHE_SECONDS:
            return _cached_payload
        try:
            payload = _collect()
        except Exception:
            payload = {
                "cpu": {"percent": None, "cores": [], "logical_count": 0},
                "memory": {"total": 0, "used": 0, "available": 0, "percent": None},
                "gpu": {"available": False, "vendor": None, "name": None,
                        "utilization": None, "memory_total": None, "memory_used": None,
                        "temperature": None, "memory_unit": "MiB"},
                "models": [], "ollama_available": False,
            }
        _cached_at, _cached_payload = now, payload
        return payload
