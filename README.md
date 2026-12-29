# mcp-keylocker

Move your MCP API keys out of plain text configs and into your computer's
keychain, for local and remote servers, then find the copies left behind.

```
$ mcp-keylocker move
/home/me/.cursor/mcp.json
  github: filled in when the server starts
    env GITHUB_PERSONAL_ACCESS_TOKEN  ghp_... (40 characters)  ->  github/GITHUB_PERSONAL_ACCESS_TOKEN
  search: a local bridge adds the header
    header Authorization  (26 characters)  ->  search/Authorization
Move these into the Secret Service keyring? [y/N] y
[moved] 2 keys out of /home/me/.cursor/mcp.json

Plain text copies of these keys are also in:
  /home/me/.cursor/mcp.json.bak
    copy of a config: github/GITHUB_PERSONAL_ACCESS_TOKEN, search/Authorization
  /home/me/.zsh_history
    shell history: github/GITHUB_PERSONAL_ACCESS_TOKEN x2

Restart the apps that use these configs. Then clean the copies with: mcp-keylocker copies --clean
```

## The problem

Most MCP setup guides tell you to paste an API key into a JSON file. From
there it gets committed, synced, backed up and read by whatever else runs on
your computer.

Good tools already move the keys of **local** servers into the keychain
([compared below](#compared-with)). Two things stay open:

- **Remote servers.** Their key goes in an HTTP header that the app itself
  sends, so a launcher can't fill it in. Claude Code can ask a command for
  headers. Cursor can't: in October 2026 its staff wrote that there is no
  equivalent yet, and that
  [a local stdio proxy is the most reliable option](https://forum.cursor.com/t/remote-mcp-servers-run-a-command-to-get-auth-headers-like-claude-code-s-headershelper/176476)
  for now. This tool has one built in.
- **Copies.** Moving a key out of one file doesn't remove it from the others.
  One developer who searched a laptop in November 2026 found
  [179 real keys in 1,338 copies](https://dev.to/ksmelnad/i-scanned-my-laptop-for-api-keys-115-of-them-were-in-claude-codes-transcripts-365g),
  and 115 of the keys were in Claude Code's saved sessions. Some key movers
  add a copy of their own, by saving the old config as a plain text backup.

## What it does

1. **Finds the keys** in every MCP config on the computer: in `env`, in
   arguments, in headers and inside URLs.
2. **Stores each one in the system keychain** and reads it back before it
   touches the config. No plain text backup is made. `restore` rebuilds the
   old config from the keychain instead.
3. **Changes only the entries with keys.** Comments, order and layout stay,
   in JSON, JSON with comments, and Codex's TOML.
4. **Bridges remote servers.** The app starts a small local process that
   passes messages to the remote server and adds the key. In Claude Code
   configs it uses Claude Code's own `headersHelper`, so nothing extra runs.
5. **Searches for the same keys elsewhere**: config backups, Claude Code and
   Codex sessions, shell history, editor history, app logs, and the git
   history of the config. It looks for the exact value, so there are no false
   alarms. `copies --clean` replaces them with a marker where that's safe.
6. **Ties each key to its place.** A reference is only a name, so a config
   from someone else's repo could name your key and send it to their server.
   A key moved from `https://api.example.com` is only ever sent to
   `https://api.example.com`.

It has no dependencies: it talks to the macOS Keychain, Windows Credential
Manager, or the Linux Secret Service (GNOME Keyring, KWallet) directly. Keys
are never put on a command line, and there's no fallback to a file.

## Install

```sh
uv tool install git+https://github.com/mahabub407/mcp-keylocker
```

or `pipx install git+https://github.com/mahabub407/mcp-keylocker`. Python 3.9
or newer; Codex configs need 3.11. On Linux you also need `secret-tool`
(`sudo apt install libsecret-tools`, or `sudo dnf install libsecret`).

Don't run it through `uvx`: your configs will point at the installed copy.

## Use

Close the apps first, because some of them rewrite their config while they run.

```sh
mcp-keylocker scan              # what's in plain text now? changes nothing
mcp-keylocker move --dry-run    # what would change?
mcp-keylocker move              # do it; asks first
mcp-keylocker copies --clean    # clean the copies that move listed
```

| Command | What it does |
|---|---|
| `scan [config]` | Lists keys in plain text, without showing them. Exits 1 if there are any, so it works in CI. `--json` for scripts. |
| `move [config]` | Moves them. `-s NAME` for one server, `--also NAME` for a variable or header that `scan` missed. |
| `status [config]` | Shows each server and checks that its keys are there. Also notices when an app put a key back. |
| `copies` | Lists other plain text copies of the moved keys. `--clean` replaces them, `--in PATH` searches one more folder. |
| `restore [config]` | Puts the configs back as they were, keys included. |
| `set NAME` | Stores or replaces a key. It asks for the value, or reads it from standard input. |
| `allow NAME --for WHO` | Lets one more place use a key: `local`, or a server's address. |
| `list`, `forget NAME` | Shows the stored names, never values; removes one. |

With no config given, commands use every config they find in the usual places
and in the current folder.

**If a key was in git, a chat log or a synced folder, get a new one.** Cleaning
a file doesn't take back what was already read. `mcp-keylocker set NAME` stores
the new key, and every config that uses the name gets it. The bridge picks it
up without a restart.

## What a config looks like afterwards

```jsonc
// a local server
"github": {
  "command": "/home/me/.local/bin/mcp-keylocker",
  "args": ["run", "--", "npx", "-y", "@modelcontextprotocol/server-github"],
  "env": { "GITHUB_PERSONAL_ACCESS_TOKEN": "{{keychain:github/GITHUB_PERSONAL_ACCESS_TOKEN}}" }
}
// a remote server in Cursor, VS Code, Windsurf, Gemini CLI, Codex, ...
"search": {
  "command": "/home/me/.local/bin/mcp-keylocker",
  "args": ["bridge", "https://mcp.example.com/mcp", "--header", "Authorization: Bearer {{keychain:search/Authorization}}"]
}
// a remote server in Claude Code
"search": {
  "type": "http",
  "url": "https://mcp.example.com/mcp",
  "headersHelper": "/home/me/.local/bin/mcp-keylocker headers Authorization=Bearer+@search/Authorization@"
}
```

Project configs (`.mcp.json`, `.cursor/mcp.json`, ...) get the bare command
name, so you can commit them. A teammate who opens the project is told which
`mcp-keylocker set` command to run once. Claude Code runs a project's
`headersHelper` only after you trust the folder. If other apps read the same
`.mcp.json`, use `move --bridge`.

## Supported apps

| App | Config |
|---|---|
| Claude Desktop | `claude_desktop_config.json` |
| Claude Code | `~/.claude.json` (user and per-project servers), `.mcp.json` |
| Cursor | `~/.cursor/mcp.json`, `.cursor/mcp.json` |
| VS Code, Cline | user and workspace `mcp.json`, `settings.json`, `cline_mcp_settings.json` |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` |
| Gemini CLI | `~/.gemini/settings.json`, `.gemini/settings.json` |
| Codex | `~/.codex/config.toml`, `.codex/config.toml` |
| Kiro, Zed | their `mcp.json` and `settings.json` |

Any other file with `mcpServers`, `servers` or `context_servers` works if you
pass its path.

The bridge speaks Streamable HTTP in the 2026-07-28 protocol and in the older
ones with sessions, and the earlier HTTP+SSE transport. It never follows a
redirect to another host with your key.

## Tested

On Linux, with GNOME Keyring and made-up keys, on 29 December 2026:

| What | Result |
|---|---|
| Claude Code 2.1.358, remote server through `headersHelper` | `claude mcp list` says Connected, before and after the move |
| Official Python SDK 2.4.1 as client and server, through the bridge | works with protocols 2026-07-28 and 2025-11-25, including progress and parallel calls |
| `mcp-remote` with `--header`, through `run` | works, and the key leaves the process list, where three processes showed it before |
| `@modelcontextprotocol/server-github` through `npx` | starts, 26 tools |
| Servers locked with [mcp-deepfreeze](https://github.com/mahabub407/mcp-deepfreeze) | start from the locked copy; see Limits |

CI also runs the test suite on macOS and Windows, against the real Keychain and
Credential Manager. The desktop apps themselves (Cursor, Claude Desktop,
VS Code and the rest) weren't run: their configs were read and rewritten, and
the results started the way those apps start a server.

## Compared with

From each project's own page on 29 December 2026:

| | Local servers | Remote servers' headers | Old config afterwards | Looks for other copies |
|---|---|---|---|---|
| **mcp-keylocker** | yes | every supported app | no backup; `restore` rebuilds it | yes |
| [mcp-keyring](https://pypi.org/project/mcp-keyring/) 0.3.0 | yes, 10 apps, also `.env` files | reported, not moved | plain text `.bak`, to delete by hand | no |
| [thurin](https://github.com/jitunicornfx/thurin) | yes, Claude Code and Claude Desktop | Claude Code only | plain text backup until you delete it | its own backups |
| [mcp-secrets](https://github.com/omlahore/mcp-secrets) | yes, 5 apps | not mentioned | backup made first | not mentioned |
| [agent-guard](https://github.com/LostBee/agent-guard) | swaps keys for environment variables | same | backup with tight permissions | finds keys by pattern, also in git and shell history |

If all your servers are local, mcp-keyring is a good choice too. Gateways such
as [toolport](https://github.com/btsouth/toolport) also keep keys in the
keychain, if you want all your servers behind one app.

## Limits

- **It protects files, not a computer that's already taken over.** A program
  running as you can ask the keychain too, and the server still gets its key.
- **Some servers only take a key as an argument.** Other programs can see it
  in the process list while the server runs. `move` says so when that's the
  case. For `docker -e` and `mcp-remote --header` the key is passed another
  way and stays hidden.
- **Files that may be in use are only reported**, such as `.zshrc`, `.env`,
  `~/.codex/auth.json` and databases. Files outside the usual places need `--in`.
- **macOS may ask once** whether Python may read the key. Choose Always Allow,
  and expect the question again after a Python upgrade.
- **Linux without a desktop session** has no unlocked keyring, so servers stop
  with a message instead of starting without a key.
- **mcp-deepfreeze:** lock first, then move the keys. Its `verify` then reports
  the server as changed, because the config starts mcp-keylocker first.
- Servers that use OAuth sign-in have no key in the config, so there's nothing
  to move. WebSocket servers are only supported in Claude Code.

## Development

```sh
python -m pip install pytest
python -m pytest -q
MCP_KEYLOCKER_REAL_KEYCHAIN=1 python -m pytest -q tests/test_keychain.py   # this computer's keychain
python -m pip install mcp uvicorn
MCP_KEYLOCKER_NETWORK=1 python -m pytest -q tests/test_real.py             # real servers, needs Node.js
```

| File | Job |
|---|---|
| `detect.py` | decides what is a key |
| `textedit.py`, `config.py` | read and edit configs without disturbing the rest |
| `keychain.py` | macOS, Windows and Linux keychains |
| `engine.py`, `state.py` | plan a move, undo one, remember who may use a key |
| `launch.py`, `bridge.py` | start local servers, connect to remote ones |
| `copies.py` | find and clean other copies |

## License

MIT
