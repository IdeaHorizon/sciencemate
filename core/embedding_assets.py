"""Install pinned official CPU embedding assets; queries never download them.

Run with --direct to bypass a broken proxy for this installation process only.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
import urllib.request

MODEL = "intfloat/multilingual-e5-small"
REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"


def install(directory, *, direct=False):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if direct else urllib.request.build_opener()
    previous = directory / "source.json"
    existing = json.loads(previous.read_text()) if previous.exists() else {}
    hashes = {}
    for name in ("tokenizer.json", "model.onnx"):
        destination = directory / name
        if destination.exists() and existing.get("revision") == REVISION:
            digest = hashlib.sha256(destination.read_bytes()).hexdigest()
            if existing.get("sha256", {}).get(name) == digest:
                hashes[name] = digest
                continue
        address = f"https://huggingface.co/{MODEL}/resolve/{REVISION}/onnx/{name}"
        temporary = None
        try:
            with opener.open(address, timeout=120) as source, tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
                temporary = Path(stream.name)
                digest = hashlib.sha256()
                size = 0
                while chunk := source.read(1024 * 1024):
                    stream.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if not size:
                raise ValueError(f"Empty embedding asset: {name}")
            os.replace(temporary, destination)
            hashes[name] = digest.hexdigest()
            print(f"Installed {name}: {size} bytes", flush=True)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    metadata = {"model": MODEL, "revision": REVISION, "sha256": hashes,
                "pooling": "attention_mask_mean", "normalization": "l2", "dim": 384}
    pending = directory / "source.json.tmp"
    pending.write_text(json.dumps(metadata, indent=2) + "\n")
    os.replace(pending, directory / "source.json")
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--direct", action="store_true")
    args = parser.parse_args()
    if args.directory is None:
        from core.paths import home
        args.directory = home() / "models" / "multilingual-e5-small-onnx"
    from shared.lib.filelock import exclusive
    args.directory.mkdir(parents=True, exist_ok=True)
    with exclusive(args.directory / ".install.lock"):
        install(args.directory, direct=args.direct)


if __name__ == "__main__":
    main()
