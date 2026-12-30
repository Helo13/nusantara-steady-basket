"""Sandbox entrypoint for make.fun bounty predicted-stocks-week-01.

Sandbox contract:
- Runs under Python 3.13 using the standard library only.
- Performs no network I/O and no trading activity.
- Resolves ``PREDICTED.json`` relative to ``__file__`` (never ``cwd``).
- Atomically copies ``PREDICTED.json`` into ``$MAKEFUN_OUTPUT_DIR/PREDICTED.json``
  (defaulting to ``/output/PREDICTED.json``) via a temp file in the output
  directory followed by ``os.replace``.
- Preserves byte-identical contents and sets permissions to mode ``0644``
  before moving the file into place.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def main() -> int:
    """Atomically copy PREDICTED.json beside main.py into the output directory."""
    src = Path(__file__).resolve().parent / "PREDICTED.json"
    if not src.is_file():
        raise FileNotFoundError(f"Missing required receipt file: {src}")

    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    output_dir.mkdir(parents=True, exist_ok=True)
    dst = output_dir / "PREDICTED.json"

    data = src.read_bytes()
    fd, tmp_name = tempfile.mkstemp(
        dir=str(output_dir), prefix=".PREDICTED-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, dst)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
