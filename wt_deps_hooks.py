"""wt-deps 的两个 Claude Code 钩子适配层。

- pretooluse：镜像 worktree 里拦截包管理器的安装类命令（会穿过软链接写进镜像来源，通常是主工作区）。
- session-start：附属 worktree 里启动会话时说明依赖的现状（镜像 / 过期 / 悬空）；带 --auto-mirror 时
  才会在没有 node_modules 的 worktree 里自动搭浅镜像（默认关：会与 worktree 工具并行跑的安装抢目录）。

失败策略（与 tool_guards.py 相反）：stdin 无法解析或任何异常都只向 stderr 写一行、stdout 留空、退出 0，
钩子自己的 bug 绝不能拦住工具调用或会话启动。
"""
import json
import os
import re
import shlex
import sys
from typing import List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
w = None  # wt_deps 模块，由 _wt() 按需导入：绝大多数 Bash 命令用不到它


class _ImportFailed(Exception):
    pass


def _wt():
    """导入 wt_deps。wt_deps.py 被改坏时钩子也要放行：失败交给 main 警告一行并退出 0。"""
    global w
    if w is None:
        try:
            if HERE not in sys.path:
                sys.path.insert(0, HERE)
            import wt_deps
        except Exception as e:
            raise _ImportFailed("cannot import wt_deps: %s: %s" % (type(e).__name__, e))
        w = wt_deps
    return w


MANAGERS = ("bun", "yarn", "npm", "pnpm")
INSTALL_SUBS = frozenset(("install", "i", "add", "remove", "rm", "uninstall", "un", "upgrade", "up", "update",
                          "ci", "link", "dedupe"))
# 各包管理器自己的安装类子命令和别名（依据 npm、pnpm 的官方命令文档）。分开列：同一个词在别的包管理器里只是脚本名
EXTRA_SUBS = {
    "npm": frozenset(("prune", "rebuild", "rb", "ln", "unlink", "r", "u", "ddp", "install-test", "it",
                      "install-ci-test", "cit", "clean-install", "ic", "install-clean")),
    "pnpm": frozenset(("prune", "rebuild", "rb", "ln", "unlink", "dislink", "install-test", "it", "fetch",
                       "patch-commit", "clean-install", "ic", "install-clean")),
}
VALUE_OPTS = frozenset(("--cwd", "-C", "--prefix", "--filter", "-F", "--dir"))
MGR_VALUE_OPTS = {"npm": frozenset(("-w", "--workspace"))}  # npm 的 -w 带值（工作区名）；pnpm 的 -w 是开关
DIR_OPTS = ("--cwd", "-C", "--prefix", "--dir")
GLOBAL_OPTS = frozenset(("-g", "--global"))
INFO_OPTS = frozenset(("--version", "-v", "--help", "-h"))
WRAPPERS = frozenset(("env", "command", "sudo", "time", "nohup", "exec"))
KEYWORDS = frozenset(("if", "then", "else", "elif", "do", "while", "until", "!", "{"))  # 段首的 shell 关键字
_VAR = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SEPARATORS = "&|;\n"

_PREFIX = "wt-deps: "
OPT_OUT = "WT_DEPS_OK=1"
AUTO_MIRROR = "--auto-mirror"
DENY_TEMPLATE = ("wt-deps: node_modules in %(root)s is a shallow mirror of %(main)s; installing there would write "
                 "into that checkout. Run ~/.claude/orca-workflow/wt-deps detach %(root)s first (removes the "
                 "mirror, then does a real install), then retry. To run this command anyway, prefix it with "
                 "WT_DEPS_OK=1.")
MSG_MIRROR_NOTICE = ("本 worktree 的依赖（node_modules）是同仓库另一个检出（通常是主工作区）的浅镜像："
                     "不要在这里运行 bun/yarn/npm/pnpm 的 "
                     "install、add、remove；也不要在这里运行 dev server 或任何会往 node_modules 里写东西的构建。"
                     "要改依赖或运行 dev server，先运行 ~/.claude/orca-workflow/wt-deps detach。"
                     "如果仓库里有需要先构建的工作区包，先构建它们再 typecheck——真实安装时也一样。"
                     "如果突然有大量模块找不到，多半是镜像来源被删了：运行 ~/.claude/orca-workflow/wt-deps ensure。")
MSG_SCRIPTS = ("镜像没有运行仓库自己的安装脚本：%s。需要它们的效果时（比如 husky 的提交钩子、生成的文件），"
               "在对应目录用包管理器的 run 手动运行（如 pnpm run prepare）；会往 node_modules 里写东西的不要在镜像里跑。")
MSG_STALE = ("镜像已过期（锁文件变了，或镜像来源已不可用），typecheck 结果可能与真实依赖不一致；运行 "
             "~/.claude/orca-workflow/wt-deps ensure 重新对齐（能镜像就重建镜像，否则做真实安装）。")
