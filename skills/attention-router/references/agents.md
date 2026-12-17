# 让 Agent 只在等你时报告

生产者只接收本人委托、由本地可信配置指定的会话。通用等待只证明需要回原会话，不提供审批、答复选项或执行权限。若原任务本身已有业务级待办，优先用那条，避免重复。

## 选一种接入方式

| 输入 | 使用方式 | 何时停止提醒 |
|---|---|---|
| Codex 本人客户端的 App Server 事件镜像 | `agent_bridge.py codex`，每个请求单独编号 | 仅同一实例、线程和请求号的 `serverRequest/resolved` |
| Claude Code 主会话的 Notification 或已核对的会话状态 | `agent_bridge.py claude`，每个会话聚合一条 | 该会话的 SessionEnd，或明确恢复工作的同会话状态 |
| 已有执行器已核准一条独立等待的状态与版本 | `agent_event.py`，由执行器明确指定 key 和 seq | 执行器须自行核对请求归属 |

前两种使用当前时间的纳秒值作为版本号。同一来源固定使用一个生产者，事件按发生顺序转换。重传时发送已经转换的事件，不能把旧 Hook 当新事件再次转换。等待信号有效 15 分钟，未续报即停止使用它，不推断任务成功。可给这类来源单独配置 `batch_after`，例如 120 秒后合并尚未解除的等待。中心的专注策略仍然生效。要持续跟踪超过 15 分钟的等待，需由可信来源复核后续报，或另外登记业务回报期限。

## Claude Code 和私有虚拟机

只把 `scripts/agent_bridge.py` 放在可信的执行端即可。它只用标准库，不启动 Claude，不碰账号或会话文件。使用者在已有授权的个人环境中，把以下片段合并到可信 Hook 设置，保留其他处理器。示例假设执行端有 Python 3.9 以上，脚本位于本人本地的私有目录，已有的单独目录允许宿主只读接收。按实际安装位置替换路径，不新开共享或网络入口。

```json
{
  "hooks": {
    "Notification": [{
      "matcher": "permission_prompt|elicitation_dialog|elicitation_url_dialog",
      "hooks": [{"type": "command", "command": "python3 -I -B \"$HOME/.local/lib/agent_bridge.py\" claude --source vm1 --spool \"$HOME/agent-waits\""}]
    }],
    "SessionEnd": [{
      "hooks": [{"type": "command", "command": "python3 -I -B \"$HOME/.local/lib/agent_bridge.py\" claude --source vm1 --spool \"$HOME/agent-waits\""}]
    }]
  }
}
```

- `--spool` 的目标须已存在，使用 0700 权限，只交给本人及可信发送进程。每项以摘要为文件名，用同目录原子替换写入最新状态，宿主单独读取。生产端和中心需要校时。宿主的 `config.json` 合并以下配置，路径换成宿主查看同一目录的实际位置。
- 如执行器和中心运行在同一用户环境，使用完整技能目录中的脚本，将 `--spool 目录` 改成 `--emit`，直接投给本机收件箱。此时不需要目录映射。两种模式都会保持 Hook 标准输出为空，不回传工具决定。只给其他已授权的传输程序使用 `--stdout`，不要让输出直接进入 Agent。
- 仅处理 `permission_prompt`、`elicitation_dialog`、`elicitation_url_dialog`。跳过子 Agent、空闲提示、普通停止、审批前信号。Notification 没有逐请求编号，不能拿一次 PostToolUse 或下一条用户消息推断所有并行问题都已解决。
- 只装 Hook 时，用户处理完后到 SessionEnd 之间可能仍有旧提示。已具备权威状态来源时，把对应版本 `claude agents --json --all` 输出中已委托的一条记录交给同一脚本。使用完整 sessionId，复核 `status=waiting` 并有明确等待原因才续报。恢复到 busy 或后台 done 且无待答原因时撤回。列表空、来源离线、刚建会话或信息不足时都不推断恢复。脚本本身不轮询，不调用该命令。

```json
{
  "sources": {"vm1": {"label": "回虚拟机核对等待", "batch_after": 120}},
  "spools": {"vm1": "~/agent-waits"}
}
```

## 定位和错过的等待

中心仅接收会话摘要的前八位十六进制短码 `wait_code` 和固定类别 `wait_kind`。在本机用 `attention inbox` 查 Codex 会话名。来宾可安装 `scripts/locator.py` 为可执行文件 `~/.local/bin/attention-locate`，再带短码查询本地项目和会话片段。只有唯一匹配才展示，不上传标题和会话原文。

来源按需启用 `recheck_missed: true`。带短码且从未投递的等待失效后，保留最多 12 小时的回原任务核实提示。它不给审批选项，不升级为紧急提醒，已撤回、已接手或已经提醒过的旧等待不重复提醒。

## 已有 Bark 的来宾怎样并入同一收件箱

