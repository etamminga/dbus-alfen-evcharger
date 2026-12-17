#!/bin/sh
# Publish the driver to a GX device over SSH (run from your computer, not on the GX).
#
#   ./deploy.sh [--config] [--no-restart] <gx-host>     (or set GX_HOST)
#
# Copies only the files the driver needs to /data/dbus-alfen-evcharger, runs install.sh
# (idempotent) and restarts the service. config.ini is only copied when the GX has none yet,
# or when --config is given, so settings changed on the GX are not overwritten by accident.
set -eu

DEST=/data/dbus-alfen-evcharger
FILES="dbus-alfen-evcharger.py alfen_modbus.py control.py fuse.py s2_rm.py alfen_dump.py
install.sh restart.sh uninstall.sh service/run service/log/run"

COPY_CONFIG=0
RESTART=1
HOST=${GX_HOST:-}
for arg in "$@"; do
    case "$arg" in
        --config) COPY_CONFIG=1 ;;
        --no-restart) RESTART=0 ;;
        -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        -*) echo "Unknown option: $arg" >&2; exit 2 ;;
        *) HOST=$arg ;;
    esac
done
[ -n "$HOST" ] || { echo "Usage: $0 [--config] [--no-restart] <gx-host>" >&2; exit 2; }
case "$HOST" in *@*) ;; *) HOST="root@$HOST" ;; esac

cd "$(dirname "$0")"
for f in $FILES config.ini; do
    [ -f "$f" ] || { echo "Missing $f" >&2; exit 1; }
done

if [ "$COPY_CONFIG" = 0 ]; then
    # test exits 1 when the file is missing; ssh itself exits 255 when it cannot connect.
    # Only a definite "missing" may copy config.ini, never a failed check.
    rc=0
    ssh "$HOST" "test -f $DEST/config.ini" || rc=$?
    case "$rc" in
        0) ;;
        1) echo "No config.ini on the GX yet, copying it."; COPY_CONFIG=1 ;;
        *) echo "Could not check for config.ini on $HOST (ssh exit $rc), aborting." >&2; exit 1 ;;
    esac
fi
[ "$COPY_CONFIG" = 1 ] && FILES="$FILES config.ini"

echo "Copying to $HOST:$DEST ..."
# COPYFILE_DISABLE stops macOS tar from adding ._* resource-fork files.
# shellcheck disable=SC2086
COPYFILE_DISABLE=1 tar -czf - $FILES | ssh "$HOST" "mkdir -p $DEST && tar -xzf - -C $DEST"
[ "$COPY_CONFIG" = 1 ] || echo "Kept the existing config.ini on the GX (use --config to overwrite)."

# install.sh is safe to run again; it also makes the scripts executable.
ssh "$HOST" "sh $DEST/install.sh"
if [ "$RESTART" = 1 ]; then
    ssh "$HOST" "svc -t /service/dbus-alfen-evcharger 2>/dev/null || true"
    echo "Restarted. Log: ssh $HOST 'tail -f /var/log/dbus-alfen-evcharger/current | tai64nlocal'"
fi
