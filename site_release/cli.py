"""Command line interface for the site release layer.

Examples::

    python -m site_release serve --store /srv/site-release --port 8097 --seed-demo
    python -m site_release publish ./build --store /srv/site-release
    python -m site_release rollback --store /srv/site-release
    python -m site_release state --store /srv/site-release

The store path defaults to ``$SITE_RELEASE_STORE``, then ``$SR_STORE``,
then ``./.site-release-store``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
import typing as _t

from site_release.demo import seed_demo_store
from site_release.store import ReleaseManager


def default_store() -> str:
    """Resolve the default store directory from environment or cwd."""
    return (
        os.environ.get('SITE_RELEASE_STORE')
        or os.environ.get('SR_STORE')
        or str(Path.cwd() / '.site-release-store')
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for ``python -m site_release``."""
    parser = argparse.ArgumentParser(
        prog='python -m site_release',
        description='Atomic versioned release manager and CherryPy server.',
    )
    parser.add_argument(
        '--store',
        default=None,
        help='release store directory (default: $SITE_RELEASE_STORE or '
        '$SR_STORE or ./.site-release-store)',
    )
    subparsers = parser.add_subparsers(dest='command')

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        '--store',
        default=None,
        help='release store directory (default: environment or '
        './.site-release-store)',
    )

    serve = subparsers.add_parser(
        'serve', help='serve the current release', parents=[common]
    )
    serve.add_argument('--host', default='127.0.0.1', help='bind host')
    serve.add_argument('--port', type=int, default=8097, help='bind port')
    serve.add_argument(
        '--seed-demo',
        action='store_true',
        help='seed v0001/v0002 demo releases when the store is empty',
    )

    publish = subparsers.add_parser(
        'publish', help='commit a source directory', parents=[common]
    )
    publish.add_argument('source', help='directory containing the site files')
    publish.add_argument('--version', default=None, help='explicit version id')

    rollback = subparsers.add_parser(
        'rollback', help='switch to a previous release', parents=[common]
    )
    rollback.add_argument('target', nargs='?', default=None, help='version id')

    subparsers.add_parser(
        'state', help='print the store state as JSON', parents=[common]
    )
    return parser


def _resolve_store(args: argparse.Namespace) -> str:
    return getattr(args, 'store', None) or default_store()


def serve_command(args: argparse.Namespace) -> int:
    """Start the CherryPy HTTP server for the store."""
    import cherrypy

    from site_release.web import APP_CONFIG, ReleaseSite

    store = _resolve_store(args)
    manager = ReleaseManager(store)
    if getattr(args, 'seed_demo', False) and not manager.version_ids():
        seed_demo_store(manager)

    site = ReleaseSite(manager)
    cherrypy.config.update(
        {
            'server.socket_host': getattr(args, 'host', '127.0.0.1'),
            'server.socket_port': int(getattr(args, 'port', 8097)),
            'server.thread_pool': 8,
            'log.screen': True,
        }
    )
    cherrypy.tree.mount(site, '', config=APP_CONFIG)
    cherrypy.engine.signal_handler.subscribe()
    cherrypy.engine.start()
    cherrypy.engine.block()
    return 0


def publish_command(args: argparse.Namespace) -> int:
    """Commit a source directory and print the new release as JSON."""
    manager = ReleaseManager(_resolve_store(args))
    release = manager.publish_directory(
        args.source,
        version=args.version,
    )
    print(
        json.dumps(
            {
                'ok': True,
                'version': release.version,
                'seq': release.seq,
                'files': len(release.manifest.files),
                'store': str(manager.root),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def rollback_command(args: argparse.Namespace) -> int:
    """Roll the pointer back and print the resulting state."""
    manager = ReleaseManager(_resolve_store(args))
    release = manager.rollback(getattr(args, 'target', None))
    print(
        json.dumps(
            {
                'ok': True,
                'current': release.version,
                'state': manager.state_snapshot(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def state_command(args: argparse.Namespace) -> int:
    """Print the manager status as JSON."""
    manager = ReleaseManager(_resolve_store(args))
    print(json.dumps(manager.status(), ensure_ascii=False, indent=2))
    return 0


def main(argv: _t.Sequence[str] | None = None) -> int:
    """Entry point for ``python -m site_release``."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0] in {'--host', '--port', '--seed-demo'}:
        raw_args = ['serve', *raw_args]
    parser = build_parser()
    args = parser.parse_args(raw_args)
    command = args.command or 'serve'
    if command == 'serve':
        if not hasattr(args, 'host'):
            args.host = '127.0.0.1'
            args.port = 8097
            args.seed_demo = False
        return serve_command(args)
    if command == 'publish':
        return publish_command(args)
    if command == 'rollback':
        return rollback_command(args)
    if command == 'state':
        return state_command(args)
    parser.error(f'unknown command: {command}')
    return 2
