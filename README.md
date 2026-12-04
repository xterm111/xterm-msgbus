# xterm-msgbus

A small notification service for a single-node k3s homelab. Scripts and pods
`POST /notify`; the service writes the message to an on-disk spool, answers
`202`, and delivers it in the background with retries. Telegram is the only
output implemented. Stdlib-only Python 3, plain manifest, no Helm.

| Path | What it is |
|---|---|
| `app/xterm_msgbus/` | the service |
| `tests/` | unit tests, mock Telegram API, `k3s` stub |
| `config.example.toml` | configuration template |
| `Containerfile`, `build.sh` | image and transfer bundle |
| `k8s/xterm-msgbus-k8s.yaml` | Namespace, Deployment, Service, Ingress |
| `scripts/deploy.sh` | deploy/upgrade, run on the k3s node |
| `scripts/notify.sh` | client, installed as `msgbus-notify` |

## Adapt it to your setup

The hostname `messagebus.example.com` and the data mount `/mnt/data` are
placeholders. Replace them **before** `./build.sh bundle`: the bundle is
checksummed, so don't edit it afterwards.

```bash
sed -i -e 's/example\.com/yourdomain.tld/g' -e 's#/mnt/data#/mnt/yourdisk#g' \
  k8s/xterm-msgbus-k8s.yaml scripts/deploy.sh
```

It runs on amd64 and arm64. The manifest assumes a single-node k3s with
ingress-nginx, a default TLS certificate covering your hostname, and local DNS
pointing it at the node.

## 1. Create the Telegram bot

1. In Telegram, message **@BotFather**, send `/newbot`, and keep the token.
2. Send any message to your new bot. For a group, add the bot to it and send a
   command such as `/start`.
3. Read the chat ID:

   ```bash
    curl https://api.telegram.org/bot<TOKEN>/getUpdates
   ```

   The leading space keeps the token out of shell history, provided
   `HISTCONTROL` contains `ignorespace` or `ignoreboth` (check with
   `echo $HISTCONTROL`). The ID is `result[].message.chat.id`; group IDs are
   negative.

## 2. Configuration

Copy `config.example.toml` to `config.toml` and fill it in. It holds secrets:
don't commit it.

```toml
[server]
listen_host = "0.0.0.0"            # optional
listen_port = 8080                 # optional; the manifest expects 8080
api_password = "CHANGE_ME"

[outputs.telegram]
type = "telegram"
enabled = true                     # optional
bot_token = "CHANGE_ME"
chat_id = "CHANGE_ME"              # string or integer
api_base = "https://api.telegram.org"   # optional
timeout_seconds = 10               # optional

[spool]
dir = "/var/spool/xterm-msgbus"    # optional; path inside the container
max_pending = 1000                 # optional
failed_retention_days = 30         # optional

[delivery]
retry_delays_seconds = [60, 120, 240, 480, 900]   # optional

[log]
level = "info"                     # optional: debug, info, warning, error
```

- `api_password`: at least 16 characters, for example `openssl rand -hex 24`.
  Keep it on its own line as `api_password = "..."`, with no trailing comment
  and no backslashes, or `deploy.sh` cannot copy it to the client.
- Replace every `CHANGE_ME`. `deploy.sh` rejects a file that still contains the
  string anywhere, comments included.
- The `[outputs.<name>]` table name (`a-z`, `0-9`, `_`, `-`; max 32) appears in
  logs and spool files. At least one output must be enabled. Unknown keys in an
  output table are errors.
- The service reads `--config`, else `$MSGBUS_CONFIG`, else
  `/etc/xterm-msgbus/config.toml`. A bad config prints one line naming the key
  (never its value) and exits 1.

## 3. Build

On the build host (needs `podman`, either architecture, no emulation):

```bash
./build.sh bundle          # amd64 + arm64 images in dist/xterm-msgbus-0.1.0/
./build.sh bundle arm64    # one architecture only, half the size
./build.sh amd64           # just a local test image (or arm64)
```

