#!/bin/sh
set -eu
cd "$(dirname "$0")"
dest=/opt/HunterV3
install -d -m 755 "$dest"
umask 022
python3 -m venv "$dest/venv"
"$dest/venv/bin/python" -m pip install "websockets==16.0"
for file in v3.py research.py feed.py markets.py engine.py dashboard.html V3.md; do
    if [ "$file" -ef "$dest/$file" ]; then
        chmod 644 "$file"
    else
        install -m 644 "$file" "$dest/"
    fi
done
if [ ! -e /etc/hunter-v3.conf ]; then
    install -m 600 /dev/null /etc/hunter-v3.conf
    printf 'TG_TOKEN=\nTG_CHAT_ID=\n' > /etc/hunter-v3.conf
fi
install -m 644 hunter-v3.service /etc/systemd/system/
systemctl daemon-reload
echo 'Research only. Start with systemctl enable --now hunter-v3'

