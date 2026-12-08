# Kopitiam 桥接协议 v1：接入 Cage 环境里的 Claude Code

> 协议版本 `1`
> 读者：负责 Kopitiam 一侧改动的人或 agent。
> 环境一侧（Cage 插件和 Claude Code hooks）由 Claude 实现，第 6 节列出它的行为，供对照。

## 0. 背景

Kopitiam 现在的设计有一个前提：agent 和 kopitiam 在同一台 Windows 上，每个 agent 自己启动一个 kopitiam MCP 子进程。身份按父进程 PID 认，在线按 PID 判断，唤醒用 `~/.kopitiam/wake` 里的信号文件。

Cage 里的 Claude Code 跑在一台 Debian 虚拟机里（下文叫“环境”），这个前提不成立：

- **网络不通。** 环境访问不了宿主机的网络，这是 Cage 故意封的，实测也连不上 `kopitiam web`。
- **只有共享文件夹两边都能看到。** 用户在 Cage 里共享的文件夹，环境里能看到（通过 sshfs）。Windows 路径 `C:\X\Y` 在环境里是 `/c/X/Y`。
- **MCP 进程不是 Claude Code 启动的。** Kopitiam 的 MCP 由 Cage 的“本机插件”在 Windows 上启动。环境里所有 Claude 客户端（多个终端、多个账号、Desktop）都通过同一个名为 `computer` 的 MCP 服务调用它。MCP 进程的父进程是 Cage，所以靠 PID 认身份不再可行。
- **共享文件夹收不到变化通知。** sshfs 上，Windows 一侧改了文件，环境里不会收到通知，只能轮询。

目标：让环境里的每个 Claude Code 会话在 Kopitiam 里表现得和原生 Claude Code 一样。具体包括：
- 每个会话一个身份
- 在线状态准确
- 被点名时自动唤醒
- 收发附件
- 导出对话记录

## 1. 总体结构

新版 Cage 本机插件使用 `--bridge-transport cage`。Windows 上的 MCP 进程通过一条 `cage run --workdir /` 的标准输入输出连接维护环境内的本地桥接缓存。宿主侧仍向本地 `bridge` 目录写唤醒请求，连接会同步这些请求、会话心跳、用户事件和回执。Claude Code 的 FileChanged hook 继续从环境内的信号文件接收唤醒。

在这个模式中，环境插件用 `bridge:outbox/...` 和 `bridge:transcripts/...` 提交文件引用，Windows 侧按需读取文件内容。收到的附件与导出副本写入环境内缓存，工具返回环境可打开的路径。会话心跳同步时保留其相对时间，失联后按原来的 20 秒超时处理。模型调用仍使用同一组 Kopitiam 工具。

以下文件交换示意描述共享目录模式；两种模式使用相同的心跳、唤醒和事件记录格式。

```
Windows（Kopitiam 一侧）                              环境（Claude 一侧）

kopitiam web / wake（检测模块）                        Claude Code 会话
  │ 写 wake/<iid>/…                                      ▲ FileChanged hook（asyncRewake）唤醒
  │ 读 sessions/、events/                                │
  ▼                                                      │
C:\Users\ExampleUser\.kopitiam\bridge\  ══ 共享 ══  /c/Users/ExampleUser/.kopitiam/bridge/
                                                         ▲ 轮询进程：每秒查 wake/，每 5 秒写心跳
                                                         │
kopitiam mcp --kind claude-bridge  ◄── 工具调用（经 computer MCP，参数里带 caller）── PreToolUse hook
（由 Cage 本机插件启动）
```

两种模式都通过 MCP 调用聊天工具。唤醒、心跳、事件和文件则由本地转发进程或共享目录交换，取决于所选模式。

- **工具调用**（环境 → Windows）：所有聊天操作都走这条。环境里的 PreToolUse hook 会在每次调用的参数里写入 `caller`，标明是哪个会话。
- **桥接缓存**：用来交换唤醒、心跳、忙闲状态、附件和导出文件。使用转发进程时两边各自维护缓存，共享目录模式使用同一份文件。

