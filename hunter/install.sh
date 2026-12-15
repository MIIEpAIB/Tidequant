#!/bin/sh
set -eu
cd "$(dirname "$0")"
dest=/opt/MarketHunter
client=./okx.py
if [ ! -s "$client" ]; then client=../okx.py; fi
test -s "$client"
install -d -m 755 "$dest"
if ! [ "$client" -ef "$dest/okx.py" ]; then
    install -m 644 "$client" "$dest/okx.py"
fi
if ! [ . -ef "$dest" ]; then
    install -m 644 hunter.py broker.py markets.py engine.py README.md "$dest/"
fi
# In-place ZIP extraction may leave root-only files. Python needs read access.
for module in hunter.py broker.py markets.py engine.py okx.py; do
    test -f "$dest/$module" && test ! -L "$dest/$module" || exit 1
    chmod 644 "$dest/$module"
done
if [ ! -s config.example ]; then
    echo "Missing or empty config.example" >&2
    exit 1
fi
if [ ! -s /etc/market-hunter.conf ]; then
    install -m 600 config.example /etc/market-hunter.conf
    echo "Initialized /etc/market-hunter.conf"
else
    echo "Kept existing /etc/market-hunter.conf"
fi
install -m 644 market-hunter.service /etc/systemd/system/
systemctl daemon-reload
echo "Review /etc/market-hunter.conf then enable or restart market-hunter"

