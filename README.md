# PJSK AUTO · macOS PlayCover 多指触控与自动 AP 调度台

面向《世界计划 彩色舞台 feat. 初音未来》日服（`com.sega.pjsekai`）在 macOS + PlayCover 3.x 环境下的高性能自动打歌、自动连续 AP 与自动读剧情桌面工具。核心基于自研 **10 指原生 `UITouch` 触控桥**（支持最高 Lv.38 高难 MASTER / APPEND 全曲稳定 AP），并保留键盘 + 鼠标键位映射作为兼容回退通道。

> ⚠️ **使用提醒**：请仅在**单人模式（ひとりでライブ）或个人技术实验**中使用，**切勿用于排位赛（ランクマッチ）、协力或活动冲榜**，避免影响其他玩家体验或触发官方风控。

---

## 核心特性

1. **10 指原生 `UITouch` 触控桥**（[playtools_bridge/pjsk_touch_bridge.m](playtools_bridge/pjsk_touch_bridge.m) + [playtools_bridge/install_bridge.sh](playtools_bridge/install_bridge.sh)）
   * 以 Mac Catalyst 动态库重导出包装方式替换 `~/Library/Frameworks/PlayTools.framework`，通过 `127.0.0.1:27182` UDP 驱动干净的 10 指独立 `UITouch` 池，彻底解决原版 PlayTools 单鼠标无法交叉滑条、`PTFakeMetaTouch` 泄漏与 `+40ms` 摇杆延迟问题。
   * 顶部工具栏内置 **「🔧 覆盖触控桥」** 一键按钮，PlayCover 静默还原框架后点一下即可重新编译覆盖。
2. **高玩手法建模与全谱面零抢判规划器**（[src/native_touch.py](src/native_touch.py)）
   * **扫键（Trace Sweep）与点键续按**：Tap 续接 Trace / `ignore` 起点长条不松手，独立 Trace 自动偏置/预落防抢判。
   * **防松手抢尾判**：所有释放事件自动避开相邻普通长条尾判前 `[-170ms, -4ms]` 危险窗。
   * **高频闪电条与全屏瞬移故障条（`static` / `piecewise` / `vib_pad`）**：原地闪电条死按共享核心；超高速宽幅振动与 100Hz 瞬移故障条（如《怪獣になりたい》APPEND M58/M60）自动切入多指静止铺手（べちゃ押し），`±20ms` 漂移零断条。
   * **细弯/高速交叉/锁手/「敷」长条多指护航**：超前/滞后双指包夹 + 10 指独立 Y 行防同像素碰撞。
   * **Flick / `SlideEndFlick` / 连续 `Trace-Flick` 擦键**：支持 83Hz 椭圆擦键（`trace_flick_rub`）、连续定向斜扫（`trace_flick_sweep`）、宽独立滑键前置 Tap 避让防串指，以及长条尾划半帧错相护航。
3. **跨语种模糊曲库搜索**（[src/catalog.py](src/catalog.py)）
   * 自动拉取并本地缓存（3 天）日服全量曲库（`sekai-master-db-diff`）、`sekai-i18n` 简中/繁中/英文译名与英文作曲名，内置常见社区歌曲别名（如 `大怪兽 / 鬼畜妹 / 暗锅 / 爆米花 / 六兆年 / 终焉 / 机娘 / 混沌布吉`）与作者别名（如 `暴走p / 小佐 / 匹诺曹 / 八爷 / 山茶花 / 削除 / 怪力熊`），支持简繁/日文汉字归一化与模糊搜索。
   * 可在 `data/music_aliases.json`（格式 `{"671": ["自定义别名"]}`）中随时追加个人别名。
