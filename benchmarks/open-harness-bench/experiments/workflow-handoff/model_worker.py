# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["mlx-lm==0.32.2", "mlx==0.32.4", "transformers==5.24.0"]
# ///
"""Local inference process. Receives only messages, seed and per-call limits."""
import argparse
import json
import sys

import mlx.core as mx
from huggingface_hub import snapshot_download
from mlx_lm import load, stream_generate
from mlx_lm.sample_utils import make_sampler

MODEL = "mlx-community/Qwen3-1.7B-4bit"
REVISION = "3b1b1768f8f8cf8351c712464f906e86c2b8269e"


def emit(value):
    print(json.dumps(value), flush=True)


def constrain_actions(tokenizer, prompt_length, actions):
    choices = [tuple(tokenizer.encode(action, add_special_tokens=False)) for action in actions]
    eos = tuple(tokenizer.eos_token_ids)
    if not choices or not eos or any(not choice for choice in choices):
        raise ValueError("Constrained decoding requires nonempty actions and an end token")

    def mask(tokens, logits):
        prefix = tuple(tokens.tolist()[prompt_length:])
        next_tokens = set()
        for choice in choices:
            if choice[:len(prefix)] == prefix:
                next_tokens.update(eos if len(choice) == len(prefix) else (choice[len(prefix)],))
        if not next_tokens:
            return logits  # MLX can precompute the next step after the stop token.
        indices = mx.arange(logits.shape[-1])
        allowed = (indices[:, None] == mx.array(sorted(next_tokens))[None, :]).any(axis=-1)
        return mx.where(allowed, logits, -float("inf"))

    return [mask]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--revision", default=REVISION)
    args = parser.parse_args()
    snapshot = snapshot_download(args.model, revision=args.revision, local_files_only=True,
                                 allow_patterns=["*.safetensors", "*.json", "*.jinja", "*.txt"])
    model, tokenizer = load(snapshot)
    emit({"model": args.model, "revision": args.revision})
    for row in sys.stdin:
        request = json.loads(row)
        prompt = tokenizer.apply_chat_template(request["messages"], tokenize=False,
                                               add_generation_prompt=True, enable_thinking=False)
        prompt = tokenizer.encode(prompt, add_special_tokens=False)
        if len(prompt) > request["input_limit"]:
            emit({"status": "input_limit", "input_tokens": len(prompt), "output_tokens": 0})
            continue
        mx.random.seed(request["seed"])
        options = {}
        if "allowed_actions" in request:
            options["logits_processors"] = constrain_actions(tokenizer, len(prompt), request["allowed_actions"])
        output = []
        for chunk in stream_generate(model, tokenizer, prompt=prompt,
                                     sampler=make_sampler(temp=0.2),
                                     max_tokens=request["output_limit"], **options):
            output.append(chunk.text)
        emit({"status": "completed", "text": "".join(output), "input_tokens": len(prompt),
              "output_tokens": chunk.generation_tokens if output else 0})


if __name__ == "__main__":
    main()
