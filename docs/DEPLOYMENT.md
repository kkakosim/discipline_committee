# Deploying on an Ubuntu server

> Keep this guide in step with the app. If you change ports, paths, settings or the service setup,
> update it in the same change.

This puts the app on an Ubuntu server (tested for Ubuntu 26.04 with Python 3.14; 22.04/24.04 work too)
behind the nginx that already runs there, next to the other sites so that colleagues can use it in a browser.
Viewing saved disciplines, rankings and expert texts is public. Anything that changes data or spends
Anthropic/OpenAlex credit (adding or editing researchers and disciplines, searches, rankings, imports,
expert texts) needs the password in `ADMIN_PASSWORD`. **Never run it on a server without
`ADMIN_PASSWORD` set**, or every visitor can spend your credit.

Shape:

```
browser ──HTTPS──> nginx (ports 80/443, certbot certificate) ──> uvicorn 127.0.0.1:8010 (systemd, ADMIN_PASSWORD for changes)
                                                                     └─ /opt/discipline_committee/data/cache.sqlite3
```

You need:

- a server with Ubuntu, a sudo user, nginx and certbot (already there on transp06), port 8010 free;
- the subdomain `matcher.synathena.io`, whose DNS A record points at the server's IP, like the
  existing synathena.io sites.
  certbot needs it to obtain the HTTPS certificate. Without a domain, see "No domain" at the end.

Nothing below changes the existing nginx sites: the app gets its own file in `sites-available`.


## 1. System packages and a service user

```bash
sudo apt update
sudo apt install -y python3 python3-venv git sqlite3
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

The copy brings everything stored in the database: values changed on the **Settings** page, and each
discipline's own choices (subareas by hand, balance, identity rule, legal paper basis, grey-zone
rulings, overrides). Only `.env` has to be set again on the server.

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

The app listens only on 127.0.0.1, so it is not reachable from outside until nginx is set up.

## 5. nginx and HTTPS

Create `/etc/nginx/sites-available/matcher.synathena.io` (with your host name):

```nginx
server {
    listen 80;
    server_name matcher.synathena.io;

    client_max_body_size 20m;          # Excel uploads

    location / {
        proxy_pass http://127.0.0.1:8010;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;       # long requests (estimates, exports)
    }
}
```

Enable it, check the whole nginx configuration and reload (the other sites keep running):

```bash
sudo ln -s /etc/nginx/sites-available/matcher.synathena.io /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

Then get the certificate. certbot adds the `listen 443 ssl` lines and the HTTP→HTTPS redirect to
this file only, as it did for the existing sites, and renews it automatically:

```bash
sudo certbot --nginx -d matcher.synathena.io
```

HTTPS matters here: the sign-in cookie is marked Secure behind HTTPS, and the password must not
travel in clear text. Open `https://matcher.synathena.io`: anyone can view; choose **Sign in to
edit** to make changes.

If you'd rather keep even viewing private, add nginx basic auth in the `location /` block (the
app's own password still guards changes):

```bash
sudo apt install -y apache2-utils
sudo htpasswd -c /etc/nginx/matcher.htpasswd committee     # asks for a password
```

```nginx
        auth_basic "Discipline matcher";
        auth_basic_user_file /etc/nginx/matcher.htpasswd;
```

then `sudo nginx -t && sudo systemctl reload nginx`.

**By IP address?** No: `http://<server-ip>` reaches whichever existing site nginx uses as its
default, and the app itself listens only on 127.0.0.1:8010, which must stay closed. Use the name.

**Testing before DNS works** (certbot needs the DNS record, so do this before the certbot step):
- SSH tunnel from your PC: `ssh -L 8010:127.0.0.1:8010 kkakosim@<server-ip>`, then open
  http://127.0.0.1:8010 on your PC. This skips nginx and tests the app and the service.
- Or test nginx with a hosts-file entry on your PC: add `<server-ip> matcher.synathena.io` to
  `C:\Windows\System32\drivers\etc\hosts` (edit as administrator) and open
  http://matcher.synathena.io. Remove the line once the real DNS record exists.

Firewall: ports 80 and 443 are already open for the existing sites, so nothing changes. Check with
`sudo ufw status` (if ufw is active) that port 8010 is not allowed.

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

## 7. Updating the deployment

**The quick way: `scripts/deploy-update.sh`.** It does everything below in one go and rolls back by
itself if the new version does not start. Keep a copy in the matcher user's folder (here
`/home/matcher`; it uses absolute paths, so it runs from anywhere) and run it as your sudo user:

```bash
sudo install -o matcher -g matcher -m 755 /opt/discipline_committee/app-src/scripts/deploy-update.sh /home/matcher/
/home/matcher/deploy-update.sh                          # update
/home/matcher/deploy-update.sh --rollback               # back to the code from before the last update
/home/matcher/deploy-update.sh --rollback --restore-db  # ... and the database copy taken before it
```

It refuses to update while a ranking, screening, import or expert text is running (`--force`
interrupts them), refuses if files in the checkout were edited on the server, backs up the database
to `backups/pre-update-<date>.sqlite3`, remembers the previous commit in `backups/last-update.state`,
pulls with fast-forward only, installs the packages, restarts the service and waits for
`/api/status`. Running it again when nothing is new does nothing. Re-copy it after an update if
the script itself changed.

