# 更新日志

## 0.4.0 · 2026-12-26

### 节点编辑与导出

- 在节点详情里修改名称、地址、端口、标签和备注；勾选多条记录后可追加、移除或替换标签，也可统一修改或清空备注。离开未保存的编辑页时可返回继续编辑。
- 修改连接信息后，旧地址的测速结果和推荐会失效，自动隔离会解除，手动停用或保留池停用状态不变。Gist 在役节点仍可修改备注，但更换端点前须先更新发布清单，或另建节点。
- 覆盖操作会提示涉及的 Gist 保护数量。预览后若待移出的保护名单有变化，即使数量相同也须重新确认。取消导出后不再触发迟到的复制或下载。
- CLI 导入在省略 `--kind` 时识别普通地址、TURN/STUN URI 和 Base64 订阅；带引号的 CSV 可保留协议、标签和备注。

### 检测、推荐与计划

- 推荐列表按页读取详情，重复查询复用有容量上限的缓存。地区择优支持按最近检测、名称或最近导入排序；修正旧任务覆盖新结果、编辑期间的结果错配及历史清理后推荐引用失效的问题。
- 两阶段测速可在初筛过程中安排下载，任务进度与结果分批写入。设置页可在保存前检查 TURN 回显配置。
- 计划列表显示上次运行、关联任务及下次运行时间。重启后按上次执行时间恢复间隔；手动运行与暂停、删除操作不再相互覆盖。清理历史后保留运行时间，移除失效任务链接。

### 平台与升级

- **Windows**：重复启动可重新打开已有工作台。Python 环境失效时，启动脚本先查找可用解释器，再把旧环境移至 `.venv.backup`；已有备份不会被覆盖。
- **Android**：通知栏可查看进度、单独停止任务或关闭服务；改进网络切换后的 DNS 刷新、WebView 恢复和文件保存反馈。提供 arm64-v8a Debug 签名 APK（versionCode 6），不是正式密钥签名的 Release APK。
- **升级前请备份**：首次启动将 v0.3.8 的 SQLite 结构从 8 迁移到 10。Windows 请先停止服务并完整备份数据目录（含 `local.key`）；不要用旧程序直接打开升级后的数据库。Android 请先导出重要数据，使用同签名 APK 覆盖安装，不要先卸载。

## 0.3.8 · 2026-12-19

- **Gist 活跃保护与 `restore_retained` 机制**：SQLite Schema 新增 `nodes.disabled_by` 列与 `gist_active` 保护表及索引，新增 `POST /api/nodes/gist-active`（支持 `restore_retained` 开关）与 `TaskBody.retest_retained`，支持按发布范围原子保护在役 Gist 节点、覆盖停用时免误伤、仅定向复测保留池节点，并在软删除/物理清除时同步清理 `gist_active` 记录。
- **后端任务生命周期、并发与输入安全加固**：`TaskManager` 批量探测改用 `asyncio.TaskGroup` 结构化并发与按类别隔离的缓冲队列，进度统计与事件写入加锁原子化，终态提交使用防取消临界区并区分用户取消（`cancelled`）与服务关闭中断（`interrupted`）；全站路径/请求体 ID 统一严格整型与 64 位上限校验（拒绝 `bool`、越界整数），单事务合并命名来源与节点导入并限制 1 MiB 上限，SQLite 备份改为临时文件原子替换且空删除跳过冗余备份；`sources.py` / `quality.py` / `nodes.py` / `probes.py` / `turn_tcp.py` 补齐代理响应体流式上限、IPv6 端口越界、协议/资源关闭安全加固。
- **前端交互、请求防竞态与 `860px` 响应式加固**：全面收紧侧边栏与表格列宽以消除 `860px` 临界断点横向溢出，保持严格 CSP（`style-src 'self'` 零内联样式）；`api.ts` 与各视图补齐过期请求 `AbortController` 取消、`isAbortError` 静默忽略、防连点锁、URL/JSON 错误容错与分页同步，并新增 Playwright 4 视口（1440/860/859/390）与 CSP 自动化回归脚本。
- **发布工程化与双仓对齐**：`scripts/package_windows_zip.py` 支持递归收集子包、静态产物新鲜度门禁与 `--check-version` 版本一致性校验，新增跨仓只读体检脚本 `scripts/verify_release.py`；Android 仓同步前后端核心修复、批处理防回归、`.gitattributes` CRLF 约束及未签名 Release 构建守卫。