The bundle holds the image tarballs, the manifest, `deploy.sh`, `notify.sh`,
`config.example.toml`, this README, `VERSION` and `SHA256SUMS`. `build.sh
bundle` recreates that directory from scratch, so don't keep your `config.toml`
in it on the build host.

Unit tests: `PYTHONPATH=app python3 -m unittest discover -s tests -v`
(Python 3.11 or newer).

## 4. Transfer and deploy

```bash
scp -r dist/xterm-msgbus-0.1.0 <node>:~/
```

On the node (`deploy.sh` picks the right image for it):

```bash
cd ~/xterm-msgbus-0.1.0
cp config.example.toml config.toml
nano config.toml
sudo ./deploy.sh --send-test
```

| Option | Effect |
|---|---|
| `--config PATH` | use this config instead of `./config.toml` |
| `--restart` | force a rollout restart (image rebuilt under the same tag) |
| `--send-test` | send one silent test notification at the end |

`deploy.sh` verifies checksums, imports the image into k3s's containerd,
creates the spool directory `/mnt/data/xterm-msgbus/spool` (owned by UID
65532), applies the Secret and manifest, waits for the rollout, checks health,
and installs the client. It is safe to re-run: the pod only rolls when the
config or image tag changed, and existing client config and password files are
never overwritten. It warns, and carries on, if `/mnt/data` is not a mount
point. Output is also written to `deploy-<timestamp>.log`.

To preview without changing anything:

```bash
sudo DRY_RUN=1 ./deploy.sh
```

Put `DRY_RUN=1` **after** `sudo`; in front of it, `sudo` normally drops the
variable and you get a real deploy.

The client setup on the node:

- `/usr/local/bin/msgbus-notify`
- `/etc/msgbus-notify/notify.conf` and `password` (root, mode 0600), so only
  root can send with the system-wide config

If you change `api_password`, delete `/etc/msgbus-notify/password` and re-run
`deploy.sh`, then update any other clients.

The image is in no registry, so leave this app out of any image auto-update
script.

## 5. Upgrade

1. Bump `__version__` in `app/xterm_msgbus/__init__.py` **and** the `image:` tag
   in `k8s/xterm-msgbus-k8s.yaml` (`build.sh` fails if they differ).
2. `./build.sh bundle`, then copy the new directory to the node.
3. In the new directory, copy the old config over and deploy:

   ```bash
   cp ~/xterm-msgbus-<old>/config.toml .
   sudo ./deploy.sh
   ```

4. Optionally remove the old image:

   ```bash
   sudo k3s ctr --address /run/k3s/containerd/containerd.sock -n k8s.io images rm localhost/xterm-msgbus:<old>
   ```

If you rebuild without changing the version, deploy with `--restart`.

**Keep the current bundle on the node.** Pruning unused images (for example
`crictl rmi --prune`) can remove this one, which cannot be pulled again;
re-running `deploy.sh` re-imports it from the tarball.

## Reachability

| From | URL |
|---|---|
| Pods in the cluster | `http://xterm-msgbus.xterm-msgbus.svc.cluster.local:8080/notify` |
| LAN | `https://messagebus.example.com/notify` |
| The node itself | same URL with `NOTIFY_RESOLVE=127.0.0.1` (curl `--resolve`; works because ingress-nginx is on hostNetwork, and keeps SNI valid) |
| Tailscale | split DNS for `example.com` to your local DNS server plus a subnet route, or `curl --resolve messagebus.example.com:443:<node 100.x address>` |

There is no Cloudflare Tunnel route. The LAN URL assumes your wildcard
certificate covers `*.example.com` and that your local DNS resolves the name;
`deploy.sh` warns if either check fails. An optional
source-IP allowlist is commented out in the Ingress.

## API

`POST /notify` with `Authorization: Bearer <api_password>` and a JSON object:

| Field | Type | Rule |
|---|---|---|
| `subject` | string, required | 1-256 characters after trimming; newlines become spaces |
| `severity` | string, required | `info` (or `ok`, `success`), `warning` (or `warn`), `critical` (or `error`, `crit`); case-insensitive |
| `text` | string, optional | long text is truncated to fit Telegram's limit |
| `silent` | boolean, optional | only `true`/`false`; delivers without a notification sound |

Unknown fields are ignored. The request body is limited to 64 KiB.

```bash
curl -sS -H "Authorization: Bearer $PW" \
  -d '{"subject":"Backup finished","severity":"info","text":"system: 12 GB","silent":true}' \
  https://messagebus.example.com/notify
# 202 {"ok": true, "id": "20261126T101502Z-9f3a1c07", "status": "queued", "outputs": ["telegram"]}
```

`202` means *queued*, not delivered: the outcome only appears in the logs, under
the same `id`.

| Status | Meaning |
|---|---|
| 400 | invalid JSON or field |
| 401 | missing or wrong password |
| 404 / 405 | unknown path / wrong method |
| 411 / 413 | no `Content-Length` / body too large |
| 503 | queue full or spool unavailable (`Retry-After: 60`) |
| 500 | unexpected error, see logs |

`GET /healthz` (no auth) returns `{"ok": true, "pending": N, "outputs": [...]}`,
or 503 if the spool is not writable. It never contacts Telegram.

## Client: `msgbus-notify`

```
msgbus-notify [-s|--silent] SEVERITY SUBJECT [TEXT|-]
```

`-` reads the text from stdin. Configuration, later wins:
`/etc/msgbus-notify/notify.conf`, `~/.config/msgbus-notify/notify.conf`,
environment variables. The files are `KEY=VALUE` lines (never sourced; no `~`
or variable expansion) with `NOTIFY_URL`, `NOTIFY_PASSWORD_FILE` and
`NOTIFY_RESOLVE`. For a non-root user or another machine, copy `notify.sh` and
write your own:

```
NOTIFY_URL=https://messagebus.example.com/notify
NOTIFY_PASSWORD_FILE=/home/me/.config/msgbus-notify/password
```

Environment only: `NOTIFY_PASSWORD`, `NOTIFY_STRICT=1`, `NOTIFY_SYSLOG=0`.

Bytes that are not valid UTF-8 are dropped (if `iconv` is installed). A request
over 64 KiB is rejected and the notification is lost, so pipe in a `tail` of a
log, not the whole file.

It **never fails its caller**: on any error it writes to stderr and syslog and
exits 0. Set `NOTIFY_STRICT=1` to get exit 1 instead. It retries briefly (about
a minute at most) if the service is unreachable; if the service stays down, the
notification is lost.

## Examples

In a root backup script:

```bash
rc=0
backup_system_part || rc=$?
if [ "$rc" -ne 0 ]; then
  msgbus-notify critical "Backup failed" "system part exit $rc"
else
  msgbus-notify -s ok "Backup finished"
fi

tail -n 30 /var/log/backup.log | msgbus-notify warning "Backup log" -
```

Cron's `PATH` may not include `/usr/local/bin`; use the full path there.

From a CronJob in another namespace. Secrets don't cross namespaces, so first
create a copy of the password there:

```bash
sudo k3s kubectl -n myapp create secret generic msgbus-client \
  --from-file=password=/etc/msgbus-notify/password
```

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: daily-ping
  namespace: myapp
spec:
  schedule: "0 8 * * *"
  jobTemplate:
    spec:
      template:
        spec:
          restartPolicy: Never
          containers:
            - name: notify
              image: docker.io/curlimages/curl:latest
              command: ["/bin/sh", "-c"]
              args:
                - |
                  printf 'Authorization: Bearer %s\n' "$(cat /run/msgbus/password)" |
                    curl -fsS --max-time 10 -H @- \
                      -d '{"subject":"Daily ping","severity":"info","silent":true}' \
                      http://xterm-msgbus.xterm-msgbus.svc.cluster.local:8080/notify
              volumeMounts:
                - name: msgbus
                  mountPath: /run/msgbus
                  readOnly: true
          volumes:
            - name: msgbus
              secret:
                secretName: msgbus-client
