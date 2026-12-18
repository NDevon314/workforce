# Security

Keeping your keys out of git, and what agents can and can't do on your machine.

- [Keeping API keys out of GitHub](#keeping-api-keys-out-of-github)
- [Security notes](#security-notes)

## Keeping API keys out of GitHub

- **Where keys live.** Keys are stored in environment variables or in `~/.workforce/secrets.env` (mode 600, outside the
  repo; this is where the Setup page saves them). `config.yaml`, `.env*`, `*.pem`, `*.key` and the workspaces are all
  gitignored. Put keys in your environment, never in `config.yaml`: it only names the env var (`api_key_env`).
- **Git hooks.** `scripts/install.sh` / `install.ps1` run `git config core.hooksPath .githooks`. After that, every
  commit and every push is scanned by `scripts/check_secrets.py`. It catches well-known key formats (Anthropic, OpenAI,
  GitHub, AWS, Google, Hugging Face, Slack, private keys) and the exact values of the keys on your machine. A failed scan
  stops the commit or push. In a fresh clone, run `git config core.hooksPath .githooks` once.
- **GitHub Action.** `.github/workflows/secret-scan.yml` scans every push, and the full history, on GitHub's side too.
- **Agents can't leak them.**
  - Shell commands that agents run get no credential environment variables.
  - OpenClaw and Hermes get none of Workforce's keys; they use their own configured providers.
  - Any real key value, or anything that looks like a key, is replaced with `[REDACTED]` in tool output, agent logs, the feed, the playbook, saved state, the event log, and in files agents write.
- **Deliberate fakes.** Test fixtures that look like keys are allowed only by fingerprint in `.secretscan-allow`, which
  holds SHA-256 hashes and never the values. You can also add `secret-scan: allow` on a line.
- **GitHub's own protection.** Also turn on GitHub's push protection if your plan has it: repo Settings → Code security.

Manual checks: `python scripts/check_secrets.py --all` (tracked files) and `--history` (every commit).

## Security notes

- Workers run real shell commands (`run_command`) and edit files inside the workspace, on your machine. Set `tools.allow_shell: false` to disable this.
- The PC running Workforce needs no sign-in. Every other device, and anything coming through a proxy (including `tailscale serve`), must sign in with the password from Setup. See [Using Workforce from your phone](phone.md).
- `claude_code.permission_mode: acceptEdits` is the conservative setting. `bypassPermissions` lets Claude Code run any command unattended. Hermes with `--yolo` is similar.
- Claude Code workers run headless, so they can't answer permission prompts. With `tools.allow_shell` on (the default),
  they're allowed shell commands up front (`--allowedTools Bash,PowerShell`), the same access other workers get through
  `run_command`; otherwise every command they try is refused and they can't run their own scripts or tests. Set
  `claude_code.allowed_tools` to narrow it (for example `["Bash(python *)"]`) or to `[]` for none.
- **Approval gates.** You can make risky actions wait for your yes: on the Setup page under **Approvals**, or with
  `tools.require_approval` in `config.yaml` (empty by default, so nothing changes until you switch it on). Choose from
  `shell`, `delete`, `web_post`, `hire`, `fire` and `spend`, or name single tools. A gated action asks you in Questions
  (Approve / Deny / Approve always) and only runs on a yes. The question shows the action's details with secrets
  hidden. "Approve always" remembers that one exact action for that business; it's kept in the business's saved state.
  No answer in time means no.
- **Gated shell means no shell for Claude Code workers.** Claude Code runs headless and can't stop mid-run to ask you.
  So when `shell` is gated, Workforce leaves Bash and PowerShell out of `--allowedTools` (even ones you listed in
  `claude_code.allowed_tools`) and passes `--disallowedTools Bash,PowerShell`. Those workers can still read and edit
  files. OpenClaw and Hermes run their own tools, so gates don't reach inside them.
- Ollama and ComfyUI on a second machine are unauthenticated. Expose them to your LAN only.
