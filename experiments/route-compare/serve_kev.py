"""Use Kev's published server with only the two pinned, pre-fetched snapshots."""

from pathlib import Path
from unittest.mock import patch

from huggingface_hub import hf_hub_download
from kev.serve import main

from fetch_kev import BASE_REPO, BASE_SHA, KEV_REPO, KEV_SHA


def resolve_cached(run):
    # The upstream resolver asks for every JSON in a repository, even offline.
    # Point it at the cached snapshot directory without asking for ancillary files.
    repo, revision, anchor = {
        f"{KEV_REPO}@{KEV_SHA}": (KEV_REPO, KEV_SHA, "head.pt"),
        f"{BASE_REPO}@{BASE_SHA}": (BASE_REPO, BASE_SHA, "config.json"),
    }[run]
    path = hf_hub_download(repo, anchor, revision=revision, local_files_only=True)
    return str(Path(path).parent)


if __name__ == "__main__":
    with patch("kev.checkpoint.resolve_run", resolve_cached):
        main()