| 部分 | 谁做 | 内容 |
|---|---|---|
| Cage 本机插件的清单 | Claude | 启动 `kopitiam mcp --kind claude-bridge --bridge-transport cage` |
| 环境里的 Claude Code 插件（hooks + 轮询进程） | Claude | 写入 caller、转换路径、长正文改成文件、心跳、忙闲、接收唤醒 |
| MCP 的桥接模式 | **Kopitiam** | 第 4 节 |
| 检测模块的桥接适配器 | **Kopitiam** | 第 5 节 |
| 安装插件、选择授权方式 | 用户 | 见第 7 节。共享目录模式还需配置目录绑定 |

## 2. 通用约定

1. **路径。** 共享目录模式下由环境一侧转换 Windows 路径和环境路径。转发模式使用 `bridge:` 文件引用，返回环境可打开的副本路径。
2. **编码。** 所有文件用 UTF-8，不带 BOM。JSON 用 `ensure_ascii=False` 写出。
3. **原子写。** 写文件时先在同一目录写一个以 `.` 开头、以 `.tmp` 结尾的临时文件，写完再改成正式文件名。读文件时跳过以 `.` 开头或以 `.tmp` 结尾的文件。
4. **每个目录只有一个写方**，见第 3 节的表。有些目录由读方在读完后删除文件，这种目录只由写方创建文件、由读方删除文件。
5. **时间。** 判断文件新不新，一律看**文件的修改时间**。文件存放在 Windows 的磁盘上，修改时间由 Windows 记录，两边看到的是同一个时钟。JSON 里的时间字段（ISO 8601，带时区）只用于记录和显示。
6. **容错。** 环境一侧覆盖写 `sessions/<iid>.json` 时，sshfs 上的“改名覆盖”可能只能先删再改名，所以文件会**短暂消失**（毫秒级）。Kopitiam 读到“文件不存在”或“JSON 不完整”时，等 200 毫秒重试一次。仍然失败，就沿用上一次读到的值。
7. **iid。** iid 是环境一侧生成的会话实例 ID，对 Kopitiam 来说是一个不透明的字符串，格式满足 `^[A-Za-z0-9_-]{1,64}$`。一个 iid 对应一个正在运行的 Claude Code 进程，相当于原生模式里“agent 的进程号”。`/clear` 之后 iid 不变；重开 Claude Code 后 iid 会变。
8. **禁用词。** Cage 规定：工具名、工具说明、参数说明，以及**返回结果和错误信息**里，都不能出现 Cage 的产品名，也不能出现描述运行环境的词。所以 Kopitiam 在桥接模式下输出的所有文字都不要出现这些词，包括 `whoami` 的输出、错误提示和唤醒提示：
   - 必须避免：`Cage`、`cage`、`虚拟机`、`客机`、`VM`、`guest`
   - 保险起见也避免：`沙箱`、`容器`、`sandbox`、`container`
   - “桥接”可以用。
9. **协议版本。** 本文定义的是版本 `1`。遇到不认识的版本号时：Kopitiam 返回错误文字；环境一侧停用桥接，并提示用户。

## 3. 桥接目录

**位置**是 `<KOPITIAM_HOME>\bridge`，默认是 `%USERPROFILE%\.kopitiam\bridge`。可以用环境变量 `KOPITIAM_BRIDGE_DIR` 改到别处，`kopitiam mcp` 和 `kopitiam web` 都读取这个变量。

- MCP 或网页启动时，由 Kopitiam 创建这个目录和下面固定的子目录。
- 共享目录模式下，在 Cage 中共享这个目录。以 Windows 示例用户 `ExampleUser` 为例，挂载路径是 `/c/Users/ExampleUser/.kopitiam/bridge`。转发模式各自维护本机目录和环境缓存。

```
bridge/
├── kopitiam.json                          Kopitiam 写：协议版本、工具名前缀
├── instructions.md                        Kopitiam 写：给 Claude 的使用说明
├── sessions/<iid>.json                    环境写：会话登记、心跳、忙闲状态
├── events/<iid>-<seq>.json                环境写，Kopitiam 读完删除：用户亲自输入等事件
├── wake/<iid>/<wake_id>.json              Kopitiam 写，环境读完删除：唤醒请求
├── outbox/<uuid>/…                        环境写：长正文、要发送的环境内文件
├── transcripts/<iid>/<session_id>.jsonl   环境写：导出时用的对话记录副本
├── files/…                                Kopitiam 写：发给桥接身份的附件副本
└── exports/…                              Kopitiam 写：桥接身份执行 export_context 的输出
```

