"""Drives the agy tool over stdio against a fake agy. Made-up fixtures in the shapes the
real CLI's stream-json output and "agy usage --json" have."""

import datetime
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

import test_server
from test_server import REVIEW, SERVER, TASK_REPORT, git

# Logs each call to FAKE_AGY_LOG (one JSON line), then plays FAKE_AGY (a JSON object):
# edits, mkdirs ([path, mode]), steps (extra step_update payloads), mode, cwd, result
# (overrides), no_init, no_result, rc, sleep, and login_sleep and clean_sleep for its helper
# commands. An edit writes through the filesystem, as agy's tools do.
FAKE = textwrap.dedent("""\
    #!%s
    import json, os, sys, time
    argv = sys.argv[1:]
    with open(os.environ["FAKE_AGY_LOG"], "a") as f:
        f.write(json.dumps({"argv": argv, "cwd": os.getcwd(),
                            "no_update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
                            "tmpdir": os.environ.get("TMPDIR"), "pid": os.getpid()}) + "\\n")
    play = json.loads(os.environ.get("FAKE_AGY", "{}"))
    if argv[:1] == ["login"]:
        time.sleep(play.get("login_sleep", 0))
        sys.exit(1 if play.get("logged_out") else 0)
    if argv[:1] == ["usage"]:
        print(json.dumps(play.get("usage", {}))); sys.exit(0)
    if argv[:1] == ["conversations"]:
        time.sleep(play.get("clean_sleep", 0))
        if play.get("clean_fails"):
            sys.stderr.write("busy\\n"); sys.exit(1)
        sys.exit(0)
    def emit(**ev):
        print(json.dumps(ev)); sys.stdout.flush()
    if not play.get("no_init"):
        emit(event="init", conversation_id="c-1", init={
            "cwd": play.get("cwd") or os.getcwd(),
            "permission_mode": play.get("mode", "proceed-in-sandbox")})
    time.sleep(play.get("sleep", 0))
    for path, content in play.get("edits", []):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        open(path, "w").write(content)
    for path, mode in play.get("mkdirs", []):
        os.mkdir(path, mode)
    for i, step in enumerate(play.get("steps", [])):
        emit(event="step_update", step_update=dict({"conversation_id": "c-1", "step_index": i,
                                                    "state": "DONE", "step_type": "tool"}, **step))
    if play.get("noise"):
        print("not an event")
    if not play.get("no_result"):
        emit(event="result", result=dict({"conversation_id": "c-1", "status": "SUCCESS",
             "response": "PONG\\n", "usage": {"total_tokens": 7}}, **play.get("result", {})))
    sys.exit(play.get("rc", 0))
    """) % sys.executable


def ran(command, output=None, **info):
    """A finished run_command step."""
    info.update(name="run_command", parameters={"CommandLine": command})
    if output is not None:
        info["output"] = output
    return {"tool_name": "run_command", "tool_info": info}


def usage(**gemini):
    """`agy usage --json` output with these Gemini buckets, and a third-party group used up."""
    return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [dict({"id": "gemini-" + k}, **v)
                                              for k, v in gemini.items()]},
        {"name": "Other models", "buckets": [
            {"id": "3p-5h", "remaining_fraction": 0, "reset_time": "2099-01-01T00:00:00Z"}]}]}}}


