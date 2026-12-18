"""Preserve the replaceable broker chain cache without changing the production writer."""

import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
import zlib
from contextlib import closing
from pathlib import Path


def store(folder, raw):
    """Publish an immutable file once, verifying any pre-existing duplicate."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(raw).hexdigest()
    target = folder / (key + ".json.gz")
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            staged = Path(tmp) / "data"
            staged.write_bytes(gzip.compress(raw, mtime=0))
            try:
                os.link(staged, target)
            except FileExistsError:
                pass
    if target.is_symlink():
        raise ValueError("archive checksum mismatch")
    try:
        stored = gzip.decompress(target.read_bytes())
    except (OSError, EOFError, ValueError, zlib.error) as exc:
        raise ValueError("archive object unreadable") from exc
    if stored != raw:
        raise ValueError("archive checksum mismatch")
    return key


def capture(path, folder):
    keys = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        for row in db.execute("""SELECT ticker,expiration,right,stock_price,source,as_of,chain_json
                                 FROM option_chain_snapshots WHERE source='broker'"""):
            data = dict(row)
            data["chain"] = json.loads(data.pop("chain_json"))
            if data["chain"].get("options"):
                keys.append(store(folder, json.dumps(data, sort_keys=True, allow_nan=False).encode()))
    return sorted(keys)
