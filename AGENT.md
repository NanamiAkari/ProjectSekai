# AGENT.md — Project Sekai (macOS PlayCover) Autoplay 开发与调优经验手册

本文档沉淀本项目在 macOS + PlayCover 3.1.0 环境下攻克 *Project Sekai: Colorful Stage!*（日服 `com.sega.pjsekai`）高难 MASTER（Lv.33~37）与 APPEND 谱面的实战踩坑记录、官方判定机制核查结论、音游高玩手法建模、自动连续 AP 管线与回归验证规范。后续任何开发、调参或排障均应先查阅本手册。

---

## 1. 架构总览与协作规范

### 1.1 核心子系统
- **主力执行通道（10 指原生 UITouch 桥）**：
  - 注入端：[playtools_bridge/pjsk_touch_bridge.m](playtools_bridge/pjsk_touch_bridge.m) + [playtools_bridge/install_bridge.sh](playtools_bridge/install_bridge.sh)，以 Mac Catalyst 动态库重导出包装方式替换 `~/Library/Frameworks/PlayTools.framework`，监听 `127.0.0.1:27182` UDP，维护干净的 10 指 `UITouch` 池。
  - 规划与客户端：[src/native_touch.py](src/native_touch.py)（`build_native_touch_plan` / `NativeTouchBridge`）。
- **谱面解析与视觉首音同步**：
  - 谱面解析：[src/sus_parser.py](src/sus_parser.py)（完整解析 BPM、Ch1/Ch3/Ch5/Ch9 与 `#TILxx` 变速，`first_note_visual_info` / `first_note_approach_time_scale`）。
  - 视觉同步：[src/sync_detector.py](src/sync_detector.py)（两阶段 CoreGraphics ROI 首音捕获 + `#TIL` 流速无关监测线自适应 `compute_adjusted_watch_y`）。
- **兼容回退通道（键盘 + 单鼠标）**：
  - [src/contact_plan.py](src/contact_plan.py) + [src/input_driver.py](src/input_driver.py)。**仅作应急回退**——由于单鼠标物理限制与原版 PlayTools 缺陷，遇到交叉长条、锁手长条、高频 Flick 必然大量掉判。
- **自动连续 AP 与屏幕识别管线**：
  - 入口与状态机：[auto_ap.py](auto_ap.py)（CLI）+ [src/auto_ap.py](src/auto_ap.py)（`AutoAPRunner` / `decide_retry_timing_adjustment`），已接入 [src/web_server.py](src/web_server.py) 与 `PJSK Auto.app` 前端面板。
  - 画面识别：[src/screen_ocr.py](src/screen_ocr.py) + [src/vision_ocr.swift](src/vision_ocr.swift)（macOS Vision OCR），负责选歌页曲目/高亮难度/空列表识别、结算页 AP 与 FAST/LATE/FLICK 解析、危险水晶弹窗拦截。

### 1.2 开发与测试约定
1. **截屏读取规范**：若需要读取屏幕截图，**一律先压缩为小尺寸 JPG 再读取**，禁止直接读取未压缩的大尺寸 PNG。
2. **实机测试边界**：所有游戏内实机打歌测试均由用户亲自执行并反馈成绩与体感，Agent 仅做代码开发、离线模拟/漂移审计、触控桥安装与 `PJSK Auto.app` 重载，不主动接管游戏画面打歌。
3. **代码生效流程**：
   - 修改 `src/` 或 `config.json` 后，必须重启 `PJSK Auto.app` 才会加载新代码：
     ```bash
     (pkill -f "PJSK Auto.app/Contents/MacOS/PJSKAuto" || true) && sleep 0.4 && open -g "/Users/dengdeng/ProjectSekai/PJSK Auto.app" && sleep 0.8 && pgrep -fl "PJSKAuto"
     ```
   - 若修改了 [playtools_bridge/pjsk_touch_bridge.m](playtools_bridge/pjsk_touch_bridge.m)，必须重新执行 `bash playtools_bridge/install_bridge.sh` 并重启游戏本体一次。

---

## 2. PlayCover / PlayTools 触控桥核心踩坑记录

### 2.1 PlayCover 静默还原 `PlayTools.framework`（最高频陷阱！）
- **现象**：通过 `PlayCover.app` 界面启动游戏时，PlayCover 会自动用内置原版覆盖 `~/Library/Frameworks/PlayTools.framework`（抹掉 `PlayTools_orig` 重导出封装）。此时 `NativeTouchBridge().ping()` 返回 `None`，演奏悄悄退化为键盘+单鼠标模式，交叉长条/锁手长条瞬间掉成几十个 MISS。
- **排查特征**：
  - `otool -L "$HOME/Library/Frameworks/PlayTools.framework/Versions/A/PlayTools"` 看不到 `@loader_path/PlayTools_orig`；
  - `PJSK Auto` 日志中**没有** `已预连接 PlayTools 原生多指触控桥`（且新版 [src/web_server.py](src/web_server.py) 会直接打红字报警）。
- **标准解决与防覆盖流程**：
  1. 执行 `bash playtools_bridge/install_bridge.sh` 重新编译安装 10 指触控桥；
  2. 重启游戏一次让动态库重新加载；
  3. **日常启动请直接打开游戏本体**（聚焦搜索 `プロジェクトセカイ` 或 `open ~/Library/Containers/io.playcover.PlayCover/Applications/com.sega.pjsekai.app`），**不要通过 PlayCover.app 界面点击启动**，即可永久避免框架被还原。

### 2.2 原版 PlayTools 瓶颈与自研桥接队列铁律
- 原版 `PTFakeMetaTouch` 存在 `livingTouchAry` 泄漏；键盘映射方案中摇杆模拟 Flick 存在约 `+40ms` 延迟，单鼠标无法同时描绘两条相交曲线。因此一切 AP（0 GREAT / 0 MISS）级别优化都应围绕 10 指原生 `UITouch` 桥展开，并发指位硬上限为 **`MAX_FINGERS = 10`**。
- **桥接主线程零阻塞铁律（[playtools_bridge/pjsk_touch_bridge.m](playtools_bridge/pjsk_touch_bridge.m)）**：
  - `pjsk_rl_perform` 必须保持 `g_queue` 严格 FIFO **零阻塞排空**（严禁为等下一帧而暂停整个 FIFO 队列，否则 70+ batches/s 高频段会引发队列雪崩）；
  - 为防止 Unity 单帧卡顿 `≥24ms` 时把同一手指的 `BEGAN` 与 `ENDED` 在同一次 RunLoop 唤醒内折叠吞键，仅在 `pjsk_execute_batch` 对单指 `<14ms`（`kMinBeganToEndNs`）的 `BEGAN -> ENDED` 通过 `dispatch_after` 异步顺延该指释放，不阻塞其他手指。

---

## 3. PJSK 官方判定机制核查结论

