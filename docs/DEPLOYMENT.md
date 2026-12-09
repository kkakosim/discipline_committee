# Deploying on an Ubuntu server

> Keep this guide in step with the app. If you change ports, paths, settings or the service setup,
> update it in the same change.

This puts the app on a Ubuntu 22.04 or 24.04 server so that colleagues can use it in a browser.
Viewing saved disciplines, rankings and expert texts is public. Anything that changes data or spends
Anthropic/OpenAlex credit (adding or editing researchers and disciplines, searches, rankings, imports,
expert texts) needs the password in `ADMIN_PASSWORD`. **Never run it on a server without
`ADMIN_PASSWORD` set**, or every visitor can spend your credit.

Shape:

```
browser ──HTTPS──> Caddy (ports 80/443, certificate) ──> uvicorn 127.0.0.1:8010 (systemd, ADMIN_PASSWORD for changes)
                                                                     └─ /opt/discipline_committee/data/cache.sqlite3
```

You need:

- a server with Ubuntu, a sudo user, and ports 80 and 443 open;
- a domain or subdomain (e.g. `matcher.example.org`) whose DNS A record points at the server's IP.
  Caddy needs it to obtain a free HTTPS certificate. Without a domain, see "No domain" at the end.

## 1. System packages and a service user

```bash
sudo apt update
sudo apt install -y python3 python3-venv git sqlite3 debian-keyring debian-archive-keyring apt-transport-https curl
sudo adduser --system --group --home /opt/discipline_committee matcher
```

## 2. Code and Python environment

```bash
APP=/opt/discipline_committee/app-src
sudo -u matcher git clone https://github.com/kkakosim/discipline_committee.git $APP
# Until pull request 1 is merged the current code is on this branch; afterwards use main.
sudo -u matcher git -C $APP checkout claude/project-thread-uypgk5
sudo -u matcher python3 -m venv /opt/discipline_committee/venv
sudo -u matcher /opt/discipline_committee/venv/bin/pip install -r $APP/requirements.txt
sudo -u matcher mkdir -p /opt/discipline_committee/data /opt/discipline_committee/backups
```

The folders belong to the `matcher` user, so your own account cannot `cd` into them: every
command here uses absolute paths (or `git -C`) and runs as `matcher`. To work inside the folder,
open a shell as that user: `sudo -u matcher -H bash`, then `cd /opt/discipline_committee/app-src`.

## 3. Secrets (`.env`)

Secrets live only on the server, never in git (the repository is public).

```bash
APP=/opt/discipline_committee/app-src
sudo -u matcher cp $APP/.env.example $APP/.env
sudo -u matcher nano $APP/.env
sudo chmod 600 $APP/.env
```

Set at least:

```
ANTHROPIC_API_KEY=...
ANTHROPIC_WORKSPACE_ID=...          # if your key is scoped to a workspace
OPENALEX_API_KEY=...                # optional
DB_PATH=/opt/discipline_committee/data/cache.sqlite3
ADMIN_PASSWORD=...                  # required on a server: protects every change and paid call
```

Use a long password (e.g. `openssl rand -base64 18`). Changing it signs everyone out. Editors use the
**Sign in to edit** button; sign-in lasts 30 days in that browser.

Tip: give the server its own Anthropic key, in its own Console workspace with a monthly spend
limit, so the server's spending is capped and can be revoked without touching your PC's key.

To move your local data (saved disciplines, pool, results), copy `data\cache.sqlite3` from your PC
to `/opt/discipline_committee/data/` while the app is stopped on both sides, then
`sudo chown matcher:matcher /opt/discipline_committee/data/cache.sqlite3`.

## 4. systemd service

Create `/etc/systemd/system/discipline-matcher.service`:

```ini
[Unit]
Description=Discipline committee researcher matcher
After=network-online.target
Wants=network-online.target

[Service]
User=matcher
Group=matcher
WorkingDirectory=/opt/discipline_committee/app-src
EnvironmentFile=/opt/discipline_committee/app-src/.env
ExecStart=/opt/discipline_committee/venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8010 --workers 1 --proxy-headers
Restart=on-failure
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
```

