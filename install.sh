#!/bin/sh
set -eu
cd "$(dirname "$0")"
if systemctl is-active --quiet vturtle.service || systemctl is-enabled --quiet vturtle.service; then
    echo 'Stop and disable vturtle.service before upgrading.' >&2
    exit 1
fi
app_dir=/opt/Tidequant
install -d -m 755 "$app_dir"
for module in bot.py strategy.py okx.py backtest.py recover_pending.py; do
    if [ "$module" -ef "$app_dir/$module" ]; then
        chmod 644 "$module"
    else
        install -m 644 "$module" "$app_dir/"
    fi
done
install -m 755 tidequant-manual /usr/local/bin/tidequant-manual
if [ ! -e /etc/tidequant.conf ]; then
    if [ -f /etc/vturtle.conf ]; then
        install -m 600 /etc/vturtle.conf /etc/tidequant.conf
    else
        install -m 600 config.example /etc/tidequant.conf
    fi
fi
install -m 644 tidequant.service /etc/systemd/system/
if grep -q '^STATE_DIR=/var/lib/vturtle$' /etc/tidequant.conf; then
    sed -i 's/^StateDirectory=tidequant$/StateDirectory=vturtle/' /etc/systemd/system/tidequant.service
fi
systemctl daemon-reload
echo "Installed in $app_dir. Check /etc/tidequant.conf and run sudo tidequant-manual check."