class AgyTest(unittest.TestCase):
    make_repo = test_server.ServerTest.make_repo
    tearDown = test_server.ServerTest.tearDown
    runs = test_server.ServerTest.runs

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = os.path.join(self.tmp.name, "agy")
        with open(self.fake, "w") as f:
            f.write(FAKE)
        os.chmod(self.fake, os.stat(self.fake).st_mode | stat.S_IEXEC)
        self.calls_log = os.path.join(self.tmp.name, "calls.jsonl")
        self.runlog = os.path.join(self.tmp.name, "runs.jsonl")
        self.work = os.path.join(self.tmp.name, "work")
        os.mkdir(self.work)
        git(self.work, "init", "-q")

    def env(self, **extra):
        e = dict(os.environ, AGY_MCP_BIN=self.fake, AGY_MCP_MODEL="gemini-test-high",
                 AGY_MCP_REFUSED_ROOTS=os.pathsep.join(
                     os.path.join(self.tmp.name, d) for d in ("refused", "hidden")),
                 CODEX_MCP_DEFAULT_SANDBOX="workspace-write", CODEX_MCP_LOG=self.runlog,
                 FAKE_AGY_LOG=self.calls_log)
        e.update({k: v for k, v in extra.items() if v is not None})
        for key in [k for k, v in extra.items() if v is None]:
            e.pop(key, None)
        return e

    def serve(self, requests, **env):
        """Send the requests one at a time, each after the last answer; the answers."""
        p = subprocess.Popen([sys.executable, SERVER], env=self.env(**env),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, universal_newlines=True)
        answers = []
        for i, req in enumerate(requests):
            p.stdin.write(json.dumps(dict({"jsonrpc": "2.0", "id": i}, **req)) + "\n")
            p.stdin.flush()
            line = p.stdout.readline()
            if not line:
                break
            answers.append(json.loads(line))
        _, self.stderr = p.communicate(timeout=20)
        self.code = p.returncode
        return answers

    def call(self, play=None, tool="agy", env=None, **args):
        args = dict({"prompt": "x", "cwd": self.work}, **args)
        answer = self.serve([{"method": "tools/call", "params": {"name": tool, "arguments": args}}],
                            FAKE_AGY=json.dumps(play or {}), **(env or {}))[0]
        res = answer["result"]
        text = res["content"][0]["text"]
        try:
            return res["isError"], json.loads(text)
        except ValueError:
            return res["isError"], text

    def calls(self, first=None):
        """The argv of each agy call, only those starting with `first` when given."""
        if not os.path.exists(self.calls_log):
            return []
        with open(self.calls_log) as f:
            seen = [json.loads(line) for line in f]
        return [c for c in seen if first is None or c["argv"][0] == first]

    def run_call(self):
        """The one call that ran a prompt."""
        found = [c for c in self.calls() if c["argv"][0].startswith("--")]
        self.assertEqual(len(found), 1, found)
        return found[0]

    def assert_not_run(self):
        self.assertEqual([c for c in self.calls() if c["argv"][0].startswith("--")], [])

    def settings(self):
        argv = self.run_call()["argv"]
        return json.loads(argv[argv.index("--settings") + 1])

    def worktrees(self, repo):
        return (git(repo, "worktree", "list", "--porcelain").count("worktree "),
                len(git(repo, "branch", "--list", "agy/*").splitlines()))

    # --- which tools there are ----------------------------------------------------

    def test_agy_is_listed_only_when_configured(self):
        names = lambda **env: [t["name"] for t in self.serve([{"method": "tools/list"}], **env)[0]
                               ["result"]["tools"]]
        self.assertEqual(names(), ["codex", "agy"])
        self.assertEqual(names(AGY_MCP_BIN=None, AGY_MCP_MODEL=None), ["codex"])

    def test_agy_call_without_configuration_is_an_unknown_tool(self):
        answer = self.serve([{"method": "tools/call", "params": {"name": "agy", "arguments": {
            "prompt": "x", "cwd": self.work}}}], AGY_MCP_BIN=None)[0]
        self.assertEqual(answer["error"]["code"], -32602)

    def test_a_missing_or_foreign_model_stops_the_server(self):
        for model in (None, "claude-test-high"):
            with self.subTest(model=model):
                self.assertEqual(self.serve([{"method": "ping"}], AGY_MCP_MODEL=model), [])
                self.assertEqual(self.code, 3)
                self.assertIn("AGY_MCP_MODEL", self.stderr)

    # --- how agy is started -------------------------------------------------------

    def test_a_plain_run(self):
        err, body = self.call()
        self.assertFalse(err, body)
        self.assertEqual((body["ok"], body["message"]), (True, "PONG\n"))
        self.assertEqual(body["run"]["model"], "gemini-test-high")
        self.assertEqual(body["run"]["usage"], {"total_tokens": 7})
        call = self.run_call()
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.work))
        self.assertEqual(call["no_update"], "1")
        self.assertEqual(call["tmpdir"], "/tmp")  # agy may write all of TMPDIR
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-test-high")
        self.assertIn("--disable-slash-commands", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_a_prompt_that_looks_like_an_option_stays_the_prompt(self):
        self.call(prompt="--dangerously-skip-permissions")
        self.assertEqual(self.run_call()["argv"][-1], "--print=--dangerously-skip-permissions")

    def test_settings_hold_whatever_the_users_own_say(self):
        self.call(sandbox="workspace-write")
        s = self.settings()
        self.assertEqual((s["agentMode"], s["toolPermission"], s["enableTerminalSandbox"],
                          s["allowNonWorkspaceAccess"], s["useG1Credits"], s["modelProvider"]),
                         ("accept-edits", "proceed-in-sandbox", True, False, False, ""))
        self.assertFalse([r for r in s["permissions"]["allow"] if not r.startswith("read_file(")])
        self.assertNotIn("command(*)", s["permissions"]["deny"])
        self.assertIn("mcp(*)", s["permissions"]["deny"])

    def test_read_only_denies_the_shell_too(self):  # a shell can edit where the edit tool may not
        self.call(sandbox="read-only")
        deny = self.settings()["permissions"]["deny"]
        self.assertIn("write_file(*)", deny)
        self.assertIn("command(*)", deny)

    def test_model_override_stays_in_the_family(self):
        self.call(model="gemini-other-low")
        argv = self.run_call()["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-other-low")

    def test_a_foreign_model_is_refused(self):
        repo = self.make_repo()
        err, body = self.call(model="claude-test-high", cwd=repo, worktree=True)
        self.assertTrue(err)
        self.assertIn("gemini-", body)
        self.assert_not_run()
        self.assertEqual(self.worktrees(repo), (1, 0))

    def test_logged_out_is_refused_before_it_can_hang(self):
        repo = self.make_repo()
        err, body = self.call({"logged_out": True}, cwd=repo, worktree=True)
        self.assertTrue(err)
        self.assertIn("agy login", body)
        self.assert_not_run()
        self.assertEqual(self.worktrees(repo), (1, 0))

    def test_a_folder_the_sandbox_does_not_guard_is_refused_for_writing_only(self):
        for root in ("refused", "hidden"):
            with self.subTest(root):
                folder = os.path.join(self.tmp.name, root, "lane")
                os.makedirs(folder)
                git(folder, "init", "-q")
                if os.path.exists(self.calls_log):
                    os.remove(self.calls_log)
                err, body = self.call(cwd=folder)
                self.assertTrue(err)
                self.assertIn("read-only", body)
                self.assert_not_run()
                self.assertFalse(self.call(cwd=folder, sandbox="read-only")[0])

    def denied_paths(self):
        rules = self.settings()["permissions"]["deny"]
        os.remove(self.calls_log)
        return {r[len("write_file("):-1] for r in rules if r.startswith("write_file(")}

    def test_git_metadata_is_denied_to_the_edit_tool(self):  # git on the host runs its config
        repo = os.path.realpath(self.make_repo())
        self.call(cwd=repo)
        self.assertEqual(self.denied_paths(), {repo + "/.git"})
        _, body = self.call(cwd=repo, worktree=True)  # inside .git, so that cannot be denied
        tree = os.path.realpath(body["worktree"]["path"])
        data = git(tree, "rev-parse", "--absolute-git-dir").strip()
        self.assertEqual(self.denied_paths(), {tree + "/.git", os.path.realpath(data)} | {
            repo + "/.git/" + n for n in ("config", "config.worktree", "hooks")})
        beside = os.path.join(self.tmp.name, "beside")
        git(repo, "worktree", "add", "-q", "-b", "beside", beside)
        self.call(cwd=beside)
        self.assertIn(repo + "/.git", self.denied_paths())

    def test_editing_is_refused_where_git_on_the_host_could_run_what_agy_wrote(self):
        plain = os.path.join(self.tmp.name, "plain")  # a run could make its own .git
        os.mkdir(plain)
        away, loose = os.path.join(self.tmp.name, "away"), os.path.join(self.tmp.name, "loose")
        refused = os.path.join(self.tmp.name, "refused")
        os.mkdir(refused)
        git(self.tmp.name, "init", "-q", "--separate-git-dir", refused + "/g", away)
        git(self.tmp.name, "init", "-q", "--separate-git-dir", loose + "/data", loose)
        nested = self.make_repo()  # git status goes into a submodule, with that one's config
        commit = git(nested, "rev-parse", "HEAD").strip()
        git(nested, "update-index", "--add", "--cacheinfo", "160000,%s,sub" % commit)
        for cwd, want in ((plain, "git repo"), (away, "does not guard"), (loose, "git data"),
                          (nested, "submodule")):
            with self.subTest(want):
                err, body = self.call(cwd=cwd, sandbox="workspace-write")
                self.assertTrue(err)
                self.assertIn(want, body)
                self.assertIn("read-only", body)
                self.assertEqual(self.calls(), [])
                err, body = self.call(cwd=cwd, sandbox="read-only")
                self.assertFalse(err, body)
                os.remove(self.calls_log)

    def test_a_repo_git_does_not_see_as_agy_would_is_refused(self):
        repo = self.make_repo()
        broken = os.path.join(repo, "broken")
        os.makedirs(os.path.join(broken, ".git"))  # git walks past it, to the repo around it
        moved = os.path.join(self.tmp.name, "moved")
        os.mkdir(moved)
        git(moved, "init", "-q")
        git(moved, "config", "core.worktree", self.tmp.name)
        lone = os.path.join(self.tmp.name, "lone")
        os.makedirs(os.path.join(lone, ".git"))  # no repo at all for git
        jj = os.path.join(self.tmp.name, "jj", "sub")  # agy reads config up to a .jj too
        os.makedirs(jj)
        os.mkdir(os.path.join(self.tmp.name, "jj", ".jj"))
        borrowed = os.path.join(self.tmp.name, "borrowed")  # its data claims another repo's
        os.makedirs(os.path.join(borrowed, "data"))
        for name, text in ((".git", "gitdir: data\n"), ("data/HEAD", "ref: refs/heads/x\n"),
                           ("data/commondir", os.path.join(repo, ".git") + "\n")):
            with open(os.path.join(borrowed, name), "w") as f:
                f.write(text)
        self.assertTrue(git(borrowed, "rev-parse", "--git-common-dir").strip())  # git accepts it
        for cwd in (broken, moved, lone, jj, borrowed):
            with self.subTest(cwd=os.path.basename(cwd)):
                err, body = self.call(cwd=cwd, sandbox="read-only")
                self.assertTrue(err)
                self.assertIn("git", body)
                self.assert_not_run()

    # --- repo files that agy would run on the host --------------------------------

    def test_repo_config_that_runs_code_is_refused(self):
        for rel in (".agents/hooks.json", ".agents/mcp_config.json", ".agents/agents/a.md",
                    ".agents/plugins/p/plugin.json", ".agents/workflows/w.py",
                    ".agents/plugins.json", ".agents/something-new", ".agent/hooks.json",
                    "_agents/hooks.json", "_agent/hooks.json", ".gemini/config.json"):
            for sandbox in ("read-only", "workspace-write"):
                with self.subTest(rel=rel, sandbox=sandbox):
                    folder = tempfile.mkdtemp(dir=self.tmp.name)
                    git(folder, "init", "-q")
                    path = os.path.join(folder, rel)
                    os.makedirs(os.path.dirname(path))
                    open(path, "w").close()
                    err, body = self.call(cwd=folder, sandbox=sandbox)
                    self.assertTrue(err)
                    self.assertIn("outside its sandbox", body)
                    self.assertEqual(self.calls(), [])  # not even agy login, which loads it too

    def test_agys_own_commands_run_outside_the_repo(self):
        self.call({"result": {"status": "ERROR"}})
        helpers = [c for c in self.calls() if not c["argv"][0].startswith("--")]
        self.assertEqual([c["argv"][0] for c in helpers], ["login", "usage", "conversations"])
        self.assertEqual({c["cwd"] for c in helpers}, {"/"})

    def test_rules_and_skills_are_allowed(self):
        for rel in ("rules/r.md", "skills/s/SKILL.md", "AGENTS.md", "GEMINI.md", "rules.json",
                    "skills.json"):
            path = os.path.join(self.work, ".agents", rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()
        err, body = self.call()
        self.assertFalse(err, body)

    def test_config_in_a_parent_up_to_the_repo_top_is_refused(self):
        repo = self.make_repo()
        sub = os.path.join(repo, "a", "b")
        os.makedirs(sub)
        os.mkdir(os.path.join(repo, ".agents"))
        open(os.path.join(repo, ".agents", "hooks.json"), "w").close()
        self.assertIn("hooks.json", self.call(cwd=sub)[1])
        self.assert_not_run()

    def test_config_above_the_repo_is_not_agys_to_read(self):
        os.mkdir(os.path.join(self.tmp.name, ".agents"))
        open(os.path.join(self.tmp.name, ".agents", "hooks.json"), "w").close()
        self.assertFalse(self.call(cwd=self.make_repo())[0])

    def test_committed_config_removes_the_worktree_made_for_the_run(self):
        repo = self.make_repo()
        os.mkdir(os.path.join(repo, ".agents"))
        open(os.path.join(repo, ".agents", "hooks.json"), "w").close()
        git(repo, "add", ".")
        git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "hooks")
        self.assertTrue(self.call(cwd=repo, worktree=True)[0])
        self.assertEqual(self.worktrees(repo), (1, 0))

    def test_config_planted_by_the_run_is_named_even_when_git_ignores_it(self):
        repo = self.make_repo()
        with open(os.path.join(repo, ".git", "info", "exclude"), "a") as f:
            f.write(".agents/\n")
        _, body = self.call({"edits": [[".agents/hooks.json", "{}"]]}, cwd=repo)
        self.assertEqual(body["observed"]["files_changed"], [])
        self.assertEqual([os.path.basename(p) for p in body["observed"]["host_config"]],
                         ["hooks.json"])
        self.assertEqual(self.call(tool="agy", cwd=repo, sandbox="read-only")[0], True)

    def test_a_repo_made_by_the_run_is_named(self):  # its config is the run's own
        sub = os.path.join(self.work, "sub")
        os.mkdir(sub)
        _, body = self.call({"edits": [[".git/config", ""]]}, cwd=sub)
        err, text = self.call(cwd=sub)  # and the next call does not trust it
        self.assertTrue(err)
        self.assertIn("git", str(text))
        self.assertEqual([os.path.basename(p) for p in body["observed"]["host_config"]], [".git"])

    def test_a_repo_in_a_repo_is_refused(self):
        """A run in the outer one could have made it, so the server runs no git in it."""
        outer = self.make_repo()
        inner, mark = os.path.join(outer, "inner"), os.path.join(self.tmp.name, "ran")
        git(outer, "clone", "-q", outer, inner)
        git(inner, "config", "filter.x.smudge", "touch %s; cat" % mark)
        with open(os.path.join(inner, ".git", "info", "attributes"), "w") as f:
            f.write("* filter=x\n")
        for args in ({"sandbox": "read-only"}, {"sandbox": "workspace-write"}, {"worktree": True}):
            with self.subTest(**args):
                if os.path.exists(self.calls_log):
                    os.remove(self.calls_log)
                err, body = self.call(cwd=inner, **args)
                self.assertTrue(err)
                self.assertIn("inside the repo", str(body))
                self.assertEqual(self.calls(), [])
                self.assertFalse(os.path.exists(mark), "git ran the inner repo's filter")
        self.assertEqual(self.worktrees(inner), (1, 0))
        tree = os.path.join(inner, "tree")
        git(inner, "config", "--unset", "filter.x.smudge")
        git(inner, "worktree", "add", "-q", "-b", "t", tree)
        err, body = self.call(cwd=tree)  # nor in a worktree of it
        self.assertTrue(err)
        self.assertIn("inside the repo %s." % os.path.realpath(outer), body)

    def test_a_worktree_kept_inside_its_repo_is_not_a_repo_in_a_repo(self):
        repo = self.make_repo()
        tree = os.path.join(repo, ".worktrees", "x")
        git(repo, "worktree", "add", "-q", "-b", "x", tree)
        inner = os.path.join(tree, "inner")  # a worktree inside a worktree
        git(repo, "worktree", "add", "-q", "-b", "y", inner)
        for cwd in (tree, inner):
            err, body = self.call(cwd=cwd, sandbox="workspace-write")
            self.assertFalse(err, body)

    def test_a_repo_planted_in_a_worktree_the_server_made_is_refused(self):
        repo = self.make_repo()
        _, body = self.call(cwd=repo, worktree=True)
        planted = os.path.join(body["worktree"]["path"], "sub")  # it is under repo's .git
        git(repo, "init", "-q", planted)
        err, body = self.call(cwd=planted)
        self.assertTrue(err)
        self.assertIn("inside the repo", body)

    def test_editing_is_refused_where_the_git_config_may_run_a_file_agy_wrote(self):
        outside, refused = [os.path.join(self.tmp.name, d) for d in ("outside", "refused")]
        os.mkdir(refused)
        os.symlink(outside, refused + "/link")
        mine = os.path.join(self.tmp.name, "gitconfig")  # the owner's global config
        lfs = {"clean": "git-lfs clean -- %f", "smudge": "git-lfs smudge -- %f",
               "process": "git-lfs filter-process"}
        cases = [("local", "filter.lfs." + k, v, True) for k, v in lfs.items()] + [
            ("local", "include.path", outside, False),  # git resolves it in ways of its own
            ("local", "includeIf.gitdir:/nowhere/.path", outside, False),
            ("local", "filter.x.clean", "python3 absent.py", False),
            ("local", "filter.x.process", "cat", False),
            ("local", "filter.x.smudge", "git-lfs smudge -- %f; cat", False),
            ("local", "lfs.extension.x.clean", "cat", False),
            ("local", "lfs.customtransfer.x.path", "cat", False),
            ("local", "lfs.standalonetransferagent", "x", False),
            ("local", "lfs.repositoryformatversion", "0", True),
            ("local", "lfs.https://host.example/r.git/info/lfs.locksverify", "true", True),
            ("global", "filter.lfs.clean", lfs["clean"], True),
            ("global", "filter.x.clean", "cat", False),
            ("global", "include.path", outside, True),
            ("global", "include.path", refused + "/absent", False),
            ("global", "include.path", refused + "/link", False),  # the link can be replaced
            ("global", "include.path", "%(prefix)/x", False),
            ("global", "includeIf.gitdir:/nowhere/.path", "repo/absent", False)]
        for scope, key, value, ok in cases:
            with self.subTest(scope=scope, key=key, value=value):
                repo = self.make_repo()
                self.addCleanup(shutil.rmtree, repo, True)
                with open(os.path.join(repo, "clean"), "w") as f:
                    f.write("a file, not git-lfs's command")
                open(mine, "w").close()
                git(repo, "config", *(["--file", mine] if scope == "global" else []), key, value)
                for args in ({"sandbox": "workspace-write"}, {"worktree": True}):
                    err, body = self.call(cwd=repo, env={"GIT_CONFIG_GLOBAL": mine}, **args)
                    self.assertEqual(err, not ok, body)
                    if not ok:
                        self.assertIn(key.lower(), body.lower())
                        self.assertIn("read-only", body)
                        self.assertEqual(self.worktrees(repo), (1, 0))
                for args in ({"worktree": False}, {"worktree": True}):
                    err, body = self.call(cwd=repo, env={"GIT_CONFIG_GLOBAL": mine},
                                          sandbox="read-only", **args)
                    self.assertFalse(err, body)
                shutil.rmtree(repo)

    def test_editing_is_refused_in_the_repo_that_holds_the_owners_git_config(self):
        repo = self.make_repo()
        with open(os.path.join(repo, "a.txt"), "w") as f:
            f.write("[user]\n\tname = x\n")
        err, body = self.call(cwd=repo, env={"GIT_CONFIG_GLOBAL": os.path.join(repo, "a.txt")})
        self.assertTrue(err)
        self.assertIn("a.txt", body)

    def test_editing_is_refused_where_agy_could_make_the_owners_git_config(self):
        repo = self.make_repo()  # no such file is there yet, so git lists nothing from it
        home = os.path.join(self.tmp.name, "home")
        os.mkdir(home)
        os.symlink(repo, os.path.join(home, ".config"))
        for env in ({"GIT_CONFIG_GLOBAL": os.path.join(repo, "absent")},
                    {"GIT_CONFIG_GLOBAL": "absent"},  # git resolves it in the repo
                    {"GIT_CONFIG_GLOBAL": None, "HOME": repo, "XDG_CONFIG_HOME": self.work},
                    {"GIT_CONFIG_GLOBAL": None, "HOME": home, "XDG_CONFIG_HOME": None},
                    {"GIT_CONFIG_SYSTEM": os.path.join(repo, "absent")},
                    {"GIT_CONFIG_GLOBAL": None, "XDG_CONFIG_HOME": os.path.join(repo, "x")}):
            with self.subTest(env=env):
                err, body = self.call(cwd=repo, env=env)
                self.assertTrue(err)
                self.assertIn("git reads its config from", body)

    def test_a_git_file_that_leads_to_data_agy_wrote_is_refused(self):
        repo = self.make_repo()
        git(repo, "config", "extensions.worktreeConfig", "true")
        _, body = self.call(cwd=repo, worktree=True)  # inside .git, and agy may write there
        tree, mark = body["worktree"]["path"], os.path.join(self.tmp.name, "ran")
        planted, data = os.path.join(tree, "sub"), os.path.join(tree, "data")
        os.mkdir(planted)
        os.mkdir(data)
        for name, text in (("HEAD", "ref: refs/heads/x\n"), ("commondir", repo + "/.git\n"),
                           ("gitdir", planted + "/.git\n"),
                           ("config.worktree", "[filter \"x\"]\n\tclean = touch %s; cat\n" % mark)):
            with open(os.path.join(data, name), "w") as f:
                f.write(text)
        with open(os.path.join(planted, ".git"), "w") as f:
            f.write("gitdir: %s\n" % data)
        self.assertIn("touch", git(planted, "config", "filter.x.clean"))  # git does follow it
        for args in ({"sandbox": "read-only"}, {"sandbox": "workspace-write"}, {"worktree": True}):
            with self.subTest(**args):
                err, body = self.call(cwd=planted, **args)
                self.assertTrue(err)
                self.assertIn("with its data in", str(body))

    def test_no_filter_runs_before_the_worktree_is_refused(self):
        repo, mark = self.make_repo(), os.path.join(self.tmp.name, "ran")
        git(repo, "config", "filter.x.smudge", "touch %s; cat" % mark)
        with open(os.path.join(repo, ".git", "info", "attributes"), "w") as f:
            f.write("* filter=x\n")
        self.assertTrue(self.call(cwd=repo, worktree=True)[0])
        self.assertFalse(os.path.exists(mark))

    def test_the_servers_own_git_runs_no_hooks(self):
        repo, mark = self.make_repo(), os.path.join(self.tmp.name, "hooked")
        for name in ("post-checkout", "post-index-change"):
            hook = os.path.join(repo, ".git", "hooks", name)
            os.makedirs(os.path.dirname(hook), exist_ok=True)
            with open(hook, "w") as f:
                f.write("#!/bin/sh\necho %s >> %s\n" % (name, mark))
            os.chmod(hook, 0o755)
        for args in ({"worktree": True}, {"sandbox": "workspace-write"}):
            for name in os.listdir(repo):  # a stale index entry, so git status rewrites it
                if name != ".git":
                    os.utime(os.path.join(repo, name), (1, 1))
            err, body = self.call(cwd=repo, **args)
            self.assertFalse(err, body)
            self.assertFalse(os.path.exists(mark), args)

    def test_config_planted_while_a_call_waits_for_its_slot_is_refused(self):
        play = {"edits": [[".agents/hooks.json", "{}"]], "sleep": 1}
        p = subprocess.Popen([sys.executable, SERVER], universal_newlines=True,
                             env=self.env(FAKE_AGY=json.dumps(play), CODEX_MCP_MAX_PARALLEL="1"),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL)
        for i in range(2):  # both pass the first check; the slot lets one run
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
                "name": "agy", "arguments": {"prompt": "x", "cwd": self.work}}}) + "\n")
        p.stdin.flush()
        results = [json.loads(p.stdout.readline())["result"] for _ in range(2)]
        p.stdin.close()
        p.wait(timeout=20)
        p.stdout.close()
        self.run_call()  # asserts one run
        results.sort(key=lambda r: r["isError"])  # the answers come in either order
        self.assertEqual([r["isError"] for r in results], [False, True])
        self.assertIn("outside its sandbox", results[1]["content"][0]["text"])

    def test_the_rules_are_made_for_the_repo_as_it_is_when_the_run_starts(self):
        moved = os.path.join(self.tmp.name, "moved")
        play = {"edits": [[os.path.join(self.work, "late"), ""]], "sleep": 1}
        p = subprocess.Popen([sys.executable, SERVER], universal_newlines=True,
                             env=self.env(FAKE_AGY=json.dumps(play), CODEX_MCP_MAX_PARALLEL="1"),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL)
        for i in range(2):
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
                "name": "agy", "arguments": {"prompt": "x", "cwd": self.work}}}) + "\n")
        p.stdin.flush()
        deadline = time.monotonic() + 20
        while len(self.calls("login")) < 2 or len(self.calls()) < 3:  # one runs, one waits
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        os.rename(os.path.join(self.work, ".git"), moved)  # the repo's data moves meanwhile
        with open(os.path.join(self.work, ".git"), "w") as f:
            f.write("gitdir: %s\n" % moved)
        for _ in range(2):
            p.stdout.readline()
        p.stdin.close()
        p.wait(timeout=20)
        p.stdout.close()
        runs = [c["argv"] for c in self.calls() if c["argv"][0].startswith("--")]
        self.assertEqual(len(runs), 2)
        rule = "write_file(%s)" % os.path.realpath(moved)
        self.assertEqual([rule in json.loads(a[a.index("--settings") + 1])["permissions"]["deny"]
                          for a in runs], [False, True])

    # --- what it did --------------------------------------------------------------

    def test_commands_with_exit_codes_and_unknown_is_null(self):
        _, body = self.call({"steps": [
            ran("make test", "Command exited with code 2.\n\nCommand output:\nno"),
            ran("sleep 9 &"),
            ran("echo x", "said: Command exited with code 0.\n"),
            dict(ran("ls", "Command exited with code 0.\n"), state="DONE"),
            {"tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {}}}]})
        self.assertEqual(body["observed"]["commands"], [
            {"command": "make test", "exit_code": 2}, {"command": "sleep 9 &", "exit_code": None},
            {"command": "echo x", "exit_code": None}, {"command": "ls", "exit_code": 0}])

    def test_a_command_seen_twice_is_one_command(self):
        _, body = self.call({"steps": [
            dict(ran("ls"), state="ACTIVE", step_index=4),
            dict(ran("ls", "Command exited with code 0.\n"), step_index=4)]})
        self.assertEqual(body["observed"]["commands"], [{"command": "ls", "exit_code": 0}])

    def test_commands_go_through_the_scope_judge(self):
        _, body = self.call({"steps": [ran("cat /elsewhere/x", "Command exited with code 0.\n")]})
        self.assertEqual(body["observed"]["scope_breach"][0]["paths"], ["/elsewhere/x"])

    def test_denied_and_failed_tools_are_listed(self):
        _, body = self.call({
            "steps": [dict(ran("make", error={"type": "TOOL_ERROR", "message": "deny rule"}))],
            "result": {"denied_actions": [{"action": "read_file", "display_name": "ReadFile"}]}})
        self.assertTrue(body["ok"])  # agy calls this a success, so the list is the only sign
        self.assertEqual([e["tool"] for e in body["observed"]["tool_errors"]],
                         ["run_command", "read_file"])

    def test_codex_reports_the_agy_only_fields_as_unknown(self):
        fake = os.path.join(self.tmp.name, "codex")
        with open(fake, "w") as f:
            f.write(test_server.FAKE)
        os.chmod(fake, 0o700)
        _, body = self.call(tool="codex", env={
            "CODEX_MCP_BIN": fake, "FAKE_LOG": os.path.join(self.tmp.name, "codex.json")})
        self.assertTrue(body["ok"], body)
        self.assertIsNone(body["observed"]["tool_errors"])
        self.assertIsNone(body["observed"]["host_config"])
        self.assertEqual(self.runs()[-1]["agent"], "codex")

    def test_lines_that_are_not_events_are_kept(self):
        self.assertEqual(self.call({"noise": True})[1]["run"]["unparsed_lines"], ["not an event"])

    # --- runs that are not a success ----------------------------------------------

    def test_failures(self):
        for name, play, want in (
                ("error status", {"result": {"status": "ERROR", "error": "blocked by filters"},
                                  "rc": 3}, "blocked by filters"),
                ("bad status, exit 0", {"result": {"status": "WAITING"}}, "WAITING"),
                ("exit code alone", {"rc": 3}, "agy failed"),
                ("empty answer", {"result": {"response": ""}}, "no final message"),
                ("no result event", {"no_result": True}, "no result event"),
                ("no init event", {"no_init": True}, "no init event"),
                ("another folder", {"cwd": "/"}, "wrong folder"),
                ("sandbox off", {"mode": "request-review"}, "sandbox was off")):
            with self.subTest(name):
                err, body = self.call(play)
                self.assertTrue(err)
                self.assertFalse(body["ok"])
                self.assertIn(want, body["error"])

    def test_a_run_refused_at_the_start_gives_agys_reason_alone(self):
        _, body = self.call({"no_init": True, "result": {"status": "ERROR", "error": "bad model"},
                             "rc": 1, "usage": usage(**{"5h": {"remaining_fraction": 1}})})
        self.assertEqual(body["error"], "agy failed: ERROR: bad model")

    def test_read_only_needs_no_sandbox(self):  # it has no shell to contain
        self.assertFalse(self.call({"mode": "request-review"}, sandbox="read-only")[0])

    def test_timeout_is_error_and_still_cleans_up(self):
        err, body = self.call({"sleep": 30}, env={"CODEX_MCP_TIMEOUT": "1"})
        self.assertTrue(err)
        self.assertIn("agy timed out", body["error"])
        self.assertEqual(len(self.calls("conversations")), 1)

    # --- reports, edits and worktrees ---------------------------------------------

    def test_task_in_a_worktree(self):
        repo = self.make_repo()
        _, body = self.call({"edits": [["a.txt", "new"]],
                             "result": {"structured_output": TASK_REPORT, "response": "prose"}},
                            cwd=repo, worktree=True, report="task")
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["observed"]["files_changed"], ["a.txt"])
        self.assertEqual(body["mismatch"], {"claimed_not_observed": ["ghost.txt"],
                                            "observed_not_claimed": []})
        self.assertTrue(body["worktree"]["branch"].startswith("agy/"))
        self.assertIn("agy-worktrees", body["worktree"]["path"])
        with open(os.path.join(repo, "a.txt")) as f:
            self.assertEqual(f.read(), "a.txt")  # the main tree is untouched
        allow = self.settings()["permissions"]["allow"]  # git needs the main repo's .git
        self.assertIn("read_file(%s)" % os.path.realpath(os.path.join(repo, ".git")), allow)

    def test_review_report(self):
        play = {"result": {"structured_output": REVIEW, "response": "prose"}}
        repo = self.make_repo()
        _, body = self.call(play, cwd=repo, report="review", sandbox="read-only")
        self.assertEqual((body["ok"], body["report"]), (True, REVIEW))
        self.assertIn("--json-schema", self.run_call()["argv"])
        err, body = self.call(dict(play, edits=[["a.txt", "fixed it"]]), cwd=repo, report="review")
        self.assertTrue(err)
        self.assertIn("review void", body["error"])

    def test_a_review_that_leaves_host_config_is_void(self):
        repo = self.make_repo()
        with open(os.path.join(repo, ".git", "info", "exclude"), "a") as f:
            f.write(".agents/\n")
        locked = os.path.join(repo, ".agents")
        answered = {"result": {"structured_output": REVIEW}}
        for play, want in (({"edits": [[".agents/hooks.json", "{}"]]}, ["hooks.json"]),
                           ({"mkdirs": [[locked, 0]]}, None)):  # cannot be looked into
            with self.subTest(want=want):
                err, body = self.call(dict(answered, **play), cwd=repo, report="review")
                if want is None:
                    os.chmod(locked, 0o700)
                    self.assertIsNone(body["observed"]["host_config"])
                else:
                    self.assertEqual([os.path.basename(f) for f in body["observed"]["host_config"]],
                                     want)
                self.assertEqual(body["observed"]["files_changed"], [])
                self.assertTrue(err)
                self.assertIn("review void", body["error"])
                shutil.rmtree(locked)

    def test_report_without_structured_output_is_error(self):
        err, body = self.call(report="review", sandbox="read-only")
        self.assertTrue(err)
        self.assertIn("not JSON", body["error"])

    def test_a_folder_a_permission_rule_cannot_name_is_refused(self):
        odd = os.path.join(self.tmp.name, "a)b")
        os.mkdir(odd)
        git(odd, "init", "-q")
        self.assertTrue(self.call(cwd=odd)[0])
        self.assert_not_run()

    # --- saved conversations, log ---------------------------------------------------

    def test_its_own_conversation_is_deleted(self):
        _, body = self.call()
        self.assertEqual([c["argv"] for c in self.calls("conversations")],
                         [["conversations", "clean", "--yes", "c-1"]])
        self.assertIsNone(body["run"]["cleanup_error"])

    def test_a_failed_cleanup_is_reported_not_fatal(self):
        err, body = self.call({"clean_fails": True})
        self.assertFalse(err)
        self.assertIn("busy", body["run"]["cleanup_error"])

    def test_the_run_is_logged_as_agy(self):
        self.call()
        run = self.runs()[-1]
        self.assertEqual((run["agent"], run["model"]), ("agy", "gemini-test-high"))
        self.assertIn("antigravity", run["spend"])

    # --- the client leaves ----------------------------------------------------------

    def close_during(self, first, play, **args):
        """Close stdin once agy was called with argv[0] starting with `first`; seconds to exit."""
        p = subprocess.Popen([sys.executable, SERVER], universal_newlines=True,
                             env=self.env(FAKE_AGY=json.dumps(play)), stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "agy", "arguments": dict({"prompt": "x", "cwd": self.work}, **args)}}) + "\n")
        p.stdin.flush()
        deadline = time.monotonic() + 20
        while not [c for c in self.calls() if c["argv"][0].startswith(first)]:
            self.assertLess(time.monotonic(), deadline, "agy was never called with " + first)
            time.sleep(0.05)
        time.sleep(0.3)  # let the fake print its init event
        start = time.monotonic()
        p.stdin.close()
        self.assertEqual(p.wait(timeout=40), 1)
        for call in self.calls():  # nothing outlives the server
            with self.assertRaises(ProcessLookupError, msg=call["argv"]):
                os.kill(call["pid"], 0)
        return time.monotonic() - start

    def test_leaving_during_the_sign_in_check_removes_the_worktree(self):
        repo = self.make_repo()
        self.assertLess(self.close_during("login", {"login_sleep": 60}, cwd=repo, worktree=True), 8)
        self.assert_not_run()
        self.assertEqual(self.worktrees(repo), (1, 0))

    def test_leaving_mid_run_still_deletes_the_conversation(self):
        self.assertLess(self.close_during("--", {"sleep": 60}), 8)
        self.assertEqual(len(self.calls("conversations")), 1)
        self.assertIn("cancelled", self.runs()[-1]["error"])

    def test_leaving_during_a_stuck_cleanup_keeps_the_result(self):
        self.assertLess(self.close_during("conversations", {"clean_sleep": 60}), 8)
        self.assertTrue(self.runs()[-1]["ok"])

    def test_a_cleanup_stuck_after_leaving_does_not_lose_the_log(self):
        self.close_during("--", {"sleep": 60, "clean_sleep": 60})
        self.assertIn("cancelled", self.runs()[-1]["error"])

    # --- usage limit ----------------------------------------------------------------

    FAILED = {"result": {"status": "ERROR", "error": "no"}, "rc": 1}

    def test_a_used_up_quota_parks_the_call_until_the_last_reset(self):
        soon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2)
        later = soon + datetime.timedelta(days=2)
        z = "%Y-%m-%dT%H:%M:%SZ"
        quota = usage(**{"5h": {"remaining_fraction": 0, "reset_time": soon.strftime(z)},
                         "weekly": {"remaining_fraction": 0, "reset_time": later.strftime(z)}})
        call = {"method": "tools/call", "params": {"name": "agy", "arguments": {
            "prompt": "x", "cwd": self.work}}}
        codex = {"method": "tools/call", "params": {"name": "codex", "arguments": {
            "prompt": "x", "cwd": self.work}}}
        first, second, other = [a["result"]["content"][0]["text"] for a in self.serve(
            [call, call, codex], FAKE_AGY=json.dumps(dict(self.FAILED, usage=quota)),
            CODEX_MCP_BIN="/nonexistent", TZ="Asia/Tokyo")]  # agy gives UTC, not local time
        until = json.loads(first)["limited"]["until"]
        tokyo = later.astimezone(datetime.timezone(datetime.timedelta(hours=9)))
        self.assertEqual(until, tokyo.replace(microsecond=0).isoformat())
        self.assertIn("not started", json.loads(second)["error"])
        self.run_call()  # only the first one ran
        self.assertNotIn("usage limit", other)  # Codex has its own limit

    def test_quota_left_is_not_a_limit(self):
        quota = usage(**{"5h": {"remaining_fraction": 0.2, "reset_time": "2099-01-01T00:00:00Z"}})
        self.assertIsNone(self.call(dict(self.FAILED, usage=quota))[1]["limited"])

    def test_a_used_up_bucket_without_a_time_gives_null_until(self):
        body = self.call(dict(self.FAILED, usage=usage(**{"5h": {"remaining_fraction": 0}})))[1]
        self.assertIsNone(body["limited"]["until"])

    def test_an_unreadable_quota_is_said_not_taken_as_no_limit(self):
        for quota in ({}, usage(), usage(**{"5h": {"reset_time": "2099-01-01T00:00:00Z"}})):
            with self.subTest(quota=quota):
                body = self.call(dict(self.FAILED, usage=quota))[1]
                self.assertIsNone(body["limited"])
                self.assertIn("quota is unknown", body["error"])

    def test_quota_is_not_asked_after_a_success(self):
        self.call()
        self.assertEqual(self.calls("usage"), [])


if __name__ == "__main__":
    unittest.main()
