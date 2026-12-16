"""Codex as an MCP tool for Claude Code.

Codex 0.166 dropped its built-in `codex mcp-server`, so this is a small stdio MCP
server that wraps `codex exec --json`. One tool, `codex`: give it a prompt and a
working directory, it runs one Codex turn there and returns a JSON envelope with
Codex's answer next to what was observed (commands run, files changed), so the
caller checks Codex's claims instead of trusting them.

Why it is built this way:
- Runs are `--ephemeral`. The shared ~/.codex thread store is locked by the Codex
  app-server daemon and a non-ephemeral `codex exec` times out on that lock, so
  there is no multi-turn reply, and Codex's own `--worktree` (which needs a stored
  thread) is unusable. `worktree: true` makes a git worktree here instead.
- Files changed come from a git snapshot before and after the run, not from Codex
  events: Codex edits through shell commands, which emit no file-change event.
  Outside a git repo the list is null (unknown), never empty.
- `report` makes Codex answer in a fixed JSON shape (reports.json, via
  --output-schema); for a task report the claimed files are diffed against the
  observed ones.
- Codex's actions bypass Claude Code's hooks, so every run is logged to a 0600
  JSONL file (spend is ChatGPT quota, i.e. notional, not billed).
- No MCP SDK: the stdio protocol is a few newline-delimited JSON-RPC methods.

Config (environment, set in the MCP entry):
    CODEX_MCP_BIN              codex executable (its dir also goes first on PATH, for node)
    CODEX_MCP_HOST             if set, refuse to start on any other host (home is NFS-shared)
    CODEX_MCP_DEFAULT_SANDBOX  read-only | workspace-write  (default read-only)
    CODEX_MCP_TIMEOUT          seconds per call (default 1800)
    CODEX_MCP_MAX_PARALLEL     concurrent Codex runs, or none for no limit (default none);
                               past a limit, further calls wait
    CODEX_MCP_REPORTS          report schemas (default reports.json beside this file)
    CODEX_MCP_LIMITS           how Codex words its usage limit and reset time
                               (default limits.json beside this file)
    CODEX_MCP_LOG              run log (default ~/.local/state/codex-mcp/runs.jsonl;
                               its directory must exist - `make install` makes it)
    AGY_MCP_BIN                agy executable; the agy tool is offered only when this is set
    AGY_MCP_MODEL              the gemini-* model agy runs (needed with AGY_MCP_BIN)
    AGY_MCP_REFUSED_ROOTS      folders under which agy may not run with workspace-write,
                               separated by : (default /dev/shm:/tmp; agy.py says why)

The second tool, `agy`, runs the Antigravity CLI the same way (agy.py); the timeout, the
slots, the default sandbox, the reports and the log are shared.

Exit codes: 0 OK (stdin closed, no call running), 1 FAILED (internal error, or stdin closed
while calls ran: they are cancelled, logged and counted), 3 CONFIG (a setting is wrong;
every problem is listed). The last line on stderr is always `exit: <code> <name> - <reason>`.
"""

import datetime
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:  # it is there when run as a script, not when loaded as a module
    sys.path.insert(0, HERE)
import agy  # noqa: E402

NO_LIMIT = "none"  # the CODEX_MCP_MAX_PARALLEL value that sets no limit
SANDBOXES = ("read-only", "workspace-write")  # danger-full-access is never offered

DEFAULTS = {
    "CODEX_MCP_BIN": "codex",
    "CODEX_MCP_DEFAULT_SANDBOX": "read-only",
    "CODEX_MCP_TIMEOUT": "1800",
    "CODEX_MCP_MAX_PARALLEL": NO_LIMIT,
    "CODEX_MCP_REPORTS": os.path.join(HERE, "reports.json"),
    "CODEX_MCP_LIMITS": os.path.join(HERE, "limits.json"),
    "CODEX_MCP_LOG": os.path.expanduser("~/.local/state/codex-mcp/runs.jsonl"),
    "AGY_MCP_BIN": "",
    "AGY_MCP_MODEL": "",
    "AGY_MCP_REFUSED_ROOTS": os.pathsep.join(("/dev/shm", "/tmp")),
}

def setting(key):
    return os.environ.get(key) or DEFAULTS[key]

EXIT_NAMES = {0: "OK", 1: "FAILED", 3: "CONFIG"}

CODEX_BIN = setting("CODEX_MCP_BIN")
DEFAULT_SANDBOX = setting("CODEX_MCP_DEFAULT_SANDBOX")
REPORTS_PATH = setting("CODEX_MCP_REPORTS")
LIMITS_PATH = setting("CODEX_MCP_LIMITS")
LOG_PATH = setting("CODEX_MCP_LOG")
AGY_BIN = setting("AGY_MCP_BIN")  # empty: the agy tool is not offered
AGY_MODEL = setting("AGY_MCP_MODEL")
AGY_REFUSED_ROOTS = [p for p in setting("AGY_MCP_REFUSED_ROOTS").split(os.pathsep) if p]
LFS_FILTERS = ("git-lfs clean -- %f", "git-lfs smudge -- %f", "git-lfs smudge --skip -- %f",
               "git-lfs filter-process", "git-lfs filter-process --skip")
LFS_KEYS = (".repositoryformatversion", ".url", ".pushurl", ".access", ".locksverify")
AGY_HELPER_TIMEOUT = 30  # seconds for agy's own short commands: login, usage, conversations
TIMEOUT = None  # seconds; set and checked in configure()
SLOTS = None    # CODEX_MCP_MAX_PARALLEL: a semaphore, or a no-op for none; set in configure()

REPORTS = {}  # kind -> JSON schema, loaded in main()
LIMITS = {}   # match, reset_at (compiled) and reset_format, loaded in configure()
# After Codex says the usage limit resets at a known time, calls before then are refused
# without starting it: LIMITED is what that run reported, LIMITED_UNTIL its reset.
LIMITED, LIMITED_UNTIL = None, None
_limit_lock = threading.Lock()
_out_lock = threading.Lock()
_log_lock = threading.Lock()

# When stdin closes, calls still in flight are cancelled, not dropped: each running codex
# is killed, logged as cancelled, and counted in the exit line.
CANCEL_GRACE = 10       # seconds to wait for cancelled calls to log themselves
CANCEL = threading.Event()
_calls = set()          # tools/call threads not yet finished
_running = {}           # pid -> Popen of codex runs in progress
_killed = set()         # pids killed by a cancel
_calls_lock = threading.Lock()


def kill_running():
    """Kill every codex run in progress (called once stdin has closed)."""
    with _calls_lock:
        for pid in list(_running):
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:  # already exited
                continue
            _killed.add(pid)


# --- scope judge: flags, never blocks ------------------------------------------------
# The judge calls a command clean only when it recognises the command's whole shape: a
# program on a short allowlist whose path arguments it can name, with options it knows.
# Everything else (an unknown program, a wrapper carrying an option, a brace, a $, a
# subshell, a heredoc, an interpreter script it cannot read) is unjudged, never clean.
# It uses its own tokenizer, so the result does not depend on the shlex of the Python
# that runs the server.

_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "csh", "tcsh"}
_INTERPRETERS = re.compile(r"^(python[\d.]*|perl|ruby|node|nodejs|deno|php|lua|tclsh)$")
# awk-like programs take program text, not a file, as their first argument: not on the allowlist
_WRAPPERS = {"env", "sudo", "time", "timeout", "nohup", "nice", "command", "exec", "xargs"}
# Programs that touch no file of their own. Each lists every option it may carry and what
# its positional words may be ("any", "none", "plus" = only a +FORMAT, "duration").
_INERT = {
    "echo": {"short": "neE", "pos": "any"}, "printf": {"short": "", "pos": "any"},
    "true": {"short": "", "pos": "any"}, "false": {"short": "", "pos": "any"},
    ":": {"short": "", "pos": "any"}, "pwd": {"short": "LP", "pos": "none"},
    "date": {"short": "uRI", "long": {"utc", "universal", "rfc-email", "rfc-2822"},
             "pos": "plus"},
    "sleep": {"short": "", "pos": "duration"}, "tr": {"short": "cCdst", "pos": "any"},
    "whoami": {"short": "", "pos": "none"}, "hostname": {"short": "", "pos": "none"},
    "id": {"short": "ugGnrzZ", "pos": "any"},
    "uname": {"short": "asnrvmpio", "pos": "none",
              "long": {"all", "kernel-name", "nodename", "kernel-release", "kernel-version",
                       "machine", "processor", "hardware-platform", "operating-system"}},
}
# Builtins and keywords that change the shell's state for what follows.
_STATEFUL = {"export", "set", "unset", "alias", "unalias", "source", ".", "eval", "pushd",
             "popd", "shopt", "umask", "declare", "typeset", "local", "readonly", "let",
             "read", "trap", "builtin", "enable", "hash", "ulimit", "dirs", "shift",
             "if", "then", "else", "elif", "fi", "while", "until", "do", "done", "for",
             "case", "esac", "select", "function", "{", "}", "!"}