以下结论均对照开源判定引擎 `NonSpicyBurrito/sonolus-pjsekai-engine`（`SlideTickNote.ts`、`SlideEndNote.ts`、`SlideEndFlickNote.ts`、`SlideConnector.ts`、`EaseType.ts`、`windows.ts`、`Initialization.ts`、`note.ts`、`sus/analyze.ts`、`sus/convert.ts`）逐行核实：

1. **SUS 曲线、去重与 `#TIL` 变速语义**（见 [src/sus_parser.py](src/sus_parser.py)）：
   - 缓动公式：`EaseType.In` 为二次缓入 `r^2`，`EaseType.Out` 为二次缓出 `1 - (1 - r)^2`，`Linear` 为线性 `r`。
   - `ch5` 修饰符：`1 = up`、`2 = ease-in`、`3 = left`、`4 = right`、`5 / 6 = ease-out`。
   - `case 5` 隐藏曲线节点若同时命中 `tick_remove_mods` 必须跳过；共享同一 `(tick, lane)` 起点的重复长条必须按 `dedupeSlides` 去重。
   - `#TILxx` 变速项（`measure'tick:scale`）在原文件中**未必按时间顺序排列**，必须统一转为绝对 tick 后排序去重；视觉下落位置由 `approach(u) = 1.06^(45u)`（`u = -scaled_dt / note.duration`）与 3D 消失点 `y_vanish = -1.15875 * 47/1176 ≈ -0.04631` 决定。
2. **长条中间判定点（`SlideTickNote`）**：
   - 1/8 拍隐藏判定点与可见中继点**只有单帧（`~16.67ms`）判定窗**，到时未命中下一帧即销毁扣血判 MISS。
   - **不绑定手指 ID**：任意处于按下状态的触点，只要 X 坐标落在 `[left(t) - 1, right(t) + 1]` 轨道容差内即判 PERFECT。
3. **普通长条尾判（`SlideEndNote`）**：
   - **同样不绑定手指 ID**！在 `[t1 - 125ms, t1]` 时间窗内，**任何一根手指**在尾判 `[end_l - 1, end_r + 1]` 范围内抬起（`PHASE_ENDED`）都会立刻提前触发该长条尾判，导致早 GOOD / BAD。
4. **Trace（圆点/无压点键）**：
   - **不消耗 `touch.began`**。若把一串 Trace 当成独立点键逐个发送 `PHASE_BEGAN`，这些未消耗的按下事件会直接抢走后续 `8~142ms` 内邻近普通 Tap / SlideStart 的判定，造成成片早 BAD / GOOD。
5. **Y 轴无关性**：
   - 判定带内（`norm_y ∈ [0.65, 0.88]`）仅按 X 轴判断轨道，不同 Y 行具有完全等价的判定效果。
6. **长条尾判 Flick（`SlideEndFlickNote`）的非对称 `earlyTouch()` / `lateTouch()` 机制与判定窗**：
   - 官方判定窗：PERFECT 为 **`[-3.5, +4.0]` 帧（`[-58.3ms, +66.7ms]`）**，GREAT 为 `[-108.3ms, +133.3ms]`，BAD 为 `[-125.0ms, +141.7ms]`。
   - **`earlyTouch()` 阶段（`time.now < targetTime`）有两道硬拒收门槛**：① `startSharedMemory.lastActiveTime === time.now`（仍有任一未抬起手指停留在长条 hitbox 内）；② `!touch.ended && hitbox.contains(touch.position)`（划动手指未抬起且终点仍留在 `[l-1, r+1] × [y>=0.65]` 框内）。因此宽长条（如 12 轨 `[0..12]`）及判定带内不抬指的 `MOVED` 在 `t1` 之前一律被 `earlyTouch()` 静默拒收，**必须进入 `time.now >= targetTime` 的 `lateTouch()` 后，才允许判定带内未抬指的 `MOVED`（`vr >= minFlickVR`）直接触发结算**。

---

## 4. 音游高玩打法模拟策略（[src/native_touch.py](src/native_touch.py)）

不要只按谱面几何中心机械点按，必须结合高玩实战手法与判定容差做工程化建模：

### 4.1 扫键（Trace Sweep）与点键续按
- **点键接 Trace 与 Tap 续接 `ignore` 起点长条不松手**：
  - 普通 Tap 后 `2~320ms`（裸 `Tap -> Trace-Flick` 下限放宽至 `0.2ms` 覆盖 `0.52ms` 点接定向划，上限收紧至 `<= 80ms` 避免长静默粘连）、空间可达（间距 `<= 2.5` 轨或中心距 `<= 6.5` 轨）内若出现 Trace 或 Trace-Flick，**不抬起该 Tap 手指**，直接通过连续 `PHASE_MOVED` 一路扫完整个 Trace 链，直到最后一个 Trace / Trace-Flick 判定完再松手。
  - **高速外扩 Trace 扇形拆指守卫（`0668_master` `52.68s` 根治）与跨拍旧链防抢（`0499_append` 混沌ブギ `COMBO 0914` 1 MISS 根治）**：在 `sweep_chains` Option A 加入 `_skips_recent` 守卫（下一节点若 `< 30ms` 内离开前序 Trace 的 `[l - 0.50, r + 0.50]` 安全区则拒绝续接、拆分至并行手指）；同时将 `sweep_chains` 续接打分的时间静默惩罚提升至 `dt * 16.0`（杜绝 `316ms` 前上一拍残留扫键链跨拍抢走当前活跃 `19.7ms` 32 分音符扫键的尾节点如 `TAP#565`，避免拆散短句并串联成跨 8 根长条的 `2.08s` 僵尸长链），并在发射阶段加入**最长可分配前缀无损拆链兜底**（遇到交错满指瓶颈时自动拆分前缀并续排后缀，严禁整条 `continue` 丢弃 `anchor_tap`）。**严禁通过向后平移 `n.time`（`paced_t`）拖慢 Trace 节点**，否则会破坏精确时间戳覆盖（导致 `0647_master` 漏覆盖）。
  - **尾端驻留与静止扫键降噪**：非尾划 `sweep_chains` 尾端驻留首选提至 `36ms`（满指优雅回退 `20ms -> 16ms`）抵御 `25ms` 帧卡顿；静止扫键判据 `_is_stationary_sw` 放宽至 `0.022`（`~0.33` 轨），静止 `trace_sweep` 保活步长从 `12ms (86Hz)` 降至与长条一致的 `32ms (31Hz)`，消除 `245~360 batches/s` 微抖洪峰。
  - **Tap 续接 `ignore` 起点长条（`tap_slide_start`）**：当非 Trace Tap 位于 `ignore` 起点长条前 `0~15ms` 且轨道重叠（`>= 0.5` 轨，如 `0755_master SL#1590`、`0668_append` 41 处）时，直接将该 Tap 合并为长条主指的 `PHASE_BEGAN`（`kind="tap_slide_start"`），使该指从落指起即处于「已消耗 Tap」状态，彻底消灭未消耗 `ignore` 起点长条随后 `PHASE_MOVED` 引发的早 GOOD / 多米诺 BAD 连锁抢判。
