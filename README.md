# Attention Router

[English](README.en.md) · [接入任意服务](skills/attention-router/references/protocol.md) · [Agent Skill](skills/attention-router/SKILL.md) · [安全与隐私](SECURITY.md)

**同时跑着十个任务，哪件事值得现在打断你？**

Attention Router 是一个在本机运行的个人通知中心。让 Agent、虚拟机和后台任务把需要人处理的事交到同一个收件箱。重复事件合并，已经解决的撤回，能等的集中提醒。只有再等就可能错过机会、而且你仍能改变结果时，才单独提醒。

例如，下午四点交片。你看样片需要 15 分钟，上传和检查需要 20 分钟，再留 10 分钟处理意外。**交付期限是 16:00，最迟提醒你选版的时间是 15:15。** 如果你在 11:50 已经选好了，午间汇总也不用发。

## 跑一次离线演示

需要 Python 3.9+、SQLite 和系统时区数据。以下命令在 macOS 或 Linux 运行，无需安装 Python 第三方包、配置账号或启动服务。

```sh
git clone https://github.com/Jun-Rex/attention-router.git
cd attention-router
python3 -B examples/when_to_notify.py
```

脚本用真实路由规则、内存数据库和模拟发送器回放同一项决定。连续上报两次，只留一个待办。表中的时间是模拟投递时间，紧急提醒为每分钟一次的检查预留了一轮。

| 同一次选片 | 午间汇总 | 单独提醒 |
|---|---|---|
| 11:50 原工程已确认选版 | 无 | 无 |
| 12:05 你已接手 | 12:00 | 无 |
| 始终没人接手 | 12:00 | 15:14 |
| 开启中心的专注模式到 16:00 | 无 | 15:14 |
| 此来源没有紧急权限 | 12:00 | 无 |

![选片泳道图。执行端向中心登记等待，个人决定是否接手，原工程确认后停止后续提醒。](docs/decision.png)

## 怎么接入

| 想做什么 | 从哪里开始 |
|---|---|
| 让一个 Agent 判断什么时候该找我 | [直接阅读或安装 Skill](skills/attention-router/SKILL.md)，按[七个接入问题](skills/attention-router/references/design.md)确定动作、时限和关闭证据 |
| 接入脚本、定时任务、服务 | [JSON Lines 事件和命令行](skills/attention-router/references/protocol.md)。用稳定的来源、事项编号和递增版本更新同一件事 |
| 跟踪 Codex 同步提问、Claude Code 或虚拟机 | [按事件能力选一个入口](skills/attention-router/references/agents.md)。在执行端提取最少状态，处理完成后撤回 |
| 使用 macOS、Bark、飞书 | [选择渠道](skills/attention-router/references/channels.md)。需要本人作答时可用[飞书卡片或带短码的文字](skills/attention-router/references/cards.md) |
| 先自动处理，确实需要时再问 | [注册处理器、移交和独立核验](skills/attention-router/references/workflows.md)。可选本机 Ollama 分流，日常路由不依赖模型 |

**只要方法**，把 [Skill 目录](skills/attention-router)交给兼容工具即可。多个设备共享一个收件箱时，指定一台可信主机运行中心。其他设备只交事件，不分发投递凭据。各自安装 Skill 不会自动同步。

**需要常用命令**，在仓库根目录运行以下命令。默认安装到 Codex 的技能目录并创建用户命令。不会自动配置会话钩子、渠道或常驻服务。

```sh
python3 -B install.py
~/.local/bin/attention status
~/.local/bin/attention inbox
```

终端能找到 `~/.local/bin` 时可以直接用 `attention`。在支持的 Agent 中可以说「用 $attention-router 接入夜间渲染。成功静默，超时先查进度，只有我需要选版本时才提醒。」其他工具可用 `python3 -B install.py --skills-dir 目标技能目录` 只装 Skill。升级时加 `--upgrade`，安装器会核对已有文件的清单。

