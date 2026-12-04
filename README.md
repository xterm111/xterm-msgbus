# xterm-msgbus

A small notification service for k3s. Your scripts and pods send it a subject,
a severity and some text, and it sends you a Telegram message:

> 🟢 **Backup finished**\
> 12 GB copied

If Telegram or your connection is down, it keeps the message and tries again.

## What you need

- k3s on a single amd64 or arm64 node, with ingress-nginx
- Podman on the node (required to build the image) and `curl`
- a hostname that points to the node and is covered by ingress-nginx's default
  TLS certificate

## Create a Telegram bot

1. In Telegram, send `/newbot` to **@BotFather** and keep the token it gives you.
2. Send any message to your new bot. To use a group, add the bot to it and send
   `/start` there.
3. Look up the chat ID (`message.chat.id` in the reply, negative for groups):

   ```bash
   curl https://api.telegram.org/bot<TOKEN>/getUpdates
   ```

## Install

On the node, get the code:

```bash
git clone https://github.com/xterm111/xterm-msgbus.git
cd xterm-msgbus
```

Put in your own domain and data disk instead of the examples. With this, the
service answers on `messagebus.yourdomain.tld` and keeps its queue under
`/mnt/yourdisk`:

```bash
sed -i -e 's/example\.com/yourdomain.tld/g' -e 's#/mnt/data#/mnt/yourdisk#g' \
  k8s/xterm-msgbus-k8s.yaml scripts/deploy.sh
```

Create your config and fill in `api_password` (at least 16 characters, for
example from `openssl rand -hex 24`), `bot_token` and `chat_id`:

```bash
cp config.example.toml config.toml
nano config.toml
```

Then build and deploy:

```bash
./build.sh bundle
sudo ./dist/xterm-msgbus-*/deploy.sh --config config.toml --send-test
```

You should get a silent test message on Telegram.

`./build.sh bundle` builds for both amd64 and arm64. Add `amd64` or `arm64` at
the end to build only the one your node needs.

## Update

```bash
cd xterm-msgbus
git pull --autostash
```

`--autostash` keeps your domain and disk changes. If git reports a conflict,
take the new files, then run the `sed` command from the install steps again:

```bash
git checkout HEAD -- k8s/xterm-msgbus-k8s.yaml scripts/deploy.sh
git stash drop
```

Then rebuild and deploy:

```bash
rm -rf dist
./build.sh bundle
sudo ./dist/xterm-msgbus-*/deploy.sh --config config.toml --restart
```

If you only changed `config.toml`, run the `deploy.sh` line again. If you changed
`api_password`, delete `/etc/msgbus-notify/password` first.

## Send a notification

The deploy installs a small command on the node, `msgbus-notify`:

```bash
sudo msgbus-notify info "Backup finished"
sudo msgbus-notify critical "Backup failed" "exit code 2"
tail -n 30 backup.log | sudo msgbus-notify -s warning "Backup log" -
```

`-s` delivers without a sound. If something goes wrong it logs an error but
doesn't make your script fail.

To use it from another machine, copy `scripts/notify.sh` there and create
`~/.config/msgbus-notify/notify.conf`, with your password in the file it points
to:

```
NOTIFY_URL=https://messagebus.example.com/notify
NOTIFY_PASSWORD_FILE=/home/me/.config/msgbus-notify/password
```

You can also call the API directly:

```bash
curl -H "Authorization: Bearer <api_password>" \
  -d '{"subject":"Backup finished","severity":"info","text":"12 GB copied"}' \
  https://messagebus.example.com/notify
```

| Field | |
|---|---|
| `subject` | required |
| `severity` | required: `info` 🟢, `warning` 🟡 or `critical` 🔴 |
| `text` | optional |
| `silent` | optional, `true` to deliver without a sound |

Pods in the cluster can use
`http://xterm-msgbus.xterm-msgbus.svc.cluster.local:8080/notify`.

A `202` reply means the message is queued. If sending fails, the service retries
up to 5 times over about half an hour, except for mistakes like a wrong token or
chat ID, which fail straight away. Now and then a retry can deliver the same
message twice.

## Logs

```bash
sudo k3s kubectl -n xterm-msgbus logs deploy/xterm-msgbus
```

Each line is a JSON event. Look for `delivered`, `delivery_failed` (one attempt
failed), `delivery_gave_up` (the message was not sent) and `auth_failed` (wrong
password).

Your token and password are hidden in the logs, but message subjects and the
text of failed messages are not, so don't put secrets in notifications.

## License

MIT, see [LICENSE](LICENSE).