- **独立 Trace 零抢判（`_safe_trace_began`）**：
  1. 优先用中心轨；若会抢未来 `8~172ms` 内判定点（`±1.85` 轨）则偏移至自身内部安全轨；
  2. 若内部无安全轨，则优先在 **`t0 - 56ms`**（回退 `36ms / 24ms`）于完全空闲轨道落指，再于 `t0` 滑入目标轨（纯 `PHASE_MOVED` 扫过）；对左/右定向 `Trace-Flick` 优先在划向反侧预落指，杜绝滑入方向与 Flick 方向相反；
  3. **未消耗 `BEGAN + MOVED` 折叠防抢铁律（55ms / 64ms 红线）**：在 macOS PlayCover Unity 管线中，未消耗 `PHASE_BEGAN`（`trace_began` / `slide_guard_start` / 未合并的 `ignore/trace` 长条起点）在落指后 `~42ms+` 内一旦 `PHASE_MOVED` 进入实键 `±1.85` 轨早判窗，极易被折叠或误判抢走前方 Tap（如 `0250_master SL#909`、`0814_append SL#1172..1178`、`0755_master SL#1590`）。现统一执行：
     - `trace_began` 预落 `56ms` 时 `55ms` 内禁止在 `began_targets` 内发中间插值点，直达 `t0`；
     - 未合并 `ignore/trace` 起点长条与 Phase-5b 护航指 `64ms` 内禁止 `PHASE_MOVED` 侵入 `began_targets`；
     - **护航指零抢 Tap 一票否决（`_guard_steals_tap`）**：任意可选 Phase-5b 护航指若在落指后 `160ms` 内轨迹（含 `guard_slide_in`）会进入任何非 Trace Tap / SlideStart 的 `±1.85` 轨 `[-168ms, -8ms]` 窗，直接跳过该护航指。
  4. **单侧伸缩/全部 `static` 长条零护航策略**：对任意 `mode in ("vib_pad", "static")`（包括 `strict_static` 与全部闪电静按 `static`，如 `0250_master SL#909`），单指纹丝不动按死在共享核心内即可 100% 免疫时轴漂移，**一律不派 Phase-5b 护航指**。
  5. 仅遇 12 轨全屏挡路时退回至威胁音符 `-210ms` 窗外提前落指（循环迭代避免连锁落入更早键的早判窗）。
- **接缝 Trace 防误删与 `SL_TR_E` 延迟抬手**：
  - **严禁负向时间探针误判 Trace 被覆盖**：`_slide_finger_covers_trace(n)` 只能检查 `t ∈ [n.time, n.time + 4ms]` 且剩余按住时间 `>= 8ms` 的真实长条手指轨迹（严禁探查 `n.time - 12ms`，否则在 `t1 - 4ms` 提前抬手的 `ignore` 尾长条会被误判为“覆盖了接缝 Trace”，导致把接缝 Trace 直接删除必掉纯 MISS——这就是 `0813_append` 5 MISS、`0745_append` 2 MISS、`0668_append` 1 MISS 的根因！）。
  - **`ignore` 尾长条接缝续按**：若 `ep.kind == "ignore"` 长条尾端 `[t1 - 4ms, t1 + 12ms]` 内有同轨纯 Trace，自动延长主指至该接缝 Trace 后 `+14ms` 再释放（经 `_safe_release_time`），不提前松手。
  - **Trace 尾长条（`SL_TR_E`）防漂移**：释放余量设为 `t1 + 22ms`（覆盖 `+20ms` 实机时钟漂移）；若遇 10 指瞬间满载且后续为 `ignore` 起点长条（如 `0755_append SL#2019`），允许 `ignore` 起点长条顺延 `12~36ms` 接棒（其无起点判定且远早于首颗 1/8 拍 Tick），保证全库 0 告警。
- **点按 / 超短长条 / 孤立 Trace 跨帧保底时长**：
  - 点按、`ep.kind == "ignore"` 超短长条（如 `0793_master` 20 条 `0.52ms` 接 Ch9 视觉引导条的 `SL_S`）与孤立 `trace_began` 首选保持时长为 **`38ms`**（满 10 指优雅回退 `>= 24ms`），保证所有触点持续时间严格大于 1 个 60fps Unity 帧（`16.67ms`），杜绝同帧折叠吞键。

### 4.2 防松手抢尾判（`_safe_release_time`）
- 适用于 **所有** `tap_end`、`trace_end`、`flick_end`、`ignore/trace` 尾主长条以及**全部** `slide_guard_end`（普通尾判长条的护航指不消耗自身 `SlideEndNote`，统一在 `t1 + 12ms` 后经 `_safe_release_time` 释放）：
- 若计划抬手时间落入任意普通长条尾判前 `4~170ms` 且位于其 `[el - 1.25, er + 1.25]` 范围内，**模拟高玩延迟抬手**——把该指多按住直到该长条尾判后 `14ms`（主指已精准 0ms 结算尾判）再释放（彻底杜绝 `0315_master` 6K 细长条 `-157.9ms` / 交叉长条 `SL#1641 -129.8ms` 及 `0370_master` `-138.2ms` 早松抢尾判）。
- **严禁在连续接力长条中途硬截断顺延上限（`0248_master` バグ M34/M35 根治）**：旧版 `_safe_release_time` 仅迭代 4 次且把顺延截断在 `t_orig + 0.36s`，遇同轨连续 4 根 `161ms` 接力斜条（如 `0248_master` `#34/#35` 4 连均收尾于 `[4,8]`）时会把 `slide_guard_end` / `tap_end` 直接卡死在第 4 根长条尾判前 `-111.9ms / -85.9ms` 抬手，引发必现早 `GR / GOOD / MISS`；现取消中途硬截断（支持最长 `2.50s` / 24 轮连续顺延直至脱离整个接力尾判链），且对零中间判定点（0 显式 Tick + 0 隐藏 1/8 拍 Tick）的短宽线性斜条（`dur < 0.25s & min_w >= 3 & not has_ease & not has_zz`）直接跳过冗余 Phase-5b 护航指。