## 交付被退回时

用 `attention recommend .` 检查项目里可能已有的提醒。按[交接规则](skills/attention-router/references/coordination.md)登记一次退回，原执行者领取后处理，备用只检查结果。超过约定时间仍未解决才请本人介入。用 `attention why 编号` 查看原因，`attention destination` 核对投递目标。

无需账号即可运行 `python3 -B examples/returned_delivery.py`，观察原执行者和只读复核者如何分工。

## 配置自己的第一条提醒

默认只写本地收件箱。下面是最小的 macOS 示例。把它合入 `~/.local/state/attention-router/config.json`，保留已有来源。把时区、窗口和来源名换成你自己的。

```json
{
  "timezone": "Asia/Taipei",
  "windows": ["12:00", "18:30"],
  "routes": {"digest": "mac", "urgent": "mac"},
  "sources": {"render": {"label": "选片", "urgent": true}}
}
```

下面用临时收件箱演练「登记 → 查看 → 撤回」，不会触发正在运行的真实通知。第一次查看应有一个待办，第二次应为空。真实接入时同一项决定使用稳定的来源和编号，状态变化才递增版本。

```sh
(
  set -e
  inbox=$(mktemp -d)
  cli=skills/attention-router/scripts/attention.py
  echo '{"source":"render","key":"cut-17","seq":1,"state":"needs_human","title":"两版都已通过质检","action":"选 A 或 B","impact":"选定后才能交片","choices":["A","B"]}' | python3 -B "$cli" --home "$inbox" emit --source render
  python3 -B "$cli" --home "$inbox" inbox --json
  echo '{"source":"render","key":"cut-17","seq":2,"state":"resolved"}' | python3 -B "$cli" --home "$inbox" emit --source render
  python3 -B "$cli" --home "$inbox" inbox --json
)
```

真实接入时用 `attention dispatch` 预览当下提醒。未到窗口时预览为空是正常的。只有业务方提供最迟提醒时间 `latest` 且来源已获紧急权限，才会升级。等待中的同步提问可用 `batch_after` 单独设定观察期。已升级的自动处理异常、推迟到期的事项也可以提前汇总。

### 后台运行

- 用 `attention cycle` 采集已配置来源并预览。确认路由后，macOS 可用 `python3 -B install.py --mac-service --watchdog --send` 启动每分钟检查和独立的两分钟自检。先去掉 `--send` 可以仅运行预览。
- 用 `python3 -B install.py --stop` 停用本工具的后台任务，保留收件箱。切换预览和发送模式前先停用。其他平台可让已有调度器运行 `attention cycle --send`。
- `attention review` 用于接手、推迟或选择。接手只停止追问。原业务系统确认结果后才结案。中心停止提醒也不会删除已经发出的消息。
- 只覆盖接入的来源。主机休眠或关机时无法保证及时提醒。通知渠道受理与本人实际看到是两件事。需要异机保障时，另设独立心跳检查。

## 验证自动处理

```sh
python3 -B examples/recover_report.py demo
python3 -B examples/recover_report.py demo --conflict
python3 -B -m unittest discover -s tests
```

第一条演示缺失的日报如何由检查程序移交重建，再由独立进程复算，最终留下零条待办。第二条模拟遇到同名但内容不同的报告，保留原件并留下一个待办。示例在临时目录运行。只有提前登记的处理器能执行动作，聊天回复不能指定要运行的命令。

## 致谢与许可

同一问题不反复询问、可恢复故障先交给自动处理的设计，借鉴了卡兹克的 [Agent Autoloop](https://github.com/KKKKhazix/agent-autoloop) 和 [AIHOT](https://github.com/KKKKhazix/AIHOT)。更多依据见[设计说明](skills/attention-router/references/design.md)。

[贡献指南](CONTRIBUTING.md) · [MIT 许可证](LICENSE)