MSG_DANGLING = ("wt-deps: 本 worktree 的 node_modules 是浅镜像，但现在核对不了它（%s），镜像里的链接可能已悬空；"
                "运行 ~/.claude/orca-workflow/wt-deps detach 拆掉镜像（之后会做真实安装）。")
MSG_NEEDS_INSTALL = ("wt-deps: 本 worktree 不能使用依赖浅镜像（同仓库里没有锁文件相同、已装好依赖的检出，"
                     "或包管理器布局不支持）。用下面的命令装，不要直接运行包管理器："
                     "这样装好的 worktree 之后能给其他 worktree 当镜像来源。"
                     "需要依赖时运行 ~/.claude/orca-workflow/wt-deps ensure（会做真实安装）。")


def _split_segments(command: str) -> List[str]:
    """按 && || ; | & 换行切段；引号内的分隔符不切。"""
    command = command.replace("\\\n", " ")  # 行尾续行
    segs, buf, quote, i = [], [], None, 0
    while i < len(command):
        c = command[i]
        if quote:
            buf.append(c)
            if c == "\\" and quote == '"' and i + 1 < len(command):
                i += 1
                buf.append(command[i])
            elif c == quote:
                quote = None
        elif c == "\\" and i + 1 < len(command):
            buf.append(c)
            i += 1
            buf.append(command[i])
        elif c in ("'", '"'):
            quote = c
            buf.append(c)
        elif c in _SEPARATORS:
            segs.append("".join(buf))
            buf = []
        else:
            buf.append(c)
        i += 1
    segs.append("".join(buf))
    return segs


def _tokens(segment: str) -> List[str]:
    segment = segment.strip().lstrip("({ \t")  # 子 shell / 分组的开头
    try:
        toks = shlex.split(segment)
    except ValueError:
        toks = segment.split()
    i = 0
    while i < len(toks):
        t = toks[i]
        if _VAR.match(t) or t in KEYWORDS:
            i += 1
        elif os.path.basename(t) in WRAPPERS:
            i += 1
            opts = []
            while i < len(toks) and toks[i].startswith("-"):  # 包装词自己的开关，如 sudo -E
                opts.append(toks[i])
                i += 1
            if os.path.basename(t) == "command" and ("-v" in opts or "-V" in opts):
                return []  # command -v / -V 只是查找命令，不执行
        else:
            break
    return toks[i:]


def _words(rest: List[str], value_opts=VALUE_OPTS):
    """rest 里的非选项词，跳过带值选项的值。"""
    i = 0
    while i < len(rest):
        t = rest[i]
        if t.startswith("-"):
            i += 1 if ("=" in t or t not in value_opts) else 2
            continue
        yield t
        i += 1


def _is_install(toks: List[str]) -> bool:
    if not toks or os.path.basename(toks[0]) not in MANAGERS:
        return False
    mgr = os.path.basename(toks[0])
    if any(t in GLOBAL_OPTS for t in toks[1:]):  # 全局安装不写 worktree 的 node_modules
        return False
    words = list(_words(toks[1:], VALUE_OPTS | MGR_VALUE_OPTS.get(mgr, frozenset())))
    if mgr == "yarn" and words and words[0] == "workspace":
        words = words[2:]  # 跳过 "workspace <名字>"
    if not words:
        # 裸 yarn 等于 yarn install；yarn --version / -v / --help / -h 不是
        return mgr == "yarn" and not any(t in INFO_OPTS for t in toks[1:])
    if mgr == "npm" and words[:2] == ["audit", "fix"]:  # npm audit fix 底下跑的是一次完整的 npm install
        return True
    return words[0] in INSTALL_SUBS or words[0] in EXTRA_SUBS.get(mgr, ())


def _has_install(segments_tokens: List[List[str]]) -> bool:
    return any(_is_install(t) for t in segments_tokens)


def _resolve(base: str, p: str) -> str:
    p = os.path.expanduser(p)
    return p if os.path.isabs(p) else os.path.join(base, p)


def _cd_target(toks: List[str], effective: str) -> str:
    """cd 段之后的当前目录：cd → HOME；cd - → 不变；其余相对当前目录解析。"""
    args = toks[1:]
    while args and args[0].startswith("-") and args[0] != "-":  # cd -P / -L 之类的开关
        opt = args.pop(0)
        if opt == "--":
            break
    if not args:
        return os.path.expanduser("~")
    if args[0] == "-":
        return effective
    return _resolve(effective, args[0])


