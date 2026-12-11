# 用户数据目录与迁移

持久数据全部落在用户数据目录 `~/.browser-agent/`（环境变量 `BROWSER_AGENT_HOME` 可改），
与代码的安装位置分开：pip 重装 / 升级 / 卸载都不碰它。

| 数据 | 位置 |
| --- | --- |
| 认证 profile | `~/.browser-agent/profiles/` |
| 站点经验 | `~/.browser-agent/site-patterns/` |
| 会话状态 | `~/.browser-agent/state.json`、`cookies.json` |
| 下载文件 | `~/.browser-agent/downloads/` |
| 附着偏好 | `~/.browser-agent/attach.env` |
| 实例记录 | `~/.browser-agent/run/<端口>.json` |
| 服务日志 | `~/.browser-agent/logs/server-<端口>.log` |

## 旧位置的数据自动搬过来

旧版安装把数据放在代码旁边。用户数据目录下没有 `.migrated` 标记时，服务第一次访问
数据目录会把还留在这些位置的数据搬过来：

| 旧位置 | 搬到 |
| --- | --- |
| `<包目录>/storage/profiles/` | `~/.browser-agent/profiles/` |
| `<包目录>/storage/state.json` | `~/.browser-agent/state.json` |
| `<包目录>/storage/cookies.json` | `~/.browser-agent/cookies.json` |
| `<仓库根>/storage/downloads/` | `~/.browser-agent/downloads/` |

`<包目录>` 指 `browser_agent/` 这个目录本身（下面的 `PKG_DIR`）。

- 只复制：新位置已有同名文件的，保留新位置的那一份；旧位置的文件不删。
- 搬完写 `~/.browser-agent/.migrated`，之后不扫描旧位置。要服务重扫（比如上次有
  文件搬不动），删掉这个标记——下一次访问数据目录就会再扫一遍。
- 某一项搬不动不阻断服务：服务日志里有一行「迁移 … 失败」，旧数据原地保留。
- `<包目录>/browser_agent.pid` 是旧版写在代码目录里的实例记录，会被删掉。用户
  数据目录里的同名文件是旧版实例的记录：它记的进程还在就不动（归那台旧版实例管），
  已经退出才清掉。

## 核对

1. `browser-agent-client status`（或 `GET /status`）看 `user_data_dir`；
2. 旧位置 `storage/profiles/` 里的每个 profile 都出现在 `<user_data_dir>/profiles/` 下
   （对照 `GET /auth/profiles` 的清单）；
3. `<user_data_dir>/.migrated` 存在。

## 手动搬运（macOS / Linux）

只复制、不覆盖、不删除旧位置的任何文件：

```bash
mkdir -p ~/.browser-agent/profiles ~/.browser-agent/site-patterns ~/.browser-agent/downloads
PKG_DIR=$(python3 -c "import browser_agent, os; print(os.path.dirname(browser_agent.__file__))")
[ -d "$PKG_DIR/storage/profiles" ] && cp -Rn "$PKG_DIR/storage/profiles/." ~/.browser-agent/profiles/
[ -f "$PKG_DIR/storage/state.json" ] && cp -n "$PKG_DIR/storage/state.json" ~/.browser-agent/
[ -f "$PKG_DIR/storage/cookies.json" ] && cp -n "$PKG_DIR/storage/cookies.json" ~/.browser-agent/
[ -d "$(dirname "$PKG_DIR")/storage/downloads" ] && \
  cp -Rn "$(dirname "$PKG_DIR")/storage/downloads/." ~/.browser-agent/downloads/
touch ~/.browser-agent/.migrated
```
