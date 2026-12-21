#!/usr/bin/env python3
"""Probe the MLX build and the DSv4.1 model config on a Studio (run with the exo venv python)."""
import json
import os

import mlx.core as mx

print("mlx", mx.__version__ if hasattr(mx, "__version__") else "?", "| device", mx.default_device())
print("has gather_qmm:", hasattr(mx, "gather_qmm"), "| has quantized_matmul:", hasattr(mx, "quantized_matmul"))
try:
    print("metal memory limit GiB:", round(mx.metal.device_info().get("max_recommended_working_set_size", 0) / 2**30, 1))
except Exception as e:  # noqa: BLE001
    print("device_info failed", repr(e))
d = os.path.expanduser("~/.exo/models/dealignai--DeepSeek-V4.1-Flash-UNCENSORED-EXL3-2.9bpw/config.json")
cfg = json.load(open(d))
keys = ["hidden_size", "moe_intermediate_size", "n_routed_experts", "num_experts_per_tok", "n_shared_experts", "num_hidden_layers", "q_lora_rank",
        "num_attention_heads", "head_dim", "index_n_heads", "hc_mult", "scoring_func", "topk_method", "routed_scaling_factor", "norm_topk_prob"]
print({k: cfg.get(k) for k in keys if k in cfg})
print("quantization_config:", json.dumps(cfg.get("quantization_config", cfg.get("quantization")), default=str)[:300])
