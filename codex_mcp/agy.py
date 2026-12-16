"""How to start the Antigravity CLI (agy) headless, and how to read what it did.

Pure functions: server.py runs the processes. What shapes them, each seen on agy 1.5:
- Hooks and MCP servers defined in a repo's .agents folder run on the host, outside agy's
  terminal sandbox, in a folder nobody trusted. agy has no switch for that, so a folder
  that has them is refused (host_config).
- Denying the edit tool leaves the shell able to edit, so read-only denies both.
- Where the host has no user namespaces, agy turns its sandbox off without an error; the
  permission mode in the init event is the sign.
- Its edit tool may write anywhere under /tmp, so there a run could change the .git of the
  repo it works on, whose config git runs on the host. Such folders are refused for editing
  runs (AGY_MCP_REFUSED_ROOTS), and .git is denied everywhere.
- A tool call that needs approval is denied, the run goes on, and agy exits 0 with status
  SUCCESS, so denials are read from the events.
"""

import datetime
import json
import os
import re

MODEL_FAMILY = "gemini-"  # agy also sells other vendors' models; see routing.md, reviewers
SANDBOXED = "proceed-in-sandbox"  # the permission mode, in and out: no shell without a sandbox
# No self-update: a run would replace the binary. TMPDIR, which agy may write all of, is
# held to a folder the refused roots cover.
ENV = {"AGY_CLI_DISABLE_AUTO_UPDATE": "1", "TMPDIR": "/tmp"}

# Folders agy reads customizations from, and the entries in them that are only text for the
# model. Everything else is taken to run code on the host, so a new kind is refused too.
CONFIG_DIRS = (".agents", ".agent", "_agents", "_agent")
TEXT_ONLY = {"rules", "skills", "AGENTS.md", "GEMINI.md", "rules.json", "skills.json"}
REPO_CONFIG = os.path.join(".gemini", "config.json")  # sets environment variables and folders

_EXIT = re.compile(r"Command exited with code (-?\d+)\.(?:\n|$)")  # agy gives it only as text


def repo_root(run_dir):
    """The nearest folder from run_dir up that holds a repo, or None. Found as agy finds it,
    by the .git or .jj entry, and not by asking git: where git fails, agy still looks."""
    folder = os.path.realpath(run_dir)
    while not any(os.path.lexists(os.path.join(folder, d)) for d in (".git", ".jj")):
        if folder == os.path.dirname(folder):
            return None
        folder = os.path.dirname(folder)
    return folder


def host_config(run_dir):
    """Paths agy would load that can run code outside its sandbox: in run_dir and each
    parent up to the repo root (run_dir alone outside a repo)."""
    found, folder = [], os.path.realpath(run_dir)
    last = repo_root(run_dir) or folder
    while True:
        for name in CONFIG_DIRS:
            path = os.path.join(folder, name)
            if os.path.isdir(path):
                found += [os.path.join(path, e) for e in sorted(os.listdir(path))
                          if e not in TEXT_ONLY]
            elif os.path.lexists(path):
                found.append(path)
        if os.path.lexists(os.path.join(folder, REPO_CONFIG)):
            found.append(os.path.join(folder, REPO_CONFIG))
        if folder == last:
            return found
        folder = os.path.dirname(folder)


def nameable(path):
    """Whether a permission rule, action(target), can name this path and nothing else."""
    return not set(path) & set("()*")


def settings(sandbox, readable, protected):
    """The settings for one run. Every key that decides what a run may do or spend is set,
    so the user's own settings.json cannot widen it. readable and protected (from writing)
    are folders and files besides what agy allows and denies by itself."""
    deny = ["mcp(*)", "read_url(*)", "execute_url(*)"]
    if sandbox == "read-only":
        deny += ["write_file(*)", "command(*)"]
    else:
        deny += ["write_file(%s)" % p for p in protected]
    return {"agentMode": "accept-edits", "toolPermission": SANDBOXED,
            "enableTerminalSandbox": True, "allowNonWorkspaceAccess": False,
            "useG1Credits": False, "modelProvider": "",
            "permissions": {"allow": ["read_file(%s)" % p for p in readable], "deny": deny}}