## 0.3.7 · 2026-12-16

- **修复 PyManager 负退出码穿透**：移除 `run.bat` 与 `stop.bat` 中的 `if [not] errorlevel 1`，改用严格判断退出码 `== 0` / `!= 0` 的 `&&` / `||` 及块外 `if %errorlevel% neq 0`，修复新版 Windows Python Install Manager（PyManager）在未安装 Python 3.11 时返回负退出码被误判为成功、未回退到 `py -3` / `python` 的问题，并在创建虚拟环境后额外校验 `.venv\Scripts\python.exe` 存在性。
- **修复批处理 LF 换行导致标签丢失**：修复发布包中 `run.bat` / `stop.bat` 为纯 LF 换行导致 `cmd.exe` 执行 `goto :check_deps` 报批处理标签缺失的问题。
- **CRLF 约束与打包防回归**：新增 `.gitattributes` 与标准 Windows ZIP 打包脚本 `scripts/package_windows_zip.py`，强制 `.bat` / `.cmd` 始终保持纯 CRLF 换行，并补充静态与打包防回归测试 `tests/test_windows_scripts.py`。

## 0.3.6 · 2026-12-13

- **SQLite 快照一致性与批量读取**：让组合统计查询共享一致的只读事务快照，并以分批节点读取替代逐项数据库往返，降低大任务的连接开销与结果视图不一致风险。无需 SQLite 表结构迁移，兼容现有数据目录。
- **任务取消与探测资源稳定性**：取消任务时完成已提交结果及进度的短事务再退出；批量探测按并发分批加载节点，并细分本机网络中断、套接字资源耗尽错误，及时关闭异常探测流。
- **API 与列表性能加固**：对筛选 ID、批量大小和数值参数增加边界校验；大请求体解析及导入预处理移出事件循环；节点、任务列表延续分页与请求取消，避免大批量数据造成无界渲染或过期响应覆盖。
- **Android 运行时同步**：合并重复 DNS 更新、收敛网络切换事件，并加强 WebView 渲染进程退出后的资源释放与服务会话检查。
- **已知事项**：Android 尚未进行真机 WebView、后台保活和切网实测；本轮工作区备份未包含 `local.key`；本机未配置正式 Android 发布签名，因此构建的 Release APK 为未签名包，不能用于既有安装的签名升级。

## 0.3.5 · 2026-12-13

