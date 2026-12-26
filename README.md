<div align="center">

# NodeMaster

**本地运行的网络节点管理与实测工作台**

CDN 优选 IP · TURN / STUN 中继探测 · 离线归属地与多源 IP 质量 · 节点生命周期与 Gist 活跃保护

<p>
  <a href="https://github.com/Blopic/NodeMaster/releases/latest">
    <img src="https://img.shields.io/github/v/release/Blopic/NodeMaster?style=flat-square&color=4f46e5&label=Release" alt="Latest Release" />
  </a>
  <img src="https://img.shields.io/badge/Platform-Windows%20%7C%20Android-334155?style=flat-square" alt="Platform Windows and Android" />
  <img src="https://img.shields.io/badge/Backend-Python%203.11%2B%20%C2%B7%20FastAPI%20%C2%B7%20SQLite-0f766e?style=flat-square" alt="Backend Stack" />
  <img src="https://img.shields.io/badge/Frontend-Vue%203%20%C2%B7%20Strict%20CSP-1e293b?style=flat-square" alt="Frontend Stack" />
  <a href="LICENSE">
    <img src="https://img.shields.io/github/license/Blopic/NodeMaster?style=flat-square&color=475569" alt="MIT License" />
  </a>
</p>

<p>
  <a href="#快速安装">快速安装</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#双端体验">双端体验</a> ·
  <a href="#使用说明">使用说明</a> ·
  <a href="#轻量命令行工具cli">CLI 工具</a> ·
  <a href="#配置备份与测试">配置与测试</a> ·
  <a href="CHANGELOG.md">更新日志</a>
</p>

<br />

<img src="docs/assets/nodemaster-preview.gif" alt="NodeMaster 功能演示预览" width="100%" />

<p>
  <sub>
    🎬 v0.3.8 演示视频（1080p，有声）：
    <a href="https://github.com/Blopic/NodeMaster/releases/download/v0.3.8/NodeMaster-v0.3.8-promo-1080p.mp4">
      下载 / 观看 NodeMaster-v0.3.8-promo-1080p.mp4
    </a>
  </sub>
</p>

</div>

---

## 核心能力

NodeMaster 面向 **EdgeTunnel / CDN 优选节点** 与 **TURN / STUN 中继节点** 的本地全流程管理与实测，所有节点、配置与历史检测记录均保存在本地 SQLite 数据库中，无云端依赖。

| 模块 | 能力亮点 |
| --- | --- |
| **多格式导入与订阅追踪** | 支持 TXT / CSV / JSON / YAML / CIDR / 常见 URI 与 CheckTurn CSV，支持批量导入 GitHub / Gist 直链及 Cloudflare 官方网段抽样。 |
| **两阶段测速与中继实测** | CDN 拆分 TCP / TLS / TTFB 耗时，默认高并发初筛 + 独立下载并发降低带宽争抢；支持 TURN Binding/Allocate、UDP 回显与 **RFC 6062 TURN-TCP** 真实中继验证。 |
| **离线归属与 IP 质量交叉** | 内置离线 **DB-IP Lite MMDB** 国家/ASN 查询，支持 CF-Ray 边缘机房与 IP 归属双口径切换；交叉展示家宽、商宽、托管、移动与风险参考分。 |
| **地区择优与多格式导出** | 按国家分别配置延迟上限（如 `HK:100, TW:120, SG:140`）与每地区择优数量；支持 TXT / CSV / JSON / YAML / 自定义模板及「优选 IP + TURN 中继」配对导出。 |
| **生命周期与 Gist 保护池** | 失败按环境 / 瞬态 / 硬错分级计权，自动退避冷却与软隔离；支持保留覆盖预览确认令牌与 `POST /api/nodes/gist-active` 原子保护在役 Gist 节点。 |
| **直连防失真与双端本地运行** | 测速默认直连防代理/TUN 失真，订阅与质量查询支持独立 `quality_proxy_url`；提供统一响应式 UI、三态主题与 **Windows / Android** 双端本地运行。 |

---

## 快速安装

> **v0.4.0 升级提示**：支持编辑节点、批量修改标签和备注，重启后按上次运行时间恢复间隔计划。首次启动会升级数据库，请先备份；Android 沿用 Debug 签名（versionCode 6）。详见[更新日志](CHANGELOG.md)。