The same steps by hand:

Run these as your sudo user (`kkakosim`). Every command uses absolute paths and runs as `matcher`
where it touches the app, so you never need to `cd` into `/opt/discipline_committee`.

```bash
APP=/opt/discipline_committee/app-src
DATA=/opt/discipline_committee/data/cache.sqlite3
BK=/opt/discipline_committee/backups
```

**1. Back up the database first** (always before a risky update, cheap enough to do every time):

```bash
sudo -u matcher sqlite3 $DATA ".backup '$BK/pre-update-$(date +%F-%H%M).sqlite3'"
```

**2. Note the commit you are on**, so you can go back to it:

```bash
sudo -u matcher git -C $APP rev-parse --short HEAD     # write this down, e.g. 878850a
```

**3. Get the new code and its packages:**

```bash
sudo -u matcher git -C $APP pull --ff-only
sudo -u matcher /opt/discipline_committee/venv/bin/pip install -r $APP/requirements.txt
```

(Until pull request 1 is merged the server tracks `claude/project-thread-uypgk5`; afterwards switch
once with `sudo -u matcher git -C $APP checkout main` and then pull as above.)

**4. Restart and check** (a restart interrupts a ranking or screening in progress, so pick a quiet moment):

```bash
sudo systemctl restart discipline-matcher
systemctl status discipline-matcher --no-pager
curl -s http://127.0.0.1:8010/api/status | head -c 200; echo
curl -s -o /dev/null -w '%{http_code}\n' https://matcher.synathena.io/     # expect 200
sudo journalctl -u discipline-matcher -n 50 --no-pager                      # if anything looks wrong
```

Database changes are applied automatically at start-up. A restart interrupts any run in progress;
start it again from the page. A 502 from the site means the service is not running: check
`systemctl status` and the journal.

**Rollback** (if the new version fails to start or misbehaves):

```bash
sudo systemctl stop discipline-matcher
sudo -u matcher git -C $APP checkout <previous-commit>          # the hash from step 2
sudo -u matcher /opt/discipline_committee/venv/bin/pip install -r $APP/requirements.txt
# Only if the new version changed or damaged data: restore the backup from step 1
sudo -u matcher cp $BK/pre-update-<date-time>.sqlite3 $DATA
sudo -u matcher rm -f $DATA-wal $DATA-shm
sudo systemctl start discipline-matcher
```

After a rollback the checkout is on a detached commit; return to the branch with
`sudo -u matcher git -C $APP checkout claude/project-thread-uypgk5` (or `main`) once the fix is pushed.

Never edit files inside `$APP` on the server (except `.env`): local changes block `git pull`.
`.env` is not in git, so updates never touch your keys or password.

## 8. Letting Claude do the setup

Two ways. **Recommended: Claude Code on the server with Remote Control.**

**A. Claude Code on the server (recommended).** Claude works directly in a shell on the server,
your PC does not need to stay on, and nothing new is opened: Remote Control connects outwards over
HTTPS, so no SSH keys for Claude and no extra ports.

1. SSH into the server as your own sudo user (`kkakosim`), as usual. Use your user, not `matcher`:
   `matcher` is a service account without a login shell or sudo, and the setup needs sudo.
2. Install Claude Code (current instructions: https://code.claude.com/docs/en/setup), e.g.
   `curl -fsSL https://claude.ai/install.sh | bash`, then open a new shell (or `source ~/.bashrc`).
3. Start a terminal session that survives disconnecting, and sign in once:

   ```bash
   sudo apt install -y tmux
   tmux new -s claude
   mkdir -p ~/setup && cd ~/setup
   claude                 # first run: shows a link to sign in with your Claude account; then type /exit
   claude remote-control
   ```

   Detach with Ctrl-B then D (it keeps running). The server now appears as one of your devices in
   the Claude app; approve it there when asked, then ask Claude in the project to deploy.
4. Claude asks before every step that needs `sudo` (steps 1, 4, 5 and the cron file; step 5
   touches only the new nginx file) and you type the sudo password in the tmux session
   (`tmux attach -t claude`), or allow passwordless sudo for `kkakosim` only during the setup.
5. When the setup is done, stop it: `tmux attach -t claude`, Ctrl-C, then `exit`. Claude then has
   no access to the server until you start `claude remote-control` again.


You still put the secrets into `.env` yourself (step 3) or paste them into the server directly;
do not send API keys in chat.

**B. Through your Windows PC.** If you'd rather not install anything extra on the server: set up
SSH key login from your PC to the server (`ssh-keygen`, then add the public key to
`~/.ssh/authorized_keys` on the server), and check `ssh user@server` works without a password
prompt. Claude then runs each command over SSH from the Remote Control session already on your PC.
This works but is slower, needs your PC on, and every `sudo` needs a password Claude cannot type,
so you would need passwordless sudo for that user during the setup.

## No domain

Without a domain certbot cannot get a public certificate. Options: add a subdomain under a domain
you already use (as for the synathena.io sites); or keep the app private and reach it through an SSH
tunnel from each PC (`ssh -L 8010:127.0.0.1:8010 user@server`, then open http://127.0.0.1:8010), with
no nginx site at all. The tunnel is the most secure option for a small committee.
