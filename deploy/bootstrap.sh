#!/usr/bin/env bash
# bootstrap.sh — one-time setup for the Threads agent on Amazon Linux 2023 (EC2).
# Run as ec2-user:  bash deploy/bootstrap.sh agent.yourdomain.com
set -euo pipefail

DOMAIN="${1:?usage: bash deploy/bootstrap.sh <webhook-domain>}"
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CADDY_VERSION="2.10.0"

echo "==> Installing system packages"
sudo dnf install -y python3.11 python3.11-pip git tmux

echo "==> Creating virtualenv"
python3.11 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "==> Installing Caddy ${CADDY_VERSION} (static binary)"
if ! command -v caddy >/dev/null; then
  curl -fsSL -o /tmp/caddy.tar.gz \
    "https://github.com/caddyserver/caddy/releases/download/v${CADDY_VERSION}/caddy_${CADDY_VERSION}_linux_amd64.tar.gz"
  tar -xzf /tmp/caddy.tar.gz -C /tmp caddy
  sudo mv /tmp/caddy /usr/local/bin/caddy
  sudo setcap 'cap_net_bind_service=+ep' /usr/local/bin/caddy   # bind 80/443 unprivileged
fi

echo "==> Writing Caddyfile for ${DOMAIN}"
sudo mkdir -p /etc/caddy
sed "s/AGENT_DOMAIN/${DOMAIN}/" "$APP_DIR/deploy/Caddyfile" | sudo tee /etc/caddy/Caddyfile >/dev/null

echo "==> Installing systemd units"
# Substitute the actual app dir into the units
for unit in caddy.service threads-serve.service; do
  sed "s|APP_DIR|${APP_DIR}|g" "$APP_DIR/deploy/$unit" | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now caddy threads-serve

echo "==> Installing weekly token-refresh cron"
( crontab -l 2>/dev/null | grep -v threads_deploy ; \
  echo "0 9 * * 1 cd ${APP_DIR} && .venv/bin/python agent/threads_deploy.py refresh >> refresh.log 2>&1" ) | crontab -

cat << DONE

Bootstrap complete. Remaining manual steps:
  1. EC2 security group: allow inbound TCP 80 and 443 (Caddy needs both;
     80 is used for the ACME HTTP challenge and redirects).
  2. DNS: point an A record for ${DOMAIN} at this instance's public IP
     (use an Elastic IP so it survives stop/start).
  3. Put your env vars in ${APP_DIR}/.env (see deploy/env.example) —
     the systemd unit and your shell both read it.
  4. One-time OAuth:   cd ${APP_DIR} && set -a && . ./.env && set +a && .venv/bin/python agent/threads_deploy.py auth
  5. Start the worker in tmux (interactive approval console):
       tmux new -s agent
       cd ${APP_DIR} && set -a && . ./.env && set +a && .venv/bin/python agent/threads_deploy.py run
     Detach with Ctrl-b d; reattach anytime with: tmux attach -t agent
  6. In the Meta dashboard, set the webhook callback to https://${DOMAIN}/webhook
     with your verify token, subscribed to the 'mentions' field.
DONE
