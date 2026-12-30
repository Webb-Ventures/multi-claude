# multi-claude

Small tools for running Claude Code through your own inference gateway and opening
multiple Claude Desktop profiles on one Mac.

- **`start-cc.sh`** launches the installed Claude Code CLI on its signed-in account
  with chat sent to a gateway, or starts Remote Control for a named account with
  `--rc=<account>`.
- **`claude_code_proxy.py`** configures Desktop's **local Code sessions only** to use
  the gateway, while Desktop keeps its normal account interface and Chat/Cowork
  routing. Both keep the claude.ai login (see
  [How traffic is routed](#how-traffic-is-routed)), but Desktop **refuses Remote
  Control** in sessions this hook starts; see
  [Remote Control in Desktop](#remote-control-in-desktop). On Linux it starts the
  Claude Code CLI through the gateway and can keep a **Remote Control** session
  running as a background systemd service.
- **`claude-rc`** starts Remote Control in your terminal for one named Claude
  account: `claude-rc`, `claude-rc work`. `claude-rc --run` runs one unattended
  session from a prompt file, with Remote Control on, and reports its outcome in a
  result file and its exit code.
- **`claude_profiles.py`** builds named, colour-coded `.app` launchers or optional
  full runtime copies with separate Desktop account data and, by default,
  separate Claude Code configuration.

The default **launcher mode** opens the **same, untouched
`/Applications/Claude.app`**; reopening a launcher uses the current installed
version. Optional **copy mode** creates an independent, modified runtime app with
its own running Dock icon/name. Copies are locally ad-hoc signed, **not vendor
signed or notarized**, and need refreshing after the original is updated. Neither
mode modifies the original installation.

> **Thanks to [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI).** Its
> gateway and provider integrations make this workflow possible. Please visit
> the upstream project for proxy installation, supported providers,
> authentication, configuration, and troubleshooting.

This is an unofficial toolkit, not an Anthropic or CLIProxyAPI product. It does not
include Claude Desktop, Claude Code, CLIProxyAPI, provider credentials, or
subscription entitlements.

## Important limits up front

- Separate Desktop profiles mean separate browser data/cookie stores, **not
  separate macOS users or independently isolated Keychains**. Native services,
  hardware credentials, and browser-based SSO can remain shared.
- In default **launcher mode**, names and coloured icons identify the launcher
  apps in Finder and pinned shortcuts; the running vendor app retains its normal
  **Claude Dock/menu identity**. **Copy mode** changes the copied app's running
  Dock icon/name, without changing the original vendor bundle.
- Copy signing removes vendor-only team identity, protected Keychain access groups
  and app groups, while retaining ordinary runtime/JIT/capability entitlements.
  SSO, passkeys, hardware-key authentication and features needing those protected
  groups are **not guaranteed to work**. Copy mode is not a separate macOS user or
  an independent Keychain/security boundary. Copy builds refuse known device-managed
  Claude preference files rather than changing the bundle identity around them.
- The Desktop corporate-launcher hook deliberately withholds Desktop's own sign-in
  from the Code engine. Wrapped engines therefore use the **Claude Code login of
  their config directory** (`~/.claude` for normal Desktop, the profile's Code
  config for profile launchers). Sign it in with `claude auth login` (or
  `CLAUDE_CONFIG_DIR=<dir> claude auth login`); without it, Desktop Code sessions
  report that they are not logged in. The native launcher disables fast mode.
- Desktop does not allow Remote Control in sessions started by that hook. To use
  it, route Desktop [without the launcher](#remote-control-in-desktop).
- The normal Desktop model picker is unchanged. A gateway must accept/map the
  Claude model IDs and helper-model requests Desktop sends. Arbitrary models
  advertised by a gateway are not automatically added to Desktop's picker.
- Relocating Desktop's user-data directory disables its local-pairing feature in
  the examined build. SSH and cloud Code sessions are not configured here.
- Complete separate-account sign-in, native OAuth/deep-link callback routing,
  every provider/model feature, and updater-triggered profile relaunch have not
  been verified. Test your own accounts before relying on this setup.

## Requirements

For the CLI launcher:

- Python **3.10+** and a POSIX shell, on macOS or Linux.
- Claude Code installed and available as `claude` on `PATH`.
- A gateway implementing Anthropic's Messages API, including streaming and tool
  use. The Desktop preflight also requires `GET /v1/models`.
- For `start-cc.sh --rc=<account>`, install Node.js 18+ and OpenSSL with
  `req -addext` support on `PATH`. Sign in to a Remote Control eligible Claude
  account. No npm packages are required.

For `claude_code_proxy.py` on a Linux server:

- Python **3.10+**, and Claude Code installed as `claude` (or pass `--claude`).
- A systemd user session for the optional background Remote Control service.
- For Remote Control, a claude.ai account signed in to Claude Code on that server.

For Desktop proxy/profile tools:

- macOS and the normal Claude Desktop installation at `/Applications/Claude.app`.
- A Desktop build supporting `claudeCodeProcessWrapperEnabled` in first-party
  mode. The hook is present but **public-undocumented** in the examined builds;
  future updates can change it.
- Administrator access for the **optional Desktop proxy installer**. The profile
  builder runs as your normal user and needs write access to `/Applications`;
  use `--apps-dir "$HOME/Applications"` if that directory is not writable. Do not
  run the whole builder with `sudo`.
- Xcode or Xcode Command Line Tools for profile icon/launcher compilation:

  ```sh
  xcode-select --install
  xcrun --find swiftc
  ```

Python uses only the standard library. The launcher builder uses the system Swift,
AppKit, `iconutil`, and `codesign` tools. Generated wrappers and runtime copies are
locally ad-hoc signed; **the original Claude app is never re-signed**.

## 1. Set up your proxy and private configuration

Install and configure [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI)
(or another compatible gateway) first. Obtain its **client inference API key**.
A management/admin key is separate and is not required by these tools.

From your checkout:

```sh
mkdir -p "$HOME/.config/multi-claude"
chmod 700 "$HOME/.config/multi-claude"
cp config.example.json "$HOME/.config/multi-claude/config.json"
chmod 600 "$HOME/.config/multi-claude/config.json"
```

Edit that file with your gateway URL and actual client API key:

```json
{
  "gateway_urls": [
    "http://localhost:8317/"
  ],
  "gateway_token": "REPLACE_WITH_YOUR_GATEWAY_TOKEN"
}
```

The placeholder is intentionally rejected until replaced. Never commit your real
key. Prefer this outside-the-repository file for apps launched from Finder, which
normally do not inherit terminal exports.

Optional fallback gateways are listed after the primary:

```json
{
  "gateway_urls": [
    "https://primary.example.com/",
    "https://backup.example.com/"
  ],
  "gateway_token": "REPLACE_WITH_YOUR_GATEWAY_TOKEN"
}
```

Use gateways accepting the same API key. Selection tries credential-free TCP
connections in order, then uses the first reachable endpoint. This is **startup
reachability failover**, not mid-generation failover or a guarantee of switching
on HTTP authentication/model errors. If none is reachable, the wrapper fails;
it does not fall back to Anthropic inference.

Configuration precedence:

1. An explicit `--config /absolute/path/config.json` argument where supported.
2. `MULTI_CLAUDE_CONFIG`.
3. An ignored `config.local.json` next to the scripts, if present.
4. `~/.config/multi-claude/config.json`.

To keep the key out of the config file, point `gateway_token_file` at a file you
already keep secrets in, at any absolute path or a path starting with `~`. The
file is read as plain text and never sourced or run. On its own, the whole file is
the key. Add `gateway_token_key` when the file holds `KEY=value` lines, such as a
`.env` file; as when the file is sourced, the last line for that key wins, and an `export ` prefix or
surrounding quotes are allowed:

```json
{
  "gateway_urls": [
    "http://localhost:8317/"
  ],
  "gateway_token_file": "~/.config/multi-claude/secrets.env",
  "gateway_token_key": "GATEWAY_TOKEN"
}
```

To read the key from more than one place, list them in `gateway_token_sources`.
They are tried in order and the first one that has the key wins. An entry is
either a file, as above, or a KV v2 secret in OpenBao (or Vault). This setup
reads a local file first, which works offline, and asks OpenBao when the file is
missing or doesn't have the key:

```json
{
  "gateway_urls": [
    "http://localhost:8317/"
  ],
  "gateway_token_sources": [
    {"file": "~/.config/multi-claude/secrets.env", "key": "GATEWAY_TOKEN"},
    {"openbao": {"address": "https://openbao.example.com", "mount": "secret", "secret": "multi-claude/gateway"}}
  ]
}
```

An OpenBao entry reads the `value` field of `<mount>/<secret>`, the same as
`bao kv get -mount=secret -field=value multi-claude/gateway`; set `field` to read
another one. `BAO_ADDR` (or `VAULT_ADDR`) overrides `address`, and supplies it
when the entry leaves it out. It logs in one of two ways:

- **Your own login** (the default): `BAO_TOKEN`, then `VAULT_TOKEN`, then the file
  `bao login` saves (`~/.vault-token`, or name another with `token_file`).
  Desktop sessions don't see your shell's variables, so run
  `bao login -method=oidc` (or whichever method your server uses) and the saved
  token is read.
- **An AppRole**, for an unattended machine: add
  `"approle": {"file": "~/.config/multi-claude/secrets.env", "role_id_key": "ROLE_ID", "secret_id_key": "SECRET_ID"}`
  (and `"path"` if AppRole isn't mounted at `approle`). The role ID and secret
  ID are read from that `KEY=value` file and exchanged for a token at
  `auth/approle/login`.

Requests go straight to OpenBao, never through a proxy and never following a
redirect. Each source is read when a session starts. If none works, the error
lists why each one failed, without showing any values.

Set only one of `gateway_token`, `gateway_token_file` and
`gateway_token_sources`. Keep token files private (`chmod 600`).

`MULTI_CLAUDE_GATEWAY_URL` and `MULTI_CLAUDE_GATEWAY_TOKEN` override their JSON
values. `MULTI_CLAUDE_GATEWAY_TOKEN_FILE` and `MULTI_CLAUDE_GATEWAY_TOKEN_KEY` set
the token file and key the same way; `MULTI_CLAUDE_GATEWAY_TOKEN` wins over a token
file from either place, and either one replaces `gateway_token_sources`.
Environment-only configuration works for terminal use, but an installed
Desktop launcher should use a persistent private JSON file. Do not put credentials
in command-line arguments.

Remote gateways require HTTPS. Plain HTTP is accepted only for loopback addresses
or `.ts.net` hosts intended for an encrypted Tailscale network. Connect your VPN or
tailnet yourself; these tools do not log in to it or change its configuration.
Configuration is parsed as JSON, never sourced as shell code.

## 2. Use the Claude Code CLI

```sh
./start-cc.sh
./start-cc.sh /path/to/project --model claude-opus-5-5
./start-cc.sh --dir "/path/with spaces" --resume
./start-cc.sh --config /absolute/path/config.json mcp list
```

Claude runs on its own signed-in account, and only chat requests go to the gateway,
through a private local proxy (see [How traffic is routed](#how-traffic-is-routed)).
Because the API base URL stays `api.anthropic.com`, account features keep working:
Remote Control (`/remote-control`, `cc rc`), artifacts and the claude.ai login. The
gateway token is given to the proxy over a pipe, never in command-line arguments,
Claude's environment or committed settings. Claude flags and subcommands are
forwarded unchanged. Use a model your gateway actually serves.

The account must be signed in to Claude Code: run `claude auth login` once (for
another config directory, `CLAUDE_CONFIG_DIR=<dir> claude auth login`). A gateway
token alone is no longer enough. Inherited `ANTHROPIC_BASE_URL`,
`ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_API_KEY` are removed so they cannot replace
the account. With a non-Claude `--model` (for example `gpt-5.6-terra`), subagents
default to the same model and tool search is turned off; set those variables
yourself to override.

Your existing `CLAUDE_CONFIG_DIR` is retained. To choose a particular directory for
this standalone CLI wrapper, optionally add:

```json
"cli_config_dir": "/absolute/path/to/your/claude-config"
```

This option does not override the Desktop profile launchers' individual Code
config directories.

### Start a Remote Control server

```sh
./start-cc.sh --rc=work
./start-cc.sh -C /path/to/project --rc=default --name "My project"
```

If `cc` is your alias for this script, `cc --rc=work` advertises a persistent
`claude rc` server on the work account. Leave the terminal running to accept new
sessions. Chat uses the same configured CLIProxyAPI gateway as ordinary `cc`.

Put `--rc=<account>` after any directory or `--config` options and before Claude
options. Use `default` for `~/.claude`, or a name from `./claude-rc --list`.
Bare `--rc`, `--remote-control`, `rc` and `remote-control` are passed to Claude
unchanged and use the current account.

#### How traffic is routed

[Claude Code disables Remote Control with a custom API base URL](https://code.claude.com/docs/en/remote-control#requirements),
and treats the session as not signed in to claude.ai. `start-cc.sh` (every mode) and
the macOS Desktop wrapper use [Claude's HTTPS proxy settings](https://code.claude.com/docs/en/network-config)
instead, with one private proxy per session. This is an unofficial integration. Check your gateway logs for a
`POST /v1/messages` when you send a test message from the selected account.

- A private, authenticated loopback proxy handles HTTPS for this process and
  its children. It decrypts traffic for `api.anthropic.com` using a temporary
  single-host certificate trusted through `NODE_EXTRA_CA_CERTS`. It changes no
  system trust settings and does not log traffic. Other HTTPS hosts use encrypted
  tunnels.
- The proxy sends `/v1/messages` and `/v1/messages/count_tokens` to the gateway
  with the gateway token. Account authorization headers and cookies stay out of
  those requests. Gateway failures return an error without a direct retry.
- Registration, session events, and other API requests continue to Anthropic
  with the selected account. Remote Control still syncs messages with Claude.
- The gateway must be reachable at startup. Node.js 18+ and OpenSSL must be on
  `PATH` (for Desktop, on the `PATH` Desktop gives Code sessions). `--rc=<account>`
  cannot be combined with `remote_control.forward_proxy_url`. Avoid overriding the launcher's proxy or
  certificate settings in Claude settings or hooks. Routing depends on the
  CLI honoring those settings and using the listed endpoints.

The standalone `claude-rc work` command keeps its existing subscription routing.

## 3. Route normal Desktop's local Code sessions through the proxy

Run these commands **as your normal user**, from a checkout that will stay at its
current location:

```sh
python3 -I claude_code_proxy.py check
```

The check validates the app/configuration and authenticates a Models API request.
It does not generate inference or prove a live Desktop session is routed.

Finish active work and quit **all Claude Desktop instances**, then:

```sh
python3 -I claude_code_proxy.py install
```

The installer requests `sudo` only for the managed-policy step. Do not run the
whole installer as root. It:

1. Merges `processWrapper` into
   `/Library/Application Support/ClaudeCode/managed-settings.json`.
2. Creates/selects a minimal local configuration-library entry containing only
   `claudeCodeProcessWrapperEnabled: true`, under
   `~/Library/Application Support/Claude-3p/configLibrary/`.
3. Records enough state to remove its own changes safely.

Despite the `Claude-3p` directory name, the minimal entry has **no inference
provider** and keeps Desktop in normal first-party mode. Original configuration
entries remain intact. Existing managed wrappers, incompatible authentication
policy, device-managed deployments, and active local profiles with additional
settings are not silently overwritten.

The managed launcher declaration is **machine-wide**. This installer is intended
for a user-controlled Mac, not an unreviewed multi-user or corporate fleet rollout.
Consult your administrator if device policy already controls your installation.

Open Claude normally, sign in, and start a **new Code → Local** session. Desktop
launches its own selected Code executable through the wrapper; the wrapper never
substitutes an unrelated `claude` version from `PATH`. The engine keeps Desktop's
`api.anthropic.com` base URL and signs in with its config directory's Claude Code
login (see the limits above); only its chat requests go to the gateway, through a
private per-session proxy, so artifacts keep working. Remote Control does not (see
[below](#remote-control-in-desktop)). If Desktop selects a different API host, the
wrapper falls back to setting the gateway as the base URL. Chat and Cowork are not
routed by this hook. Desktop account switching does not switch the gateway key;
inference continues to use your configured gateway.

**Upgrading from a base-URL install:** quit all Claude instances, run `uninstall`
with the script that made the installation (`install` refuses to replace another
recorded installation), then `install` from this checkout. See also *Moving an
existing installation* below.

Check installed state:

```sh
python3 -I claude_code_proxy.py status
```

`status` verifies installed settings, not a particular completed request. To
verify actual routing, correlate a new local Code prompt with gateway request
logs, or inspect that engine's gateway environment and active network connection.
Do not publish keys, prompt bodies, or private request logs when sharing diagnostics.

To undo, quit all Claude instances and run:

```sh
python3 -I claude_code_proxy.py uninstall
```

Removal preserves unrelated policy edits and restores the prior profile selection
unless you changed it yourself. It refuses to delete edited/replaced profile
settings. Interrupted removals can be retried. If installation was interrupted,
run `uninstall` to recover its recorded changes before trying `install` again,
even if the configuration-library metadata was not created yet.

**Moving an existing installation:** uninstall using the script in its old
location before installing from a new checkout. Do not delete or move an installed
checkout, interpreter, or private config file while its launcher still refers to
those paths. Merely copying this repository does not replace an existing launcher.

### Remote Control in Desktop

Desktop refuses Remote Control in any Code session started through
`processWrapper`, whatever the wrapper does, with this message:

> Remote control isn't available in sessions that your organization's launcher
> starts.

To have both Remote Control and gateway chat, do not install the launcher. Point
Claude Code at a forward proxy that is always running instead. **This repository
does not include that proxy**: the one it starts lasts for a single session. Yours
must listen on loopback, send `POST /v1/messages*` for `api.anthropic.com` to your
gateway with the gateway key, and pass everything else to Anthropic unchanged.

1. Add the proxy to `env` in `settings.json` in **every** Claude Code config
   directory Desktop uses (`~/.claude`, and each profile's own Code config):

   ```json
   {
     "env": {
       "HTTPS_PROXY": "http://127.0.0.1:9801",
       "NO_PROXY": "localhost,127.0.0.1,::1",
       "NODE_EXTRA_CA_CERTS": "/absolute/path/to/your-proxy-ca.pem",
       "CLAUDE_CODE_GZIP_REQUEST_BODIES": "0"
     }
   }
   ```

2. If the launcher is installed, quit all Claude instances and run
   `python3 -I claude_code_proxy.py uninstall`. The launcher is machine-wide, so a
   profile without the settings above then sends its chat **directly to Anthropic**.
3. Start a **new** local Code session, turn on Remote Control, and check your proxy
   or gateway log for its `POST /v1/messages`. A session the launcher started keeps
   refusing Remote Control.

These settings also apply to `claude` in a terminal with the same config directory.
If the proxy is not running, those sessions cannot reach Claude.

Checked with Desktop 20.10192.0 on 2026-12-30: Remote Control connected in a new
session and its chat went to the gateway.

## 3b. Linux servers: the CLI and a background Remote Control session

There is no Claude Desktop on Linux, so `claude_code_proxy.py` drives the Claude
Code CLI instead. `check` skips the Desktop checks and tests only the gateway and
the Remote Control settings:

```sh
python3 -I claude_code_proxy.py check
```

Start a CLI session through the gateway. Put Claude's own arguments after `--`:

```sh
python3 -I claude_code_proxy.py run -- --model claude-opus-5-5
python3 -I claude_code_proxy.py run --dir /srv/project -- -p "summarise this repo"
```

`run` uses `claude` from `PATH`; pass `--claude /absolute/path/to/claude` to choose
another.

**Several Claude accounts.** Each Claude Code config directory is its own signed-in
account. Pick one per session with `--config-dir`, which sets `CLAUDE_CONFIG_DIR`
for that session, whether it uses the gateway or Remote Control:

```sh
python3 -I claude_code_proxy.py run --config-dir ~/.claude-work -- --model claude-opus-5-5
python3 -I claude_code_proxy.py run --config-dir ~/.claude-client -- rc
```

Without `--config-dir`, `run` keeps any `CLAUDE_CONFIG_DIR` you already exported,
then `remote_control.config_dir` for Remote Control sessions, then Claude Code's
default `~/.claude`.

### `claude-rc`: Remote Control for a named account

`claude-rc` is the short way to start Remote Control on one of several accounts.
It runs in the current terminal and folder, like `claude rc`, so start it inside
tmux to keep it open after you log out. Link it onto your `PATH` once, from a
checkout that stays put:

```sh
ln -s "$PWD/claude-rc" ~/.local/bin/claude-rc
```

Then:

```sh
claude-rc                      # default account (~/.claude)
claude-rc work                 # ~/.claude-work
claude-rc work --spawn worktree
claude-rc --list               # profiles, their accounts, and sign-in
claude-rc --list --json        # the same, for scripts
```

A profile is any `~/.claude-NAME` directory, plus `default` for `~/.claude`. To use
other directories, map names in the config file:

```json
"profiles": { "client": "~/accounts/client-claude" }
```

Everything after the profile name is passed to `claude remote-control`. The profile
always decides the account: an exported `CLAUDE_CONFIG_DIR` is ignored, and so are
gateway variables, because Remote Control cannot use a gateway. Inference goes
directly to Anthropic on that account, or through `remote_control.forward_proxy_url`
if you set one. The gateway settings in the config file are optional for
`claude-rc`. On Linux it stops with the exact sign-in command when a profile has no
saved sign-in, and notes when that account already has Remote Control running in
the same folder. On macOS the sign-in is in the Keychain, so it is not checked.

`claude-rc --list --json` prints one object per profile, in the same order as
`--list`:

```json
[
  {"name": "default", "config_dir": "/home/me/.claude", "email": "me@example.com", "signed_in": true},
  {"name": "wv-2", "config_dir": "/home/me/.claude-wv-2", "email": null, "signed_in": false}
]
```

`signed_in` is `true` when the profile has a saved sign-in, `false` when it has
none, and `null` on macOS, where the sign-in is in the Keychain and is not
checked. A saved sign-in can still be expired or refused; only a run finds that
out (exit code 4 below). `email` is `null` when Claude has not recorded one.

### `claude-rc --run`: one unattended session

`claude-rc --run` runs one Claude Code session for a named account without a
terminal: it reads the prompt from a file, turns Remote Control on so the session
can be opened live from claude.ai/code or the Claude app, ends when the prompt's
turn ends, and writes the outcome to a result file. It is meant for supervisors,
such as a worker that starts runs under systemd or in tmux.

```sh
claude-rc --run work --prompt-file task.md --result /tmp/run/result.json --dir ~/proj
claude-rc --run work --prompt-file task.md --result result.json --dir ~/proj \
  -- --permission-mode auto --max-turns 50
claude-rc --run work --model gpt-5.6-terra --prompt-file review.md --result result.json --dir ~/proj
```

| Option | Meaning |
| --- | --- |
| `PROFILE` | Required. The account, named as for `claude-rc`: `default` (`~/.claude`), `NAME` (`~/.claude-NAME`) or a configured profile. |
| `--prompt-file FILE` | Required. The prompt, as UTF-8 text. It is sent as the session's first message, unchanged. |
| `--result FILE` | Required. Where the result file goes: a file path in an existing folder you can write to. An existing file is replaced. |
| `--dir DIR`, `-C DIR` | The working folder. Default: the current folder. |
| `--model MODEL` | Run on the **gateway lane**: chat goes to the configured gateway with this model, through the same private proxy as `start-cc.sh --rc`. Remote Control stays on the account. Without `--model`, the account's subscription serves inference (directly, or through `remote_control.forward_proxy_url`). |
| `--config FILE` | The multi-claude config file. Default: the usual lookup. |
| `-- OPTIONS` | Everything after `--` goes to Claude, such as `--permission-mode`, `--allowedTools`, `--max-turns`, `--settings`, `--resume`. The options the run mode sets itself are refused: `-p`, `--print`, `--input-format`, `--output-format`, `--model`, `--remote-control`, `--rc`, `--bg`, `--background`, `--replay-user-messages`, `--sdk-url`. |

The session gets the profile's account and nothing of the caller's Claude
session: an exported `CLAUDE_CONFIG_DIR`, gateway variables and the variables a
running Claude session sets for its children (`CLAUDECODE`, `CLAUDE_CODE_SESSION_*`,
`CLAUDE_CODE_BRIDGE_*` and the like) are dropped. A run started from inside
another Claude session is still a new session of its own.

Nobody answers permission prompts in this mode. Claude denies a tool its settings
do not allow, so pass a permission mode or allowed tools after `--`.

**Output.** stdout carries Claude's own stream-json events, one JSON object per
line, unchanged, for a caller that wants to follow the run. Notices from
multi-claude go to stderr. Neither stream ever carries the gateway token.

**Exit codes.**

| Code | Status in the result file | Meaning |
| --- | --- | --- |
| `0` | `finished` | The prompt's turn ended normally. |
| `1` | `failed` | Anything else: Claude failed or stopped early (for example `--max-turns`), exited before the turn ended, could not be found, the gateway lane had no gateway, or the run was stopped by `SIGTERM`, `SIGINT` or `SIGHUP`. |
| `2` | none | The invocation was refused: a bad or missing option, an unknown profile, a missing or empty prompt file, a missing folder. Nothing ran and **no result file is written**. |
| `3` | `usage_limit` | The account (or, on the gateway lane, the gateway) refused for a usage or rate limit. Another account may still run it. |
| `4` | `not_signed_in` | The account cannot be used until someone acts on it: it has no saved sign-in (checked before Claude starts), its sign-in expired or was refused, or its subscription cannot use Claude Code. |

A limit or sign-in status is only ever given to a turn that failed; a finished
turn that mentions `/login` is still `finished`.

**Result file.** Written once, atomically (a temporary file renamed into place),
for every exit code except `2`. Read `status`; ignore fields you do not know, as
later versions may add some. Version `1`:

```json
{
  "version": 1,
  "status": "finished",
  "exit_code": 0,
  "profile": "work",
  "lane": "subscription",
  "model": "claude-opus-5-5",
  "directory": "/home/me/proj",
  "session_id": "00000000-0000-4000-8000-000000000000",
  "remote_control": {
    "enabled": true,
    "session_url": "https://claude.ai/code/session_EXAMPLE",
    "error": null
  },
  "final_message": "/home/me/proj",
  "error": null,
  "usage_limit_resets_at": null,
  "num_turns": 2,
  "started_at": "2026-12-19T06:31:47.773Z",
  "finished_at": "2026-12-19T06:32:03.318Z",
  "duration_ms": 15545,
  "api_duration_ms": 5706,
  "claude_exit_code": 0
}
```

| Field | Meaning |
| --- | --- |
| `status`, `exit_code` | As in the table above. |
| `profile`, `lane`, `directory` | What ran: the profile, `subscription` or `gateway`, and the working folder. |
| `model` | The model Claude reported for the session, else the `--model` asked for, else `null`. |
| `session_id` | Claude Code's session id, for `-- --resume <id>` in a later run; `null` if Claude never started. |
| `remote_control` | `enabled` and `session_url` (the claude.ai/code page of the live session) when Remote Control came on; otherwise `enabled: false` and `error` says why. A run whose Remote Control is refused still runs. |
| `final_message` | The text of the turn's final reply when it finished; otherwise `null`. |
| `error` | Why the run did not finish, in words; `null` when `finished`. |
| `usage_limit_resets_at` | For `usage_limit`, when the account's limit resets, if Claude said (ISO 8601); otherwise `null`. |
| `num_turns`, `api_duration_ms` | As Claude reported them for the turn; `null` if it never reported. |
| `started_at`, `finished_at`, `duration_ms` | Wall-clock times of the whole run, in UTC. |
| `claude_exit_code` | Claude's own exit code; `null` if it never started. |

**How it works.** Claude Code ignores `--remote-control` in print mode (checked
with Claude Code 2.1.353: the session runs, but never registers). So the run
starts `claude -p --input-format stream-json --output-format stream-json
--verbose`, sends the stream-json `initialize` and `remote_control`
(`enabled: true`) control requests, waits for their answers (60 seconds at most),
then sends the prompt as a user message. When the turn's `result` arrives it
closes Claude's input, so Claude exits, and allows it 30 seconds to do so. Claude
asks this mode nothing it can answer, so any control request Claude sends is
refused rather than left waiting. The `remote_control` request is not part of
Claude Code's documented options; re-check this mode after Claude Code updates.

The run ends with the prompt's turn. A message someone sends from the app while it
runs joins that session, but nothing is answered after the turn's result. There is
no time limit: a supervisor stops a run with `SIGTERM`, which is reported as
`failed`.

**Under systemd, with nobody attached: verified.** On hp-office (Ubuntu, Claude
Code 2.1.353), runs started as transient user services
(`systemd-run --user --wait`, stdout to a file, no terminal, nobody watching the
session in the app) ran to completion with Remote Control on, on 2026-12-19:

- a trivial prompt that ran one allowed Bash command: `finished` in 16 seconds;
- one that ran `sleep 120` first: `finished` in 2 minutes 14 seconds;
- the same trivial prompt on the gateway lane (`--model gpt-5.6-terra`):
  `finished` in 9 seconds.

A user service stops when its user's last session ends unless lingering is on
(`loginctl enable-linger <user>`), so a supervisor that must outlive logins needs
lingering, or a system service with `User=`.

### Background Remote Control service

To keep a Remote Control session available on the server, sign in once
interactively with the claude.ai account you want to use
(`CLAUDE_CONFIG_DIR=<dir> claude`, then `/login`). Then install a service for it:

```sh
python3 -I claude_code_proxy.py install --dir /srv/project
```

This writes `~/.config/systemd/user/claude-code-remote-control.service`, which runs
`claude_code_proxy.py run -- remote-control`, and then enables and starts it. It
restarts on failure and starts again at login. Arguments after `--` replace the
default `remote-control` and must still start a Remote Control session, for example
`install -- rc --name build-server`. The unit holds no credentials; it points at
your config file. Run `install` as the user whose accounts it should use; root is
fine on a single-user server.

**One service per account or project.** Give each service a `--name`. Each name is
a separate unit, `claude-code-remote-control-<name>.service`:

```sh
python3 -I claude_code_proxy.py install --name work --dir ~/src/app -- rc
python3 -I claude_code_proxy.py install --name client --config-dir ~/.claude-client --dir ~/src/client -- rc
```

If you exported `CLAUDE_CONFIG_DIR` when installing, the unit records it, because
systemd does not inherit your shell's environment. `install` warns when that
directory has no saved sign-in, or when another service already uses the same
account. Running `install` again with the same name replaces and restarts that
service.

To keep services running while you are logged out (no `sudo` needed as root):

```sh
sudo loginctl enable-linger "$USER"
```

Check every service (or one with `--name`), follow a log, or remove one:

```sh
python3 -I claude_code_proxy.py status
journalctl --user -u claude-code-remote-control-client.service -f
python3 -I claude_code_proxy.py uninstall --name client
```

`install` and `uninstall` refuse to touch a unit file of that name they did not
create. They work from non-interactive SSH sessions too: if `XDG_RUNTIME_DIR` is
missing, it is set to `/run/user/<uid>`. Without systemd, run
`claude_code_proxy.py run -- remote-control` under tmux or another supervisor
instead.

Starting a Remote Control *server* headlessly under systemd has not been verified on
every Claude Code version. Check the logs after installing. (For one unattended
session rather than a server, see [`claude-rc --run`](#claude-rc---run-one-unattended-session),
which has been verified under systemd.)

### Remote Control sessions

Claude Code allows Remote Control only when it talks to Anthropic's own API with a
signed-in claude.ai account, and turns it off when `ANTHROPIC_BASE_URL` points at a
gateway. So the Linux `run` command detects sessions started with
`--rc`, `--remote-control`, or the `remote-control` / `rc` subcommand, and start
them **without** the gateway URL and gateway key. A notice on stderr says where
that session's inference goes:

- **Directly to Anthropic** on the signed-in account, by default.
- **Through a forward proxy**, if you configure one. Inference then still reaches
  `api.anthropic.com` through your proxy. If a configured forward proxy is
  unreachable, the session is refused. It never falls back to direct inference.

All other sessions keep using the gateway. Optional settings:

```json
{
  "remote_control": {
    "config_dir": "~/.claude-remote",
    "forward_proxy_url": "http://127.0.0.1:9801",
    "forward_proxy_ca": "~/.config/multi-claude/forward-proxy-ca.pem"
  }
}
```

- `config_dir` sets `CLAUDE_CONFIG_DIR` for Remote Control sessions started by
  `run` or the service, so they can use a different signed-in account. The Desktop
  wrapper keeps Desktop's own config directory.
- `forward_proxy_url` follows the same rules as gateway URLs: HTTPS, or HTTP to
  loopback or a `.ts.net` host. Local hosts and your gateway hosts are added to
  `NO_PROXY`.
- `forward_proxy_ca` is passed as `NODE_EXTRA_CA_CERTS`, for a forward proxy that
  presents its own certificate.
- `"enabled": false` refuses Remote Control sessions instead.

These settings apply to the standalone subscription route. The
[`start-cc.sh --rc=<account>` launcher](#start-a-remote-control-server) manages
its own local HTTPS proxy for gateway chat.

## 4. Create multiple named Desktop profile apps

Create two independently configured profile apps (lightweight launcher mode by
default):

```sh
python3 -I claude_profiles.py create "Claude Work" --color blue
python3 -I claude_profiles.py create "Claude Personal" --color purple
```

They appear under:

```text
/Applications/
  Claude Work.app
  Claude Personal.app
```

Open them in Finder, pin their launcher shortcuts to the Dock, or use:

```sh
python3 -I claude_profiles.py launch "Claude Work"
python3 -I claude_profiles.py launch "Claude Personal"
python3 -I claude_profiles.py list
python3 -I claude_profiles.py status
```

Each starts with fresh account data; **sign in separately**. No existing cookies,
account tokens, or conversations are copied. Existing standard Claude accounts and
app data remain untouched. The profile names are labels you choose, not verified
account identities.

Available colours: `blue`, `purple`, `teal`, `green`, `red`, `orange`, `pink`,
`slate`, `black`, or a quoted hex value such as `--color '#1F8A70'`. Without
`--icon-svg`, the locally installed Claude icon is framed/badged with that colour.
No vendor icon assets are distributed in this repo.

### Optional full copies for distinct running Dock icons

Create a new profile with its own runtime copy:

```sh
python3 -I claude_profiles.py create "Claude Copy" --color teal --mode copy
```

Or **quit the selected profile**, then convert its existing launcher:

```sh
python3 -I claude_profiles.py set-icon "Claude Work" --mode copy
```

Conversion keeps the profile UUID, app path, account and Code config directories,
proxy opt-in, and existing icon/embedded SVG. It changes the generated app, not
those account stores. The copied bundle's metadata, icon and current Electron
helper bundle/executable names are adjusted to match its new `CFBundleName`, as
required for startup. The installed source app remains untouched. Successful CLI
builds refresh the generated app's Launch Services registration without restarting
Finder or the Dock.

To return to a lightweight launcher, quit that profile and run:

```sh
python3 -I claude_profiles.py set-icon "Claude Work" --mode launcher
```

Changing icons, converting or refreshing a profile is refused while it is running
if either its current or requested mode is `copy`; the tool does not stop it for
you. Copies have their own update/signing caveats; see **Updates** below.

### Recolour an SVG instead of adding a frame

Supply your own static, path-only SVG to change its background colour directly,
without an added frame, padding, or initials badge:

```sh
python3 -I claude_profiles.py create "Claude Purple" --color purple \
  --icon-svg /absolute/path/icon.svg
python3 -I claude_profiles.py create "Claude Black" --color black \
  --icon-svg /absolute/path/icon.svg
```

The first path's fill identifies the background. All paths with that same fill
are recoloured; other fills and path geometry stay unchanged. The icon is rendered
on a 1024-pixel square canvas, preserving the SVG viewBox aspect ratio. Input must
be UTF-8, at most 1 MiB, and contain only flat paths with explicit hex fills. Scripts,
styles, transforms, external resources and DTD/entity definitions are rejected.

Update an **existing** profile app's icon and optionally relocate it, without
recreating its profile or changing its mode, account data, Code config, or proxy
opt-in (quit a copy-mode profile first):

```sh
python3 -I claude_profiles.py set-icon "Claude Work" --color purple \
  --icon-svg /absolute/path/icon.svg --apps-dir /Applications
python3 -I claude_profiles.py set-icon "Claude Work" --color black
```

The second command reuses the sanitised SVG embedded in that app. Omitting
`--apps-dir` keeps its current location. An unrelated existing app at the target
path is never replaced. Re-add a pinned Dock shortcut if it still points to the old
location; macOS can temporarily cache the previous icon.

Use artwork you have permission to use. User-supplied SVGs are stored only in your
local generated app; they are not included in this repository. Confirm redistribution
rights before sharing generated apps or adding third-party artwork to a fork.

Default storage:

| Data | Location |
| --- | --- |
| Registry/build cache | `~/Library/Application Support/Claude-Profiles/` |
| Desktop account data | `<root>/<profile UUID>/` |
| Companion configuration | `<root>/<profile UUID>-3p/` |
| Separate Code config | `<root>/<profile UUID>-code/` |

Production Claude strips `CLAUDE_USER_DATA_DIR`. These launchers use the supported
Chromium **`--user-data-dir=<absolute path>`** argument instead, and set a distinct
`CLAUDE_CONFIG_DIR` for Code. Do not manually launch the bare source binary without
the profile argument and expect it to select the same account.

If the Desktop proxy is already installed, new profiles automatically receive a
fresh, minimal companion configuration-library opt-in for that same machine-level
launcher. They do not share browser auth stores or copy proxy credentials. Use
`--code-proxy on` to require an installed proxy, or `--code-proxy off` to omit this
local opt-in. Existing device policy always remains authoritative.

### Optional shared Code configuration

To keep Desktop accounts separate but share the usual `~/.claude` directory:

```sh
python3 -I claude_profiles.py create "Claude Shared Settings" \
  --color teal --shared-code-config
```

Sharing that directory shares **Code state, plugins, settings, and potentially
credentials**, not just harmless preferences. Separate Code configs are the safer
default. This choice does not copy or share Desktop's cookie jars.

### Updates

Keep the original `/Applications/Claude.app` installed and update it normally.
In **launcher mode**, reopening a profile uses the current installed version
without rebuilding its launcher or moving its account data. There is no guarantee
that every in-app updater restart preserves the profile argument; save your work
and reopen the named launcher if an updater restarts an unexpected profile.

**Copy-mode apps are independent snapshots.** After updating the original, quit
each copied profile and rebuild it from its current vendor source:

```sh
python3 -I claude_profiles.py refresh "Claude Work"
```

Refresh keeps the mode, app path, UUID, account/Code config directories, proxy
opt-in, and existing icon/embedded SVG, and records the newly copied source
version. **Do not use a copy's own in-app updater.** The runtime requests
`DISABLE_AUTOUPDATER=1`, but not every app build is guaranteed to honour it; this
is not an updater-isolation guarantee or a separate vendor-supported updater.
Refresh again from the original if the copy needs rebuilding/re-signing.

A custom source location can be selected at creation with `--source /path/Claude.app`;
refresh uses the source path already recorded for that profile.

### Remove a profile app without deleting account data

Quit the selected profile first, then:

```sh
python3 -I claude_profiles.py remove "Claude Work"
```

This removes its generated launcher or runtime-copy app and registry entry.
**Desktop account data and Code config are retained**, with paths printed for your
records. It does not terminate a running instance, remove live locks, delete
accounts, or purge history.

## Troubleshooting

- **The key works for models but logs return 401:** inference and management keys
  are different. Configure logging/admin access in CLIProxyAPI itself. This
  toolkit only needs the client inference key.
- **Desktop still uses a different launcher:** check `status`, then check the
  machine-managed settings. Uninstall an older installation with its original
  script instead of overwriting managed policy manually.
- **Remote Control "isn't available in sessions that your organization's launcher
  starts":** expected with the Desktop launcher installed. See
  [Remote Control in Desktop](#remote-control-in-desktop).
- **A named launcher shows Claude's usual Dock icon/name:** expected in default
  launcher mode. For a distinct running icon/name, quit that profile and use
  `set-icon "NAME" --mode copy`, accepting the signing/auth/update limits above.
  If a copy shows stale artwork, macOS may be caching its previous icon.
- **A login link opens another instance:** multiple instances still share the
  vendor's registered URL scheme. Complete sign-in/callback behavior is an
  acceptance test, not an established guarantee. Do not send authentication URLs
  or cookies to other profiles to work around it.
- **A profile has the wrong Code config:** Desktop can have its own stored config
  override. Check the profile's settings and `status`; shared-config mode is
  intentional only when explicitly selected.
- **No gateway is reachable:** connect the required network/VPN, check the URLs,
  and start the gateway. There is no automatic direct-inference fallback.

## Development and verification

```sh
python3 -I -B -m unittest discover -s tests -v
node --test tests/rc_gateway.test.cjs
sh -n start-cc.sh
```

Tests use temporary directories, fake credentials and mocked connectivity/exec.
`claude-rc --run` is tested end to end against a fake Claude that speaks stream-json.
They cover configuration validation, folder/argument handling, exact Desktop engine
forwarding, interrupted policy installation/removal, profile isolation, copy-mode
conversion/refresh, helper naming, entitlement filtering, signing order and safe
rollback. Copy builds/signing use synthetic fixtures and mocked native commands.
Tests do not log in to real accounts or make paid model requests.

Local native checks exercised launcher/icon compilation, generation of two
profile apps, simultaneous distinct-profile processes, the fresh welcome screen
and its Get started action, and verification that the original Claude signature
remained valid. Runtime-copy checks also exercised local signature verification,
the welcome screen and a distinct running Dock identity. These are startup checks,
not proof of completed account login, full Code startup inside every new account,
or a successful source/copy updater cycle; those have not been automated.

Examined Desktop builds: **3.1623.1** for the initial Code-only hook investigation
and **3.6556.2** for packaged profile behavior. Treat private/undocumented app
integration as version-sensitive and re-test after updates.

## License and acknowledgements

Toolkit source is [MIT licensed](LICENSE), copyright Webb Ventures. Claude and its
local icon belong to their respective owner; no vendor application code, scripts
or assets are redistributed here. Runtime copies are generated only from your
locally installed app.

Special thanks again to **[CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI)**
and its contributors for the proxy infrastructure and integrations that enable
these workflows. CLIProxyAPI is a separate project with its own license.
The [two Claude accounts on a Mac guide](https://melkon.tech/blog/two-claude-accounts-mac)
provided inspiration for the runtime-copy approach.