### 4.3 高频闪电长条「稳按不动」与超高速宽幅振动「多指铺手（`vib_pad`）」（`_analyze_human_slide_strategy`）
- 传统按中线 32Hz~360Hz 狂甩会因 60fps 帧量化相位差反复出界掉条，且大幅横跳会提前抢判紧跟在后的 `Trace-Flick`。高玩处理逻辑分三类（**严格前提：依赖 `±0.65` 轨外延容差的非严格 `static` 仅允许用于真正的多折返高频闪电条 `reversals >= 2` 或超快 `<=60ms` 急促折返，严禁对单向弯条 `reversals == 0` 或慢速单折返 V 型弯条 `reversals == 1 & min_dt > 60ms`（如 `0766_master SL#1091` `[0,4]->[4,8]->[0,6]` @ `136ms/段`）启用越界 `static`——否则会把手指停在中段隐式 Tick `[4,8]` 外侧 `0.42` 轨处，叠加 3D 透视导致随机掉 Tick MISS**）：
  1. **原地/小幅高频闪电条（`mode="static"`，覆盖约 85% 谱面）**：求整条长条 10ms 密采样在保守容差 `±0.65` 轨下的全局交集 `[inter_l, inter_r]`，且**凡带实判起点（`kind != "ignore" and not trace`）或实判终点，必须额外收紧在 `[l0+0.15, r0-0.15]` / `[l1+0.10, r1-0.10]` 内部**，确保 `SlideStartNote` 绝对不会落到音符外侧或挤进相邻键轨。只要交集非空，主指和护航指全程死按交集锚点不动（仅保留 2.5px 防休眠微心跳）。
  2. **超高速宽幅振动条与方波型平台间隔折返条（`mode="vib_pad"`）**：
     - **连续高频宽振动**（如《怪獣になりたい》APPEND 100~360Hz 全屏振动艺术条 `SL#1420/#1591/#1601/#1700`）：当 `piecewise` 产生 ≥4 个 `≤42ms` 急促折返段时，模拟人类「全押/多指铺手（べちゃ押し）」手法——对振动窗口 `[vib_t0, vib_t1]` 求最小静态锚点集 `pad_anchors`（通常 2~4 个静按位即可覆盖 100% 振动包络），多条并行振动长条自动把主指分散到不同锚点，Phase 5a 仅对未覆盖锚点补静态护航指，振动期内零横跳、100% 免疫 60fps 相位漂移且绝不提前抢判后续 Flick。
     - **方波型平台间隔高速跳轨（Case 0b，`0396_append` 東京テディベア 4 MISS 根治）**：类似 `[0..2] <-> [4..6]`、`[6..8] <-> [10..12]` 这种由平直平台隔开的高速跳轨（每跳 `>= 2` 轨、`dt <= 85ms`、`>= 45 轨/s`、平台间隔 `<= 220ms` 且连续交替 `>= 4` 跳），因相邻三点必有一段 `ca - c0 == 0` 导致传统 `reversals == 0` 漏检。现由 Case 0b 直接提取平台精确锚点（`len <= 3`，如 `[1.0, 5.0]` / `[7.0, 11.0]`）切入 `vib_pad`，镜像双条自动共享 2 根静止主指零增指、在 `vib_t1` 后平滑无缝衔接尾段 `ease=in` 曲线，`±25ms` 漂移 100% 命中。
  3. **大范围缓移闪电条（`mode="piecewise"`，如 `0131 #1137`、`0814 #1211`）**：采用**贪心最小位移分段稳按**（保守容差 `±0.45` 轨，首段实判起点锁在 `[l0+0.15, r0-0.15]` 内）——只要交集未断就绝不移动，仅在闪电真正漂移出交集时在段末 24ms 平滑过渡到下一稳按锚点。

### 4.4 交叉长条、锁手长条与「敷」（长条内塞键）
- **主长条与短键统一紧凑分指（`_FingerPool.allocate_relaxed` / `allocate_packed`）**：
  - 早期按“最少负载轮转”不仅会把 30+ 颗短 Tap 撒到全部 10 根手指上，Step 1 的 `allocate_relaxed` 还会把 12 根互不重叠的连续短长条（如 `0499_append` 混沌ブギ `65.76..68.25s` 的 `SL#1187..#1198`）轮转铺满 `F0..F9` 全部 10 指，导致峰值仅 2~3 指的段落竟无任何一根手指能容纳跨拍扫键链而整链丢弃 `TAP#562`（必掉 1 MISS 定格 `COMBO 0914`）！
  - 现主长条 `allocate_relaxed`（优先 `>=40ms` 同指安全间隔，满指回退 `18ms/8ms/2ms`）与短 Tap / Flick / Sweep `allocate_packed` **统一优先复用最高负载空闲指**（连续不重叠短条仅占 1~2 根手指），把其余 7~8 根完整空闲指留给并行扫键链与长条护航。
- **Phase-2 铺手护航（多指肉垫）**：
  - 严格在所有主长条、扫键、Flick、Tap 排完后执行，**绝不抢占主音符指位**；同时并发指位已达 `8` 时不再叠加 Phase-5b 可选护航指，为高难叠条预留至少 2 指余量。
  - 覆盖范围：带移动/缓动/折返的细长条（`min_w <= 3 & max_spd >= 9.0` 或 `min_w <= 2 & (max_spd >= 4.0 | has_ease | has_zz)`）、高速宽交叉条（峰值速度 `>= 18 轨/秒`，例如 `What's up? Pop!` 51~76 轨/秒的 4 轨交叉条）、超长锁手条（`dur >= 1.2s`）以及 **「敷」长条**（检测条内塞有非 Trace Tap/Flick）。**严禁对任何纯静止直条（`max_spd < 0.5 & not has_ease & not has_zz`，无论是否为 6K 细直条或直条「敷」如《人生》`SL#1733/#1734/#1739/#1740/#1741`）或短无 tick 条（`<120ms`）叠加冗余护航指**——原生多指下 1 根居中主指已 100% 免疫时轴漂移，额外护航指零收益且易在邻键/内嵌键旁注入未消耗 `BEGAN/ENDED`。
  - 护航方式：超前指（`+20ms`）+ 滞后指（`-20ms`）沿曲线前后包夹，将细弯高速条的单帧 `16.7ms` 容差扩大约 3 倍（实测 `±20ms` 漂移 100% 命中）；细直段（`width <= 2`）横向展宽 `±0.42` 轨模拟真实手指面积。
  - **中途补指护航**：若长条起点 `t0` 遇全屏满键无法无抢判落指（如 `0315` `11.37s` / `98.18s`），不放弃整条长条，以 `60ms` 步进向后扫描首个安全时机中途补入护航指。
- **10 指独立 `Y` 行防像素碰撞（`_finger_judge_y` / `_flick_start_y`）**：
  - 给 `finger_id 0..9` 分配互不重叠的 `norm_y` 行偏移：普通/长条指使用 `_finger_judge_y`（`[0.777, 0.840]`，行距 `>= 0.007`），独立 Flick / 扫尾 Flick / 非 rub `SlideEndFlick` 统一使用 `_flick_start_y`（`[0.820, 0.865]`，行距 `>= 0.005`），彻底消灭交叉同像素 `(x, y)` 碰撞的同时保证全 10 指全部 Flick 行程 100% 严格留在 `[0.654, 0.870] ⊂ [0.65, 0.88]` 判定带内。