```

## Delivery behaviour

- A message is on disk before you get the `202`, so it survives a pod restart.
- Each output gets 1 attempt plus up to 5 retries, 60, 120, 240, 480 and 900 s
  after the previous failure (about 30 minutes in total). Network errors,
  timeouts, 5xx and 429 are retried (429 honours `retry_after`). Other 4xx,
  such as a bad token or unknown chat, give up immediately.
- Retried deliveries carry a "Delayed: submitted ... UTC" footer.
- State is tracked per output: a failure on one never re-sends to another.
- **Duplicates are possible** (delivery is at-least-once). If Telegram accepts a
  message but the reply times out, the retry sends it again. The client's own
  retry after a timeout can, rarely, do the same.
- Given-up messages stay in `failed/` under the spool directory, and unreadable
  spool files go to `corrupt/`. Both are deleted after
  `failed_retention_days` (30). There is no resend tool.
- If an output is removed or disabled, its undelivered messages are marked
  failed. A newly added output does not receive older messages.

## Logs

One JSON object per line on stdout, ready for a log collector:

```bash
sudo k3s kubectl -n xterm-msgbus logs deploy/xterm-msgbus
```

Main events: `startup`, `request`, `auth_failed`, `queued`, `delivered`,
`delivery_failed`, `delivery_gave_up`, `message_done`, `queue_full`,
`spool_corrupt`, `spool_error`, `internal_error`. Failure events include the
request sent and the response received, with the token and password redacted.

Every line is kept under 16000 bytes, so containerd never splits it. When
something had to be shortened for that, the line has `"log_truncated": true`
(and `request.payload_text_truncated_in_log` for the payload); `event`, `id`,
`output`, `error_class` and `reason` are never shortened.

With Loki fed by a Promtail that has no `cri` stage, each line starts with
`<timestamp> stdout F `. The queries below allow for that:

```logql
{namespace="xterm-msgbus"} |= "\"event\":\"delivery_gave_up\""

{namespace="xterm-msgbus"} | pattern "<_> <_> <_> <msg>" | line_format "{{.msg}}" | json | event="delivery_failed"

{namespace="xterm-msgbus"} | pattern "<_> <_> <_> <msg>" | line_format "{{.msg}}" | json | event="delivery_gave_up" | output="telegram"
```

Adding `pipeline_stages: [cri: {}]` to the Promtail config strips the prefix;
then drop the `pattern` and `line_format` stages.

**Privacy:** message subjects appear in request logs, and full message text
appears in failure logs (at most 8000 characters, less if the line would get too
big). Those logs go wherever you collect them. Don't put secrets in
notifications.

## Adding an output

No core changes are needed:

1. Add `app/xterm_msgbus/outputs/<type>.py` with an `Output` subclass (see
   `outputs/base.py`):
   - `type_name`, and `__init__(name, settings)` that validates the settings,
     rejects unknown keys, and never echoes values in errors.
   - `send(notification, attempt)` returns `Delivered` or raises
     `DeliveryError` only. `outputs/httpjson.py` has `post_json()` and
     `classify_status()` for HTTP APIs.
   - `secrets()` returns every string that must be redacted from logs.
     **Webhook URLs are secrets**: return the full URL and its token segment,
     and put only redacted URLs in the `Exchange`.
2. Add one line to `OUTPUT_TYPES` in `outputs/__init__.py`.
3. Add an `[outputs.<name>]` section with `type = "<type>"` to the config.
4. Add a mock and tests.

Then bump the version and follow the upgrade steps.

## License

MIT, see [LICENSE](LICENSE).
