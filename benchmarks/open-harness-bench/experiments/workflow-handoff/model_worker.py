# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["mlx-lm==0.32.2", "mlx==0.32.4", "transformers==5.24.0"]
# ///
"""Local inference process. Receives only messages, seed and per-call limits."""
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


def main():
    snapshot = snapshot_download(MODEL, revision=REVISION, local_files_only=True,
                                 allow_patterns=["*.safetensors", "*.json", "*.jinja", "*.txt"])
    model, tokenizer = load(snapshot)
    emit({"model": MODEL, "revision": REVISION})
    for row in sys.stdin:
        request = json.loads(row)
        prompt = tokenizer.apply_chat_template(request["messages"], tokenize=False,
                                               add_generation_prompt=True, enable_thinking=False)
        prompt = tokenizer.encode(prompt, add_special_tokens=False)
        if len(prompt) > request["input_limit"]:
            emit({"status": "input_limit", "input_tokens": len(prompt), "output_tokens": 0})
            continue
        mx.random.seed(request["seed"])
        output = []
        for chunk in stream_generate(model, tokenizer, prompt=prompt,
                                     sampler=make_sampler(temp=0.2),
                                     max_tokens=request["output_limit"]):
            output.append(chunk.text)
        emit({"status": "completed", "text": "".join(output), "input_tokens": len(prompt),
              "output_tokens": chunk.generation_tokens if output else 0})


if __name__ == "__main__":
    main()
