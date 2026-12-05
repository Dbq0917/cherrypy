"""Allow execution via ``python -m site_release``."""

from __future__ import annotations

from site_release.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
