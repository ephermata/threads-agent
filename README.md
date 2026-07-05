# threads-agent

An Opus 4.8-powered agent that posts about the LLM provider abstraction/lock-in
thesis on Threads and replies to people who mention it.

## Layout

- `agent/social_agent.py` — provider-agnostic core: Opus writer, separate guard
  classifier (defense-in-depth against prompt injection), dedup state, and a
  human approval gate. The action space is fixed in code: inbound text can only
  ever produce a reply to its author, never any other action.
- `agent/threads_deploy.py` — Threads plumbing: OAuth (long-lived token +
  refresh), signed webhook receiver for real-time mentions, and the worker loop.

## Setup

1. `pip install -r requirements.txt`
2. Create a Meta app (Business type) with the Threads use case and scopes:
   `threads_basic, threads_content_publish, threads_read_replies,
   threads_manage_replies, threads_manage_mentions`. Configure the webhook
   callback (`/webhook`) with your verify token, subscribed to `mentions`.
3. Export env vars: `ANTHROPIC_API_KEY`, `THREADS_CLIENT_ID`,
   `THREADS_CLIENT_SECRET`, `THREADS_REDIRECT_URI`,
   `THREADS_WEBHOOK_VERIFY_TOKEN`.
4. One-time auth: `python agent/threads_deploy.py auth`
5. Run the webhook receiver (HTTPS required): `python agent/threads_deploy.py serve`
6. Run the worker: `python agent/threads_deploy.py run`
7. Cron weekly: `python agent/threads_deploy.py refresh`

Keep `APPROVAL_MODE = True` in `social_agent.py` until you trust the output —
every post/reply waits for manual confirmation at the worker console.

**Never commit** `threads_token.json`, `agent_state.json`, or the inbound queue
files (already in `.gitignore`) — the token file contains your live access token.

## Deploying on EC2 (Amazon Linux 2023)

A ready-made kit lives in `deploy/`:

```
git clone https://github.com/ephermata/threads-agent.git
cd threads-agent
bash deploy/bootstrap.sh agent.yourdomain.com
```

The script installs Python 3.11 + tmux, creates a venv, installs Caddy as a
static binary (not in AL2023 repos), writes the Caddyfile and systemd units
(`caddy`, `threads-serve`), and adds the weekly token-refresh cron. It then
prints the remaining manual steps: open ports 80/443 in the security group,
point DNS (use an Elastic IP), fill in `.env` from `deploy/env.example`, run
the one-time OAuth, and start the worker in tmux for the interactive approval
console. The webhook receiver runs under systemd; the worker runs in tmux so
you can approve drafts from any SSH session (`tmux attach -t agent`).
