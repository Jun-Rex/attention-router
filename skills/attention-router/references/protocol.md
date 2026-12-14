# 接入协议 v2

命令 `attention` 等价于在 Skill 目录运行 `python3 -B scripts/attention.py`。需要 Python 3.9 以上、SQLite 和系统时区数据。生产者只需能输出 JSON，语言不限。数据库只由一台可信主机维护。

## 从一次离线验证开始

下面脚本在独立临时目录创建收件箱，不改真实通知，也不会启动服务。从 Skill 根目录运行。

```sh
(
  export ATTENTION_HOME="$(mktemp -d)"
  python3 -B scripts/attention.py emit <<'JSON'
{"source":"studio","key":"cut-17-v2","seq":1,"state":"needs_human","title":"终版选片","action":"在剪辑工程里选择 A 或 B。","impact":"未选版前不会安排交付。","choices":["A","B"],"recommend":"B"}
JSON
  python3 -B scripts/attention.py inbox
  python3 -B scripts/attention.py reply 1.1 B
  python3 -B scripts/attention.py inbox --json
  echo '{"source":"studio","key":"cut-17-v2","seq":2,"state":"resolved"}' | python3 -B scripts/attention.py emit
  python3 -B scripts/attention.py inbox
)
```

预期只有一条需要决定的问题。回答后能查到选择，业务源确认后才从列表消失。编号 1.1 只适用于全新的隔离状态。临时目录中的数据是示例，处理实际任务前退出子 Shell。

## 任意脚本或服务

`attention emit` 从标准输入接收每行一个 JSON 对象，一批原子提交。空输入跳过，非零退出表示需要核实接入错误。来源按单一事项发送完整当前状态。接入受信任的转发器时，在接收端固定 `attention emit --source vm1`。不同来源逐个绑定，不能由消息内容自行选择该参数。这个参数只检查一致性，不提供网络认证。不要把 CLI 直接暴露成公网接口。

| 字段 | 语义 |
|---|---|
| `source`、`key` | 来源与本次决定的稳定编号，各 1–96 个 ASCII 字母、数字、下划线、点、冒号或连字符。每个新问题用新 key，不用个人姓名或完整路径 |
| `seq` | 在同一对编号上严格递增的正整数。重传沿用原值，较旧状态被忽略，同版本不同内容拒绝 |
| `state` | `observed` 只计入本次返回的观察数，`watch` 约定回报，`blocked` 先尝试已绑定处理器，`needs_human` 需要本人，`resolved` 这次等待已结束。首尾两类只带以上四字段 |
| `title`、`action`、`impact` | 对 watch、blocked 与 needs_human 必填，依次为简短事实、本人能做的动作、延误影响，每项最多 140 个可打印字符。只写可保存在本机的最少内容 |
| `expect_by` | 仅 watch 必填，已有宽限的最晚回报时间。到期转为等待核查。定期任务每次独立登记，不能只依赖生产者自己报错 |
| `latest` | 可选，最迟提醒时间。由业务期限倒推，不能早于 expect_by。无明确损失则省略 |
| `expires` | 仅用于到时确实不再可操作的旧请求。必须晚于其余时间。过期不再展示或发送，不能视为已成功 |
| `choices`、`recommend` | blocked 和 needs_human 可选。2–5 个互异短选项，建议必须在其中。无明确依据时不推荐 |

时间均为 Unix 秒。定时循环约每分钟检查，紧急提醒预留一轮 60 秒。若回报承诺刚到或仍在推迟，提前量可能不足。期限至少为调度、睡眠和链路留出真实余量。前序观察通过新版本继续登记，正常完成发 resolved，转人工时发 needs_human。已要求本人接手时不能用 watch 静默覆盖。被动进度不能解除已有待办。

同一问题的展示编号形如 `12.3`，分别是本机事项行号和本次决定的起始版本。更改动作、选项、提前时限或改变阶段会产生新版本，使旧操作失效。含选项的事项更改标题、影响、建议、时限或有效期也会使旧选择失效。普通无选项的重复测量仅更新说明时保留认领。决定对象或风险发生实质改变时使用新 key，并撤销旧问题。

## 收件箱与长任务

