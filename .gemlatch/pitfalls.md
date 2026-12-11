# NodeMaster Android Port Pitfalls (L1 Project)

- [2026-12 | Chaquopy 17.2.0] `requirements.txt` 中 `cryptography>=45,<50` 在 `chaquo.com/pypi-13.1` 仅提供 `42.0.8`（`cp313-android_24_arm64_v8a` `-1` 重编版），`pydantic>=2.10,<3` 依赖的 `pydantic-core` 在 Chaquopy 与 PyPI 均无 Android wheel → Android 侧需独立 `android/requirements-android.txt`（`fastapi<0.115` + `pydantic<2` + `cryptography==42.0.8` + `tzdata`）并在 `nodemaster/` 增加 Pydantic v1/v2 双兼容层，保持桌面 `requirements.txt` 零改动。
- [2026-12 | Windows Gradle/SDK] 本地网络直连 `dl.google.com` 触发 TLS handshake EOF，且 PS 5.1 `Set-Content -Encoding UTF8` 会写 BOM 破坏 Gradle init 脚本 → 通过腾讯镜像安装 Android SDK、在 `D:\AndroidToolchain\gradle-home\init.d\mirrors.gradle` 用无 BOM UTF-8 配置阿里云 Maven 镜像，并显式指定 `buildToolsVersion = "35.0.0"`。
- [2026-12 | Android Service Lifecycle] `NodeMasterService` 停止后若立刻重建新 Service 实例，实例级 `worker` 会导致旧停服任务与新启动并发竞态，造成端口/token 错配或旧停服杀掉新后端 → 必须使用进程级单例串行执行器 + 会话 ID 绑定停服，并维持 `Stopping` 状态直到停服完成。
- [2026-12 | Uvicorn Shutdown] `android_entry.stop_server()` 若在确认线程退出前清空全局引用且未设置 `timeout_graceful_shutdown`，未完成请求会导致线程超时残留并失去管理引用、引发双后端并发写同一数据目录 → 必须显式配置 `timeout_graceful_shutdown`、仅在 `not thread.is_alive()` 时清理引用并返回 `bool`，残留时阻止重复启动。

- [2026-12 | Vue/CSS Dialog 溢出] `.stack { display: grid; }` 未显式声明 `grid-template-columns: minmax(0, 1fr); min-width: 0;` 且 `<dialog>` 外层 `overflow: hidden` 时，内部 `.table-wrap > table` 会撑宽整个 `.dialog-body` 裁切顶部 Tab/按钮，同时 `documentElement.scrollWidth` 仍等于视口宽度导致漏检 → `.stack` 须显式设置 `minmax(0, 1fr)` 与 `min-width: 0`，`.dialog-body` 设 `overflow-x: hidden`，且移动端自动化须校验 `.dialog-body.scrollWidth <= clientWidth` 及子卡片边界。
