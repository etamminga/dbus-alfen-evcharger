#!/bin/sh
svc -d /service/dbus-alfen-evcharger 2>/dev/null
rm -f /service/dbus-alfen-evcharger
sed -i '/dbus-alfen-evcharger/d' /data/rc.local
pkill -f dbus-alfen-evcharger.py
echo "Uninstalled. Remove /data/dbus-alfen-evcharger to delete the files."