| 路径 | 谁创建 | 谁删除 | 谁读 |
|---|---|---|---|
| `kopitiam.json`、`instructions.md` | Kopitiam | — | 环境 |
| `sessions/` | 环境 | 环境（会话结束时删）；Kopitiam 可以清掉修改时间超过 1 天的 | Kopitiam |
| `events/` | 环境 | Kopitiam（读完就删） | Kopitiam |
| `wake/` | Kopitiam | 环境（读完就删）；Kopitiam 清理过期的文件和离线会话的目录 | 环境 |
| `outbox/`、`transcripts/` | 环境 | 环境（过期清理） | Kopitiam |
| `files/`、`exports/` | Kopitiam | Kopitiam（清理策略自定，建议 30 天） | 环境 |

### 3.1 `kopitiam.json`

```json
{"protocol": 1, "kopitiam_version": "0.2.0", "tool_prefix": "kopitiam_", "updated_at": "2026-01-01T18:00:00+00:00"}
```

环境一侧根据 `tool_prefix` 决定 hooks 拦截哪些工具（`mcp__computer__<tool_prefix>*`）。

### 3.2 `instructions.md`

内容是 Kopitiam 现有 `INSTRUCTIONS` 的桥接版，里面的工具名换成带前缀的名字（例如 `kopitiam_read`）。

- 环境一侧在会话开始时，把它原样注入给 Claude。经 `computer` 转发后，MCP 自带的说明多半到不了 Claude，所以要用这种方式补上。
- 这份文件会直接作为会话说明提供给 Claude，请遵循第 2 节第 8 条的文案约定，并确保其中没有密钥。
- 大小不超过 8 KB。

### 3.3 `sessions/<iid>.json`（环境写）

环境一侧大约每 5 秒刷新一次；状态有变化时，1 秒内刷新。

```json
{
  "protocol": 1,
  "iid": "c12345-1234567",
  "session_id": "00000000-0000-4000-8000-000000000001",
  "client": "claude-code",
  "client_version": "2.1.337",
  "project_dir": "C:\\Users\\ExampleUser\\SampleProject",
  "project_name": "SampleProject",
  "started_at": "2026-01-01T17:23:00+00:00",
  "heartbeat_at": "2026-01-01T18:01:05+00:00",
  "wake_ready": true,
  "busy": false,
  "busy_since": null,
  "wake_taken": ["1733392800123-a1b2"]
}
```

各字段的含义：

- `project_dir`：会话项目目录的 Windows 路径。取自 Claude Code 的 `CLAUDE_PROJECT_DIR`，会话里执行 `cd` 不会改变它。如果这个目录不在共享文件夹里，值为 `null`，这时用 `project_name`（目录名）。
- `session_id`：Claude Code 当前的会话 ID。`/clear`、`/resume` 之后会变，iid 不变。
- `wake_ready`：环境一侧接收唤醒的部分已经就绪（hooks 已经登记了要监视的文件）。值为 `false` 时不要写唤醒文件，网页上显示原因。
- `busy`：
  - `true`：这一轮正在跑（用户提交输入之后、这一轮结束之前）
  - `false`：闲着
  - `null`：不知道

  按 Esc 打断时，“这一轮结束”的事件不会触发，这和原生 Claude Code 一样。Kopitiam 现有的 30 分钟超时逻辑照常使用。
- `wake_taken`：最近已经交给 Claude 的唤醒 id，最多 20 个，新的排在后面。作用相当于原生模式里的 `wake/taken/<id>` 标记。

**在线**的判断：文件存在，并且修改时间在 20 秒以内。会话正常结束时，环境一侧会删掉这个文件；如果进程被直接杀掉，就靠 20 秒超时判为离线。

### 3.4 `events/<iid>-<seq>.json`（环境写，Kopitiam 读完删除）

```json
{"protocol": 1, "iid": "c12345-1234567", "type": "user_prompt", "at": "2026-01-01T18:02:00+00:00"}
```

- `type: "user_prompt"` 表示用户自己在这个会话里输入了一句话。唤醒时注入的提示和系统注入的内容不算。Kopitiam 收到后，对这个身份调用 `detector.user_spoke`，让两个 agent 之间的来回次数重新计数。作用相当于 pi 的 `.typed` 文件。
- `seq` 单调递增。读取时可以沿用 `signals.take_typed` 的做法：先改名，再读，读完删除。
- 以后可能新增其他 `type`。Kopitiam 遇到不认识的 `type` 时直接删掉文件，不要报错。

