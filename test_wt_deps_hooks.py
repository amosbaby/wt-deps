import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import wt_deps as w  # noqa: E402
import wt_deps_hooks as h  # noqa: E402
from test_wt_deps import (FakeProbe, _add_wt, _append, _git, _install_bun, _iso, _snapshot,  # noqa: E402
                          _touch, _write_marker, make_escaping_worktree, make_repo)  # 副作用：tempfile.tempdir 指向会话级临时根

# 用跑测试的解释器启动钩子：在 /usr/bin/python3 下跑套件时，钩子入口也在 3.9 下跑
HOOK = [sys.executable, "-I", "-B", os.path.join(HERE, "wt_deps_hooks.py")]


def run_hook(kind, data, *extra):
    return subprocess.run(HOOK + [kind] + list(extra), input=json.dumps(data), capture_output=True, text=True,
                          encoding="utf-8")


def bash(cmd, cwd):
    return h.guard_reason({"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": cmd}})


def start(cwd, source="startup", auto_mirror=False):
    return h.session_start_message({"source": source, "cwd": cwd}, auto_mirror=auto_mirror)


class GuardTests(unittest.TestCase):
    def test_guard_blocks_installs_in_mirror(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        for cmd in ("bun add zod", "bun install", "bun i", "yarn add x", "yarn", "yarn && echo ok", "npm ci",
                    "pnpm --filter web add x", "FOO=1 bun remove zod", "bun update", "yarn workspace web add x",
                    "yarn --frozen-lockfile", "yarn install"):
            self.assertIn("shallow mirror of " + os.path.realpath(main), bash(cmd, wt) or "", cmd)

    def test_guard_allows_everything_else(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        for cmd in ("bun run type-check", "bun run add", "yarn add:icons", "yarn build", "echo yarnx", "bunx tsc",
                    "npm run install-hooks", "WT_DEPS_OK=1 bun add zod", "git status",
                    "yarn --version", "yarn -v", "yarn --help", "npm i -g typescript", "npm install --global x",
                    "pnpm add -g x", "bun add -g x"):
            self.assertIsNone(bash(cmd, wt), cmd)
        self.assertIsNone(bash("bun add zod", main))                       # 主工作区不拦
        _, real = make_repo("bun"); os.makedirs(os.path.join(real, "node_modules"))
        self.assertIsNone(bash("bun add zod", real))                       # 真实安装的 worktree 不拦

    def test_guard_npm_and_pnpm_mirrors(self):
        # 子命令依据 npm、pnpm 官方命令文档；pnpm 的 add / remove / install / prune / rebuild / fetch 实测会写进来源
        main, n = make_repo("npm"); w.ensure(n)
        _, p = make_repo("pnpm"); w.ensure(p, probe=FakeProbe("false"))
        self.assertEqual((w.mode(n), w.mode(p)), ("mirror", "mirror"))
        blocked = {n: ("npm install", "npm i lodash", "npm ci", "npm uninstall lodash", "npm r lodash", "npm update",
                       "npm u", "npm prune", "npm rebuild", "npm rb", "npm dedupe", "npm ddp", "npm link ../x",
                       "npm ln ../x", "npm unlink x", "npm install-test", "npm it", "npm cit", "npm clean-install",
                       "npm audit fix", "npm audit fix --force", "npm -w ui install x", "npm --workspace ui i x",
                       "npm --workspace=ui install x", "npm install x -w ui", "npm --workspaces install"),
                   p: ("pnpm install", "pnpm i", "pnpm add x", "pnpm -w add x", "pnpm -r install",
                       "pnpm --filter a add x", "pnpm remove x", "pnpm rm x", "pnpm update", "pnpm up -r",
                       "pnpm prune", "pnpm rebuild", "pnpm rb", "pnpm fetch", "pnpm dedupe", "pnpm link ../x",
                       "pnpm unlink", "pnpm install-test", "pnpm it", "pnpm patch-commit /tmp/x", "pnpm ci",
                       "pnpm clean-install")}
        allowed = {n: ("npm run build", "npm run rebuild", "npm test", "npm audit", "npm audit signatures",
                       "npm -w ui run build", "npm run build -w ui", "npm exec tsc", "npx tsc --noEmit",
                       "npm view lodash version", "npm pkg get name", "npm ls", "npm install -g x",
                       "yarn rebuild", "yarn prune", "bun run fetch", "yarn fetch"),   # 别的包管理器里这些只是脚本名
                   p: ("pnpm run build", "pnpm run prune", "pnpm build", "pnpm exec tsc", "pnpm -w run build",
                       "pnpm --filter a run build", "pnpm dlx cowsay hi", "pnpm audit", "pnpm audit --fix",
                       "pnpm store prune", "pnpm ls", "pnpm why react", "pnpm add -g x", "pnpm import")}
        for wt in (n, p):
            for cmd in blocked[wt]:
                self.assertIn("shallow mirror of " + os.path.realpath(main if wt == n else os.path.join(os.path.dirname(p), "main")),
                              bash(cmd, wt) or "", cmd)
            for cmd in allowed[wt]:
                self.assertIsNone(bash(cmd, wt), cmd)
        self.assertIsNotNone(bash("pnpm --dir %s add x" % p, "/"))          # pnpm 的 --dir 和 -C 一样指定目录
        self.assertIsNotNone(bash("pnpm --dir=%s install" % p, "/"))
        self.assertIsNotNone(bash("npm --prefix %s install" % n, "/"))
        self.assertIsNone(bash("pnpm --dir %s run build" % p, "/"))

    def test_guard_follows_cd_and_cwd_flag(self):         # Review Focus 4
        main, wt = make_repo("bun"); w.ensure(wt)
        self.assertIsNotNone(bash("cd %s && yarn add x" % wt, main))
        self.assertIsNotNone(bash("cd '%s/apps/web' && bun add x" % wt, "/"))
        self.assertIsNotNone(bash("bun --cwd %s add x" % wt, main))
        self.assertIsNotNone(bash("cd apps/web && bun add x", wt))

    def test_guard_is_sequential_and_names_worktree(self):   # F4
        main, m = make_repo("bun"); w.ensure(m)
        _, o = make_repo("bun")                               # 另一个普通仓库，没有镜像
        for cmd in ("git -C %s log --oneline | head -1; yarn install" % m,
                    "cd %s && git status; cd %s && yarn install" % (m, o)):
            self.assertIsNone(bash(cmd, o), cmd)
        self.assertIsNone(bash("cd %s && yarn install" % o, m))                       # 从镜像里 cd 出去也放行
        expected = ("wt-deps: node_modules in %s is a shallow mirror of %s; installing there would write into "
                    "that checkout. Run ~/.claude/orca-workflow/wt-deps detach %s first (removes the mirror, then "
                    "does a real install), then retry. To run this command anyway, prefix it with WT_DEPS_OK=1."
                    % (m, main, m))
        self.assertEqual(bash("cd %s && bun install" % m, o), expected)
        self.assertEqual(bash("bun --cwd %s add x" % m, o), expected)
        self.assertEqual(bash("bun --cwd=%s add x" % m, o), expected)
        self.assertEqual(bash("pnpm -C %s add x" % m, o), expected)
        self.assertEqual(bash("cd %s && cd %s && yarn" % (os.path.basename(m), "apps/web"), os.path.dirname(m)),
                         expected)                            # cd a && cd b：相对路径逐段累积
        self.assertEqual(bash("cd %s && bun --cwd apps/web add x" % m, o), expected)   # 选项值相对当前目录
        self.assertEqual(bash("cd - && bun install", m), expected)                    # cd - 不改变当前目录
        with mock.patch.dict(os.environ, {"HOME": o}):
            self.assertIsNone(bash("cd && bun install", m))                            # 裸 cd 回 HOME
            self.assertIsNone(bash("cd ~ && bun install", m))
            self.assertEqual(bash("cd %s && cd && cd %s && bun i" % (o, m), o), expected)
        self.assertIsNone(bash("bun --cwd %s add x; cd %s" % (o, m), o))              # cd 只影响后面的段
        self.assertIsNone(bash("git -C %s status && bun --cwd %s add x" % (m, o), o))  # -C 只看安装段自己的

    def test_guard_shell_keywords_and_command_lookup(self):  # F5
        main, wt = make_repo("bun"); w.ensure(wt)
        for cmd in ("if [ ! -d node_modules ]; then bun install; fi", "! bun install", "{ bun install; }",
                    "while true; do yarn add x; done", "until false; do bun add x; done",
                    "if false; then :; elif true; then npm ci; fi", "if false; then :; else pnpm add x; fi",
                    "command yarn add x", "command -p bun install"):
            self.assertIsNotNone(bash(cmd, wt), cmd)
        for cmd in ("command -v yarn", "command -V bun", "command -v yarn && echo has-yarn",
                    "if command -v yarn >/dev/null; then echo y; fi", "command -v yarn || command -v bun"):
            self.assertIsNone(bash(cmd, wt), cmd)

    def test_guard_names_the_sibling_a_mirror_comes_from(self):
        main, wt = make_repo("bun"); _append(os.path.join(main, "bun.lock"), "x")
        sib = _add_wt(main, "sib"); _install_bun(sib)
        self.assertEqual(start(wt, auto_mirror=True),
                         "wt-deps: mirrored 3 entries from %s。%s" % (sib, h.MSG_MIRROR_NOTICE))
        reason = bash("bun add zod", wt)
        self.assertIn("is a shallow mirror of %s; installing there would write into that checkout." % sib, reason)
        self.assertNotIn("main checkout", reason)

    def test_guard_contract(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        p = run_hook("pretooluse", {"tool_name": "Bash", "cwd": wt, "tool_input": {"command": "bun add zod"}})
        out = json.loads(p.stdout)["hookSpecificOutput"]
        self.assertEqual((p.returncode, out["hookEventName"], out["permissionDecision"]), (0, "PreToolUse", "deny"))
        p = run_hook("pretooluse", {"tool_name": "Bash", "cwd": wt, "tool_input": {"command": "ls"}})
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        p = subprocess.run(HOOK + ["pretooluse"], input="not json", capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (0, ""))


class SessionStartTests(unittest.TestCase):
    def assertMirrorNotice(self, msg):
        self.assertIn(h.MSG_MIRROR_NOTICE, msg)
        for part in ("浅镜像", "install、add、remove", "dev server", "wt-deps detach", "工作区包", "typecheck"):
            self.assertIn(part, msg)

    def test_session_start_builds_mirror(self):
        main, wt = make_repo("bun")
        msg = start(os.path.join(wt, "apps", "web"), auto_mirror=True)
        self.assertTrue(msg.startswith("wt-deps: mirrored ")); self.assertMirrorNotice(msg)
        self.assertEqual(w.mode(wt), "mirror")

    def test_session_start_without_flag_leaves_none_alone(self):      # F1.4：自动搭镜像默认关
        main, wt = make_repo("bun")
        for source in ("startup", "resume"):
            self.assertIsNone(start(wt, source))
        self.assertFalse(os.path.lexists(os.path.join(wt, "node_modules")))

    def test_session_start_quiet_cases(self):
        main, wt = make_repo("bun")
        self.assertIsNone(start(wt, "compact", auto_mirror=True))
        self.assertIsNone(start(main, auto_mirror=True))
        self.assertIsNone(start(tempfile.mkdtemp(), auto_mirror=True))
        self.assertEqual(w.mode(wt), "none")
        os.makedirs(os.path.join(wt, "node_modules"))                    # real：什么都不说
        self.assertIsNone(start(wt, auto_mirror=True)); self.assertIsNone(start(wt, "resume"))

    def test_session_start_lockfile_differs(self):
        main, wt = make_repo("bun"); _append(os.path.join(wt, "bun.lock"), "x")
        msg = start(wt, "resume", auto_mirror=True)
        self.assertEqual(msg, h.MSG_NEEDS_INSTALL); self.assertIn("wt-deps ensure", msg)
        self.assertEqual(w.mode(wt), "none")

    def test_session_start_mirrors_npm(self):
        main, wt = make_repo("npm")
        msg = start(wt, auto_mirror=True)
        self.assertTrue(msg.startswith("wt-deps: mirrored ")); self.assertMirrorNotice(msg)
        self.assertEqual(w.mode(wt), "mirror")

    def test_session_start_pnpm_that_cannot_be_asked_needs_install(self):
        # 没有可用的 pnpm（或它会在脚本前自动安装）时不搭镜像，提示走 wt-deps ensure
        main, wt = make_repo("pnpm")
        with mock.patch.object(w, "_probe", lambda cmd, cwd: None):
            msg = start(wt, auto_mirror=True)
        self.assertEqual(msg, h.MSG_NEEDS_INSTALL)
        self.assertEqual(w.mode(wt), "none")

    def test_session_start_layout_not_mirrorable(self):
        main, wt = make_escaping_worktree()
        msg = start(wt, auto_mirror=True)
        self.assertIn("wt-deps ensure", msg); self.assertIn("包管理器布局不支持", msg)
        self.assertEqual(w.mode(wt), "none")

    def test_session_start_error_surfaced(self):
        main, wt = make_repo("bun"); os.makedirs(os.path.join(wt, "apps/web/node_modules"))
        msg = start(wt, auto_mirror=True)
        self.assertTrue(msg.startswith("wt-deps: error: partial node_modules at apps/web/node_modules: "), msg)
        self.assertEqual(w.mode(wt), "none")

    def test_session_start_fresh_mirror_speaks_every_session(self):   # F2：已有镜像也告诉之后的会话
        main, wt = make_repo("bun"); w.ensure(wt)
        before = _snapshot(wt)
        for source in ("resume", "startup"):
            msg = start(os.path.join(wt, "apps"), source)
            self.assertEqual(msg, "wt-deps: " + h.MSG_MIRROR_NOTICE); self.assertMirrorNotice(msg)
        self.assertEqual(_snapshot(wt), before)

    def test_session_start_stale_mirror_warns_without_mutation(self):
        for changed in ("main", "wt"):
            main, wt = make_repo("bun"); w.ensure(wt)
            _append(os.path.join(main if changed == "main" else wt, "bun.lock"), "y")
            before = _snapshot(wt)
            msg = start(wt, "resume", auto_mirror=True)
            self.assertEqual(msg, "wt-deps: " + h.MSG_STALE + h.MSG_MIRROR_NOTICE, changed)
            for part in ("过期", "锁文件", "typecheck", "wt-deps ensure", "真实安装"):
                self.assertIn(part, h.MSG_STALE)
            self.assertEqual(_snapshot(wt), before, changed)

    def test_session_start_mirror_whose_source_lost_its_install_is_stale(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        shutil.rmtree(os.path.join(main, "node_modules"))
        before = _snapshot(wt)
        self.assertEqual(start(wt), "wt-deps: " + h.MSG_STALE + h.MSG_MIRROR_NOTICE)
        self.assertEqual(_snapshot(wt), before)

    def test_session_start_mirror_that_cannot_be_checked(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        os.remove(os.path.join(wt, "bun.lock"))
        before = _snapshot(wt)
        msg = start(wt)
        self.assertEqual(msg, h.MSG_DANGLING % "no lockfile in this worktree")
        self.assertIn("wt-deps detach", msg); self.assertEqual(_snapshot(wt), before)

    def test_session_start_building_marker(self):
        main, wt = make_repo("bun")                                       # 旧的中断标记：修好（不需要开关）
        _write_marker(wt, {"state": "building", "dirs": ["node_modules"], "created": _iso(w.BUILDING_GRACE_S + 5)})
        msg = start(wt)
        self.assertTrue(msg.startswith("wt-deps: mirrored "), msg); self.assertMirrorNotice(msg)
        self.assertEqual(w.mode(wt), "mirror")
        main, wt = make_repo("bun")                                       # 年轻的标记：别人在搭，不拆
        _write_marker(wt, {"state": "building", "dirs": ["node_modules"], "created": _iso(1)})
        before = _snapshot(wt)
        msg = start(wt, "resume")
        self.assertEqual(msg, "wt-deps: " + h.MSG_MIRROR_NOTICE)
        self.assertEqual(_snapshot(wt), before); self.assertEqual(w.mode(wt), "building")

    def test_session_start_names_install_scripts_the_mirror_did_not_run(self):
        scripts = json.dumps({"scripts": {"prepare": "husky"}})
        main, wt = make_repo("yarn")
        _touch(wt, "package.json", scripts)
        _touch(wt, "packages/ui/package.json", json.dumps({"scripts": {"postinstall": "x"}}))
        tail = h.MSG_MIRROR_NOTICE + h.MSG_SCRIPTS % ". (prepare), packages/ui (postinstall)"
        msg = start(wt, auto_mirror=True)                                 # 刚搭好
        self.assertTrue(msg.startswith("wt-deps: mirrored "), msg); self.assertTrue(msg.endswith("。" + tail), msg)
        self.assertEqual(start(os.path.join(wt, "packages"), "resume"), "wt-deps: " + tail)   # 之后每个会话都说
        _append(os.path.join(main, "yarn.lock"), "y")
        self.assertEqual(start(wt), "wt-deps: " + h.MSG_STALE + tail)     # 过期的警告在前
        for part in ("安装脚本", "没有运行", "提交钩子", "node_modules"):
            self.assertIn(part, h.MSG_SCRIPTS)
        main, wt = make_repo("yarn"); _touch(wt, "package.json", scripts)  # 别人正在搭
        _write_marker(wt, {"state": "building", "dirs": ["node_modules"], "created": _iso(1)})
        self.assertEqual(start(wt, "resume"), "wt-deps: " + h.MSG_MIRROR_NOTICE + h.MSG_SCRIPTS % ". (prepare)")
        main, wt = make_repo("yarn"); _touch(wt, "package.json", scripts)  # 要真实安装：安装时自己会跑，不提
        _append(os.path.join(wt, "yarn.lock"), "x")
        self.assertEqual(start(wt, auto_mirror=True), h.MSG_NEEDS_INSTALL)
        main, wt = make_repo("yarn"); _touch(wt, "package.json", scripts)  # 经过真实的钩子入口
        p = run_hook("session-start", {"source": "startup", "cwd": wt}, "--auto-mirror")
        self.assertEqual(p.returncode, 0); self.assertTrue(p.stdout.endswith(h.MSG_SCRIPTS % ". (prepare)" + "\n"), p.stdout)

    def test_session_start_contract(self):
        main, wt = make_repo("yarn")
        p = run_hook("session-start", {"source": "startup", "cwd": wt})          # 不带开关：不动
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", "")); self.assertEqual(w.mode(wt), "none")
        p = run_hook("session-start", {"source": "startup", "cwd": wt}, "--bogus")   # 未知参数：警告并当作没有
        self.assertEqual((p.returncode, p.stdout), (0, "")); self.assertEqual(len(p.stderr.splitlines()), 1)
        self.assertIn("--bogus", p.stderr); self.assertEqual(w.mode(wt), "none")
        p = run_hook("session-start", {"source": "startup", "cwd": wt}, "--auto-mirror")
        self.assertEqual(p.returncode, 0); self.assertTrue(p.stdout.startswith("wt-deps: mirrored "))
        self.assertIn(h.MSG_MIRROR_NOTICE, p.stdout); self.assertEqual(w.mode(wt), "mirror")
        p = subprocess.run(HOOK + ["session-start"], input="{", capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (0, ""))


class FailOpenTests(unittest.TestCase):
    def test_broken_wt_deps_import_still_exits_zero(self):          # wt_deps.py 被改坏时钩子不能报错
        for broken in ('raise RuntimeError("boom")\n', "def (:\n"):
            d = tempfile.mkdtemp()
            shutil.copy(os.path.join(HERE, "wt_deps_hooks.py"), d)
            with open(os.path.join(d, "wt_deps.py"), "w") as f:
                f.write(broken)
            hook = [sys.executable, "-I", "-B", os.path.join(d, "wt_deps_hooks.py")]
            for kind, data in (("pretooluse", {"tool_name": "Bash", "cwd": d, "tool_input": {"command": "bun add x"}}),
                               ("session-start", {"source": "startup", "cwd": d})):
                p = subprocess.run(hook + [kind], input=json.dumps(data), capture_output=True, text=True)
                self.assertEqual((p.returncode, p.stdout), (0, ""), (kind, broken, p.stderr))
                self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
                self.assertIn("cannot import wt_deps", p.stderr)
            # 只有含安装段的命令才导入 wt_deps（F6）：别的命令连坏掉的模块都碰不到
            for cmd in ("ls", "git status", "bun run build", "yarn build && echo yarn"):
                data = {"tool_name": "Bash", "cwd": d, "tool_input": {"command": cmd}}
                p = subprocess.run(hook + ["pretooluse"], input=json.dumps(data), capture_output=True, text=True)
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""), (cmd, broken))

    def test_internal_exception_exits_zero_with_empty_stdout(self):  # F10：进程级
        main, wt = make_repo("bun"); w.ensure(wt)
        # cwd 含 \u0000：3.15 的 realpath 抛 ValueError；3.9 不抛（向上找不到 worktree），两者都必须 exit 0、stdout 空
        for kind, data in (("session-start", {"source": "startup", "cwd": "/\u0000x"}),
                           ("pretooluse", {"tool_name": "Bash", "cwd": "/\u0000x",
                                           "tool_input": {"command": "bun add x"}})):
            p = run_hook(kind, data)
            self.assertEqual((p.returncode, p.stdout), (0, ""), (kind, p.stderr))
        # 两个解释器下都必然抛异常的情形：镜像 worktree 的 .git 指向不存在的 gitdir，git worktree list 失败
        with open(os.path.join(wt, ".git"), "w") as f:
            f.write("gitdir: %s/missing/.git/worktrees/wt\n" % os.path.dirname(wt))
        p = run_hook("session-start", {"source": "resume", "cwd": wt})
        self.assertEqual((p.returncode, p.stdout), (0, ""), p.stderr)
        self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr); self.assertIn("RuntimeError", p.stderr)


if __name__ == "__main__":
    unittest.main()
