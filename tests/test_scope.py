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

    def test_pattern_with_regex_characters_is_not_a_path(self):
        self.assertEqual(self.judge(["rg '/(a|b)/' ."]), ([], []))

    def test_zero_commands_give_two_empty_lists(self):
        self.assertEqual(self.judge([]), ([], []))


if __name__ == "__main__":
    unittest.main()
