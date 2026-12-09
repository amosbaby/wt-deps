# wt-deps

让同一仓库的多个 git worktree 用软链接共用一份已装好的 `node_modules`：新 worktree 几秒内就有依赖，几乎不占盘，也不产生大量小文件。

![左：三个 worktree 各装一份约 8.2 万个条目的 node_modules。右：worktree A 真实安装，B 和 C 的 node_modules 各只有 128 个条目，用软链接指向 A](docs/overview.svg)

图文版在 [docs/index.html](docs/index.html)，克隆后用浏览器打开。

## 解决什么问题

用 AI 编码工具并行开发时，通常每条线一个 git worktree，各装一份 `node_modules`：

- 占盘：`du` 看每份几百 MB 到几个 GB（真实占用见[对照实测](#对照实测)）。
- 慢：每次安装写入几万个小文件，有安全软件实时扫描时更慢。

多数 worktree 只改代码、跑类型检查，用不着自己的一份依赖。

## 做法：浅镜像

worktree 的 `node_modules` 是真实目录，里面每一项软链到「来源」的对应项。来源是同一仓库里锁文件相同、已真实安装的另一个检出。

- 来源的每个 `node_modules` 目录（根目录和各工作区包下的），在 worktree 的相同位置建一个真实目录。
- 相对软链接原样照抄，工作区包的链接因此仍指向 worktree 自己的源码。
- `@scope` 目录建成真实目录，再下探一层。
- 其余目录和文件软链到来源的绝对路径。
- 点开头的项只镜像 `.bin`、`.bun`、`.pnpm`；缓存（`.cache`、`.vite` 等）由各 worktree 自己生成，包管理器的状态文件（`.modules.yaml`、`.package-lock.json` 等）也不镜像。
- 根 `node_modules` 里写标记 `.wt-deps-mirror`，记下来源和锁文件哈希。

![worktree B 的 node_modules：.bun 软链到来源 A 的 .bun；相对软链接原样照抄；@scope 目录下探一层；工作区包的链接指向 worktree B 自己的源码；缓存不镜像；另有一个标记文件](docs/mirror.svg)

图里是 bun 的 isolated 布局；pnpm 的默认布局相同，只是放包实体的目录叫 `.pnpm`。yarn 1 和 npm 的 hoisted 布局里，顶层每个包是真实目录，各自软链到来源。

## 对照实测

三个真实仓库各 5 轮：在同一个提交上 `git worktree add` 一个新 worktree，依赖用镜像（`wt-deps ensure --no-install`）或直接安装（`bun install --frozen-lockfile`、`pnpm install --frozen-lockfile`），顺序逐轮交替，量完就删。环境是 macOS、APFS、8 核 16 GB，包管理器的缓存是热的（不用下载）。表里是中位数，写成「用镜像 → 直接安装」。

| 指标 | bun monorepo<br>（1086 个包，bun 1.4.4） | pnpm 工作区<br>（12 个包，pnpm 10.33.0） | pnpm 单包<br>（pnpm 9.12.2） |
| --- | --- | --- | --- |
| 装好依赖（秒） | 0.21 → 1.62 | 0.53 → 3.61 | 1.19 → 21.2 |
| 加上 `git worktree add`（秒） | 1.05 → 2.36 | 0.66 → 3.72 | 3.18 → 23.0 |
| 装依赖的 CPU 时间（秒） | 0.11 → 1.83 | 0.42 → 5.48 | 0.70 → 44.3 |
| `node_modules` 里的条目数 | 133 → 72,628 | 103 → 19,303 | 2,141 → 142,722 |
| `du` 报的占用 | 4 KB → 734 MB | 4 KB → 468 MB | 4 KB → 1,304 MB |
| 卷的可用空间实际减少 | 0.1 → 28 MB | 0.1 → 11 MB | 1.0 → 69 MB |
| 删除 worktree（秒） | 0.84 → 15.0 | 0.28 → 3.12 | 1.78 → 39.7 |

- 口径：`git worktree add` 两种做法用时一样；bun 仓库的直接安装时间包含它自己的 `postinstall` 和 `prepare`（镜像不运行这些脚本）；条目数含真实目录，比 `ensure` 报的略多。
- **真实磁盘省得比 `du` 显示的少。** bun 和 pnpm 在 macOS 上默认用克隆（写时复制）放文件，数据块与缓存共用（见 [bun](https://bun.com/docs/pm/global-cache)、[pnpm](https://pnpm.io/settings/node-modules) 的文档），所以直接安装只让可用空间少了 11 到 69 MB。在这样的机器上，镜像省的主要是时间和条目数量。Linux 上两者默认用硬链接，没有测。
- 类型检查（各 3 轮）：pnpm 工作区两边都通过，耗时相同（8.0 秒对 7.7 秒）。另外两个仓库两边的报错不同，原因见[已知限制](#已知限制)的「原样继承」一条；去掉那部分内容后两边报错相同。
- 测试前后三个来源的快照（共 48 万个条目）没有变化。
- 没覆盖：冷缓存（要下载）的直接安装；npm、yarn 的仓库；Linux；dev server、构建、单元测试的运行表现。测试时机器有别的负载，时间带噪声。

另外单独验证过正确性：bun monorepo、pnpm 单包仓库（9.12.2）、两个 pnpm 工作区（其一 10.33.0、12 个包）、一个带两个工作区包的小仓库（npm 11.19.1、pnpm 10.34.7 和 11.29.0）。镜像与真实安装或来源对比，类型检查的输出或解析到的文件清单都相同；小仓库和 12 个包的工作区里，工作区包解析到 worktree 自己的源码；小仓库和单包仓库搭、拆镜像前后来源没有变化。大型的 npm 仓库没测过。

## 支持范围

| 锁文件 | 处理 |
| --- | --- |
| `bun.lock` / `bun.lockb`（isolated 布局） | 镜像 |
| `yarn.lock`（yarn 1，hoisted 布局） | 镜像 |
| `package-lock.json`（npm，默认的 hoisted 布局） | 镜像 |
| `pnpm-lock.yaml`（pnpm，默认的 isolated 布局） | 镜像；pnpm 11 及以上要先设 `verifyDepsBeforeRun: false`，见下 |

两种情况不搭镜像，改做 frozen-lockfile 真实安装（`ensure` 会说明原因）：

- **pnpm 会在跑脚本前自动安装。** [`verifyDepsBeforeRun`](https://pnpm.io/settings/build#verifydepsbeforerun) 不是 `false` 时，`pnpm run` 和 `pnpm exec` 会先跑一次 `pnpm install`，在镜像里这次安装会穿过 `.pnpm` 软链接写进来源。pnpm 11 起它默认是 `install`（实测 10.34.9 不会自动安装，11.0.0 和 11.29.0 会）。`ensure` 只在 `pnpm config get verify-deps-before-run` 是 `false`，或没设置且 `pnpm --version` 低于 11 时搭镜像；pnpm 跑不起来也不搭。pnpm 11 及以上要用镜像，在 `pnpm-workspace.yaml` 里写 `verifyDepsBeforeRun: false`。
- **照抄的链接会悬空。** 搭完会检查：有链接在来源里能解析、在 worktree 里却悬空，就拆掉镜像。实测会这样的布局：pnpm 的全局虚拟仓库（[`virtualStoreType: global`](https://pnpm.io/settings/node-modules#virtualstoretype)；实测的是 pnpm 10.34.7 的 `enableGlobalVirtualStore: true`，worktree 比来源深两层，同层没测）、`virtualStoreDir` 设在 `node_modules` 之外、npm 的 [`install-strategy=linked`](https://docs.npmjs.com/cli/v11/commands/npm-install#install-strategy)。pnpm 的 `nodeLinker: hoisted` 实测可以镜像。

环境：macOS、git、Python 3.9 及以上（测试在 3.9.6 和 3.15.2 上通过）。其他系统没测过。

## 安装

克隆到任意目录，入口是目录里的 `wt-deps`（依次找 `/opt/homebrew/bin/python3`、`/usr/bin/python3`）。没有第三方依赖。

## 命令

```text
wt-deps {ensure|detach|status} [--no-install] [path]
```

- `wt-deps ensure`：有来源且布局可镜像时搭镜像；否则做 frozen-lockfile 真实安装，装成功后写安装戳。加 `--no-install` 则不装，以退出码 3 表示需要真实安装。主工作区、非 git worktree、自己没有锁文件的 worktree 直接跳过。
- `wt-deps detach`：拆掉镜像（只删软链接和 worktree 自己的目录，不进来源），再做真实安装。加 `--no-install` 则只拆不装。
- `wt-deps status`：输出一行 `mode=<none|real|mirror|building> source=<path|-> lockfile=<name|-> fresh=<yes|no|->`。

### 镜像来源怎么选

![wt-deps ensure 的决定过程：不能镜像时（pnpm 会在跑脚本前自动安装，或照抄的链接会悬空）做真实安装；能镜像时按顺序找来源，找到就搭浅镜像，找不到就真实安装并写安装戳](docs/flow.svg)

来源的锁文件必须与本 worktree 逐字节相同，根 `node_modules` 必须是真实安装。按顺序找，用第一个：

1. 本 worktree 已有镜像记下的来源，只要它还可用。
2. 主工作区。
3. 同仓库的其他 worktree，且带安装戳 `node_modules/.wt-deps-installed`、戳里的锁文件哈希相同。戳只在 `wt-deps ensure` / `wt-deps detach` 的真实安装成功后写下。

所以新 worktree 要依赖时运行 `wt-deps ensure`，不要直接运行包管理器，这样它才能给后面的 worktree 当来源。

### 什么时候用镜像

- 只改代码、跑类型检查：用镜像。
- 跑 dev server、跑会往 `node_modules` 里写的构建、改依赖（install / add / remove / upgrade）：先 `wt-deps detach`，用真实安装。

有需要先构建的工作区包时，镜像和真实安装一样，要先构建再做类型检查。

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

- **SessionStart**：会话在 worktree 里启动时说明依赖现状（是镜像、镜像已过期、需要真实安装）。带 `--auto-mirror` 时会给没有 `node_modules` 的 worktree 自动搭镜像；钩子从不运行包管理器。新 worktree 里有别的工具并行安装依赖时不要开 `--auto-mirror`，否则那次安装会穿过软链接写进来源。
- **PreToolUse（Bash）**：在镜像 worktree 里拦下 `bun|yarn|npm|pnpm` 的安装类命令（install、add、remove、update、ci、link、dedupe，以及 npm 和 pnpm 的 prune、rebuild、`npm audit fix`、`pnpm fetch` 等），提示先 `wt-deps detach`。确需放行时在命令里带上 `WT_DEPS_OK=1`。

两个钩子出错即放行，自己出问题时不会挡住命令或会话。

## 已知限制

- 提示文字里写死了作者本机的安装位置 `~/.claude/orca-workflow/wt-deps`，装在别处时路径不对。
- 钩子的提示是中文，只接了 Claude Code；其他 agent 或手动在镜像里安装不会被拦。
- 拦截是尽力而为，藏在 `$(...)`、`sh -c '…'`、`xargs` 里的安装拦不到。
- 直接运行包管理器装的 worktree 没有安装戳，不会被当成来源。
- 来源 worktree 被删后，镜像会悬空，表现为大量模块找不到；运行 `wt-deps ensure` 会换来源或做真实安装。
- 在镜像里跑会往 `node_modules` 里写的构建，会写进来源。
- 镜像原样继承来源 `node_modules` 里不是安装产生的内容，可能和全新安装不一样；需要完全一致时用 `wt-deps detach` 改成真实安装。实测见到两种：
  - 开发时下载到 `node_modules/@types/` 的模块联邦远程类型：一个仓库因此镜像 0 条类型报错、全新安装 39 条；另一个镜像带着几个月前的旧类型，5,019 条对 277 条。删掉这几个链接后两边报错相同。
  - 以前别的安装方式留在顶层的包目录：一个 pnpm 仓库的来源有 1,500 多个，镜像全部链了过去。
- 镜像不调用包管理器，项目自己的安装脚本（`prepare`、`postinstall` 等）不会运行，比如 husky 的提交钩子装不上（实测 husky 9：在镜像里手动 `pnpm run prepare` 能装上，来源没有变化）。`ensure` 搭完镜像会列出各个 `package.json` 里没跑的这类脚本（按 [npm 文档](https://docs.npmjs.com/cli/v11/using-npm/scripts#life-cycle-operation-order)里 `npm install` 会跑的 7 个名字找），会话启动钩子的说明里也带。工具只提示、不代跑，因为有的脚本会往 `node_modules` 里写。
- 在镜像里绕过拦截改依赖，会改到来源。实测 pnpm 的 `add`、`remove`、`install`、`prune`、`rebuild`、`fetch` 都会写进来源（`remove` 会删掉来源 `.pnpm` 里的包）；npm 的 `install`、`uninstall`、`prune` 会改写来源的 `.bin`，并让 worktree 一半真实安装、一半镜像。`npm ci` 先删整个 `node_modules`，没有这个问题。
- pnpm 会不会自动安装只在搭镜像时检查一次。之后才把 pnpm 升到 11 或改了 `verifyDepsBeforeRun`，不会被发现；这时先 `wt-deps detach`。
- 主工作区当来源时不查安装戳：它换了锁文件却没重装依赖时，镜像会跟着不一致。
- 多个 worktree 同时 `ensure` 没有加锁，可能各做一次真实安装。

## 和包管理器自带功能的关系

bun 和 pnpm 各有一个全局存储功能，解决同一个问题，而且按包共用，锁文件不同的检出之间也能共用相同版本的包：

- bun：[global store](https://bun.com/docs/pm/global-store)，默认关闭。
- pnpm：[`virtualStoreType: global`](https://pnpm.io/settings/node-modules)，默认关闭。

包管理器版本支持时先试它们。`wt-deps` 适合没有对应功能（比如 yarn 1、npm），或官方功能在你的仓库上不可用的情况。

## 测试

```bash
python3 -m unittest test_wt_deps test_wt_deps_hooks
```

共 94 个测试，都在临时目录里用假仓库运行，不联网、不做真实安装。
