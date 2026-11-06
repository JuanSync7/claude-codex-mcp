"""The scope judge flags commands that name a path outside the allowed roots (no blocking)."""

import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(os.path.dirname(HERE), "codex_mcp", "server.py")


def load_server():
    spec = importlib.util.spec_from_file_location("server_scope", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cmds(*lines):
    return [{"command": c, "exit_code": 0} for c in lines]


class ScopeTest(unittest.TestCase):
    def setUp(self):
        self.server = load_server()

    def judge(self, lines, run_dir="/x/wt", extra=()):
        return self.server.judge_scope(cmds(*lines), run_dir, list(extra))

    def test_bare_rg_over_a_volume_is_flagged(self):
        breach, unjudged = self.judge(["rg --files /work"])
        self.assertEqual(len(breach), 1)
        self.assertEqual(breach[0]["command"], "rg --files /work")
        self.assertEqual(breach[0]["paths"], ["/work"])
        self.assertTrue(breach[0]["reason"])
        self.assertEqual(unjudged, [])

    def test_wrapped_cd_into_the_root_is_clean(self):
        breach, unjudged = self.judge(["bash -lc 'cd /x/wt && rg -n foo .'"])
        self.assertEqual((breach, unjudged), ([], []))

    def test_wrapper_does_not_hide_a_breach(self):
        breach, _ = self.judge(["/bin/bash -lc 'cd /x/wt && rg --files /work'"])
        self.assertEqual(breach[0]["paths"], ["/work"])

    def test_instruction_cache_is_flagged_even_inside_a_root(self):
        home = os.path.expanduser("~")
        breach, _ = self.judge(["cat ~/.codex/plugins/a/SKILL.md"],
                               extra=[os.path.join(home, ".codex")])
        self.assertEqual(len(breach), 1)
        self.assertIn("agent instruction cache", breach[0]["reason"])

    def test_dotdot_climbing_out_of_the_root_is_flagged(self):
        breach, _ = self.judge(["sed -n 1,5p ../../etc/passwd"])
        self.assertEqual(len(breach), 1)
        self.assertEqual(breach[0]["paths"], ["../../etc/passwd"])

    def test_no_path_argument_is_clean(self):
        self.assertEqual(self.judge(["rg --files", "ls", "grep -rn foo"]), ([], []))

    def test_extra_allowed_root_is_honoured(self):
        line = "rg -n foo /x/plan-inputs/a.md"
        self.assertEqual(len(self.judge([line])[0]), 1)
        self.assertEqual(self.judge([line], extra=["/x/plan-inputs"]), ([], []))

    def test_sibling_prefix_is_not_inside(self):
        self.assertEqual(len(self.judge(["ls /x/wt-other"])[0]), 1)

    def test_unparseable_command_is_unjudged_not_breach(self):
        breach, unjudged = self.judge(["rg 'unterminated /work"])
        self.assertEqual(breach, [])
        self.assertEqual(len(unjudged), 1)
        self.assertEqual(unjudged[0]["command"], "rg 'unterminated /work")

    def test_chain_flags_only_the_offending_command(self):
        breach, _ = self.judge(["ls . && cat /etc/hosts | head -1"])
        self.assertEqual(breach[0]["paths"], ["/etc/hosts"])

    def test_search_pattern_that_looks_like_a_path_is_a_pattern(self):
        self.assertEqual(self.judge(["rg '/(a|b)/' .", "rg -e '/x/' .", "grep -rn /y/ ."]),
                         ([], []))
        self.assertEqual(len(self.judge(["rg --include-dir /outside foo"])[1]), 1)

    def test_pattern_not_path_shaped_is_ignored(self):
        self.assertEqual(self.judge(["rg '(a|b)+ x' ."]), ([], []))

    def test_zero_commands_give_two_empty_lists(self):
        self.assertEqual(self.judge([]), ([], []))

    # --- class A: a token the judge cannot classify is never clean -------------------

    def test_quoted_path_with_a_space_is_judged(self):
        self.assertEqual(len(self.judge(['cat "/outside/a b"'])[0]), 1)
        self.assertEqual(len(self.judge(['cat "/x/wt/a b"'])[0]), 0)

    def test_glob_paths_are_judged_by_their_literal_prefix(self):
        for line in ("ls /work/*", "ls /vols/x?", "ls /x/wt*"):
            self.assertEqual(len(self.judge([line])[0]), 1, line)
        self.assertEqual(self.judge(["ls /x/wt/*.py"]), ([], []))
        self.assertEqual(len(self.judge(["ls /*/wt"])[1]), 1)  # glob before the last part

    def test_brace_is_unjudged(self):
        for line in ("ls /etc/{a,b}", "ls /x/wt/{a,b}", "cat {/etc,/tmp}/passwd",
                     "cat ~{root,root}/.profile", "ls /x/wt/{..,a}"):
            breach, unjudged = self.judge([line])
            self.assertEqual((breach, len(unjudged)), ([], 1), line)

    def test_attached_and_separate_option_paths_are_judged(self):
        self.assertEqual(len(self.judge(["ls -C/outside"])[0]), 1)
        self.assertEqual(len(self.judge(["rg --glob=/outside foo"])[0]), 1)

    def test_interpreter_script_arguments_are_unjudged(self):
        for line in ("python3 -c 'open(\"/etc/passwd\")'", "perl -e 'print 1'",
                     "ssh host bash -c 'cat /etc/passwd'"):
            breach, unjudged = self.judge([line])
            self.assertEqual((breach, len(unjudged)), ([], 1), line)

    def test_wrappers_are_stripped_before_judging(self):
        for line in ('env bash -lc "cat /outside/secret"', "env A=1 cat /outside/s",
                     "sudo cat /outside/s", "timeout 5 cat /outside/s",
                     "nohup cat /outside/s", "FOO=1 command cat /outside/s",
                     "time exec cat /outside/s"):
            self.assertEqual(len(self.judge([line])[0]), 1, line)
        self.assertEqual(self.judge(["timeout 5 rg -n foo ."]), ([], []))

    def test_wrapper_with_an_option_or_stdin_arguments_is_unjudged(self):
        for line in ("env -C/etc cat passwd", "env -iC/etc cat passwd",
                     "sudo -D/etc cat passwd", "xargs -a/etc/passwd echo",
                     "/usr/bin/time -o/tmp/x true", "xargs cat", "nice -n 5 cat x"):
            breach, unjudged = self.judge([line])
            self.assertEqual((breach, len(unjudged)), ([], 1), line)

    def test_unknown_program_and_interpreter_scripts_are_unjudged(self):
        for line in ("make -C/outside", "node -p 'require(\"fs\")'", "perl -p -e 1",
                     "awk 'BEGIN{getline x < \"/etc/passwd\"}'",
                     "python3 -m timeit 'open(1)'", "python3", "bash",
                     "find . -exec cat /etc/passwd ;", "git -c core.pager=x log"):
            breach, unjudged = self.judge([line])
            self.assertEqual((breach, len(unjudged)), ([], 1), line)
        self.assertEqual(len(self.judge(["python3 tools/x.py a b"])[1]), 1)  # script unreadable
        self.assertEqual(len(self.judge(["python3 /outside/x.py"])[0]), 1)

    def test_allowlisted_tools_are_judged(self):
        self.assertEqual(len(self.judge(["find /outside -name x"])[0]), 1)
        self.assertEqual(self.judge(["find . -name '*.py' -type f"]), ([], []))
        self.assertEqual(len(self.judge(["git -C /outside log"])[0]), 1)
        self.assertEqual(self.judge(["git -C /x/wt log -- a"]), ([], []))
        self.assertEqual(len(self.judge(["sed -n 1,5p /outside/f"])[0]), 1)
        self.assertEqual(len(self.judge(["sed -e 'w /tmp/x' a"])[1]), 1)
        self.assertEqual(len(self.judge(["echo hi > /outside/f"])[0]), 1)
        self.assertEqual(self.judge(["ls 2>/dev/null", "ls 2>&1"]), ([], []))

    def test_cd_in_a_pipeline_or_after_a_condition_does_not_carry_forward(self):
        for line in ("cd sub | cat ../etc/passwd", "false && cd sub ; cat ../etc/passwd",
                     "cd sub || cat ../etc/passwd", "cd sub && ls ; cat ../etc/passwd",
                     "ls & cd sub ; cat ../etc/passwd"):
            breach, unjudged = self.judge([line])
            self.assertEqual((breach, len(unjudged)), ([], 1), line)
        self.assertEqual(len(self.judge(["cd sub ; cat ../a", "cd sub\ncat ../a"])[1]), 2)

    def test_breach_in_a_recognised_part_survives_an_unjudged_part(self):
        breach, unjudged = self.judge(["cat /etc/hosts ; make all"])
        self.assertEqual((len(breach), len(unjudged)), (1, 1))

    def test_cd_with_several_arguments_is_unjudged(self):
        breach, unjudged = self.judge(["cd . /outside && ls"])
        self.assertEqual((breach, len(unjudged)), ([], 1))

    # --- class B: the base directory -------------------------------------------------

    def test_relative_cd_updates_the_base(self):
        self.assertEqual(self.judge(["cd sub && cat ../README.md"]), ([], []))
        self.assertEqual(len(self.judge(["cd sub && cat ../../README.md"])[0]), 1)

    def test_bare_cd_makes_the_rest_unjudged(self):
        self.assertEqual(len(self.judge(["cd && cat x"])[1]), 1)
        self.assertEqual(len(self.judge(["cd - && cat x"])[1]), 1)

    def test_worktree_top_is_the_root_for_a_run_in_its_subfolder(self):
        line = "cat ../README.md"
        self.assertEqual(len(self.judge([line], run_dir="/x/wt/sub")[0]), 1)
        self.assertEqual(self.judge([line], run_dir="/x/wt/sub", extra=["/x/wt"]), ([], []))

    # --- class C: separators ---------------------------------------------------------

    def test_newline_separates_commands(self):
        script = "bash -lc 'cd /x/wt\nrg --files /work'"
        self.assertEqual(self.judge([script])[0][0]["paths"], ["/work"])

    def test_heredoc_is_unjudged(self):
        breach, unjudged = self.judge(["bash -lc 'cat <<EOF\nfoo\nEOF'"])
        self.assertEqual((breach, len(unjudged)), ([], 1))

    def test_subshell_is_unjudged(self):
        self.assertEqual(len(self.judge(["(cd /x/wt && ls)"])[1]), 1)

    def test_separators_without_spaces_split_the_same_everywhere(self):
        for line in ("true;sh -c 'cat /etc/passwd'", "true\nsh -c 'cat /etc/passwd'",
                     "true&&bash -lc 'cat /etc/passwd'", "ls|cat /etc/passwd"):
            self.assertEqual(len(self.judge([line])[0]), 1, line)

    def test_tokens_do_not_depend_on_the_python_version(self):
        t = self.server._tokenize
        def shape(text):
            return [(type(x).__name__, getattr(x, "text", str(x))) for x in t(text)]
        self.assertEqual(shape("a;b\nc&&d||e|f 'g h' \"i $j\" k\\ l 2>&1"), [
            ("_Word", "a"), ("_Op", ";"), ("_Word", "b"), ("_Op", "\n"), ("_Word", "c"),
            ("_Op", "&&"), ("_Word", "d"), ("_Op", "||"), ("_Word", "e"), ("_Op", "|"),
            ("_Word", "f"), ("_Word", "g h"), ("_Word", "i $j"), ("_Word", "k l"),
            ("_Word", "2"), ("_Op", ">&"), ("_Word", "1")])

    # --- class D: the judge never breaks a result ------------------------------------

    def test_a_nul_in_a_command_is_unjudged_not_a_crash(self):
        breach, unjudged = self.judge(["cat /outside/a\x00b"])
        self.assertEqual(len(breach) + len(unjudged), 1)

    # --- round 3: clean means every file the command can touch is proved inside ------

    def unjudged(self, *lines, **kw):
        for line in lines:
            breach, unjudged = self.judge([line], **kw)
            self.assertEqual((breach, len(unjudged)), ([], 1), line)

    def test_an_empty_quote_starts_a_word_so_hash_is_not_a_comment(self):  # STOP 1
        self.assertEqual(len(self.judge(["echo ''#; cat /etc/passwd"], run_dir=HERE)[0]), 1)
        self.assertEqual(len(self.judge(['echo ""#; cat /etc/passwd'], run_dir=HERE)[0]), 1)
        self.assertEqual(len(self.judge(["echo \\#; cat /etc/passwd"], run_dir=HERE)[0]), 1)
        self.assertEqual(self.judge(["ls . # cat /etc/passwd"]), ([], []))

    def test_a_cd_that_may_have_failed_does_not_move_the_base(self):  # STOP 2
        line = "cd tests/__missing_scope_probe__; cat ../../etc/passwd"
        breach, unjudged = self.judge([line], run_dir=HERE)
        self.assertEqual(len(unjudged), 1)
        self.unjudged("cd sub; ls", "cd sub && ls; ls", "cd sub && ls\nls")
        self.assertEqual(self.judge(["cd sub && ls", "cd /x/wt; ls"]), ([], []))

    def test_inert_programs_take_only_listed_options(self):  # STOP 3
        self.unjudged("date -f /etc/passwd", "date --file=/etc/passwd", "date -r /etc/hosts",
                      "date -d 'yesterday'", "echo -z x", "sleep infinity", "pwd /etc",
                      "uname -x", "hostname -F /etc/passwd", "printf -v x a", "true -x")
        self.assertEqual(self.judge(["date", "date -u +%Y", "echo -n hi", "sleep 5", "pwd",
                                     "uname -a", "printf '%s' a", "id -un", "true"]),
                         ([], []))

    def test_an_assignment_or_environment_change_is_never_clean(self):  # STOP 4, class (a)
        self.unjudged("RIPGREP_CONFIG_PATH=/etc/passwd rg foo .", "CDPATH=/ cd etc && cat passwd",
                      "A=1", "env A=1 rg foo .", "env rg foo .", "export A=1; ls",
                      "set -e; ls", "unset A; ls", "alias ls=cat; ls", "source x.sh",
                      ". ./x.sh", "eval 'ls'", "pushd /etc; ls", "popd; ls", "shopt -s x; ls",
                      "umask 0; ls", "if true; then ls; fi", "ls; CDPATH=/etc; cd x && ls",
                      "bash -c 'A=1; ls'", "timeout 5 export A=1", "ls $CDPATH")
        breach, _ = self.judge(["FOO=1 command cat /outside/s"])
        self.assertEqual(len(breach), 1)  # still checked for paths

    def test_cdpath_anywhere_makes_a_cd_unjudged(self):
        self.unjudged("echo CDPATH; cd sub && ls", "bash -c 'cd sub && ls' CDPATH")

    def test_scripts_run_as_programs_are_always_unjudged(self):  # STOP 5, class (c)
        self.unjudged("python3 test_scope.py", "python3 -I tests/x.py", "bash tests/x.sh",
                      "sh ./x.sh", "node x.js", "perl x.pl", "bash")
        self.unjudged("python3 test_scope.py", run_dir=HERE)
        breach, unjudged = self.judge(["python3 /outside/x.py"])
        self.assertEqual((len(breach), len(unjudged)), (1, 1))

    def test_every_clean_capable_tool_has_an_option_allowlist(self):  # class (b)
        self.unjudged("sort --compress-program=/bin/sh a", "sort -o /outside/f a",
                      "sort --output=/tmp/x a", "sort -T /tmp a", "diff --no-index a b",
                      "diff -x pat a b", "cmp --foo a b", "uniq -X a", "wc --files0-from=a",
                      "cat --bogus a", "ls --bogus", "du -X f", "head --bogus a",
                      "tail --follow-all a", "git log --output=x", "git grep -O",
                      "git diff --no-index a b", "git blame --contents f",
                      "realpath --relative-to=/etc a", "readlink --bogus a",
                      "sort --compress-prog=x a", "rg --pre cat foo", "grep --bogus x")
        self.assertEqual(self.judge(["sort -u -k2 a", "cat -n a b", "wc -l a", "ls -la",
                                     "head -n 5 a", "tail -5 a", "diff -u a b", "cmp a b",
                                     "uniq -c a", "git log --oneline -n 3 -- a",
                                     "git diff --stat HEAD~1", "git status --short",
                                     "git grep -n foo -- a"]), ([], []))

    def test_a_carriage_return_or_control_character_is_unjudged(self):  # class (d)
        self.unjudged("echo a\r; cat /etc/passwd", "ls\r/etc", "ls\x0b/etc", "ls\x1b[0m",
                      "ls\x7f", "bash -c 'ls\rcat /etc/passwd'")
        self.assertEqual(self.judge(["ls\t.\nls ."]), ([], []))

    def test_a_hash_inside_a_word_is_not_a_comment(self):
        self.assertEqual(len(self.judge(["ls a#b; cat /etc/passwd"])[0]), 1)
        self.assertEqual(len(self.judge(["ls ${x}#; cat /etc/passwd"])[0]), 1)


if __name__ == "__main__":
    unittest.main()
