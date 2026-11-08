"""Download an immutable model snapshot and verify its repository object hashes."""

import argparse
import concurrent.futures
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import urlopen


def download(repository: str, revision: str, destination: Path, hub_url: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("An explicit repository and immutable revision are required")
    origin = urlsplit(hub_url)
    if origin.scheme != "https" or not origin.netloc or origin.username or origin.query or origin.fragment:
        raise ValueError("The model hub must be a trusted HTTPS origin")
    base = hub_url.rstrip("/")
    with urlopen(f"{base}/api/models/{repository}/tree/{revision}?recursive=true", timeout=60) as response:
        entries = json.load(response)
    selected = [entry for entry in entries if entry["type"] == "file"
                and ("/" not in entry["path"] or entry["path"].startswith("1_Pooling/"))
                and entry["path"].endswith((".json", ".model", ".safetensors", ".bin"))]
    if not selected or not any(entry["path"].endswith((".safetensors", ".bin")) for entry in selected):
        raise ValueError("Model snapshot has no supported weights")
    destination.mkdir(parents=True, exist_ok=True)

    def fetch(entry: dict) -> tuple[str, str]:
        name = entry["path"]
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        sha256 = hashlib.sha256()
        git = hashlib.sha1(f"blob {entry['size']}\0".encode())
        size = 0
        with urlopen(f"{base}/{repository}/resolve/{revision}/{quote(name)}", timeout=180) as response, target.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
                sha256.update(chunk)
                git.update(chunk)
                size += len(chunk)
        expected = entry.get("lfs", {}).get("oid")
        if size != entry["size"] or (sha256.hexdigest() != expected if expected else git.hexdigest() != entry["oid"]):
            target.unlink(missing_ok=True)
            raise ValueError(f"Model object verification failed: {name}")
        return name, sha256.hexdigest()

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as workers:
        hashes = dict(workers.map(fetch, selected))
    (destination / "snapshot-provenance.json").write_text(json.dumps({
        "repository": repository, "revision": revision, "sha256": hashes,
    }, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--hub-url", required=True)
    args = parser.parse_args()
    download(args.repository, args.revision, args.destination, args.hub_url)