4. **完整 `.sus` 解析与 `#TIL` 开头变速视觉首音对齐**（[src/sus_parser.py](src/sus_parser.py) + [src/sync_detector.py](src/sync_detector.py)）
   * 完整解析 BPM、拍号、Ch1/Ch3/Ch5/Ch9 曲线与 `#TILxx` 变速，按官方下落方程 `approach(u) = 1.06^(45u)` 与 3D 消失点动态调整首音监测线，任意游戏流速下对 `0.5× / 0.6× / 0.72× / 0.75×` 开头变速谱面零偏差触发。
5. **自动连续 AP 与自动读剧情**（[src/auto_ap.py](src/auto_ap.py) + [src/auto_story.py](src/auto_story.py) + [src/screen_ocr.py](src/screen_ocr.py)）
   * **🔁 连续未AP**：基于 macOS Vision OCR 自动识别选歌页高亮曲目/难度/空列表 → 预编译谱面 → 拦截所有消耗水晶弹窗 → 视觉首音同步演奏 → 结算页解析 AP 与 FAST/LATE/FLICK，未 AP 自动微调 `visual_trigger_lead_ms` 并重试，AP 后落盘最佳参数并继续下一首（支持设定最高难度上限）。
   * **📖 自动读剧情**：从筛选好未读的剧情页自动循环进入、勾选连续阅读与无声并加速对话。

---

## 快速上手

