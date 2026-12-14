# 飞书私聊决策与交互卡片

适用于本人已同意通过专用飞书机器人接收提醒和回答的来源。普通飞书文本渠道仍可独立使用。卡片监听需要官方 `lark-cli`，不开放网络端口，也不在虚拟机中分发凭据。

## 卡片优先，文字备用

下方两种入口可以同时监听。完成本人绑定且已经授权后，在工程根目录执行 `python3 -B install.py --mac-service --watchdog --send --replies --cards`。已有受管安装升级时加 `--upgrade`。更换绑定前先停旧监听，换好后再启用。原进程检测到绑定变化会拒绝旧消息。升级保留运行中的监听代码，按安装提示在空闲时重载并回读状态。

合并以下中心配置，保留已有的其他来源和处理器。本机选版要同时启用 `allow_ab` 并在登记时分别用 `--share-a` 和 `--share-b` 提供可公开的两版差异，每段最多 48 字。两段必须不同，不能包含路径、链接或账号。只发这两段和固定选项，实际文件和路径留在本机。缺少摘要时只提示回本机核对。

```json
{
  "routes": {"digest": "feishu_reply", "urgent": "mac"},
  "prefer_cards": true,
  "sync_feedback": true,
  "sources": {"selection": {"label": "本机选版", "allow_ab": true}}
}
```

- `attention status` 查看 `digest_channel`。卡片要有同一绑定的有效订阅预检和 45 秒内的监听心跳。后台每轮检查是否需要刷新订阅，预检超过 15 分钟失效。预览不会主动连接飞书。
- 发送前卡片不可用时，选择已绑定的文字通道。同一批不会同时发两条。监听尚未就绪且确定未调用发送时，恢复后重新检查仍应提醒的事项。回执不明时不改走文字，不自动重发。
- 回复先于发送回执到达时，在投递开始后的 20 秒内最多暂存 32 条已解析指令，回执匹配后再执行。没有匹配到的消息不能作为批准。更改 `card_public` 会扩大可见内容，默认关闭。

## 引用原消息或带短码作答

如果本人机器人已有消息接收权限，可用 `feishu_reply` 做文字决策，无需启用卡片回调。两条通路都必须核对本人身份，监听进程和投递进程使用同一个私有目录、同一个飞书应用。只在明确授权的等级启用一个渠道。

1. 核对已配置应用的机器人身份和同一应用下本人 open_id。业务应用需要发送消息和接收机器人私聊的权限，并配置长连接事件 `im.message.receive_v1`。本机 CLI 可用 `lark-cli event schema im.message.receive_v1 --json` 查看要求。不要沿用其他业务机器人的身份。
2. 将核实过的 `app_id`、`open_id`、`profile` 和 `cli` 四个字段写入中心私有目录的 `feishu.json`。其中 `cli` 是本机官方 CLI 程序路径。此文件须为普通文件，权限 600。不要放入令牌、应用密钥、项目仓库或虚拟机。也可使用下方所列环境变量。
3. 在中心用 `attention listen-replies` 保持监听，已安装常驻监听任务时无需重复启动。用 `attention status` 检查 `reply_listener`。监听心跳仅证明 CLI 本地连接就绪，不能证明本人已收到或成功回传。
4. 根据授权设置 `routes.digest` 或 `routes.urgent` 为 `feishu_reply`。默认只展示来源标签和本地编号，选择要回本机完成。仅为可安全披露的来源开启 `card_public`，此项允许发送标题和选项。正文、操作详情和影响不转发。
5. 按下面两种方式任选一种。每次发一个指令。最多展示五项，其余只计数。推迟为 30 分钟，不得越过最迟提醒或失效时间。只能使用本条消息实际列出的指令。

| 方式 | 单项示例 | 多项示例 |
|---|---|---|
| 在飞书对原提醒点“回复” | `B` 或 `接手` | `1B` 或 `2 推迟` |
| 在本人和机器人的私聊里直接输入 | `#A35E B` 或 `#A35E 接手` | `#A35E 1B` 或 `#A35E 2 推迟` |

将 `#A35E` 换成本批消息末尾的四位短码，短码和指令之间留一个空格。短码不区分大小写，同一收件箱内不会重复分配。直接发“接手”或“B”无法确定对应的任务，因此不会生效。不要一边引用原消息一边加短码。

普通私聊、群消息、其他人的消息、引用别的消息、编辑过的消息或自由文本都不会触发操作。短码仅定位批次，处理器仍核对应用、本人、会话、原消息和时间戳，按事项版本和一次性动作登记结果。同一消息的其他事项仍可逐个回答。新投递会使同一事项的旧指令失效。指令最长生效七天。中心不拉取消息列表，不保存入站原文，只保留必要的操作结果、去重哈希和短码哈希。监听器离线时应回本机处理，不能假设离线消息一定会补收。

