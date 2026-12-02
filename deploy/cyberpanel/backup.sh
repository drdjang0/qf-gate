#!/bin/sh
# Nightly QF-gate database dump from the qfgate-db container; keeps 14 days.
# Installed as /home/qfgate/backup.sh, run by /etc/cron.d/qfgate-backup (as root: it needs docker).
set -eu
DIR=/home/qfgate/backups
STAMP=$(date -u +%Y%m%d-%H%M)
mkdir -p "$DIR"
docker exec qfgate-db pg_dump -U qfgate -d qfgate --no-owner | gzip -9 > "$DIR/qfgate-$STAMP.sql.gz.part"
mv "$DIR/qfgate-$STAMP.sql.gz.part" "$DIR/qfgate-$STAMP.sql.gz"
chown qfgate:qfgate "$DIR/qfgate-$STAMP.sql.gz"
chmod 640 "$DIR/qfgate-$STAMP.sql.gz"
find "$DIR" -name 'qfgate-*.sql.gz' -mtime +14 -delete
