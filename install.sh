#!/usr/bin/env bash
# One-line installer / updater for the Multi-Chain Deployment Alert Bot.
#   curl -fsSL https://raw.githubusercontent.com/danielokolo1/Deployment-alerts-bot/main/install.sh | sudo bash
# Re-running it updates the bot and keeps your saved keys.
# It only touches /opt/deploy-alert-bot and its own Docker container ("deploy-alert-bot").
set -euo pipefail

REPO="https://github.com/danielokolo1/Deployment-alerts-bot.git"
DIR="/opt/deploy-alert-bot"

say()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*"; }
ask()  { # ask "Question" VAR [required]
  local q="$1" var="$2" req="${3:-}" val=""
  while true; do
    printf '\033[1m%s\033[0m ' "$q" > /dev/tty
    IFS= read -r val < /dev/tty || val=""
    val="$(printf '%s' "$val" | tr -d '[:space:]')"
    if [ -n "$val" ] || [ -z "$req" ]; then break; fi
    warn "This one is required."
  done
  printf -v "$var" '%s' "$val"
}

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run as root (add 'sudo' before 'bash')." ; exit 1
fi

say "Installing basic tools"
export DEBIAN_FRONTEND=noninteractive
apt-get -o DPkg::Lock::Timeout=600 update -qq
apt-get -o DPkg::Lock::Timeout=600 install -y -qq git curl ca-certificates >/dev/null

if ! command -v docker >/dev/null 2>&1; then
  say "Installing Docker"
  apt-get -o DPkg::Lock::Timeout=600 install -y -qq docker.io >/dev/null 2>&1 || curl -fsSL https://get.docker.com | sh
fi
if ! docker compose version >/dev/null 2>&1; then
  apt-get -o DPkg::Lock::Timeout=600 install -y -qq docker-compose-v2 >/dev/null 2>&1 \
    || apt-get -o DPkg::Lock::Timeout=600 install -y -qq docker-compose-plugin >/dev/null 2>&1 \
    || curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker >/dev/null 2>&1 || true
docker compose version >/dev/null || { echo "Docker Compose could not be installed."; exit 1; }

say "Downloading the bot into $DIR"
if [ -d "$DIR/.git" ]; then
  git -C "$DIR" fetch -q origin && git -C "$DIR" reset -q --hard origin/main
else
  rm -rf "$DIR.tmp" && git clone -q "$REPO" "$DIR.tmp"
  mkdir -p "$DIR" && cp -a "$DIR.tmp/." "$DIR/" && rm -rf "$DIR.tmp"
fi
cd "$DIR"
[ -f config.toml ] || cp config.example.toml config.toml
mkdir -p data

configure=yes
if [ -n "${BOT_TOKEN:-}" ]; then
  # non-interactive mode (e.g. Vultr cloud-init user-data): values come from environment variables
  trim() { printf '%s' "$1" | tr -d '[:space:]'; }
  TG_TOKEN="$(trim "$BOT_TOKEN")"; TG_ADMIN="$(trim "${ADMIN_ID:?ADMIN_ID is required}")"
  HELIUS="$(trim "${HELIUS_KEY:-}")"; ALCHEMY="$(trim "${ALCHEMY_KEY:-}")"; TG_EXTRA="$(trim "${EXTRA_CHAT_ID:-}")"
  configure=env
elif [ -f .env ]; then
  ask "Saved keys found. Keep them? (Y/n):" keep
  case "${keep,,}" in n|no) configure=yes ;; *) configure=no ;; esac
fi

if [ "$configure" = yes ] || [ "$configure" = env ]; then
 if [ "$configure" = yes ]; then
  echo
  echo "Paste each value and press Enter. Optional ones can be skipped with Enter."
  echo
  ask "1/5  Telegram bot token from @BotFather (required):" TG_TOKEN required
  ask "2/5  Your Telegram user id from @userinfobot (required):" TG_ADMIN required
  ask "3/5  Helius API key or RPC URL (Solana; Enter to skip):" HELIUS
  ask "4/5  Alchemy API key or URL (Ethereum + Robinhood Chain; Enter to skip):" ALCHEMY
  ask "5/5  Extra Telegram group/channel id for alerts (optional):" TG_EXTRA
 fi

  # accept either the bare key or the full URL copied from the dashboard
  HELIUS="${HELIUS##*api-key=}"; HELIUS="${HELIUS%%&*}"
  ALCHEMY="${ALCHEMY##*/v2/}"; ALCHEMY="${ALCHEMY%%/*}"; ALCHEMY="${ALCHEMY%%\?*}"
  sol_wss=""; sol_http=""; eth_wss=""; eth_http=""; rh_wss=""; rh_http=""
  if [ -n "$HELIUS" ]; then
    sol_wss="wss://mainnet.helius-rpc.com/?api-key=$HELIUS"
    sol_http="https://mainnet.helius-rpc.com/?api-key=$HELIUS"
  fi
  if [ -n "$ALCHEMY" ]; then
    eth_wss="wss://eth-mainnet.g.alchemy.com/v2/$ALCHEMY"
    eth_http="https://eth-mainnet.g.alchemy.com/v2/$ALCHEMY"
    rh_wss="wss://robinhood-mainnet.g.alchemy.com/v2/$ALCHEMY"
    rh_http="https://robinhood-mainnet.g.alchemy.com/v2/$ALCHEMY"
  fi
  umask 077
  cat > .env <<EOF
TELEGRAM_BOT_TOKEN=$TG_TOKEN
TELEGRAM_ADMIN_IDS=$TG_ADMIN
TELEGRAM_ALERT_CHAT_IDS=$TG_EXTRA
SOLANA_WSS_URL=$sol_wss
SOLANA_HTTP_URL=$sol_http
ETH_WSS_URL=$eth_wss
ETH_HTTP_URL=$eth_http
ROBINHOOD_WSS_URL=$rh_wss
ROBINHOOD_HTTP_URL=$rh_http
BSC_WSS_URL=
BSC_HTTP_URL=
CORE_WSS_URL=
CORE_HTTP_URL=
BASE_WSS_URL=
BASE_HTTP_URL=
EOF
  chmod 600 .env
fi

say "Building and starting the bot (first time takes 1-3 minutes)"
docker compose up -d --build

sleep 8
if [ "$(docker inspect -f '{{.State.Running}}' deploy-alert-bot 2>/dev/null)" = "true" ]; then
  say "Done! The bot is running."
  echo "Open your bot in Telegram and send /menu   (then /status to see every chain)."
  echo
  echo "Useful later:"
  echo "  see logs:   cd $DIR && docker compose logs --tail 50"
  echo "  restart:    cd $DIR && docker compose restart"
  echo "  update:     run the same install command again"
else
  warn "The bot did not stay running. Last log lines:"
  docker compose logs --tail 30 || true
  exit 1
fi
