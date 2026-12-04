"""Load the fine-tune model on CPU. PyTorch is imported only when called."""

from __future__ import annotations

import os

# Apache-2.0 instruct model, 494,032,768 parameters. Inside 0.5B-1.5B, and the
# smallest in that band so an fp32 CPU LoRA run can finish in a few hours.
DEFAULT_MODEL = "Qwen/Qwen2.5-0.5B-Instruct"
MODEL_LICENSE = "Apache-2.0"
MODEL_PARAMETERS = 494_032_768
MIN_PARAMETERS = 400_000_000
MAX_PARAMETERS = 1_600_000_000

WHY_THIS_MODEL = (
    f"{DEFAULT_MODEL} is {MODEL_LICENSE}, public, and {MODEL_PARAMETERS:,} parameters. "
    "That is inside the 0.5B-1.5B band. The 0.5B size is the one that can finish an "
    "fp32 LoRA run on CPU in a few hours. Qwen2.5-1.5B is the same license and about "
    "three times the step time. Gemma is not Apache-2.0."
)


def resolve_threads(requested: int | None) -> int:
    """Use the requested count, or every core but one."""
    if requested and requested > 0:
        return requested
    cores = os.cpu_count() or 1
    return max(1, cores - 1)


def force_cpu(threads: int) -> None:
    """Hide CUDA and ROCm devices before PyTorch is imported."""
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ["HIP_VISIBLE_DEVICES"] = ""
    os.environ["ROCR_VISIBLE_DEVICES"] = ""
    text = str(max(1, threads))
    os.environ["OMP_NUM_THREADS"] = text
    os.environ["MKL_NUM_THREADS"] = text
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


def parameter_count(model: object) -> int:
    total = 0
    for param in model.parameters():  # type: ignore[attr-defined]
        total += int(param.numel())
    return total


def require_small_model(model: object, model_id: str) -> int:
    total = parameter_count(model)
    if not MIN_PARAMETERS <= total <= MAX_PARAMETERS:
        raise SystemExit(
            f"Refusing to train {model_id}: {total} parameters is outside "
            f"{MIN_PARAMETERS}-{MAX_PARAMETERS}."
        )
    return total


def load_causal_lm(model_id: str):
    """Load a causal LM in fp32 on CPU. Tries the current and previous transformers argument names."""
    import torch
    from transformers import AutoModelForCausalLM

    attempts: list[dict[str, object]] = [
        {"dtype": torch.float32, "low_cpu_mem_usage": True},
        {"torch_dtype": torch.float32, "low_cpu_mem_usage": True},
        {"dtype": torch.float32},
        {"torch_dtype": torch.float32},
        {},
    ]
    errors: list[str] = []
    model = None
    for extra in attempts:
        try:
            model = AutoModelForCausalLM.from_pretrained(
                model_id,
                low_cpu_mem_usage=True,
                **extra,
            )
            break
        except TypeError as exc:
            errors.append(str(exc))
    if model is None:
        raise RuntimeError("Could not load the model on CPU: " + "; ".join(errors))
    model.to("cpu")
    return model


def load_tokenizer(model_id: str):
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_id)
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token
    return tokenizer