- **高质感中性视觉体系与三态主题切换**：重构全局设计 Token，去除旧版大面积紫底侧边栏、紫色边框与满屏薰衣草色底雾，升级为清爽中性石板灰/冷白层阶与克制深钴靛蓝主操作点缀；新增「跟随系统 / 浅色 / 深色」三态主题切换器（持久化 `localStorage` 并实时同步 `<html data-theme>`、`color-scheme` 与 `<meta name="theme-color">`），全量数值列与地址列启用 `tabular-nums` 等宽对齐。
- **桌面与移动统一响应式布局**：主分支统一集成 `860px` 响应式断点、移动端精简顶栏、固定底部导航栏、底部抽屉式对话框（Bottom Sheet）及软键盘安全避让；采用媒体查询级互斥显隐规则彻底修复桌面端同时渲染表格与移动卡片、节点名称与地址粘连、统计卡角标溢出、移动端设置分类标签截断（改为 2×2 完整网格）以及底部固定导航遮挡表单按钮的问题。
- **严格 CSP 合规与总览分布条修复**：将工作台「检测概况」通过率分布条由被 `Content-Security-Policy: style-src 'self'` 拦截的内联 `:style` 改为纯 SVG 比例分段条，并将全站 `v-show` 替换为无内联样式的实现，消除浏览器控制台 CSP 报错。
- **全量交互 Bug 修复与体验精简**：
  - **应用内确认弹窗（`ConfirmDialog`）**：全面替换节点批量删除、敏感配置显示、来源删除/重导、定时计划删除、已移出节点恢复/物理清除共 7 处阻塞式 `window.confirm`；`Modal` 校验 `pointerdown` 起点修复输入框拖选文字松手误关弹窗问题，并在关闭后恢复触发按钮焦点。
  - **导入与导出优化**：`ImportDialog` 按当前激活工作区（`CDN` / `TURN`）智能预设默认导入类型，本地文件读取在 `UTF-8` 解码失败时自动回退 `GB18030`，并移除重复的直链引导横幅；`ExportDialog` 取消勾选「包含认证信息」时自动重置二次确认勾选，模板变量按钮升级为清晰胶囊标签并补齐取消按钮。
  - **节点管理与地区规则闭环**：常驻「CDN / 优选节点 · TURN / STUN · 全部节点」三项分类并开放 `all` 筛选预设持久化；新增「筛选条件已修改但尚未生效」提示防误导出/误覆盖；单行复制地址脱离全局 `busy` 锁并提供行内即时“已复制”反馈；修复 `RegionLatencyInput` 选回占位项触发 `Number("") === 0` 误覆写第 0 项预设、回车误触外层表单提交的问题，并新增常用预设一键删除能力；`NodeDetail` 历史页新增检测条件标识（`scope`）一键复制与日期重置按钮。
  - **设置页跨分类保活校验与未保存保护**：4 个设置分类改用原生 `hidden` 保活 DOM，提交遇到隐藏分类非法字段时自动切换聚焦提示；保留页头常驻「保存设置」并新增底部浮动未保存操作栏（支持一键「放弃更改」）；点击「测速预设」高亮当前激活预设并提示跨分类联动修改摘要；新增离开设置页与关闭窗口的未保存拦截确认，路由切换自动清理过期导入横幅。
  - **信息降噪与后台轮询节流**：将工作台与节点列表每行重复渲染的 `IP Geolocation by DB-IP` 链接收拢至列表页脚单行合规署名（遵循 CC BY 4.0）；`TasksView` 与 `OverviewView` 基于 `document.visibilityState` 与活跃任务状态动态暂停/降频轮询并在恢复后自动清除瞬态错误；`SchedulesView` 新增「固定间隔 / Cron 表达式」触发方式分段切换，消除检测范围与 TURN 探测深度重叠选项。

## 0.3.4 · 2026-12-11

