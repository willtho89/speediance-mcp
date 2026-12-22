# speediance-mcp

This is the [willtho89 fork](https://github.com/willtho89/speediance-mcp) of
[labatt/speediance-mcp](https://github.com/labatt/speediance-mcp). It uses the same package,
command and data paths. Fork releases are on GitHub, not PyPI. See the [changelog](CHANGELOG.md).

A free, open-source [MCP](https://modelcontextprotocol.io) server that lets Claude read and manage your
**Speediance Gym Monster** training: your session history, per-set logs, exercise progress, rowing stats,
heart rate, custom workouts and schedule — plus off-machine training and a coaching memory of your goals,
injuries and preferences.

It's a self-hosted alternative to GM Manager. It runs on your own computer, talks directly to Speediance,
and keeps everything it stores on your machine.

> **Unofficial.** Not affiliated with or endorsed by Speediance. It uses the private API behind the
> Speediance mobile app, which can change without notice.

## What you can do with it

Once it's connected you just talk to Claude. Things that work today:

**Review what you actually did**

> *"How was last week?"* — sessions, minutes, volume and calories, with phone-health activity counted
> separately from gym sessions.
>
> *"What did I do in Monday's session?"* — every exercise, set, rep and weight, plus rowing pace/power
> or guided-cardio intervals where there are any.
>
> *"Is my bench press going anywhere?"* — that movement's trend, week by week.
>
> *"Compare Monday to the last time I did that workout."* — per-movement deltas in top weight, reps
> and volume.

> *"How consistent was I over the last eight weeks?"* Each week starts on Monday. Empty
> weeks are included and the current week ends today. Manual Speediance sessions count
> toward the totals and have their own count. Phone imports are counted separately.
> Local off-machine logs stay outside this history view.

**Plan the next one**

> *"Build me a 40-minute upper session with the barbell, and skip anything that hits my left shoulder."*
>
> *"What weight should I use for 8 reps of Romanian deadlift, leaving 2 in reserve?"* — an Epley
> estimate from your own best set, and it tells you what it based that on.
>
> *"Which muscles have I been neglecting this month?"* — volume spread across the muscles each movement
> works (main 100%, assisting 50%), with push:pull and upper:lower ratios.
>
> *"Put that workout on Thursday."*

**Train away from the machine**

> *"At the hotel this morning I did 3×12 dumbbell bench at 40, 3×10 single-arm rows at 45 a side, and
> 3×20 push-ups."*

Claude records it and matches each movement to the Speediance library, so it counts towards your
volume-by-muscle and can set a personal best — detail Speediance itself cannot store. Backdating works,
so a whole trip can be caught up in one message. See [Off-machine training](#off-machine-training).

**Let it remember things**

> *"My left shoulder doesn't like overhead pressing — don't program it."* → saved as a hard constraint
> and respected in every workout it builds afterwards.
>
> *"I've got a flat bench and a barbell, no cable attachments."* → equipment it plans around.
>
> *"I hate Bulgarian split squats."* → marked ⊘ avoided, and never programmed again unless you ask for
> it by name.

It also keeps your goal, training days and session length, so you don't repeat yourself — and it flags
contradictions between saved facts instead of quietly picking one.

## Off-machine training

Speediance's own manual log makes a day count towards your streak, days trained, minutes and calories,
but it stores **no exercises** — and they can't be pushed in. The session-save route is an *update* into
a row the machine itself creates (asking it to resolve a client-invented session id returns nothing), so
a workout that never ran on the hardware cannot be written at all.

So `log_off_machine_workout` keeps that detail locally instead, and the rest of the server treats it as
real training:

- `get_muscle_balance` includes it, and reports `offMachineDays` / `offMachineSets` separately — it's
  training, but not a session the machine recorded.
- `get_session_detail` on a manual session serves those exercises and says where they came from.
- Movements resolve to the library by name, which is what makes them attributable to muscles. One that
  Speediance doesn't stock is still logged and reported as unmatched rather than refused.
- Single-arm sets keep their side and aren't counted as both; bodyweight work is recorded, not rejected.

## Install

Version 0.3.0 requires **Python 3.13 or newer**. The supported CPython series are 3.13, 3.14 and 3.15;
support for 3.10–3.12 has ended. Upgrade Python before installing or upgrading to 0.3.0 if needed.
Check with `python3 --version` (Windows: `py --version`) and get a current stable patch from
[python.org](https://www.python.org/downloads/).

The easiest way is **pipx**, which installs the command in its own isolated environment:

| OS | Install pipx | Install speediance-mcp |
|---|---|---|
| macOS | `brew install pipx && pipx ensurepath` | `pipx install https://github.com/willtho89/speediance-mcp/releases/download/v0.3.0/speediance_mcp-0.3.0-py3-none-any.whl` |
| Windows | `py -m pip install --user pipx && py -m pipx ensurepath` | `pipx install https://github.com/willtho89/speediance-mcp/releases/download/v0.3.0/speediance_mcp-0.3.0-py3-none-any.whl` |
| Linux | `python3 -m pip install --user pipx && python3 -m pipx ensurepath` | `pipx install https://github.com/willtho89/speediance-mcp/releases/download/v0.3.0/speediance_mcp-0.3.0-py3-none-any.whl` |

Open a new terminal after `ensurepath`, then check `speediance-mcp --version`. To use a regular
virtual environment, run `python -m pip install` with the same wheel URL.

### Sign in

```
speediance-mcp login
```

Enter your Speediance email and password. By default the password is **remembered**, so an expired
session renews silently. If you'd rather not store it, use `speediance-mcp login --no-remember`: only the
session token is kept, and you run `speediance-mcp login` again when it expires.

### Choose a client type (so you don't get signed out of your phone or your machine)

Speediance allows **one signed-in session per client type**, not per account. Every Speediance app and
machine signs in as a type, and a new sign-in with a type signs out whatever was using it:

| `--client-type` | Speediance's own user of that slot | Signing in with it signs out... |
|---|---|---|
| `phone` | The Speediance phone app | your phone app (and your phone signs this server out) |
| `gym-monster` | The Gym Monster | your Gym Monster |
| `nano` | Gym Nano | a Gym Nano on your account, if you have one |
| `bike` (default) | Speediance bike | a Speediance bike on your account, if you have one |

**Pick a type that no device of yours uses:**

- **Gym Monster, no Nano or bike (most people):** keep the default, `bike`.
- **You also own a Speediance bike:** use `--client-type nano`.
- **You own both a Nano and a bike:** use `--client-type phone`, and expect your phone app and this server
  to sign each other out. Never use `gym-monster` unless you want to be signed out at the machine.
- **Running two tools on the same account** (for example this server and another Speediance tool): give
  them different free types, or they will sign each other out.

With `nano` or `bike`, if something else does take the slot, the server quietly signs back in (with a
remembered password). With `phone` or `gym-monster` it never does that automatically, since it would sign
your phone or machine out again; it tells you to run `speediance-mcp login` instead.

`speediance-mcp status` shows the client type you signed in with. These types were found by testing (they
aren't documented by Speediance), and a future Speediance update could change them.

Use `--region EU` if your account is on Speediance's EU servers, and `--device-type 2` for a Gym Pal.
Login also downloads the exercise library (about 30 seconds, once a day at most).

`speediance-mcp status` shows who you're signed in as; `speediance-mcp logout` signs out and deletes the
stored credentials.

## Connect Claude

### Claude Desktop

Open the config file (Claude Desktop → Settings → Developer → Edit Config), or create it:

- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
- **Linux:** `~/.config/Claude/claude_desktop_config.json`

Add:

```json
{
  "mcpServers": {
    "speediance": { "command": "speediance-mcp" }
  }
}
```

Then restart Claude Desktop.

**macOS:** Claude Desktop doesn't see your shell's `PATH`, so it usually can't find commands in
`~/.local/bin` (where pipx puts them). Use the full path that `which speediance-mcp` prints:

```json
{
  "mcpServers": {
    "speediance": { "command": "/Users/you/.local/bin/speediance-mcp" }
  }
}
```

**Windows:** if Claude can't find the command, use the full path that `where speediance-mcp` prints. JSON
needs forward slashes or doubled backslashes — `"C:/Users/you/.local/bin/speediance-mcp.exe"` or
`"C:\\Users\\you\\.local\\bin\\speediance-mcp.exe"`, never single backslashes:

```json
{
  "mcpServers": {
    "speediance": { "command": "C:/Users/you/.local/bin/speediance-mcp.exe" }
  }
}
```

**With uvx instead of pipx** (sign in first with
`uvx --from git+https://github.com/willtho89/speediance-mcp@v0.3.0 speediance-mcp login`):

```json
{
  "mcpServers": {
    "speediance": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/willtho89/speediance-mcp@v0.3.0", "speediance-mcp"]
    }
  }
}
```

On macOS, use the full path from `which uvx` as the `command` for the same reason as above.

### Claude Code

```
claude mcp add speediance -- speediance-mcp
```

Then ask Claude something like *"How did my last pull workout compare to the one before?"*

## Use it on claude.ai (remote mode)

claude.ai (web and mobile apps) connects to MCP servers over the internet, so this mode needs a
machine that's always on and reachable over HTTPS.

1. On that machine, install and sign in as above (`speediance-mcp login`). The remote sign-in page
   only accepts this same Speediance account.
2. Run the server (keep it running with systemd, pm2 or similar):
   ```
   speediance-mcp serve --http --public-url https://mcp.example.com
   ```
   It listens on `127.0.0.1:8765`. Put a TLS reverse proxy in front. nginx (the `limit_req` lines
   are optional but recommended: they slow down anyone hammering the sign-in and OAuth endpoints):
   ```nginx
   # at http level (e.g. in /etc/nginx/conf.d/speediance.conf, outside the server block):
   limit_req_zone $binary_remote_addr zone=speediance_oauth:10m rate=10r/m;

   server {
       listen 443 ssl;
       server_name mcp.example.com;
       # ssl_certificate / ssl_certificate_key: e.g. from `certbot --nginx -d mcp.example.com`
       location ~ ^/(register|authorize|login|token)$ {
           limit_req zone=speediance_oauth burst=20 nodelay;
           proxy_pass http://127.0.0.1:8765;
           proxy_http_version 1.1;
           proxy_set_header Host $host;
           proxy_set_header X-Real-IP $remote_addr;
           proxy_buffering off;
           proxy_read_timeout 3600s;
       }
       location / {
           proxy_pass http://127.0.0.1:8765;
           proxy_http_version 1.1;
           proxy_set_header Host $host;
           proxy_set_header X-Real-IP $remote_addr;
           proxy_buffering off;
           proxy_read_timeout 3600s;
       }
   }
   ```
   Caddy (fetches the certificate itself):
   ```
   mcp.example.com {
       reverse_proxy 127.0.0.1:8765 {
           header_up X-Real-IP {remote_host}
       }
   }
   ```
   The server reads `X-Real-IP` from this local proxy to rate-limit sign-in attempts by the
   caller's real address, so whichever proxy you use must set that header.
3. In claude.ai: **Settings → Connectors → Add custom connector**, URL `https://mcp.example.com/mcp`.
   Claude opens the sign-in page; enter your Speediance email and password.

By default only clients that redirect to `claude.ai`, `claude.com`, `localhost` or `127.0.0.1` can
connect. To let another MCP client connect (for example a self-hosted or third-party one), add its
redirect host with `--allow-redirect-host`, repeatable:

```
speediance-mcp serve --http --public-url https://mcp.example.com --allow-redirect-host client.example
```

To disconnect claude.ai and every other remote client, run `speediance-mcp revoke`.
`speediance-mcp logout` also stops the server using your Speediance account until you sign in again.

Security:

- Only clients that redirect to `claude.ai`, `claude.com`, `localhost` or `127.0.0.1` can connect;
  add others with `--allow-redirect-host`.
- After repeated wrong sign-ins, the sign-in page locks for up to 15 minutes.
- Someone who knows the server's address can keep new sign-ins locked out by repeatedly failing
  (20 failed attempts per 15 minutes overall lock everyone out). Existing connections keep working;
  the nginx `limit_req` lines above make this slower.
- Only the account the server was set up with can connect; tokens are stored hashed; access tokens
  last an hour and refresh automatically.

The `--client-type` you pass to `speediance-mcp login` (see
[Choose a client type](#choose-a-client-type-so-you-dont-get-signed-out-of-your-phone-or-your-machine))
is also the slot every remote sign-in through this server uses — with `phone`, a claude.ai sign-in
through it signs your phone app out, the same as it would locally. Give a local copy of the server
a different free slot if you run both.

## Upgrade and run in a container

Stop the MCP client and back up the entire data directory shown by `speediance-mcp status`. Store
the backup privately: it contains credentials and coaching data. `pipx upgrade speediance-mcp`
would reuse the original install source, so switch sources explicitly:

```sh
pipx install --force https://github.com/willtho89/speediance-mcp/releases/download/v0.3.0/speediance_mcp-0.3.0-py3-none-any.whl
speediance-mcp --version
```

If the existing pipx environment uses Python 3.10–3.12, uninstall the pipx package first (this
leaves the app data alone), then install the wheel with `--python` pointing to a supported interpreter.
For a regular virtual environment, create one with a supported interpreter if needed, then use
`python -m pip install --upgrade` and the same wheel URL. Restart the client; existing credentials
and config need no migration or sign-in if still valid.

To roll back, stop the client and reinstall the exact previous package: for the fork's prior
release, use the [v0.2.0 wheel](https://github.com/willtho89/speediance-mcp/releases/download/v0.2.0/speediance_mcp-0.2.0-py3-none-any.whl)
with `pipx install --force`; for the original upstream snapshot, use
`pipx install --force git+https://github.com/labatt/speediance-mcp@8956b013105edf0eac3e9565261c1b6aad6636e5`.
Restore the private backup if you need the exact prior data state; this discards post-backup changes.
The data paths and the default English names are unchanged. To localize Speediance content, run
`speediance-mcp login --language de` (or `en`, `fr`, `es`, `it`, `ko`) with your usual region and
client type. The saved setting takes precedence over `SPEEDIANCE_LANGUAGE`, and the system locale
does not change it. Localized catalogs have separate caches. Existing unusable-equipment names are
matched through stable accessory IDs. If a saved exclusion cannot be resolved in the selected
language (including after switching back), the tools stop and ask you to review it. The server
will not silently rewrite preferences or enable the affected gear.

### Container with local stdio

Use Docker Engine with Docker Compose v2. Fetch the version's Compose file, then pull the image:

```sh
curl -fsSLo compose.yaml https://raw.githubusercontent.com/willtho89/speediance-mcp/v0.3.0/compose.yaml
printf '%s\n' 'SPEEDIANCE_IMAGE=ghcr.io/willtho89/speediance-mcp:v0.3.0' > speediance-compose.env
docker compose --env-file speediance-compose.env pull
```

Sign in interactively (choose your own region, units and unused slot):

```sh
docker compose --env-file speediance-compose.env run --rm --no-deps speediance login --region EU --unit kg --no-remember
docker compose --env-file speediance-compose.env run --rm --no-deps speediance status
```

For a local build instead, clone `v0.3.0`, run `docker compose build` inside the checkout, then
omit `--env-file speediance-compose.env` from the login, status and client commands.

Choose your own region, unit, and unused client type, as for a native install. The image runs as
UID/GID `10001`, and a named volume keeps `/data` across container replacement. Don't use
`docker compose down -v` unless you intend to delete that data. Use a fixed Compose project name
if moving the checkout. With a bind mount, make its host directory writable only by the chosen
nonroot `SPEEDIANCE_UID` and `SPEEDIANCE_GID` (defaults `10001:10001`). To migrate from a native install, stop the
native server and copy its data into `/data`, preserving private permissions and ownership for the
container user. Don't use the same credentials concurrently from two deployments.

For a trusted local MCP client, set the command to `docker` and the arguments to
`["compose", "--env-file", "/absolute/path/to/speediance-compose.env", "-f", "/absolute/path/to/compose.yaml", "run", "--rm", "--no-deps", "-T", "speediance"]`
(omit `--env-file` and its path for a locally built image).
`-T` is required for JSON-RPC on stdio. This option is for a local user already authorized to use
Docker; don't give Docker access to a networked coach just to use this option. Compose does not
mount the Docker socket or publish any ports.

The image includes `/opt/speediance/bin/python` with the installed distribution. To run your own
stdio adapter, bind-mount its file read-only outside `/data`; set `entrypoint` to
`["/opt/speediance/bin/python"]` and `command` to `["/opt/adapter.py"]` in a separate Compose
override. Keep the adapter, tool restrictions and credentials outside this repository.

Pin the verified GHCR digest for an immutable deployment. See the [maintainer release checks](docs/releasing.md).

### Private HTTPS for a self-hosted coach

Use the optional Compose override with a TLS reverse proxy already reachable by the coach and the
user's browser on your private network. The proxy must share the Docker network `speediance-coach`
(or set `SPEEDIANCE_COACH_NETWORK` to your existing private proxy network). Do not advertise or
route the hostname publicly. First log in using the stdio instructions above, then start HTTP:

```sh
curl -fsSLo compose.private.yaml https://raw.githubusercontent.com/willtho89/speediance-mcp/v0.3.0/compose.private.yaml
printf '%s\n' check_connection browse_programs get_planned_session > speediance-tools.txt
SPEEDIANCE_PRIVATE_URL=https://speediance.coach.example \
  SPEEDIANCE_TOOL_ALLOWLIST=./speediance-tools.txt \
  docker compose --env-file speediance-compose.env -f compose.yaml -f compose.private.yaml up -d --no-build
```

Configure the private proxy to forward the origin's routes to `http://speediance:8765`, preserving
the original Host header and streaming without buffering. Rate-limit OAuth requests **per client**
at that proxy: the server treats a non-loopback Docker proxy as one peer and does not trust its
`X-Real-IP` header. Set `SPEEDIANCE_COACH_REDIRECT_HOST` to the coach's exact redirect hostname if it is not
already allowed. Use `https://speediance.coach.example/mcp` in the coach's Streamable HTTP MCP
configuration. The coach must support this server's OAuth flow; it does not need the Docker socket,
the data volume or a copy of the Speediance password. HTTP retains the existing OAuth requirement
for tool calls. The allowlist is enforced by registration on that instance; tools not listed cannot
be called even with a valid token. Start separate instances with isolated private data and different
allowlists if clients need different permissions. Keep client confirmation for any allowed writes;
there is no anonymous HTTP endpoint. Test with your coach privately before
switching it over. Hosted claude.ai cannot connect to a private-only URL.

## Private training clients

The optional `coach` command serves a single signed-in account directly over mutual TLS.
Use a dedicated client CA. Every certificate it issues for client authentication grants
the same access to training data and **write permission**. Keep the port on a trusted network.

```sh
speediance-mcp coach --public-url https://localhost:8765 --tls-dir /run/tls
```

Connect to `https://localhost:8765/mcp` with a client certificate and key. The server
requires `server.crt`, an owner-only `server.key` and `client-ca.crt` in the TLS directory.
The host defaults to loopback. For Docker, set `--host 0.0.0.0`, publish on a specific
private interface, and set the public URL and certificate to the origin clients use.

The fixed list exposes 18 reads and eight writes. Clients can create and edit custom workouts,
schedule and unschedule them, log off-machine training, mark exercises, set preferences and
remember facts. Deletion, sign-in and local jobs are unavailable over HTTP. The connection check
omits account identifiers. The training calendar lists completed sessions. Use
`get_planned_workouts` to see reservations. Only GET requests may retry once. Automatic password
renewal requires a remembered bike login. A remembered password is stored in plaintext in
`credentials.json`. Protect this directory and its backups.

### Optional local scheduler on Linux

Only enable `--jobs /run/jobs.json` if you want a local scheduler to trigger these actions.
Example configuration using invented names and Monday as day 0 follows.

```json
{
  "sockets": "/run/training",
  "state": "/var/lib/training",
  "timezone": "UTC",
  "schedule": {"1": "Session A", "3": "Session B"}
}
```

Create the state directory and the socket subdirectories `watch`, `followup` and `status`
with mode 0700 owned by the service user and group. Each has a Unix stream socket named
`s` during service. A client with the same UID and GID sends one line, closes its write
side and reads to EOF. A successful response starts with a zero byte followed by UTF-8.
Calls have no built-in schedule.

* `status` accepts a date (YYYY-MM-DD) within the past seven days or today. It returns
  `yes`, `no` or `unknown`.
* `watch` accepts `1`. It compares recent sessions, remembers seen session IDs and can
  return a short training observation.
* `followup` accepts `1`. It can **book a workout** following a completed custom session
  from the schedule and then runs the watch check. It checks the raw calendar and recent
  training history in the configured time zone before writing, including completed sessions
  with titles outside the schedule. Occupied days and unclear data stop automatic writes.

An optional `derive` object enables one-time creation of a missing target template. It
requires `source` and `target` weekday numbers, `unit` and two ordered lists of exercise
group ID and set count pairs (`expected` and `desired`). The source must match the expected
order and counts. All exercises must remain, with the original variants and loads. An
increase in set count duplicates the last set. Omit this option to prevent automatic
creation. The `messages` object can override the default notification templates in
`src/speediance_mcp/coach/settings.py`. Keep private settings outside the image.

#### Recovering from an interrupted or unconfirmed automatic write

Keep `followup.json` in the configured `state` directory with the account across restarts.
Before a template creation or booking is attempted, the scheduler records `pending_write`
in that journal. Until the write is confirmed or explicitly reviewed locally, this entry
blocks **both** automatic writes, even after newer workouts or repeated restarts. The watch
check can still run. An older `review` state without this field is treated as unresolved
because older versions also used it after an unconfirmed POST.

1. Stop the scheduler and any service running these jobs. Keep a private backup of
   `followup.json`. Read `pending_write` to identify the operation, source and target days,
   and, for a booking, the expected template ID and code if recorded.
2. Inspect the Speediance template list or calendar in the app. Do not retry the POST, and
   leave the journal untouched if you cannot establish what happened.
3. Once resolved, atomically replace the local JSON file with a copy that sets
   `"pending_write": null` and `"status": "review"`. Preserve `day`, `target`,
   `write_through`, `copy_seen` and all other fields, as well as file ownership and private
   permissions. Do not delete the journal or restore an older one. This acknowledges the
   result locally; it does not create, cancel or repeat a remote action.
4. Restart the jobs. The original source day and targets through `write_through` are not
   replayed. A later source and target can proceed only after the normal checks. If an
   attempted one-time copy was not created, clearing the hold does not rearm the copy.

## Tools

All weights are in your account's display unit (kg or lb) — nothing is converted.

⊘ avoided marks (with an optional reason) are shared with the companion web app when both use the same
data dir; `create_workout` and `update_workout` flag any avoided exercise they were asked to include.

| Tool | What it does |
|---|---|
| `check_connection` | Verify the Speediance login is live |
| `get_calendar` | A month's scheduled and completed sessions, with `openWith` where supported |
| `get_session_detail` | Logged sets, reps, weights, rowing and cardio; Speediance's saved PB flags where available |
| `get_rep_analysis` | Inspect speed, power and cable travel per rep, plus the recorded exercise scores |
| `get_velocity_loss` | Compare the fastest and final reps on each cable and track peak speed across sets |
| `get_strength_balance` | Compare left and right cable power over up to 10 recent weighted sessions |
| `get_heart_rate` | A watch-paired session's heart-rate curve and summary |
| `get_training_stats` | Totals between two dates |
| `get_weekly_training_summary` | Compare 1 to 52 weeks (default 4) by training days, sessions, minutes and volume |
| `get_athlete_snapshot` | Profile, coaching memory and recent sessions in one call |
| `get_recovery` | Opt-in readiness, sleep, wellness baselines and muscle fatigue |
| `get_readiness_trend` | Opt-in readiness and sleep trend (up to 14 days) |
| `get_body_metrics` | Opt-in latest body and fitness metrics where synced |
| `get_training_load_trend` | Daily load and Speediance's target range over 1 to 90 days (default 28) |
| `get_strength_assessment` | Regional strength scores with an optional comparison to recent Epley estimates |
| `get_strength_profile` | Estimated 1RM per recently trained movement |
| `get_muscle_balance` | Which muscles the recent work loaded, push:pull and upper:lower, and what's been missed |
| `compare_sessions` | A session versus the previous one, per movement |
| `suggest_load` | A working weight for a rep target, with its reasoning |
| `list_exercises` | Search the exercise library (body part, equipment, what you own) |
| `get_exercise` | One movement's muscles, equipment, form cues and media |
| `mark_exercise` | Mark a movement ★ preferred or ⊘ avoided |
| `list_accessories` | Speediance's accessories, flagged with what you own |
| `get_exercise_history` | One movement's week-by-week trend, oldest to newest (Speediance buckets this by week, not by session) |
| `list_my_workouts` | Your saved custom workouts |
| `get_workout` | One workout's full prescription |
| `create_workout` | Create a workout (verified by reading it back) |
| `update_workout` | Edit a workout in place |
| `delete_workout` | Delete a workout |
| `schedule_workout` | Book a template by `code` or an official course by `course_code` |
| `unschedule_workout` | Remove a template or official course booking |
| `browse_programs` | Official program pages, week-by-week schedules and course search |
| `get_planned_session` | Read prescribed sets without booking; explicit calendar `type` also supports booked and AI routes |
| `get_preferences` | The coaching memory |
| `set_preferences` | Goal, training days, session length, load anchors, owned and unusable equipment |
| `remember_fact` | Save one curated fact: a hard/soft constraint, preference, goal or observation (max 600 characters; near-duplicates are refused; `supersedes` replaces older facts) |
| `forget_fact` | Archive a fact that no longer applies (kept in the history) |
| `list_facts` | Audit the facts, optionally with the full history of superseded, forgotten and expired ones |
| `import_facts` | Save many facts at once under the same rules, with a `dry_run` report first |
| `log_off_machine_workout` | Record a workout done away from the machine (hotel gym, free weights) so it counts towards volume and personal bests |
| `get_off_machine_log` | Off-machine workouts logged between two dates |
| `delete_off_machine_day` | Remove one day from the off-machine log (never touches Speediance) |

19 of these use GM Manager's tool names and, for most, its parameter names (`template_id`, `groupId`,
`add`...), so prompts written for GM Manager keep working: `check_connection`, `get_calendar`,
`get_session_detail`, `get_exercise_history`, `get_athlete_snapshot`, `get_strength_profile`, `list_exercises`,
`mark_exercise`, `list_my_workouts`, `get_workout`, `create_workout`, `update_workout`, `delete_workout`,
`schedule_workout`, `suggest_load`, `get_preferences`, `set_preferences`, `remember_fact` and `forget_fact`.
Additional tools include `get_heart_rate`, `get_training_stats`, `compare_sessions`, `get_exercise`,
`list_accessories`, `unschedule_workout`, `browse_programs`, `list_facts`, `import_facts`,
`get_muscle_balance`, `log_off_machine_workout`, `get_off_machine_log`, `delete_off_machine_day`,
`get_planned_session` and the opt-in health tools.
`set_preferences`, `suggest_load` and `create_workout` have their own schema. `remember_fact` and
`forget_fact` differ from GM Manager's (see below).

**Template loads and modes:** A set can specify `mode` (`standard`, `chain` or `eccentric`).
Rep-based movements can use `rm` on every set with an optional movement-level `rm_preset`, instead
of directly prescribed loads. Time and level sets do not take RM. Direct kg loads use 0.5 kg steps
below 10 kg and whole kg through 100 kg. An update preserves untouched prescriptions, including
variant and completion method. If verification fails, inspect the stored result before trying again;
the server does not automatically retry a write with different loads.

**Choosing a custom workout**

A workout's `code` can equal another workout's numeric `id`. When both match, the server refuses
the request for either `"42"` or `42`. Refresh `list_my_workouts` and choose a unique code or ID.
Use the Speediance app if neither is unambiguous.

The server checks the template list or calendar after a change. It never automatically resends a
custom workout write. If the result is uncertain, check the app before retrying. When a create
response omits the identity, `verified` means a single new template matched the requested
prescription. The API cannot rule out a concurrent edit or prove who created that template.

**Official course catalog:** `browse_programs(program_id=…)` returns `schedule` (weeks, days and courses).
Each course has a stable `courseCode` and, when valid, a numeric `courseId` for the current version. Pass that
number to `get_planned_session(course_id=…)`; no booking, calendar lookup or training history is needed.
Prescriptions are in exercise order, with reps or seconds when the exercise kind is known (`count` otherwise),
weight in `displayUnit`, and rest in seconds when provided. Missing values are not replaced with defaults.
If an old ID no longer works, search the catalog by exact `courseCode` or by title to get the current ID.
Pass the calendar `type` from `openWith` to opt in to booked/AI routes. Without `type` the tool
only reads official courses. AI response handling has been tested with fixtures, not a live AI plan.

To book an official course, use `schedule_workout(date=…, course_code=…)` with its exact `courseCode`,
only when requested. To remove it, use `unschedule_workout(date=…, course_code=…)` or `add=false`.
Do not pass both `code` (a template) and `course_code`. Check `verified` in the course-write reply:
it tells you whether the calendar reflected the change.

For list/search pages, use `browse_programs(query="strength", offset=0, limit=50)`. The default limit is 50
per list (range 1–100). `count` and `courseCount` are totals after filtering, not page lengths. Repeat the
same query with `nextOffset` for programs or `courseNextOffset` for courses; `null` means that list has no
next page. A blank query lists only programs. List rows without a valid numeric ID are ignored.
Counts use fresh summary pages, not individual course details;
the calls report an error rather than a partial count if upstream pagination stalls or reaches its safety limit.
Schedules are not paginated. Read-only catalog calls do not automatically sign in again if the login expires.

The catalog and calendar integrate [Ian P. Christian's course work (#3)](https://github.com/labatt/speediance-mcp/pull/3)
and [planned sessions (#6)](https://github.com/labatt/speediance-mcp/pull/6).

### Training analysis

Use a completed session's `trainingId` from `get_calendar` as `training_id` for `get_rep_analysis`
or `get_velocity_loss`. Pass `group_id` to focus on one movement. Both tools support custom workouts,
courses, AI workouts, Free Lift and quick lifts when the session contains rep measurements.
Each cable has its own sequence. A missing measurement stays null. An empty list means no matching
measurements were available.

- `get_rep_analysis` returns speed in m/s, power in watts, cable travel in metres and the exercise
  scores Speediance recorded. Cable travel alone cannot establish exercise form.
- `get_velocity_loss` calculates `lossPct` as 100 × (1 − final speed / peak speed) per cable.
  `vsFirstSetPct` compares the current peak to the first recorded peak for that cable and exercise.
  A negative value means a faster set. Check the load and training mode before interpreting a change.
- `get_strength_balance(days=28)` compares mean cable power per movement and session. Each bilateral
  set with constant equal resistance and power on both sides counts once. The gap is the absolute
  difference as a percentage of the higher mean. A cable difference alone cannot establish limb
  strength. Use `group_id` to filter and `days` to choose a window from 1 to 90 days.
- `get_training_load_trend(days=28)` returns one row per day through today. A recorded zero and a
  missing day have different meanings. The latter has a null load. The status uses that day's target.
- `get_strength_assessment()` reads Speediance's latest summary. Pass `compare_recent=true` to add
  Epley estimates from up to 10 recent weighted sessions. Only an unambiguous exercise name match
  gets an estimate. Speediance's own 1RM and the estimate can come from different sessions.

These tools use the existing app login. They only read data when called and require no separate
Open API token. See the [community API notes](https://github.com/labatt/speediance-api/blob/main/docs/verified.md)
for the training load and strength score routes.

**Optional health data and PB flags:** Health data is fetched only through explicit calls to
`get_recovery`, `get_readiness_trend`, `get_body_metrics`, `get_training_load_trend` or
`get_strength_assessment`. The athlete snapshot skips these feeds. Empty feeds have
no available data, and an error means unknown, not normal. Speediance's saved-session `personalBests`
appear only when the corresponding flags were provided. They are not current all-time records or the
server's own estimates; chain-mode loads can affect weight and volume flags. Credit: Ian's
[health (#1)](https://github.com/labatt/speediance-mcp/pull/1), [PB (#4)](https://github.com/labatt/speediance-mcp/pull/4)
and [language (#8)](https://github.com/labatt/speediance-mcp/pull/8) contributions, and
[DGollings' Barbell/Barbell Bar alias](https://github.com/DGollings/speediance-mcp/commit/5da53f76ed9afbbd5e1ac440f411bfcedb52ed4a).

**Coaching facts** are curated rather than free text. Each fact has a `kind` — a `constraint` (with `severity`
`hard` or `soft`), a `preference`, a `goal` or an `observation` — and a `category` (`injury`, `equipment`,
`schedule`, `body`, `nutrition`, `note`), an optional `scope` (e.g. `location:tampa-hotel`) and a `source`
(`user` or `inferred`). A fact is at most 600 characters: longer ones are refused with the count, never
truncated. A new fact that nearly repeats an active one isn't saved; you get the near-match back and can re-send
it with `supersedes` to replace the old one, which is archived in the same write. `forget_fact(id)` archives
rather than deletes, and expired facts archive themselves. `get_preferences` and `get_athlete_snapshot` return
only active facts, grouped as `constraints` (`hard`, `soft`), `preferences`, `goals`, the 10 most recent
`observations`, and `conflicts`: pairs of active facts in the same category that look like the same topic but
differ on a number or a negation, with both ids, so Claude asks you instead of picking one. `list_facts` shows
the full history. Facts with different scopes (e.g. `location:home` and `location:tampa-hotel`) never count as
duplicates or conflicts. When a refused near-match differs in kind, severity, scope, a number or a negation, the
reply names the difference so an upgrade isn't lost. Facts saved before this change are kept as legacy facts:
reads list them as `legacyUnreviewed` (and count them in `legacyToReview`) until each one is re-saved with
`supersedes` (via `remember_fact` or `import_facts`; a long one can be split into several pieces in one import)
or forgotten. Until then they may still bind, and Claude treats injury ones as hard constraints.
`create_workout` and `update_workout` replies repeat your `hardConstraints` and `legacyUnreviewed` facts so
Claude re-checks the workout against them.

**Rowing:** every rowing session gets distance, pace per 500m, speed, average power and calories per minute.
Guided cardio sessions (like "Aerobic Rowing") also get per-interval rows. Rowing done as a course or custom
workout gets a `rowing` block instead: the machine records a sample every few seconds, so each programmed
piece reports its stroke rate, pace, watts, and how much of it stayed inside the target stroke-rate band.

## Troubleshooting

- **"Not signed in to Speediance, or the session expired."** Run `speediance-mcp login`. A remembered
  password (the default) renews an expired session automatically; after `--no-remember`, sign in again.
- **Your phone app or Gym Monster keeps getting signed out.** You're signed in with the `phone` or
  `gym-monster` client type. Run `speediance-mcp login --client-type bike` (or `nano`) — see
  [Choose a client type](#choose-a-client-type-so-you-dont-get-signed-out-of-your-phone-or-your-machine).
- **A tool still says to sign in after you ran `speediance-mcp login`.** Restart Claude so the server starts
  fresh with the new login.
- **Claude doesn't list the tools.** Check the config JSON is valid, use the command's full path, and restart
  Claude.
- **The first exercise search is slow.** The library downloads once (about 30 seconds) and is then cached
  for a day.
- **A workout comes back `verified: false`.** Speediance stored something different from what was sent.
  Check the workout in the Speediance app before training and please open an issue with your unit (kg or lb).

## Companion project: the web app

**[SmartGym Workout Manager for Speediance](https://github.com/labatt/speediance-smartgym-workout-manager)**
is a separate, free Flask app over the same Speediance data — a browser UI rather than a conversation.
The two projects are independent and each works alone.

|  | speediance-mcp (this) | The web app |
|---|---|---|
| Interface | Conversation with Claude | Browser UI you click through |
| Best at | Asking questions, planning, "log what I did at the hotel" | Charts, the workout builder, scanning history, schedule grids |
| Per-rep telemetry | — | Power/resistance charts per rep, form scores |
| Personal bests | — | Dashboard cards, all-time |
| Coaching memory | Full curated facts: injuries, goals, schedule, equipment | Avoided exercises |
| Off-machine logging | `log_off_machine_workout` in chat | A form at `/offmachine` |
| Runs as | A local process Claude launches, or a remote server | A Flask site you host |

**This server works on its own.** It never imports the web app and never calls it over the network.

**If you run both, they share one SQLite file** in this server's data folder, so they can't disagree:

- Exercises you mark ⊘ **avoided** here are respected there, and vice versa.
- **Off-machine workouts** you log through Claude show up immediately in the web app's dashboard,
  history and personal bests.
- Owned/unusable **equipment** and coaching preferences are shared.

Both projects declare the shared tables identically, and a test fails if the two definitions ever drift.
One asymmetry worth knowing: the web app maintains a cache of per-session stats used for its personal-best
cards. This server neither writes nor reads it, so nothing here depends on the web app being installed.

> **Running both? Use different client types.** Speediance allows one live session per *client type*, so
> point them at different ones — e.g. this server on `nano` and the web app on `bike` — or signing in with
> one signs the other out. See
> [Choose a client type](#choose-a-client-type-so-you-dont-get-signed-out-of-your-phone-or-your-machine).

## Your data

Everything lives in one folder (run `speediance-mcp status` to see it):

- **Windows:** `%APPDATA%\speediance-mcp`
- **macOS:** `~/Library/Application Support/speediance-mcp`
- **Linux:** `~/.config/speediance-mcp`

It holds `credentials.json` (your token, and your password unless you signed in with `--no-remember`), `speediance-mcp.db`
(the coaching memory) and the exercise-library cache. On macOS and Linux the credentials file is readable only
by you; on Windows it relies on your user profile folder's permissions. Delete the folder to erase everything.
Set `SPEEDIANCE_MCP_HOME` to use a different folder.

Upstream API requests go directly to Speediance and are paced at one per second.

## Security notes

- **Unofficial API.** This uses the private API behind the Speediance app. It isn't supported by Speediance
  and can change or break without notice.
- **Credentials stay on your computer.** `credentials.json` in the data folder holds your session token — and
  your password unless you used `--no-remember`. On macOS and Linux it (and a newly created data folder) is
  readable only by you.
- **One session per client type.** Speediance signs out whoever last used the same client type. With the
  default `bike` type (or `nano`), this server doesn't share a slot with your phone or your Gym Monster —
  see [Choose a client type](#choose-a-client-type-so-you-dont-get-signed-out-of-your-phone-or-your-machine).
- **Your client sees tool results.** The server doesn't send telemetry or mirror workouts elsewhere.
  Requested training, coaching and health results are returned to the connected MCP client. If the
  client uses a hosted service, its handling of those results is governed by that service.

## Development

```
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install --group dev -e .
.venv/bin/python -m mypy
.venv/bin/python -m ruff check .
.venv/bin/python -m unittest discover -s tests -t . -v
```

The package ships inline types and a `py.typed` marker. Strict mypy checks the full
package and the consumer examples in `tests/type_contracts.py`. Use `TypedDict` for
normalized records and keep open-ended upstream data at the API boundary. When adding
annotations to a tool, check its public MCP schema as well. The original tools return
JSON text and the weekly summary also publishes structured output.

Tests are offline and use synthetic data only. Release CI tests CPython 3.13, 3.14 and 3.15 on Linux and Windows,
checks the wheel and sdist, and builds and smokes native AMD64 and ARM64 containers. A separate
Apple Silicon workflow runs the same Python tests and installed stdio smoke for pull requests and
pushes to `main`. Its results are visible in Actions; macOS runner availability does not gate a release.
Do not release with a confirmed, unresolved macOS test failure. See [the maintainer release checks](docs/releasing.md).

Maintainers can run this manual check against a real account before a release:

- sign in and run `get_athlete_snapshot`;
- create, verify and delete a throwaway workout;
- create a workout with a Vita (level) exercise and confirm the level shows correctly in the Speediance app;
- call `get_heart_rate` on a watch-paired session.

## Acknowledgments

- The Speediance client is ported from [hbui3/UnofficialSpeedianceWorkoutManager](https://github.com/hbui3/UnofficialSpeedianceWorkoutManager) (MIT).
- API findings — the session-type routes, Free Lift scaling and template write rules — come from the notes of
  [pookey/speediance-cli](https://github.com/pookey/speediance-cli) and
  [stozo04/speediance-cli](https://github.com/stozo04/speediance-cli) (both MIT).

## License

MIT — see [LICENSE](LICENSE).
