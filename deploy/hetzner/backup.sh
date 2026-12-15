#!/usr/bin/env bash
# Nightly database backup, keeps 7 days. Cron (as the vixen user):
#   15 4 * * * /opt/vixen/deploy/hetzner/backup.sh >> /var/log/vixen-backup.log 2>&1
set -euo pipefail
dest=/var/backups/vixen
mkdir -p "$dest"
stamp=$(date -u +%Y%m%d-%H%M%S)
docker compose -f /opt/vixen/deploy/hetzner/docker-compose.yml exec -T postgres \
  sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' > "$dest/vixen-$stamp.dump"
find "$dest" -name 'vixen-*.dump' -mtime +7 -delete
echo "backup ok: $dest/vixen-$stamp.dump"