_CACHE_DIRS = (".codex", os.path.join(".claude", "plugins"), os.path.join(".claude", "skills"))
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_DURATION = re.compile(r"^\d+(\.\d+)?[smhd]?$")
_SEP_OPS = {";", "\n", "&&", "||", "|", "|&", "&"}
_SED_SCRIPT = re.compile(
    r"^\s*(?:(?:\d+|\$|/[^/]*/)(?:,(?:\d+|\$|/[^/]*/))?!?)?[pdq=]\s*$"
    r"|^\s*s/[^/]*/[^/]*/[gpiI0-9]*\s*$")
# Tools whose path arguments are all their positional words (after a pattern, if "pat").
# "short"/"long" are the options without a value, "val"/"lval" the ones that take one;
# "plain"/"lplain" are the value options whose value is never a path. Anything not listed
# makes the command unjudged (a program that can write, run another program or read a
# file named by an option is left off on purpose).
def _opts(short="", val="", long=(), lval=(), **more):
    spec = {"strict": True, "short": short + val, "val": val, "long": set(long),
            "lval": set(lval), "plain": val, "lplain": set(lval)}
    spec.update(more)
    return spec


_TOOLS = {
    "cat": _opts("AbeEnstTuv", long=("show-all", "number-nonblank", "show-ends", "number",
                                    "squeeze-blank", "show-tabs", "show-nonprinting")),
    "wc": _opts("clmwL", long=("bytes", "chars", "lines", "words", "max-line-length")),
    "ls": _opts("aAbcCdFghHiklLmnNopqQrRsStuUvxX1", val="IwT",
                long=("all", "almost-all", "classify", "directory", "human-readable", "inode",
                      "dereference", "long", "reverse", "recursive", "size", "literal",
                      "numeric-uid-gid", "color", "group-directories-first"),
                lval=("sort", "time", "width", "format", "time-style", "block-size", "hide",
                      "ignore", "tabsize", "quoting-style")),
    "du": _opts("abchHkLmsSxP0", val="dB",
                long=("all", "apparent-size", "bytes", "total", "human-readable", "summarize",
                      "separate-dirs", "one-file-system", "dereference", "si"),
                lval=("max-depth", "block-size")),
    "diff": _opts("qsuiwbBEZNracpdy", val="UC",
                  long=("brief", "report-identical-files", "unified", "context", "ignore-case",
                        "ignore-all-space", "ignore-space-change", "ignore-blank-lines",
                        "recursive", "new-file", "text", "show-c-function", "minimal",
                        "side-by-side", "ignore-trailing-space", "strip-trailing-cr")),
    "cmp": _opts("bls", val="in", long=("print-bytes", "verbose", "silent", "quiet"),
                 lval=("ignore-initial", "bytes")),
    "sort": _opts("bcCdfghiMmnrRsuVz", val="ktS",
                  long=("reverse", "numeric-sort", "unique", "ignore-case", "version-sort",
                        "stable", "human-numeric-sort", "ignore-leading-blanks",
                        "dictionary-order", "ignore-nonprinting", "general-numeric-sort",
                        "month-sort", "check", "merge", "zero-terminated"),
                  lval=("key", "field-separator", "buffer-size")),
    "uniq": _opts("cdDiuz", val="fsw",
                  long=("count", "repeated", "all-repeated", "ignore-case", "unique",
                        "zero-terminated"),
                  lval=("skip-fields", "skip-chars", "check-chars")),
    "basename": _opts("az", val="s", long=("multiple", "zero"), lval=("suffix",)),
    "dirname": _opts("z", long=("zero",)),
    "realpath": _opts("esmLP", long=("canonicalize-existing", "canonicalize-missing",
                                     "no-symlinks", "logical", "physical", "quiet", "strip",
                                     "zero")),
    "readlink": _opts("fenmqsvz", long=("canonicalize", "canonicalize-existing",
                                        "canonicalize-missing", "no-newline", "quiet",
                                        "silent", "verbose", "zero")),
    "head": _opts("qvz", val="nc", long=("quiet", "silent", "verbose", "zero-terminated"),
                  lval=("lines", "bytes")),
    "tail": _opts("qvzfF", val="ncs",
                  long=("quiet", "silent", "verbose", "zero-terminated", "follow", "retry"),
                  lval=("lines", "bytes", "sleep-interval", "pid", "max-unchanged-stats")),
    "rg": {
        "pat": True, "strict": True, "patopt": "ef", "files": {"files", "type-list"},
        "short": "nNiSsvwxFlcLHhuUzaIoqpP", "val": "egtTABCmjMErfd",
        "long": {"files", "hidden", "no-ignore", "no-ignore-vcs", "no-ignore-parent",
                 "ignore-case", "case-sensitive", "smart-case", "line-number",
                 "no-line-number", "fixed-strings", "word-regexp", "line-regexp", "count",
                 "count-matches", "files-with-matches", "files-without-match", "heading",
                 "no-heading", "with-filename", "no-filename", "invert-match", "multiline",
                 "multiline-dotall", "null", "only-matching", "quiet", "stats", "trim",
                 "vimgrep", "no-messages", "follow", "text", "binary", "unrestricted",
                 "no-config", "column", "no-column", "json", "sort-files", "type-list"},
        "lval": {"regexp", "file", "glob", "iglob", "type", "type-not", "type-add",
                 "max-depth", "maxdepth", "max-count", "context", "after-context",
                 "before-context", "threads", "replace", "encoding", "sort", "sortr",
                 "colors", "color", "max-columns", "max-filesize", "ignore-file"},
        "lpat": {"regexp", "file"}},
    "grep": {
        "pat": True, "strict": True, "patopt": "ef", "files": set(),
        "short": "rRnivlLcHhwxFEPIsaoqZTbuUVz", "val": "efmABCdD",
        "long": {"recursive", "dereference-recursive", "line-number", "ignore-case",
                 "no-ignore-case", "invert-match", "files-with-matches",
                 "files-without-match", "count", "with-filename", "no-filename",
                 "word-regexp", "line-regexp", "fixed-strings", "extended-regexp",
                 "perl-regexp", "only-matching", "quiet", "silent", "no-messages", "text",
                 "null", "initial-tab", "byte-offset", "null-data", "binary"},
        "lval": {"regexp", "file", "max-count", "after-context", "before-context",
                 "context", "include", "exclude", "exclude-dir", "exclude-from", "label",
                 "color", "binary-files", "directories", "devices"},
        "lpat": {"regexp", "file"}},
    "sed": {
        "pat": True, "strict": True, "patopt": "e", "files": set(), "script": _SED_SCRIPT,
        "short": "nEsrzi", "val": "ef", "danger": "f",
        "long": {"quiet", "silent", "regexp-extended", "separate", "null-data", "in-place"},
        "lval": {"expression"}, "lpat": {"expression"}, "ldanger": {"file"}},
}
_FIND_NOARG = {"-print", "-print0", "-o", "-a", "-not", "!", "(", ")", "-empty", "-prune",
               "-true", "-false", "-readable", "-writable", "-executable"}
_FIND_ARG = {"-name", "-iname", "-type", "-maxdepth", "-mindepth", "-size", "-mtime",
             "-mmin", "-atime", "-ctime", "-regex", "-iregex", "-user", "-group", "-perm",
             "-newer", "-path", "-ipath", "-wholename", "-lname", "-xtype", "-links"}
_GIT_SUBCOMMANDS = {"status", "log", "diff", "show", "ls-files", "rev-parse", "blame",
                    "cat-file", "grep", "describe", "shortlog", "ls-tree", "rev-list",
                    "diff-tree", "show-ref"}
_GIT_GLOBAL_OK = {"--no-pager", "-P", "--no-optional-locks"}


class _Word(object):
    """One shell word: its text after quote removal, and what the shell would still expand."""
    __slots__ = ("text", "dyn", "wild", "brace", "started")

    def __init__(self):
        self.text, self.dyn, self.wild, self.brace = "", False, [], False
        self.started = False  # a quote or backslash began the word, even if it is still empty


class _Op(str):
    """A shell operator token (a separator, a redirection, a parenthesis)."""


def _tokenize(text):
    """Words and operators of one shell line; ValueError for what it cannot read (an open
    quote, a heredoc, a trailing backslash). Written out by hand so that the tokens are the
    same on every Python that can run the server."""
    toks, cur, i, n = [], None, 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\n;&|<>()":  # not \r: bash keeps it inside a word
            if cur is not None:
                toks.append(cur)
                cur = None
            i += 1
            if c == "\n":
                toks.append(_Op("\n"))
            elif c in ";&|<>()":
                two, three = text[i - 1:i + 1], text[i - 1:i + 2]
                if two == "<<":
                    raise ValueError("heredoc")
                if three == "&>>":
                    op = three
                elif two in ("&&", "||", "|&", "&>", ">>", ">&", ">|", "<&", "<>"):
                    op = two
                elif two == ";;":
                    op = ";"
                    i += 1
                else:
                    op = c
                i += len(op) - 1 if op != ";" or two != ";;" else 0
                toks.append(_Op(op))
            continue
        if cur is None:
            cur = _Word()
        if c in "\\'\"":
            cur.started = True
        if c == "\\":
            if i + 1 >= n:
                raise ValueError("trailing backslash")
            if text[i + 1] != "\n":
                cur.text += text[i + 1]
            i += 2
        elif c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise ValueError("unterminated quote")
            cur.text += text[i + 1:j]
            i = j + 1
        elif c == '"':
            i += 1
            while True:
                if i >= n:
                    raise ValueError("unterminated quote")
                ch = text[i]
                if ch == '"':
                    i += 1
                    break
                if ch == "\\" and i + 1 < n and text[i + 1] in '"\\$`\n':
                    if text[i + 1] != "\n":
                        cur.text += text[i + 1]
                    i += 2
                    continue
                if ch in "$`":
                    cur.dyn = True
                cur.text += ch
                i += 1
        else:
            if c == "#" and cur.text == "" and not cur.started and not cur.dyn:
                while i < n and text[i] != "\n":
                    i += 1
                cur = None
                continue
            if c in "$`":
                cur.dyn = True
            elif c == "{":
                cur.brace = True
            elif c in "*?[":
                cur.wild.append(len(cur.text))
            cur.text += c
            i += 1
    if cur is not None:
        toks.append(cur)
    return toks


