# QF-gate on the CyberPanel VPS (ct.quantfieldsystems.com)

The shared Hostinger VPS (187.53.140.4, SSH alias `vps-jump`) runs CyberPanel + OpenLiteSpeed and about 15 other
sites. QF-gate is added the same way as the tenders app (t.quantfieldsystems.com), so nothing shared is changed.
The generic Caddy/`/srv` kit in `deploy/` is for an empty server; this folder is for this one.

| Piece | Where |
|---|---|
| Site | CyberPanel website `ct.quantfieldsystems.com` (owner admin, package Default); Let's Encrypt via CyberPanel (auto-renew) |
| Proxy | `/usr/local/lsws/conf/vhosts/ct.quantfieldsystems.com/vhost.conf`: http→https redirect, `context /` → `extprocessor qfgateweb` (127.0.0.1:8030). Static files are served by the app (whitenoise). Backup of the original: `/root/ct.quantfieldsystems.com.vhost.conf.bak-*` |
| App | Linux user `qfgate` (no login shell); code `/home/qfgate/app`, venv `/home/qfgate/venv` (Python 3.12), settings `/home/qfgate/app/.env` (600) |
| Database | Docker container `qfgate-db` (postgres:16-alpine), `127.0.0.1:5433`, volume `qfgate-db-data`, 512 MB cap; password in `/home/qfgate/secrets/db_password` |
| Services | `qfgate-web` (gunicorn :8030, 768 MB cap), `qfgate-worker` (1.2 GB), `qfgate-stream`, `qfgate-account` (384 MB each); `qfgate-telegram` installed, off until TELEGRAM_* are set |
| Backups | `/home/qfgate/backup.sh` nightly 03:15 UTC via `/etc/cron.d/qfgate-backup`; 14 days in `/home/qfgate/backups` |
| AI | `INTEL_LLM_BASE_URL=http://10.8.0.5:8000/v1`: this VPS is the WireGuard hub, so it reaches the AI VPS directly (no tunnel) |

Every service has a memory cap and a lower CPU weight, so QF-gate can never squeeze the other sites.
Ports used: 8030 (gunicorn) and 5433 (Postgres), both on localhost only. No firewall change.

## Everyday commands (on the VPS, as root)

```bash
systemctl status 'qfgate-*'                          # all services
journalctl -u qfgate-worker -f                       # live logs (also qfgate-web / -stream / -account)
cd /home/qfgate/app && sudo -u qfgate /home/qfgate/venv/bin/python manage.py createsuperuser
/root/qf-sitecheck.sh                                # HTTP status of every site on the server
```

## Updating the code (from the dev PC, project folder)

```bash
git ls-files -co --exclude-standard | tar -cf - -T - | ssh vps-jump 'tar -x -C /home/qfgate/app && chown -R qfgate:qfgate /home/qfgate/app'
ssh vps-jump 'cd /home/qfgate/app && sudo -u qfgate /home/qfgate/venv/bin/pip install -q -r requirements.txt \
  && sudo -u qfgate /home/qfgate/venv/bin/python manage.py migrate --noinput \
  && sudo -u qfgate /home/qfgate/venv/bin/python manage.py collectstatic --noinput \
  && systemctl restart qfgate-web qfgate-worker qfgate-stream qfgate-account'
```

Tests on the server (capped so they can't affect other sites; dev-like settings because production redirects to HTTPS):

```bash
cd /home/qfgate/app && systemd-run --quiet --wait --pipe --collect -p MemoryMax=1536M -p RuntimeMaxSec=1200 -p Nice=10 \
  -p User=qfgate -p WorkingDirectory=/home/qfgate/app -E DJANGO_DEBUG=true -E DJANGO_SECURE_SSL_REDIRECT=false \
  -E INTEL_LLM_PROVIDER= /home/qfgate/venv/bin/python manage.py test --noinput
```

## Restore a backup

```bash
docker exec qfgate-db createdb -U qfgate qfgate_restore_test
gunzip -c /home/qfgate/backups/<file>.sql.gz | docker exec -i qfgate-db psql -U qfgate -q qfgate_restore_test
```

## Removing QF-gate completely

```bash
systemctl disable --now qfgate-web qfgate-worker qfgate-stream qfgate-account qfgate-telegram
rm /etc/systemd/system/qfgate-*.service /etc/cron.d/qfgate-backup && systemctl daemon-reload
docker rm -f qfgate-db && docker volume rm qfgate-db-data
cyberpanel deleteWebsite --domainName ct.quantfieldsystems.com
deluser --remove-home qfgate
```

## Going live (later, deliberately)

Gate.io API keys: spot trade only, no withdrawals, **IP whitelist 187.53.140.4**. Then `LIVE_TRADING=true` in
`.env`, restart the services, and switch live on per user on the Control page.