Keep `--workers 1`: runs and expert generation are background threads in the one process, and
the app marks unfinished jobs as interrupted at start-up.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now discipline-matcher
systemctl status discipline-matcher
curl -s http://127.0.0.1:8010/api/status      # should print JSON
journalctl -u discipline-matcher -f           # logs
```

The app listens only on 127.0.0.1, so it is not reachable from outside until Caddy is set up.

## 5. Caddy: HTTPS

Install Caddy from its official repository (https://caddyserver.com/docs/install#debian-ubuntu-raspbian):

```bash
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install -y caddy
```

Replace `/etc/caddy/Caddyfile` with:

```
matcher.example.org {
    request_body {
        max_size 20MB
    }
    reverse_proxy 127.0.0.1:8010
}
```

```bash
sudo systemctl reload caddy
```

HTTPS matters here: the sign-in cookie is marked Secure behind HTTPS, and the password must not
travel in clear text. If you'd rather keep even viewing private, add a `basic_auth` block (hash from
`caddy hash-password`) inside the site block; the app's own password still guards changes.

Caddy obtains and renews the HTTPS certificate itself. Open `https://matcher.example.org`: anyone can view;
choose **Sign in to edit** to make changes.

Firewall, if you use ufw:

```bash
sudo ufw allow OpenSSH
sudo ufw allow 80,443/tcp
sudo ufw enable
```

Do not open port 8010.

## 6. Backups

The database is SQLite in WAL mode, so copy it with SQLite's backup command, not `cp`. Create
`/etc/cron.d/discipline-matcher-backup`:

```
15 3 * * * matcher sqlite3 /opt/discipline_committee/data/cache.sqlite3 ".backup '/opt/discipline_committee/backups/cache-$(date +\%F).sqlite3'" && find /opt/discipline_committee/backups -name 'cache-*.sqlite3' -mtime +14 -delete
```

This keeps 14 nightly copies on the same server. Copy them off the server from time to time (for
example with `scp` from your PC), because a backup on the same disk does not survive losing the
server. To restore: stop the service, copy a backup over `cache.sqlite3`, remove any
`cache.sqlite3-wal` and `-shm` files, fix ownership, start the service.

## 7. Updating

```bash
APP=/opt/discipline_committee/app-src
sudo -u matcher git -C $APP pull
sudo -u matcher /opt/discipline_committee/venv/bin/pip install -r $APP/requirements.txt
sudo systemctl restart discipline-matcher
```

Database changes are applied automatically at start-up. A restart interrupts any run in progress;
start it again from the page.

## 8. Letting Claude do the setup

Two ways. **Recommended: Claude Code on the server with Remote Control.**

**A. Claude Code on the server (recommended).** Claude works directly in a shell on the server,
and your PC does not need to stay on.

1. SSH into the server as your sudo user.

2. Install Claude Code (current instructions: https://code.claude.com/docs/en/setup), e.g.
   `curl -fsSL https://claude.ai/install.sh | bash`.

3. Run `claude` once and sign in with your Claude account (it shows a link to open in your browser).

4. Start a session that stays up after you disconnect:

   ```bash
   sudo apt install -y tmux
   tmux new -s claude
   mkdir -p ~/setup && cd ~/setup
   claude remote-control
   ```

   Detach with Ctrl-B then D. The server now appears as one of your devices in the Claude app, and
   you can ask Claude in the project to deploy there.

5. Claude needs `sudo` for steps 1, 4, 5 and the cron file. Either type the sudo password when
   asked, or allow it for the duration of the setup only.

6. When the setup is done, stop the session (`tmux attach -t claude`, then Ctrl-C) so Claude has no
   standing access to the server.

You still put the secrets into `.env` yourself (step 3) or paste them into the server directly;
do not send API keys in chat.

**B. Through your Windows PC.** If you'd rather not install anything extra on the server: set up
SSH key login from your PC to the server (`ssh-keygen`, then add the public key to
`~/.ssh/authorized_keys` on the server), and check `ssh user@server` works without a password
prompt. Claude then runs each command over SSH from the Remote Control session already on your PC.
This works but is slower, needs your PC on, and every `sudo` needs a password Claude cannot type,
so you would need passwordless sudo for that user during the setup.

## No domain

Without a domain Caddy cannot get a public certificate. Options: get a free subdomain (e.g. from a
dynamic-DNS provider) and use it above; or keep the app private and reach it through an SSH tunnel
from each PC (`ssh -L 8010:127.0.0.1:8010 user@server`, then open http://127.0.0.1:8010), with no
Caddy at all. The tunnel is the most secure option for a small committee.
