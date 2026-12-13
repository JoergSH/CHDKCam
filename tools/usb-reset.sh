#!/bin/sh
# Setzt die xHCI-USB-Controller zurueck - wirkt wie Ab- und Anstecken aller USB-Geraete.
# CHDKCam ruft das per sudo auf, wenn die Kamera vom USB verschwunden ist (z. B. wenn ein
# USB-Hub nach einer Stoerung nicht mehr antwortet). Keine Parameter.
set -e
[ "$(id -u)" = 0 ] || { echo "nur als root" >&2; exit 1; }
DRV=/sys/bus/pci/drivers/xhci_hcd
DEVS=$(cd "$DRV" 2>/dev/null && ls -d 0000:* 2>/dev/null || true)
[ -n "$DEVS" ] || { echo "kein xHCI-Controller gefunden" >&2; exit 1; }
for d in $DEVS; do echo "$d" > "$DRV/unbind"; done
sleep 3
for d in $DEVS; do echo "$d" > "$DRV/bind"; done
echo "USB-Controller zurueckgesetzt: $DEVS"