- **纯装饰 0 判定 `ignore..ignore` 艺术长条直接跳过**：对 `sp.kind == "ignore"`、`ep.kind == "ignore"` 且无显式 tick、无 1/8 拍隐藏 tick 的 Ch3 纯视觉条（如 `0668_append` 52.5s/100s 共 28 条、`0814_append` 共 35 条）不分配手指，彻底消除其高速甩过邻近 `SlideEndFlick` 引发的 `FAST GOOD/BAD`。
- **长条宽幅突变防瞬移**：仅当长条**真实扩宽**（`w_now >= 7.0` 或相对前 `40..120ms` 增宽 `>= 1.0` 轨，如 `0668_append SL#1336` `[0..6] -> [0..12]`）且当前手指在未来 `60..120ms` 内仍处于安全内区时，才以亚 Flick 速度（`<= 10 轨/s`）缓滑，既防止 1 帧瞬移 3 轨抢判邻近 Flick，又避免误限速等宽高速弯条（如 `0555_append SL#1086/#1038/#1138/#1141/#1142`）导致末端滞后与 `t1 - 6ms` 瞬移。

### 4.5 独立 Flick 与长条尾判 Flick（`SlideEndFlick`）防丢/防抢策略
- **实测横向抢判带宽为 `±1.85` 轨（非理论 `±1.0`）**：`0250_master`（腐れ外道）与 `0814_append`（こわれちゃった！！）实机对照证实 `dist = 1.70` 轨仍会稳定抢出 `FAST GOOD`（5/5），`dist = 1.92` 轨零抢判（0/5）。因此 `began_targets` 统一按 **`±1.85` 轨**防抢，`normal_end_targets` 与 `base_flick_targets` 保持 `±1.55` 轨；双侧相邻同时 `SlideEndFlick` 按双侧 `±1.85` 轨分离锚点（若 `2~3` 轨窄尾如 `0503_append SL#1407 [5..9]->[5..7]` 紧贴 `SL#1326 [7..12]` 无法全清空 `±1.85`，则退化为在 `[el+0.25, er-0.25]` 内最大化距邻键原始边界净距，如 `L=5.25` 距 `[7..12]` 留足 `1.75` 轨），并在末尾 `~160ms` 内对**所有非 `vib_pad` 长条**（主指与 Phase-5b 护航指同步按 `end_lane_primary - strat.lane_at(track_end)` 偏置，护航指 `t_eff` 封顶在 `track_end` 杜绝 `0.6ms` 末段收窄微步触发 `6.92/s` 预跳，`last_in_end_bounds` 收紧至 `[el+0.05, er-0.05]`）以亚 Flick 速度平稳过渡，严禁在 `t1 - 6ms` 单帧大跳或落到 `[el, er]` 外侧触发互抢漏判。
- **全 10 指严格锁入 `[0.65, 0.88]` 判定带 + 严格 60fps 跨帧间隔（`>= 18ms`）**：
  - `_flick_delta` 采用判定带内可控斜上向量（`left/right: (±0.048, -0.072)`、`up: (0.0, -0.085)`），起手统一锚定在 `_flick_start_y`（`[0.820, 0.865]`），避免旧版 `F1/F3` 起始过低导致 `MOVED#2` 冲出 `y = 0.65` 上界（`0755_master TAP#1030/#1032`、`0668_master TAP#1240` 纯 1 MISS 根因）。
  - 独立 Flick 步长 `0.75× -> 1.40×`；当非 Trace Flick 后方 `[0, +115ms]` 存在重叠 `Trace-Flick` 或叠键时自动追加第 3 步 `1.95×`（仍留在 `[0.654, 0.870]` 内）；所有 Flick 强制 `BEGAN -> MOVED#1 -> MOVED#2` 及最后一帧 `MOVED -> ENDED` 间隔 **`>= 18~20ms`**（跨过完整 1 个 60fps Unity 帧，防止同帧折叠抹零 `deltaPosition`）。
- **宽/静态/4 连偏移长条尾判 Flick 预刷新锚点与真实起划基准（`0813_master` / `0555_append` / `0396_append` / `0503_append` 根治）**：
  - 所有非 rub `SlideEndFlick` 满速 2 步为 `up: 1.12×/1.95×`（`y ∈ [0.654, 0.865]`，加强上划启动裕量）、`left/right: dx 0.90×/1.45×, dy 1.05×/1.90×`（单步防抢为 `1.15×`）；仅当 `last_emit_x` 严格位于尾判轨道内部 `[el + 0.05, er - 0.05]` 时，才直接使用 `last_emit_x` 作为 `flick_base_x` 起划，既杜绝残留横向偏移将左/右划拉平或反转，也杜绝 `<6ms` 末段收窄微步（如 `0503_append SL#1407 [5..9]->[5..7]`）把起划点留在 `[el, er]` 外侧（全库 `slide_flick_left/right` 方向错判为 `0`）。
  - 尾判前 `48ms` 将长条保活收紧至 `12ms`（`< 16.67ms`），在 `track_end = t1 - 6ms` 处放行 `>= 2.5ms` 采样强制补发预锚点，且 `ft1 - last_emit_t > 9.5ms` 时补插 `ft1 - 8ms` 的 pre-anchor（`slide_trace_rub` 截止点收紧至 `t1 - 8ms`；扫键尾划 `>22ms` 静默时补插 `0.0040` / `~4.3px` 预刷新锚点），消除 4 连外侧偏移尾划（如 `0555_append` 1337/1411 左右 `SL#1087/#1039/#1049/#1139`）跳过预锚点引发的 `pre_dt=12.8ms / vr1=6.05/s` LATE，统一提至 `pre_dt=8.0ms / vr1=11.90/s`。
  - **同时相邻窄尾 `SlideEndFlick` 最大净距分离 + 末段 `<6ms` 收窄微步平滑过渡（`0503_append` M58–M60 `SL#1407` / `SL#1326` & `SL#1327` 根治）**：
    - 当 `2~3` 轨窄尾紧贴同时相邻 `SlideEndFlick` 无法全清空 `±1.85` 轨（如 `SL#1407 [5..7]` 紧贴 `SL#1326 [7..12]`）时，不得放弃避让或仅给 `left/right` 偏置，必须走**最大原始净距兜底**在 `[el + 0.25, er - 0.25]` 内选取离邻键原始边界最远的锚点（`SL#1407` 锚定 `L=5.25`，净距由 `0.00` 提至 `1.75` 轨，防止 `SL#1326` 抢吃 `SL#1407` 主指致其必掉 MISS）。
    - 末尾 `160ms` 渐进偏置基准必须用 `strat.lane_at(track_end)`（而非 `0.5*(el+er)`），才能同时准确覆盖 `<6ms` 末段收窄微步的 `curve` 条与 `piecewise` 分段条（修复 `SL#1327` 过冲至 `L=8.31` 越界）；Phase-5b 护航指同步复用主指 `end_lane_primary` 末尾平滑偏置并将 `t_eff` 封顶在 `track_end`，杜绝 `+20ms` 超前护航指提前 `-19ms` 踩进 `0.6ms` 末段微步触发 `6.92/s` 瞬移。
