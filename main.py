"""Sandbox entrypoint for predicted-stocks-week-01.

Copies ``PREDICTED.json`` located beside this file to
``$MAKEFUN_OUTPUT_DIR/PREDICTED.json`` (defaulting to ``/output/PREDICTED.json``)
as a byte-identical file with mode ``0644``. Performs no network I/O.
"""

from __future__ import annotations

import os
from pathlib import Path


def main() -> int:
    """Copy PREDICTED.json beside main.py into the output directory."""
    src = Path(__file__).resolve().parent / "PREDICTED.json"
    if not src.is_file():
        raise FileNotFoundError(f"Missing required receipt file: {src}")

    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    output_dir.mkdir(parents=True, exist_ok=True)
    dst = output_dir / "PREDICTED.json"

    data = src.read_bytes()
    dst.write_bytes(data)
    os.chmod(dst, 0o644)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
