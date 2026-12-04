"""LoRA fine-tune on CPU for the public-desk JSONL.

Default model: Qwen/Qwen2.5-0.5B-Instruct (Apache-2.0, 0.49B parameters).
The run stops at 3 epochs or 80 optimizer steps, whichever comes first.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path
from typing import Any

from spire_reactor.finetune.cpu_load import (
    DEFAULT_MODEL,
    MODEL_LICENSE,
    WHY_THIS_MODEL,
    force_cpu,
    load_causal_lm,
    load_tokenizer,
    require_small_model,
    resolve_threads,
)
from spire_reactor.finetune.examples import labels_from_offsets, load_jsonl

DEFAULT_EPOCHS = 3
DEFAULT_MAX_STEPS = 80
DEFAULT_MAX_LENGTH = 256
DEFAULT_LR = 2e-4
DEFAULT_RANK = 8
DEFAULT_ALPHA = 16
DEFAULT_GRAD_ACCUM = 1
DEFAULT_SEED = 17


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CPU LoRA fine-tune on public desk examples.")
    parser.add_argument("--train", required=True, help="train.jsonl from build_dataset")
    parser.add_argument("--output", required=True, help="Directory for the LoRA adapter")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--epochs", type=int, default=DEFAULT_EPOCHS)
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    parser.add_argument("--max-length", type=int, default=DEFAULT_MAX_LENGTH)
    parser.add_argument("--lr", type=float, default=DEFAULT_LR)
    parser.add_argument("--rank", type=int, default=DEFAULT_RANK)
    parser.add_argument("--alpha", type=int, default=DEFAULT_ALPHA)
    parser.add_argument("--grad-accum", type=int, default=DEFAULT_GRAD_ACCUM)
    parser.add_argument("--threads", type=int, default=0, help="CPU threads. 0 leaves one core free.")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--max-grad-norm", type=float, default=1.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.epochs < 1 or args.max_steps < 1 or args.grad_accum < 1 or args.max_length < 32:
        print("epochs, max-steps, grad-accum, and max-length must be positive (max-length >= 32)")
        return 1
    threads = resolve_threads(args.threads)
    force_cpu(threads)
    import torch
    from peft import LoraConfig, TaskType, get_peft_model

    torch.set_num_threads(threads)
    try:
        torch.set_num_interop_threads(1)
    except RuntimeError:
        pass
    torch.manual_seed(args.seed)

    train_path = Path(args.train)
    if not train_path.is_file():
        print(f"Training file not found: {train_path}")
        return 1
    rows = load_jsonl(train_path)
    if not rows:
        print(f"No training examples in {args.train}")
        return 1

    print(WHY_THIS_MODEL, flush=True)
    print(f"model: {args.model}", flush=True)
    print(f"device: cpu  threads: {threads}  dtype: fp32", flush=True)
    tokenizer = load_tokenizer(args.model)
    base = load_causal_lm(args.model)
    total = require_small_model(base, args.model)
    lora = LoraConfig(
        r=args.rank,
        lora_alpha=args.alpha,
        lora_dropout=0.0,
        bias="none",
        task_type=TaskType.CAUSAL_LM,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
    )
    model = get_peft_model(base, lora)
    if hasattr(model.config, "use_cache"):
        model.config.use_cache = False
    trainable = sum(int(param.numel()) for param in model.parameters() if param.requires_grad)
    print(f"parameters: {total:,} total, {trainable:,} trainable", flush=True)

    encoded, skipped = _encode_all(tokenizer, rows, args.max_length)
    if not encoded:
        print("Every example was skipped. The answer was truncated away or the row had no assistant turn.")
        return 1
    if skipped:
        print(f"skipped {skipped} examples with no answer tokens", flush=True)
    print(
        f"examples: {len(encoded)}  epochs: {args.epochs}  max_steps: {args.max_steps}  "
        f"seq: {args.max_length}",
        flush=True,
    )

    trainable_params = [param for param in model.parameters() if param.requires_grad]
    optimizer = torch.optim.AdamW(trainable_params, lr=args.lr)
    started = time.perf_counter()
    steps, epochs_ran, last_loss = _run_loop(
        model=model,
        optimizer=optimizer,
        encoded=encoded,
        epochs=args.epochs,
        max_steps=args.max_steps,
        grad_accum=args.grad_accum,
        max_grad_norm=args.max_grad_norm,
        seed=args.seed,
        started=started,
    )
    if steps < 1:
        print("No optimizer step ran.")
        return 1

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(out_dir)
    tokenizer.save_pretrained(out_dir)
    elapsed = time.perf_counter() - started
    (out_dir / "run.json").write_text(
        json.dumps(
            {
                "model_id": args.model,
                "license": MODEL_LICENSE,
                "why": WHY_THIS_MODEL,
                "device": "cpu",
                "dtype": "float32",
                "parameters": total,
                "trainable": trainable,
                "threads": threads,
                "epochs_completed": epochs_ran,
                "steps": steps,
                "max_steps": args.max_steps,
                "max_length": args.max_length,
                "rank": args.rank,
                "alpha": args.alpha,
                "learning_rate": args.lr,
                "grad_accum": args.grad_accum,
                "train_examples": len(encoded),
                "last_loss": last_loss,
                "elapsed_sec": round(elapsed, 1),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"saved adapter to {out_dir}  steps {steps}  elapsed_s {elapsed:.1f}", flush=True)
    return 0


def _encode_all(tokenizer: Any, rows: list[dict[str, Any]], max_length: int) -> tuple[list[dict[str, Any]], int]:
    import torch

    encoded: list[dict[str, Any]] = []
    skipped = 0
    for row in rows:
        batch = _encode_row(tokenizer, row, max_length)
        if batch is None:
            skipped += 1
            continue
        encoded.append(
            {
                "input_ids": torch.tensor([batch["input_ids"]], dtype=torch.long),
                "attention_mask": torch.tensor([batch["attention_mask"]], dtype=torch.long),
                "labels": torch.tensor([batch["labels"]], dtype=torch.long),
            }
        )
    return encoded, skipped


def _encode_row(tokenizer: Any, row: dict[str, Any], max_length: int) -> dict[str, list[int]] | None:
    messages = row.get("messages")
    if not isinstance(messages, list) or len(messages) < 2:
        return None
    if messages[-1].get("role") != "assistant":
        return None
    prompt = tokenizer.apply_chat_template(messages[:-1], tokenize=False, add_generation_prompt=True)
    full = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=False)
    if not isinstance(prompt, str) or not isinstance(full, str) or not full.startswith(prompt):
        raise SystemExit("Chat template is not a prefix of the full example. Refusing to train with a bad loss mask.")
    try:
        tokenized = tokenizer(full, add_special_tokens=False, return_offsets_mapping=True)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"Tokenizer cannot return offset mapping, so the loss mask cannot be built: {exc}") from exc
    ids = [int(token) for token in tokenized["input_ids"]]
    offsets = [(int(pair[0]), int(pair[1])) for pair in tokenized["offset_mapping"]]
    labels = labels_from_offsets(ids, offsets, len(prompt))
    if len(ids) > max_length:
        overflow = len(ids) - max_length
        ids = ids[overflow:]
        labels = labels[overflow:]
    if not ids or all(label == -100 for label in labels):
        return None
    return {"input_ids": ids, "attention_mask": [1] * len(ids), "labels": labels}


def _run_loop(
    *,
    model: Any,
    optimizer: Any,
    encoded: list[dict[str, Any]],
    epochs: int,
    max_steps: int,
    grad_accum: int,
    max_grad_norm: float,
    seed: int,
    started: float,
) -> tuple[int, int, float | None]:
    import torch

    trainable = [param for param in model.parameters() if param.requires_grad]
    order = list(range(len(encoded)))
    rng = random.Random(seed)
    step = 0
    epochs_ran = 0
    micro = 0
    last_loss: float | None = None
    optimizer.zero_grad(set_to_none=True)
    model.train()
    try:
        for epoch in range(1, epochs + 1):
            if step >= max_steps:
                break
            epochs_ran = epoch
            rng.shuffle(order)
            for index in order:
                if step >= max_steps:
                    break
                batch = encoded[index]
                outputs = model(
                    input_ids=batch["input_ids"],
                    attention_mask=batch["attention_mask"],
                    labels=batch["labels"],
                )
                loss = outputs.loss
                if loss is None or not torch.isfinite(loss):
                    optimizer.zero_grad(set_to_none=True)
                    micro = 0
                    print(f"skip non-finite loss at epoch {epoch}", flush=True)
                    continue
                (loss / grad_accum).backward()
                micro += 1
                if micro < grad_accum:
                    continue
                torch.nn.utils.clip_grad_norm_(trainable, max_grad_norm)
                optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                micro = 0
                step += 1
                last_loss = float(loss.item())
                elapsed = time.perf_counter() - started
                print(
                    f"step {step}/{max_steps} epoch {epoch} loss {last_loss:.4f} elapsed_s {elapsed:.1f}",
                    flush=True,
                )
    except KeyboardInterrupt:
        print("interrupted; keeping the steps that finished", flush=True)
    if micro and step < max_steps:
        torch.nn.utils.clip_grad_norm_(trainable, max_grad_norm)
        optimizer.step()
        optimizer.zero_grad(set_to_none=True)
        step += 1
    return step, epochs_ran, last_loss


if __name__ == "__main__":
    raise SystemExit(main())
