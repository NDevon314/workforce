# Security

## Reporting a problem

Please don't open a public issue for a security problem. Use **Report a vulnerability** on this repository's
**Security** tab (GitHub's private vulnerability reporting). You'll get a reply there.

## What to know before running Workforce

- Workforce's agents run real shell commands and edit files inside a business's workspace on your computer. Set
  `tools.allow_shell: false` to turn shell commands off.
- Never port-forward the dashboard (port 8765) on your router. Use Tailscale to reach it from outside your home.
  Every device other than the PC itself must sign in with a password.
- Ollama and ComfyUI have no sign-in. Only open them to your own network.
- API keys live in your environment or in `~/.workforce/secrets.env`, never in the repository. Commits and pushes are
  scanned for keys (see [docs/security.md](docs/security.md)).
