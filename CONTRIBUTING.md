# Contributing · 参与贡献

Small changes with a reproducible example are welcome. You can use Chinese or English. For a security issue, use the [private reporting instructions](SECURITY.md).

欢迎用中文或英文提交问题和改动。请说明任务原来在等什么、何时应该打扰人、收到什么证据后应该停止。安全问题请[私下报告](SECURITY.md)。

## Run locally

```sh
python3 -B examples/when_to_notify.py
python3 -B -m unittest discover -s tests
git diff --check
```

The tests run with simulated identities, transports and temporary state. Keep real messages, device keys, CLI profiles, local paths and private configuration out of fixtures, screenshots and pull requests.

## Adding an adapter

| Change | What to show |
|---|---|
| A new event source | One stable key per decision, ordered updates, replay and a matching resolution |
| A delivery channel | Minimal public content, an explicit recipient, and distinct accepted, rejected and uncertain outcomes |
| An action after a reply | Only the current version may act, a repeated reply has no effect, and a separate check verifies the actual result |

新增来源请补上重复上报、乱序和撤回测试。新增渠道请覆盖明确拒绝与回执未知。新增续办动作请证明旧版本的答复不会触发新任务，并独立验证执行结果。

The installable Skill lives in [skills/attention-router](skills/attention-router). Keep its scripts and reference files self-contained. See the [protocol](skills/attention-router/references/protocol.md) and [worker contract](skills/attention-router/references/workflows.md) for the current interfaces.
