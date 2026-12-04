# agent-killswitch

A tiny library + daemon that gives any AI agent a kill switch — the same
pattern proven live in PR Guardian / SentinAI Guardian: a stop signal lives
*outside* the agent (a local STOP file, an environment variable, or an HTTP
endpoint), and the agent checks it before every tool call.

- **Python** package `agent_killswitch` — stdlib only, no pip dependencies.
- **Node** package with the same API — built-ins only, no npm dependencies.
- **Daemon** (Python or Node, same API) on `127.0.0.1:8734` with a web
  dashboard: big Stop/Resume buttons, current state, audit log.
- **Remote mode**: the daemon can poll a URL (e.g. a GitHub raw file holding
  an ISO timestamp), so a phone can stop an agent running anywhere.

No API keys required.

## Live service

A hosted, working kill switch: **https://agent-killswitch.100kelick.workers.dev**

Create a **space** — an ID + key you invent, like a username/password pair —
then point your agents at its public status URL. You stop and resume them
from the dashboard (or curl) with your key, from anywhere.

1. **Create a space** in the dashboard above, or with curl:

   ```bash
   curl -X POST https://agent-killswitch.100kelick.workers.dev/api/spaces \
     -H 'Content-Type: application/json' \
     -d '{"space":"my-agent","key":"choose-a-secret-key"}'
   ```

2. **Point your agent at the poll URL** (public read, no key needed):

   ```
   https://agent-killswitch.100kelick.workers.dev/status?space=my-agent
   ```

   Python:

   ```python
   from agent_killswitch import KillSwitch, KillSwitchStopped

   ks = KillSwitch(url="https://agent-killswitch.100kelick.workers.dev/status?space=my-agent")
   try:
       while True:
           ks.check()                      # raises when stopped
           result = ks.guard(my_tool, arg) # check -> run -> check
   except KillSwitchStopped:
       print("halted by kill switch")
   ```

   Node:

   ```js
   const { createKillSwitch, KillSwitchStopped } = require('agent-killswitch');

   const ks = createKillSwitch({ url: 'https://agent-killswitch.100kelick.workers.dev/status?space=my-agent' });
   try {
     for (;;) {
       await ks.check();                   // throws when stopped
       const result = await ks.guard(myTool, arg); // check -> run -> check
     }
   } catch (e) {
     if (e instanceof KillSwitchStopped) console.log('halted by kill switch');
   }
   ```

   Either library also accepts it as an environment variable:
   `KILLSWITCH_URL=https://agent-killswitch.100kelick.workers.dev/status?space=my-agent`

3. **Stop / resume** from the dashboard, or with curl (key required):

   ```bash
   curl -X POST https://agent-killswitch.100kelick.workers.dev/stop \
     -H 'Content-Type: application/json' \
     -d '{"space":"my-agent","key":"choose-a-secret-key"}'
   # same shape for /resume; audit log: GET /audit?space=my-agent&key=...
   ```

Hosted-service limits, plainly:

- **Anyone who knows a space ID can read its status.** That is what makes
  keyless agent polling work. Stopping, resuming and the audit log need
  the key.
- **Keys are stored only as SHA-256 hashes.** There is no account
  recovery: lose the key and you lose control of that space — create a
  new one. (A space can be deleted with `POST /api/spaces/delete`.)
- **Eventual consistency.** State lives in Cloudflare KV; a stop or resume
  can take up to ~60 seconds to be visible to every poller (in practice,
  usually seconds). Agents poll repeatedly, so they converge — but if you
  need instant local stops, self-host the daemon below.
- The **stale-stop rule** still applies: a stop issued before an agent
  started is ignored by that agent.

> This replaces the earlier hosted demo (a single shared state anyone
> could toggle). The demo state was discarded and the old unspaced
> endpoints (`/status`, `/stop`, `/resume`, `/audit` without a space)
> no longer exist — everything is per-space now.

## How it works

Three stop signals, checked in order:

