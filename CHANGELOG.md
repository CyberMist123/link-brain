# 变更记录

版本号只有一个：`pyproject.toml` / `link_brain.__version__` 与插件 `obsidian-plugins/link-brain-actions/manifest.json` 一致（`link-brain-native-media-nav` 是独立小插件，单独计）。
每次合进 main 的改动在「未发布」下记一行人话；打版本时把「未发布」改成版本号和日期。更细的施工过程在 `docs/STATE.md`（给 AI 看的日志）。

## 未发布

- 启动和第一次打开更快（issue 2）：插件启动时只做必须的事——设置只读一次，记 Obsidian 位置、查「目录要不要重建」都挪到启动之后，没有待重建的改动就不再起 Python；目录数据一次打开只读一遍、和页面脚本同时读，落盘去掉缩进后小了约六分之一（旧文件照常能读，不用手动重建）；最近两周开过目录的库，启动几秒后趁空闲先把目录页备好。控制台跑 `app.plugins.plugins['link-brain-actions'].bootTimeline()` 看启动时间线，`tests/perf/bench_startup_obsidian.mjs` 量开 / 关插件的启动差。真实 Obsidian 里的数字还没量，见 PR 说明。
- **读取组件要一起升级**：夜跑和后台补评论要求新版读取组件（契约 v2：开浏览器前先记账、能按编号安全取消）。仓库里的补丁已更新到对应源码；发版顺序是先发 `reader-v0.3.0`、把地址和 sha256 填进 `reader_install.py`，再发 Python 包和插件，反过来新装用户的定时同步会被挡下。
- 全屏看视频：一层新的控制条，能发弹幕、选集、收藏、小窗播放，悬停不弹提示气泡。按标签连播打开更快。
- 导入完点「打开《…》→」不再弹英文「File already exists.」。
- 「按住 CapsLock 说话」默认关，要用的自己打开。
- README 按现状重写：只写在 Windows 上实测过，B 站等标成可选，评论能补多少照实说。
- B 站收藏同步：有收藏夹没读到时如实说（几个、哪几个、为什么），不再报「同步完」；「挑要下的视频」页不会因为一次没读成变空；多 P 视频每一 P 都归到收藏夹；在 B 站删掉的收藏夹不再挂着（已下载的视频不动）。
- Python 包发布工作流：推 `v<版本>` 标签就发 GitHub Release（wheel + sdist + 带哈希的 `requirements.lock` + `SHA256SUMS`），标签、`pyproject.toml`、插件 `manifest.json` 三处版本不一致就不发；新命令 `link-brain version` 报版本和用的是哪个 Python；装成 wheel 后「复制报错」里的插件版本、MCP `guide` 的方法全文、读取组件查找目录都不再依赖源码仓库。
- `bilibili sync`：登录后把自己全部 B 站收藏夹同步进归档，收藏夹名在目录里成「专辑」；超过 1 小时和多 P 的视频先只记链接到 `Web/Bilibili/B站待选清单.md`，想要哪条再 `--allow BV号` 放行。
- 新来源 **Bilibili**（阶段一，单视频）：给 `ingest` / `catch` 一条 BV 链接或 BV 号，就把视频（可播放 MP4）、站点字幕（SRT）、弹幕（XML）、封面存进归档，笔记在 `Web/Bilibili`，字幕文字进机读版和检索；`bilibili login` 扫码一次后复用登录态（凭证只在 `~/.link-brain/bilibili/`）。下载引擎是 yt-dlp（随包带一个绕 B 站风控页面的小插件）。
- 读取组件第一个预编译件发布：GitHub Release `reader-v0.2.0`（Windows x64）。程序里内置了它的地址和 sha256，首次引导的「读取组件」可以一键下载安装，不用再装 Go 自己编译。`reader install` 只给 `--url` 或只给 `--sha256` 时不再拿内置的另一半凑。
- 开源前 P1：一页 `docs/ARCHITECTURE.md`；读取组件预编译发布工作流（`reader-v*` 标签 → GitHub Release，Windows x64 zip + sha256，上游基线钉在 `reader/UPSTREAM`）；
  问题记录旁路并回后删不掉时放 `.merged` 标记，不再卡住压实；`docs/FORMAT.md` 补 `tombstones.jsonl` / `problems.pending/` / `eid`；版本号统一为 0.2.0 并新增本文件。

## 0.2.0 — 2026-10-25

第一波「止血」+ 开源前 P0。此前 Python 包一直标 0.1.0、插件标 0.2.0，这里对齐到 0.2.0。

- 删除屏蔽以 `vault/_archive/tombstones.jsonl` 为准（只追加），`index.db` 只是缓存；删除半路崩了能接着做完（#8）。
- 问题记录：等不到锁写旁路再并回、每行带事件 id 去重；同一秒内先后按事件 id 排（#8）。
- 目录页构建离线、不花钱；夜跑收尾前 `index catch-up` 补向量 / 草稿 / 归类（#8）。
- Python 解释器路径成为插件唯一配置；缺依赖明确报错，不悄悄退化（#8）。
- 价格只在 `pricing.py`、免费只认显式标记、密钥只经 `providers`、命令行模型与 API 平级（ARCH-AUDIT 第 2 批，#6）。
- 插件 ↔ 后端 `catalog-data.schema` 握手，格式对不上提示「刷新目录 / 更新插件」而不是崩（#9）。
- `mcp` 依赖封顶 `<2`；GitHub Actions：pytest（ubuntu + windows）、node 单测、PR 隐私闸（#9）。
- 目录 `mark_dirty` / `ensure_fresh`、构建幂等、篇数一个口径；唯一数据来源守卫（ARCH-AUDIT 第 0/1 批，#5）。

## 0.1.0 及更早

2026-09 起的归档基座、目录页、问收藏、识图 / 转写、回收站、远程 MCP 等，见 `docs/STATE.md` 和 git 历史。
