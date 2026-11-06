"""Drives server.py over stdio against a fake codex. Run: python3.12 -m unittest test_server"""

import datetime
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(os.path.dirname(HERE), "codex_mcp", "server.py")

# The fake writes what it was asked to (FAKE_EDITS, via the filesystem like real Codex's
# shell edits), reports FAKE_CMDS as command_execution events, and answers FAKE_MESSAGE.
FAKE = textwrap.dedent("""\
    #!%s
    import json, os, sys, time
    argv = sys.argv[1:]
    if argv[:1] == ["sandbox"]:  # the wrapper asks where a shell in the sandbox starts
        with open(os.environ["FAKE_LOG"] + ".sandbox", "w") as f:
            f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "pid": os.getpid()}))
        time.sleep(float(os.environ.get("FAKE_SANDBOX_SLEEP", "0")))
        if os.environ.get("FAKE_SANDBOX_FAIL"):
            sys.stderr.write("no sandbox\\n"); sys.exit(1)
        print(os.environ.get("FAKE_SANDBOX_PWD") or os.getcwd())
        sys.exit(0)
    schema = None
    if "--output-schema" in argv:
        schema = json.load(open(argv[argv.index("--output-schema") + 1]))
    open(os.environ["FAKE_LOG"], "w").write(json.dumps(
        {"argv": argv, "cwd": os.getcwd(), "schema": schema}))
    mode = os.environ.get("FAKE_MODE", "ok")
    if mode == "sleep":
        time.sleep(30)
    print(json.dumps({"type": "thread.started", "thread_id": "t1"}))
    if os.environ.get("FAKE_NOISE"):
        print("this is not a JSON event")
    for path, content in json.loads(os.environ.get("FAKE_EDITS", "[]")):
        if content is None:
            os.remove(path)
        else:
            open(path, "w").write(content)
    for cmd, code in json.loads(os.environ.get("FAKE_CMDS", "[]")):
        print(json.dumps({"type": "item.completed", "item": {"type": "command_execution",
              "command": cmd, "aggregated_output": "", "exit_code": code}}))
    if mode in ("ok", "msgfail"):
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message",
              "text": os.environ.get("FAKE_MESSAGE", "PONG")}}))
        print(json.dumps({"type": "turn.completed", "usage": {"output_tokens": 1}}))
    if mode in ("fail", "msgfail"):
        sys.stderr.write("boom\\n"); sys.exit(3)
    if mode == "limit":
        said = os.environ["FAKE_LIMIT_SAID"]
        print(json.dumps({"type": "error", "message": said}))
        print(json.dumps({"type": "turn.failed", "error": {"message": said}}))
        sys.exit(1)
    """) % sys.executable



def limit_said(hours=2):
    """Codex's usage-limit message, with a reset `hours` from now in this host's local time;
    returns (message, the reset's local hour and minute)."""
    at = datetime.datetime.now() + datetime.timedelta(hours=hours)
    clock = "%d:%02d %s" % (at.hour % 12 or 12, at.minute, "AM" if at.hour < 12 else "PM")
    return ("You\u2019ve hit your usage limit. Upgrade to Pro or try again at %s." % clock,
            (at.hour, at.minute))


REVIEW = {"verdict": "approve", "summary": "fine", "findings": [], "checked": ["a.txt"],
          "confidence": "medium"}

