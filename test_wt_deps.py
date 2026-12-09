import atexit
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import wt_deps as w  # noqa: E402

# 所有临时目录集中在一个根下，进程退出时整体清理
_ROOT = os.path.realpath(tempfile.mkdtemp(prefix="wt-deps-test-"))
tempfile.tempdir = _ROOT
atexit.register(shutil.rmtree, _ROOT, True)

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]


def _git(cwd, *args):
    subprocess.run(_GIT + list(args), cwd=cwd, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _touch(root, rel, text=""):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def _link(root, rel, target):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.symlink(target, path)


def _append(path, text):
    with open(path, "a") as f:
        f.write(text)


def _snapshot(root):
    """root 下所有条目（不跟随软链接，跳过 .git）：相对路径 + 软链接目标或文件大小，用来断言「没被动过」。"""
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x != ".git"]
        for n in dirs + files:
            p = os.path.join(d, n)
            info = " -> " + os.readlink(p) if os.path.islink(p) else " %d" % os.lstat(p).st_size
            out.append(os.path.relpath(p, root) + info)
    return sorted(out)


def _set_marker(wt, **fields):
    path = os.path.join(wt, "node_modules", w.MARKER)
    with open(path, "r") as f:
        data = json.load(f)
    data.update(fields)
    with open(path, "w") as f:
        json.dump(data, f)


def make_repo(layout):
    """在临时目录建主仓库（提交被跟踪文件、手工伪造 node_modules）和一个附属 worktree，返回 (main, wt)。"""
    tmp = tempfile.mkdtemp()
    main = os.path.join(tmp, "main")
    wt = os.path.join(tmp, "wt")
    os.makedirs(main)
    _git(main, "init", "-q", "-b", "main")
    if layout == "bun":
        tracked = ["package.json", "bun.lock", "apps/web/package.json", "packages/sdk/package.json"]
    elif layout == "yarn":
        tracked = ["package.json", "yarn.lock", "packages/ui/package.json"]
    else:
        raise ValueError(layout)
    for rel in tracked:
        _touch(main, rel, "{}\n")
    _touch(main, ".gitignore", "node_modules\n")
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "init")

    if layout == "bun":
        _touch(main, "node_modules/.bun/react@18/node_modules/react/index.js")
        _link(main, "node_modules/react", ".bun/react@18/node_modules/react")
        _touch(main, "node_modules/.bin/tsc")
        _touch(main, "node_modules/.cache/x")
        _touch(main, "node_modules/.DS_Store")
        _link(main, "apps/web/node_modules/react", "../../../node_modules/.bun/react@18/node_modules/react")
        _link(main, "apps/web/node_modules/@acme/sdk", "../../../../packages/sdk")
        _touch(main, "apps/web/node_modules/@types/Remote/index.d.ts")
        _touch(main, "apps/web/node_modules/.tmp/app.tsbuildinfo")
        _touch(main, ".claude/worktrees/x/package.json", "{}\n")
        _touch(main, ".claude/worktrees/x/node_modules/y/index.js")
    else:
        _touch(main, "node_modules/lodash/index.js")
        _touch(main, "node_modules/@babel/core/index.js")
        _link(main, "node_modules/@acme/ui", "../../packages/ui")
        _touch(main, "node_modules/.bin/tsc")
        _touch(main, "node_modules/.cache/x")
        _touch(main, "node_modules/.yarn-integrity")

    _git(main, "worktree", "add", "-q", "--detach", wt, "HEAD")
    return os.path.realpath(main), os.path.realpath(wt)


def make_npm_worktree():
    """主仓库换成 package-lock.json（布局不可镜像）后新建的附属 worktree，返回 (main, wt)。"""
    main, _ = make_repo("yarn")
    _git(main, "mv", "yarn.lock", "package-lock.json")
    _git(main, "commit", "-q", "-m", "switch to npm")
    wt = os.path.join(os.path.dirname(main), "wt-npm")
    _git(main, "worktree", "add", "-q", "--detach", wt, "HEAD")
    return main, os.path.realpath(wt)


def _add_wt(main, name):
    """给 main 再建一个附属 worktree（与 make_repo 的 wt 同一个提交），返回它的 realpath。"""
    path = os.path.join(os.path.dirname(main), name)
    _git(main, "worktree", "add", "-q", "--detach", path, "HEAD")
    return os.path.realpath(path)


def _sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _install_bun(root, stamp=True):
    """在 root 里伪造一份 bun 真实安装（没有镜像标记）。stamp=True 时带上 wt-deps 装完后写下的安装戳。"""
    _touch(root, "node_modules/.bun/react@18/node_modules/react/index.js")
    _link(root, "node_modules/react", ".bun/react@18/node_modules/react")
    _link(root, "apps/web/node_modules/react", "../../../node_modules/.bun/react@18/node_modules/react")
    if stamp:
        _touch(root, "node_modules/.wt-deps-installed",
               json.dumps({"lockfile": "bun.lock", "sha256": _sha(os.path.join(root, "bun.lock"))}))


def _write_marker(wt, data):
    os.makedirs(os.path.join(wt, "node_modules"), exist_ok=True)
    with open(os.path.join(wt, "node_modules", w.MARKER), "w") as f:
        json.dump(data, f)