_GIT_OPTS = _opts(
    "pusqvwazrhHiIEFlLcnbRMB", val="nSGeLmU",
    long=("oneline", "stat", "name-only", "name-status", "shortstat", "numstat", "summary",
          "patch", "no-patch", "graph", "decorate", "all", "abbrev-commit", "no-color",
          "cached", "staged", "porcelain", "short", "branch", "long", "verbose", "quiet",
          "count", "name", "line-number", "files-with-matches", "ignore-case",
          "word-regexp", "fixed-strings", "extended-regexp", "show-toplevel",
          "is-inside-work-tree", "abbrev-ref", "reverse", "first-parent", "merges",
          "no-merges", "tags", "always", "no-abbrev", "untracked-files", "ignored",
          "unified", "context", "pretty", "format", "abbrev", "oneline", "stdin"),
    lval=("max-count", "skip", "author", "since", "until", "grep", "diff-filter", "date",
          "committer", "after", "before"))


def _under(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _reaches(path, roots):
    """Whether path is under one of roots, as it is written or with its links followed."""
    return any(_under(form(path), os.path.realpath(root)) or _under(form(path), root)
               for root in roots for form in (os.path.normpath, os.path.realpath))


def _real(path):
    return os.path.realpath(path) if os.path.exists(path) else os.path.normpath(path)


def _shaped(text):
    return text.startswith("/") or text.startswith("~") or ".." in text.split("/")


def _wild_in(text):
    return [i for i, c in enumerate(text) if c in "*?["]


def judge_scope(commands, run_dir, extra_roots):
    """(breaches, unjudged) for the observed commands. A breach names a path outside the run
    directory and `extra_roots`, or under an agent instruction cache; a command the judge
    does not recognise in full is unjudged, which is not the same as clean. Flags only:
    nothing is blocked."""
    roots = [os.path.normpath(r) for r in [run_dir] + list(extra_roots)]
    roots += [os.path.realpath(r) for r in roots]
    home = os.path.expanduser("~")
    caches = []
    for d in _CACHE_DIRS:
        caches += [os.path.join(home, d), os.path.realpath(os.path.join(home, d))]

    def resolve(text, wild, base):
        """The path a token names, known up to its first wildcard; None when it is relative
        to a base we no longer know. A glob is only allowed in the last component."""
        if text == "~" or text.startswith("~/") or not text.startswith("~"):
            pass
        else:
            raise ValueError("tilde form: %s" % text)
        if wild:
            if any(i < text.rfind("/") for i in wild):
                raise ValueError("glob before the last component: %s" % text)
            text = text[:min(wild)]
            if not text.endswith("/"):
                text = os.path.dirname(text) or "."
        text = os.path.expanduser(text)
        if not os.path.isabs(text):
            if base is None:
                if ".." in text.split("/"):
                    raise ValueError("relative .. path after a directory change we lost")
                return None
            text = os.path.join(base, text)
        return os.path.normpath(text)

    def check(text, wild, base, found):
        full = resolve(text, wild, base)
        if full is None or full == "/dev/null":
            return full
        real = _real(full)
        if any(_under(full, c) or _under(real, c) for c in caches):
            found.append((text, "agent instruction cache"))
        elif not any(_under(real, r) for r in roots):
            found.append((text, "outside the allowed roots"))
        return full

    def check_word(w, base, found):
        return check(w.text, w.wild, base, found)

    def check_value(text, base, found):  # an option's value: a path only when it looks like one
        if _shaped(text):
            check(text, _wild_in(text), base, found)

    def cluster_tail(cl, base, found):  # `-C/etc`, `-iC/etc`: a path attached to short options
        idx = [cl.index(c) for c in "/~" if c in cl]
        if idx:
            check_value(cl[min(idx):], base, found)

    def parse_tool(spec, args, base, found, positional="all"):
        """Judge a recognised tool's options and path arguments."""
        pos, pats, opts_done, patt_given, i = [], [], False, False, 0
        while i < len(args):
            w = args[i]
            t = w.text
            i += 1
            if opts_done or not t.startswith("-") or t == "-":
                pos.append(w)
                continue
            if t == "--":
                opts_done = True
                continue
            if t.startswith("--"):
                nm, eq, val = t[2:].partition("=")
                if nm in spec.get("ldanger", ()):
                    raise ValueError("option --%s carries a script or program" % nm)
                if nm not in spec["long"] | spec["lval"]:
                    raise ValueError("option --%s not known" % nm)
                if nm in spec.get("files", ()):
                    patt_given = True
                if nm in spec.get("lpat", ()):
                    patt_given = True
                is_pat = nm in spec.get("lpat", ()) and nm != "file"
                plain = nm in spec.get("lplain", ())
                if eq:
                    value = val
                elif nm in spec.get("lval", ()) and i < len(args):
                    value = args[i].text
                    i += 1
                else:
                    continue
                if is_pat:
                    pats.append(value)
                elif not plain:
                    check_value(value, base, found)
                continue
            cl = t[1:]
            if cl.isdigit():
                continue
            cluster_tail(cl, base, found)
            for j, c in enumerate(cl):
                if c in spec.get("danger", ""):
                    raise ValueError("option -%s carries a script" % c)
                if c in spec.get("val", ""):
                    tail = cl[j + 1:]
                    if tail:
                        value = tail
                    elif i < len(args):
                        value = args[i].text
                        i += 1
                    else:
                        value = ""
                    if c in spec.get("patopt", "") and c != "f":
                        pats.append(value)  # a pattern, not a path
                    elif c in spec.get("plain", ""):
                        pass
                    else:
                        check_value(value, base, found)
                    if c in spec.get("patopt", ""):
                        patt_given = True
                    break
                if c not in spec["short"]:
                    raise ValueError("option -%s not known" % c)
        if spec.get("pat") and not patt_given and pos:
            pats.append(pos.pop(0).text)
        if "script" in spec:
            for p in pats:
                if not spec["script"].match(p):
                    raise ValueError("sed script not recognised: %s" % p)
        for w in pos:
            if positional == "all" or _shaped(w.text):  # git: a revision is not a path
                check_word(w, base, found)

    def judge_find(args, base, found):
        i = 0
        while i < len(args) and args[i].text in ("-H", "-L", "-P"):
            i += 1
        while i < len(args) and not (args[i].text.startswith("-") or args[i].text in ("!", "(")):
            check_word(args[i], base, found)
            i += 1
        while i < len(args):
            t = args[i].text
            i += 1
            if t in _FIND_NOARG:
                continue
            if t in _FIND_ARG and i < len(args):
                if t == "-newer":
                    check_word(args[i], base, found)
                i += 1
                continue
            raise ValueError("find primary %s not recognised" % t)

    def judge_git(args, base, found):
        i = 0
        while i < len(args) and args[i].text.startswith("-"):
            t = args[i].text
            if t == "-C" and i + 1 < len(args):
                base = check_word(args[i + 1], base, found)
                i += 2
            elif t in _GIT_GLOBAL_OK:
                i += 1
            else:
                raise ValueError("git global option %s not recognised" % t)
        if i >= len(args) or args[i].text not in _GIT_SUBCOMMANDS:
            raise ValueError("git subcommand not on the allowlist")
        parse_tool(_GIT_OPTS, args[i + 1:], base, found, positional="shaped")

    def strip_wrappers(words, notes):
        """Drop leading assignments and wrappers. An assignment or `env` changes what the
        program reads in ways a lexical judge cannot follow, so it is noted: the command
        is still checked for paths, but is never clean."""
        while words:
            if _ASSIGN.match(words[0].text):
                notes.append("assignment %s" % words[0].text.partition("=")[0])
                words = words[1:]
                continue
            name = os.path.basename(words[0].text)
            if name not in _WRAPPERS:
                return words
            if name == "xargs":
                raise ValueError("xargs takes its arguments from stdin")
            if name == "env":
                notes.append("env changes the environment")
            words = words[1:]
            while name == "env" and words and _ASSIGN.match(words[0].text):
                words = words[1:]
            if name == "timeout":
                if not words or not _DURATION.match(words[0].text):
                    raise ValueError("timeout without a plain duration")
                words = words[1:]
            if words and words[0].text.startswith("-"):
                raise ValueError("%s carries an option" % name)
        return words

    def judge_segment(items, base, found, depth):
        """Judge one simple command. Returns ("cd", new base) for a cd, else None."""
        notes = []
        res = segment(items, base, found, depth, notes)
        if notes:
            raise ValueError("; ".join(notes))
        return res

    def inert(name, args):
        spec = _INERT[name]
        done = False
        for w in args:
            t = w.text
            if not done and t == "--":
                done = True
            elif not done and t.startswith("--") and t != "--":
                if t[2:] not in spec.get("long", ()):
                    raise ValueError("%s option %s not known" % (name, t))
            elif not done and t.startswith("-") and t != "-":
                if not all(c in spec["short"] for c in t[1:]):
                    raise ValueError("%s option %s not known" % (name, t))
            else:
                pos = spec["pos"]
                if pos == "none" or (pos == "plus" and not t.startswith("+")) or \
                        (pos == "duration" and not _DURATION.match(t)):
                    raise ValueError("%s argument %s not known" % (name, t))

    def segment(items, base, found, depth, notes):
        words, k = [], 0
        while k < len(items):
            it = items[k]
            k += 1
            if isinstance(it, _Op):
                if not (set(it) & set("<>")):
                    raise ValueError("operator %s" % it)
                while k < len(items) and isinstance(items[k], _Op) and set(items[k]) & set("<>"):
                    k += 1
                if k >= len(items) or isinstance(items[k], _Op):
                    raise ValueError("redirection without a target")
                target = items[k]
                k += 1
                if target.dyn or target.brace:
                    raise ValueError("redirection target built by the shell")
                if it.endswith("&") and (target.text.isdigit() or target.text == "-"):
                    continue
                check_word(target, base, found)
            else:
                words.append(it)
        for w in words:
            if w.dyn or w.brace:
                raise ValueError("word the shell expands: %s" % w.text)
            if w.text.startswith("~") and w.text != "~" and not w.text.startswith("~/"):
                raise ValueError("tilde form: %s" % w.text)
        words = strip_wrappers(words, notes)
        if not words:
            return None
        name = os.path.basename(words[0].text)
        if name in _STATEFUL:
            raise ValueError("%s changes the shell's state" % name)
        args = words[1:]
        if name == "cd":
            args = [a for a in args if a.text not in ("-L", "-P", "--")]
            if len(args) != 1 or args[0].text == "-":
                raise ValueError("cd target unknown or not a single directory")
            return ("cd", check_word(args[0], base, found))
        if name in _INERT:
            inert(name, args)
            return None
        if name in _SHELLS:
            opts = []
            while args and args[0].text.startswith("-"):
                opts.append(args.pop(0).text)
            if not opts:
                for a in args:
                    check_word(a, base, found)
                raise ValueError("%s runs a script file or stdin we cannot read" % name)
            if not all(re.match(r"^-[lcieuxvf]+$", o) for o in opts) or \
                    not any("c" in o for o in opts) or len(args) != 1:
                raise ValueError("%s options not recognised" % name)
            if depth > 3:
                raise ValueError("shell wrappers nested too deep")
            reasons = run_text(args[0].text, base, found, depth + 1)
            if reasons:
                raise ValueError("; ".join(reasons))
            return None
        if _INTERPRETERS.match(name):
            for a in args:
                if not a.text.startswith("-"):
                    check_word(a, base, found)
            raise ValueError("%s runs a program we cannot read" % name)
        if name == "find":
            judge_find(args, base, found)
        elif name == "git":
            judge_git(args, base, found)
        elif name in _TOOLS:
            parse_tool(_TOOLS[name], args, base, found)
        else:
            raise ValueError("program %s is not on the allowlist" % name)
        return None

    def run_text(text, base, found, depth=0):
        """Judge a shell line; returns the reasons for the parts it could not judge."""
        if any((ord(ch) < 32 and ch not in "\t\n") or ord(ch) == 127 for ch in text):
            return ["control character"]  # bash and this tokenizer may split the line apart
        try:
            toks = _tokenize(text)
        except ValueError as e:
            return [str(e)]
        if any(t in ("(", ")") for t in toks if isinstance(t, _Op)):
            return ["subshell or group"]
        segs, cur, ops = [], [], []  # ops[i] is the separator before segs[i]
        pending = None
        for t in toks:
            if isinstance(t, _Op) and t in _SEP_OPS:
                if not cur:
                    if t == "\n" and pending in ("&&", "||", "|", "|&"):
                        continue  # a newline after && or | continues the line
                    pending = t
                    continue
                segs.append(cur)
                ops.append(pending)
                cur, pending = [], t
            else:
                cur.append(t)
        if cur:
            segs.append(cur)
            ops.append(pending)
        reasons = ["CDPATH changes where a cd goes"] if "CDPATH" in text else []
        cond_cd, cd_seen, last_cd = False, False, False

        def lose(why):
            reasons.append(why)
            return None

        for idx, items in enumerate(segs):
            p = ops[idx]
            after = ops[idx + 1] if idx + 1 < len(segs) else None
            if base is not None and cond_cd and p in (";", "\n", "||", "|", "|&", "&"):
                base, cond_cd = lose("directory uncertain: the cd may have failed"), False
            if base is not None and p in ("||", "&") and cd_seen:
                base = lose("directory uncertain after a cd and %s" % p)
            try:
                res = judge_segment(items, base, found, depth)
            except ValueError as e:
                reasons.append(str(e))
                res = ("cd", None) if _is_cd(items) else None
            if res is not None:  # a cd
                new = res[1]
                cd_seen = True
                if base is None or new is None:
                    base = None
                elif p == "&&" and not last_cd:
                    base = lose("directory uncertain: a cd after a command that may fail")
                elif p not in (None, ";", "\n", "&&") or after in ("|", "|&", "&", "||"):
                    base = lose("directory uncertain: a cd in a pipeline or condition")
                elif after == "&&":
                    base, cond_cd = new, True
                elif new == base:
                    pass
                else:
                    base = lose("directory uncertain: the cd may have failed")
                last_cd = True
            else:
                last_cd = False
        return reasons

    breaches, unjudged = [], []
    for c in commands:
        text = c.get("command")
        if not isinstance(text, str) or not text.strip():
            unjudged.append({"command": text, "reason": "not a command string"})
            continue
        found = []
        reasons = run_text(text, os.path.normpath(run_dir), found)
        if found:  # a breach seen in a recognised part counts even if another part is unjudged
            breaches.append({"command": text, "paths": [p for p, _ in found],
                             "reason": "; ".join(sorted({r for _, r in found}))})
        if reasons:
            unjudged.append({"command": text, "reason": "; ".join(reasons)})
    return breaches, unjudged


def _is_cd(items):
    words = [t for t in items if isinstance(t, _Word)]
    return bool(words) and os.path.basename(words[0].text) == "cd"


def tool_def():
    return {
        "name": "codex",
        "description": (
            "Run one OpenAI Codex agent turn (codex exec) in a directory. Returns JSON: "
            "Codex's message (or report), plus what was observed - commands it ran with exit "
            "codes and files changed per a git snapshot (null = unknown, outside git). "
            "Treat the message/report as Codex's claim and check it against `observed` and "
            "`mismatch`. sandbox=workspace-write lets it edit files under cwd; worktree=true "
            "runs it in a fresh git worktree off HEAD (uncommitted main-tree changes are not "
            "in it) and returns its path and branch for you to review and merge. "
            "allowed_roots (absolute paths) are added to cwd as the places a run may "
            "touch: observed.scope_breach lists commands that named a path outside them "
            "(or under an agent instruction cache), observed.scope_unjudged those it could "
            "not parse. It only flags; it does not block (enforcement is planned). "
            "report=task|review makes it answer in a fixed JSON shape. A cwd the sandbox "
            "cannot see is refused before Codex runs, and a review that changed files (or "
            "could have, unseen) is void. Each call is "
            "independent (no memory), so put all needed context in the prompt. Uses the "
            "owner's Codex quota."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Full instructions for Codex."},
                "cwd": {"type": "string", "description": "Absolute working directory."},
                "sandbox": {"type": "string", "enum": list(SANDBOXES),
                            "description": "Default: " + DEFAULT_SANDBOX},
                "report": {"type": "string", "enum": sorted(REPORTS),
                           "description": "task: summary/files/tests/questions. "
                                          "review: verdict and findings with evidence."},
                "worktree": {"type": "boolean",
                             "description": "Run in a new git worktree (needs a git repo)."},
                "model": {"type": "string", "description": "Codex model override."},
                "allowed_roots": {"type": "array", "items": {"type": "string"},
                                  "description": "Absolute paths besides cwd that the run may "
                                                 "touch; commands naming a path outside are "
                                                 "flagged in observed.scope_breach."},
            },
            "required": ["prompt", "cwd"],
            "additionalProperties": False,
        },
    }