工程内可用 `python3 -B -m unittest discover -s tests -p test_feishu_reply.py` 做离线验证。参考[接收消息事件](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive)和[官方 CLI 事件转换](https://github.com/larksuite/cli/blob/main/events/im/message_receive.go)。

## 交互卡片的内容和权限

- 卡片使用 Card 2.0。蓝色是汇总，橙色是限时事项。每张卡最多三项，文字每批最多五项。只给实际展示的事项登记投递，其余重新核对后分批提醒。应用发送时禁用转发。
- 默认只显示配置中的公开来源名、本地编号、认领按钮。若能推迟 30 分钟且不越过最迟提醒和失效时间，显示推迟按钮。除本机选版的 `allow_ab` 特例外，只有显式标记 `card_public` 的来源会展示标题和选项。动作详情、影响、命令、路径和聊天记录不拼入卡片。标题与选项本身仍需由可信来源脱敏。
- 选择按钮把答案交回本地中心。认领停止提醒，推迟重新安排提醒。回答是否触发续办由本地任务规则决定。远端消息不能指定程序、权限或运行目录。
- 用独立的飞书自建应用，开通机器人、`im:message:send_as_bot` 和 CLI 的 `card.action.trigger` 所需权限。可用 `lark-cli event schema card.action.trigger --json` 确认安装版本要求。当前版本还列出读取卡片的 `im:message:readonly`，尽量把应用可用范围限制到本人。后台「事件与回调」启用长连接回调并订阅卡片交互。同一应用只允许一个 CLI 卡片消费者，不要抢占已有业务服务。
- 在该应用内核对本人 open_id，并确认与 CLI profile 对应。只将 `ATTENTION_FEISHU_APP_ID`、`ATTENTION_FEISHU_OPEN_ID` 注入拥有该路由的发送进程和监听进程。可用 `ATTENTION_LARK_CLI` 指定 CLI 绝对路径，`ATTENTION_LARK_PROFILE` 指定专用 profile，默认用应用 ID 选择。CLI 自行管理应用凭据，卡片适配器不需要读取密钥。后台进程通常不会读取终端环境变量。

## 使用

先在工程根目录用 `python3 -B -m unittest discover -s tests -p test_cards.py` 离线验证。测试全部使用模拟事件和模拟发送，不需要配置任何账号。

确认应用、权限、收件人和业务范围后，启动常驻的 `attention listen-cards`。它会使用已核对应用的 `lark-cli event consume card.action.trigger --as bot`，等待 CLI 明确报告就绪，再定期更新本地心跳。以下为中心配置片段，合并时保留其他来源。更改配置后重启监听。

```json
{
  "routes": {"digest": "feishu_card", "urgent": "mac"},
  "sources": {
    "studio": {"label": "样片选择", "card_public": true},
    "ops": {"label": "运行检查"}
  }
}
```

先用 `attention dispatch` 预览本轮计划。收到真实发送授权后才启用投递。普通汇总按窗口发一张卡，严格按版本核对按钮。监听未就绪或最后一次心跳超过 45 秒，卡片发送报告明确失败。监听就绪只能证明本地进程已接入 CLI，不能证明开发者后台已经订阅回调。验收时需要本人实际点击一个无副作用的样例并核对本地收件箱。

## 收到答复以后

监听器只接受来自已验证应用长连接的 CLI 事件。回调必须匹配本人、原消息、原会话、一次性按钮和当前有效事项。已接手、已撤回、被新卡替换、超过七天或已经作答的旧按钮不再生效。同一事项的兄弟按钮会一起失效。启用 `sync_feedback` 后，仅对启用后收到发送回执的本人私聊原消息更新进度。点击、接手、推迟、核验、撤回分别显示对应状态。核验失败请回本机检查。编辑失败按退避时间重试，不另发消息，不重做业务。为编辑保留消息模板，终态成功回写或七天到期时清理。未启用或更新失败时旧卡外观可能仍有按钮。可用 `attention status` 中的 `callbacks` 和 `feedback` 核对接收及回写。卡片显示不代表中心已收到答案。以 `attention inbox --json` 及业务回执为准。

飞书接口没有给出可核实的发送回执时，先查原消息，不自动重发。只把已绑定 CLI 的本机进程作为可信入口，不能把内部处理函数直接接到公开 HTTP 请求上。

参考[飞书发消息接口](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create)、[长连接接收回调](https://open.feishu.cn/document/event-subscription-guide/callback-subscription/receive-and-handle-callbacks)和[飞书 CLI](https://github.com/larksuite/cli)。
