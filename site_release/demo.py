"""Readable demo site payloads and a seeded two-release store.

The payloads carry explicit version markers in both the HTML body and the
stylesheet, which makes the version-pinning guarantee directly observable
over HTTP and in tests.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from site_release.store import ReleaseManager


def render_index(version: str) -> str:
    """Render the demo home page for ``version``."""
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>站点发布演示 · {version}</title>
  <link rel="stylesheet" href="assets/style.css">
</head>
<body data-release="{version}">
  <!-- site-release-demo:{version} -->
  <main class="card">
    <h1>站点发布层演示</h1>
    <p class="version">当前版本 <code>{version}</code></p>
    <p>每次发布都是不可变提交, 换版只影响下一条请求;
       进行中的请求始终读取它开始时锁定的版本。</p>
    <p class="token">STYLE-TOKEN-{version}</p>
  </main>
</body>
</html>
"""


def render_style(version: str, accent: str) -> str:
    """Render the demo stylesheet for ``version`` with a version accent."""
    return f"""/* site-release demo stylesheet for {version} */
:root {{ --accent: {accent}; }}
body {{
  margin: 0;
  font-family: -apple-system, 'Segoe UI', 'PingFang SC',
    'Microsoft YaHei', sans-serif;
  background: #f4f6f8;
  color: #1f2430;
}}
.card {{
  max-width: 640px;
  margin: 8vh auto;
  padding: 32px 36px;
  background: #fff;
  border-top: 6px solid var(--accent);
  border-radius: 12px;
  box-shadow: 0 8px 30px rgba(20, 40, 80, .12);
}}
.version code, .token {{
  color: var(--accent);
  font-weight: 700;
}}
"""


DEMO_RELEASES: tuple[tuple[str, str, str], ...] = (
    ('v0001', '#1f4e9c', 'first weekly release'),
    ('v0002', '#0f7b4f', 'second weekly release'),
)


def seed_demo_store(manager: ReleaseManager) -> ReleaseManager:
    """Create two demo releases (``v0001`` then ``v0002``) in ``manager``."""
    with tempfile.TemporaryDirectory(prefix='site-release-seed-') as tmp:
        tmp_root = Path(tmp)
        for version, accent, note in DEMO_RELEASES:
            source = tmp_root / version
            assets = source / 'assets'
            assets.mkdir(parents=True)
            (source / 'index.html').write_text(
                render_index(version), encoding='utf-8'
            )
            (assets / 'style.css').write_text(
                render_style(version, accent), encoding='utf-8'
            )
            manager.publish_directory(
                source,
                version=version,
                metadata={'channel': 'demo', 'note': note},
            )
    return manager