- **历史清理与存储维护修复**：修复 `Store.clean_history` 因多余条件导致活跃节点已完成测速历史永不清理的问题；同步清理超期已完成 `tasks` 与 `audit` 记录并执行 `PRAGMA wal_checkpoint(TRUNCATE)` 回收 WAL 空间，同时在 `archive_stale` 策略下保护 `stale_days` 窗口内的测速历史（含失败与恢复记录）不被误清；修复 `restore_nodes` 恢复软删除节点后漏恢复 `node_sources.present=1` 导致来源归属与计数断裂的问题。
- **Windows 离线 MMDB 更新与并发安全**：`offline_geo.py` 引入目录级可重入锁与实例弱引用注册表，仅在 `close -> replace` 毫秒级临界区关闭同目录所有 MMDB 句柄，避免 Windows mmap 锁导致的 `PermissionError`；修复月初首个候选月份 404 后降级成功却残留伪错误的问题；服务关闭时自动释放离线库句柄，移除 `update_databases()` 末尾多余的 MMDB 重复开关，并将设置/预设/离线库状态磁盘 I/O 移出事件循环。
- **TURN 探测与任务队列并发加固**：修复 `check_relay_target()` TCP 兜底探测缺少超时保护的问题；TURNS 探测改为仅在 TLS 握手成功后标记可达；TCP 中继模式改用 `SOCK_STREAM` 解析并在 UDP 标记节点遭遇 TCP 拒连时返回 `tcp_port_closed`（归入环境类错误，避免误伤生命周期，同时保留对支持 TCP 的 `turn://host:3478` 节点的兼容）；修复 `TaskManager.cancel()` / `run()` 无锁竞态、取消后立刻重提交复用旧 `task_id` 以及终态提交被取消/关闭覆写的问题；`--fast` 与 `watch` 模式自动关闭两阶段测速，避免重复 TLS 握手。
- **接口校验、链接规范化与导出修复**：`normalize_url()` 补全 GitHub Gist 规范化（兼容 20–32 位短链 ID 与 revision SHA，自动忽略 `/revisions`、`/forks`、`/stargazers` 等页面后缀并拒绝用户主页）；`POST /api/sources` 先 `.strip()` 防止带空格/换行的直链被误存为本地文本；`Settings.exit_url` 补齐公网 HTTPS 校验（先经 IDNA/主机名规范化并拦截等价回环与歧义数字主机）；`PUT /api/settings`、`PATCH /api/settings`、`PUT /api/region-latency-presets` 与 `/api/exit-ip` 统一采用流式请求体字节上限（超限立即返回 413），新增 `PATCH /api/settings` 局部更新并发加锁保护（自动忽略 `GET /api/settings` 附带的 `provider_keys`、`offline_geo` 只读字段），并将推荐筛选预设读写也移出事件循环；修复 `template` 导出在 `sensitive=True` 时 `$address` 忽略凭据的问题；统一 `per_region_limit` 在列表与推荐接口中的生效范围。
- **Windows 启动与 CLI 体验优化**：`run.bat` 通过比对 `requirements.txt` SHA256 与 `.venv/.requirements.stamp` 实现依赖未变时离线秒启；服务端启动后原子写入 `.runtime.json` 供 CLI 自动发现回退端口（优先于 `NODEMASTER_PORT` 回退），读取时通过显式 Win64 `HANDLE` 签名校验 `pid` 存活以忽略异常崩溃残留文件；统一 `python -m nodemaster --help` 提示，支持 `--base-url` / `--http-timeout` 写在子命令之后，并新增 `task <id> --cancel` 取消命令。

## 0.3.3 · 2026-12-09

- **方案 A 节点生命周期状态机**：为 `nodes` 表新增 `fail_streak`、`last_fail_counted`、`cooldown_until`、`lifecycle`（`active` / `cooldown` / `quarantined`）及 `has_auth`（仅存储布尔标记，不暴露凭据）；按失败分级计权——环境/代理/DNS 类错误计 `0`（不累计且不受 `watch` 淘汰误伤）、瞬态超时计 `1`、认证/协议/证书类硬错计 `2`（含 TURN 拒连的 `partial` 状态），1 小时内同类失败去重；达到冷却阈值后按 `1x / 2x / 6x` 退避冷却，常规批量测速自动跳过冷却中节点，达到软隔离阈值后自动停用（不软删除）；显式 `only_expired=false`（`--all-items`）可穿透冷却，手动定向检测或检测通过时自动清零失败计数并复活启用；「用筛选结果覆盖节点」默认改为停用（`disable`）并校验跨模式确认令牌防误删。
- **已移出/淘汰节点恢复与物理清除**：新增 `/api/nodes/restore`、`/api/nodes/purge`（需 `confirm=true`，执行前自动备份并按外键顺序清理 `recommendations`、`node_sources`、`results` 与 `nodes`）以及 `/api/sources/{id}/reset-eliminated`；来源刷新与 `refresh` 任务支持 `restore_deleted=true` 重新激活曾移出/已淘汰节点；设置页「存储与维护」和来源页同步提供状态统计、恢复已移出/软隔离节点、强制刷新恢复与彻底物理清除操作。
- **订阅/GitHub 直链超时与来源刷新加固**：巩固独立 `source_timeout`（默认 `15` 秒）、代理模式下先公网 DNS 与逐跳重定向 SSRF 校验再域名 `CONNECT` 复用连接池、4 路并发刷新与 `proxy_error` / `tls_failed` 细分诊断，以及 GitHub 多种 raw/blob/gist 链接规范化与目录/主页拒绝；修复 `PATCH /api/sources/{id}` 空请求体返回 500 的问题（现返回 422）。
- **TURN 直连测速与错误分类完善**：巩固 `cdn_direct_probe` 对 UDP/TCP TURN/STUN 测速的强制直连与 `ProbeProxyError` 错误码透传（`udp_proxy_required` 不再被归为 `network_error` 且不无效重试），以及 HTTPS CDN 仅在 TLS 握手成功后判可达并细分 `tcp_timeout` / `tls_timeout` / `http_timeout`。
- **轻量 CLI 扩展与边界修复**：`python -m nodemaster` 新增 `maintain --restore-deleted` / `--include-quarantined` / `--purge-deleted --confirm` / `--clear-eliminated` 与 `run refresh --restore-deleted`；修复 IPv6 已带方括号地址拼接、非法 URL/端口与非有限 `--http-timeout` 校验、空输出写 0 字节、`ReadTimeout`（退出码 `3`）与 `ConnectError`（退出码 `2`）区分、200 非 JSON 响应报错、`import` 自动回退 GB18030 解码与 `restored`/`excluded` 输出、`export` 冲突参数校验以及 `sources` 空状态兼容。
- **隐藏 Bug 审计与并发安全修复**：修复取消排队任务后立即重提交同载荷导致 worker 抛 `KeyError` 崩溃的问题；活动任务期间执行 `/api/nodes/purge` 返回 `409` 防并发外键冲突，`save_results_batch` 与 `finish_task` 容错忽略已消失节点；`purge_deleted_nodes(ids=..., clear_eliminated=True)` 严格按指定 `ids` 范围清理淘汰标记；修复空/逗号 `region_latency_limits` 及非 CDN 工作区在地区规则下仍严格遵守 `max_latency` 上限。

