# NodeMaster Android APK 构建与签名说明

本文档说明如何在单仓库内构建可分发的 `arm64-v8a` NodeMaster Android APK（基于 Chaquopy 17.2.0 + Python 3.13 + Android API 35）。

## 1. 环境要求

- **JDK**: 17（例如 Eclipse Temurin 17）
- **Android SDK**: `platforms;android-35`、`build-tools;35.0.0`、`platform-tools`
- **Python**: `3.13.x`（供 Chaquopy `buildPython` 解析依赖）
- **Node.js**: `>= 20`（用于构建前端静态资源至 `nodemaster/static/`）

在 `android/local.properties`（已被 `.gitignore` 忽略）中指定本机 SDK 与 Python 3.13 路径：

```properties
sdk.dir=D\:\\AndroidToolchain\\android-sdk
chaquopy.buildPython=D\:\\AndroidToolchain\\python313\\python.exe
```

也可通过环境变量 `ANDROID_HOME` 与 `CHAQUOPY_BUILD_PYTHON` 传入。

## 2. 构建前端静态资源

每次修改 `frontend/src/` 后，先重建输出到 `nodemaster/static/`（切勿直接修改 `nodemaster/static/assets/` 压缩产物）：

```powershell
cd frontend
npm ci
npm test
npm run build
```

## 3. 构建 Debug APK（开发/真机自测）

```powershell
cd android
.\gradlew.bat :app:assembleDebug
```

产物路径：`android/app/build/outputs/apk/debug/app-debug.apk`

## 4. 配置正式签名并构建 Release APK（对外分发必做）

为避免使用 Debug 签名导致后续升级无法覆盖安装或丢失本地数据库，请使用独立 `.jks` 正式密钥库签名：

### 4.1 生成签名密钥（仅首次执行，请妥善备份 `.jks` 与密码，严禁提交到 Git）

```powershell
keytool -genkeypair -v -keystore android/release.jks -alias nodemaster `
  -keyalg RSA -keysize 2048 -validity 10000
```

### 4.2 配置签名参数（二选一）

- **方式 A（本地文件，推荐）**：复制 `android/keystore.properties.example` 为 `android/keystore.properties`（已加入 `.gitignore`）并填写：
  ```properties
  storeFile=release.jks
  storePassword=<your-store-password>
  keyAlias=nodemaster
  keyPassword=<your-key-password>
  ```
- **方式 B（CI/环境变量）**：设置 `NODEMASTER_KEYSTORE_PATH`、`NODEMASTER_KEYSTORE_PASSWORD`、`NODEMASTER_KEY_ALIAS`、`NODEMASTER_KEY_PASSWORD`。

### 4.3 构建 Release APK

```powershell
cd android
.\gradlew.bat :app:assembleRelease
```

产物路径：`android/app/build/outputs/apk/release/app-release.apk`

## 5. Android 15 运行时与 VPN 使用说明

- **前台服务配额**：应用使用 `foregroundServiceType="dataSync"`（支持通知栏一键停止），并实现了 Android 15 `onTimeout()` 安全停服收尾（自动调用 `stop_server()` 并释放 `WakeLock`），避免达到系统 6 小时配额时触发崩溃。
- **VPN 与分应用绕过**：当系统开启 VPN 时，顶部会展示可关闭的原生提示条。建议在代理软件中将 NodeMaster 设为分应用绕过/直连以保证节点测速准确；如需拉取境外订阅或查询 IP 质量，请在 NodeMaster「设置」页填写本地代理地址（如 `http://127.0.0.1:7890`）。
- **排错日志导出**：可在 NodeMaster「设置 -> 本地数据与备份维护」点击「导出排错日志」，或在启动失败页面直接点击「导出排错日志」，通过系统文件选择器导出已脱敏的 `app.log`。