| 命令 | 行为 |
|---|---|
| `attention status` | 上次检查时间、采集范围、待核查数量、已启用渠道和最近十次投递状态。没有周期运行或间隔持续超过两轮应先排查覆盖 |
| `attention inbox` 或 `attention inbox --json` | 当前待处理和已接手未结项。来源消费回答时按 source、key、ref、有效期复核，不能将回答直接作为执行权限 |
| `attention ack 12.3` | 本人已接手，停止该版本追问。没有解决业务问题 |
| `attention snooze 12.3 30` | 30 分钟后再提醒，不能越过最迟提醒时间或失效时间。已作答的事项不可推迟 |
| `attention reply 12.3 B` | 把本人选择记入本地库。已绑定续办器的事项将执行并核验，普通事项只登记 |
| `attention focus 90` | 90 分钟内抑制普通通知。传 0 解除。独立于 Apple 专注状态，不擅自读取个人活动 |
| `attention dispatch` | 仅预览此刻按配置会发什么，未到时间时为空。加 `--send` 才会调用渠道 |
| `attention cycle` | 先采集启用的数据源再执行预览。已授权的定时进程用 `cycle --send` 处理及投递 |
| `attention retry 12.3` | 修复配置后释放明确失败的记录，下次符合条件时重投。未知回执先查原渠道，不能用此命令重发 |

运行本机长命令时可用 `attention run --minutes 45 --title "样片导出" -- 原命令 参数`。它在启动前登记预期回报，前台等待原命令，保留标准输入输出和退出码，不做超时杀进程。正常退出清除观察，非零退出生成待核实事项。崩溃失联由独立的 cycle 检查。已有业务级回执时优先用 emit，避免重复。这个包装器仅用于用户已授权的本机程序，不能拿传入消息拼接命令。

更多操作见[自动处理、复发与续办](workflows.md)、[飞书决策卡](cards.md)、[虚拟机桥接](agents.md)。用 `attention review` 在终端处理，用 `attention history 编号` 核对原任务是否真正执行。

## 中心配置

默认目录为 `~/.local/state/attention-router`，可用环境变量 `ATTENTION_HOME` 或命令前的 `--home 路径` 指定。状态库和同目录的 `config.json` 留在本机。默认不配任何出站渠道。以下为本机示例。

```json
{
  "timezone":"Asia/Taipei",
  "windows":["12:00","18:30"],
  "routes":{"digest":"mac","urgent":"mac"},
  "sources":{
    "console":{"label":"服务核查"},
    "coverage":{"label":"检查监测来源"},
    "jobs":{"label":"核对长任务"},
    "studio":{"label":"样片待选择","urgent":true}
  }
}
```

- 未登记来源只进本机收件箱。已登记来源可参加普通汇总，只有明确设置 urgent 且存在紧急路由才能即时投递。外发只用白名单公开名称与计数，不发送事件正文。Mac、飞书、Bark 的取舍见[渠道说明](channels.md)。
- 对真正阻塞的短期请求，可在来源配置加 `"batch_after":120`，到时仍在等待即可合并。它补充普通窗口。若恰逢普通窗口，可能提前纳入。已升级的自动处理异常及到期的推迟也可在窗口外合并。自定义专注仍抑制普通汇总。
- 飞书可用 `"prefer_cards":true` 配合 `"digest":"feishu_reply"`。双向路由会显示本机编号和可用操作。仅明确启用 `card_public` 才可展示标题和自定义选项，`selection` 来源可单独允许固定的 A、B。详见[两种答复方式](cards.md)。
- 每个窗口以窗口开始时已经产生的事项为准，允许 15 分钟调度宽限，之后等下一次。15 分钟内就要紧急提醒的事项跳过普通汇总。每个版本每级最多主动投递一次，明确推迟或释放失败记录才可重新安排。未认领的汇总项到最迟提醒时可升级一次。一次投递先占位再发送，异常中断按未知保留，避免重复。跨进程占位与真实显示之间仍存在很短的竞态。
- 需要读取运营台时增加顶层配置 `"console":{"path":"~/…/signals.json","expected":["分组/检查"]}`，替换为真实路径和精确的 ASCII 编号。固定清单可发现整路消失。源格式为每项最近采样数组，单点包含 Unix 秒 at、布尔 ok。连续三次异常且间隔各 30–120 秒才需核查，一次正常撤回。超过 165 秒、未来或非法读数合为一个覆盖问题，旧业务问题不会被当作恢复。
- 新渠道在受信任的投递端注册同一发送函数和允许的等级。新来源只需输出事件，不需要读写数据库或知道凭据。脚本、配置及状态目录须仅对可信本机用户开放。SQLite 存储当前状态与投递记录，未加应用层加密，不要植入聊天原文或机密。发送真实消息前核对个人目标和授权。
