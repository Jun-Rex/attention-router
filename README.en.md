# Attention Router

[中文](README.md) · [Agent Skill](skills/attention-router/SKILL.md) · [Security and privacy](SECURITY.md)

A local inbox for decisions from agents, virtual machines and background jobs. Group routine work, drop resolved requests and interrupt the owner only when waiting could change the outcome.

**When is a reminder actually due?** Suppose you must deliver a video at 16:00. Allow 15 minutes to review two cuts, 20 minutes to upload and check the result, and a 10-minute margin. Your last useful reminder is at 15:15. Choose the cut before lunch and even the noon digest can stay quiet.

## Try it offline

Use Python 3.9 or later with SQLite and system time-zone data on macOS or Linux. The router uses the Python standard library. No account, API key, model or installation is required.

```sh
git clone https://github.com/Jun-Rex/attention-router.git
cd attention-router
python3 -B examples/when_to_notify.py
```

The simulation uses the actual policy engine, an in-memory database and a fake sender. It submits the same event twice. The one-minute scheduler reserves a minute for delivery.

| What happens | Digest | Urgent reminder |
|---|---|---|
| The original workflow confirms the choice at 11:50 | Quiet | Quiet |
| You take ownership at 12:05 | 12:00 | Quiet |
| No one responds | 12:00 | 15:14 |
| Focus mode lasts until 16:00 | Quiet | 15:14 |
| The source has no urgent permission | 12:00 | Quiet |

To see the automatic recovery path, run `python3 -B examples/recover_report.py demo`. An independent process checks the rebuilt report. Add `--conflict` to see how an existing, different file is preserved and one decision is left for the owner.

## Install locally

```sh
python3 -B install.py
~/.local/bin/attention status
~/.local/bin/attention inbox
```

This copies the Skill into the Codex skills directory and creates a user command. A new installation has no outbound routes. Client hooks and background services require separate setup. Use `python3 -B install.py --skills-dir PATH` for a Skill-only installation or `--upgrade` to update managed files.

### Send your first event

This example uses a fresh, temporary inbox and resolves the request at the source. Run it from the repository root. The CLI and detailed reference guides are primarily in Chinese. The event fields accept your own language.

```sh
(
  set -e
  inbox=$(mktemp -d)
  cli=skills/attention-router/scripts/attention.py
  echo '{"source":"render","key":"cut-17","seq":1,"state":"needs_human","title":"Both cuts are ready","action":"Pick A or B","impact":"Delivery depends on your choice","choices":["A","B"]}' | python3 -B "$cli" --home "$inbox" emit --source render
  python3 -B "$cli" --home "$inbox" inbox --json
  echo '{"source":"render","key":"cut-17","seq":2,"state":"resolved"}' | python3 -B "$cli" --home "$inbox" emit --source render
  python3 -B "$cli" --home "$inbox" inbox --json
)
```

Expect one pending decision, then an empty list. Keep the same `source` and `key` for the lifetime of a decision. Increase `seq` only when the state changes. Use `watch` for a promised check-in, `blocked` for a recoverable issue and `needs_human` when only a person can act. Set `latest` to the last useful reminder time in Unix seconds. Urgent delivery also requires a trusted source and an explicitly configured route.

## Returned work

Run `python3 -B examples/returned_delivery.py` for a local two-process demo. The original worker gets the first opportunity to fix a return. A separate reviewer checks the outcome. Replays share a round, while a new return gets a new round. See the [handoff protocol](skills/attention-router/references/coordination.md) for the pull interface, time limits and trust boundary.

Use `attention recommend .` for offline setup suggestions, `attention destination` for local delivery switches, and `attention why REF` to trace a decision.

## Connect a real workflow

1. Choose one trusted host. Keep configuration, SQLite state and channel credentials local. Forward only the facts required to make a decision. Each producer can emit JSON Lines.
2. Configure `~/.local/state/attention-router/config.json` using the [configuration example](README.md#配置自己的第一条提醒). Use `attention cycle` for a preview. Run `attention review` to claim, snooze or answer a request. Use `attention history` to check what happened next.
3. After verifying the configuration, run `python3 -B install.py --mac-service --watchdog --send` on macOS to enable scheduled processing and delivery. Use `python3 -B install.py --stop` to stop the launch agents. Other platforms can schedule `attention cycle --send` with a trusted scheduler.
4. Verify the final result in the source system. Acknowledgement stops reminders. A registered continuation can act on a version-bound choice and must verify the outcome separately.

Supported integrations include [Codex, Claude Code and VM events](skills/attention-router/references/agents.md), [macOS, Bark and Feishu](skills/attention-router/references/channels.md), [Feishu cards and direct replies](skills/attention-router/references/cards.md), and [optional local Ollama triage](skills/attention-router/references/workflows.md). Only connected sources are covered. A sleeping or powered-off host cannot deliver alerts reliably.

Run `python3 -B -m unittest discover -s tests` to check the project. See [contributing](CONTRIBUTING.md), [design and credits](skills/attention-router/references/design.md) and the [MIT license](LICENSE).