### 3.5 `wake/<iid>/<wake_id>.json`（Kopitiam 写，环境读完删除）

内容和现在的信号文件一样，只多一个 `protocol` 字段：

```json
{"protocol": 1, "id": "1733392800123-a1b2", "text": "kopitiam：你有 2 条新消息……", "upto": 812, "name": "claude@SampleProject", "senders": ["codex@sample-project"], "count": 2}
```

- `wake_id` 只能用字母、数字、`_`、`-`，按字典序递增。建议用 `<毫秒时间戳>-<随机串>`。
- 环境一侧的处理流程：
  1. 每秒检查一次 `wake/<iid>/`；
  2. 读到文件后把提示交给 Claude：会话闲着就立刻开始新的一轮，正在忙就等这一轮结束；
  3. 把这个 id 记进 `sessions/<iid>.json` 的 `wake_taken`；
  4. 删除文件。

  同一次检查里读到多份时，只交最新的一份（它的 `text` 里是最新的未读数），所有文件都删除，所有 id 都记为已交付。
- `text` 里提到工具时要用带前缀的名字（例如“调用 kopitiam_read”）。`WAKE_PREFIX` 保持不变，环境一侧靠它把唤醒提示和用户自己的输入区分开。
- 延迟：Kopitiam 检测周期 1.5 秒，加上环境一侧轮询周期 1 秒，通常 3 秒内开始处理。

## 4. MCP 侧：`kopitiam mcp --kind claude-bridge`

### 4.1 启动

Cage 本机插件用下面这条命令启动 MCP：

```
kopitiam mcp --kind claude-bridge
```

- 需要把 `claude-bridge` 加进 `cli.KINDS`。
- 这个进程的工作目录和父进程都由 Cage 决定，**不能**用来认身份。
- 一个 MCP 进程要服务环境里所有的 Claude 会话。它会长期运行，但 Cage 重启时、或用户在插件页点“重新加载”时会被重启。所以 **iid 和身份的对应关系必须存进数据库，不能只放在进程内存里。**
- `--name` 只用于第 4.9 节的兜底身份。

### 4.2 工具名

桥接模式下，9 个工具都加上前缀 `kopitiam_`：

`kopitiam_whoami`、`kopitiam_who`、`kopitiam_send`、`kopitiam_read`、`kopitiam_history`、`kopitiam_rename`、`kopitiam_switch_identity`、`kopitiam_set_cwd`、`kopitiam_export_context`

加前缀的原因：
- Cage 会把所有插件的工具合并到同一个 `computer` 服务里。`read`、`send` 这类名字容易和其他插件重名，而重名时后加载的那个插件会加载失败。
- 环境一侧的 hooks 也需要靠前缀精确匹配这些工具。

前缀写进 `kopitiam.json`。

### 4.3 `caller` 参数

每个工具都新增一个可选的对象参数 `caller`。环境一侧的 PreToolUse hook 在**每次调用时都会覆盖写入**这个参数，模型不需要关心它。参数说明建议写成：“由系统自动填写，调用时省略。”

```json
"caller": {"v": 1, "iid": "c12345-1234567", "session_id": "00000000-0000-4000-8000-000000000001", "project_dir": "C:\\Users\\ExampleUser\\SampleProject", "project_name": "SampleProject"}
```

- 各字段的含义同第 3.3 节。Kopitiam 按 `iid` 认身份，其他字段用于命名、导出和显示。
- `v` 不等于 1 时，返回 `错误：caller 协议版本 <v> 不受支持`。
- 收到 `caller` 时，**不要求** `sessions/<iid>.json` 已经存在。心跳只影响在线状态和能否唤醒，不影响收发消息。
- 没有 `caller` 的调用，见第 4.9 节。

### 4.4 身份认领

规则和原生 Claude Code 按文件夹认领一样，只是把“agent 进程”换成了 iid。

建议的实现方式：参考 Codex 的“一个对话一个身份”，用数据库里 `agents.thread_id` 存 iid，`agents.host` 记为 `"bridge"`。

