"""wt-deps core: 让附属 git worktree 通过「浅镜像」共享同仓库另一个检出的 node_modules。

镜像来源：锁文件与本 worktree 相同、已真实安装的检出。先看主工作区，再看同仓库里由 wt-deps 装好依赖的
其他 worktree（见 _pick_source）。

浅镜像规则：
- 相对软链接原样照抄（保持指向 worktree 自己的 .bun / .pnpm / packages）
- @scope 真实目录下探一层，其余真实目录和文件软链到来源的绝对路径
- 点开头的项只镜像 MIRROR_DOT，其余（.cache、.tmp、.DS_Store、包管理器自己的状态文件等）留给 worktree 自己写
- 不会跟随软链接去删除或写入主工作区

bun、yarn、npm、pnpm 的锁文件都认。两种情况不搭镜像、改做真实安装（见 _blocker 和 _dangling）：
pnpm 会在跑脚本前自动安装；照抄的链接在 worktree 里会悬空。
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from typing import List, NamedTuple, Optional, Tuple

MARKER = ".wt-deps-mirror"
STAMP = ".wt-deps-installed"  # 真实安装成功后写在根 node_modules 里：这份依赖是按哪个锁文件装的
MIRROR_DOT = (".bin", ".bun", ".pnpm")  # .bun / .pnpm：bun、pnpm 放所有包实体的目录
LOCKFILES = ("bun.lock", "bun.lockb", "yarn.lock", "pnpm-lock.yaml", "package-lock.json")
PNPM_AUTO_INSTALL_MAJOR = 11  # 从这个主版本起 verifyDepsBeforeRun 默认是 install（10.34.9 实测不会，11.0.0 会）
PROBE_TIMEOUT_S = 8

EXIT_OK, EXIT_ERR, EXIT_NEEDS_INSTALL = 0, 1, 3
INSTALL_CMDS = {"bun.lock": ["bun", "install", "--frozen-lockfile"], "bun.lockb": ["bun", "install", "--frozen-lockfile"],
                "yarn.lock": ["yarn", "install", "--frozen-lockfile"],
                "pnpm-lock.yaml": ["pnpm", "install", "--frozen-lockfile"], "package-lock.json": ["npm", "ci"]}

BUILDING_GRACE_S = 60  # 比这更新的 building 标记视为别的进程正在搭，不当作中断

_NM = "node_modules"
_PREFIX = "wt-deps: "
_USAGE = "usage: wt-deps {ensure|detach|status} [--no-install] [path]"
MSG_BEING_BUILT = _PREFIX + "ok: mirror is being built by another process"
BUILD_HINT = (_PREFIX + "hint: if this repo has workspace packages that must be built first, build them before "
              "typecheck (the same is true with a real install)")
# 包管理器做本地安装时会跑的、项目自己的脚本：npm 文档 Life Cycle Operation Order 里 npm install 的清单，
# pnpm、yarn 1 文档列的都在其中。镜像不调用包管理器，这些都没跑
INSTALL_SCRIPTS = ("preinstall", "install", "postinstall", "prepublish", "preprepare", "prepare", "postprepare")
SCRIPTS_SHOWN = 8  # 提示里最多列几个目录
SCRIPTS_NOTE = (_PREFIX + "note: the repo's own install scripts were not run in this mirror: %s. If you need what "
                "they set up (git hooks, generated files), run them here yourself with the package manager's "
                "\"run <script>\"; do not run one that writes into node_modules")


class Skip(Exception):
    """不是错误：str(e) 是跳过原因，调用方应退出 0。"""


class _Partial(RuntimeError):
    """要建的 node_modules 已经存在（预检发现或占位失败）。"""

    def __init__(self, rel: str):
        super().__init__("partial node_modules at %s: remove that directory (in a former mirror it holds only "
                         "symlinks), then rerun wt-deps ensure" % rel)


class _Unmirrorable(RuntimeError):
    """来源的布局不能镜像；str(e) 是原因。调用方应改做真实安装。"""


class Repo(NamedTuple):
    worktree: str          # 附属 worktree 根（realpath）
    main: Optional[str]    # 镜像来源的根（realpath）：通常是主工作区，见 _pick_source；没有可用来源时是 None
    lockfile: str          # LOCKFILES 中在 worktree 根下第一个存在的


def _git(root: str, *args: str) -> bytes:
    p = subprocess.run(["git", "-C", root] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), p.stderr.decode("utf-8", "replace").strip()))
    return p.stdout


def find_worktree_root(path: str) -> Optional[str]:
    cur = os.path.realpath(path)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while True:
        if os.path.lexists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def is_linked_worktree(root: str) -> bool:
    git = os.path.join(root, ".git")
    if not os.path.isfile(git) or os.path.islink(git):
        return False
    try:
        with open(git, "r", encoding="utf-8", errors="replace") as f:
            first = f.readline().strip()
    except OSError:
        return False
    return first.startswith("gitdir:") and "/worktrees/" in first[len("gitdir:"):]


def _is_real_dir(path: str) -> bool:
    return os.path.isdir(path) and not os.path.islink(path)


def resolve(path: str) -> Repo:
    root = find_worktree_root(path)
    if root is None:
        raise Skip("not inside a git worktree")
    if not is_linked_worktree(root):
        raise Skip("this is the main worktree")
    # -z：路径里有换行也不会被拆成多条记录。每条记录以空行（连续两个 NUL）结束，第一条是主工作区
    blocks = _git(root, "worktree", "list", "--porcelain", "-z").decode("utf-8", "surrogateescape").split("\0\0")
    records = [b.split("\0") for b in blocks if b.startswith("worktree ")]
    if not records:
        raise RuntimeError("cannot determine main worktree")
    if "bare" in records[0]:
        raise Skip("main worktree is bare")
    paths = [os.path.realpath(r[0][len("worktree "):]) for r in records]
    worktree = os.path.realpath(root)
    lockfile = next((n for n in LOCKFILES if os.path.isfile(os.path.join(worktree, n))), None)
    if lockfile is None:
        raise Skip("no lockfile in this worktree")
    return Repo(worktree=worktree, main=_pick_source(worktree, paths[0], paths[1:], lockfile), lockfile=lockfile)


def _read_stamp(root: str) -> dict:
    try:
        with open(os.path.join(root, _NM, STAMP), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _pick_source(worktree: str, main: str, others: List[str], lockfile: str) -> Optional[str]:
    """镜像来源：锁文件与 worktree 相同、根 node_modules 是真实安装（不是镜像）的检出；没有就返回 None。
    主工作区沿用原有规则；其他 worktree 还必须带安装戳，且戳里的锁文件哈希相同——装到一半的、
    锁文件更新后没重装的、只有缓存目录或拆到一半的镜像，都没有相符的戳，不会被当成来源。
    顺序：已有镜像记下的来源（必须仍在 others 里）、主工作区、others。某个候选读不了就跳过它。"""
    sha = file_sha256(os.path.join(worktree, lockfile))
    if sha is None:
        return None

    def usable(cand: str) -> bool:
        try:
            return (cand != worktree and _is_real_dir(os.path.join(cand, _NM)) and mode(cand) == "real"
                    and file_sha256(os.path.join(cand, lockfile)) == sha
                    and (cand == main or _read_stamp(cand).get("sha256") == sha))
        except OSError:
            return False

    recorded = (read_marker(worktree) or {}).get("main")
    cands = ([recorded] if recorded in others else []) + [main] + others
    return next((c for c in cands if usable(c)), None)


def file_sha256(path: str) -> Optional[str]:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return h.hexdigest()


def _pkg_dirs(root: str) -> List[str]:
    """root 里被跟踪的 package.json 所在的目录（相对路径）；根目录 "" 总在，排在最前。"""
    out = _git(root, "ls-files", "-z", "--", "package.json", "*/package.json")
    pkg_dirs = {""}
    for rel in out.decode("utf-8", "surrogateescape").split("\0"):
        if rel:
            pkg_dirs.add(os.path.dirname(rel))
    return sorted(pkg_dirs)


def skipped_scripts(path: str) -> List[str]:
    """path 所在 worktree 里，安装时本来会跑、镜像没跑的脚本，每个目录一项，如 ". (prepare)"。读不了的一律跳过，不报错。"""
    try:
        root = find_worktree_root(path)
        dirs = _pkg_dirs(root) if root else []
    except (RuntimeError, OSError):
        return []
    result = []
    for d in dirs:
        try:
            with open(os.path.join(root, d, "package.json"), encoding="utf-8") as f:
                scripts = json.load(f)["scripts"]
        except (OSError, ValueError, LookupError, TypeError):
            continue
        names = [n for n in INSTALL_SCRIPTS if isinstance(scripts, dict) and isinstance(scripts.get(n), str) and scripts[n]]
        if names:
            result.append("%s (%s)" % (d or ".", ", ".join(names)))
    return result


def skipped_scripts_text(path: str) -> str:
    """skipped_scripts 拼成一句，最多列 SCRIPTS_SHOWN 个目录；没有就是空串。"""
    items = skipped_scripts(path)
    more = len(items) - SCRIPTS_SHOWN
    return ", ".join(items[:SCRIPTS_SHOWN] + (["+%d more" % more] if more > 0 else []))


def mirror_dirs(repo: Repo) -> List[str]:
    result = []
    for d in _pkg_dirs(repo.worktree):
        rel = os.path.join(d, _NM) if d else _NM
        if _is_real_dir(os.path.join(repo.main, rel)):
            result.append(rel)
    return result


def _marker_path(root: str) -> str:
    return os.path.join(root, _NM, MARKER)


def read_marker(root: str) -> Optional[dict]:
    """没有标记返回 None；标记存在但读不出来返回 {}（mode 会视为 building）。"""
    try:
        with open(_marker_path(root), "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def mode(root: str) -> str:
    if not os.path.lexists(os.path.join(root, _NM)):
        return "none"
    m = read_marker(root)
    if m is None:
        return "real"
    return "mirror" if m.get("state") == "ready" else "building"


def _write_marker(root: str, data: dict) -> None:
    path = _marker_path(root)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _link(src_entry_path: str, dst: str, main_abs: str) -> None:
    """软链接原样照抄；其余指向主工作区绝对路径。"""
    if os.path.islink(src_entry_path):
        os.symlink(os.readlink(src_entry_path), dst)
    else:
        os.symlink(main_abs, dst)


def _mirror_one(repo: Repo, rel: str) -> int:
    src = os.path.join(repo.main, rel)
    dst = os.path.join(repo.worktree, rel)
    os.makedirs(dst, exist_ok=True)
    n = 0
    for entry in sorted(os.scandir(src), key=lambda e: e.name):
        name = entry.name
        if name.startswith("."):
            if name not in MIRROR_DOT:
                continue
            _link(entry.path, os.path.join(dst, name), os.path.join(repo.main, rel, name))
            n += 1
        elif entry.is_symlink():
            os.symlink(os.readlink(entry.path), os.path.join(dst, name))
            n += 1
        elif name.startswith("@") and entry.is_dir(follow_symlinks=False):
            scope_dst = os.path.join(dst, name)
            os.makedirs(scope_dst)
            n += 1
            for sub in sorted(os.scandir(entry.path), key=lambda e: e.name):
                if sub.name.startswith("."):
                    continue
                _link(sub.path, os.path.join(scope_dst, sub.name), os.path.join(repo.main, rel, name, sub.name))
                n += 1
        else:
            os.symlink(os.path.join(repo.main, rel, name), os.path.join(dst, name))
            n += 1
    return n


def _dangling(repo: Repo, dirs: List[str]) -> Optional[str]:
    """镜像里第一条「在来源里能解析、在这里却悬空」的链接（相对 worktree 的路径）；没有返回 None。
    照抄的相对链接指向 worktree 里没有的东西时会这样：pnpm 的全局或自定义位置的虚拟仓库、npm 的 linked 布局。"""
    for rel in dirs:
        for d, subdirs, files in os.walk(os.path.join(repo.worktree, rel)):  # os.walk 不跟随软链接
            for name in sorted(subdirs + files):
                path = os.path.join(d, name)
                inner = os.path.relpath(path, repo.worktree)
                if os.path.islink(path) and not os.path.exists(path) and os.path.exists(os.path.join(repo.main, inner)):
                    return inner
    return None


def build_mirror(repo: Repo) -> int:
    dirs = mirror_dirs(repo)
    real_wt = os.path.realpath(repo.worktree)
    for rel in dirs:
        target = os.path.join(repo.worktree, rel)
        if os.path.lexists(target):
            raise _Partial(rel)
        # 目标的父目录若经软链接逃出 worktree，拒绝在里面写
        parent = os.path.realpath(os.path.dirname(target))
        if parent != real_wt and not parent.startswith(real_wt + os.sep):
            raise RuntimeError("refusing to write outside worktree at %s" % rel)
    marker = {
        "state": "building",
        "main": repo.main,
        "lockfile": repo.lockfile,
        "sha256": file_sha256(os.path.join(repo.main, repo.lockfile)),
        "dirs": dirs,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    try:  # 原子占位：预检之后若别的进程（如并行的安装器）先建了根 node_modules，什么都不建
        os.mkdir(os.path.join(repo.worktree, _NM))
    except FileExistsError:
        raise _Partial(_NM) from None
    _write_marker(repo.worktree, marker)
    n = 0
    for rel in dirs:
        n += _mirror_one(repo, rel)
    bad = _dangling(repo, dirs)
    if bad is not None:
        remove_mirror(repo.worktree)
        raise _Unmirrorable("layout not mirrorable (%s would dangle)" % bad)
    marker["state"] = "ready"
    _write_marker(repo.worktree, marker)
    return n


def remove_mirror(root: str) -> None:
    """删除 worktree 里的镜像。本工具唯一的删除入口：只删标记 dirs 里的目录，
    每个目录的父目录必须仍在 worktree 内、自身不能是软链接；shutil.rmtree 遇到软链接只摘链接、不跟随。"""
    marker = read_marker(root)
    if marker is None:
        raise RuntimeError("not a mirror")
    real_root = os.path.realpath(root)
    dirs = marker.get("dirs")
    dirs = list(dirs) if isinstance(dirs, list) else []
    if _NM not in dirs:  # 标记就放在根 node_modules 里；标记损坏读不出 dirs 时至少清理它
        dirs.append(_NM)
    targets = []
    for rel in dirs:
        if not isinstance(rel, str) or os.path.isabs(rel) or os.path.normpath(rel) != rel or os.path.basename(rel) != _NM:
            raise RuntimeError("unsafe mirror dir in marker: %r" % (rel,))
        target = os.path.join(real_root, rel)
        parent = os.path.realpath(os.path.dirname(target))
        if parent != real_root and not parent.startswith(real_root + os.sep):
            raise RuntimeError("refusing to remove outside worktree: %s" % rel)
        if os.path.islink(target):
            raise RuntimeError("refusing to remove symlink: %s" % rel)
        targets.append(target)
    # 放标记的根 node_modules 最后删：中途失败时标记还在，下次仍被识别为镜像
    for target in sorted(targets, key=lambda t: t == os.path.join(real_root, _NM)):
        if os.path.lexists(target):
            shutil.rmtree(target)


def is_stale(repo: Repo) -> bool:
    marker = read_marker(repo.worktree) or {}
    sha = marker.get("sha256")
    return repo.main is None or marker.get("main") != repo.main or \
        sha != file_sha256(os.path.join(repo.main, repo.lockfile)) or \
        sha != file_sha256(os.path.join(repo.worktree, repo.lockfile))


def _building_is_young(root: str) -> bool:
    """building 标记的 created 不到 BUILDING_GRACE_S 秒：别的进程多半还在搭。读不出时间的按中断处理。"""
    try:
        created = datetime.fromisoformat((read_marker(root) or {}).get("created"))
        age = (datetime.now(timezone.utc) - created).total_seconds()
    except (TypeError, ValueError):
        return False
    return 0 <= age < BUILDING_GRACE_S


def _install(worktree: str, lockfile: str, run) -> Optional[str]:
    """跑真实安装；失败返回错误文本，成功返回 None 并写下安装戳（之后别的 worktree 可以拿它当镜像来源）。"""
    cmd = INSTALL_CMDS[lockfile]
    rc = run(cmd, cwd=worktree)
    if rc != 0:
        return "install failed (exit %s): %s" % (rc, " ".join(cmd))
    path = os.path.join(worktree, _NM, STAMP)
    try:  # 没装出 node_modules（没有依赖的项目）就没有戳可写
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"lockfile": lockfile, "sha256": file_sha256(os.path.join(worktree, lockfile))}, f)
        os.replace(path + ".tmp", path)
    except OSError:
        pass
    return None


def _probe(cmd: List[str], cwd: str) -> Optional[str]:
    """跑一条只读的查询命令，返回去掉首尾空白的输出；跑不起来、超时或退出码非零返回 None。"""
    try:
        p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=PROBE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.decode("utf-8", "replace").strip() if p.returncode == 0 else None


def _blocker(repo: Repo, probe) -> Optional[str]:
    """不该给这个 worktree 搭镜像的原因；可以搭返回 None。
    pnpm：verifyDepsBeforeRun 不是 false 时，pnpm run / pnpm exec 会先跑一次 install，在镜像里它穿过 .pnpm
    软链接写进来源（实测 11.0.0、11.29.0）。只有确认不会才搭：设置明确为 false，或没设置（pnpm 输出 undefined）
    且主版本小于 PNPM_AUTO_INSTALL_MAJOR；pnpm 跑不起来就问不到，按会处理。"""
    if repo.lockfile != "pnpm-lock.yaml":
        return None
    val = probe(["pnpm", "config", "get", "verify-deps-before-run"], repo.worktree)
    if val in ("undefined", ""):
        major = (probe(["pnpm", "--version"], repo.worktree) or "").split(".")[0]
        if major.isdigit() and int(major) < PNPM_AUTO_INSTALL_MAJOR:
            val = "false"
    if val == "false":
        return None
    return "pnpm would run install before scripts (verifyDepsBeforeRun is not false)"


def ensure(path: str, install: bool = True, run=subprocess.call, probe=None) -> Tuple[int, str]:
    probe = probe or _probe
    try:
        repo = resolve(path)
        cur = mode(repo.worktree)
        if cur == "real":
            return EXIT_OK, _PREFIX + "ok: real install present"
        if cur == "mirror" and not is_stale(repo):
            return EXIT_OK, _PREFIX + "ok: mirror present"
        if cur == "building" and _building_is_young(repo.worktree):
            return EXIT_OK, MSG_BEING_BUILT
        removed = cur in ("mirror", "building")
        if removed:
            remove_mirror(repo.worktree)
        match = repo.main is not None
        blocker = _blocker(repo, probe) if match else None
        if match and blocker is None:
            try:
                n = build_mirror(repo)
            except _Partial:
                now = mode(repo.worktree)  # 根 node_modules 被别人占了：那就不是我们的事
                if now == "real":
                    return EXIT_OK, _PREFIX + "ok: real install present"
                if now in ("mirror", "building"):
                    return EXIT_OK, MSG_BEING_BUILT
                raise
            except _Unmirrorable as e:  # build_mirror 已经把试搭的镜像拆掉了
                blocker = str(e)
            else:
                return EXIT_OK, _PREFIX + "mirrored %d entries from %s" % (n, repo.main)
        if not install:
            return EXIT_NEEDS_INSTALL, _PREFIX + ("stale mirror removed; " if removed else "") + \
                "needs real install%s: run wt-deps ensure" % (" (%s)" % blocker if blocker else "")
        reason = blocker or "no installed checkout with the same lockfile"
        _out(sys.stderr, _PREFIX + "%s: running %s in %s" % (reason, " ".join(INSTALL_CMDS[repo.lockfile]),
                                                              repo.worktree))
        err = _install(repo.worktree, repo.lockfile, run)
        if err:
            return EXIT_ERR, _PREFIX + "error: " + err
        return EXIT_OK, _PREFIX + reason + ": real install done"
    except Skip as e:
        return EXIT_OK, _PREFIX + "skip: %s" % e
    except (RuntimeError, OSError) as e:
        return EXIT_ERR, _PREFIX + "error: %s" % e


def detach(path: str, install: bool = True, run=subprocess.call) -> Tuple[int, str]:
    """不依赖主工作区的状态：只看本 worktree 的 mode 和标记（主 node_modules 没了也要能摘掉镜像）。"""
    try:
        found = find_worktree_root(path)
        if found is None:
            return EXIT_OK, _PREFIX + "skip: not inside a git worktree"
        root = os.path.realpath(found)
        if mode(root) not in ("mirror", "building"):
            return EXIT_ERR, _PREFIX + "not a mirror: nothing to detach"
        lockfile = (read_marker(root) or {}).get("lockfile")  # remove_mirror 之后标记就没了，先取
        remove_mirror(root)
        if not install:
            return EXIT_OK, _PREFIX + "detached"
        if lockfile not in INSTALL_CMDS:
            lockfile = next((n for n in LOCKFILES if os.path.isfile(os.path.join(root, n))), None)
        if lockfile is None:
            return EXIT_OK, _PREFIX + "detached"
        err = _install(root, lockfile, run)
        if err:
            return EXIT_ERR, _PREFIX + "error: " + err
        return EXIT_OK, _PREFIX + "detached: real install done"
    except (RuntimeError, OSError) as e:
        return EXIT_ERR, _PREFIX + "error: %s" % e


def status(path: str) -> str:
    try:
        repo = resolve(path)
    except Skip:
        root = find_worktree_root(path)
        return "mode=%s source=- lockfile=- fresh=-" % (mode(root) if root else "none")
    cur = mode(repo.worktree)
    fresh = ("no" if is_stale(repo) else "yes") if cur == "mirror" else "-"
    return "mode=%s source=%s lockfile=%s fresh=%s" % (cur, repo.main or "-", repo.lockfile, fresh)


def _out(stream, text: str) -> None:
    stream.buffer.write((text + "\n").encode("utf-8", "replace"))
    stream.flush()


def main(argv: List[str]) -> int:
    """argv 是完整的 sys.argv：argv[0] 程序名，argv[1] 子命令。"""
    if any(a in ("-h", "--help") for a in argv[1:]):
        _out(sys.stdout, _USAGE)
        return EXIT_OK
    if len(argv) < 2 or argv[1] not in ("ensure", "detach", "status"):
        _out(sys.stderr, _USAGE)
        return EXIT_ERR
    cmd, rest = argv[1], argv[2:]
    install = "--no-install" not in rest
    paths = [a for a in rest if a != "--no-install"]
    if len(paths) > 1 or any(a.startswith("-") for a in paths):
        _out(sys.stderr, _USAGE)
        return EXIT_ERR
    if paths and not os.path.exists(paths[0]):
        _out(sys.stdout, _PREFIX + "error: no such path: %s" % paths[0])
        return EXIT_ERR
    path = paths[0] if paths else os.getcwd()
    if cmd == "status":
        try:
            _out(sys.stdout, status(path))
        except (RuntimeError, OSError) as e:
            _out(sys.stdout, _PREFIX + "error: %s" % e)
            return EXIT_ERR
        return EXIT_OK
    code, msg = (ensure if cmd == "ensure" else detach)(path, install=install)
    _out(sys.stdout, msg)
    if cmd == "ensure" and msg.startswith(_PREFIX + "mirrored "):
        _out(sys.stdout, BUILD_HINT)
        skipped = skipped_scripts_text(path)
        if skipped:
            _out(sys.stdout, SCRIPTS_NOTE % skipped)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