### 0. 下载 Release 压缩包（推荐普通用户）
前往本仓库右侧 **[Releases](https://github.com/NanamiAkari/ProjectSekai/releases)** 下载最新版本的 `PJSK-Auto-v*.zip`（Apple Silicon `macOS arm64`）：

1. 解压压缩包到任意固定目录（**请勿将 `PJSK Auto.app` 单独拖出文件夹**，需与同目录 `src/`、`playtools_bridge/` 放在一起）。
2. 首次运行请先**双击 `首次安装.command`**（或在解压目录终端运行 `bash setup.sh`）：脚本会自动解除 macOS 下载隔离属性、创建独立 `.venv` 并安装 `pillow / numpy / requests`，完成后自动打开 `PJSK Auto.app`。
   > 若双击 `.command` 提示“无法打开未验证开发者”，请右键该文件 → 点击 **打开**，或在终端直接执行 `xattr -dr com.apple.quarantine . && bash setup.sh`。
3. 在「系统设置 → 隐私与安全性」中为 **`PJSK Auto`**（或终端）授予 **辅助功能** 与 **录屏与系统录音** 权限（后者用于视觉首音同步与自动连续 AP 的 OCR 识别）。

> 开发者也可以直接 `git clone` 本仓库后执行 `bash setup.sh`。

### 1. 启动桌面应用
完成首次安装后，日常直接双击目录内的 **`PJSK Auto.app`** 即可启动（支持窗口置顶 📌、曲库模糊搜索、难度胶囊、谱面密度条、3D/2D 谱面模拟器、实时日志与一键操作）。

> 命令行启动：`.venv/bin/python3 run.py`（经典面板/CLI）或 `.venv/bin/python3 auto_ap.py`（自动连续 AP CLI）。  
> 重新打包原生外壳：`python3 macos_app/build_app.py`。

### 2. 安装 10 指原生触控桥（推荐必做）
1. 点击应用顶部工具栏的 **「🔧 覆盖触控桥」**（或在终端执行 `bash playtools_bridge/install_bridge.sh`）。
2. **重启一次游戏本体**让动态库生效。
3. **日常启动游戏请直接打开游戏本体**（聚焦搜索 `プロジェクトセカイ` 或 `open ~/Library/Containers/io.playcover.PlayCover/Applications/com.sega.pjsekai.app`），

   <span background-color="red">***不要通过 PlayCover.app 界面点击启动！！！***</span>

   <span background-color="red">***不要通过 PlayCover.app 界面点击启动！！！***</span>

   <span background-color="red">***不要通过 PlayCover.app 界面点击启动！！！***</span>

   否则 PlayCover 会把 `PlayTools.framework` 静默还原为原版。若不小心还原，再点一次 **「🔧 覆盖触控桥」** 并重启游戏即可。

> 若仅临时使用兼容回退通道，也可点击 **「🎮 写入键位」** 生成 PlayCover 12 轨键位配置并在曲中按 `⌘K` 核对对齐。

### 3. 开始打歌 / 连续 AP
* **单曲游玩**：搜索并选中曲目与难度 → 选择同步模式（推荐 **「视觉首音自动捕获」** 或 **「手动首音同步（首键到线按 F8）」**）→ 点 **▶ 待命 / 开始演奏**。演奏中随时按 **`F9`** 或 **`Esc`** 急停。
* **自动连续 AP**：在游戏选歌页筛选未 AP 并按 `楽曲Lv.` 升序排列 → 在面板选择「未AP上限」→ 点 **🔁 连续未AP**。

---

## 时序微调指南

在游戏内开启 **「FAST / LATE 表示」** 后可快速校准：

* **视觉首音同步（`visual_first_note`，主力推荐）**：调 `视觉捕获提前量 (visual_trigger_lead_ms)`（保持 `全局管线提前量 lead_ms = 0`）
  * 偏 **LATE**（慢）→ **减小** `visual_trigger_lead_ms`（每次 `-2 ~ -5ms`，更早发出触控）
  * 偏 **FAST**（快）→ **增大** `visual_trigger_lead_ms`（每次 `+2 ~ +5ms`，更晚发出触控）
* **手动首音同步（`manual_first_note`）**：调 `全局管线提前量 (lead_ms)`
  * 偏 **LATE** → 增大 `lead_ms`；偏 **FAST** → 减小 `lead_ms`

---

## 常用命令行指令与验证

```bash
# 安装 / 覆盖 10 指原生触控桥（恢复原版可加 --restore）
bash playtools_bridge/install_bridge.sh

# 搜索曲目（支持日文 / 简中译名 / 社区别名 / 作曲 / ID）
python3 run.py --search "大怪兽"
python3 run.py --search "暴走p"

# 离线 120Hz 回放校验指定谱面（例如《怪獣になりたい》APPEND Lv.38）
python3 run.py --verify 671 append

# 命令行启动单曲演奏
python3 run.py --play 671 append --mode visual_first_note

# 运行单元测试（覆盖核心解析、多指规划、#TIL 变速对齐、OCR 与自适应调参）
python3 -m unittest tests/test_engine.py tests/test_auto_ap.py -v
```

---

## 目录结构

```text
ProjectSekai/
├── PJSK Auto.app/               # macOS 原生 WKWebView 桌面应用
├── playtools_bridge/            # 10 指原生 UITouch 触控桥源码与安装脚本
├── src/
│   ├── native_touch.py          # 10 指多触点规划器与高玩手法引擎
│   ├── sus_parser.py            # .sus 谱面与 #TIL 变速解析器
│   ├── sync_detector.py         # 两阶段视觉首音同步与流速无关监测线自适应
│   ├── catalog.py               # 日服曲库、多语种译名、别名与模糊搜索
│   ├── auto_ap.py               # 自动连续 AP 状态机与自适应调参
│   ├── auto_story.py            # 自动读剧情状态机
│   ├── screen_ocr.py            # macOS Vision OCR 画面识别封装
│   ├── web_server.py            # 本地 HTTP/JSON 后端服务
│   ├── ui/index.html            # 桌面端前端界面
│   ├── contact_plan.py          # 兼容回退通道（键盘+鼠标）与 120Hz 回放校验
│   ├── input_driver.py          # 亚毫秒级时钟调度与 CoreGraphics 输入驱动
│   └── playmap_gen.py           # PlayCover 12 轨键位生成器
├── tests/                       # 单元测试与高难谱面回归测试套件
├── config.json                  # 运行时配置与校准参数
└── AGENT.md                     # 深度调优经验与官方判定机制开发手册
```
