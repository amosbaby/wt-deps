# wt-deps

让同一仓库的多个 git worktree 用软链接共用一份已装好的 `node_modules`：新 worktree 约一秒就有依赖，几乎不占盘，也不产生大量小文件。

![左：三个 worktree 各装一份约 8.2 万个条目的 node_modules。右：worktree A 真实安装，B 和 C 的 node_modules 各只有 128 个条目，用软链接指向 A](docs/overview.svg)

图文版在 [docs/index.html](docs/index.html)，克隆后用浏览器打开。

## 解决什么问题

用 AI 编码工具并行开发时，通常每条线一个 git worktree，每个 worktree 各装一份 `node_modules`：

- 占盘：每份几百 MB 到几个 GB。
- 慢：每次安装写入几万个小文件，装了安全软件的电脑会被实时扫描拖慢。

多数 worktree 只是改代码、跑类型检查，用不着自己的一份依赖。

## 做法：浅镜像

worktree 的 `node_modules` 是一个真实目录，里面的每一项是指向「来源」对应项的软链接。来源是同一仓库里锁文件相同、已真实安装的另一个检出。

- 来源里每个 `node_modules` 目录（根目录和各工作区包下的），在 worktree 的相同位置建一个真实目录。
- 相对软链接原样照抄，工作区包的链接因此仍指向 worktree 自己的源码。
- `@scope` 目录建成真实目录，再下探一层。
- 其余目录和文件软链到来源的绝对路径。
- 点开头的项只镜像 `.bin`、`.bun`、`.pnpm`；`.cache`、`.vite` 这类缓存留给各 worktree 自己生成，包管理器自己的状态文件（`.modules.yaml`、`.package-lock.json` 等）也不进镜像。
- 根 `node_modules` 里写一个标记 `.wt-deps-mirror`，记下来源和锁文件哈希。

![worktree B 的 node_modules：.bun 软链到来源 A 的 .bun；相对软链接原样照抄；@scope 目录下探一层；工作区包的链接指向 worktree B 自己的源码；缓存不镜像；另有一个标记文件](docs/mirror.svg)

图里是 bun 的 isolated 布局；pnpm 的默认布局相同，只是放包实体的目录叫 `.pnpm`。yarn 1 和 npm 的 hoisted 布局里，顶层的每个包是真实目录，各自软链到来源的绝对路径。

实测（macOS，一个约 1,100 个包的 bun monorepo）：真实安装约 8.2 万个文件条目，镜像只有 128 个条目；搭一个镜像约 1 秒（三次实测 0.7、0.8、1.6 秒）；镜像与真实安装的类型检查输出逐行相同。

npm 和 pnpm 是在一个带两个工作区包的小仓库上实测的（npm 11.19.1、pnpm 10.34.7、pnpm 11.29.0）：镜像与真实安装的类型检查输出相同，工作区包解析到 worktree 自己的源码，搭镜像、拆镜像前后来源没有任何变化。pnpm 另在一个真实的单包仓库上测过（pnpm 9.12.2，约 1600 个顶层依赖，`node_modules` 3.0 GB）：镜像 2139 个条目，3.2 秒搭完，类型检查输出与来源逐行相同，来源没有任何变化。还在一个真实的工作区仓库上测过（pnpm 10.33.0，12 个工作区包）：镜像 89 个条目，0.7 秒搭完，12 个包的类型检查全部通过，逐包解析到的文件清单（共 4029 个）与来源相同，工作区包都解析到 worktree 自己的源码。没测过的：大型的 npm 仓库；在另一个真实的 pnpm 工作区仓库上，还对比了同一个 worktree 里镜像与真实安装的类型检查结果，7 个目录全部相同。

## 支持范围

| 锁文件 | 处理 |
| --- | --- |
| `bun.lock` / `bun.lockb`（isolated 布局） | 镜像 |
| `yarn.lock`（yarn 1，hoisted 布局） | 镜像 |
| `package-lock.json`（npm，默认的 hoisted 布局） | 镜像 |
| `pnpm-lock.yaml`（pnpm，默认的 isolated 布局） | 镜像；pnpm 11 及以上要先设 `verifyDepsBeforeRun: false`，见下 |

两种情况不搭镜像，改做 frozen-lockfile 真实安装（`ensure` 会说明原因）：

