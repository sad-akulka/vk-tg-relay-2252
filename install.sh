#!/usr/bin/env bash
set -euo pipefail
# Usage: bash install.sh [repository-url]
REPO="${1:-}"
DEST="${VK_BOT_DIR:-$HOME/vk-tg-relay}"
if [[ $EUID -ne 0 ]]; then
  echo 'Запустите установщик через sudo bash (нужен systemd).'; exit 1
fi
command -v apt-get >/dev/null || { echo 'Поддерживаются Debian/Ubuntu с systemd'; exit 1; }
[[ -d /run/systemd/system ]] || { echo 'Для автозапуска нужен systemd'; exit 1; }
apt-get update
apt-get install -y python3 git ca-certificates
if [[ -z "$REPO" ]]; then
  HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
  if [[ -f "$HERE/bot.py" ]]; then
    DEST="$HERE"
  else
    read -r -p 'HTTPS URL вашего GitHub-репозитория: ' REPO </dev/tty
  fi
fi
if [[ -n "$REPO" ]]; then
  if [[ -e "$DEST" ]]; then
    echo "Каталог $DEST уже существует. Обновление: git -C '$DEST' pull --ff-only"; exit 1
  fi
  git clone -- "$REPO" "$DEST"
fi
cd "$DEST"
[[ -f config.json ]] || python3 bot.py --setup </dev/tty
chmod 600 config.json
python3 bot.py --check
UNIT="/etc/systemd/system/vk-tg-relay.service"
if [[ "$DEST" == *'"'* || "$DEST" == *'%'* || "$DEST" == *$'\n'* || "$DEST" == *'\\'* ]]; then
  echo 'Путь установки содержит неподдерживаемые символы'; exit 1
fi
cat > "$UNIT" <<EOF
[Unit]
Description=VK to Telegram relay
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory="$DEST"
ExecStart=/usr/bin/python3 "$DEST/bot.py"
Restart=on-failure
RestartSec=10
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now vk-tg-relay
echo 'Готово. Логи: journalctl -u vk-tg-relay -f'
