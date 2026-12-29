#!/usr/bin/env python3
"""Reset the panel administrator to the documented default account."""

from __future__ import annotations

import sys
from pathlib import Path


def _admins_module_dir() -> Path:
    here = Path(__file__).resolve()
    candidates = [
        Path("/opt/awg-uplink/webui"),
        here.parent.parent / "webui",
        Path("/opt/awg-uplink/webui"),
    ]
    for path in candidates:
        if (path / "admins.py").is_file():
            return path
    return candidates[0]


def main() -> int:
    module_dir = _admins_module_dir()
    sys.path.insert(0, str(module_dir))
    import admins  # noqa: E402

    return admins.cli(["reset"])


if __name__ == "__main__":
    raise SystemExit(main())