def agy_tool_def():
    """The agy tool: the codex tool's arguments, with what differs said."""
    tool = tool_def()
    props = tool["inputSchema"]["properties"]
    props["prompt"]["description"] = "Full instructions for agy."
    props["model"]["description"] = "%s* model override. Default: %s" % (agy.MODEL_FAMILY, AGY_MODEL)
    props["sandbox"]["description"] = (
        "read-only: file reading only, no shell, so it cannot run tests. workspace-write: edits "
        "under cwd, and shell commands in agy's sandbox. Default: " + DEFAULT_SANDBOX)
    tool["name"] = "agy"
    tool["description"] = (
        "Run one Google Antigravity CLI (Gemini) agent turn in a directory: a second opinion "
        "from another model family, or a doer when Codex is at its limit. Same arguments and "
        "JSON envelope as the codex tool: treat the message/report as a claim and check it "
        "against `observed` and `mismatch`. observed.tool_errors lists tool calls that were "
        "denied or failed; the run can still say ok, so read it. worktree=true runs it in a "
        "fresh git worktree off HEAD, on an agy/ branch, for you to review and merge. A folder "
        "whose .agents or .gemini config would run code on the host is refused. Each call is "
        "independent (no memory). Uses the owner's Antigravity plan quota.")
    return tool