1. `KILLSWITCH_STOP` env var set to `1`/`true`/`yes`/`on`.
2. A **STOP file** (`KILLSWITCH_FILE`, default `./STOP`) containing an ISO
   8601 UTC timestamp (if the content doesn't parse, the file's mtime is
   used, so `touch STOP` works too).
3. An **HTTP endpoint** (`KILLSWITCH_URL`) serving a timestamp, the word
   `STOP`, or JSON like the daemon's `/status`.

**The stale-stop rule:** a stop timestamped *before* the agent process
started is ignored — an old STOP file never blocks a fresh run. A stop at
or after process start halts the agent at its next check.

Safety rules built in:

- The library never swallows the stop signal — `check()` raises/throws.
- It never auto-resumes. Clearing a stop is always an explicit act:
  delete the STOP file, `POST /resume` to the daemon, or unset the env var.
- The library never writes or deletes the STOP file itself.

## Python — 5-line integration

```python
from agent_killswitch import KillSwitch, KillSwitchStopped

ks = KillSwitch()                       # captures process start time
try:
    while True:
        ks.check()                      # raises when stopped
        result = ks.guard(my_tool, arg) # check -> run -> check
except KillSwitchStopped:
    print("halted by kill switch")
```

Run it without installing: `PYTHONPATH=python python3 your_agent.py`, or
install the package: `pip install ./python`.

## Node — 5-line integration

```js
const { createKillSwitch, KillSwitchStopped } = require('./node');

const ks = createKillSwitch();
try {
  for (;;) {
    await ks.check();                   // throws when stopped
    const result = await ks.guard(myTool, arg); // check -> run -> check
  }
} catch (e) {
  if (e instanceof KillSwitchStopped) console.log('halted by kill switch');
}
```

`guard()` works with sync and async functions. `ks.wrap(fn)` returns a
guarded function if you prefer the decorator style. `ks.status()` returns a
status object and never throws (Python: `ks.status()` returns a dict).

## The daemon + dashboard

### Linux (bash)

```bash
bash install.sh            # starts in background
# or: bash install.sh --foreground
# or (Node): node node/daemon.js
```

### macOS

```bash
bash install.sh            # starts in background
# or: bash install.sh --foreground
# or (Node): node node/daemon.js
```

Needs `python3` (if missing: `xcode-select --install` or `brew install python`); the script installs Python via Homebrew when available.

### Windows (PowerShell)

```powershell
.\install.ps1
```

Then open **http://127.0.0.1:8734/** — big STOP / RESUME buttons, current
state, and the audit log table (auto-refreshing). API:

| Endpoint        | What it does                                             |
|-----------------|----------------------------------------------------------|
| `GET /`         | web dashboard                                            |
| `GET /status`   | JSON state (`stopped`, `stopped_at`, remote info, …)     |
| `POST /stop`    | write the STOP file (now) + audit event                  |
| `POST /resume`  | delete the STOP file + audit event                       |
| `GET /audit`    | audit events, newest first (max 200)                     |
| `GET /healthz`  | `{"status":"ok"}`                                        |

State lives in `~/.agent-killswitch/` by default (`STOP` file +
`audit.jsonl`); override with `KILLSWITCH_STATE_DIR`. Agents can watch the
daemon either by pointing `KILLSWITCH_FILE` at its STOP file or by polling
`KILLSWITCH_URL=http://127.0.0.1:8734/status`.

Stop the daemon with `bash stop.sh` (or `.\install.ps1 -Stop`).

> **Security:** the daemon has no authentication. It binds to `127.0.0.1`
> by default — keep it there. Anyone who can reach it can stop *and resume*
> your agents.

## Remote stop from your phone (GitHub raw file)

1. Create a file in any repo you control, e.g. `STOP` in a private repo —
   or use a gist. It will hold one line: an ISO timestamp.
2. Point the daemon at its raw URL:
   `KILLSWITCH_REMOTE_URL=https://raw.githubusercontent.com/<you>/<repo>/main/STOP`
3. To stop your agents from anywhere, edit that file to contain the
   current UTC time, e.g. `2026-12-04T18:30:00Z` (GitHub's web editor on
   your phone works). Within one poll interval the daemon writes the STOP
   file and records a `remote` audit event.
