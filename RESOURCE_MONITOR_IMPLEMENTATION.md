# Resource Monitor — implementation and agent handover

## Status

Implemented on `feature/resource-monitor`. This feature adds a read-only system monitor to the Clankr top bar. It does not participate in chat generation, agent execution, or streaming.

## Files and ownership

| File | Responsibility |
|---|---|
| `pyggie/home/monitor.py` | CPU/RAM/GPU probes, Ollama model-placement parsing, short-lived snapshot cache |
| `pyggie/home/views.py` | Authenticated JSON view `resource_monitor` |
| `pyggie/home/urls.py` | `/monitor/` route |
| `pyggie/home/templates/home/index.html` | Top-bar summary, expandable panel, polling and rendering |
| `pyggie/home/test_monitor.py` | Parsing, endpoint and authentication tests |
| `requirements.txt` | Adds `psutil` |

## Endpoint contract

`GET /monitor/` (login required) returns JSON:

- `cpu.percent`: average utilization across logical CPUs, percentage.
- `cpu.cores[]`: utilization per logical CPU, percentage.
- `cpu.logical_count`: number of logical CPUs.
- `memory.total/used/available`: bytes; `memory.percent`: percentage.
- `gpu.available/vendor/name`: detected GPU identity and availability.
- `gpu.utilization`: percentage, or null when unsupported/unavailable.
- `gpu.memory_total/memory_used`: MiB, or null.
- `gpu.temperature`: Celsius, or null.
- `models[]`: Ollama models currently resident in memory. `size`, `size_vram`, and `size_cpu` are bytes; `gpu_percent` is the fraction of model memory resident in VRAM.
- `ollama_available`: whether Ollama's `/api/ps` endpoint responded successfully.

The endpoint is read-only. Do not add inference, model-loading, or shell-execution actions to it.

## Hardware adapters and limitations

- CPU and RAM: `psutil`.
- NVIDIA: `nvidia-smi` query, first reported GPU only.
- AMD: Linux `amdgpu` sysfs counters (`gpu_busy_percent`, `mem_info_vram_*`), first detected AMD card.
- Intel and other GPU backends currently report telemetry unavailable rather than fabricating values.
- GPU temperature is currently available only through the NVIDIA adapter.
- GPU probes are best-effort and have a short timeout. Missing drivers/utilities must not break Clankr.

## Model placement interpretation

Ollama `/api/ps` reports `size` and `size_vram`. The monitor calculates:

```text
size_cpu = max(0, size - size_vram)
gpu_percent = 100 * size_vram / size
```

This is a memory-residency estimate, not a count of layers and not a measurement of compute utilization. Do not label it as a precise layer split.

## Polling and performance rules

- Browser polls every 2 seconds.
- Polling pauses while the document is hidden.
- Backend snapshots are process-local and cached for 0.8 seconds to coalesce requests.
- Ollama and NVIDIA probes have short timeouts.
- The panel is hidden by default; the compact CPU/GPU summary remains visible.
- Keep this subsystem independent from chat and agent execution.

## Frontend integration contract

The monitor root is `#resourceMonitor`; the endpoint URL is supplied by Django through `data-endpoint`. Keep the endpoint URL template-generated rather than hardcoding a deployment prefix.

Existing IDs used by the renderer are prefixed with `rm` (`rmCpuValue`, `rmGpuValue`, `rmCores`, `rmModels`, etc.). If changing these IDs, update the renderer in the same commit. Dynamic model names are inserted using `textContent`, not HTML.

## Setup and verification

Install the updated requirements in the application's Python environment:

```bash
python3 -m pip install -r requirements.txt
cd pyggie
python3 manage.py check
python3 manage.py test home
```

No database migration or Ollama configuration change is required. The monitor needs no special permissions beyond normal user access to the relevant sysfs counters and `nvidia-smi`, when applicable.

## Multi-agent coordination

- Treat `monitor.py` as the sole backend owner of telemetry collection.
- Add new GPU vendors as isolated adapter functions returning the existing `gpu` schema.
- Preserve graceful null/unavailable values for unsupported metrics.
- Do not change the endpoint contract without updating this document and tests.
- Avoid editing the main template's monitor block independently from its CSS/JS; all three parts are coupled.