def send(msg):
    with _out_lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def tool_result(text, is_error=False):
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


# The server's own git runs no hooks and no fsmonitor: they are programs a repo names, and an
# agent may have written them.
GIT = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull]


def git(cwd, *args):
    """stdout of a git command, or None if it fails (e.g. not a repo)."""
    p = subprocess.run(GIT + ["-C", cwd] + list(args), stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.stdout.decode("utf-8", "surrogateescape") if p.returncode == 0 else None


def snapshot(top):
    """{path: (status, content hash)} for every non-clean path in the tree at `top`."""
    out = git(top, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if out is None:
        raise RuntimeError("git status failed in %s" % top)
    snap, parts, i = {}, out.split("\0"), 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        if status[0] in "RC":
            i += 1  # the rename/copy source follows; the destination is what changed
        full = os.path.join(top, path)
        digest = None
        if os.path.isfile(full):
            h = hashlib.sha256()
            with open(full, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            digest = h.hexdigest()
        snap[path] = (status, digest)
    return snap


def make_worktree(cwd, owner):
    """A new worktree of cwd's repo on branch <owner>/<name>; (its record, the folder to run in)."""
    top = git(cwd, "rev-parse", "--show-toplevel")
    common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if top is None or common is None:
        raise ValueError("worktree needs cwd inside a git repo: %s" % cwd)
    top, common = top.strip(), common.strip()
    name = "%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), secrets.token_hex(3))
    path = os.path.join(common, owner + "-worktrees", name)
    branch = "%s/%s" % (owner, name)
    p = subprocess.run(GIT + ["-C", top, "worktree", "add", "-q", "-b", branch, path, "HEAD"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    if p.returncode != 0:
        raise RuntimeError("git worktree add failed: %s" % p.stderr.strip())
    base = (git(top, "rev-parse", "HEAD") or "").strip()
    sub = os.path.relpath(os.path.realpath(cwd), os.path.realpath(top))
    run_dir = path if sub == "." else os.path.join(path, sub)
    return {"path": path, "branch": branch, "base": base}, run_dir


class NotStarted(Exception):
    """cmd could not be started: no process exists, so nothing it could have touched."""


def run_tracked(cmd, cwd, env, timeout=None, after_cancel=False):
    """Run cmd in its own process group where a cancel can kill it, for at most `timeout`
    seconds (default TIMEOUT). after_cancel lets it run although the cancel has come, for
    cleaning up after a run that the cancel ended.

    Returns (returncode, stdout, stderr, why): why is "timeout", "cancelled" or None.
    Raises NotStarted when cmd cannot start; any other error means it did start.
    """
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, start_new_session=True)
    except Exception as e:
        raise NotStarted(e)
    with _calls_lock:
        _running[proc.pid] = proc
    if CANCEL.is_set() and not after_cancel:  # it came before the process was registered
        kill_running()
    why = None
    try:
        out, err = proc.communicate(timeout=TIMEOUT if timeout is None else timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        why = "timeout"
    finally:
        with _calls_lock:
            _running.pop(proc.pid, None)
            if proc.pid in _killed:
                why = "cancelled"
    return proc.returncode, out, err, why


def remove_worktree(cwd, worktree):
    """Undo make_worktree for a run that never started; returns an error string, or None."""
    top = (git(cwd, "rev-parse", "--show-toplevel") or "").strip()
    for args in (["worktree", "remove", "--force", worktree["path"]],
                 ["branch", "-D", worktree["branch"]]):
        p = subprocess.run(GIT + ["-C", top] + args, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True)
        if p.returncode != 0:
            return "git %s failed: %s" % (" ".join(args[:2]), p.stderr.strip())
    return None


def sandbox_start(sandbox, run_dir, env):
    """(folder, error): where a shell inside the sandbox starts when Codex runs in run_dir.

    A sandbox that cannot see run_dir (read-only mounts a private, empty /dev/shm) starts
    Codex in the home folder instead, with no error, so it would judge the wrong tree.
    """
    cmd = [CODEX_BIN, "sandbox", "-c", 'sandbox_mode="%s"' % sandbox, "--",
           "/bin/sh", "-c", "pwd"]
    try:
        rc, out, err, why = run_tracked(cmd, run_dir, env)
    except NotStarted as e:
        return None, "could not check the sandbox (%s): %s" % (CODEX_BIN, e)
    if why == "cancelled":
        return None, "cancelled before codex started: the client closed the connection"
    if why == "timeout":
        return None, "could not check the sandbox: codex sandbox timed out after %gs" % TIMEOUT
    if rc != 0:
        return None, "could not check the sandbox: codex sandbox exited %d: %s" % (
            rc, err.strip() or "(no stderr)")
    # pwd prints the folder and one newline; strip() would also eat spaces in its name
    folder = out[:-1] if out.endswith("\n") else None
    if not folder or "\n" in folder:
        return None, "could not check the sandbox: expected one folder, got %r" % out
    return folder, None


def check_report(kind, text):
    """(report, error) - the parsed report, or why it is not one."""
    try:
        report = json.loads(text)
    except ValueError:
        return None, "report is not JSON: %r" % text[:500]
    if not isinstance(report, dict):
        return None, "report is not a JSON object"
    missing = [k for k in REPORTS[kind]["required"] if k not in report]
    if missing:
        return None, "report missing required keys: %s" % ", ".join(missing)
    return report, None


def log_run(entry):
    """Append one run to the log; returns an error string, or None."""
    try:
        line = json.dumps(entry) + "\n"
        with _log_lock:
            fd = os.open(LOG_PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(line)
        return None
    except Exception as e:
        return "run log %s: %r" % (LOG_PATH, e)


def read_events(out):
    """Codex's JSON event lines, as (messages, error events, commands, usage, thread id,
    unparsed lines, the messages of error events)."""
    messages, events_err, commands, usage, thread, unparsed = [], [], [], None, None, []
    said = []  # the messages of error events, read for a usage limit
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            if line.strip():
                unparsed.append(line[:500])  # returned, so a format change shows up
            continue
        if not isinstance(ev, dict):
            unparsed.append(line[:500])
            continue
        kind = ev.get("type")
        item = ev.get("item") or {}
        if kind == "thread.started":
            thread = ev.get("thread_id")
        elif kind == "item.completed" and item.get("type") == "agent_message":
            messages.append(item.get("text", ""))
        elif kind == "item.completed" and item.get("type") == "command_execution":
            commands.append({"command": item.get("command"), "exit_code": item.get("exit_code")})
        elif kind == "turn.completed":
            usage = ev.get("usage")
        elif kind in ("error", "turn.failed"):
            events_err.append(json.dumps(ev))
            text = ev.get("message") or (ev.get("error") or {}).get("message")
            if isinstance(text, str):
                said.append(text)
    return messages, events_err, commands, usage, thread, unparsed, said


def usage_limit(said, now=None):
    """Codex's usage-limit message among the messages of its error events, as the pair
    ({"until": ISO local time or None if no reset time could be read, "said": the message},
    the reset as a datetime or None), or (None, None) when none is a usage limit. Codex
    gives only a clock time, so one already past today means tomorrow. `now` is naive
    local time (default: now); the reset takes its own UTC offset, so a clock change
    in between is counted, and a time the clock skips or repeats that day takes its
    later reading, so the gate never opens before Codex's reset."""
    hit = [m for m in said if LIMITS["match"].search(m)]
    if not hit:
        return None, None
    found = LIMITS["reset_at"].search(hit[-1])
    until = None
    if found:
        try:
            clock = datetime.datetime.strptime(found.group(1), LIMITS["reset_format"])
        except ValueError as e:  # the pattern matched text the format cannot read
            sys.stderr.write("warning: cannot read the reset time %r: %s\n" % (found.group(1), e))
        else:
            now = (now or datetime.datetime.now()).astimezone()
            for ahead in (0, 1):  # today, else tomorrow
                wall = datetime.datetime.combine(now.date() + datetime.timedelta(days=ahead),
                                                 datetime.time(clock.hour, clock.minute))
                # naive local time takes the offset in force then; fold picks a skipped or
                # repeated time's two readings, and Python 3.6 orders them the other way
                at = max(wall.replace(fold=fold).astimezone() for fold in (0, 1))
                if at > now:
                    until = at
                    break
    return {"until": until and until.isoformat(), "said": hit[-1]}, until


def limit_gate(agent):
    """The refusal for a call made before a known usage-limit reset, or None."""
    with _limit_lock:
        limited, until = agent.limit()
    if until is None or datetime.datetime.now().astimezone() >= until:
        return None
    return {"ok": False, "limited": limited,
            "error": "usage limit: not started; %s said it resets at %s"
                     % (agent.label, limited["until"])}


class Turn:
    """What one agent run said and did, read from its output."""

    def __init__(self, message=None, errors=(), commands=(), usage=None, thread=None,
                 unparsed=(), limited=None, until=None, tool_errors=None, host_config=None,
                 cleanup_error=None):
        self.message = message          # the final answer, or None
        self.errors = list(errors)      # what the agent reported as failures
        self.commands = list(commands)  # {"command", "exit_code"}; a code of None is unknown
        self.usage, self.thread = usage, thread
        self.unparsed = list(unparsed)  # output lines that were not events
        self.limited, self.until = limited, until  # see usage_limit()
        # for an agent that does not report these, None: unknown, not empty
        self.tool_errors = tool_errors  # tool calls denied or failed
        self.host_config = host_config  # files the run left that a later run would execute
        self.cleanup_error = cleanup_error


class Codex:
    """How to start Codex and read what it did. run_agent() does the rest, the same for
    every agent: worktree, snapshot, slot, cancel, report check, scope judge and log."""
    name, label = "codex", "Codex"
    spend = "chatgpt-quota (notional)"
    env = {}
    reports_host_config = False

    def bin(self):
        return CODEX_BIN

    def tool(self):
        return tool_def()

    def limit(self):
        return LIMITED, LIMITED_UNTIL

    def set_limit(self, limited, until):
        global LIMITED, LIMITED_UNTIL
        LIMITED, LIMITED_UNTIL = limited, until

    def model(self, asked):
        """(the model to run, why it is refused)."""
        return asked, None

    def check_source(self, sandbox, cwd):
        """Why the server must not make a worktree of the repo around cwd, or None. Asked
        before it is made, because git runs the repo's filters to fill it."""
        return None

    def check_folder(self, sandbox, run_dir):
        """Why the agent must not start on what is in run_dir, or None. Asked last, in the
        slot: while this call waited for it, another run may have changed the folder."""
        return None

    def check_start(self, sandbox, run_dir, env):
        """Why Codex must not be started in run_dir, or None."""
        start, error = sandbox_start(sandbox, run_dir, env)
        if error is None and os.path.realpath(start) != os.path.realpath(run_dir):
            error = ("cwd is not visible inside the %s sandbox: a shell there starts in %s, "
                     "not %s, so Codex would work on the wrong folder. Use a folder the sandbox "
                     "shows, or workspace-write, which mounts cwd."
                     % (sandbox, os.path.realpath(start), run_dir))
        return error

    def command(self, sandbox, run_dir, prompt, model, schema_file):
        cmd = [CODEX_BIN, "exec", "--json", "--ephemeral", "--skip-git-repo-check",
               "-c", 'sandbox_mode="%s"' % sandbox, "-C", run_dir]
        if model:
            cmd += ["-m", model]
        if schema_file:
            cmd += ["--output-schema", schema_file]
        return cmd + ["--", prompt]

    def read(self, out, stopped, sandbox, run_dir, top, env):
        messages, errors, commands, usage, thread, unparsed, said = read_events(out)
        limited, until = usage_limit(said)
        return Turn(messages[-1] if messages else None, errors, commands, usage, thread,
                    unparsed, limited, until)


class Agy:
    """The same for the Antigravity CLI; agy.py says what is special about it."""
    name, label = "agy", "agy"
    spend = "antigravity plan quota (notional)"
    env = agy.ENV
    reports_host_config = True

    def __init__(self):
        self._limit = None, None

    def bin(self):
        return AGY_BIN

    def tool(self):
        return agy_tool_def()

    def limit(self):
        return self._limit

    def set_limit(self, limited, until):
        self._limit = limited, until

    def model(self, asked):
        model = asked if asked is not None else AGY_MODEL
        if not isinstance(model, str) or not model.startswith(agy.MODEL_FAMILY):
            return None, "model must be a %s* model: agy is here as a family of its own" \
                % agy.MODEL_FAMILY
        return model, None

    def helper(self, args, env, after_cancel=False):
        """Run one of agy's own short commands; (stdout, why it failed or None). It runs in /,
        because agy loads the config of the folder it starts in for these too."""
        what = "agy " + " ".join(args[:2])
        late = after_cancel and CANCEL.is_set()  # then leave the call time to log itself
        limit = min(AGY_HELPER_TIMEOUT, CANCEL_GRACE / 2) if late else AGY_HELPER_TIMEOUT
        try:
            rc, out, err, why = run_tracked([AGY_BIN] + args, "/", env, limit, late)
        except NotStarted as e:
            return "", "%s: %s" % (what, e)
        if why == "cancelled":
            return out, what + " was cancelled: the client closed the connection"
        if why == "timeout":
            return out, "%s timed out after %gs" % (what, limit)
        if rc != 0:
            return out, "%s exited %d: %s" % (what, rc, err.strip()[-500:] or "(no stderr)")
        return out, None

    def repo(self, run_dir):
        """(root, git dir, common git dir, error) of the repo around run_dir, as real paths;
        None three times outside a repo. An error when git does not see the repo agy will
        see: a config or a .git file can point git at any folder."""
        root = agy.repo_root(run_dir)
        if root is None:
            return None, None, None, None
        paths = [git(run_dir, "rev-parse", "--path-format=absolute", option)
                 for option in ("--show-toplevel", "--absolute-git-dir", "--git-common-dir")]
        if None in paths:
            return None, None, None, "git cannot read the repo in %s" % root
        top, gitdir, common = [os.path.realpath(p[:-1]) for p in paths]
        if top != root or gitdir != common and os.path.dirname(gitdir) != os.path.join(
                common, "worktrees"):  # the only two places git itself puts it
            return None, None, None, (
                "git takes %s for the repo of %s, with its data in %s; agy would take %s"
                % (top, run_dir, gitdir, root))
        inner, data = root, common
        while inner != os.path.dirname(inner):
            outer = agy.repo_root(os.path.dirname(inner))
            if outer is None:
                break
            found = git(outer, "rev-parse", "--path-format=absolute", "--git-common-dir")
            around = os.path.realpath(found[:-1]) if found else None
            if around is None or data != around and not _under(data,
                                                               os.path.join(around, "modules")):
                return None, None, None, (
                    "%s is a repo inside the repo %s. A run in the outer one could have made it, "
                    "and git runs programs its config names, so agy is not run there"
                    % (inner, outer))
            inner, data = outer, around  # a worktree or a submodule of the outer repo
        return root, gitdir, common, None

    def check_source(self, sandbox, cwd):
        root, _, _, error = self.repo(cwd)
        if error or root is None or sandbox == "read-only":
            return error
        return self.no_edit(self.config_refusal(root))

    def no_edit(self, why):
        return why and ("agy may not edit here: %s. Use another folder, or sandbox read-only."
                        % why)

    def config_refusal(self, root):
        """Why git's config for the repo at root may run a file agy wrote, or None. What a value
        points at is git's to resolve, so the repo's own config may include nothing, and a
        filter, which git status runs, must be one of git-lfs's."""
        listed = git(root, "config", "--show-scope", "--show-origin", "-z", "--list")
        if listed is None:
            return "git (2.26 or newer) cannot list the config of %s" % root
        writable = [root] + AGY_REFUSED_ROOTS
        mine = os.environ.get("GIT_CONFIG_GLOBAL")  # the files may be absent, so not listed
        paths = [mine] if mine else [
            os.path.expanduser("~/.gitconfig"),
            os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                         "git", "config")]
        if os.environ.get("GIT_CONFIG_SYSTEM"):
            paths.append(os.environ["GIT_CONFIG_SYSTEM"])
        for path in paths:
            if _reaches(os.path.join(root, path), writable):
                return "git reads its config from %s" % path
        fields = listed.split("\0")
        for scope, origin, entry in zip(fields[::3], fields[1::3], fields[2::3]):
            key, _, value = entry.partition("\n")
            why = "its git config has %s = %s" % (key, value)
            source = os.path.join(root, origin[len("file:"):]) if origin.startswith(
                "file:") else None
            if key == "include.path" or key.startswith("includeif.") and key.endswith(".path"):
                if scope in ("local", "worktree") or source is None or "%(" in value:
                    return why
                target = os.path.join(os.path.dirname(source), os.path.expanduser(value))
                if _reaches(target, writable):
                    return why
            elif key.startswith("lfs.") and not key.endswith(LFS_KEYS):  # some name programs
                return why
            elif (key.startswith("filter.") and key.endswith((".clean", ".smudge", ".process"))
                  and value not in LFS_FILTERS):
                return why
        return None

    def edit_refusal(self, run_dir, root, gitdir, common):
        """Why agy may not edit in run_dir, or None. The server, and the owner, run git there
        afterwards, and git runs programs its config names. So editing needs a repo whose git
        data agy cannot reach, with no second repo in it that git would go into."""
        if root is None:
            return "%s is not in a git repo" % run_dir
        for refused in AGY_REFUSED_ROOTS:
            for folder in (os.path.realpath(run_dir), root, gitdir, common):
                if _under(folder, os.path.realpath(refused)):
                    return "agy's sandbox does not guard %s, which is under %s" % (folder, refused)
        for folder in (gitdir, common):
            if folder != os.path.join(root, ".git") and _under(folder, root):
                return "the repo's git data, %s, is among its files" % folder
        index = git(root, "ls-files", "--stage", "-z")
        if index is None:
            return "git cannot list the files of %s" % root
        if any(entry.startswith("160000 ") for entry in index.split("\0")):
            return "%s has submodules" % root
        return self.config_refusal(root)

    def check_folder(self, sandbox, run_dir):
        root, gitdir, common, error = self.repo(run_dir)
        if error:
            return error
        if sandbox != "read-only":
            error = self.no_edit(self.edit_refusal(run_dir, root, gitdir, common))
            if error:
                return error
        odd = [p for p in (root, gitdir, common) if p and not agy.nameable(p)]
        if odd:
            return "a permission rule cannot name a folder with ( ) or * in it: %s" % odd[0]
        found = agy.host_config(run_dir)
        if found:
            return ("agy would run code from these files on the host, outside its sandbox: %s. "
                    "Move them out of the folder it runs in, or use another agent."
                    % ", ".join(found))
        return None

    def check_start(self, sandbox, run_dir, env):
        error = self.check_folder(sandbox, run_dir)  # also before git status and agy login
        if error:
            return error
        _, error = self.helper(["login", "--status"], env)
        if error:
            return "agy is not ready (run `agy login` in a terminal): %s" % error
        return None

    def command(self, sandbox, run_dir, prompt, model, schema_file):
        root, gitdir, common, _ = self.repo(run_dir)  # check_folder refused an error
        readable, protected = [], []
        if root:  # a worktree's git data is in the main repo, and git needs to read it
            readable = [root, common]
            protected = [os.path.join(root, ".git"), gitdir]
            # a worktree made here is inside common, and a rule for that would cover it too
            protected += [os.path.join(common, name) for name in (
                "config", "config.worktree", "hooks")] if _under(root, common) else [common]
        return agy.command(AGY_BIN, sandbox, prompt, model, schema_file, readable,
                           sorted(set(protected)))

    def read(self, out, stopped, sandbox, run_dir, top, env):
        ev = agy.read_events(out)
        errors = agy.problems(ev, sandbox, run_dir)
        limited = until = None
        if errors and not stopped:  # a run cut short says nothing about the quota
            text, failed = self.helper(["usage", "--json"], env)
            limited, until, unknown = agy.quota(text)
            if failed or unknown:
                errors.append("what is left of the quota is unknown: %s" % (failed or unknown))
        cleanup_error = None
        if ev["conversation"]:  # agy saves every run, with the code it read; keep none of ours
            _, cleanup_error = self.helper(
                ["conversations", "clean", "--yes", ev["conversation"]], env,
                after_cancel=True)
        try:
            host_config = agy.host_config(run_dir)
            made = os.path.join(os.path.realpath(run_dir), ".git")
            if os.path.lexists(made) and (top is None or os.path.realpath(top)
                                          != os.path.realpath(run_dir)):
                host_config.append(made)  # a repo of the run's own, with a config git would run
        except OSError as e:  # unknown (null), never none ([]); the run's result still counts
            sys.stderr.write("warning: cannot look for agy config in %s: %s\n" % (run_dir, e))
            host_config = None
        return Turn(agy.answer(ev["result"]), errors, ev["commands"],
                    (ev["result"] or {}).get("usage"), ev["conversation"], ev["unparsed"],
                    limited, until, ev["tool_errors"], host_config, cleanup_error)


CODEX, AGY = Codex(), Agy()


def agents():
    """The agents on offer, by tool name."""
    return {a.name: a for a in ((CODEX, AGY) if AGY_BIN else (CODEX,))}


def run_codex(args):
    return run_agent(CODEX, args)


def run_agent(agent, args):
    """One turn of `agent` for one tools/call; returns the tool result."""
    prompt = args.get("prompt")
    cwd = args.get("cwd")
    sandbox = args.get("sandbox") or DEFAULT_SANDBOX
    report_kind = args.get("report")
    want_wt = bool(args.get("worktree"))
    model = args.get("model")
    roots = args.get("allowed_roots") or []
    if not isinstance(roots, list) or not all(
            isinstance(r, str) and os.path.isabs(r) and "\x00" not in r for r in roots):
        return tool_result("allowed_roots must be a list of absolute paths without NUL: %r"
                           % (roots,), True)
    if not isinstance(prompt, str) or not prompt.strip():
        return tool_result("prompt is required", True)
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return tool_result("cwd must be an existing absolute directory: %r" % (cwd,), True)
    if sandbox not in SANDBOXES:
        return tool_result("sandbox must be one of %s, got %r" % (SANDBOXES, sandbox), True)
    if report_kind is not None and report_kind not in REPORTS:
        return tool_result("report must be one of %s, got %r" % (sorted(REPORTS), report_kind),
                           True)
    model, refused = agent.model(model)
    if refused:
        return tool_result(refused, True)
    gated = limit_gate(agent)
    if gated:
        return tool_result(json.dumps(gated, indent=1), True)

    worktree, run_dir = None, cwd
    if want_wt:
        refused = agent.check_source(sandbox, cwd)
        if refused:
            return tool_result(refused, True)
        try:
            worktree, run_dir = make_worktree(cwd, agent.name)
        except (ValueError, RuntimeError) as e:
            return tool_result(str(e), True)

    env = dict(os.environ, **agent.env)
    bindir = os.path.dirname(agent.bin())
    if bindir:
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")

    def refuse(error, body=None):  # the agent never ran: undo the worktree made for it
        if worktree:
            cleanup = remove_worktree(cwd, worktree)
            if cleanup:
                error += "; the new worktree %s is left behind: %s" % (worktree["path"], cleanup)
        if body is not None:
            body["error"] = error
            return tool_result(json.dumps(body, indent=1), True)
        return tool_result(error, True)

    started = False  # set as the agent itself starts: a worktree it may have touched is kept
    try:
        error = agent.check_start(sandbox, run_dir, env)
        if error is not None:
            return refuse(error)

        top = git(run_dir, "rev-parse", "--show-toplevel")
        top = top.strip() if top else None
        if top is None:
            basis = "unknown: not a git repo"
        elif worktree:
            basis = "git-snapshot (isolated worktree)"
        else:
            basis = "git-snapshot (shared tree: includes any other writer during the run)"
        before = snapshot(top) if top else None

        schema_file = None
        if report_kind:
            fd, schema_file = tempfile.mkstemp(prefix=agent.name + "-report-", suffix=".json")
            with os.fdopen(fd, "w") as f:
                json.dump(REPORTS[report_kind], f)

        t0 = time.monotonic()
        error, out, err, rc = None, "", "", None
        try:
            with SLOTS:
                if CANCEL.is_set():  # queued behind another call when the client left
                    return refuse("cancelled before %s started: the client closed "
                                  "the connection" % agent.name)
                gated = limit_gate(agent)  # another call may have hit the limit meanwhile
                if gated:
                    return refuse(gated["error"], gated)
                error = agent.check_folder(sandbox, run_dir)
                if error:
                    return refuse(error)
                cmd = agent.command(sandbox, run_dir, prompt, model, schema_file)
                started = True
                try:
                    rc, out, err, why = run_tracked(cmd, run_dir, env)
                except NotStarted as e:
                    return refuse("could not start %s (%s): %s" % (agent.name, agent.bin(), e))
                if why == "cancelled":
                    error = "cancelled mid-run: the client closed the connection"
                elif why == "timeout":
                    error = "%s timed out after %gs" % (agent.name, TIMEOUT)
                turn = agent.read(out, why, sandbox, run_dir, top, env)
                if turn.until is not None:  # before the slot frees: the next call sees it
                    with _limit_lock:
                        known = agent.limit()[1]
                        if known is None or turn.until >= known:
                            agent.set_limit(turn.limited, turn.until)
        finally:
            if schema_file:
                try:
                    os.remove(schema_file)
                except OSError as e:  # harmless to the call, but say so in the server log
                    sys.stderr.write("warning: cannot remove %s: %s\n" % (schema_file, e))
    except BaseException:  # an error before the agent started: nothing in the worktree to keep
        if worktree and not started:
            cleanup = remove_worktree(cwd, worktree)
            if cleanup:
                sys.stderr.write("warning: the new worktree %s is left behind: %s\n"
                                 % (worktree["path"], cleanup))
        raise
    duration = round(time.monotonic() - t0, 1)

    files = None
    if top:
        after = snapshot(top)
        files = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))

    message, report = turn.message, None
    if error is None and (rc != 0 or turn.errors):
        error = "%s failed: %s" % (agent.name, "\n".join(turn.errors) or err.strip()[-4000:]
                                   or "(no stderr)")
    elif error is None and message is None:
        error = "no final message"
    elif error is None and report_kind:
        report, error = check_report(report_kind, message)

    mismatch = None
    if report_kind == "task" and report is not None and files is not None:
        claimed = set(report["files_changed"])
        mismatch = {"claimed_not_observed": sorted(claimed - set(files)),
                    "observed_not_claimed": sorted(set(files) - claimed)}

    # A reviewer that edits what it judges, or could have without being seen, gives no verdict.
    if error is None and report_kind == "review":
        if files:
            error = ("review void: %d file(s) changed during the review, listed in "
                     "observed.files_changed (%s)" % (len(files), basis))
        elif files is None and sandbox != "read-only":
            error = ("review void: the %s sandbox could write and the files changed are "
                     "unknown (%s)" % (sandbox, basis))
        elif agent.reports_host_config and sandbox != "read-only" and turn.host_config != []:
            error = ("review void: the run left files that agy would run on the host, or they "
                     "could not be looked for; see observed.host_config")

    # the worktree's top is the root, so a run started in a subfolder of it may read its siblings
    scope_error = None
    try:
        scope_breach, scope_unjudged = judge_scope(
            turn.commands, run_dir, ([worktree["path"]] if worktree else []) + roots)
    except Exception as e:  # unknown (null), never clean ([]); the result must still be built
        scope_breach = scope_unjudged = None
        scope_error = type(e).__name__

    body = {
        "ok": error is None,
        "error": error,
        "message": message,
        "report": report,
        "observed": {"commands": turn.commands, "files_changed": files, "files_basis": basis,
                     "scope_breach": scope_breach, "scope_unjudged": scope_unjudged,
                     "scope_error": scope_error, "tool_errors": turn.tool_errors,
                     "host_config": turn.host_config},
        "mismatch": mismatch,
        "limited": turn.limited,
        "worktree": worktree,
        "run": {"exit": rc, "sandbox": sandbox, "model": model, "thread": turn.thread,
                "usage": turn.usage, "duration_s": duration, "unparsed_lines": turn.unparsed,
                "cleanup_error": turn.cleanup_error},
        "log_error": None,
    }
    body["log_error"] = log_run({
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "agent": agent.name, "host": socket.gethostname(), "cwd": cwd, "worktree": worktree, "sandbox": sandbox,
        "model": model, "report": report_kind, "ok": body["ok"], "exit": rc,
        "error": error and error[:300],
        "limited_until": turn.limited and turn.limited["until"],
        "duration_s": duration, "usage": turn.usage, "spend": agent.spend,
        "commands": len(turn.commands), "scope_breaches": None if scope_breach is None else len(scope_breach),
        "scope_unjudged": None if scope_unjudged is None else len(scope_unjudged), "files_changed": None if files is None else len(files),
        "prompt_head": prompt[:200],
    })
    return tool_result(json.dumps(body, indent=1), error is not None)


def handle_call(req_id, params):
    agent = agents().get(params.get("name"))
    if agent is None:
        send({"jsonrpc": "2.0", "id": req_id,
              "error": {"code": -32602, "message": "unknown tool: %r" % params.get("name")}})
        return
    try:
        result = run_agent(agent, params.get("arguments") or {})
    except Exception as e:  # report, never leave the call hanging
        result = tool_result("internal error: %r" % (e,), True)
    try:
        send({"jsonrpc": "2.0", "id": req_id, "result": result})
    except (OSError, ValueError) as e:  # client gone; the run is already in the log
        sys.stderr.write("cannot send result of call %r: %s\n" % (req_id, e))
    finally:
        with _calls_lock:
            _calls.discard(threading.current_thread())


class NoLimit:
    """The slot for CODEX_MCP_MAX_PARALLEL=none: entering it never waits.
    (contextlib.nullcontext would do, but needs Python 3.7.)"""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def configure():
    """Check the settings; returns a list of problems (empty when all is well)."""
    global TIMEOUT, SLOTS
    problems = []
    want = os.environ.get("CODEX_MCP_HOST")
    if want and want != socket.gethostname():
        problems.append("CODEX_MCP_HOST is %s, refusing to start on %s"
                        % (want, socket.gethostname()))
    if DEFAULT_SANDBOX not in SANDBOXES:
        problems.append("CODEX_MCP_DEFAULT_SANDBOX must be one of %s: %r"
                        % (", ".join(SANDBOXES), DEFAULT_SANDBOX))
    if AGY_BIN and AGY.model(None)[1]:
        problems.append("AGY_MCP_MODEL must name a %s* model when AGY_MCP_BIN is set (agy "
                        "models lists them): %r" % (agy.MODEL_FAMILY, AGY_MODEL))
    try:
        TIMEOUT = float(setting("CODEX_MCP_TIMEOUT"))
        if TIMEOUT <= 0:
            raise ValueError
    except ValueError:
        problems.append("CODEX_MCP_TIMEOUT must be a positive number of seconds: %r"
                        % setting("CODEX_MCP_TIMEOUT"))
    try:
        if setting("CODEX_MCP_MAX_PARALLEL") == NO_LIMIT:
            SLOTS = NoLimit()
        else:
            slots = int(setting("CODEX_MCP_MAX_PARALLEL"))
            if slots < 1:
                raise ValueError
            SLOTS = threading.Semaphore(slots)
    except ValueError:
        problems.append("CODEX_MCP_MAX_PARALLEL must be an integer >= 1 or %s: %r"
                        % (NO_LIMIT, setting("CODEX_MCP_MAX_PARALLEL")))
    try:
        with open(REPORTS_PATH) as f:
            REPORTS.update(json.load(f))
        for kind, schema in REPORTS.items():
            if not isinstance(schema.get("required"), list):
                raise ValueError("schema %r has no required list" % kind)
    except Exception as e:
        problems.append("cannot load report schemas %s: %r" % (REPORTS_PATH, e))
    try:
        with open(LIMITS_PATH) as f:
            limits = json.load(f)
        LIMITS.update(match=re.compile(limits["match"]), reset_at=re.compile(limits["reset_at"]),
                      reset_format=limits["reset_format"])
        if LIMITS["reset_at"].groups != 1:
            raise ValueError("reset_at must have exactly one group, the reset time")
        sample = datetime.datetime(2000, 1, 1, 19, 5)  # an afternoon time, with minutes
        read = datetime.datetime.strptime(sample.strftime(LIMITS["reset_format"]),
                                          LIMITS["reset_format"])
        if (read.hour, read.minute) != (sample.hour, sample.minute):
            raise ValueError("reset_format %r does not read back an hour and minute"
                             % LIMITS["reset_format"])
    except Exception as e:
        problems.append("cannot load usage-limit patterns %s: %r" % (LIMITS_PATH, e))
    return problems


def serve():
    """Answer requests until stdin closes; returns (exit code, reason)."""
    for key in sorted(DEFAULTS):  # stderr: stdout is the protocol channel
        if not os.environ.get(key):
            sys.stderr.write("[using default] %s = %s\n" % (key, DEFAULTS[key]))
    problems = configure()
    if problems:
        for p in problems:
            sys.stderr.write(p + "\n")
        return 3, "; ".join(problems)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None,
                  "error": {"code": -32700, "message": "parse error"}})
            continue
        if not isinstance(req, dict):
            send({"jsonrpc": "2.0", "id": None,
                  "error": {"code": -32600, "message": "request is not a JSON object"}})
            continue
        method, req_id = req.get("method"), req.get("id")
        if req_id is None:  # notification
            continue
        if method == "initialize":
            client = (req.get("params") or {}).get("protocolVersion") or "2025-06-18"
            send({"jsonrpc": "2.0", "id": req_id, "result": {
                "protocolVersion": client,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "codex", "version": "2"},
            }})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": [a.tool() for a in agents().values()]}})
        elif method == "tools/call":
            t = threading.Thread(target=handle_call, args=(req_id, req.get("params") or {}),
                                 daemon=True)
            with _calls_lock:
                _calls.add(t)
            t.start()
        else:
            send({"jsonrpc": "2.0", "id": req_id,
                  "error": {"code": -32601, "message": "method not found: %s" % method}})
    return finish_calls()


def finish_calls():
    """stdin has closed: cancel calls still in flight; returns (exit code, reason)."""
    with _calls_lock:
        pending = list(_calls)
    if not pending:
        return 0, "stdin closed"
    CANCEL.set()
    kill_running()
    deadline = time.monotonic() + CANCEL_GRACE
    for t in pending:
        t.join(max(0, deadline - time.monotonic()))
    stuck = sum(t.is_alive() for t in pending)
    why = "stdin closed with %d call(s) running; cancelled them" % len(pending)
    if stuck:
        why += ", %d did not finish within %ds and may be unlogged" % (stuck, CANCEL_GRACE)
    return 1, why


def main():
    try:
        code, why = serve()
    except Exception as e:  # still end with an exit line, never a bare traceback
        code, why = 1, "internal error: %r" % (e,)
    sys.stderr.write("exit: %d %s - %s\n" % (code, EXIT_NAMES[code], why))
    return code


if __name__ == "__main__":
    sys.exit(main())