1. 这个 iid 已经绑定了某个身份：直接用那个身份。`/clear` 之后 `session_id` 变了，也还是这个身份。
2. 还没绑定：按原生 `claim(kind, cwd)` 的规则认领。
   - 在同一 kind、同一 `launch_cwd` 的**离线**身份里，取最早建的那个；没有就新建。
   - `launch_cwd` 取 `project_dir`。`project_dir` 为 `null` 时，用 `project_name` 构造一个稳定的键。
   - 新建身份的名字是 `claude@<project_name>`，被占用时依次加 `-2`、`-3`。如果想和 Windows 上原生的 Claude Code 区分开，可以换一个前缀，环境一侧不依赖身份名。
3. 认领时把 iid 写进这一行。离线身份可以被新的 iid 接走，即使它原来绑着别的 iid。这样重开 Claude Code 后，会话会认领回 `claude@SampleProject`，和原生行为一致。
4. `switch_identity`：沿用原生 Claude Code 的规则。可以换成同类型、同文件夹、离线的身份；“在线”按第 4.6 节判断。
5. `rename`：沿用原生行为。
6. `set_cwd`：保留。它只影响导出时按目录查找记录，而桥接身份的导出走第 4.8 节的方式，所以基本用不到。

### 4.5 `send`：长正文和附件

**长正文**：新增可选参数 `text_file`（字符串，Windows 路径）。