- **pnpm 会在跑脚本前自动安装。** pnpm 的 [`verifyDepsBeforeRun`](https://pnpm.io/settings/build#verifydepsbeforerun) 不是 `false` 时，`pnpm run` 和 `pnpm exec` 之前会先跑一次 `pnpm install`；在镜像里，这次安装会穿过 `.pnpm` 软链接写进来源。这个设置在 pnpm 11 起默认是 `install`（实测 10.34.9 不会自动安装，11.0.0 和 11.29.0 会）。所以搭镜像前 `ensure` 会问 pnpm：`pnpm config get verify-deps-before-run` 是 `false`，或者没设置且 `pnpm --version` 低于 11，才搭；pnpm 跑不起来时问不到，也不搭。要在 pnpm 11 及以上用镜像，在 `pnpm-workspace.yaml` 里写 `verifyDepsBeforeRun: false`。
- **照抄的链接会悬空。** 镜像搭完后会检查：有链接在来源里能解析、在 worktree 里却悬空，就拆掉镜像。实测会这样的布局：pnpm 的全局虚拟仓库（新版叫 [`virtualStoreType: global`](https://pnpm.io/settings/node-modules#virtualstoretype)，实测用的是 pnpm 10.34.7 的 `enableGlobalVirtualStore: true`，worktree 比来源深两层目录；两者在同一层时没测）、`virtualStoreDir` 设在 `node_modules` 之外、npm 的 [`install-strategy=linked`](https://docs.npmjs.com/cli/v11/commands/npm-install#install-strategy)。pnpm 的 `nodeLinker: hoisted` 实测可以镜像。

环境：macOS、git、Python 3.9 及以上（测试在 3.9.6 和 3.15.2 上通过）。只在 macOS 上测过。

## 安装

克隆到任意目录，入口是目录里的 `wt-deps`（会依次找 `/opt/homebrew/bin/python3`、`/usr/bin/python3`）。没有第三方依赖。

## 命令

```text
wt-deps {ensure|detach|status} [--no-install] [path]
```

- `wt-deps ensure`：有镜像来源、布局可镜像时搭镜像；否则做一次 frozen-lockfile 真实安装，装成功后写安装戳。加 `--no-install` 则不装，以退出码 3 提示需要真实安装。在主工作区、非 git worktree、worktree 自己没有锁文件时直接跳过。
- `wt-deps detach`：拆掉镜像（只删软链接和 worktree 自己的目录，不会顺着链接进来源），然后做真实安装。加 `--no-install` 则只拆不装。
- `wt-deps status`：输出一行 `mode=<none|real|mirror|building> source=<path|-> lockfile=<name|-> fresh=<yes|no|->`。

### 镜像来源怎么选

![wt-deps ensure 的决定过程：不能镜像时（pnpm 会在跑脚本前自动安装，或照抄的链接会悬空）做真实安装；能镜像时按顺序找来源，找到就搭浅镜像，找不到就真实安装并写安装戳](docs/flow.svg)

来源必须与本 worktree 的锁文件逐字节相同，并且根 `node_modules` 是真实安装。按下面的顺序找，找到第一个就用：

1. 本 worktree 已有镜像记下的来源，只要它还可用。
2. 主工作区。
3. 同仓库的其他 worktree，还必须带安装戳 `node_modules/.wt-deps-installed`，且戳里的锁文件哈希相同。戳只在 `wt-deps ensure` / `wt-deps detach` 的真实安装成功后写下。

所以新 worktree 要依赖时运行 `wt-deps ensure`，不要直接运行包管理器：这样装好的 worktree 才能给后面的 worktree 当来源。

### 什么时候用镜像

- 只改代码、跑类型检查：用镜像。
- 要跑 dev server、跑会往 `node_modules` 里写东西的构建、或要改依赖（install / add / remove / upgrade）：先 `wt-deps detach`，用真实安装。

仓库里有需要先构建的工作区包时，镜像和真实安装一样，要先构建它们再做类型检查。

## Claude Code 钩子（可选）

`wt_deps_hooks.py` 提供两个钩子，登记在 `~/.claude/settings.json`（格式见 [Claude Code hooks 文档](https://code.claude.com/docs/en/hooks)）：

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume",
        "hooks": [{ "type": "command", "command": "python3 -I <安装目录>/wt_deps_hooks.py session-start --auto-mirror", "timeout": 20 }]
      }
    ],
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [{ "type": "command", "command": "python3 -I <安装目录>/wt_deps_hooks.py pretooluse", "timeout": 5 }]
      }
    ]
  }
}
```

- **SessionStart**：会话在 worktree 里启动时说明依赖现状（是镜像、镜像已过期、需要真实安装）。带 `--auto-mirror` 时，没有 `node_modules` 的 worktree 会自动搭镜像；钩子从不运行包管理器。只有在新 worktree 里没有别的工具并行安装依赖时才打开 `--auto-mirror`，否则那次安装会穿过软链接写进来源。
- **PreToolUse（Bash）**：在镜像 worktree 里拦下 `bun|yarn|npm|pnpm` 的安装类命令（install、add、remove、update、ci、link、dedupe，以及 npm 和 pnpm 的 prune、rebuild、`npm audit fix`、`pnpm fetch` 等），提示先 `wt-deps detach`。确需放行时在命令里带上 `WT_DEPS_OK=1`。

两个钩子都是出错即放行：钩子自己出问题时不会挡住命令或会话。

## 已知限制

- 提示文字里写死了作者本机的安装位置 `~/.claude/orca-workflow/wt-deps`，装在别处时提示里的路径不对。
- 钩子的提示是中文，只接了 Claude Code；其他 agent 或手动在镜像里执行安装不会被拦。
- 安装命令的拦截是尽力而为，藏在 `$(...)`、`sh -c '…'`、`xargs` 里的安装拦不到。
- 直接运行包管理器装的 worktree 没有安装戳，不会被当成来源。
- 来源 worktree 被删除后，依赖它的镜像会悬空，表现为大量模块找不到；运行 `wt-deps ensure` 会换一个来源或做真实安装。
- 在镜像里跑会往 `node_modules` 里写的构建，会写进来源。
- 镜像不调用包管理器，项目自己的安装脚本（`prepare`、`postinstall`）不会运行。实测：一个用 husky 9 的 pnpm 仓库，真实安装后有 `.husky/_`，镜像的 worktree 里没有，提交钩子不会触发；在镜像里手动运行 `pnpm run prepare` 能装上，来源没有变化。`ensure` 搭完镜像会多打一行，列出各个 `package.json` 里这类脚本（`preinstall`、`install`、`postinstall`、`prepublish`、`preprepare`、`prepare`、`postprepare`，即 [npm 文档](https://docs.npmjs.com/cli/v11/using-npm/scripts#life-cycle-operation-order)里 `npm install` 会跑的那些）；会话启动钩子的说明里也带。工具只提示，不替你运行：有的脚本会往 `node_modules` 里写。
- 在镜像里绕过拦截直接改依赖，会改到来源。实测：pnpm 的 `remove` 会删掉来源 `.pnpm` 里的包，`add`、`install`、`prune`、`rebuild`、`fetch` 也都会写进来源；npm 的 `install`、`uninstall`、`prune` 会改写来源的 `.bin`，并把 worktree 变成一半真实安装、一半镜像。`npm ci` 没有这个问题，它先删掉整个 `node_modules`。
- pnpm 会不会自动安装只在搭镜像时检查一次。镜像搭好之后才把 pnpm 升到 11、或改了 `verifyDepsBeforeRun`，不会被发现；这时先 `wt-deps detach`。
- 主工作区当来源时不查安装戳：主工作区换了锁文件却没重装依赖时，镜像会跟着不一致。
- 多个 worktree 同时运行 `ensure` 时没有加锁，可能各做一次真实安装。

## 和包管理器自带功能的关系

bun 和 pnpm 各有一个全局存储功能，解决的是同一个问题，而且按包共用，锁文件不同的检出之间也能共用相同版本的包：

- bun：[global store](https://bun.com/docs/pm/global-store)，默认关闭。
- pnpm：[`virtualStoreType: global`](https://pnpm.io/settings/node-modules)，默认关闭。

你的包管理器版本支持时，先试它们。`wt-deps` 适合没有对应功能的情况（比如 yarn 1、npm），或者官方功能在你的仓库上不可用的时候。

## 测试

```bash
python3 -m unittest test_wt_deps test_wt_deps_hooks
```

共 94 个测试，都在临时目录里用假仓库运行，不联网、不做真实安装。
