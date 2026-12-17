# 用 NAS 监测通知中心

中心留在 Mac 上处理任务、飞书答复和本地文件。NAS 只负责发现中心失联。Mac 向 NAS 只传一个数字，即上一次正式检查记录的 Unix 时间。NAS 在同一条 SSH 会话里返回已确认的心跳时间和最近 90 天的失联、恢复时间与告警结果。上报器只保留这些字段，运营台从 Mac 的私有快照读取。NAS 无需访问收件箱、飞书或虚拟机，也不需要新增监听端口。

## 什么时候提醒

Mac 每分钟读一次中心数据库的 `cycle` 记录。只有 `send=true` 且检查时间在最近 150 秒内才会上报。重复上报同一时间不会延长有效期。预览、单独运行上报程序都不会伪造新的检查记录。

NAS 每 15 秒核对一次。第一次收到有效心跳后开始监测。距最后一次检查满 600 秒时，向本人发一条 Bark。请核对 Mac 电源、网络、SSH 和通知服务，失联本身无法证明某项业务失败。Mac 主动休眠、注销或停止服务也可能触发提醒。

- NAS 服务刚启动时给中心 180 秒恢复。若两台设备一起停电，家中设备不能在停电期间发送通知。
- 在 HTTPS 连接建立前失败时可以重新连接。建立连接后重新读取心跳，若已恢复就取消推送。写入发送记录后才发起请求。回执不明或已被拒绝时不重发，通过状态查看结果。
- 一次失联最多发送一次。恢复后收到两个不同的新时间，间隔至少 30 秒且不超过 210 秒，才重新布防。恢复静默。持久化目录要跨重启保留。
- NAS 不接手定时汇总、答复和本地执行。即使收到心跳，也不能据此判断每项业务和手机通知都正常。

## 在其他设备上部署

适用于有 Docker Compose 的 Linux NAS 和能用 SSH 登录该 NAS 的 Mac。先明确授权 NAS 单独保存本人的 Bark 发送配置，核实账号、主机指纹、可用镜像、时间同步和监测范围。使用 NAS 上的普通账号运行容器。示例沿用 SSH 的个人目录。

1. 在 NAS 创建私有目录 `~/.attention-router-watch` 和其中的 `app`、`inbox`、`secret`、`state`，权限均为 0700。目录不应被其他项目挂载。将本目录的 [compose.yaml](compose.yaml) 放在根目录，将同版 [nas_watch.py](../skills/attention-router/scripts/nas_watch.py) 和 [channels.py](../skills/attention-router/scripts/channels.py) 放入 `app`。
2. 在 NAS 项目根目录的 `.env` 写入 `WATCH_UID` 和 `WATCH_GID`，分别取自 `id -u` 和 `id -g`。将已授权的 [Bark 配置](../skills/attention-router/references/channels.md) 通过加密通道放入 `secret/bark.json`，仅含 `endpoint`，普通文件、权限 0600。不要把它写进命令行、日志、仓库或 Compose 环境变量。
3. Mac 先确认 `attention status` 中正式检查已运行。在安装的 Skill 目录运行下方命令，将占位值换成已核实的 SSH 配置和别名。用当前登录用户的 LaunchAgent 每 60 秒执行一次同一命令，程序和参数都使用绝对路径。SSH 不自动信任新主机。核实 NAS 的 `inbox/cycle` 在更新。

```sh
python3 -I -B scripts/nas_heartbeat.py --ssh-config "<配置文件绝对路径>" --host "<主机别名>"
```

4. 在 NAS 的项目根目录确认已备有受信任的 `python:3.13-alpine` 镜像。先检查 Compose 配置，再启用单个服务。

```sh
docker compose -p attention-router-watch config --quiet
docker compose -p attention-router-watch up -d --no-build --pull never --wait
docker compose -p attention-router-watch exec -T watch python3 -I -B /app/nas_watch.py status
```

健康检查用于核实监测程序在运行。另查 `age_s` 是否持续刷新、`alarm` 是否为空、`bark_config_valid` 是否为真。若已授权一次真实验收，可将上方最后一行中的 `status` 换成 `test-once`。使用独立的 `state/bark-test.json` 记录结果，重复调用只返回已有记录。服务端受理与本人确认设备显示分开验收。

计划长时间关闭 Mac 时，可先在 NAS 项目目录执行 `docker compose -p attention-router-watch stop watch`。等 Mac 正常检查且时间戳再次更新后，再用 `docker compose -p attention-router-watch start watch` 恢复。停用 Mac 中心前也要先停 NAS 监测，以免触发预期内的失联告警。

## 离线回归

在仓库根目录执行 `python3 -B -m unittest discover -s tests -p test_nas_watch.py`。测试使用临时目录、模拟时间和模拟传输，无需网络和真实凭据。