- **`SlideEndFlick` 早同步漏判与「护航指半帧错相尾划」（`0668_master` / `0555_append` 实机优化）**：
  - 当视觉同步偏早（`-13..-20ms`）时，若 `ft1 = t1 + 0ms / ft2 = t1 + 18ms` 均落在 `t1` 之前会被 `earlyTouch()` 静默拒收，而随后 `dx=dy=0` 的 `PHASE_ENDED` 也被 `lateTouch()` 拒收，造成确定性 1 MISS（`0668_master SL#1425 @ 10.8661s`）。**严禁为兜底早同步而将 `SlideEndFlick` 改为缩幅 3 步并把 `PHASE_ENDED` 延至 `t1 + 54ms`**（实机对照：`+38ms → 0 LATE`，`+45ms → 2 LATE`，`+54ms → 5 LATE`）。
  - 正解：主指保持满速 2 步定在 **`t1 + 2ms / t1 + 20ms`**、`t1 + 38ms` 抬手（每段严格 `>= 18ms > 1 帧`，精准落在 `+38ms` 零 LATE 甜点）；带 Phase-5b 护航指的尾划则将护航指**错开半帧（`+9ms`，即 `t1 + 11ms / t1 + 31ms`，并补 `ft1 - 10ms` pre-anchor）**，在 `+2ms ~ +31ms` 形成连续满速覆盖（若附近 `130ms` 内存在另一颗 Flick 冲突，护航指退让为纯抬手；且若 Phase-2 护航指会在非 Trace Flick 前 `35~145ms` 高速掠过其 `±1.55` 轨判定带则自动跳过）。
- **相邻同向同时 Flick 与叠 Trace-Flick（APPEND 烟花叠键）**：
  - 相邻同向同时 Flick（如 `MarbleBlue. APPEND 39.804s` 三连左划 `[0..3][3..6][6..9]`）因 `UIEvent.allTouches` 为无序 `NSSet`，有划向侧邻居的 Flick 起点向反侧微偏 `0.55` 轨配合较小 `dx`，全程不越界进邻居判定带；禁止扫键长跨度（`>1.8` 轨）直接横穿前方 Flick 早判窗。
  - **严禁**因为同刻已有 `TapFlick` / `SlideEndFlick` 就跳过叠在上面的 `Trace-Flick`（如《怪獣になりたい》APPEND 同刻 2~4 层烟花叠键）；凡与底层实判 Flick 重叠的 `Trace-Flick`，统一**延后 1 帧**在 `n.time + 4ms` 落指，并在 **`+22ms / +40ms / +58ms`** 发出 3 帧独立全速滑动。

### 4.6 连续 `Trace-Flick` 擦键与定向斜扫（`trace_flick_rub` / `slide_trace_rub` / `trace_flick_sweep`）
对堆叠、波浪及连续 `Trace-Flick UP` 集群，放弃脆弱单点/两点乒乓，统一建模为**判定带内持续移动的长条（`83Hz / 12ms` 平滑 2D 椭圆轨迹，`y ∈ [0.73, 0.86]`）**：
1. **调度优先级与成链规则（`0766_master` / `0647_master` / `0697_master` / `0487_master` / `0668_master` 根治）**：
   - `trace_flick_rub`（Step 2a）必须在 `sweep_chains` 尾划挂载之前执行，防止流头前 2 颗被扫键抢走粘到远前普通 Tap 上；
   - 重叠 `TR_FL_up` 连链上限为 **`135ms`**（`115~135ms` 区间要求相邻键轨道重叠 `>= 2.0` 轨，覆盖 `0487_master` `118.1ms` 全屏 5 连）；`<=60ms` 高速波浪允许 `6.5` 轨中心跨度以单组连贯擦完（避免 `0668_master 109.5s` 拆出双组 4 指推高批次）。
2. **首键椭圆外缘顺滑起手 + 1/2/3 步帧合并速度保底（`_build_rub_trajectory`）**：
   - 无冲突时提前 `36ms` 安全预落并在 `t0 - 18ms` 切入预擦；`BEGAN` 直接对齐椭圆外缘使前 3 步沿同一单调弧线推进、消灭中心起手立刻 X 轴反向抵消（`0647_master M34 #461`、`0697_master #785` 1 MISS 根因）；
   - 速度保底同时锁定**单步 `>= 3.8/s`** 与 **2 步同帧合并净速 `>= 3.0/s`**（相位 `bump` 扩展至 `0.45..1.80 rad`），彻底防止连续两包 `12ms` 落入同一 `16.67ms` Unity 帧时速度跌破 `~2.0/s` Flick 阈值。
3. **双指反相错帧护航与超 60fps 三指零增包擦键（両手こすり）**：
   - 对任意 `>= 4` 键擦键波段，只要并发指位有富余（`peak <= 6`），自动补第 2 根反相错帧指（`phase + π, +6ms`）；
   - 对超 60fps 密度的超密集宽幅流（`len >= 8`、`avg_dt <= 20ms`、`min_safe_w >= 3.5`、`peak <= 6`，如 `0668_append SL#1595` 31 连 `14.76ms` 全屏 `TR_FL_up`），再自动追加第 3 根左半区互补擦键指（相位 `2π/3`、`time_offset = 0.0` 与主指同帧打包发出，**零新增 UDP 批次数**，实现左/中/右 ~180 指帧/秒并行覆盖）。
4. **活跃 `SlideEndFlick` 免疫误断擦键（`_slide_end_flick_immune_at`）与 `slide_trace_rub`（`0668_append` / `0669_master` 根治）**：
   - `ep.trace=True` 的长条尾判 Flick 为 `TraceFlickNote`，不得加入 `base_flick_targets` 误限单步；对连续叠尾 `Trace-Flick UP` 集群（如 `0669_master` 5 层全屏敷尾），跨越整段的尾条主指在集群区间内走平滑椭圆 `slide_trace_rub`。
   - 依据官方 `SlideEndFlickNote.ts` 的 `earlyTouch()` 拒收规则（长条按住期间或判定带内未抬指 `MOVED` 无法提前抢判 `SlideEndFlick`，且 `FlickDirection.Up` 的 `lateTouch()` 方向恒真），新增 `active_slide_end_flicks` 与 `_slide_end_flick_immune_at`：正在按住的 `SlideEndFlick UP`（允许擦键持续至 `s_t1 + 4ms`）与定向 `left/right SlideEndFlick`（保留 `32ms` 安全余量至 `s_t1 - 32ms`）在 `trace_flick_rub` 分链、尾端截断、轨迹避让与独立 2 步 `MOVED#2` 中**不再被误判为早抢阻塞**，彻底消灭 `0668_append SL#1361 / SL#1595`、`0783_master SL#1704`、`0744_append SL#1106 / SL#1111` 尾端 `Trace-Flick` 被截断成脆弱单步划键（上述谱面 `single_step_TF = 0`）。
