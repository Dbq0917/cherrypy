# `site_release` — 原子化、版本化的站点发布层

把“运维上传新目录、再切指针”的发布方式替换为**每次发布都是一次不可变提交**的
版本化发布系统，构建在 CherryPy 的 WSGI/HTTP 栈之上。

它针对旧流程的每一类事故给出确定性保证：

| 旧流程的问题 | 本模块的保证 |
| --- | --- |
| 切换瞬间正在生成的页面读到一半新文件，样式与正文对不上 | 每个请求在开始时 `pin()` 锁定一个版本，该请求的所有文件都从同一个不可变版本树读取 |
| 传到一半的目录也能被访问 | 上传先落在 `staging/`，完整校验（必需文件 + 清单哈希）通过后才原子改名到 `versions/`，指针永远不指向 staging |
| 线上指针被写坏时整站空白 | 指针（符号链接或指针文件）/`state.json` 损坏或指向缺失版本时，自动按 `last_good → current → previous → history → 磁盘最新` 选择健康版本并修复指针 |
| 发错版本只能手工重传 | `rollback(target=None)` 一键切回上一版（或指定版本），切换本身也是原子提交 |
| 直接改线上目录，旧 URL 下内容被悄悄替换 | 已发布版本树冻结为只读（目录 `0555`、文件 `0444`），且服务只从 `versions/<version>` 读取；清单校验会发现文件篡改并故障转移到健康版本 |
| 换版后旧版被立即删除，进行中的请求读到空目录 | 每个请求持有租约标记 `leases/<version>/<id>.lease`；`gc()` 保留 current/previous/last_good 与最新 `retain` 个版本，且默认跳过仍有租约的版本，`wait=True` 可等待 drain 后再删 |

## 存储布局

```text
<store>/
  state.json                 # current / previous / last_good / seq / history
  current                    # 活指针：符号链接 -> versions/<version>（也兼容纯文本指针文件）
  events.jsonl               # 发布、切换、回滚、损坏、GC 的追加审计日志
  release.lock               # 跨进程 flock，串行化提交与切换
  staging/<stage-id>/        # 未完成的上传，任何请求都不可达
  leases/<version>/<id>.lease# 进行中请求的租约标记
  versions/<version>/
    release.json             # 清单：version/seq/required/files[{path,sha256,size}]
    index.html
    assets/style.css
    ...                       # 整棵树只读
```

指针切换通过“写临时符号链接 + `os.replace` 原子替换”完成；`state.json`
同样经临时文件 + `fsync` + 原子 rename 写入，读者永远不会看到半截内容。

## Python API

```python
from pathlib import Path
from site_release import ReleaseManager, seed_demo_store

manager = ReleaseManager(Path('/srv/site-release'))

# 1) 发布：复制 -> 构建清单（sha256/size + 必需文件）-> 原子入 versions/ -> 切指针
release = manager.publish_directory('./build', metadata={'channel': 'weekly'})
print(release.version, release.seq, len(release.manifest.files))

# 2) 请求侧：每个请求锁定当前版本，响应结束后自动释放租约
with manager.pin() as pin:
    html = pin.read_text('index.html')          # 校验清单哈希后读取
    css = pin.read_text('assets/style.css')    # 与 html 必属同一版本

# 3) 回滚到上一版，或指定版本
manager.rollback()                 # -> state.previous（不健康时继续回退）
manager.rollback('v0002')

# 4) 指针/日志损坏时 resolve_current() 自动选择健康版本并修复指针
current = manager.resolve_current()

# 5) GC：保留回滚目标与在用版本；wait=True 等待进行中请求结束
removed = manager.gc(retain=2, wait=True, timeout=30)

print(manager.status())            # current/previous/versions/租约计数
```

`publish_directory(..., switch=False)` 可只提交不切换，随后用
`manager.activate('v0003', reason='manual')` 显式换版。

## HTTP 服务（CherryPy）

`site_release.web.ReleaseSite` 是一个 CherryPy 根控制器，每个请求通过
`ReleaseManager.acquire()` 取得 pin，响应体流式发送完毕后才关闭租约，并返回
`X-Release-Version` 响应头标明实际服务的版本：

- `GET /healthz`、`GET /api/state`：状态 JSON；
- `GET /` 与 `GET /<path...>`：从锁定版本树提供静态文件（含清单校验）；
- `POST /api/rollback`，body 为 `{}` 或 `{"target": "v0001"}`；
- `POST /api/publish`，body 为 `{"source": "/abs/path", "version": "v0003"}`。

可用 `site_release.web.build_site(manager, gate=...)` 构造应用；`gate` 是
测试缝隙：在取得租约后、读文件前调用，用于确定性地复现换版竞态。

## 命令行

```bash
python -m site_release serve --store /srv/site-release --host 127.0.0.1 --port 8097
python -m site_release serve --store /tmp/demo --seed-demo --port 8097
python -m site_release publish ./build --store /srv/site-release
python -m site_release rollback --store /srv/site-release
python -m site_release state --store /srv/site-release
```

`--store` 缺省时依次取 `$SITE_RELEASE_STORE`、`$SR_STORE`、`./.site-release-store`。

## 测试

换版竞态的确定性复现组在 `cherrypy/test/test_site_release.py`：
`test_http_switch_race_inflight_request_stays_on_old_version` 用事件门闩把
一个已锁定 `v0001` 的请求卡在读取阶段，期间发布 `v0002`，再放行；断言该
响应整体仍是 `v0001`（响应头与正文标记一致），而下一条请求已是 `v0002`。

```bash
python -m pytest cherrypy/test/test_site_release.py -q
```

该文件全部为普通 `def test_*` 函数与 fixture，HTTP 用例在进程内以真实
CherryPy + cheroot（ephemeral 端口、后台线程）驱动；CLI 用例以子进程启动
`python -m site_release` 做端到端验证。