def command(binary, sandbox, prompt, model, schema_file, readable, protected):
    cmd = [binary, "--model", model, "--output-format", "stream-json", "--mode", "accept-edits",
           "--sandbox", "--disable-slash-commands",
           "--settings", json.dumps(settings(sandbox, readable, protected))]
    if schema_file:
        cmd += ["--json-schema", schema_file]
    return cmd + ["--print=" + prompt]  # one word, so a prompt starting with - is no option


def read_events(out):
    """agy's stream-json lines as a dict: init, result (None when missing), commands,
    tool_errors, unparsed."""
    init, result, unparsed, conversation = None, None, [], None
    commands, errors = {}, []  # a step is sent again as it goes on, so commands go by step
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            if line.strip():
                unparsed.append(line[:500])
            continue
        kind = ev.get("event")
        if kind == "init":
            init, conversation = ev.get("init") or {}, ev.get("conversation_id")
        elif kind == "result":
            result = ev.get("result") or {}
        elif kind == "step_update":
            step = ev.get("step_update") or {}
            if step.get("step_type") != "tool":
                continue
            info = step.get("tool_info") or {}
            if step.get("tool_name") == "run_command":
                code = _EXIT.match(info.get("output") or "")
                commands[(step.get("conversation_id"), step.get("step_index"))] = {
                    "command": (info.get("parameters") or {}).get("CommandLine"),
                    "exit_code": int(code.group(1)) if code else None}
            if info.get("error"):
                errors.append({"tool": step.get("tool_name"),
                               "error": str(info["error"].get("message"))[:500]})
    for denied in (result or {}).get("denied_actions") or []:
        errors.append({"tool": denied.get("action"),
                       "error": "denied: it needs an approval a headless run cannot ask for"})
    return {"init": init, "result": result, "conversation": conversation,
            "commands": list(commands.values()), "tool_errors": errors, "unparsed": unparsed}


def problems(events, sandbox, run_dir):
    """Why a run that ended by itself is not a success, as a list of messages."""
    init, result, found = events["init"], events["result"], []
    if init is None:
        if result is None or result.get("status") == "SUCCESS":  # else the result says why
            found.append("no init event, so where and how it ran is unknown")
    else:
        if os.path.realpath(init.get("cwd") or "/") != os.path.realpath(run_dir):
            found.append("it ran in the wrong folder: %s" % init.get("cwd"))
        if sandbox != "read-only" and init.get("permission_mode") != SANDBOXED:
            found.append("the terminal sandbox was off (permission mode %s), so no command "
                         "could run; agy needs unprivileged user namespaces"
                         % init.get("permission_mode"))
    if result is None:
        found.append("no result event")
    elif result.get("status") != "SUCCESS":
        found.append("%s: %s" % (result.get("status"), result.get("error") or "(no reason given)"))
    return found


def answer(result):
    """The final message: the structured output when a schema was asked for."""
    result = result or {}
    if result.get("structured_output") is not None:
        return json.dumps(result["structured_output"])
    return result.get("response") or None


def quota(text):
    """What "agy usage --json" says of the Gemini quota: (limited, until, unknown). limited
    and until are as usage_limit() in server.py gives them; unknown says why it cannot be
    told whether the quota is used up, else None."""
    try:
        groups = json.loads(text)["command"]["data"]["groups"]
        buckets = [b for g in groups for b in g["buckets"] if b["id"].startswith(MODEL_FAMILY)]
        empty = [b for b in buckets if b["remaining_fraction"] <= 0]
        resets = [datetime.datetime.strptime(b["reset_time"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).astimezone() for b in empty if b.get("reset_time")]
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        return None, None, "cannot read agy usage: %r" % (e,)
    if not buckets:
        return None, None, "agy usage lists no Gemini quota"
    if not empty:
        return None, None, None
    until = max(resets) if len(resets) == len(empty) else None  # one unknown reset: all unknown
    return ({"until": until and until.isoformat(),
             "said": "quota used up: " + ", ".join(b["id"] for b in empty)}, until, None)
