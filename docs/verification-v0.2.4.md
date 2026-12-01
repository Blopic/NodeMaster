# v0.2.4 修复与发布核验

核验日期：2026-12-01（UTC+8）。代码、测试、构建和 Git 操作均在原目录 D:\vscode\NodeMaster 完成，未复制仓库。

## 1. TURN-TCP 根因与修复

### 原始问题证据

| 域名 | 本机系统 DNS 实际结果 |
| --- | --- |
| cp.cloudflare.com | 198.18.4.209 |
| www.gstatic.com | 198.18.0.11 |

两者均为 198.18.0.0/15 内的 Fake-IP。对现有运行数据库只读检查发现，旧失败采样保存了 relay_peer=["198.18.0.11",80]、error="tcp_connect_peer_timeout"，没有 STUN 错误码。旧实现直接将 getaddrinfo() 答案写入 CreatePermission / Connect 的 XOR-PEER-ADDRESS，因此远程 TURN 连接的不是目标的真实公网 IP。单纯把响应等待提高到 8 秒不能修复地址污染。

修复后拒绝非公网字面地址并检查所有本地 DNS 答案；Fake-IP、内网、回环、保留地址或代理环境下使用公网 DoH，再次校验公网性。DoH 请求遵循代理环境变量。优先选择 IPv4；IPv6-only 目标的 Allocate 显式请求对应地址族。解析失败不会退回 Fake-IP。节点详情、任务事件及本机目标验证均保留实际地址和解析来源；本机验证失败时也保留地址证据。

代码核验确认：原实现已使用 readexactly(20) 再读取完整 STUN payload，并已在独立数据连接上进行带认证的 ConnectionBind。此次保留这些结构，新增分帧、认证和 nonce 重试回归，未把它们错误归因为此次批量超时的主因。

### 真实公网 TURN 测试

通过本机 http://127.0.0.1:7897 代理运行真实服务/API 测试；本机服务用 NO_PROXY=127.0.0.1,localhost 直连。每项均完成 Allocate → CreatePermission → Connect → 独立 TCP 数据连接上的 ConnectionBind → 目标探测。请求/目标等待均为 8 秒。

| TURN 节点（TCP 3478） | 目标 | 实际 XOR-PEER 地址 | 目标响应 | 结果 |
| --- | --- | --- | --- | --- |
| 86.28.160.240 | 1.1.1.1:80 | 1.1.1.1:80 | HTTP 301 | 通过 |
| 54.254.144.244 | 1.1.1.1:80 | 1.1.1.1:80 | HTTP 301 | 通过 |
| 86.28.160.240 | cp.cloudflare.com:80 | 104.16.132.229:80 | HTTP 204 | 通过 |
| 54.254.144.244 | cp.cloudflare.com:80 | 104.16.132.229:80 | HTTP 204 | 通过 |
| 86.28.160.240 | www.gstatic.com:80 | 142.251.150.120:80 | HTTP 404 | 通过 |
| 54.254.144.244 | www.gstatic.com:80 | 142.251.157.120:80 | HTTP 404 | 通过 |
| 86.28.160.240 | cp.cloudflare.com:443 | 104.16.132.229:443 | TLS ServerHello | 通过 |
| 54.254.144.244 | cp.cloudflare.com:443 | 104.16.133.229:443 | TLS ServerHello | 通过 |

HTTP 404 为有效的 HTTP 协议响应，可以证明 TCP 中继目标可达；这里没有将它声称为 HTTP 业务成功。TLS 端口实际发送 ClientHello，按 TLS record / handshake 重组收到有效 ServerHello 后确认可达，不要求完成证书握手。

对应应用逐步日志中的部分事务 ID：

| 节点与目标 | Connect transaction ID | ConnectionBind transaction ID |
| --- | --- | --- |
| 86.28.160.240 → 1.1.1.1:80 | a1b6b46528de20f52ff6bd86 | 500e4b4408b213f512da1f71 |
| 86.28.160.240 → cp.cloudflare.com:80 | 537cefe1a9092ca403c7dcd0 | d47566cf61448a6deef5958e |
| 86.28.160.240 → www.gstatic.com:80 | f9aeebe3ecc346b73e94bd4b | 994d1ef5b9a6be880d9ddba8 |
| 86.28.160.240 → cp.cloudflare.com:443 | 92e7ed3c81c779b00d1bba54 | 1b11e5d8adc16bda915c39d6 |

以上是真实响应的应用层解码日志，未制作网络抓包文件。这些真实节点未返回 403/447，不能据此声称服务器禁用了 RFC 6062。403、440、447、508 的错误码/reason 保留，以及 Connect/ConnectionBind 的 438 nonce 刷新，均由本地协议 mock 验证。真实服务此轮 8/8 通过，不能保证其他公共节点或未来网络始终可用。