前往 [**GitHub Releases**](https://github.com/Blopic/NodeMaster/releases/latest) 获取最新双端发布包：

| 平台 | 发布包 | 说明 |
| --- | --- | --- |
| **Windows 10 / 11** | `NodeMaster-v0.4.0-windows.zip` | 预置已构建前端静态页，解压双击 `run.bat` 即用 |
| **Android (arm64-v8a)** | `NodeMaster-v0.4.0-android-debug.apk` | 内置 Chaquopy Python 3.13 运行时，本机离线独立运行 |
| **往期演示 (v0.3.8)** | `NodeMaster-v0.3.8-promo-1080p.mp4` | 完整功能与双端交互演示视频（含配音） |

### Windows 10 / 11

1. 解压 [GitHub Releases](https://github.com/Blopic/NodeMaster/releases/latest) 中的 Windows ZIP；安装 **Python 3.11 或更新版本**（安装时勾选加入 PATH）。发布包已内置构建好的前端页面，从源码自行构建时需另装 Node.js 22+。
2. 双击 `run.bat`。脚本优先复用已有的 `.venv`；首次启动按 `py -3.11` → `py -3` → PATH `python` 的顺序选择首个 ≥ 3.11 的解释器创建虚拟环境并安装依赖（首次安装依赖需联网）。
3. 浏览器打开启动窗口打印的本机地址，默认 <http://127.0.0.1:8765>（若端口被占用以窗口实际打印为准）。开启代理时建议将 `127.0.0.1` 与 `localhost` 加入系统/浏览器代理例外，详见[故障排查](docs/troubleshooting.md)。
4. 在同一目录双击 `stop.bat`（或终端运行）即可安全停止同一数据目录下的实例；若自定义了 `NODEMASTER_DATA_DIR`，停止时保持相同环境变量。也可在启动窗口按 `Ctrl+C` 并输入 `Y`。

### Android 移植版

- 在 [GitHub Releases](https://github.com/Blopic/NodeMaster/releases/latest) 下载 `NodeMaster-v0.4.0-android-debug.apk` 直接安装（`arm64-v8a`，Android 7.0+ / API 24+）。
- 应用内置完整 FastAPI + SQLite + Vue 3 前端，通过本地回环与随机认证 Cookie 隔离访问，支持通知栏前台服务保活与一键导出脱敏排错日志。
- 若手机开启 VPN / 代理，建议将 NodeMaster 加入分应用绕过/直连以确保测速准确；境外订阅与 IP 质量查询可在「设置」中配置本地代理地址。
- Android 移植源码与构建签名说明位于本仓库 [`android`](https://github.com/Blopic/NodeMaster/tree/android) 分支（参见 [`docs/android-build.md`](https://github.com/Blopic/NodeMaster/blob/android/docs/android-build.md)）。

---

## 双端体验

桌面端与移动端共享统一响应式工作台，支持「跟随系统 / 浅色 / 深色」三态主题与严格 `style-src 'self'` CSP 安全策略：

<div align="center">
  <img src="docs/assets/dual-devices-preview.png" alt="NodeMaster Windows 与 Android 双端界面预览" width="100%" />
</div>

---

## 使用说明

<details open>
<summary><strong>1. 节点导入与远程来源</strong></summary>

- 节点导入接受 **TXT、CSV、JSON、YAML 和常见 URI**。CDN 文本可混用 IP 与域名，每行可附端口和名称（如 `example.com:443#示例节点`）。普通清单保留所有有效记录，单次上限 2 MiB；Cloudflare 官方网段与自定义 CIDR 按设置抽样。
- 在「来源与订阅 → 批量导入直链」每行填一个 HTTPS 文件地址，也可上传 UTF-8 TXT 地址列表；CDN 候选请选择「优选 IP 来源」。系统会为每条有效直链建立来源并展示读取计数与诊断错误。
- 支持直接粘贴 GitHub / Gist 页面链接（自动规范化为 raw 地址）。CheckTurn 等带「中继」列的 CSV 会按 TURN / STUN 节点导入，出口 IP、国家、带宽等元数据自动写入备注。

</details>

<details>
<summary><strong>2. 测速引擎与 TURN / STUN 探测</strong></summary>

- 点击节点名称进入详情，选择「编辑节点」修改连接信息；勾选多个节点后可批量维护标签和备注。更换端点会清除原检测结果；Gist 保护中的节点请先更新发布清单，或直接新增节点。
- 节点查询与导入默认只读不主动发包。可点单行「测速」，或在「批量测速」中选择已勾选、全部筛选结果（含跨页）或所有节点；任务排队后自动跳转至「检测任务」详情页。快速测速采用单次采样、较短超时与最多 64 KiB 下载量；完整采样请选择「按设置测速」。
- **CDN 测速**：按候选 IP 直连建链，使用设置中的域名、SNI、Host 与路径。延迟口径支持切换 TCP 建连或 HTTP 首字节（TTFB），测速明细同时保留 TCP / TLS / TTFB 耗时。批量测速默认启用两阶段流程（先高并发连通与延迟初筛，再独立低并发下载测速），提供「极速初筛 / 常规平衡 / 精准测速」预设，下载上限支持至 10 MiB。
- **TURN / STUN 探测**：「TURN 服务测试」验证 Binding 与 Allocate；「TURN 代理中继测试」支持 **TURN-TCP（RFC 6062）** 及 UDP 通道收发验证（可选 Cloudflare STUN 或自定义 UDP 回显目标）。
- **防失真双通道**：测速默认强制直连并忽略系统代理环境变量；远程订阅拉取、IP 质量查询、DoH 与离线 GeoIP 更新可在「设置」中配置专用代理地址（`quality_proxy_url`）。

</details>

<details>
<summary><strong>3. 离线归属、IP 质量与候选推荐</strong></summary>

- IP 质量查询参照 [IPQuality](https://github.com/xykt/IPQuality) 的多来源交叉展示方式。离线 **DB-IP Lite MMDB** 优先提供国家和 ASN 信息（可在「设置 → IP 质量与出口」一键下载/更新）；需要风险或用途数据时可启用多源在线查询并由 IPWhois 补查缺失地区。
- 默认地区归类优先采用测速得到的 CDN 边缘机房（`CF-Ray`），可在「设置 → 测速调度与地区口径」切换为 IP 归属库优先；列表与详情同时保留主来源与辅助来源。
- 家宽、商宽、教育网、托管、移动等网络类型取自用途数据（TURN/STUN 缺省时默认由 IPQuery 补查，可配置 ipapi.is / IPinfo / AbuseIPDB 细分；Cloudflare 边缘机房自动识别 CDN 类型）。
- 「工作台 → 候选推荐」分别维护 CDN、TURN 中继与 TURN / STUN 服务榜单，独立持久化地区、性能门槛与每地区择优数量；支持按自定义权重综合评分（稳定性、下载速度、延迟、IP 质量）。
- 地区延迟上限支持按国家分别设置（例如 `HK:100, TW:120, SG:140, JP:160, KR:160`），仅限制所列国家，未列国家仍受通用最大延迟约束；输入区提供国家代码速查与个人预设保存。每地区择优在筛选排序后生效（填 `0` 或留空不限），筛选计数、分页、导出与复制遵循同一结果集。

</details>

<details>
<summary><strong>4. 节点生命周期、覆盖保留与 Gist 活跃保护</strong></summary>

- **定时计划与直链变更检测**：应用运行期间按本机时区执行固定间隔或 Cron 计划（重启自动恢复计划，中断任务自动标记）。「直链变更检测」会在来源变动时合并新旧清单测速并按设置淘汰最差节点，淘汰节点在后续同源刷新中自动跳过。
- **用筛选结果覆盖节点**：预览并生成确认令牌后保留当前分类全部匹配节点，默认仅停用未命中节点（可选移出），执行前自动备份数据库。
- **Gist 活跃保护池（`POST /api/nodes/gist-active`）**：支持按发布 `scope` 原子登记在役节点；在 `retain(mode="disable")` 覆盖停用时自动保护在役节点免被误停，并配合 `restore_retained` 与任务参数 `retest_retained` 实现保留池定向复测与发布后恢复。
- **分级失败与恢复维护**：连续失败按环境（0）/ 瞬态（1）/ 硬错（2）计权并 1 小时去重，超阈值后依次进入指数退避冷却与软隔离停用；可在「设置 → 存储与维护」或「来源与订阅 → 强制刷新（含恢复）」一键恢复，亦支持二次确认彻底物理清除已移出节点。

</details>

<details>
<summary><strong>5. 导出格式与配对模板</strong></summary>

- 节点管理与工作台榜单均支持按当前排序批量导出与复制，支持单行快捷复制地址。
- TXT 支持自定义注释变量（如 `$country · $ip_type_label · $latency_ms ms`）；自定义模板支持 `$address` 输出含协议与端口的地址；CSV / JSON / YAML 附带检测状态、地区与 IP 类型，默认省略敏感认证凭据。
- TURN 完整中继任务或 TURN 中继榜单支持「**优选 IP + TURN 中继**」配对导出，填写优选地址与注释即可生成如 `192.0.2.10:8443#HK转巴拉圭家宽1$turn://198.51.100.20:3478` 格式条目。

</details>

---

## 轻量命令行工具（CLI）

服务运行期间，可在项目根目录直接通过 CLI 调度本机 HTTP API（自动忽略系统代理环境变量），方便接入定时任务或外部同步脚本：

```powershell
.\.venv\Scripts\python.exe -m nodemaster {status|sources|run|task|recommend|export|import|maintain} --help
```

---

## 配置、备份与测试

- **环境变量**：将 `.env.example` 复制为 `.env`，可配置端口（`NODEMASTER_PORT`）、数据目录（`NODEMASTER_DATA_DIR`）及启动行为。
- **平滑迁移与备份**：数据库在启动时自动初始化与增量迁移，既有筛选配置（`node-filters.json`）与历史库可由新版本读取。不要用旧程序打开已升级的数据库。备份或迁移前请先停止服务，完整复制 `runtime/` 目录（或实际数据目录），务必同时保留 SQLite 数据库与 `local.key`。
- **本地开发与测试**（PowerShell）：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
```

协议测试使用本机回环服务，第三方 API 测试均采用模拟响应。

---

## 相关文档与开源协议

- 架构设计与接口说明：[docs/architecture.md](docs/architecture.md)
- 常见问题与代理配置：[docs/troubleshooting.md](docs/troubleshooting.md)
- 版本演进与更新日志：[CHANGELOG.md](CHANGELOG.md)
- 开源协议：本项目基于 [MIT License](LICENSE) 开源。
- 离线数据署名：可选下载的离线 IP 归属地数据库来自 [DB-IP Lite](https://db-ip.com)（CC BY 4.0）。
