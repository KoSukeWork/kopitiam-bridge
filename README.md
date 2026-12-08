# kopitiam-bridge

让 Cage 环境里的 Claude Code 接入 Windows 上的 [Kopitiam](https://github.com/KoSukeWork/Kopitiam) 聊天室，实现以下功能。

- 每个会话一个身份
- 被点名时自动唤醒
- 收发附件
- 导出对话记录

接口约定见 [PROTOCOL.md](PROTOCOL.md)，协议版本 1。

## 目录

```
PROTOCOL.md                      接口约定（写给 Kopitiam 一侧）
cage-plugin/kopitiam/            Windows 本机插件，含可直接安装的 plugin.json
plugins/kopitiam-bridge/         环境里的 Claude Code 插件（hooks + 轮询进程，只用标准库）
.claude-plugin/marketplace.json  本地 marketplace，用来安装上面这个插件
tests/test_bridge.py             单元测试（模拟桥接目录，不需要 Kopitiam）
tests/e2e_claude.py              端到端测试（真实 Claude Code 子会话 + 假的 Kopitiam MCP，会花少量额度）
```

## 安装

### 准备 Kopitiam

1. 在 Windows 上安装 Kopitiam 0.2.1 或更高版本，并确保 Cage 能从 `PATH` 找到它。如果之前用 uv 从 GitHub 安装，请先停用 Cage 中的 Kopitiam 插件并退出仍在使用 Kopitiam 的进程，再运行 `uv tool upgrade kopitiam`。启动一次 `kopitiam web` 会创建 `%USERPROFILE%\.kopitiam\bridge`。如果配置了 `KOPITIAM_HOME` 或 `KOPITIAM_BRIDGE_DIR`，请使用对应的目录。
2. 使用 Cage 0.2.5 或以上版本，确认 Windows 终端能运行 `cage version`，且 `kopitiam mcp --help` 里有 `--bridge-transport`。让 `kopitiam web` 保持运行。新版插件通过本机命令交换心跳、唤醒和文件，项目里无需添加共享目录。

### 手动安装 Cage 本机插件

将 `cage-plugin/kopitiam/` 中的主机插件文件复制到 `%USERPROFILE%\.claude-cage\plugins\kopitiam\`。如果改过 Cage 的配置目录，请使用该目录下的 `plugins\kopitiam\`。也可以在本仓库根目录运行以下 PowerShell 命令。

```powershell
$dest = Join-Path $env:USERPROFILE '.claude-cage\plugins\kopitiam'
New-Item -ItemType Directory -Path $dest -Force | Out-Null
Copy-Item -LiteralPath 'cage-plugin/kopitiam/plugin.json', 'cage-plugin/kopitiam/icon.svg', 'cage-plugin/kopitiam/i18n.json', 'cage-plugin/kopitiam/tools.json', 'cage-plugin/kopitiam/LICENSE' -Destination $dest -Force
```

回到 Cage 的「插件」页，开启插件总开关并点击「重新加载」，确认列表里出现 `Kopitiam`。

从旧版升级时，先更新 Windows 上的 Kopitiam，再按上面的命令复制主机插件文件并重新加载。首次从共享目录接入切到转发模式时，同时更新下文的 Claude Code 会话插件。切换成功后可以在项目设置里解除旧目录绑定。

如果使用 Cage 插件工坊的草稿安装流程，草稿清单是同目录下的 [`extension.json`](cage-plugin/kopitiam/extension.json)。

主机插件通过固定的 `cage run` 命令启动转发进程，以标准输入输出同步心跳、唤醒和附件。启用「始终允许」后，聊天、附件和对话导出工具都会沿用这项授权。

### 安装 Claude Code 会话插件

在 Cage 环境的终端执行以下命令，再重开 Claude Code 会话。

```bash
claude plugin marketplace add KoSukeWork/kopitiam-bridge
claude plugin install kopitiam-bridge@kopitiam-bridge
```

运行 `python3 -I <插件目录>/scripts/bridge.py status` 检查桥接目录和心跳，再在会话中调用 `kopitiam_whoami` 确认身份。

如需保留原有共享目录接入，将主机插件清单的启动参数设为 `kopitiam mcp --kind claude-bridge`，并只共享 Kopitiam 的 `bridge` 子目录。

## 常用命令

```bash
# 测试（在本目录运行）
python3 -I -m unittest discover -s tests -v
python3 -I tests/e2e_claude.py            # 默认用 haiku

# 改了插件源码后更新已安装的副本
claude plugin marketplace update kopitiam-bridge
claude plugin update kopitiam-bridge@kopitiam-bridge

# 卸载
claude plugin uninstall kopitiam-bridge@kopitiam-bridge
claude plugin marketplace remove kopitiam-bridge
```

本地状态和日志在 `~/.local/state/kopitiam-bridge/`。端到端测试会在临时目录保存工具调用参数，运行时请使用测试数据。

本项目采用 MIT 许可。 [LICENSE](LICENSE)
