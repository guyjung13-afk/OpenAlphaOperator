"""Compare the base model with the LoRA adapter on held-out public examples.

CPU only. Greedy decoding. Scores exact sentence match, number match, and
whether an unavailable reading stayed unavailable.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from spire_reactor.finetune.cpu_load import (
    DEFAULT_MODEL,
    force_cpu,
    load_causal_lm,
    load_tokenizer,
    resolve_threads,
)
from spire_reactor.finetune.examples import load_jsonl, rate, score_pair

DEFAULT_MAX_NEW_TOKENS = 64


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compare base and fine-tuned answers on held-out examples.")
    parser.add_argument("--eval", required=True, help="eval.jsonl from build_dataset")
    parser.add_argument("--adapter", required=True, help="Adapter directory written by train_lora")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--output", default="artifacts/finetune/eval.json")
    parser.add_argument("--max-new-tokens", type=int, default=DEFAULT_MAX_NEW_TOKENS)
    parser.add_argument("--threads", type=int, default=0, help="CPU threads. 0 leaves one core free.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.max_new_tokens < 1:
        print("max-new-tokens must be positive")
        return 1
    adapter = Path(args.adapter)
    if not adapter.is_dir():
        print(f"Adapter directory not found: {adapter}")
        return 1
    eval_path = Path(args.eval)
    if not eval_path.is_file():
        print(f"Eval file not found: {eval_path}")
        return 1
    rows = load_jsonl(eval_path)
    if not rows:
        print(f"No eval examples in {args.eval}")
        return 1
    threads = resolve_threads(args.threads)
    force_cpu(threads)
    import torch
    from peft import PeftModel

    torch.set_num_threads(threads)
    print(f"model: {args.model}", flush=True)
    print(f"device: cpu  threads: {threads}  examples: {len(rows)}", flush=True)
    tokenizer = load_tokenizer(args.model)
    base = load_causal_lm(args.model)
    base.eval()
    base_preds = [_generate(base, tokenizer, row, args.max_new_tokens) for row in rows]
    tuned = PeftModel.from_pretrained(base, adapter)
    tuned.to("cpu")
    tuned.eval()
    tuned_preds = [_generate(tuned, tokenizer, row, args.max_new_tokens) for row in rows]

    report_rows: list[dict[str, Any]] = []
    for row, base_text, tuned_text in zip(rows, base_preds, tuned_preds):
        gold = str(row.get("gold") or "")
        report_rows.append(
            {
                "id": row.get("id"),
                "source": row.get("source"),
                "task": row.get("task"),
                "gold": gold,
                "base": base_text,
                "finetuned": tuned_text,
                "base_score": score_pair(gold, base_text),
                "finetuned_score": score_pair(gold, tuned_text),
            }
        )
    summary = {
        "model_id": args.model,
        "adapter": str(adapter),
        "device": "cpu",
        "examples": len(report_rows),
        "base": _summary(report_rows, "base_score"),
        "finetuned": _summary(report_rows, "finetuned_score"),
        "rows": report_rows,
    }
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    _print_summary(summary)
    print(f"wrote {out_path}", flush=True)
    return 0


def _generate(model: Any, tokenizer: Any, row: dict[str, Any], max_new_tokens: int) -> str:
    import torch

    messages = row.get("messages") or []
    prompt_messages = [message for message in messages if message.get("role") != "assistant"]
    prompt = tokenizer.apply_chat_template(prompt_messages, tokenize=False, add_generation_prompt=True)
    inputs = tokenizer(prompt, return_tensors="pt", add_special_tokens=False)
    inputs = {key: value.to("cpu") for key, value in inputs.items()}
    with torch.inference_mode():
        output = model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=False,
            pad_token_id=tokenizer.pad_token_id,
            eos_token_id=tokenizer.eos_token_id,
        )
    new_tokens = output[0, inputs["input_ids"].shape[-1] :]
    return tokenizer.decode(new_tokens, skip_special_tokens=True).strip()


def _summary(rows: list[dict[str, Any]], key: str) -> dict[str, float | int | None]:
    return {
        "exact": rate([row[key]["exact"] for row in rows]),
        "number_match": rate([row[key]["number_match"] for row in rows]),
        "unavailable": rate([row[key]["unavailable"] for row in rows]),
    }


def _print_summary(summary: dict[str, Any]) -> None:
    print(f"examples {summary['examples']}", flush=True)
    for name in ("base", "finetuned"):
        scores = summary[name]
        print(
            f"{name:10} exact {_fmt(scores['exact'])}  "
            f"number {_fmt(scores['number_match'])}  "
            f"unavailable {_fmt(scores['unavailable'])}",
            flush=True,
        )


def _fmt(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2f}"


if __name__ == "__main__":
    raise SystemExit(main())