仅适合本人已启用下文所述兼容 Bark 处理器的来宾。把同版 `vm_forward.py`、`vm_filter.py`、`agent_bridge.py` 放在同一个受信任的来宾目录。脚本固定用来源 `vm1`，宿主按上面的配置读取同一个私有目录。其他来宾另分来源和目录，不能共用同一标识。目录里只放事件快照，不放渠道配置、数据库或可执行文件。

使用下列命令替换原通知处理器。将三个绝对路径换成来宾的实际位置，保留与通知无关的钩子。切勿与另一套主动推送并行。

```sh
python3 -I -B /trusted/vm_forward.py /trusted/bark_notify.py /private/AttentionEvents
```

| 执行点 | 设置与处理 |
|---|---|
| PreToolUse | 匹配 `^(AskUserQuestion\|ExitPlanMode)$`，按会话和工具编号去重 |
| PostToolUse、PostToolUseFailure | 同样匹配，撤回对应编号，撤回写入失败时留待后续事件再试 |
| PermissionRequest | 仅在来宾保存工具和参数摘要，不建项，不返回权限决定。它在询问前触发，也会在无法询问、直接自动拒绝时触发，所以不能当作有人在等。一般工具的 PostToolUse 和 PostToolUseFailure 可在存在 `~/.local/state/attention-router-vm/permissions.pending` 时调用同一个处理器，撤回与之配对的那一项。相同请求有多条时只认已建项的那条，仍不唯一就不猜测对应关系 |
| Notification | `permission_prompt` 只在确实询问到人、约 6 秒未答时出现，此时才建项：配给 90 秒内尚未配对、登记时间最接近 6 秒前的权限请求，找不到时同会话合并为一项。独立表单单列。无请求号的通知不能靠其他工具结束证明已处理 |
| Stop | 只复用原处理器已核实的阻塞判断，普通结束不通知 |
| SessionEnd | 撤回同会话等待，接下来 15 秒抑制乱序事件，此时立即恢复同一会话也可能略过新请求 |

等待最多保留 15 分钟。在询问框里拒绝不会产生配对的撤回事件，这一项要等会话结束或到时限才消失。共享明确不可写时，仅原有兼容类别可走来宾本地 Bark。独立表单没有此备用渠道，链路恢复后允许原来源重新上报。写入结果不明时不另发。专用目录可见不能证明来宾正在上报。验收时用脱敏模拟问题重复上报两次，核对宿主仅一项，再发配对的结束事件并确认撤回。另测来宾离线、乱序和并发表单。投递与真实会话是否加载 Hook 分别验收。

## Codex 桌面和 CLI 的本地提问

在需要接入的本机用户配置 `config.toml` 中合并下列命令。示例适用于 macOS 默认 Skill 目录。使用其他安装路径时指向同一套可信脚本和 Python 3.9 以上解释器。不要同时在 hooks.json、插件和 TOML 重复配置。个人中心的来源配置可加入 `"mac1":{"label":"核对 Codex 提问","batch_after":120}`，不授紧急权限。

```toml
[[hooks.PreToolUse]]
matcher = "^request_user_input$"
[[hooks.PreToolUse.hooks]]
type = "command"
command = '/usr/bin/python3 -I -B "$HOME/.codex/skills/attention-router/scripts/codex_wait.py"'
async = true
timeout = 2

[[hooks.PostToolUse]]
matcher = "^request_user_input$"
[[hooks.PostToolUse.hooks]]
type = "command"
command = '/usr/bin/python3 -I -B "$HOME/.codex/skills/attention-router/scripts/codex_wait.py"'
async = true
timeout = 2

[[hooks.Stop]]
[[hooks.Stop.hooks]]
type = "command"
command = '/usr/bin/python3 -I -B "$HOME/.codex/skills/attention-router/scripts/codex_wait.py"'
async = true
timeout = 2

[[hooks.Interrupt]]
[[hooks.Interrupt.hooks]]
type = "command"
command = '/usr/bin/python3 -I -B "$HOME/.codex/skills/attention-router/scripts/codex_wait.py"'
async = true
timeout = 2
```

**需本人审阅实际命令。** 桌面端选择输入框的 Review hooks 或 Settings → Hooks，CLI 用 `/hooks`。非托管 Hook 通过审阅前会跳过，定义变化后要复核。只添加配置不能证明已生效。用新会话中真实的同步提问核对收件箱，再在原会话作答，核对该条消失。离线重放和配置发现不能代替这个检查。