def _iso(seconds_ago):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat(timespec="seconds")


def _make_owner(wt, state):
    """模拟另一个进程抢先占了根 node_modules：real=真实安装，mirror=搭好的镜像，building=正在搭。"""
    os.makedirs(os.path.join(wt, "node_modules", "keep"))
    if state != "real":
        _write_marker(wt, {"state": "ready" if state == "mirror" else "building",
                           "dirs": ["node_modules"], "created": _iso(0)})


class Cap:
    """带 .buffer 的内存文本流（wt_deps._out 写 .buffer），替换 sys.stdout / sys.stderr 用。"""
    def __init__(self):
        self.raw = io.BytesIO()
        self.stream = io.TextIOWrapper(self.raw, encoding="utf-8")
    def text(self):
        self.stream.flush()
        return self.raw.getvalue().decode("utf-8")


class captured_stderr:
    def __enter__(self):
        self.cap, self.old = Cap(), sys.stderr
        sys.stderr = self.cap.stream
        return self.cap
    def __exit__(self, *exc):
        sys.stderr = self.old


class InstallingRun:
    """像真的包管理器那样在 cwd 里留下 node_modules 的假安装器（它自己不写安装戳）。"""
    def __init__(self, rc=0): self.rc = rc
    def __call__(self, argv, cwd=None):
        _install_bun(cwd, stamp=False)
        return self.rc


class FakeRun:
    def __init__(self, rc=0, stderr=None): self.calls, self.rc, self.stderr, self.stderr_at_call = [], rc, stderr, []
    def __call__(self, argv, cwd=None):
        self.calls.append((argv, cwd))
        if self.stderr is not None:          # 记下被调用那一刻 stderr 上已有的内容
            self.stderr_at_call.append(self.stderr.text())
        return self.rc


def run_cli(args, cwd):
    """进程内跑 wt_deps.main；真实安装被换成记录器，绝不会起包管理器。返回 (code, stdout, stderr, 安装记录)。"""
    out, err, installs = Cap(), Cap(), []
    old_cwd, old_out, old_err = os.getcwd(), sys.stdout, sys.stderr
    fake_install = lambda worktree, lockfile, run: installs.append((lockfile, worktree))
    try:
        os.chdir(cwd)
        sys.stdout, sys.stderr = out.stream, err.stream
        with mock.patch.object(w, "_install", fake_install):
            code = w.main(["wt-deps"] + list(args))
    finally:
        os.chdir(old_cwd)
        sys.stdout, sys.stderr = old_out, old_err
    return code, out.text(), err.text(), installs


