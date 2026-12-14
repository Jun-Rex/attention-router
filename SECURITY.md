# Security and privacy

## Reporting a problem

Please use [GitHub private vulnerability reporting](https://github.com/Jun-Rex/attention-router/security/advisories/new) for sensitive findings. Include the affected commit, the impact, and a minimal reproduction with synthetic data. Do not post credentials, inbox contents, real messages or full configuration files in issues or logs.

请通过 [GitHub 私密报告](https://github.com/Jun-Rex/attention-router/security/advisories/new)提交安全问题。注明受影响的版本、影响和脱敏复现步骤。请勿在公开问题中粘贴真实消息、配置、设备密钥或日志。

## Trust model

- Run one inbox per trusted owner. The CLI, local database and worker configuration trust the operating system account. An event source label is a consistency check. It cannot authenticate an untrusted network client. Do not expose the CLI or callback handlers directly to the internet.
- Store state outside the checkout. The default directory is `~/.local/state/attention-router`. Keep it owner-only. SQLite stores event fields, choices and delivery records without application-level encryption. Removing a decision from the active inbox does not erase its history.
- Treat configured workers and hooks as programs running with your permissions. Review them before enabling them. Keep commands in trusted local configuration. Never construct a command from a chat message. Use a dedicated, private directory for VM snapshots. Never share the inbox database with a guest.
- A fresh installation has no delivery routes. When enabled, the channel provider receives the destination and the notification content. Source labels may be shown on a lock screen. Feishu can display titles and choices for sources with `card_public` enabled. The selection adapter can expose fixed A/B labels with `allow_ab`. See [channel setup](skills/attention-router/references/channels.md).
- Treat the Feishu CLI and its active profile as trusted. Verify the app, owner, subscription and message path before routing real work. Keep identity bindings and device endpoints out of Git. If delivery is uncertain, check the provider before attempting another send.
- Optional model triage submits task summaries and choices to a local Ollama service. Only enable it with a model and service you trust. Configure external monitoring separately for failures that take the host offline.
