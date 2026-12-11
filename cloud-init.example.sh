#!/bin/bash
# Paste into Vultr "Cloud-Init User-Data" when deploying a new Ubuntu server.
# Replace the four values between the quotes, then deploy. The bot messages you in Telegram when it's up.
export BOT_TOKEN="PASTE_BOT_TOKEN"
export ADMIN_ID="PASTE_TELEGRAM_ID"
export HELIUS_KEY="PASTE_HELIUS_KEY_OR_URL"
export ALCHEMY_KEY="PASTE_ALCHEMY_KEY"
curl -fsSL https://raw.githubusercontent.com/danielokolo1/Deployment-alerts-bot/main/install.sh | bash