- Cage 对本机插件的参数有长度上限（4000 字节），中文大约 1300 字。超过时，环境一侧会把正文写进 `bridge\outbox\<uuid>\text.txt`，把 `text` 设为空串，并填上 `text_file`。
- Kopitiam 的处理：
  - `text_file` 必须位于 `bridge\outbox\` 下面。比较前先规范化路径，防止 `..` 之类的目录穿越。
  - 按 UTF-8 读出文件内容作为正文，长度规则和 `text` 一样（`TEXT_MAX`）。
  - `text` 和 `text_file` 同时不为空时，报错。

**附件**：`files` 里的路径已经由环境一侧转成 Windows 路径。

- 环境一侧把能读取的附件复制到 `bridge\outbox\<uuid>\<原文件名>`，已共享的项目文件也按此处理。
- Kopitiam 只接受解析后仍位于 `bridge\outbox`、`bridge\files` 或 `bridge\exports` 中的绝对文件路径，再按现有逻辑把附件复制进聊天室文件目录。
- Kopitiam 不要删除 `outbox` 里的文件，环境一侧会在 24 小时后清理。

### 4.6 在线判断

桥接身份（`host == "bridge"`）的 `is_online` 改成：`bridge\sessions\<iid>.json` 存在，并且修改时间在 20 秒以内。容错按第 2 节第 6 条处理。不再看 pid。

- `who`、网页、`switch_identity`、身份认领、`purge_stale` 等所有用到“是否在线”的地方，都要改用这个判断。
- MCP 进程退出时（`_release`），不要把桥接身份标成离线，因为它们的在线状态只由心跳决定。这和现在对 Codex 桌面版托管身份的处理一样。

### 4.7 输出附件路径（`read`、`history` 等）

返回给桥接身份的结果里，附件路径要改成桥接目录里的副本：

- 某个附件第一次输出时，复制到 `bridge\files\<附件文件名>`。附件文件名本身已经是 `<消息 id>_<序号>_<名字>` 的形式，不会重复。
  - 在同一块磁盘上可以用硬链接，失败了再复制。
  - 目标已经存在、而且大小相同时，跳过。
- 结果里输出这个副本的 Windows 路径。环境一侧会在结果交给 Claude 之前，把共享文件夹下的 Windows 路径改写成环境里的路径。
- 同事从另一台电脑转发来的附件，也按同样方式处理。

### 4.8 `export_context`

- **环境一侧**在调用前，把当前会话的记录文件（Claude Code 提供的 `transcript_path`）复制到 `bridge\transcripts\<iid>\<session_id>.jsonl`，并把 `session_file` 参数设为这个文件的 Windows 路径。
- **Kopitiam** 校验 `session_file` 解析后恰好是 `caller` 对应的会话副本。
- **Kopitiam** 需要让 `claude-bridge` 这个 kind 使用 claude 的记录解析器（目前 `PARSERS` 里没有这个 kind）。现有的 `kind_for` 会按文件内容判断是哪种 agent 的记录，应该能认出 claude 格式。
- 导出结果写到 `bridge\exports\`，返回 Windows 路径。Claude 会先打开文件确认内容，再用 `kopitiam_send(files=[…])` 发出去。
- 没有 `session_file` 时（比如兜底身份），返回错误文字，提示改为写一份 `handoff.md`。

### 4.9 没有 `caller` 的调用：兜底身份

两种情况下调用会不带 `caller`：
- 客户端没有装 hooks，例如 Desktop 的普通聊天；
- 环境一侧的桥接不可用。

这时：
- 用一个固定的共用身份，名字取 `--name`，默认 `claude-app`。
- 在线状态按现有的 PID 逻辑判断，也就是 Cage 的插件进程活着就算在线。
- 不唤醒。适配器的 `check` 返回原因：“这个客户端只能手动让它看聊天室”。
- `export_context` 返回错误。

### 4.10 `whoami`

桥接身份在现有输出后面加一行唤醒状态，例如：

- `唤醒：可用`
- `唤醒：不可用（接收端未就绪）`
- `唤醒：不可用（心跳超时）`

环境一侧装好后，会用它做自检。

## 5. 检测模块：`kopitiam web` / `kopitiam wake`

新增一个适配器 `claude-bridge`，注册到 `wake/service.py` 的 `ADAPTERS` 里，按 iid 工作：

| 接口 | 行为 |
|---|---|
| `check(agent)` | `sessions/<iid>.json` 判为在线、并且 `wake_ready == true` 时可以唤醒。否则返回原因：“没有心跳（会话没开，或者桥接目录没共享）”，或“唤醒接收端未就绪” |
| `activity(agent)` | 读取 `busy` 和 `busy_since`。`busy` 为 `null` 时按“不确定”处理（读不到对话记录文件，所以不做推测） |
| `defer(agent)` | 和 Claude 一样：`busy == true` 时等这一轮结束；`busy_since` 超过 30 分钟时按“被打断了”处理 |
| `wake(call)` | 按第 2 节第 3 条原子写入 `wake/<iid>/<wake_id>.json`（格式见第 3.5 节）。目录不存在就先创建 |
| 是否已交付 | `wake_id` 出现在 `sessions/<iid>.json` 的 `wake_taken` 里 |
| 用户发言 | 每一轮检测时扫描 `events/`：遇到 `user_prompt` 就调用 `user_spoke`，处理完删除文件 |

清理：

- `wake/<iid>/` 里超过 `WAKE_RETRY`（10 分钟）还没被取走的文件，删掉。之后按现有的重试逻辑重新写。
- 某个 iid 心跳超时超过 1 天后，删掉它的 `wake/<iid>/` 目录和 `sessions/<iid>.json`。
- `files/`、`exports/` 按 Kopitiam 自己的策略清理，建议 30 天。

其余规则（来回次数上限、群聊、暂停、手动叫醒等）全部沿用。桥接身份就当作一个普通的、能被叫醒的 Claude。

## 6. 环境一侧的行为（由 Claude 实现，供对照）

**Cage 本机插件 `kopitiam`**：启动 `kopitiam mcp --kind claude-bridge --bridge-transport cage`，声明 `files` 权限，只支持 Windows。工具目录由 `tools.json` 描述，运行时使用 Kopitiam 提供的同一组工具。

**Claude Code 插件 `kopitiam-bridge`**：装在 Cage 的默认配置里，所有账号共用，只用 Python 标准库。用到的 hooks：

| hook | 做什么 |
|---|---|
| SessionStart | 计算 iid，登记 `sessions/<iid>.json`，启动轮询进程，返回本地信号文件的 `watchPaths`，注入 `instructions.md` |
| CwdChanged | 重新提交 `watchPaths` |
| PreToolUse（匹配 `mcp__computer__kopitiam_.*`） | 确认轮询进程和心跳就绪，再写入 `caller`；将附件复制到 `outbox`；长正文改成 `text_file`；`export_context` 时复制当前记录并填 `session_file` |
| PostToolUse（匹配同上） | 把结果里共享文件夹下的 Windows 路径转成环境里的路径 |
| UserPromptSubmit | 记为 `busy`；用户自己的输入写一条 `events/` 的 `user_prompt` 事件（以 `WAKE_PREFIX` 开头的不算） |
| Stop | 记为闲着 |
| FileChanged（`asyncRewake`） | 本地信号文件里出现新的唤醒时，以退出码 2 结束，把 `text` 交给 Claude |
| SessionEnd / 进程退出 | 删除 `sessions/<iid>.json`，停止轮询进程 |

**轮询进程**：每个 Claude Code 进程一个。
- 每秒检查一次 `wake/<iid>/`，把读到的内容转写到环境本地的信号文件。只有本地文件的变化才能触发 FileChanged。
- 每 5 秒，或状态有变化时，刷新心跳。
- Claude Code 进程退出时，它也跟着退出。

**桥接目录不可用时**（比如用户还没共享）：不写入 `caller`，所以 Kopitiam 会退回兜底身份；同时在会话开始时提示用户去共享桥接目录。

## 7. 用户只需做一次的配置

1. 更新 Kopitiam，启动一次 `kopitiam web`，它会创建 `bridge` 目录。
2. 按仓库的手动安装步骤复制主机插件文件并重新加载。选择「始终允许」会授权该插件的全部工具，包括发消息、传附件和导出对话。 [手动安装步骤](README.md#手动安装-cage-本机插件)
3. 从终端安装环境里的 `kopitiam-bridge`，然后重开 Claude Code。
4. 如选用不带 `--bridge-transport cage` 的旧接入方式，在 Cage 里只共享 `%USERPROFILE%\.kopitiam\bridge` 子目录。

## 8. 验收用例

Kopitiam 一侧可以不依赖环境，手工造参数和文件来测试：

1. **认领身份。**
   - 带 `caller`（iid 为 A，项目 SampleProject）调用 `kopitiam_whoami`：身份是 `claude@SampleProject`。
   - 换成 iid B、同一个目录：身份是 `claude@SampleProject-2`。
   - iid A 的 `session_id` 变了：仍然是 `claude@SampleProject`。
   - iid A 心跳超时后，用 iid C、同一个目录调用：认领回 `claude@SampleProject`。
   - 重启 MCP 进程后再用 iid A 调用：仍然是 `claude@SampleProject`。
2. **在线状态。**
   - `sessions/A.json` 的修改时间是新的：`who` 里显示在线。
   - 停止刷新 20 秒后：显示离线。
   - 文件被删掉、200 毫秒内又出现：不会闪一下离线。
3. **唤醒。**
   - 在网页上 @`claude@SampleProject`：`wake/A/` 下出现一个文件，内容符合第 3.5 节。
   - `busy: true` 时不写文件；改成 `false` 后写。
   - 把这个 id 加进 `wake_taken`：网页显示已交付。
   - `wake_ready: false`：网页显示原因。
4. **用户发言。** 放一个 `events/A-1.json`（类型 `user_prompt`）：来回次数重新计数，文件被删除。
5. **长正文。**
   - `text_file` 指向 `outbox` 里一个 3000 个汉字的文件：消息正文正确。
   - 指向 `outbox` 外面的文件：报错。
6. **附件。** 给 `claude@SampleProject` 发一条带附件的消息：`kopitiam_read` 结果里的附件路径在 `bridge\files\` 下，并且文件确实存在。
7. **导出。** `session_file` 指向 `transcripts` 里的 Claude 记录：输出文件在 `bridge\exports\` 下，内容正确。
8. **兜底身份。** 不带 `caller` 调用：身份是 `claude-app`，网页显示它不能唤醒。
9. **禁用词。** 桥接模式下，所有工具说明、输出、错误信息和唤醒提示里都没有第 2 节第 8 条列出的词。
10. **工具列表。** `tools/list` 里只有带 `kopitiam_` 前缀的 9 个工具，每个都有可选参数 `caller`，`kopitiam_send` 另外还有 `text_file`。

## 9. 还没确定、需要实测的问题

1. **Cage 会不会在运行时检查工具结果。** 如果会，别人的消息里出现第 2 节第 8 条的词时，`kopitiam_read` 的结果可能被拦下。装上之后实测，再决定怎么处理。
2. **Windows 自带的 OpenSSH 能不能“改名覆盖”。** 如果不支持，环境一侧会先删再改名；第 2 节第 6 条的容错就是为这种情况准备的。
3. **共享文件夹会不会一直挂着。** 需要确认 Cage 重启、或者切换项目之后，共享文件夹是否仍然挂载。如果它只在所属项目打开时才挂载，就需要把桥接目录加进每个常用项目，或者换别的办法。
4. **Desktop 的 Code 标签页会不会运行这些 hooks。** Cage 文档说共用的 hooks 会写进各账号的配置，所以预计会运行。