class WtDepsTest(unittest.TestCase):
    def test_resolve_skips(self):
        main, wt = make_repo("bun")
        with self.assertRaises(w.Skip) as c: w.resolve(main)
        self.assertEqual(str(c.exception), "this is the main worktree")
        with self.assertRaises(w.Skip) as c: w.resolve(tempfile.mkdtemp())
        self.assertEqual(str(c.exception), "not inside a git worktree")
        shutil.rmtree(os.path.join(main, "node_modules"))                 # 主工作区没装依赖：只是没有来源
        self.assertIsNone(w.resolve(wt).main)
        os.remove(os.path.join(wt, "bun.lock"))
        with self.assertRaises(w.Skip) as c: w.resolve(wt)
        self.assertEqual(str(c.exception), "no lockfile in this worktree")

    def test_resolve_from_subdir(self):
        main, wt = make_repo("bun")
        r = w.resolve(os.path.join(wt, "apps", "web"))
        self.assertEqual((os.path.realpath(r.worktree), os.path.realpath(r.main), r.lockfile),
                         (os.path.realpath(wt), os.path.realpath(main), "bun.lock"))

    def test_bun_layout_mirror(self):
        main, wt = make_repo("bun"); repo = w.resolve(wt)
        self.assertEqual(w.mirror_dirs(repo), ["node_modules", "apps/web/node_modules"])
        n = w.build_mirror(repo)
        rp = os.path.realpath
        self.assertFalse(os.path.islink(os.path.join(wt, "node_modules")))
        self.assertEqual(rp(os.path.join(wt, "apps/web/node_modules/@acme/sdk")), rp(os.path.join(wt, "packages/sdk")))
        self.assertEqual(rp(os.path.join(wt, "apps/web/node_modules/react")),
                         rp(os.path.join(main, "node_modules/.bun/react@18/node_modules/react")))
        self.assertEqual(os.readlink(os.path.join(wt, "apps/web/node_modules/@types/Remote")),
                         os.path.join(repo.main, "apps/web/node_modules/@types/Remote"))
        self.assertFalse(os.path.islink(os.path.join(wt, "apps/web/node_modules/@types")))
        for gone in ("node_modules/.cache", "node_modules/.DS_Store", "apps/web/node_modules/.tmp"):
            self.assertFalse(os.path.lexists(os.path.join(wt, gone)))
        self.assertTrue(os.path.islink(os.path.join(wt, "node_modules/.bin")))
        self.assertTrue(os.path.islink(os.path.join(wt, "node_modules/.bun")))
        m = w.read_marker(wt)
        self.assertEqual((m["state"], m["lockfile"], m["dirs"]), ("ready", "bun.lock", ["node_modules", "apps/web/node_modules"]))
        self.assertEqual(w.mode(wt), "mirror"); self.assertLess(n, 20)

    def test_yarn_layout_mirror(self):
        main, wt = make_repo("yarn"); w.build_mirror(w.resolve(wt))
        rp = os.path.realpath
        self.assertEqual(rp(os.path.join(wt, "node_modules/@acme/ui")), rp(os.path.join(wt, "packages/ui")))
        self.assertEqual(rp(os.path.join(wt, "node_modules/@babel/core")), rp(os.path.join(main, "node_modules/@babel/core")))
        self.assertEqual(rp(os.path.join(wt, "node_modules/lodash")), rp(os.path.join(main, "node_modules/lodash")))
        self.assertFalse(os.path.lexists(os.path.join(wt, "node_modules/.yarn-integrity")))

    def test_untracked_nested_node_modules_ignored(self):
        main, wt = make_repo("bun"); w.build_mirror(w.resolve(wt))
        self.assertFalse(os.path.lexists(os.path.join(wt, ".claude")))

    def test_writes_inside_mirror_stay_in_worktree(self):
        main, wt = make_repo("bun"); w.build_mirror(w.resolve(wt))
        os.makedirs(os.path.join(wt, "apps/web/node_modules/.tmp"))
        open(os.path.join(wt, "apps/web/node_modules/.tmp/new"), "w").close()
        self.assertFalse(os.path.exists(os.path.join(main, "apps/web/node_modules/.tmp/new")))

    def test_interrupted_build_is_rebuilt(self):          # Review Focus 1（mode 部分；重建在 Task 2 的 ensure 里断言）
        main, wt = make_repo("bun")
        os.makedirs(os.path.join(wt, "node_modules"))
        with open(os.path.join(wt, "node_modules", w.MARKER), "w") as f:
            json.dump({"state": "building", "dirs": ["node_modules"]}, f)
        self.assertEqual(w.mode(wt), "building")

    def test_partial_target_refused(self):
        main, wt = make_repo("bun"); os.makedirs(os.path.join(wt, "apps/web/node_modules"))
        with self.assertRaises(RuntimeError): w.build_mirror(w.resolve(wt))
        self.assertFalse(os.path.lexists(os.path.join(wt, "node_modules")))
        code, msg = w.ensure(wt, install=False)                # 报错时说清是哪个目录、怎么恢复（F12）
        self.assertEqual(code, 1)
        self.assertTrue(msg.startswith("wt-deps: error: partial node_modules at apps/web/node_modules: "), msg)
        self.assertIn("remove", msg); self.assertIn("only symlinks", msg); self.assertIn("wt-deps ensure", msg)
        self.assertFalse(os.path.lexists(os.path.join(wt, "node_modules")))

    def test_source_requires_same_lockfile(self):
        main, wt = make_repo("bun")
        self.assertEqual(w.resolve(wt).main, main)
        with open(os.path.join(wt, "bun.lock"), "a") as f:
            f.write("x")
        self.assertIsNone(w.resolve(wt).main)

    def test_ensure_builds_then_is_idempotent(self):
        main, wt = make_repo("bun"); run = FakeRun()
        code, msg = w.ensure(wt, run=run)
        self.assertEqual(code, 0); self.assertTrue(msg.startswith("wt-deps: mirrored "))
        self.assertEqual(w.ensure(wt, run=run), (0, "wt-deps: ok: mirror present")); self.assertEqual(run.calls, [])

    def test_ensure_skip_and_real(self):
        main, wt = make_repo("bun")
        self.assertEqual(w.ensure(main), (0, "wt-deps: skip: this is the main worktree"))
        os.makedirs(os.path.join(wt, "node_modules"))
        self.assertEqual(w.ensure(wt), (0, "wt-deps: ok: real install present"))

    def test_ensure_lockfile_differs(self):
        main, wt = make_repo("bun"); _append(os.path.join(wt, "bun.lock"), "x")
        with captured_stderr() as err:
            run = FakeRun(stderr=err)
            self.assertEqual(w.ensure(wt, install=False, run=run), (3, "wt-deps: needs real install: run wt-deps ensure"))
            self.assertFalse(os.path.lexists(os.path.join(wt, "node_modules")))
            self.assertEqual(err.text(), "")
            self.assertEqual(w.ensure(wt, run=run), (0, "wt-deps: no installed checkout with the same lockfile: real install done"))
            self.assertEqual(run.calls, [(["bun", "install", "--frozen-lockfile"], os.path.realpath(wt))])
            # 回落到真实安装之前先说明原因和命令（F8）
            self.assertEqual(run.stderr_at_call, ["wt-deps: no installed checkout with the same lockfile: running bun install "
                                                  "--frozen-lockfile in %s\n" % os.path.realpath(wt)])
            self.assertEqual(w.ensure(wt, run=FakeRun(rc=1)),
                             (1, "wt-deps: error: install failed (exit 1): bun install --frozen-lockfile"))

    def test_ensure_rebuilds_interrupted(self):           # Review Focus 1
        main, wt = make_repo("bun")
        os.makedirs(os.path.join(wt, "node_modules"))
        with open(os.path.join(wt, "node_modules", w.MARKER), "w") as f:
            json.dump({"state": "building", "dirs": ["node_modules"]}, f)
        self.assertEqual(w.ensure(wt)[0], 0); self.assertEqual(w.mode(wt), "mirror")

    def test_stale_mirror_detected_and_rebuilt(self):     # Review Focus 5
        main, wt = make_repo("bun"); w.ensure(wt)
        for root in (main, wt): _append(os.path.join(root, "bun.lock"), "y")
        self.assertIn("fresh=no", w.status(wt))
        self.assertTrue(w.ensure(wt)[1].startswith("wt-deps: mirrored "))
        self.assertIn("fresh=yes", w.status(wt))

    def test_detach_leaves_main_untouched(self):          # Review Focus 3
        main, wt = make_repo("bun"); w.ensure(wt)
        snapshot = lambda: sorted(os.path.join(d, f) for d, _, fs in os.walk(main) if ".git" not in d for f in fs)
        before = snapshot(); run = FakeRun()
        os.makedirs(os.path.join(wt, "node_modules/.cache")); _append(os.path.join(wt, "node_modules/.cache/k"), "")
        self.assertEqual(w.detach(wt, install=False, run=run), (0, "wt-deps: detached"))
        self.assertEqual(snapshot(), before); self.assertEqual(run.calls, [])
        self.assertFalse(os.path.lexists(os.path.join(wt, "node_modules")))
        self.assertFalse(os.path.lexists(os.path.join(wt, "apps/web/node_modules")))

    def test_detach_when_main_node_modules_gone(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        shutil.rmtree(os.path.join(main, "node_modules"))
        run = FakeRun()
        self.assertEqual(w.detach(wt, run=run), (0, "wt-deps: detached: real install done"))
        self.assertEqual(run.calls, [(["bun", "install", "--frozen-lockfile"], os.path.realpath(wt))])
        self.assertEqual(w.mode(wt), "none")

    def assertDetachRefuses(self, wt, watched, fragment):
        """detach 必须以退出码 1 拒绝（消息含 fragment），且 watched 里每个目录的快照不变。"""
        before = [_snapshot(r) for r in watched]
        run = FakeRun()
        code, msg = w.detach(wt, install=False, run=run)
        self.assertEqual(code, 1, msg); self.assertIn("wt-deps: error:", msg); self.assertIn(fragment, msg)
        self.assertEqual([_snapshot(r) for r in watched], before); self.assertEqual(run.calls, [])

    def test_remove_mirror_refuses_symlinked_parent(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        shutil.rmtree(os.path.join(wt, "apps/web"))           # 中间目录换成指向主工作区的软链接
        os.symlink(os.path.join(main, "apps/web"), os.path.join(wt, "apps/web"))
        self.assertDetachRefuses(wt, [main], "outside worktree")
        self.assertEqual(w.mode(wt), "mirror")                # 校验先于任何删除：根镜像也没被动

    def test_remove_mirror_refuses_symlinked_node_modules(self):
        main, wt = make_repo("bun")
        other = os.path.join(os.path.dirname(wt), "other")    # 标记在软链接指向的目录里
        os.makedirs(os.path.join(other, "node_modules"))
        _append(os.path.join(other, "node_modules/keep"), "k")
        with open(os.path.join(other, "node_modules", w.MARKER), "w") as f:
            json.dump({"state": "ready", "dirs": ["node_modules"]}, f)
        os.symlink(os.path.join(other, "node_modules"), os.path.join(wt, "node_modules"))
        self.assertEqual(w.mode(wt), "mirror")
        self.assertDetachRefuses(wt, [main, other], "symlink")
        self.assertTrue(os.path.islink(os.path.join(wt, "node_modules")))

    def test_remove_mirror_refuses_dotdot_entries(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        for entry, fragment in (("../main/node_modules", "outside worktree"),   # 父目录逃出 worktree
                                ("apps/../node_modules", "unsafe mirror dir")):  # 未规范化，仍在 worktree 内
            _set_marker(wt, dirs=["node_modules", entry])
            self.assertDetachRefuses(wt, [main], fragment)
            self.assertEqual(w.mode(wt), "mirror")

    def test_remove_mirror_refuses_absolute_and_non_node_modules_entries(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        for entry in (os.path.join(main, "node_modules"), "packages", 5):
            _set_marker(wt, dirs=["node_modules", entry])
            self.assertDetachRefuses(wt, [main], "unsafe mirror dir")
            self.assertEqual(w.mode(wt), "mirror")
        self.assertTrue(os.path.isfile(os.path.join(wt, "packages/sdk/package.json")))

    def test_detach_refuses_real_install(self):
        main, wt = make_repo("bun"); os.makedirs(os.path.join(wt, "node_modules/keep"))
        self.assertEqual(w.detach(wt), (1, "wt-deps: not a mirror: nothing to detach"))
        self.assertTrue(os.path.isdir(os.path.join(wt, "node_modules/keep")))

    def test_status_lines(self):
        main, wt = make_repo("yarn")
        self.assertEqual(w.status(wt), "mode=none source=%s lockfile=yarn.lock fresh=-" % os.path.realpath(main))
        w.ensure(wt)
        self.assertEqual(w.status(wt), "mode=mirror source=%s lockfile=yarn.lock fresh=yes" % os.path.realpath(main))

    def test_cli_contract(self):
        main, wt = make_repo("bun")
        p = subprocess.run([os.path.join(HERE, "wt-deps"), "ensure", "--no-install", wt], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0); self.assertTrue(p.stdout.startswith("wt-deps: mirrored "))
        p = subprocess.run([os.path.join(HERE, "wt-deps"), "bogus"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 1)


class ClaimRaceTests(unittest.TestCase):                     # F1：不能和外部安装器抢根 node_modules
    def test_build_mirror_claim_lost_creates_nothing(self):
        main, wt = make_repo("bun"); repo = w.resolve(wt)
        real_sha = w.file_sha256

        def racing_sha(path):                                 # 预检之后、占位之前，别的进程建好了根 node_modules
            if not os.path.lexists(os.path.join(wt, "node_modules")):
                _make_owner(wt, "real")
            return real_sha(path)
        with mock.patch.object(w, "file_sha256", racing_sha):
            with self.assertRaises(RuntimeError) as c:
                w.build_mirror(repo)
        self.assertTrue(str(c.exception).startswith("partial node_modules at node_modules"), c.exception)
        self.assertEqual(os.listdir(os.path.join(wt, "node_modules")), ["keep"])   # 别人的目录原样不动
        self.assertFalse(os.path.lexists(os.path.join(wt, "apps/web/node_modules")))
        self.assertEqual(w.mode(wt), "real")

    def test_ensure_yields_to_other_owner(self):
        expected = {"real": "wt-deps: ok: real install present",
                    "mirror": "wt-deps: ok: mirror is being built by another process",
                    "building": "wt-deps: ok: mirror is being built by another process"}
        for state, msg in expected.items():
            main, wt = make_repo("bun")
            real_build = w.build_mirror
            owner = {}

            def racing_build(repo, wt=wt, state=state, owner=owner):   # ensure 看到 mode=none 之后别人抢先建了
                _make_owner(wt, state)
                owner["snap"] = _snapshot(wt)
                return real_build(repo)
            with mock.patch.object(w, "build_mirror", racing_build):
                self.assertEqual(w.ensure(wt, install=False), (0, msg), state)
            self.assertEqual(_snapshot(wt), owner["snap"], state)           # 别人建的东西原样不动，我们什么也没加
            self.assertEqual(w.mode(wt), state)

    def test_young_building_marker_left_alone(self):
        main, wt = make_repo("bun")
        _write_marker(wt, {"state": "building", "dirs": ["node_modules"], "created": _iso(5)})
        before = _snapshot(wt)
        self.assertEqual(w.ensure(wt, install=False), (0, "wt-deps: ok: mirror is being built by another process"))
        self.assertEqual(_snapshot(wt), before); self.assertEqual(w.mode(wt), "building")

    def test_old_or_unparseable_building_marker_rebuilt(self):
        for created in (_iso(w.BUILDING_GRACE_S + 5), "garbage", None, "2026-12-09T00:00:00"):
            main, wt = make_repo("bun")
            data = {"state": "building", "dirs": ["node_modules"]}
            if created is not None:
                data["created"] = created
            _write_marker(wt, data)
            code, msg = w.ensure(wt, install=False)
            self.assertEqual(code, 0, created); self.assertTrue(msg.startswith("wt-deps: mirrored "), (created, msg))
            self.assertEqual(w.mode(wt), "mirror")


class FallbackAndStaleTests(unittest.TestCase):              # F8 / F9 / F10
    def test_moved_main_makes_mirror_stale(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        self.assertFalse(w.is_stale(w.resolve(wt)))
        _set_marker(wt, main=os.path.join(os.path.dirname(main), "old-main"))
        self.assertTrue(w.is_stale(w.resolve(wt)))

    def test_build_mirror_refuses_symlinked_parent_escaping_worktree(self):
        main, wt = make_repo("bun")
        outside = tempfile.mkdtemp()
        shutil.rmtree(os.path.join(wt, "apps/web"))
        os.symlink(outside, os.path.join(wt, "apps/web"))
        before = _snapshot(wt)
        with self.assertRaises(RuntimeError) as c:
            w.build_mirror(w.resolve(wt))
        self.assertIn("refusing to write outside worktree at apps/web/node_modules", str(c.exception))
        self.assertEqual(os.listdir(outside), []); self.assertEqual(_snapshot(wt), before)
        self.assertFalse(os.path.lexists(os.path.join(wt, "node_modules")))

    def test_stale_mirror_no_install_removed_and_says_so(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        _append(os.path.join(main, "bun.lock"), "y")                    # 只有主工作区的锁文件变了
        with captured_stderr() as err:
            self.assertEqual(w.ensure(wt, install=False, run=FakeRun()),
                             (3, "wt-deps: stale mirror removed; needs real install: run wt-deps ensure"))
        self.assertEqual(err.text(), "")
        self.assertEqual(w.mode(wt), "none")
        self.assertFalse(os.path.lexists(os.path.join(wt, "apps/web/node_modules")))

    def test_stale_mirror_install_removes_runs_and_reports(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        _append(os.path.join(main, "bun.lock"), "y")
        with captured_stderr() as err:
            run = FakeRun(stderr=err)
            self.assertEqual(w.ensure(wt, run=run), (0, "wt-deps: no installed checkout with the same lockfile: real install done"))
        self.assertEqual(run.calls, [(["bun", "install", "--frozen-lockfile"], wt)])
        self.assertEqual(run.stderr_at_call, ["wt-deps: no installed checkout with the same lockfile: running bun install "
                                              "--frozen-lockfile in %s\n" % wt])
        self.assertEqual(w.mode(wt), "none")                              # FakeRun 不建 node_modules：镜像确实被拆了

    def test_layout_not_mirrorable_installs_with_reason(self):
        main, wt = make_npm_worktree()
        with captured_stderr() as err:
            run = FakeRun(stderr=err)
            self.assertEqual(w.ensure(wt, run=run), (0, "wt-deps: layout not mirrorable: real install done"))
        self.assertEqual(run.calls, [(["npm", "ci"], wt)])
        self.assertEqual(run.stderr_at_call, ["wt-deps: layout not mirrorable: running npm ci in %s\n" % wt])


class CliTests(unittest.TestCase):                           # F3 / F7 / F10
    def test_help_anywhere_prints_usage_and_does_nothing(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        before = _snapshot(wt)
        for args in (["-h"], ["--help"], ["status", "-h"], ["detach", "-h"], ["detach", "--help", wt],
                     ["ensure", "--no-install", "-h"], ["bogus", "--help"]):
            code, out, err, installs = run_cli(args, wt)
            self.assertEqual((code, out, err, installs), (0, w._USAGE + "\n", "", []), args)
        self.assertEqual(_snapshot(wt), before); self.assertEqual(w.mode(wt), "mirror")

    def test_unknown_option_is_usage_error(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        before = _snapshot(wt)
        for args in (["detach", "-x"], ["detach", "-n", wt], ["status", "--bogus"], ["ensure", "-"],
                     ["ensure", "--no-install", "--force"]):
            code, out, err, installs = run_cli(args, wt)
            self.assertEqual((code, out, err, installs), (1, "", w._USAGE + "\n", []), args)
        self.assertEqual(_snapshot(wt), before); self.assertEqual(w.mode(wt), "mirror")

    def test_missing_path_is_error(self):
        main, wt = make_repo("bun"); w.ensure(wt)
        before = _snapshot(wt)
        missing = os.path.join(wt, "no-such-dir")
        for cmd in ("status", "detach", "ensure"):
            code, out, err, installs = run_cli([cmd, missing], wt)
            self.assertEqual((code, out, installs), (1, "wt-deps: error: no such path: %s\n" % missing, []), cmd)
        self.assertEqual(_snapshot(wt), before); self.assertEqual(w.mode(wt), "mirror")

    def test_parsing_status_detach_no_install(self):
        main, wt = make_repo("bun")
        code, out, err, installs = run_cli(["status"], os.path.join(wt, "apps"))
        self.assertEqual((code, out, err), (0, "mode=none source=%s lockfile=bun.lock fresh=-\n" % main, ""))
        code, out, err, installs = run_cli(["ensure", "--no-install", wt], main)
        lines = out.splitlines()
        self.assertEqual((code, len(lines), err, installs), (0, 2, "", []), out)
        self.assertTrue(lines[0].startswith("wt-deps: mirrored "))
        self.assertEqual(lines[1], w.BUILD_HINT)                           # F3：镜像之后多一行提示
        self.assertEqual(run_cli(["status", wt], main)[1],
                         "mode=mirror source=%s lockfile=bun.lock fresh=yes\n" % main)
        self.assertEqual(run_cli(["ensure", "--no-install"], wt)[:2], (0, "wt-deps: ok: mirror present\n"))
        self.assertEqual(run_cli(["detach", "--no-install", wt], main), (0, "wt-deps: detached\n", "", []))
        self.assertEqual(w.mode(wt), "none")
        w.ensure(wt)
        self.assertEqual(run_cli(["detach", wt], main),
                         (0, "wt-deps: detached: real install done\n", "", [("bun.lock", wt)]))
        _append(os.path.join(wt, "bun.lock"), "x")
        self.assertEqual(run_cli(["ensure", "--no-install", wt], main),
                         (3, "wt-deps: needs real install: run wt-deps ensure\n", "", []))
        self.assertEqual(run_cli(["status", wt, wt], main)[:3], (1, "", w._USAGE + "\n"))


class SiblingSourceTests(unittest.TestCase):
    """镜像来源不限于主工作区：同仓库里锁文件相同、由 wt-deps 装好依赖的另一个 worktree 也可以。"""
    NEEDS = (3, "wt-deps: needs real install: run wt-deps ensure")
    INSTALLED = (0, "wt-deps: no installed checkout with the same lockfile: real install done")

    def _main_differs(self):
        """主工作区的锁文件与所有 worktree 都不同（主检出落后或停在别的分支上）。"""
        main, wt = make_repo("bun")
        _append(os.path.join(main, "bun.lock"), "x")
        return main, wt

    def test_mirrors_from_installed_sibling_when_main_lockfile_differs(self):
        main, wt = self._main_differs()
        sib = _add_wt(main, "sib"); _install_bun(sib)
        before_main, before_sib = _snapshot(main), _snapshot(sib)
        code, msg = w.ensure(wt, install=False)
        self.assertEqual((code, msg), (0, "wt-deps: mirrored 3 entries from %s" % sib))   # .bun、react、apps/web 的 react
        self.assertEqual(os.readlink(os.path.join(wt, "node_modules/.bun")), os.path.join(sib, "node_modules/.bun"))
        self.assertEqual(os.readlink(os.path.join(wt, "node_modules/react")), ".bun/react@18/node_modules/react")
        self.assertTrue(os.path.isfile(os.path.join(wt, "apps/web/node_modules/react/index.js")))
        self.assertEqual(w.read_marker(wt)["main"], sib)
        self.assertEqual(w.status(wt), "mode=mirror source=%s lockfile=bun.lock fresh=yes" % sib)
        self.assertEqual((_snapshot(main), _snapshot(sib)), (before_main, before_sib))

    def test_main_is_preferred_when_it_also_matches(self):
        main, wt = make_repo("bun")
        sib = _add_wt(main, "sib"); _install_bun(sib)
        self.assertTrue(w.ensure(wt, install=False)[1].endswith(" from %s" % main))

    def test_worktree_installed_by_ensure_becomes_a_source_right_away(self):
        main, a = self._main_differs(); b = _add_wt(main, "b")
        with captured_stderr():
            self.assertEqual(w.ensure(a, run=InstallingRun()), self.INSTALLED)
        self.assertEqual(w.ensure(b, install=False), (0, "wt-deps: mirrored 3 entries from %s" % a))

    def test_failed_install_does_not_become_a_source(self):
        main, a = self._main_differs(); b = _add_wt(main, "b")
        with captured_stderr():
            self.assertEqual(w.ensure(a, run=InstallingRun(rc=1))[0], 1)
        self.assertEqual(w.ensure(b, install=False), self.NEEDS)

    def test_detached_worktree_becomes_a_source(self):
        main, a = make_repo("bun"); w.ensure(a)                              # a 先是主工作区的镜像
        self.assertEqual(w.detach(a, run=InstallingRun()), (0, "wt-deps: detached: real install done"))
        _append(os.path.join(main, "bun.lock"), "x")                        # 之后主工作区的锁文件变了
        b = _add_wt(main, "b")
        self.assertEqual(w.ensure(b, install=False), (0, "wt-deps: mirrored 3 entries from %s" % a))

    def test_unsuitable_siblings_are_not_sources(self):
        def installed_by_something_else(sib, wt): _install_bun(sib, stamp=False)
        def lockfile_changed_after_install(sib, wt):
            _install_bun(sib)
            for root in (sib, wt): _append(os.path.join(root, "bun.lock"), "n")
        def is_a_mirror(sib, wt):
            _install_bun(sib); _write_marker(sib, {"state": "ready", "dirs": ["node_modules"]})
        def other_lockfile(sib, wt): _append(os.path.join(sib, "bun.lock"), "z"); _install_bun(sib)
        for setup in (installed_by_something_else, lockfile_changed_after_install, is_a_mirror, other_lockfile):
            main, wt = self._main_differs()
            setup(_add_wt(main, "sib"), wt)
            self.assertEqual(w.ensure(wt, install=False), self.NEEDS, setup.__name__)
            self.assertFalse(os.path.lexists(os.path.join(wt, "node_modules")), setup.__name__)

    def test_unreadable_candidate_is_skipped_not_fatal(self):
        main, wt = self._main_differs()
        bad = _add_wt(main, "bad"); _install_bun(bad)
        good = _add_wt(main, "good"); _install_bun(good)
        os.chmod(os.path.join(bad, "bun.lock"), 0)
        self.addCleanup(os.chmod, os.path.join(bad, "bun.lock"), 0o644)
        self.assertEqual(w._pick_source(wt, main, [bad, good], "bun.lock"), good)

    def test_main_without_node_modules_still_mirrors_from_sibling(self):
        main, wt = make_repo("bun"); shutil.rmtree(os.path.join(main, "node_modules"))
        sib = _add_wt(main, "sib"); _install_bun(sib)
        self.assertEqual(w.ensure(wt, install=False), (0, "wt-deps: mirrored 3 entries from %s" % sib))
        self.assertEqual(w.status(wt), "mode=mirror source=%s lockfile=bun.lock fresh=yes" % sib)

    def test_no_installed_checkout_at_all_means_real_install(self):
        main, wt = make_repo("bun"); shutil.rmtree(os.path.join(main, "node_modules"))
        self.assertEqual(w.ensure(wt, install=False), self.NEEDS)
        run = FakeRun()
        with captured_stderr():
            self.assertEqual(w.ensure(wt, run=run), self.INSTALLED)
        self.assertEqual(run.calls, [(["bun", "install", "--frozen-lockfile"], wt)])

    def test_package_manager_comes_from_the_worktrees_own_lockfile(self):
        main, wt = make_repo("bun")
        _git(main, "mv", "bun.lock", "yarn.lock")                           # 主工作区换了包管理器，wt 还是 bun
        run = FakeRun()
        with captured_stderr():
            w.ensure(wt, run=run)
        self.assertEqual(run.calls, [(["bun", "install", "--frozen-lockfile"], wt)])

    def test_existing_mirror_keeps_its_source(self):
        main, wt = self._main_differs()
        sib = _add_wt(main, "sib"); _install_bun(sib)
        w.ensure(wt, install=False)
        _touch(main, "bun.lock", "{}\n")                                    # 主工作区的锁文件后来也一样了：不换来源
        self.assertEqual(w.ensure(wt, install=False), (0, "wt-deps: ok: mirror present"))
        self.assertEqual(w.read_marker(wt)["main"], sib)

    def test_removed_source_makes_mirror_stale_then_another_sibling_takes_over(self):
        main, wt = self._main_differs()
        sib = _add_wt(main, "sib"); _install_bun(sib)
        w.ensure(wt, install=False)
        _git(main, "worktree", "remove", "--force", sib)
        self.assertEqual(w.status(wt), "mode=mirror source=- lockfile=bun.lock fresh=no")
        self.assertEqual(w.ensure(wt, install=False),
                         (3, "wt-deps: stale mirror removed; needs real install: run wt-deps ensure"))
        self.assertEqual(w.mode(wt), "none")
        sib2 = _add_wt(main, "sib2"); _install_bun(sib2)
        self.assertEqual(w.ensure(wt, install=False), (0, "wt-deps: mirrored 3 entries from %s" % sib2))

    def test_source_whose_directory_was_deleted_makes_mirror_stale(self):
        main, wt = self._main_differs()
        sib = _add_wt(main, "sib"); _install_bun(sib)
        w.ensure(wt, install=False)
        shutil.rmtree(sib)                                                  # 目录没了，git 里的记录还在（prunable）
        self.assertEqual(w.status(wt), "mode=mirror source=- lockfile=bun.lock fresh=no")
        self.assertEqual(w.ensure(wt, install=False),
                         (3, "wt-deps: stale mirror removed; needs real install: run wt-deps ensure"))

    def test_mirror_of_main_moves_to_a_sibling_when_main_no_longer_matches(self):
        main, wt = make_repo("bun"); w.ensure(wt)                           # 先是主工作区的镜像
        sib = _add_wt(main, "sib"); _install_bun(sib)
        _append(os.path.join(main, "bun.lock"), "x")                        # 主工作区的锁文件变了
        self.assertEqual(w.status(wt), "mode=mirror source=%s lockfile=bun.lock fresh=no" % sib)
        self.assertEqual(w.ensure(wt, install=False), (0, "wt-deps: mirrored 3 entries from %s" % sib))
        self.assertEqual(w.status(wt), "mode=mirror source=%s lockfile=bun.lock fresh=yes" % sib)

    def test_yarn_sibling_source(self):
        main, wt = make_repo("yarn")
        _append(os.path.join(main, "yarn.lock"), "x")
        sib = _add_wt(main, "sib")
        _touch(sib, "node_modules/lodash/index.js"); _touch(sib, "node_modules/.yarn-integrity")
        self.assertEqual(w.ensure(wt, install=False), (3, "wt-deps: needs real install: run wt-deps ensure"))   # 还没有戳
        _touch(sib, "node_modules/.wt-deps-installed",
               json.dumps({"lockfile": "yarn.lock", "sha256": _sha(os.path.join(sib, "yarn.lock"))}))
        self.assertEqual(w.ensure(wt, install=False), (0, "wt-deps: mirrored 1 entries from %s" % sib))   # 只有 lodash
        self.assertEqual(os.readlink(os.path.join(wt, "node_modules/lodash")), os.path.join(sib, "node_modules/lodash"))

    def _outside(self, main):
        """不是本仓库的 worktree，但样子像可用的来源：锁文件相同、装好了、带安装戳。"""
        outside = os.path.join(os.path.dirname(main), "outside")
        _touch(outside, "bun.lock", "{}\n"); _install_bun(outside)
        return os.path.realpath(outside)

    def test_marker_source_must_be_a_worktree_of_this_repo(self):
        main, wt = self._main_differs()
        sib = _add_wt(main, "sib"); _install_bun(sib)
        w.ensure(wt, install=False)
        _set_marker(wt, main=self._outside(main))
        self.assertEqual(w.resolve(wt).main, sib)
        self.assertTrue(w.is_stale(w.resolve(wt)))

    def test_newline_in_a_worktree_path_cannot_forge_a_source(self):
        main, wt = self._main_differs()
        _add_wt(main, "evil\n\nworktree " + self._outside(main))            # 不带 -z 解析会多出一条指向 outside 的记录
        self.assertEqual(w.ensure(wt, install=False), self.NEEDS)

    def test_real_install_is_never_its_own_source(self):
        main, wt = self._main_differs()
        _install_bun(wt)
        self.assertEqual(w.status(wt), "mode=real source=- lockfile=bun.lock fresh=-")


if __name__ == "__main__":
    unittest.main()
