# claude-codex-mcp

Lets Claude Code call OpenAI Codex as a tool: a reviewer for work Claude wrote, or a doer
for a well-scoped task while Claude coordinates. It is a small stdio MCP server
(`codex_mcp/server.py`, Python standard library only) that wraps `codex exec --json`, plus
an installer that checks everything and then registers it with Claude Code from a
gitignored config file. It can also offer Google's Antigravity CLI (`agy`, Gemini models) as
a second tool; see [The agy tool](#the-agy-tool).

## Quick start

You need:

- **Claude Code** (the `claude` CLI).
- **Codex CLI**, logged in: run `codex login` once. `make install` refuses to register
  the server while `codex login status` fails.
- **Python 3.** The server and installer use only the standard library.
- **git**, if you want `observed.files_changed` and `worktree: true` (both need a repo).
- No administrator-managed `managed-mcp.json` in the system Claude Code directory. When
  that file exists, it gives the administrator exclusive control of MCP servers:
  `claude mcp add` is refused, and user entries do not load.

Then, in a clone of this repo:

```sh
cp config.example.env config.env   # 1. set the two required values (see Config)
make verify                        # 2. tests + leak check; exit 0 expected
make routing                       # 3. add the rule that tells Claude when to use Codex
make install                       # 4. check everything, then register the "codex" server
make status                        # 5. exit 0: the entry and the rule match config.env
```

The two required values are the Python that runs the server (`CODEX_MCP_PYTHON`) and the
absolute path of `codex` (`CODEX_MCP_BIN`, from `command -v codex`). The server is gated
to the host you install on (`CODEX_MCP_HOST`, by default the output of `hostname`).

Then restart Claude Code: it reads MCP servers at start-up. In a new session, `/mcp`
lists `codex` as connected. The first call asks for permission like any other tool; you
can allow `mcp__codex__codex` there, or in the `permissions` of your Claude Code settings.

If a step fails, it says why on its last line (see [Exit codes](#exit-codes)), and
`make install` changes nothing until every check passes.

## Why a wrapper

Current Codex CLI builds have no built-in `codex mcp-server`, so this server runs one
`codex exec` turn per call and returns a JSON envelope. It holds Codex's answer next to
what was **observed**, so the caller checks Codex's claims instead of trusting them.

Runs are `--ephemeral`, because a stored Codex thread can time out on the shared
`~/.codex` thread lock. So each call is independent: put all the context in the prompt.
Codex's own `--worktree` needs a stored thread, so `worktree: true` makes a git worktree
here instead. The repo's git hooks do not run for it, `post-checkout` included.

## The tool

`codex(prompt, cwd, sandbox?, report?, worktree?, model?, allowed_roots?)`

| Argument | Meaning |
|---|---|
| `prompt` | Full instructions for Codex. |
| `cwd` | Absolute directory to run in. |
| `sandbox` | `read-only` or `workspace-write` (edits under `cwd`). `danger-full-access` is never offered. |
| `report` | `task` or `review`: Codex answers in the fixed JSON shape in `codex_mcp/reports.json`. |
| `worktree` | Run in a new worktree off `HEAD`, under `<git dir>/codex-worktrees/`, on branch `codex/<name>`. Uncommitted changes in the main tree are not in it. |
| `model` | Codex model override. |
| `allowed_roots` | Absolute paths a run may touch besides its working directory (the worktree, with `worktree: true`). They only feed `observed.scope_breach`; nothing is blocked. |

The result is one JSON object:

| Field | Meaning |
|---|---|
| `ok`, `error` | `ok` is false when Codex failed, timed out, gave no final message, or a requested report did not match its schema, and when a review is void (below); `error` says which. |
| `message`, `report` | Codex's final message, and the parsed report when one was asked for. |
| `observed.commands` | Every shell command Codex ran, with its exit code. |
| `observed.files_changed` | Files that differ in a git snapshot taken before and after the run. Codex edits through shell commands, which emit no file-change event, so the snapshot is the evidence. Outside a git repo this is `null` (unknown), never `[]`. |
| `observed.scope_breach` | One entry per observed command that names a path outside the roots, or under `~/.codex`, `~/.claude/plugins` or `~/.claude/skills` (reason `agent instruction cache`, flagged even inside a root). The roots are the working directory, the worktree's top when `worktree: true`, and `allowed_roots`. Each entry has `command`, `paths` and `reason`. Chains are split by the judge's own tokenizer. A glob is judged by its literal prefix. `[]` means every command was clean (see the table below); `null` means the judge itself failed (see `observed.scope_error`). It flags and does not block. |
| `observed.scope_unjudged` | Commands the judge could not prove clean, so unknown stays apart from clean. Anything outside the clean shapes below lands here, and a breach found in a recognised part of the same command is still reported in `scope_breach`. |
| `observed.scope_error` | The exception type when the judge crashed, else `null`. |
| `mismatch` | With `report: "task"`: files Codex claimed but did not change, and files it changed but did not claim. |
| `limited` | When Codex hit the ChatGPT usage limit: `until`, when Codex said it resets (local time, ISO 8601, or `null` when no time could be read), and `said`, its own words. `null` otherwise. |
| `worktree` | The worktree's path, branch and base commit, when one was made. |
| `run` | Exit code, sandbox, model, token usage and duration. `unparsed_lines` holds any Codex output line that was not a JSON event, so nothing is dropped unseen. |
| `log_error` | Why the run could not be logged, or `null`. |

**What `clean` means.** The judge calls a command clean only when it proved, from the text alone, that every file the command can touch is inside the roots. Anything it cannot prove is unjudged, and an extra unjudged is the price of never calling a command clean by mistake. These are the only shapes that can be clean:

| Shape | Clean when |
|---|---|
| `cat`, `wc`, `ls`, `du`, `head`, `tail`, `sort`, `uniq`, `diff`, `cmp`, `basename`, `dirname`, `realpath`, `readlink` | every option is on that program's own list (no option that writes, runs a program or reads a file named by an option, such as `sort -o`, `--compress-program`, `diff --no-index`) and every path is inside |
| `rg`, `grep`, `sed` | options on the list; `sed` with a plain `p`, `d`, `q`, `=` or `s///` script only |
| `find` | plain primaries only (no `-exec`, `-delete`, `-fprint`) and every start path inside |
| `git` | a read-only subcommand with listed options (`-C` path judged) |
| `echo`, `printf`, `true`, `false`, `:`, `pwd`, `date`, `sleep`, `tr`, `whoami`, `hostname`, `id`, `uname` | only the formatting options each lists (`date` takes `-u`, `-R`, `-I` and a `+FORMAT`, not `-d`, `-f`, `-r` or a time to set); a redirection target is judged like a path |
| `env`-free wrappers `sudo`, `time`, `timeout <duration>`, `nohup`, `command`, `exec`, `nice` | no option on the wrapper; the program inside is judged by its own row |
| `bash -c '<script>'` (and `sh`, `zsh`...) | the one literal script is itself clean |
| `cd <dir> && ...` | the cd is certain to have run for the commands in that chain; after the chain ends the directory is uncertain again, unless the cd went to where it already was |

Never clean: an assignment (`A=1 cmd`), `env`, `export`, `set`, `unset`, `alias`, `source`, `.`, `eval`, `pushd`, `popd`, `shopt`, `umask` and the other builtins that change the shell, any `CDPATH` in the text, a `cd` that may have failed, an interpreter or a shell run on a script file (`python3 x.py`, `bash x.sh`), any other program, a brace, `$`, backtick or odd `~` form, a glob before the last path part, a heredoc, a subshell, and a command holding `\r` or another control character besides tab and newline. A tokenizer of its own is used, and `#` starts a comment only at the start of a word, where an empty quote already counts as a start.

A lexical judge cannot see symlinks made after it ran, the agent's inherited environment (`CDPATH`, `PATH`, `GIT_*`, `POSIXLY_CORRECT`), startup files a login shell reads (`bash -l`), repository configuration, or what a program does on its own beyond its listed options. The judge is a visibility flag, not a boundary; an enforced allowlist is a separate piece of work.


The usual patterns:

- **Review:** `report: "review"`, `sandbox: "read-only"` where the sandbox can see `cwd`,
  else `workspace-write`. You get a verdict and findings, each with the evidence Codex says
  it used. The review is void (`ok` false) when the snapshot shows a file changed during
  it, or when it could write and the files changed are unknown (outside git). A reviewer
  that edits what it judges gives no verdict.
- **Task:** `worktree: true`, `report: "task"`. Check `observed` and `mismatch`, run the
  tests yourself, and review the diff in the worktree. Then merge or discard, and remove
  it (`git worktree remove <path>`, `git branch -D <branch>`). A worktree Codex ran in is
  not removed for you.
- **Usage limit:** a call that comes back with `limited` is parked, not failed. Wait until
  `limited.until` (a scheduled wake-up, not a polling loop) and send the same call again;
  when `until` is `null`, wait an hour and try again. When `until` is known, the server
  refuses every call made before it at once, with the same `limited`: Codex is not
  started, no worktree is made (one already made for a call in progress is removed), and
  nothing is logged. A `null` `until` sets no such gate. The gate is per server, so another
  Claude Code session finds the limit with one run of its own.

Before Codex starts, the server runs `codex sandbox` with the call's sandbox in the run
folder and asks a shell there where it starts. A sandbox that cannot see the folder starts
Codex in the home folder, with no error: the read-only sandbox, for one, mounts a private,
empty `/dev/shm`. When the shell does not start in the run folder, the call is refused
before Codex runs (no quota spent, nothing logged), and a worktree made for it is removed.
The check runs like Codex itself: a client that disconnects during it kills it, and the
worktree is removed then too. So is a worktree whose call ends any other way before Codex
starts: cancelled while waiting for a free slot, Codex failing to start, or a server error.
Once Codex has started, its worktree is kept even when the call fails, because it may hold
Codex's changes.

Codex's actions bypass Claude Code's hooks and permissions. Every run is therefore
appended to a JSONL log (mode 0600) with its host, directory, sandbox, outcome and error,
token usage and the start of its prompt. Spend is the owner's ChatGPT quota (notional, not
billed).

## The agy tool

`agy(prompt, cwd, sandbox?, report?, worktree?, model?, allowed_roots?)` runs one headless
turn of the Antigravity CLI. It takes the same arguments and returns the same envelope as
`codex`, and shares its timeout, slots, default sandbox, reports and log. To offer it:

1. Install `agy`, and sign in with `agy login` (`--no-browser` over SSH).
2. Set `AGY_MCP_BIN` and `AGY_MCP_MODEL` in `config.env` (`agy models` lists the models).
3. Run `make install` and restart Claude Code. The tool is `mcp__codex__agy`.

**Before company code goes to it:** on a personal Google account, with **Enable Telemetry** on,
Google may use what `agy` reads to improve its models, and people may review it. The choice is
saved with the account, not in a file, so neither the server nor the installer can check it.
Look in `agy`, under `/config`.

What differs from `codex`:

| | `agy` |
|---|---|
| `model` | Only `gemini-*`. `agy` also runs other vendors' models, and a reviewer from the author's own family is no second opinion. |
| `sandbox: "read-only"` | Reads files; no edits and no shell, so it cannot run tests. The shell goes too because `agy` uses `sed` where its edit tool is denied. |
| `sandbox: "workspace-write"` | Edits under `cwd`, and runs commands in `agy`'s terminal sandbox: no network, most of the home folder hidden, `.git` read-only for the shell and the edit tool, so it cannot commit. `/tmp` and some caches (pip, uv, go-build) stay writable, and changes there are not in `files_changed`. A run whose sandbox turns out to be off is an error; `agy` then denies its commands. |
| Refused folders | One with files that `agy` would run on the host, outside its sandbox: anything in `.agents` (or `.agent`, `_agents`, `_agent`) other than rules and skills, such as `hooks.json` and `mcp_config.json`, or a `.gemini/config.json`, from `cwd` up to the repo top. Also a repo that git and `agy` would see differently (a broken `.git`, or a `core.worktree` pointing elsewhere). `workspace-write` is refused in more places, see below. |
| `observed.commands` | `exit_code` is `null` when `agy` did not say. Work done by subagents may not be listed; `files_changed` still shows what it changed. |
| `observed.tool_errors` | Tool calls that failed or were denied. `agy` ends such a run as a success, so `ok` can be true with entries here. `null` for `codex`, which does not report them. |
| `observed.host_config` | Files of the refused kind that are there after the run, ignored ones included, and a `.git` the run made in `cwd`. They were not there at the start, so the run (or another writer in a shared tree) made them; check them before you merge. A `workspace-write` review that leaves any is void. `null` when unknown, and for `codex`. |
| `limited` | Read from `agy usage --json` after a failed run, with the reset time of the last used-up Gemini quota. If the quota cannot be read, `error` says so. Its gate is separate from Codex's. |
| `run.cleanup_error` | `agy` saves every conversation. The server deletes its own afterwards; this says why it could not, else `null`. `agy`'s own delete leaves a short transcript under `~/.gemini/antigravity-cli/brain/`. |
| Branch, spend | Worktrees are on `agy/<name>` under `agy-worktrees`. Spend is the owner's Antigravity plan quota (notional); paid overage credits are switched off for every run. |

**Where it may edit.** Git runs programs that a repo's config names, and you and the server run
git in the folder after `agy` has edited it. So `workspace-write` needs a git repo whose git
data `agy` cannot reach. It is refused:

- outside a git repo, where a run could make one of its own;
- when the folder, the repo or its git data is under `/tmp` or `/dev/shm`
  (`AGY_MCP_REFUSED_ROOTS`): `agy`'s edit tool may write anywhere under `/tmp`, and its shell
  cannot start under `/dev/shm`;
- when the git data lies among the repo's files, other than in `.git`;
- in a repo with submodules, because `git status` goes into each one with that one's config;
- when the repo's own git config includes any other file, or any git config in use sets a filter
  other than git-lfs's, or a git-lfs setting that can name a program, because `git status`
  runs these. Includes in your global config are fine
  unless they, or that config itself, lie in the repo or under the folders above.

This covers the git commands the server runs itself; they also run no hooks. Your own `git commit`
still runs hooks kept among the repo's files (`core.hooksPath`, as husky sets it), which `agy` may
edit like any other file: look at `files_changed` first.

A run can still make a new repo in a subfolder. It shows in `files_changed` as that folder (not
when the repo ignores it), or in `observed.host_config` when it is `cwd` itself. Do not run git
inside it before you have read its `.git/config`. For that reason `agy` refuses to run, also
read-only, in any repo that lies inside another one; worktrees and submodules of the outer repo are
not refused for that. The `codex` tool has no such check.

The folder's config is checked just before `agy` starts, so a run that waited for a slot does not
start on what the one before it left. Calls that run at the same time in one shared tree can still
slip past that check; give each its own with `worktree: true`.

The server sets every `agy` setting that decides what a run may do, so your own
`settings.json` cannot widen it. Your own global hooks and MCP servers (`~/.gemini/config`)
still load. `agy`'s self-update is off during these runs; update it yourself with `agy update`.

## The routing rule

Registering the tool does not tell Claude when to use it. `codex_mcp/routing.md` holds
that rule: which work goes to the Claude tiers, when Codex reviews or does, what it must
not touch, and how its spend is reported. `make routing` copies it into your Claude
instructions file (`CLAUDE_MD`) between two marker comments, adding it once or replacing
an older copy in place, and leaves the rest of the file alone. Edit `routing.md`, not the
copy: `make install` and `make status` fail while the copy is missing or differs, and
show the rule. `make uninstall` removes the copy.

## What `make install` does

Before it changes anything, it checks, and lists every problem in one run:

- `config.env` is complete and valid, and `CODEX_MCP_HOST` is this host.
- `codex login status` succeeds, and `agy login --status` when `AGY_MCP_BIN` is set.
- The routing rule is present and current.
- The server starts with exactly the command and environment that would be registered,
  and lists its `codex` tool (and `agy`, when set).

Only then does it create the log directory (mode 0700) and register the user-scope entry
through `claude mcp add-json`, so Claude Code stays the only writer of its own config. If
the entry already matches, it changes nothing. If it differs, it replaces it and reads it
back to confirm. `make uninstall` removes the entry and the routing rule.

The user-scope entry lives in `~/.claude.json`. When that file is shared across hosts
(for example, a networked home directory), `CODEX_MCP_HOST` makes the server refuse to
start anywhere else, so on other hosts `/mcp` shows it as failed, by design.

## Config

`config.env` holds one `KEY=VALUE` per line. `~` is expanded in paths. Unknown keys, empty
required keys and bad values are all reported in one run, with exit code 3, before
anything is changed. Each optional key that is left out prints a `[using default]` line.

| Key | Required | Default | Used by | Meaning |
|---|---|---|---|---|
| `CODEX_MCP_PYTHON` | yes | | make, installer | Python 3 that runs the server and the tools. |
| `CODEX_MCP_BIN` | yes | | server | The `codex` executable. Its directory also goes first on `PATH`, so Codex finds its `node`. |
| `CODEX_MCP_HOST` | no | `$(hostname)` | server | The only host name the server starts on. Left out, it is the host `make install` runs on, so the gate is always on. |
| `CODEX_MCP_DEFAULT_SANDBOX` | no | `read-only` | server | The sandbox used when a call does not choose one. |
| `CODEX_MCP_TIMEOUT` | no | `1800` | server | Seconds per call. After that, Codex's process group is killed. |
| `CODEX_MCP_MAX_PARALLEL` | no | `none` | server | Codex runs at once, or `none` for no limit. Past a limit, further calls wait. The limit is per server, and each Claude Code session starts its own. |
| `CODEX_MCP_LOG` | no | `~/.local/state/codex-mcp/runs.jsonl` | server | The run log. |
| `AGY_MCP_BIN` | no | | server | The `agy` executable. Left empty, the `agy` tool is not offered. |
| `AGY_MCP_MODEL` | no | | server | The model `agy` runs when a call names none, a `gemini-*` one. Needed with `AGY_MCP_BIN`. |
| `CLAUDE_BIN` | no | `claude` | installer | The Claude Code CLI. |
| `CLAUDE_CONFIG` | no | `~/.claude.json` | installer | Where Claude Code keeps user-scope MCP entries. It is read to compare against, and never written. |
| `CLAUDE_MD` | no | `~/.claude/CLAUDE.md` | installer | The instructions file that `make routing` adds the routing rule to. |
| `LEAKCHECK_WORDS` | no | | leak check | Comma-separated words that must never be committed. |

The server also reads `CODEX_MCP_REPORTS` (the report schemas; by default `reports.json`
beside it), `CODEX_MCP_LIMITS` (by default `limits.json` beside it) and
`AGY_MCP_REFUSED_ROOTS` (folders, separated by `:`, under which `agy` may not edit; by default
`/dev/shm:/tmp`). The installer sets none of them. `limits.json` says how Codex words the usage limit, which it gives only as free
text: `match` finds the message, `reset_at` captures the reset time (one group) and
`reset_format` reads it with `strptime`. Codex gives a clock time with no date, so a time
already past today means tomorrow, and a time the clock skips or repeats on a clock change
is read as its later moment, so the gate never opens early. When Codex changes its
wording, edit this file; a file that does not load, a `reset_at` without exactly one
group, or a `reset_format` that cannot read back an hour and minute stops the server
starting.

## Leak check

`make leakcheck` (part of `make verify`) fails if any file git would commit contains a
`config.env` path or host, the home directory, this host's name or domain, or a
`LEAKCHECK_WORDS` entry. Gitignored files are skipped. A check over zero files fails,
because it proves nothing. A value it cannot search for safely (a bare name such as
`codex`, which would match ordinary text) is named on a `not searching for` line rather
than skipped silently. Without a `config.env` (as in CI), it checks the home directory and
host name only.

## Exit codes

Both programs end with one line, `exit: <code> <name> - <reason>`: the installer on
stdout, the server on stderr (stdout carries the MCP protocol). An unexpected error ends
with that line too, not a traceback.

| Code | Name | Installer (`tools/install.py`) | Server (`codex_mcp/server.py`) |
|---|---|---|---|
| 0 | OK | Done, or nothing needed doing. | Claude Code closed its stdin with no call running. |
| 1 | FAILED | The `claude` CLI failed, a read-back did not match, the entry or routing rule is missing or has drifted (`status`), a leak was found, or an unexpected error. | Claude Code closed its stdin while calls were running: each running Codex is killed and logged as cancelled, a queued call never starts, and the exit line counts them. Or an unexpected error. |
| 2 | USAGE | Unknown command or option. | |
| 3 | CONFIG | `config.env` is missing, unreadable or invalid, or a preflight check failed; nothing was changed. | A setting is invalid, or this is not `CODEX_MCP_HOST`. |

A failed Codex run is not a server failure: the call returns `ok: false` with the reason,
and the server keeps serving.

## Tests

`make test` runs the suites against a fake `codex`, `agy` and `claude` in throwaway
directories under `/dev/shm`. They never touch the real Claude config, the real agents or
their quota.
`tests/test_docs.py` checks this README against the code: the config table, the exit
codes and the make targets.

## License

MIT. See `LICENSE`.