## 0.3.2 · 2026-12-08

- **双通道代理与测速防失真**：新增 `quality_proxy_url`（专用于 IP 质量查询、远程订阅刷新、DoH 与离线 GeoIP 更新，支持代际引用计数租约热切换）与 `cdn_direct_probe`（默认开启，CDN / TURN / STUN 测速强制直连并忽略系统代理环境变量）；默认延迟口径切为 `ttfb`，默认 TURN 中继模式切为 `tcp`（目标 `1.1.1.1:80`）；总览页与节点页新增代理/TUN 失真提醒横幅。
- **修复远程来源/GitHub 直链批量超时**：新增独立 `source_timeout`（默认 `15` 秒，与单节点 `request_timeout` 解耦）；通过代理刷新来源时先完成公网 DNS 与逐跳重定向 SSRF 校验，再使用域名 `CONNECT` 并复用 TLS keep-alive 连接池；支持 4 路并发刷新来源与 `proxy_error`/`tls_failed` 诊断细分；增强 GitHub 链接规范化（兼容 `www.github.com`、`raw.github.com`、`refs/heads/...`、`?raw=true` 剥离，明确拒绝目录/仓库主页链接，前端自动识别无后缀 raw/blob/gist 与 `.list`/`.ips`/`.cidr`）。
- **修复系统代理下 TURN 批量失败与误判**：`open_udp_probe()` 支持 `force_direct`；`classify()` 正确透传 `ProbeProxyError` 错误码（不再将 `udp_proxy_required` 吞为 `network_error`）并避免无效重试；HTTPS CDN 仅在 `start_tls()` 成功后记为可达，TCP 通但 TLS 超时改为 `failed` 并细分 `tcp_timeout` / `tls_timeout` / `http_timeout`；快速测速不再强行压缩 `connect_timeout` / `request_timeout`；预检流式写入失败进度避免进度条卡在 `0/N`。
- **IP 质量与 TURN DoH 稳定性**：质量查询增加每服务 `Semaphore(2)` 与独立 `quality_timeout`（默认 `10` 秒），冷却触发及正常响应后重置连续超时计数，离线 MMDB 缓存不再将全量在线失败掩盖为 `partial`；TURN DoH 增加 120 秒缓存、单飞去重与主备 DNS 超时预算分配，隔离 `198.18.0.0/15` Fake-IP；支持自定义 Cloudflare Worker 域名提取 `cf-ray` 并补齐 `AKL`/`AKX`/`BOG`/`DXB`/`FUK`/`HAN`/`IST`/`SCL`/`TLL` 机房映射。
- **精简与数据维护**：移除未使用的 `element-plus` / `axios` 前端依赖、4 个未用后端接口及 7 种不可测速代理协议、`clash` 导出与 `other` 工作区，聚焦 EdgeTunnel（CDN + TURN/STUN）；新增自动备份修剪（默认保留 `3` 份）与历史清理（默认 `30` 天，12 小时定时任务 + `/api/maintenance/status` & `/api/maintenance/cleanup`）。
- **新增轻量命令行接口（CLI）**：支持 `python -m nodemaster {status|sources|run|task|recommend|export|import|maintain}`（通过本机 HTTP API 调度并强制 `trust_env=False`，便于定时脚本与自动化集成）。
- **界面与细节修复**：修复工具栏对齐、节点管理默认展开高级筛选、`database_first` 辅助地区展示、详情页历史结束日期 UTC+8 边界、任务告警列表折叠、批量标签追加上限保护及旧库 `update_policy="mark"` 兼容迁移。

