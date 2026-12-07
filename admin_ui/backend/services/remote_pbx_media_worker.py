"""Isolated bounded reader for one outbound prompt."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import remote_pbx_media


def main() -> int:
    if len(sys.argv) != 5:
        return 2
    raw_media_root, filename, revision, raw_limit = sys.argv[1:]
    try:
        remote_pbx_media.MEDIA_ROOT = Path(raw_media_root)
        limit = int(raw_limit)
        content = remote_pbx_media.read_media_content(filename, max_bytes=limit)
    except remote_pbx_media.MediaFileTooLargeError:
        return 3
    except (OSError, TypeError, ValueError):
        return 4
    if hashlib.sha256(content).hexdigest() != revision:
        return 5
    sys.stdout.buffer.write(content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
