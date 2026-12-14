# 个人通知渠道

只在负责投递的可信设备上配置凭据。虚拟机、业务服务和 Agent 只报事件，不能指定收件人。用户需明确授权投递的范围、渠道和本人目标。已有凭据、测试成功或过去启用过，都不能替代这次授权。

## Mac 本地通知

`mac` 通过当前用户的系统通知显示一条合并提示，不联网。命令返回成功只表示系统接受调用。是否显示由系统权限和专注设置决定。若启用了 iPhone 通知镜像，同一等级只选择一个主动渠道。

## Bark 用于有时限的紧急接手

给发送进程注入以下两个变量之一。

- `ATTENTION_BARK_ENDPOINT` 是该设备的 HTTPS 地址，格式为 `https://<服务器>/<设备键>`，去掉测试文字及查询参数。
- `ATTENTION_BARK_CONFIG` 指向本人私有的 JSON 文件，含 `endpoint` 字段，格式同上。不会自动寻找或激活旧配置。文件仅本人可读。

发送器将设备键和脱敏文字放入 HTTPS 请求体，使用 `timeSensitive`，不请求重要警告权限。[Bark 的 id 参数](https://github.com/Finb/Bark/blob/master/docs/params.md) 可以替换同一标识的通知，要求 App ≥ 1.5.2、服务端 ≥ 2.2.5。替换仍可能打扰人，发送前先合并。iPhone 与配对手表通常由[系统择一提示](https://support.apple.com/zh-cn/108369)，只投递一个设备键。能否在专注时显示要看[本人设置](https://support.apple.com/en-ie/guide/iphone/iph21d43af5b/27/ios/27)。

### 飞书先提醒，Bark 只在时限到达时介入

中心配置示例供合入已有配置，凭据和校验回执均保留在本机。文件应仅限本人读取，使用普通文件，不能用软链接。

```json
{
  "routes": {"digest": "feishu_reply", "urgent": "bark", "fallback": "mac"},
  "prefer_cards": true,
  "bark_config": "~/.config/attention/bark.json",
  "sources": {"personal": {"label": "本人决定", "urgent": true}}
}
```

1. P3 正常完成或普通观察不推送。P2 普通决定汇总。P1 有限时或明确等待的事项优先由飞书提示。有需要时先按[本人绑定说明](cards.md)接入飞书。已读无法代替主动接手。
2. P0 只允许已授权来源在明确的 `latest` 到来前一轮进入紧急渠道。明确核实的紧急故障可以用最迟提醒为当前时间的 `needs_human` 事件，并指定真实失效时间。未核实的健康信号、临时等待过期和模型建议都不能单独触发 Bark。
3. 明确失败时单次转到 Mac。回执不确定时不重发 Bark，至少等 60 秒后再检查，仍然有效才由 Mac 单次提示。原推送可能已到设备。Mac 提示成功仅代表系统接受调用。独立守护只记录这条备用路径的缺口，不再叠加提醒。主机离线或两条渠道均失效时无法保证到达。
4. 用 `attention status` 检查 `bark_config_valid`、`urgent_sources`、`routes` 和投递历史。配置检查只核对本机文件和格式。推送服务受理和手机显示须分开验收。

## 飞书用于本人单聊

使用专门的飞书企业自建应用，开启机器人能力并开通 `im:message:send_as_bot`。尽量将可用范围限定为本人。给发送进程注入 `ATTENTION_FEISHU_APP_ID`、`ATTENTION_FEISHU_APP_SECRET`、`ATTENTION_FEISHU_OPEN_ID`。务必在同一应用下核对本人 open_id。`ou_` 前缀只能确认格式，无法验证身份。

适配器通过[应用凭证接口](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/tenant_access_token)获取仅限发消息的令牌，令牌只在内存中使用。只发[普通文本单聊](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create?lang=en-US)。相同 `uuid` 的去重窗口为一小时。文本渠道不接收已读或审批回调。需要按钮、引用回复或短码时，改用[本人机器人与双向通道](cards.md)。双向通道通过已授权的官方 CLI 工作，不向中心复制应用密钥。

## 投递证据

预览使用 `python3 scripts/attention.py dispatch`。只有实际授权、核对目标和预览后，才可加 `--send`。不把私钥、应用密钥或含敏感参数的链接写进命令、日志、仓库或消息。发送器使用直接 HTTPS 连接，校验证书，不跟随跳转。网络不允许直连时保持本地模式。

| 回执 | 含义 | 处理 |
| --- | --- | --- |
| `accepted` | 渠道受理。飞书还返回消息编号 | 仍要等待本人接手或业务状态变化 |
| `failed` | 配置或鉴权失败，或渠道明确拒绝 | 检查安全错误码，修正后复核事项是否仍需发送 |
| `unknown` | 投递超时、回执不完整、跳转或服务端结果不明 | 先查原渠道，避免重复发送或立即转投其他渠道 |

适配器单次调用只尝试一次投递。接入新渠道时，沿用 `send(channel, token, title, body)` 和以上三种回执。每次投递使用稳定的小写标准 UUID。不同事项或不同轮次使用不同 UUID。首次实机验收只用脱敏测试内容，分别记录渠道受理、设备显示和人工确认。

## NAS 独立失联提醒

需要覆盖 Mac 休眠、停电或通知中心卡住时，可用第二台常开的 NAS 独立检查中心心跳。取得本人对 NAS 保存 Bark 配置和失联告警的授权后，再按工程内的 `nas/README.md` 部署。不要复制飞书凭据、聊天内容或收件箱，不在共享盘上运行中心数据库。

- Mac 每分钟用 `nas_heartbeat.py` 读取正式检查时间，通过已绑定的 SSH 推送一个时间戳。预览和过期检查不会续期。
- NAS 上的 `nas_watch.py` 每 15 秒核对。连续失联 10 分钟，最多向本人发一次 Bark。失联也可能是 SSH 连接中断。重新连接后，至少两次相隔 30 秒的新心跳才恢复提醒资格。恢复时不另发通知。
- NAS 与 Mac 同时停电或家庭网络完全断开时，家中设备无法实时发出通知。NAS 不接手 Mac 本地任务。原有本机守护程序和飞书答复仍由 Mac 负责。