- `PreToolUse` 只表明准备调用同步提问。脚本以会话、回合、工具调用的摘要登记一个临时核实项。15 分钟内没有新的证据就停止展示，不能据此判断任务成功或停工。对应 `PostToolUse` 撤回这一项。乱序到达时清除优先。同一轮的 `Stop` 或 `Interrupt` 只清理这轮遗留的提问，不影响其他回合。普通结束本身不会产生待办。Stop 后的 15 秒内抑制迟到的同轮前置事件，若其他钩子让同轮立刻继续，期间的新问题也可能被略过。
- 脚本不保存问题、回答、命令、原始标识或会话路径，只写本机收件箱。后台 Hook 无权改写工具或作审批决定。审批预告 `PermissionRequest` 缺少工具调用编号，且可能被其他处理器消解，不用于建项。
- 在核对的 0.177.4 中，只有计划模式的[同步请求](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/handlers/request_user_input.rs#L62-L83)带阻塞语义，Hook 的 permission_mode 不能代替协作模式。[异步提问](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/handlers/request_user_input_async.rs#L128-L146)发送后立即返回，不提供可靠的答复配对，故跳过。仅产生异步问题的会话没有这一类待办。参见[工具 Hook 名称](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/registry.rs#L1343-L1350)与[官方信任流程](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)。

## Codex 的独立请求

从技能目录执行。将已有可信客户端中已交给本人的服务器请求及其清除事件逐行交给标准输入。可加 `--session` 固定一个线程。每次 App Server 新启动选一个新的实例标识，整个生命周期固定不变。下面只模拟一轮请求和撤回，不连接客户端。

```sh
python3 -I -B scripts/agent_bridge.py codex --source mac1 --instance demo01 --session sample --stdout <<'EVENTS'
{"method":"item/tool/requestUserInput","id":4,"params":{"threadId":"sample","isBlocking":true}}
{"method":"serverRequest/resolved","params":{"threadId":"sample","requestId":4}}
EVENTS
```

- 桥接端识别命令、文件、权限审批、MCP 表单和明确 `isBlocking=true` 的问题。只在客户端确认仍需本人处理后转交，自动处理的审批不进入此通道。保留原客户端处理请求的职责，不用桥接脚本替换原始 App Server。
- Codex 的 `PermissionRequest` 只表明准备询问。原始 Hook 不能提供可靠配对的请求号。普通 `Stop`、`notify` 回合结束、`thread/status/changed` 都不会直接关闭具体请求。安装脚本本身也不会接入已有桌面会话。另起一个空的 App Server 无法证明目标会话的等待状态。
- 版本以所用客户端为准。可通过 `codex app-server generate-ts --out 临时目录` 检查协议。未获审阅和信任的非托管 Codex Hook 不应计入覆盖范围。

## 已完成配对的执行器

`scripts/agent_event.py` 接受一条已核实的状态。由调用方持有来源、会话、请求映射，按每次独立等待传入不同 key，seq 在同一问题内严格递增。只有能确认该会话恰好一项等待时，才允许用单个线程状态代表请求。例如，已知唯一等待时可以用 Codex 的 activeFlags。多项等待使用上面的逐请求桥接。

```sh
echo '{"type":"active","activeFlags":["waitingOnApproval"]}' |
  python3 scripts/agent_event.py codex --source mac1 --key review7 --seq 1
echo '{"kind":"background","state":"blocked","status":"waiting","waitingFor":"input needed"}' |
  python3 scripts/agent_event.py claude --source vm1 --key job1 --seq 1
echo '{"kind":"background","state":"working","status":"busy"}' |
  python3 scripts/agent_event.py claude --source vm1 --key job1 --seq 2
```

转换结果可在可信中心经 `attention emit --source 该来源` 摄入。不要将未经核实的终端输出或聊天正文当作事件。若已有真实选项，使用单一业务适配器按[协议](protocol.md)保留选项、动作与有效期，不能交替发送通用等待和业务决定。接入验收要同时检查重复事件、并发请求、旧状态、等待过期和原业务是否真正恢复。

依据 [Codex App Server](https://learn.chatgpt.com/docs/app-server)、[Codex Hooks](https://learn.chatgpt.com/docs/hooks)、[Claude Code 通知钩子](https://code.claude.com/docs/en/hooks#notification) 和 [Claude Code 会话状态](https://code.claude.com/docs/en/agent-view#read-session-state-from-a-script)。


## 虚拟机只能独立通知时

同一问题只选一个主动出口。无法复用共享通道时，已具备本人 Bark 通知的 Mac 来宾可以独立降噪。仅适用于已有受信任 Python Hook，其模块提供 push(title,body,level) 与 on_stop(data)，且导入不会主动执行。用原解释器运行 `-I -B /path/vm_filter.py /path/bark_notify.py`，替换原来的三个通知处理器命令，其他钩子保持不变。没有原有授权和兼容模块时不要套用。

普通 Stop、闲置与子任务静默。保留本人提问、方案选择、明确的权限提示，以及原阻塞判定确认仍需本人的停止事件。只用原渠道发送固定摘要，不转发对话、命令或路径。已知工具编号去重 15 分钟，无编号只短时合并，避免误压新问题。前置提问仍可能被其他处理器消解，不能当作业务状态。该模式不与中心共享记录，也无法从通知远程同意操作。改为统一桥接前先撤下重复发送路径。