5. **连续定向 `Trace-Flick LEFT/RIGHT` 一笔斜扫（`trace_flick_sweep_left/right`，`0503_append` 超最終鬼畜妹 M29-M30 根治）与独立 Flick 起手锚点修复**：
   - 此前 Step 2a 仅覆盖 `n.flick == "up"`，导致 `0503_append` M29-M30（`33.75..34.29s` 两段 8 连 `35.7ms` 金定向右 `Trace-Flick` 阶梯）以及 `0447_append` / `0755_append` / `0691_append` 等定向 `Trace-Flick` 阶梯全部回落 Step 3，在 `0.57s` 内高频起落 16 根脆弱 2 步独立指（`18ms` 帧裕量极易在暴击特效掉帧时折叠吞划，且 `TAP#315` 还因 `_safe_trace_began` 右偏后 `x0` 未同步更新导致 `MOVED#1` 被拉直成 `78.8°`）。
   - 现新增 Step 2a-dir 连续单调斜上扫键：按方向单调成链（避免跨波误并），以 `83Hz / 12ms` 沿阶梯匀速斜上推进（`vr >= 3.3/s`、角度严格锁在右 `[-15°, 65°]` / 左 `[115°, 195°]`，任意 1/2/3 步合并均保持满速与正确方向），`>= 4` 键自动配 `+6ms` 错帧双指护航并动态避让 `base_flick_targets` 与 `began_targets`。
   - 同步修复 Step 3 独立 `Trace-Flick` 两处隐蔽缺陷：① `_safe_trace_began` 内部偏移 `lane_began_safe` 后必须同步更新 `anchor_lane`（远轨预落则补安全 slide-in 预锚点），消灭 `0503_append #315 (78.8°)` 与 `0006_append #579/#985 (138°/155° 反向)`；② `-56ms` 预落导致 `BEGAN -> MOVED#1 > 24ms` 时自动补发遵守 `>= 56ms` 防折叠红线的 `trace_sweep` 时间戳刷新点，消灭全库 `vr = 0.84..1.59/s` 弱划（全库 339 谱 `bad_dir_fl = 0`、`stale_fl = 0`、`bad_sweep = 0`）。

---

## 5. 画面标定、视觉首音对齐与自动连续 AP

### 5.1 16:9 PlayCover 判定线实测坐标与时间提前量符号约定（[config.json](config.json) / [src/config.py](src/config.py)）
- 对实机 16:9 画面 `ry = 0.795` 处紫色判定条做像素实测，左右边缘为 **`0.0999 .. 0.9001`**。
  - 历史教训：旧值 `0.1065 .. 0.8935` 会让最左（0 轨）与最右（11 轨）的 2 轨细条系统性向内偏移约 `10px`，实机极易边缘漏条。
- 标准几何与默认同步基准：`lane_left = 0.1000`、`lane_right = 0.9000`、`judge_y = 0.795`、`sync_mode = "visual_first_note"`、`visual_watch_y = 0.68`、`lead_ms = 0.0`（[src/config.py](src/config.py) 默认 `visual_trigger_lead_ms = 14.0ms`；`config.json` 中实际值由 `auto_ap.py` 按当前游戏流速与本机延迟自动校准并在 AP 后落盘，高流速下合法范围 `[-50.0, +80.0]ms`）。
- **`visual_trigger_lead_ms` 符号约定（极其重要，切勿调反！）**：
  - `PlaybackRunner` 调度公式为 `rel_s = (batch.time_s - first_t) + visual_trigger_lead_ms / 1000 - lead_ms / 1000`。
  - 因此：**整体偏慢（出 LATE）→ 减小 `visual_trigger_lead_ms`（`delta < 0`，更早发出触控）**；**整体偏快（出 FAST）→ 增大 `visual_trigger_lead_ms`（`delta > 0`，更晚发出触控）**。

### 5.2 视觉首音对齐防开场丢键与开头 `#TIL` 变速自适应（[src/sync_detector.py](src/sync_detector.py) / [src/sus_parser.py](src/sus_parser.py) / [src/web_server.py](src/web_server.py)）
1. **零延迟启动**：必须在等待视觉首音**之前**完成 `bridge.ping()`、`bridge.clear_all()` 与整首谱面的 `build_native_touch_plan()`；**绝对禁止**在视觉触发获得 `anchor_ns` 后再调用 `focus_pjsekai_window()`（该调用会阻塞 `150~250ms`，必丢开场 3~5 键）。
2. **`visual_watch_y = 0.68` 与精确 3D 透视缩窄**：旧值 `0.78` 距判定线 `0.795` 仅 `~10ms` 而截屏管线延迟 `~26ms`，迫使提前量为负导致第 1 颗音符物理上已过线必出 `LATE 1 GREAT`。上移监测线至 `0.68` 并按官方 `Initialization.ts` 消失点（`PJSK_VANISH_Y = -1.15875 * 47 / 1176 ≈ -0.04631`）做精确透视缩放 `persp = (eff_watch_y - y_vanish) / (judge_y - y_vanish)`，既留出正向提前余量又防止边缘轨首音脱出监测 ROI。
3. **首音类型自适应阈值**：通过 `chart.first_note_visual_info()` 在同时间戳首音中优先选取居中高亮实心键（`tap > flick > slide > trace`），并按类型动态下调亮度差阈值：`tap` 用配置值（默认 `140`）、`slide/flick` 上限 `75`、`trace` 上限 `52`，避免暗绿色长条或浅色 Trace 首音漏触发。
4. **开头 `#TIL` 变速谱面视觉监测线自适应（`0745_append` ANiMA APPEND `0.5×` 根治）**：
   - **现象与根因**：`0745_append`（ANiMA APPEND `0'0:0.5`）、`0136_append`（`0.5×`）、`0813_append`（`0.5×`）、`0671_append`（`0.6×`）、`0449_master`（`0.72×`）、`0671_master`/`0813_master`（`0.75×`）在首音下落段带有非 `1.0` 的 `#TIL` 变速。固定在 `y = 0.68` 监测时，半速下落从 `0.68` 到 `0.795` 耗时翻倍（`noteSpeed 10.5` 下早触发 `+43ms`，`9.0` 下达 `+71ms`），引发整曲系统性 `FAST` 偏移。
   - **流速无关精确消元解法**：
     - [src/sus_parser.py](src/sus_parser.py) 解析 `#TILxx` 生成按 tick 排序去重的 `time_scale_changes`，并通过 `chart.first_note_approach_time_scale()` 对首音**严格之前** `[first_t - 45ms, first_t)` 做左连续分段积分（自动忽略写在首音同 tick 或之后的 `10000` 瞬移跳变，如 `0588_master` / `0814_master` / `0697_master`）。
     - 依据官方下落方程 `approach(u) = 1.06^(45u)`（`u = -scaled_dt / note.duration`），[src/sync_detector.py](src/sync_detector.py) 的 `compute_adjusted_watch_y()` 动态调整监测线至 `approach_center_s = approach_center_1^s`（例如 `0.5× → 0.749`、`0.6× → 0.735`、`0.72× → 0.718`、`0.75× → 0.714`）。**`note.duration`（玩家游戏内流速）与截屏管线延迟在方程中精确相消**，任意流速下触发提前量与 `1.0×` 曲目保持 `0.0ms` 偏差且不污染 `config.json` 的 `visual_trigger_lead_ms`；仅当极端 `<0.35×` 触及 `judge_y - 0.030` 保护上限时才叠加残余 `extra_lead_ms`。所有入口（`web_server.py`、`auto_ap.py`、`gui.py`、`run.py`）均已接入。