TASK_REPORT = {"summary": "did it", "files_changed": ["a.txt", "ghost.txt"],
               "tests_run": ["make test"], "test_result": "pass",
               "open_questions": [], "confidence": "high"}


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd] + list(args), check=True, stdout=subprocess.PIPE,
                          universal_newlines=True).stdout


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = os.path.join(self.tmp.name, "codex")
        with open(self.fake, "w") as f:
            f.write(FAKE)
        os.chmod(self.fake, os.stat(self.fake).st_mode | stat.S_IEXEC)
        self.log = os.path.join(self.tmp.name, "argv.json")
        self.runlog = os.path.join(self.tmp.name, "runs.jsonl")
        self.work = os.path.join(self.tmp.name, "work")
        os.mkdir(self.work)

    def tearDown(self):
        self.tmp.cleanup()

    def make_repo(self):
        repo = os.path.join(self.tmp.name, "repo")
        os.mkdir(repo)
        git(repo, "init", "-q")
        for name in ("a.txt", "dirty.txt", "untouched.txt"):
            with open(os.path.join(repo, name), "w") as f:
                f.write(name)
        git(repo, "add", ".")
        git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        return repo

    def env(self, mode="ok", **extra):
        e = dict(os.environ, CODEX_MCP_BIN=self.fake, FAKE_LOG=self.log, FAKE_MODE=mode,
                 CODEX_MCP_DEFAULT_SANDBOX="workspace-write", CODEX_MCP_LOG=self.runlog)
        e.update({k: v if isinstance(v, str) else json.dumps(v) for k, v in extra.items()
                  if v is not None})
        for k in [k for k, v in extra.items() if v is None]:  # None unsets the key
            e.pop(k, None)
        return e

    def session(self, requests, **env):
        stdin = "".join(json.dumps(r) + "\n" for r in requests)
        p = subprocess.run([sys.executable, SERVER], input=stdin, env=self.env(**env),
                           timeout=60, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True)
        return p, {m["id"]: m for m in map(json.loads, p.stdout.splitlines())}

    def call(self, args, **env):
        """One tools/call; returns (isError, parsed result envelope or raw text)."""
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "codex", "arguments": args}}
        p = subprocess.Popen([sys.executable, SERVER], env=self.env(**env),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True)
        p.stdin.write(json.dumps(req) + "\n")
        p.stdin.flush()
        line = p.stdout.readline()  # stdin stays open until the worker thread has answered
        p.stdin.close()
        p.wait(timeout=10)
        p.stdout.close()
        res = json.loads(line)["result"]
        text = res["content"][0]["text"]
        try:
            body = json.loads(text)
        except ValueError:
            body = text
        return res["isError"], body

    def assert_exit_line(self, text, code, name, reason):
        last = text.rstrip().splitlines()[-1]
        self.assertTrue(last.startswith("exit: %d %s - " % (code, name)), text)
        self.assertIn(reason, last)

    def fake_saw(self):
        with open(self.log) as f:
            return json.load(f)

    def runs(self):
        with open(self.runlog) as f:
            return [json.loads(line) for line in f]

    def test_scope_breach_is_flagged_on_the_result_and_logged(self):
        err, body = self.call({"prompt": "x", "cwd": self.work},
                              FAKE_CMDS=[["rg --files /work", 0], ["rg -n a .", 0]])
        self.assertFalse(err)
        self.assertTrue(body["ok"])  # flagged, not refused
        self.assertEqual([b["paths"] for b in body["observed"]["scope_breach"]], [["/work"]])
        self.assertEqual(body["observed"]["scope_unjudged"], [])
        run = self.runs()[-1]
        self.assertEqual((run["scope_breaches"], run["scope_unjudged"]), (1, 0))

    def test_allowed_roots_must_be_absolute_paths(self):
        err, body = self.call({"prompt": "x", "cwd": self.work, "allowed_roots": ["rel"]})
        self.assertTrue(err)
        self.assertIn("allowed_roots", body)

    def test_allowed_root_with_a_nul_is_refused(self):
        err, body = self.call({"prompt": "x", "cwd": self.work, "allowed_roots": ["/\x00"]})
        self.assertTrue(err)
        self.assertIn("allowed_roots", body)

    def test_a_judge_crash_gives_null_and_the_result_and_log_still_come(self):
        with mock.patch.dict(os.environ, self.env()):
            spec = importlib.util.spec_from_file_location("server_inproc", SERVER)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        mod.SLOTS = threading.Semaphore(1)
        with mock.patch.dict(os.environ, self.env()), \
                mock.patch.object(mod, "judge_scope", side_effect=OSError("boom")):
            res = mod.run_codex({"prompt": "x", "cwd": self.work})
        body = json.loads(res["content"][0]["text"])
        self.assertTrue(body["ok"])
        self.assertIsNone(body["observed"]["scope_breach"])  # unknown, not []
        self.assertEqual(body["observed"]["scope_error"], "OSError")
        run = self.runs()[-1]
        self.assertIsNone(run["scope_breaches"])

    def test_worktree_subfolder_run_may_read_the_worktree_top(self):
        repo = self.make_repo()
        os.mkdir(os.path.join(repo, "sub"))
        with open(os.path.join(repo, "sub", "f"), "w") as f:
            f.write("x")
        git(repo, "add", ".")
        git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "sub")
        err, body = self.call({"prompt": "x", "cwd": os.path.join(repo, "sub"),
                               "worktree": True},
                              FAKE_CMDS=[["cat ../a.txt", 0]])
        self.assertEqual(body["observed"]["scope_breach"], [], body["observed"])

    # --- protocol ---------------------------------------------------------------

    def test_initialize_and_list(self):
        p, r = self.session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "bogus"},
        ])
        self.assertEqual(r[1]["result"]["protocolVersion"], "2025-06-18")
        tools = r[2]["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["codex"])
        props = tools[0]["inputSchema"]["properties"]
        self.assertNotIn("danger-full-access", props["sandbox"]["enum"])
        self.assertEqual(sorted(props["report"]["enum"]), ["review", "task"])
        self.assertEqual(r[3]["error"]["code"], -32601)
        self.assertEqual(len(r), 3)  # the notification got no reply

    def test_non_object_request_is_answered_not_fatal(self):
        p, r = self.session([[1], {"jsonrpc": "2.0", "id": 2, "method": "ping"}])
        self.assertEqual(r[None]["error"]["code"], -32600)
        self.assertEqual(r[2]["result"], {})  # the server kept going
        self.assertEqual(p.returncode, 0)

    def test_wrong_host_refuses_to_start(self):
        p, r = self.session([{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
                            CODEX_MCP_HOST="not-" + socket.gethostname())
        self.assertEqual(p.returncode, 3)
        self.assertEqual(r, {})
        self.assert_exit_line(p.stderr, 3, "CONFIG", "refusing")

    def test_right_host_starts(self):
        p, r = self.session([{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
                            CODEX_MCP_HOST=socket.gethostname())
        self.assertEqual(r[1]["result"], {})

    def test_defaults_are_announced(self):
        p, r = self.session([{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
                            CODEX_MCP_TIMEOUT=None, CODEX_MCP_LOG=None)
        self.assertEqual(r[1]["result"], {})
        self.assertIn("[using default] CODEX_MCP_TIMEOUT = 1800", p.stderr)
        self.assertIn("[using default] CODEX_MCP_LOG = "
                      + os.path.expanduser("~/.local/state/codex-mcp/runs.jsonl"), p.stderr)
        self.assertNotIn("[using default] CODEX_MCP_DEFAULT_SANDBOX", p.stderr)  # it was set

    def test_missing_report_schemas_refuses_to_start(self):
        p, r = self.session([{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
                            CODEX_MCP_REPORTS=os.path.join(self.tmp.name, "nope.json"))
        self.assertEqual(p.returncode, 3)
        self.assertEqual(r, {})
        self.assert_exit_line(p.stderr, 3, "CONFIG", "nope.json")

    def test_broken_limit_patterns_refuse_to_start(self):
        bad = os.path.join(self.tmp.name, "limits.json")
        for content in ("{", '{"match": "x"}',
                        '{"match": "(", "reset_at": "a(b)", "reset_format": "%H:%M"}',
                        '{"match": "x", "reset_at": "no group", "reset_format": "%H:%M"}',
                        '{"match": "x", "reset_at": "(a)", "reset_format": null}',
                        '{"match": "x", "reset_at": "(a)", "reset_format": "%Q"}',
                        '{"match": "x", "reset_at": "(a)", "reset_format": "%H"}'):
            with self.subTest(content=content):
                with open(bad, "w") as f:
                    f.write(content)
                p, _ = self.session([], CODEX_MCP_LIMITS=bad)
                self.assertEqual(p.returncode, 3, p.stderr)
                self.assertIn(bad, p.stderr)

    def test_bad_settings_refuse_to_start_listing_every_problem(self):
        p, r = self.session([{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
                            CODEX_MCP_TIMEOUT="soon", CODEX_MCP_MAX_PARALLEL="0",
                            CODEX_MCP_DEFAULT_SANDBOX="danger-full-access")
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertEqual(r, {})
        self.assertNotIn("Traceback", p.stderr)
        for key in ("CODEX_MCP_TIMEOUT", "CODEX_MCP_MAX_PARALLEL", "CODEX_MCP_DEFAULT_SANDBOX"):
            self.assertIn(key, p.stderr)
        self.assert_exit_line(p.stderr, 3, "CONFIG", "")

    def close_mid_call(self, calls, started=None, args=None, **env):
        """Start `calls` sleeping calls, close stdin once `started` exists (by default, once
        codex runs); returns (process, stderr)."""
        started = started or self.log
        args = dict({"prompt": "x", "cwd": self.work}, **(args or {}))
        p = subprocess.Popen([sys.executable, SERVER], env=self.env(mode="sleep", **env),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, universal_newlines=True)
        for i in range(calls):
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i + 1, "method": "tools/call",
                                      "params": {"name": "codex", "arguments": args}}) + "\n")
        p.stdin.flush()
        deadline = time.monotonic() + 10
        while not os.path.exists(started):  # the fake writes it as soon as it starts
            self.assertLess(time.monotonic(), deadline, "codex never started")
            time.sleep(0.05)
        p.stdin.close()
        p.stdin = None  # closed by hand; communicate() must not flush it again
        self.last_out, err = p.communicate(timeout=20)
        return p, err

    def test_closing_mid_call_cancels_and_logs_it(self):
        t0 = time.monotonic()
        p, err = self.close_mid_call(1)
        self.assertLess(time.monotonic() - t0, 15)  # codex was killed, not waited out
        self.assertEqual(p.returncode, 1, err)
        self.assert_exit_line(err, 1, "FAILED", "1 call(s) running; cancelled")
        runs = self.runs()
        self.assertEqual(len(runs), 1)
        self.assertFalse(runs[0]["ok"])
        self.assertIn("cancelled", runs[0]["error"])

    def test_closing_with_a_call_queued_does_not_start_it(self):
        p, err = self.close_mid_call(2, CODEX_MCP_MAX_PARALLEL="1")
        self.assertEqual(p.returncode, 1, err)
        self.assert_exit_line(err, 1, "FAILED", "2 call(s) running; cancelled")
        self.assertEqual(len(self.runs()), 1)  # the queued call never ran codex

    def test_clean_shutdown_prints_exit_line(self):
        p, r = self.session([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
        self.assertEqual(p.returncode, 0)
        self.assert_exit_line(p.stderr, 0, "OK", "stdin closed")

    # --- plain calls ------------------------------------------------------------

    def test_unparsed_codex_output_is_counted_not_dropped(self):
        err, body = self.call({"prompt": "x", "cwd": self.work}, FAKE_NOISE="1")
        self.assertFalse(err, body)
        self.assertEqual(body["run"]["unparsed_lines"], ["this is not a JSON event"])
        err, body = self.call({"prompt": "x", "cwd": self.work})
        self.assertEqual(body["run"]["unparsed_lines"], [])

    def test_ok_call_uses_default_sandbox_and_cwd(self):
        err, body = self.call({"prompt": "ping", "cwd": self.work})
        self.assertFalse(err, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["message"], "PONG")
        self.assertIsNone(body["report"])
        self.assertEqual(body["run"]["sandbox"], "workspace-write")
        self.assertEqual(body["run"]["usage"], {"output_tokens": 1})
        got = self.fake_saw()
        self.assertEqual(os.path.realpath(got["cwd"]), os.path.realpath(self.work))
        self.assertIn('sandbox_mode="workspace-write"', got["argv"])
        self.assertIn("--ephemeral", got["argv"])
        self.assertNotIn("--output-schema", got["argv"])
        self.assertEqual(got["argv"][-2:], ["--", "ping"])

    def test_explicit_read_only(self):
        err, body = self.call({"prompt": "ping", "cwd": self.work, "sandbox": "read-only"})
        self.assertFalse(err, body)
        self.assertIn('sandbox_mode="read-only"', self.fake_saw()["argv"])

    def test_nonzero_exit_is_error(self):
        err, body = self.call({"prompt": "ping", "cwd": self.work}, mode="fail")
        self.assertTrue(err)
        self.assertFalse(body["ok"])
        self.assertIn("boom", body["error"])

    def test_nonzero_exit_with_message_is_error(self):
        err, body = self.call({"prompt": "ping", "cwd": self.work}, mode="msgfail")
        self.assertTrue(err)
        self.assertEqual(body["run"]["exit"], 3)

    def test_no_message_is_error(self):
        err, body = self.call({"prompt": "ping", "cwd": self.work}, mode="silent")
        self.assertTrue(err)
        self.assertIn("no final message", body["error"])

    def test_usage_limit_is_reported_with_its_reset_time(self):
        said, hour_minute = limit_said()
        err, body = self.call({"prompt": "x", "cwd": self.work}, mode="limit",
                              FAKE_LIMIT_SAID=said)
        self.assertTrue(err)
        self.assertFalse(body["ok"])
        until = datetime.datetime.fromisoformat(body["limited"]["until"])
        now = datetime.datetime.now().astimezone()
        self.assertEqual((until.hour, until.minute), hour_minute)
        self.assertTrue(now < until <= now + datetime.timedelta(days=1), (now, until))
        self.assertEqual(body["limited"]["said"], said)
        self.assertEqual(self.runs()[0]["limited_until"], body["limited"]["until"])

    def test_reset_time_already_past_today_means_tomorrow(self):
        said, hour_minute = limit_said(hours=-2)
        _, body = self.call({"prompt": "x", "cwd": self.work}, mode="limit",
                            FAKE_LIMIT_SAID=said)
        until = datetime.datetime.fromisoformat(body["limited"]["until"])
        now = datetime.datetime.now().astimezone()
        self.assertEqual((until.hour, until.minute), hour_minute)
        self.assertTrue(now < until <= now + datetime.timedelta(days=1), (now, until))

    def test_usage_limit_without_a_readable_reset_time(self):
        said = "You\u2019ve hit your usage limit. Come back later."
        err, body = self.call({"prompt": "x", "cwd": self.work}, mode="limit",
                              FAKE_LIMIT_SAID=said)
        self.assertTrue(err)
        self.assertIsNone(body["limited"]["until"])
        self.assertEqual(body["limited"]["said"], said)

    def test_other_failures_are_not_limited(self):
        self.assertIsNone(self.call({"prompt": "x", "cwd": self.work}, mode="fail")[1]["limited"])
        self.assertIsNone(self.call({"prompt": "x", "cwd": self.work})[1]["limited"])
        err, body = self.call({"prompt": "x", "cwd": self.work}, mode="limit",
                              FAKE_LIMIT_SAID="stream disconnected; try again at 7:00 AM.")
        self.assertTrue(err)  # an error event, but not the usage limit
        self.assertIsNone(body["limited"])
        self.assertEqual([r["limited_until"] for r in self.runs()], [None, None, None])

    def test_danger_sandbox_refused_without_running(self):
        err, _ = self.call({"prompt": "x", "cwd": self.work, "sandbox": "danger-full-access"})
        self.assertTrue(err)
        self.assertFalse(os.path.exists(self.log))

    def test_relative_cwd_refused(self):
        err, _ = self.call({"prompt": "x", "cwd": "relative/dir"})
        self.assertTrue(err)
        self.assertFalse(os.path.exists(self.log))

    def test_unknown_report_kind_refused_without_running(self):
        err, _ = self.call({"prompt": "x", "cwd": self.work, "report": "essay"})
        self.assertTrue(err)
        self.assertFalse(os.path.exists(self.log))

    def test_timeout_is_error(self):
        t0 = time.monotonic()
        err, body = self.call({"prompt": "x", "cwd": self.work}, mode="sleep",
                              CODEX_MCP_TIMEOUT="1")
        self.assertTrue(err)
        self.assertIn("timed out", body["error"])
        self.assertLess(time.monotonic() - t0, 15)  # the hung child was killed, not waited out

    # --- observed facts ---------------------------------------------------------

    def test_commands_are_observed_with_exit_codes(self):
        err, body = self.call({"prompt": "x", "cwd": self.work},
                              FAKE_CMDS=[["ls", 0], ["make test", 2]])
        self.assertFalse(err, body)
        self.assertEqual(body["observed"]["commands"],
                         [{"command": "ls", "exit_code": 0},
                          {"command": "make test", "exit_code": 2}])

    def test_files_changed_from_git_snapshot(self):
        repo = self.make_repo()
        with open(os.path.join(repo, "dirty.txt"), "w") as f:
            f.write("dirty before the run")  # already modified, then Codex edits it again
        with open(os.path.join(repo, "stale.txt"), "w") as f:
            f.write("untracked before, untouched by Codex")
        err, body = self.call({"prompt": "x", "cwd": repo}, FAKE_EDITS=[
            ["a.txt", "changed"], ["new.txt", "new"], ["dirty.txt", "dirtier"],
            ["untouched.txt", None]])
        self.assertFalse(err, body)
        self.assertEqual(body["observed"]["files_changed"],
                         ["a.txt", "dirty.txt", "new.txt", "untouched.txt"])
        self.assertTrue(body["observed"]["files_basis"].startswith("git-snapshot"))

    def test_files_changed_unknown_outside_git(self):
        err, body = self.call({"prompt": "x", "cwd": self.work}, FAKE_EDITS=[["f.txt", "x"]])
        self.assertFalse(err, body)
        self.assertIsNone(body["observed"]["files_changed"])  # unknown, not "none"
        self.assertIn("not a git repo", body["observed"]["files_basis"])

    # --- reports ----------------------------------------------------------------

    def test_task_report_parsed_and_cross_checked(self):
        repo = self.make_repo()
        err, body = self.call({"prompt": "x", "cwd": repo, "report": "task"},
                              FAKE_EDITS=[["a.txt", "changed"], ["sneaky.txt", "y"]],
                              FAKE_MESSAGE=json.dumps(TASK_REPORT))
        self.assertFalse(err, body)
        self.assertEqual(body["report"], TASK_REPORT)
        self.assertEqual(body["mismatch"], {"claimed_not_observed": ["ghost.txt"],
                                            "observed_not_claimed": ["sneaky.txt"]})
        schema = self.fake_saw()["schema"]
        self.assertIn("test_result", schema["required"])

    def test_review_report_uses_review_schema(self):
        review = {"verdict": "approve", "summary": "fine", "findings": [],
                  "checked": ["a.txt"], "confidence": "medium"}
        err, body = self.call({"prompt": "x", "cwd": self.work, "report": "review",
                               "sandbox": "read-only"}, FAKE_MESSAGE=json.dumps(review))
        self.assertFalse(err, body)
        self.assertEqual(body["report"], review)
        self.assertIn("verdict", self.fake_saw()["schema"]["required"])
        self.assertIsNone(body["mismatch"])  # nothing to cross-check without files_changed

    def test_review_that_changes_files_is_void(self):
        repo = self.make_repo()
        err, body = self.call({"prompt": "x", "cwd": repo, "report": "review"},
                              FAKE_EDITS=[["a.txt", "fixed while judging"]],
                              FAKE_MESSAGE=json.dumps(REVIEW))
        self.assertTrue(err)
        self.assertIn("review void", body["error"])
        self.assertEqual(body["observed"]["files_changed"], ["a.txt"])
        self.assertFalse(self.runs()[0]["ok"])

    def test_review_in_git_that_changes_nothing_is_kept(self):
        repo = self.make_repo()
        err, body = self.call({"prompt": "x", "cwd": repo, "report": "review"},
                              FAKE_MESSAGE=json.dumps(REVIEW))
        self.assertFalse(err, body)
        self.assertEqual(body["report"], REVIEW)

    def test_writable_review_with_unknown_files_is_void(self):
        err, body = self.call({"prompt": "x", "cwd": self.work, "report": "review"},
                              FAKE_MESSAGE=json.dumps(REVIEW))
        self.assertTrue(err)  # outside git a write could not be seen, so it is not ruled out
        self.assertIn("review void", body["error"])

    def test_report_that_is_not_json_is_error(self):
        err, body = self.call({"prompt": "x", "cwd": self.work, "report": "task"},
                              FAKE_MESSAGE="I did stuff")
        self.assertTrue(err)
        self.assertIn("report", body["error"])

    def test_report_missing_required_key_is_error(self):
        partial = dict(TASK_REPORT)
        del partial["test_result"]
        err, body = self.call({"prompt": "x", "cwd": self.work, "report": "task"},
                              FAKE_MESSAGE=json.dumps(partial))
        self.assertTrue(err)
        self.assertIn("test_result", body["error"])

    # --- worktree ---------------------------------------------------------------

    def test_worktree_isolates_codex_from_main_tree(self):
        repo = self.make_repo()
        err, body = self.call({"prompt": "x", "cwd": repo, "worktree": True},
                              FAKE_EDITS=[["a.txt", "changed in worktree"]])
        self.assertFalse(err, body)
        wt = body["worktree"]
        self.assertTrue(wt["branch"].startswith("codex/"))
        self.assertEqual(os.path.realpath(self.fake_saw()["cwd"]), os.path.realpath(wt["path"]))
        self.assertEqual(git(repo, "status", "--porcelain"), "")  # main tree untouched
        with open(os.path.join(wt["path"], "a.txt")) as f:
            self.assertEqual(f.read(), "changed in worktree")
        self.assertEqual(body["observed"]["files_changed"], ["a.txt"])
        self.assertIn("isolated worktree", body["observed"]["files_basis"])
        self.assertIn(os.path.realpath(wt["path"]),
                      [os.path.realpath(l.split()[1]) for l in
                       git(repo, "worktree", "list", "--porcelain").splitlines()
                       if l.startswith("worktree ")])

    def test_worktree_keeps_subdirectory(self):
        repo = self.make_repo()
        os.mkdir(os.path.join(repo, "sub"))
        with open(os.path.join(repo, "sub", "s.txt"), "w") as f:
            f.write("s")
        git(repo, "add", ".")
        git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "sub")
        err, body = self.call({"prompt": "x", "cwd": os.path.join(repo, "sub"),
                               "worktree": True})
        self.assertFalse(err, body)
        self.assertEqual(os.path.realpath(self.fake_saw()["cwd"]),
                         os.path.realpath(os.path.join(body["worktree"]["path"], "sub")))

    def test_worktree_outside_git_refused_without_running(self):
        err, _ = self.call({"prompt": "x", "cwd": self.work, "worktree": True})
        self.assertTrue(err)
        self.assertFalse(os.path.exists(self.log))

    # --- sandbox visibility -----------------------------------------------------

    def test_sandbox_is_asked_where_it_starts_in_the_run_folder(self):
        err, body = self.call({"prompt": "x", "cwd": self.work, "sandbox": "read-only"})
        self.assertFalse(err, body)
        with open(self.log + ".sandbox") as f:
            saw = json.load(f)
        self.assertIn('sandbox_mode="read-only"', saw["argv"])
        self.assertEqual(os.path.realpath(saw["cwd"]), os.path.realpath(self.work))

    def test_cwd_the_sandbox_hides_is_refused_without_running(self):
        err, body = self.call({"prompt": "x", "cwd": self.work},
                              FAKE_SANDBOX_PWD=self.tmp.name)  # it would start elsewhere
        self.assertTrue(err)
        self.assertIn("not visible inside the workspace-write sandbox", body)
        self.assertIn(os.path.realpath(self.tmp.name), body)
        self.assertFalse(os.path.exists(self.log))
        self.assertFalse(os.path.exists(self.runlog))

    def test_sandbox_check_that_fails_refuses(self):
        err, body = self.call({"prompt": "x", "cwd": self.work}, FAKE_SANDBOX_FAIL="1")
        self.assertTrue(err)
        self.assertIn("no sandbox", body)
        self.assertFalse(os.path.exists(self.log))

    def test_hidden_worktree_is_removed_not_left_behind(self):
        repo = self.make_repo()
        err, body = self.call({"prompt": "x", "cwd": repo, "worktree": True},
                              FAKE_SANDBOX_PWD=self.tmp.name)
        self.assertTrue(err)
        self.assertFalse(os.path.exists(self.log))
        self.assertEqual(len([l for l in git(repo, "worktree", "list", "--porcelain")
                              .splitlines() if l.startswith("worktree ")]), 1)
        self.assertEqual(git(repo, "branch", "--list", "codex/*"), "")

    def test_closing_during_the_sandbox_check_kills_it_and_removes_the_worktree(self):
        repo = self.make_repo()
        t0 = time.monotonic()
        p, err = self.close_mid_call(1, started=self.log + ".sandbox",
                                     args={"cwd": repo, "worktree": True},
                                     FAKE_SANDBOX_SLEEP="30")
        self.assertLess(time.monotonic() - t0, 15)  # the check was killed, not waited out
        self.assert_exit_line(err, 1, "FAILED", "1 call(s) running; cancelled")
        self.assertNotIn("did not finish", err)
        self.assertIn("cancelled before codex started", self.last_out)
        with open(self.log + ".sandbox") as f:
            pid = json.load(f)["pid"]
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertFalse(os.path.exists(self.log))  # codex exec never ran
        self.assertFalse(os.path.exists(self.runlog))
        self.assertEqual(len([l for l in git(repo, "worktree", "list", "--porcelain")
                              .splitlines() if l.startswith("worktree ")]), 1)
        self.assertEqual(git(repo, "branch", "--list", "codex/*"), "")

    def test_folder_name_with_edge_spaces_is_matched_exactly(self):
        work = os.path.join(self.tmp.name, " work ")
        os.mkdir(work)
        err, body = self.call({"prompt": "x", "cwd": work})
        self.assertFalse(err, body)
        self.assertEqual(self.fake_saw()["cwd"], work)

    # --- run log ----------------------------------------------------------------

    def test_logged_failure_says_why(self):
        self.call({"prompt": "x", "cwd": self.work}, mode="fail")
        self.assertIn("boom", self.runs()[0]["error"])
        self.call({"prompt": "x", "cwd": self.work})
        self.assertIsNone(self.runs()[1]["error"])

    def test_every_run_is_logged_including_failures(self):
        self.call({"prompt": "first", "cwd": self.work})
        self.call({"prompt": "second", "cwd": self.work}, mode="fail")
        runs = self.runs()
        self.assertEqual([r["ok"] for r in runs], [True, False])
        self.assertEqual(runs[0]["usage"], {"output_tokens": 1})
        self.assertEqual(runs[0]["sandbox"], "workspace-write")
        self.assertEqual(runs[1]["exit"], 3)
        for key in ("ts", "host", "cwd", "duration_s", "report", "worktree", "spend"):
            self.assertIn(key, runs[0])
        self.assertEqual(oct(os.stat(self.runlog).st_mode & 0o777), "0o600")

    def test_refused_call_is_not_logged(self):
        self.call({"prompt": "x", "cwd": "relative"})
        self.assertFalse(os.path.exists(self.runlog))

    def test_log_failure_is_reported_not_swallowed(self):
        err, body = self.call({"prompt": "x", "cwd": self.work},
                              CODEX_MCP_LOG=os.path.join(self.tmp.name, "no", "such", "x.jsonl"))
        self.assertFalse(err, body)  # Codex already ran; its answer still comes back
        self.assertTrue(body["log_error"])


class PreStartTest(unittest.TestCase):
    """run_codex in this process, so a test can stop a call at one exact point before codex
    starts; over stdio the moment a cancel lands cannot be chosen."""
    tearDown, make_repo = ServerTest.tearDown, ServerTest.make_repo  # the same fake and repo

    def setUp(self):
        ServerTest.setUp(self)
        spec = importlib.util.spec_from_file_location("server_under_test", SERVER)
        self.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.server)  # a fresh module: its own CANCEL and SLOTS
        self.server.CODEX_BIN, self.server.LOG_PATH = self.fake, self.runlog
        self.server.DEFAULT_SANDBOX, self.server.TIMEOUT = "workspace-write", 30
        self.server.SLOTS = threading.Semaphore(1)
        environ = mock.patch.dict(os.environ, FAKE_LOG=self.log, FAKE_MODE="sleep")
        environ.start()
        self.addCleanup(environ.stop)
        self.repo = self.make_repo()

    def run_in_worktree(self):
        return self.server.run_codex({"prompt": "x", "cwd": self.repo, "worktree": True})

    def worktrees(self):
        return (len([l for l in git(self.repo, "worktree", "list", "--porcelain").splitlines()
                     if l.startswith("worktree ")]),
                len(git(self.repo, "branch", "--list", "codex/*").splitlines()))

    def test_cancel_while_queued_for_a_slot_removes_the_worktree(self):
        real = self.server.sandbox_start

        def then_cancel(*a):  # the check passed; the client leaves before a slot is free
            result = real(*a)
            self.server.CANCEL.set()
            return result

        with mock.patch.object(self.server, "sandbox_start", then_cancel):
            res = self.run_in_worktree()
        self.assertTrue(res["isError"])
        self.assertIn("cancelled before codex started", res["content"][0]["text"])
        self.assertFalse(os.path.exists(self.log))  # codex itself never ran
        self.assertEqual(self.worktrees(), (1, 0))

    def test_error_before_codex_starts_removes_the_worktree(self):
        with mock.patch.object(self.server, "snapshot", side_effect=RuntimeError("git status")):
            with self.assertRaises(RuntimeError):
                self.run_in_worktree()
        self.assertEqual(self.worktrees(), (1, 0))

    def test_error_after_codex_starts_keeps_the_worktree(self):
        self.server.TIMEOUT = 0.5
        pids, killpg = [], os.killpg

        def refuse_kill(pid, sig):  # an error raised by the running call, not by its start
            pids.append(pid)
            raise PermissionError("kill refused")

        def kill_fakes():  # also when the test fails, so no fake outlives it
            for pid in pids:
                try:
                    killpg(pid, 9)
                except ProcessLookupError:
                    pass

        self.addCleanup(kill_fakes)
        with mock.patch.object(self.server.os, "killpg", refuse_kill):
            with self.assertRaises(PermissionError):
                self.run_in_worktree()
        self.assertTrue(os.path.exists(self.log))  # codex ran
        self.assertEqual(self.worktrees(), (2, 1))  # what it may have changed is kept


class LimitGateTest(unittest.TestCase):
    """Once Codex says the usage limit resets at a known time, calls before then are refused
    without starting Codex or making a worktree; after it, they run again."""
    tearDown, make_repo, runs = ServerTest.tearDown, ServerTest.make_repo, ServerTest.runs
    worktrees = PreStartTest.worktrees

    def setUp(self):
        PreStartTest.setUp(self)  # its os.environ patch also undoes the keys set below
        self.assertEqual(self.server.configure(), [])

    def call(self, mode, said=None, **args):
        os.environ["FAKE_MODE"] = mode
        os.environ["FAKE_LIMIT_SAID"] = said or limit_said()[0]
        if os.path.exists(self.log):
            os.remove(self.log)
        res = self.server.run_codex(dict({"prompt": "x", "cwd": self.repo}, **args))
        return res["isError"], json.loads(res["content"][0]["text"])

    def test_calls_wait_for_the_reset_then_run_again(self):
        _, first = self.call("limit")
        self.assertTrue(os.path.exists(self.log))  # codex ran and said so
        err, second = self.call("ok", worktree=True)
        self.assertTrue(err)
        self.assertFalse(second["ok"])
        self.assertEqual(second["limited"], first["limited"])
        self.assertFalse(os.path.exists(self.log))  # not started
        self.assertEqual(self.worktrees(), (1, 0))  # and no worktree made for it
        self.assertEqual(len(self.runs()), 1)  # a refusal is not a run

        self.server.LIMITED_UNTIL = (datetime.datetime.now().astimezone()
                                     - datetime.timedelta(seconds=1))
        err, third = self.call("ok")
        self.assertFalse(err, third)
        self.assertIsNone(third["limited"])

    def test_no_known_reset_time_means_no_gate(self):
        self.call("limit", said="You\u2019ve hit your usage limit.")
        err, body = self.call("ok")
        self.assertFalse(err, body)

    def test_limit_found_while_a_call_prepares_stops_it_before_codex_starts(self):
        real = self.server.sandbox_start
        until = datetime.datetime.now().astimezone() + datetime.timedelta(hours=2)
        limited = {"until": until.isoformat(), "said": "You\u2019ve hit your usage limit."}

        def then_limit(*a):  # the gate passed; another call hits the limit meanwhile
            result = real(*a)
            self.server.LIMITED, self.server.LIMITED_UNTIL = limited, until
            return result

        with mock.patch.object(self.server, "sandbox_start", then_limit):
            err, body = self.call("ok", worktree=True)
        self.assertTrue(err)
        self.assertEqual(body["limited"], limited)
        self.assertFalse(os.path.exists(self.log))  # codex never ran
        self.assertEqual(self.worktrees(), (1, 0))  # so its worktree is removed

    def test_a_call_queued_behind_the_one_that_hits_the_limit_is_not_started(self):
        queued = []

        class Slot:  # the next call in line takes the slot the moment this one frees it
            def __enter__(slot):
                pass

            def __exit__(slot, *exc):
                if not queued:
                    queued.append(None)
                    queued[0] = self.server.run_codex(
                        {"prompt": "x", "cwd": self.repo, "worktree": True})

        with mock.patch.object(self.server, "SLOTS", Slot()):
            self.call("limit")
        body = json.loads(queued[0]["content"][0]["text"])
        self.assertTrue(queued[0]["isError"])
        self.assertTrue(body["error"].startswith("usage limit: not started"), body)
        self.assertEqual(len(self.runs()), 1)  # only the first call ran codex
        self.assertEqual(self.worktrees(), (1, 0))

    def in_new_york(self):  # clocks go forward at 2:00 on 8 March, back at 2:00 on 1 November
        environ = mock.patch.dict(os.environ, TZ="America/New_York")
        environ.start()
        self.addCleanup(time.tzset)  # cleanups run last first: the old TZ, then tzset
        self.addCleanup(environ.stop)
        time.tzset()

    def test_reset_across_a_clock_change_takes_the_new_offset(self):
        self.in_new_york()
        said = "You\u2019ve hit your usage limit. Upgrade to Pro or try again at 7:00 AM."
        for now in (datetime.datetime(2026, 3, 8, 0, 30), datetime.datetime(2026, 3, 7, 23, 30)):
            with self.subTest(now=now):
                limited, _ = self.server.usage_limit([said], now=now)
                self.assertEqual(limited["until"], "2026-03-08T07:00:00-04:00")

    def test_a_reset_time_the_clock_skips_or_repeats_takes_its_later_reading(self):
        self.in_new_york()
        for now, clock, until in (
                (datetime.datetime(2026, 3, 8, 1, 45), "2:30 AM", "2026-03-08T03:30:00-04:00"),
                (datetime.datetime(2026, 11, 1, 0, 30), "1:30 AM", "2026-11-01T01:30:00-05:00"),
                # the first 1:45: the second 1:30 is still ahead today
                (datetime.datetime(2026, 11, 1, 1, 45), "1:30 AM", "2026-11-01T01:30:00-05:00"),
                (datetime.datetime(2026, 11, 1, 1, 45, fold=1), "1:30 AM",
                 "2026-11-02T01:30:00-05:00")):
            with self.subTest(now=now, fold=now.fold, clock=clock):
                said = "You\u2019ve hit your usage limit. Upgrade to Pro or try again at %s." % clock
                limited, _ = self.server.usage_limit([said], now=now)
                self.assertEqual(limited["until"], until)


class SlotsTest(unittest.TestCase):
    """CODEX_MCP_MAX_PARALLEL: a number caps concurrent Codex runs; `none` means no cap."""

    def configure(self, value):
        spec = importlib.util.spec_from_file_location("server_slots", SERVER)
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        with mock.patch.dict(os.environ, CODEX_MCP_MAX_PARALLEL=value):
            problems = server.configure()
        return server.SLOTS, [p for p in problems if "CODEX_MCP_MAX_PARALLEL" in p]

    def test_none_lets_every_call_run_at_once(self):
        slots, problems = self.configure("none")
        self.assertEqual(problems, [])
        held = []

        def hold_many():  # in a thread, so a cap shows as a timeout, not a hung suite
            for _ in range(50):
                slots.__enter__()
                held.append(1)

        t = threading.Thread(target=hold_many, daemon=True)
        t.start()
        t.join(5)
        self.assertEqual(len(held), 50)

    def test_a_number_still_caps(self):
        slots, problems = self.configure("2")
        self.assertEqual(problems, [])
        self.assertTrue(slots.acquire(timeout=1) and slots.acquire(timeout=1))
        self.assertFalse(slots.acquire(timeout=0.1))

    def test_other_words_are_refused(self):
        for value in ("0", "-1", "unlimited", "None"):
            with self.subTest(value=value):
                self.assertEqual(len(self.configure(value)[1]), 1)


if __name__ == "__main__":
    unittest.main()
