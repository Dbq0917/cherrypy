r"""Command-line entry point for the product pagination demo service.

Examples::

    python -m product_pagination --port 8090
    python -m product_pagination --port 8090 --seed-count 25 \\
        --data-dir /tmp/product-pagination-cache

Environment overrides: ``PP_HOST``, ``PP_PORT``,
``PRODUCT_PAGINATION_DATA_DIR``, ``PRODUCT_DEMO_COUNT``.
"""

from __future__ import annotations

import argparse
import os
from typing import TYPE_CHECKING

import cherrypy

if TYPE_CHECKING:
    from collections.abc import Sequence

from .app import (
    DEFAULT_PAGE_SIZE,
    DEFAULT_SEED_COUNT,
    DEFAULT_TTL_SECONDS,
    create_app,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m product_pagination',
        description='Snapshot-consistent CherryPy product list demo.',
    )
    parser.add_argument(
        '--host',
        default=os.environ.get('PP_HOST', '127.0.0.1'),
        help='bind host (default: 127.0.0.1)',
    )
    parser.add_argument(
        '--port',
        type=int,
        default=int(os.environ.get('PP_PORT', '8090')),
        help='bind port (default: 8090)',
    )
    parser.add_argument(
        '--data-dir',
        default=os.environ.get('PRODUCT_PAGINATION_DATA_DIR'),
        help='directory for snapshot/session batch journals and secret key',
    )
    parser.add_argument(
        '--seed-count',
        type=int,
        default=int(
            os.environ.get('PRODUCT_DEMO_COUNT', str(DEFAULT_SEED_COUNT))
        ),
        help='number of deterministic demo products to seed (default: 32000)',
    )
    parser.add_argument(
        '--page-size',
        type=int,
        default=DEFAULT_PAGE_SIZE,
        help='default page size (default: 20)',
    )
    parser.add_argument(
        '--ttl-seconds',
        type=float,
        default=DEFAULT_TTL_SECONDS,
        help='snapshot/credential lifetime in seconds (default: 3600)',
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = create_app(
        data_dir=args.data_dir,
        ttl_seconds=args.ttl_seconds,
        page_size=args.page_size,
        seed_count=args.seed_count,
    )
    cherrypy.config.update(
        {
            'server.socket_host': args.host,
            'server.socket_port': args.port,
            'server.host': args.host,
            'server.port': args.port,
            'engine.autoreload.on': False,
            'log.screen': True,
            'log.access_file': '',
            'log.error_file': '',
        }
    )
    cherrypy.quickstart(root, '/')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