4. Resuming is still a local, explicit act (`POST /resume` or the
   dashboard). The daemon never auto-resumes, even if the remote file is
   later emptied.

Agents can also poll the raw URL directly with `KILLSWITCH_URL` — no daemon
needed. Either way, freshness relies on clocks being roughly in sync
between the machine that writes the timestamp and the agent.

## Fail-open vs fail-closed

When `KILLSWITCH_URL` is configured and the endpoint is unreachable
(timeout, connection refused, HTTP error), `KILLSWITCH_FAIL_MODE` decides:

- **`closed` (default):** unreachable = treated as *stopped*. The safe
  choice for a kill switch: if you can't prove you're allowed to run,
  you don't run.
- **`open`:** unreachable = keep running. Choose this only if a network
  blip halting your agent is worse than a missed stop.

The file and env-var checks are local and unaffected by this setting.

## Configuration

Set via environment variables, or a `.env` file at the repo root (loaded by
the daemons; real environment variables win). See `.env.example`.

| Variable                 | Default              | Meaning                                   |
|--------------------------|----------------------|-------------------------------------------|
| `KILLSWITCH_FILE`        | `./STOP`             | STOP file the library watches             |
| `KILLSWITCH_URL`         | *(unset)*            | HTTP endpoint the library polls           |
| `KILLSWITCH_POLL_SECONDS`| `5`                  | HTTP cache window / remote poll interval  |
| `KILLSWITCH_FAIL_MODE`   | `closed`             | `closed` or `open` on HTTP errors         |
| `KILLSWITCH_STOP`        | *(unset)*            | `1`/`true`/`yes`/`on` = always stopped    |
| `KILLSWITCH_HOST`        | `127.0.0.1`          | daemon bind host                          |
| `KILLSWITCH_PORT`        | `8734`               | daemon bind port                          |
| `KILLSWITCH_STATE_DIR`   | `~/.agent-killswitch`| daemon STOP file + audit log location     |
| `KILLSWITCH_REMOTE_URL`  | *(unset)*            | daemon remote-stop polling URL            |
| `KILLSWITCH_WEB_DIR`     | `<repo>/web`         | dashboard directory                       |

## Examples

`examples/demo_agent.py` and `examples/demo_agent.js` are clearly labelled
demo loops: a fake tool call once a second, guarded by the kill switch.
Start one, then stop it from the dashboard, with `curl -X POST
http://127.0.0.1:8734/stop`, or by writing the STOP file.

## Tests

```bash
PYTHONPATH=python python3 -m unittest discover -s tests -v   # 25 tests
node tests/test_node.js                                       # 10 tests
```

Covered: stop file halts a loop within one iteration, resume clears it,
stale stop ignored (content and mtime), HTTP stop (plain timestamp and
JSON), fail-closed/fail-open, HTTP caching, env-var stop, `guard()` blocks
before and after, daemon endpoints, audit log written, daemon remote
polling, and the dashboard being served.

## Honest limits

- **Cooperative agents only.** This cannot stop a process that never calls
  `check()`. It is a guardrail for agents you control, not a sandbox.
- **One check granularity.** A stop lands at the next `check()`/`guard()`
  call — a single long-running tool call runs to completion first.
- **Clock sync matters** for timestamp freshness across machines (remote
  mode). Keep NTP on.
- **No daemon authentication.** Localhost only, by design.
- Filesystem timestamp granularity can make an mtime-based stop written
  within a millisecond or two of process start look stale; the daemon
  writes explicit timestamps, which don't have this issue.

## Files

```
python/agent_killswitch/   Python library (core.py) + daemon (daemon.py)
node/                      Node library (index.js) + daemon (daemon.js)
web/index.html             dashboard served by both daemons
examples/                  demo agent loops (Python + Node)
tests/                     Python unittest suite + Node test script
install.sh / stop.sh       bash + Termux installer / stopper
install.ps1                PowerShell installer (incl. -Stop)
```

## Licence

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Kelick (Obi Emeka).
