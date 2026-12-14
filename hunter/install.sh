#!/bin/sh
set -eu
cd "$(dirname "$0")"
dest=/opt/MarketHunter
install -d -m 755 "$dest"
if ! [ . -ef "$dest" ]; then
    install -m 644 hunter.py markets.py engine.py README.md "$dest/"
fi
if [ ! -e /etc/market-hunter.conf ]; then
    install -m 600 config.example /etc/market-hunter.conf
fi
install -m 644 market-hunter.service /etc/systemd/system/
systemctl daemon-reload
echo "Review /etc/market-hunter.conf then enable or restart market-hunter"

