#!/bin/sh
# Install: copy this folder to /data/dbus-alfen-evcharger, then run this script.
DIR=/data/dbus-alfen-evcharger
chmod +x $DIR/*.py $DIR/*.sh $DIR/service/run $DIR/service/log/run
ln -sfn $DIR/service /service/dbus-alfen-evcharger
# /service is rebuilt at boot, recreate the link from rc.local
[ -f /data/rc.local ] || { echo '#!/bin/bash' > /data/rc.local; chmod 755 /data/rc.local; }
grep -q dbus-alfen-evcharger /data/rc.local || echo "ln -sfn $DIR/service /service/dbus-alfen-evcharger" >> /data/rc.local
echo "Installed. Log: tail -f /var/log/dbus-alfen-evcharger/current | tai64nlocal"