### 5.3 自动连续 AP 与 Vision OCR 管线（[auto_ap.py](auto_ap.py) / [src/auto_ap.py](src/auto_ap.py) / [src/screen_ocr.py](src/screen_ocr.py)）
- **端到端流程**：在选歌页开启未 AP 筛选后，通过 macOS Vision OCR（[src/vision_ocr.swift](src/vision_ocr.swift)）识别当前高亮曲目/难度/空列表 → 预编译谱面 → 进曲（识别 `決定`、`ライブ開始`，自动避开 `ノーツの速さ` 弹窗并拦截一切消耗水晶对话框）→ 视觉首音同步演奏 → 结算页判 AP/非 AP，未 AP 自动微调并点 `もう一度` 重试，AP 后落盘最佳 `visual_trigger_lead_ms` 并返回选歌页继续下一首（`F9`/`Esc` 随时急停）。
- **失败自适应调参规则（`decide_retry_timing_adjustment`）**：
  - 单次出现大量 LATE/FAST（`>= many_late_threshold`，默认 `15`）视为首音捕获偶发抖动，**保持参数不变原地重试**；连续 `>= 2` 局同向大量偏慢/偏快才判定为系统性偏移（如改了流速），按 `-12ms / -22ms` 大幅阶跃；
  - 少量 LATE/FAST 按步长微调，反方向反转时触发 `0.5×` 振荡阻尼；
  - **结算细分 OCR 漏读反推**：当 `FLICK` 已清晰识别且一侧（`FAST` 或 `LATE`）读出 `0`、另一侧红/蓝底白字 `1` 被 OCR 漏读时，只要 `non_miss_err >= 1` 即反推缺失侧，避免 `LATE=1` 被误判为 `LATE=0` 而卡死不调参。
- **脚本与诊断注意事项**：
  - `auto_ap.py` 的 `--max-songs` 统计的是**总尝试局数**（而非去重曲目数），单曲开重试时需设为 `>= 1 + max_retries_per_song`（若只想打单曲应在 `_prepare_chart` 加曲目 ID 守卫避免 AP 后自动跳下一首）；
  - `_ScreenSampler.grab_rgb()` 返回 `float32` 数组，编写探针保存压缩 JPG 时务必先做 `np.clip(arr, 0, 255).astype(np.uint8)`，且实时连拍优先直接裁切右侧 `COMBO` 数字框（彩虹发光=AP 态、纯白紫边=已出 GREAT）以实现零误报快速二分定位。

---

## 6. 每次改动后的必跑验证清单

任何修改 `src/sus_parser.py`、`src/native_touch.py`、`src/sync_detector.py`、`src/auto_ap.py`、`src/screen_ocr.py` 或 `config.json` 的改动，发布给用户实测前必须通过以下全部检查：

1. **单元测试**：
   ```bash
   python3 -m unittest tests/test_engine.py tests/test_auto_ap.py -v
   ```
   要求 **16/16 PASS**（[tests/test_engine.py](tests/test_engine.py) 8 项含 18 首 Lv.33~37 实机根因回归（含 `0503_append` M29–M30 定向斜扫与 M58–M60 同时窄尾划分离）与 `#TIL` 开头变速视觉对齐测试 + [tests/test_auto_ap.py](tests/test_auto_ap.py) 8 项含 Vision OCR 与自适应调参校验）。
2. **全库真实谱面零抢判审计**（覆盖 `data/charts/*.sus` 全部已缓存谱面，当前 339 张）：
   - `len(plan.warnings) == 0`（核实无新增告警）
   - `plan.max_simultaneous_fingers <= 10`
   - `began_steals == 0`（未消耗 `trace_began` / `slide_guard_start` / `ignore/trace` 长条起点提前 `8~168ms` 落入 `±1.85` 轨已判 Tap/SlideStart 范围）
   - `end_steals == 0`（任何非主指 `PHASE_ENDED` 提前 `6~125ms` 落入普通 `SlideEndNote` 范围）
   - `flick_steals == 0`（护航 Flick 提前 `10~125ms` 落入其他 Flick 范围）
   - `flick_y_oob == 0`（所有 Flick `PHASE_MOVED` 均严格留在 `[0.65, 0.88]` 判定带内）
   - `short_touches == 0` & `short_flicks == 0`（所有触点及 Flick `MOVED#1 -> ENDED` 均 `>= 18ms`，防止 60fps 同帧折叠）
   - `bad_dir_fl == 0` & `stale_fl == 0` & `bad_sweep == 0`（全库所有 `slide_flick`、独立 `flick` 及定向 `trace_flick_sweep` 方向角与速度严格达标，无 `BEGAN -> MOVED#1 > 25ms` 弱划）
   - `uncov_tr == 0` & `0668_append` / `0783_master` / `0744_append` `single_step_TF == 0`（所有接缝纯 Trace 真实覆盖，活跃「敷」尾划内嵌 `Trace-Flick` 擦键零误截断）
3. **关键高难谱面 `±20ms` 模拟时钟漂移长条覆盖校验**：
   - 重点验证 `0315_master`（What's up? Pop!）、`0186_master`（初音天地開闢神話）、`0162_master`（エンドマーク）、`0135_master`（六兆年）、`0814_master`（こわれちゃった！！）、`0647_master`（SAN値直葬）、`0697_master`（Internet Junk Junkie）、`0487_master`（ダイジョブですか？）、`0503_append`（超最終鬼畜妹）、`0668_append`（ネクラチューンサーカス）、`0745_append`（ANiMA）、`0396_append`（東京テディベア）、`0555_append`（フュージョン）在 `-20ms / 0ms / +20ms` 偏移下的长条判定点覆盖率接近/达到 `100%`。
4. **重启 `PJSK Auto.app` 并核实触控桥状态**（若修改过 `pjsk_touch_bridge.m` 需先重装桥接并重启游戏）。