## 0.3.1 · 2026-12-02

- 优化 TURN 主筛选栏，将验证模式、应用与重置操作放到常用位置；应用筛选时保存条件，导航返回节点管理时保留上次工作区。
- 修复手选节点批量检测和 IP 质量任务的请求结构，避免提交后返回 422；未选择节点时阻止创建空任务。
- IP 质量查询遵循配置的连接与请求超时，复用查询连接并隔离来源下载连接；服务连续超时后短暂冷却，补充冷却提示与显式强制刷新缓存选项。
- 增强 DoH 容错：A 与 AAAA 查询独立处理，单个查询失败或返回非公网地址时仍可使用另一查询中的有效公网地址。
- 修复 `/api/ip-quality/usage` 返回服务密钥的问题，配置状态仅返回布尔值，避免泄露凭据。
- 修正中继模式与状态筛选、域名节点质量统计、保留列表快照与备份锁顺序及任务去重；完善任务范围说明与 Windows 启动脚本相关处理。

## 0.3.0 · 2026-12-02

- 新增地区归类优先级，可选择实测 CDN 边缘机房或离线/在线 IP 数据库地区作为主地区；列表标明地区来源并展示不同的辅助地区。新导入和测速节点会尝试用本机 DB-IP Lite MMDB 回填地区，切换优先级无需重新查询第三方服务。
- 拆分 TCP、TLS 与 HTTP TTFB 延迟明细，支持用 TCP 或 TTFB 作为筛选和评分使用的延迟口径。下载测速改为限时流式读取，字节上限提高至 10 MiB，并可独立设置下载并发。
- 批量 CDN 测速默认采用两阶段流程：先以 CDN 并发完成连通与延迟初筛，再以独立下载并发测试通过的候选节点；设置页新增极速初筛、常规平衡和精准测速预设及下载档位。单节点测速保留原有流程。
- 将 SQLite 写事务串行化并延长忙等待时间，将异步任务中的数据库操作移出事件循环；轻量交互任务与批量及计划任务分通道执行，降低长时间批量任务对交互的阻塞。定时计划改用运行系统的本地时区。
- 重整节点管理高级筛选布局，增加重置筛选和地区过滤空状态操作；地区规则只限制已列出的国家，未列出的国家仍遵循通用最大延迟条件。
- 新增配置与测速行为兼容旧配置：缺少的新字段使用默认值，既有 SQLite 数据和筛选配置文件可继续使用。建议升级后检查测速预设、地区来源和定时计划的本地时间。

## 0.2.5 · 2026-12-01

- 修复地区延迟规则对中文标点、空格和 UK → GB 别名的兼容，并在空结果时显示按地区延迟上限过滤的统计与最低实测延迟。
- 新增 DB-IP Lite MMDB 离线国家与 ASN 查询、缺库降级、并发质量查询去重和设置页一键更新；CDN 地区明确区分实测边缘机房与 IP 归属地。
- 精简 CDN 页面筛选，移除 CDN 的 IP 类型下拉，保留 TURN / STUN 的 IP 类型与质量展示；新增国家代码自查表和常用规则预设。

