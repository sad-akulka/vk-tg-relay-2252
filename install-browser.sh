#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Запустите через sudo bash install-browser.sh'; exit 1; }
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_IP="${VK_SOURCE_IP:-$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("vk_source_ip", ""))' "$HERE/config.json")}"
python3 -c 'import ipaddress,sys; ipaddress.ip_address(sys.argv[1])' "$SOURCE_IP"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y python3-venv xvfb xauth x11vnc novnc websockify tinyproxy curl
systemctl disable --now tinyproxy
if ! command -v google-chrome >/dev/null; then
  curl -fsSL https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb -o /tmp/vk-relay-chrome.deb
  apt-get install -y /tmp/vk-relay-chrome.deb
fi
id vk-browser >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/vk-tg-browser --shell /usr/sbin/nologin vk-browser
install -d -m 700 -o vk-browser -g vk-browser /var/lib/vk-tg-browser
install -d -m 750 -o root -g vk-browser /etc/vk-tg-browser
install -d -m 755 /opt/vk-tg-browser-code
install -m 644 "$HERE/browser_worker.py" "$HERE/vkid.py" /opt/vk-tg-browser-code/
python3 -m venv /opt/vk-tg-browser-venv
/opt/vk-tg-browser-venv/bin/pip install -q 'playwright>=1.56,<2'
python3 - "$SOURCE_IP" <<'PY'
import json,sys,os
from pathlib import Path
path=Path('/etc/vk-tg-browser/config.json')
if not path.exists():
    value={'profile_path':'/var/lib/vk-tg-browser/profile',
           'snapshot_path':'/var/lib/vk-tg-browser/wall.json',
           'proxy_url':'http://127.0.0.1:8898','poll_seconds':60,
           'sources':[{'source':'club193334120','owner_id':-193334120,'last_seen_id':402}]}
    path.write_text(json.dumps(value,indent=2))
Path('/etc/vk-tg-browser/proxy.conf').write_text('''User tinyproxy
Group tinyproxy
Port 8898
Listen 127.0.0.1
Bind %s
Timeout 60
MaxClients 32
Allow 127.0.0.1
ConnectPort 443
ConnectPort 80
LogLevel Error
DisableViaHeader Yes
''' % sys.argv[1])
PY
if [[ ! -f /etc/vk-tg-browser/Xauthority ]]; then
  touch /etc/vk-tg-browser/Xauthority
  xauth -f /etc/vk-tg-browser/Xauthority add :98 . "$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
fi
if [[ ! -f /etc/vk-tg-browser/vnc.pass ]]; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(6)[:8])' > /etc/vk-tg-browser/vnc-login.txt
  x11vnc -storepasswd "$(cat /etc/vk-tg-browser/vnc-login.txt)" /etc/vk-tg-browser/vnc.pass >/dev/null 2>&1
fi
chown root:vk-browser /etc/vk-tg-browser/{config.json,Xauthority,vnc.pass,vnc-login.txt,proxy.conf}
chmod 640 /etc/vk-tg-browser/{config.json,Xauthority,vnc.pass,proxy.conf}
chmod 600 /etc/vk-tg-browser/vnc-login.txt
# tinyproxy runs as a separate user and only needs its non-secret config.
chmod 644 /etc/vk-tg-browser/proxy.conf
cat > /etc/systemd/system/vk-tg-proxy.service <<'UNIT'
[Unit]
Description=Private source IP proxy for VK browser
After=network-online.target
[Service]
ExecStart=/usr/bin/tinyproxy -d -c /etc/vk-tg-browser/proxy.conf
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/vk-tg-display.service <<'UNIT'
[Unit]
Description=Private virtual display for VK browser
[Service]
User=vk-browser
ExecStart=/usr/bin/Xvfb :98 -screen 0 1200x900x24 -nolisten tcp -auth /etc/vk-tg-browser/Xauthority
Restart=on-failure
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/vk-tg-browser.service <<'UNIT'
[Unit]
Description=VK authenticated browser wall reader
Requires=vk-tg-display.service vk-tg-proxy.service
After=vk-tg-display.service vk-tg-proxy.service
[Service]
User=vk-browser
Environment=DISPLAY=:98
Environment=XAUTHORITY=/etc/vk-tg-browser/Xauthority
Environment=HOME=/var/lib/vk-tg-browser
ExecStart=/opt/vk-tg-browser-venv/bin/python /opt/vk-tg-browser-code/browser_worker.py
Restart=on-failure
RestartSec=10
UMask=0077
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/vk-tg-vnc.service <<'UNIT'
[Unit]
Description=Private VK browser console
Requires=vk-tg-display.service
After=vk-tg-display.service
[Service]
User=vk-browser
Environment=XAUTHORITY=/etc/vk-tg-browser/Xauthority
ExecStart=/usr/bin/x11vnc -display :98 -localhost -rfbport 5908 -rfbauth /etc/vk-tg-browser/vnc.pass -forever -shared -noxdamage -quiet
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/vk-tg-console.service <<'UNIT'
[Unit]
Description=Local noVNC console for VK login
Requires=vk-tg-vnc.service
After=vk-tg-vnc.service
[Service]
User=vk-browser
ExecStart=/usr/bin/websockify --web /usr/share/novnc 127.0.0.1:6088 127.0.0.1:5908
Restart=on-failure
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now vk-tg-proxy vk-tg-display vk-tg-browser vk-tg-vnc vk-tg-console
systemctl restart vk-tg-browser
echo 'Браузер установлен. Консоль доступна только через SSH-туннель к localhost:6088.'
echo 'Пароль консоли: sudo cat /etc/vk-tg-browser/vnc-login.txt'
