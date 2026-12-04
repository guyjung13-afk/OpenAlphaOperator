"""CPU LoRA fine-tune on the desk's public feeds.

The dataset builder, trainer, and eval script live here. Importing this
package does not import PyTorch.
"""

from spire_reactor.finetune.examples import (
    SYSTEM_PROMPT,
    Example,
    build_examples,
    keep_example,
    load_jsonl,
    score_pair,
    split_examples,
    write_dataset,
)

__all__ = [
    "SYSTEM_PROMPT",
    "Example",
    "build_examples",
    "keep_example",
    "load_jsonl",
    "score_pair",
    "split_examples",
    "write_dataset",
]