## 0.2.4 · 2026-12-01

- 修复 TURN-TCP 将 Clash Fake-IP / 非公网 DNS 答案写入 XOR-PEER-ADDRESS 导致批量 Connect 超时的问题。代理环境及受污染解析改用公网 DoH，并展示实际目标 IP、解析来源和警告；保留无需 DNS 的 `1.1.1.1:80` 预设。
- TCP 中继逐步记录 Allocate、CreatePermission、Connect、ConnectionBind 的响应、STUN 错误码与原因；Connect 遵循目标等待上限，IPv4 目标优先匹配默认分配族。覆盖 438 nonce 刷新、独立数据连接、半包/粘包及带认证的错误响应。
- TLS 端口发送真实 ClientHello，收到有效 ServerHello 即确认目标可达，避免等待完整证书握手或误发明文 HTTP。
- 恢复 `SIN → SG / 新加坡` 映射；启动时回填历史 JSON null、空字符串及未知国家，统一地区筛选、分组、导出与中文显示（`新加坡 (SIN)`）。
- 手动批量 IP 质量查询始终执行已启用服务，不受 CDN 自动测速跳过开关影响。任务显示处理数、地区更新数、本地缓存、接口次数、各服务状态及 DNS 失败；全部失败时标为失败，保留具体错误。
- 新增后端回归测试和使用 Node.js 自带测试工具执行的前端地区与诊断文案测试。真实 TURN 链路验证和发布核验见 `docs/verification-v0.2.4.md`。

## 0.2.3 · 2026-12-01

- 补全 Cloudflare 常见边缘机房代码到国家和中文城市的映射，历史测速结果启动时自动回填地区，地区延迟上限会正确筛掉超时节点。
- CDN 关闭第三方 IP 质量查询时继续使用 CF-Ray 边缘地区，并对未识别边缘回退到本地 DB-IP 地区数据。
- 过滤 `*.list.updated.at` 这类订阅更新时间占位域名，避免导入和测速。
- 修复节点管理搜索框焦点边框穿模、多选下拉勾选抖动和按钮宽度变化，收拢高级筛选并保留筛选配置持久化。

## 0.2.2 · 2026-11-30

- CDN 优选节点默认不查询第三方 IP 质量服务。测速识别到 Cloudflare 边缘机房时直接使用边缘地区信息，TURN 质量查询保持开启，并保留单节点手动查询和可选的 CDN 第三方查询。
- 新增 TURN-TCP（RFC 6062）验证，检查 TCP Allocate、CreatePermission、Connect、ConnectionBind 和中继目标响应，并区分协议拒绝原因与实际出口 IP。
- 新增按国家或地区配置 CDN 延迟上限，提供华南/广西推荐预设，并将地区过滤、每地区评分择优、分页、统计、导出与候选推荐统一处理。
- UDP 原样回显超时后检查目标端口的 TCP 连通性，并给出 TCP 业务端口诊断提示。
- 外部测速连接遵循本机 HTTP/SOCKS 代理设置，回环与 localhost 按 NO_PROXY 直连。

## 0.2.1 · 2026-11-30

- 批量测速和批量检测创建成功后自动打开「检测任务」，定位新任务的进度和结果。
- 「节点管理 → TURN / STUN」自动保留筛选条件。「工作台 → 候选推荐」按 CDN、TURN 中继、TURN / STUN 服务独立保存筛选配置。
- 候选推荐新增每地区择优数量。应用筛选和排序后，各地区保留前 N 条，数量不足时全部保留。地区缺失与未知共用一个分组，计数、分页、导出和复制统一使用择优结果。
- 直链来源支持本机代理的 Fake-IP DNS 环境，继续校验公网目标和 TLS 证书。「导入节点」新增批量直链入口提示。
- 批量解析加强纯 IP、带端口和备注的 IPv4/IPv6、混合节点文本以及 CSV 字段的识别。
- TURN 完整中继测试支持在同一次分配中重试回显，并兼容 ChannelData 与 Send/Data Indication。只有收到来自预期端点的有效回包才记为通过。
