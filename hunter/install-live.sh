#!/bin/sh
set -eu
cd "$(dirname "$0")"
if systemctl is-active --quiet hunter-v3-live.service; then
    echo "Check OKX positions before stopping hunter-v3-live to upgrade" >&2
    exit 1
fi
dest=/opt/HunterV3Live
umask 022
install -d -m 755 "$dest"
python3 -m venv "$dest/venv"
"$dest/venv/bin/python" -m pip install "websockets==16.0"
client=./okx.py
if [ ! -s "$client" ]; then client=../okx.py; fi
for file in v3.py research.py feed.py engine.py markets.py live_v3.py broker.py dashboard.html LIVE.md "$client"; do
    target="$dest/$(basename "$file")"
    if [ "$file" -ef "$target" ]; then
        chmod 644 "$target"
    else
        install -m 644 "$file" "$target"
    fi
done
if [ ! -s /etc/hunter-v3-live.conf ]; then
    install -m 600 live.example /etc/hunter-v3-live.conf
fi
chmod 600 /etc/hunter-v3-live.conf
install -m 644 hunter-v3-live.service /etc/systemd/system/
systemctl daemon-reload
echo "Installed only. Configure /etc/hunter-v3-live.conf before starting."