额外环境观察：早期一次 gstatic DoH 请求超时，明确记录为 relay_peer_dns_failed，没有归入 Connect 超时；8 秒解析等待下的后续真实测试通过。本机直接经代理访问 cp.cloudflare.com:80 曾被对端关闭，返回 protocol_error，页面显示实际公网 IP、DoH 来源及 Fake-IP 警告；这与经远程 TURN 获得 HTTP 204 是不同路径，未混淆为同一测试。

## 2. SIN 显示与历史回填

- EDGE_CITIES 漏掉了 SIN；恢复 SIN → SG / 新加坡。
- 旧回填条件 json_type(...country) IS NULL 不匹配 JSON null，也未覆盖空串和 UNKNOWN。现统一处理缺失、JSON null、空白及未知值，机房码先 trim/upper，并从历史成功采样补取。
- 列表、筛选、分组与导出使用修复后的有效国家代码；地区文案避免重复国家/城市，显示“新加坡 (SIN)”。
- 现有用户数据库只读检查发现 320 条 SIN / country JSON null 记录；未直接写入用户运行数据。兼容回填会在新版服务正常启动时执行。
- 专用 QA 数据中构造同类历史记录后启动服务，172.67.70.92:443、172.64.91.69:443 均显示“新加坡 (SIN)”，地区汇总为 SG 两条，SG 筛选可查到。
- 实测另发现上游可能把 Australia 放在 country 字段。规范化和历史数据库读取均只接受两位 ASCII 国家代码，防止将国家全名作为分组代码。

## 3. 手动 IP 质量查询

独立质量任务此前沿用自动测速的 CDN 跳过条件，且未传 manual=True，导致已知 CDN 边缘节点被排除，total/done 为 0 却显示已完成。现独立手动任务与单行手动查询均执行已启用服务，自动测速仍遵循原开关。

任务详情记录 processed、updated、cached、calls 和各接口警告；解析失败计入进度；全部失败或没有可查公网地址时标为失败。Fake-IP 回退 DoH 失败会返回可捕获的 DNS 错误，单节点返回 422，不再导致 HTTP 500 或批量任务 ExceptionGroup。updated 仅统计本次成功返回有效国家的查询，旧缓存加失败请求不会误计。

真实浏览器操作：节点管理 → CDN / 优选节点 → 查询 IP 质量 → 取消“仅更新过期或缺少的结果” → 加入队列；自动 CDN 第三方查询开关保持关闭。

| 指标 | 真实结果 |
| --- | --- |
| 处理地址 | 3 |
| 本次成功更新地区 | 3 |
| 本地缓存计数 | 0 |
| 外部请求 | 7 |
| IPWhois | 3 个地址均通过，写入新地区 |
| DB-IP | HTTP 200 但 JSON 为 OVER_QUERY_LIMIT，如实标为 rate_limited |
| ipapi.is | TLS 握手失败，如实标为 tls_failed |

1.1.1.1 的真实 IPWhois 响应落库为 AU / Queensland / Brisbane；两条 Cloudflare IP 的数据库地区为 US / California / San Francisco，列表仍优先展示其已测边缘“新加坡 (SIN)”，节点详情保留两种来源。单行手动查询也实际执行并返回地区。另一次全部接口失败的批量实测正确显示 failed、updated=0，并逐项列出原因。

DB-IP 使用项目现有的在线 HTTP 查询与本机缓存，此版本没有新增离线 DB-IP 数据库文件，也不把在线查询称为离线查询。接口配额和代理路径异常仍取决于外部环境。

## 4. 自动化与页面验证

最终代码上的验证命令和结果：

| 验证 | 结果 |
| --- | --- |
| .venv\Scripts\python.exe -m pytest -q | 159 passed，0 failed，0 skipped，1 warning（19.95 秒） |
| npm.cmd --prefix frontend run test | 2 passed，0 failed，0 skipped |
| npm.cmd --prefix frontend run typecheck | 通过；最终 build 也包含 TypeScript 检查 |
| npm.cmd --prefix frontend run build | 通过，1754 modules，生成最新前端静态产物 |
| 本机真实 API + 公网 TURN | 最终矩阵 8/8 通过 |
| Edge 浏览器，1440×1000 | SIN、批量/单行质量、任务统计/警告、ConnectionBind/TLS 事件、目标真实 IP 均验证；控制台应用错误 0 |

pytest 临时目录通过 PYTEST_ADDOPTS=--basetemp=release/pytest-v024-release 指定在工程内，命令仍为上表完整后端测试。唯一 warning 为已有 Starlette TestClient 对 httpx 的弃用提示。未将 mock 测试称为真实外部服务测试；未覆盖其他浏览器和移动端。

测试服务使用 127.0.0.1:18765 和独立的 release/qa-runtime，没有停止或写入用户原有实例。测试完成后停止专用实例并清理此次临时运行数据。发布包保留源码、文档和已构建前端，排除 .venv、node_modules、runtime、Git 数据及测试临时文件；随包提供 SHA256。