def _install_dirs(segments_tokens: List[List[str]], cwd: str) -> List[str]:
    """按顺序走各段：cd 改变当前目录；每个安装段的候选是当时的当前目录和本段的目录选项。"""
    effective, out = cwd, []
    for toks in segments_tokens:
        if toks and toks[0] == "cd":
            effective = _cd_target(toks, effective)
            continue
        if not _is_install(toks):
            continue
        out.append(effective)
        for i, t in enumerate(toks):
            if t in DIR_OPTS and i + 1 < len(toks):
                out.append(_resolve(effective, toks[i + 1]))
            else:
                for opt in DIR_OPTS:
                    if t.startswith(opt + "="):
                        out.append(_resolve(effective, t[len(opt) + 1:]))
    return out


def guard_reason(data: dict) -> Optional[str]:
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or OPT_OUT in command:
        return None
    if not any(m in command for m in MANAGERS):  # 绝大多数命令在这里返回，不碰文件系统
        return None
    segs = [_tokens(s) for s in _split_segments(command)]
    if not _has_install(segs):
        return None
    wt = _wt()
    cwd = data.get("cwd")
    cwd = cwd if isinstance(cwd, str) and cwd else os.getcwd()
    seen = set()
    for cand in _install_dirs(segs, cwd):
        root = wt.find_worktree_root(cand)
        if root is None or root in seen:
            continue
        seen.add(root)
        if wt.mode(root) in ("mirror", "building"):
            main = (wt.read_marker(root) or {}).get("main")
            return DENY_TEMPLATE % {"root": root, "main": main if isinstance(main, str) and main else "the main worktree"}
    return None


def _notice(root: str) -> str:
    """镜像说明；仓库有安装时才会跑的脚本时，补一句它们没跑。"""
    skipped = _wt().skipped_scripts_text(root)
    return MSG_MIRROR_NOTICE + (MSG_SCRIPTS % skipped if skipped else "")


def _mirrored_or_needs_install(root: str, code: int, msg: str) -> Optional[str]:
    """ensure(install=False) 的结果翻成给模型看的话。"""
    wt = _wt()
    if msg.startswith(_PREFIX + "mirrored "):
        return "%s。%s" % (msg, _notice(root))
    if msg == wt.MSG_BEING_BUILT:
        return _PREFIX + _notice(root)
    if code == wt.EXIT_NEEDS_INSTALL:
        return MSG_NEEDS_INSTALL
    if code == wt.EXIT_ERR:
        return msg
    return None  # skip、已有真实安装


def session_start_message(data: dict, auto_mirror: bool = False) -> Optional[str]:
    wt = _wt()
    if data.get("source") not in ("startup", "resume"):
        return None
    cwd = data.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return None
    root = wt.find_worktree_root(cwd)
    if root is None or not wt.is_linked_worktree(root):
        return None
    cur = wt.mode(root)
    if cur == "real" or (cur == "none" and not auto_mirror):
        return None
    if cur in ("none", "building"):  # building：旧的中断标记会被修好，年轻的（别人在搭）不动
        return _mirrored_or_needs_install(root, *wt.ensure(root, install=False))
    try:  # mirror：只说明现状，不改动
        repo = wt.resolve(root)
    except wt.Skip as e:
        return MSG_DANGLING % e
    return _PREFIX + (MSG_STALE if wt.is_stale(repo) else "") + _notice(root)


def _warn(text: str) -> None:
    try:
        text = " ".join(text.split())
        sys.stderr.buffer.write(("wt-deps-hook: %s\n" % text).encode("utf-8", "replace"))
        sys.stderr.flush()
    except Exception:
        pass


def main(argv: List[str]) -> int:
    """argv 是完整的 sys.argv。永远返回 0；出错时 stdout 留空。"""
    try:
        kind = argv[1] if len(argv) > 1 else ""
        if kind not in ("pretooluse", "session-start"):
            _warn("usage: wt_deps_hooks.py {pretooluse|session-start [%s]}" % AUTO_MIRROR)
            return 0
        known = (AUTO_MIRROR,) if kind == "session-start" else ()
        unknown = [a for a in argv[2:] if a not in known]
        if unknown:  # 未知参数：警告一行，当作没有，照常处理
            _warn("ignoring unknown arguments: %s" % " ".join(unknown))
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
        if not isinstance(data, dict):
            _warn("stdin is not a JSON object")
            return 0
        if kind == "pretooluse":
            reason = guard_reason(data)
            out = None if reason is None else json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}})
        else:
            out = session_start_message(data, auto_mirror=AUTO_MIRROR in argv[2:])
        if out:
            sys.stdout.buffer.write((out + "\n").encode("utf-8"))
            sys.stdout.flush()
    except _ImportFailed as e:
        _warn(str(e))
    except Exception as e:  # 钩子自己的 bug 一律放行
        _warn("%s: %s" % (type(e).__name__, e))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
