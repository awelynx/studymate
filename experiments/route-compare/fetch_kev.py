"""Fetch only the files needed for the pinned Kev-0.8B MLX run."""

from pathlib import Path

from huggingface_hub import snapshot_download


KEV_REPO = "jaredpalmer/kev-0.8b"
KEV_SHA = "bf75a6a8848ea6960ff2ed108d9ed44c2941174f"
BASE_REPO = "Qwen/Qwen3.5-0.8B-Base"
BASE_SHA = "dc7cdfe2ee4154fa7e30f5b51ca41bfa40174e68"


def fetch(repo, revision, files):
    snapshot = Path(snapshot_download(repo, revision=revision, allow_patterns=files))
    for file in files:
        print(f"{repo}@{revision} {file} {(snapshot / file).stat().st_size} bytes")


if __name__ == "__main__":
    fetch(KEV_REPO, KEV_SHA,
          ["adapter_config.json", "adapter_model.safetensors", "head.pt"])
    fetch(BASE_REPO, BASE_SHA,
          ["config.json", "model.safetensors-00001-of-00001.safetensors",
           "tokenizer.json", "tokenizer_config.json"])
