package com.nodemaster.app

import android.Manifest
import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.Message
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.JsResult
import android.webkit.RenderProcessGoneDetail
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.annotation.Keep
import androidx.annotation.RequiresApi
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.io.File
import java.io.FileInputStream
import java.io.RandomAccessFile
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

class MainActivity : AppCompatActivity() {

    private lateinit var rootContainer: LinearLayout
    private lateinit var vpnBanner: LinearLayout
    private lateinit var vpnBannerText: TextView
    private lateinit var vpnBannerClose: Button
    private lateinit var webView: WebView
    private lateinit var loadingOverlay: LinearLayout
    private lateinit var loadingBrand: TextView
    private lateinit var loadingSpinner: ProgressBar
    private lateinit var loadingStatus: TextView
    private lateinit var errorActions: LinearLayout
    private lateinit var retryButton: Button
    private lateinit var exportLogButton: Button

    companion object {
        private const val STATE_LAST_ROUTE_HASH = "last_route_hash"
        private const val STATE_PENDING_EXPORT_FILE = "pending_export_file"
        private const val BACK_CHECK_TIMEOUT_MS = 400L
        private const val EXPORT_STALE_MS = 60L * 60L * 1000L
    }

    private val mainHandler = Handler(Looper.getMainLooper())

    private val ioExecutor = Executors.newSingleThreadExecutor { runnable ->
        Thread(runnable, "nodemaster-ui-io").apply { isDaemon = true }
    }

    @Volatile
    private var activePort: Int = -1

    @Volatile
    private var activeToken: String = ""

    @Volatile
    private var loadedSessionKey: String = ""

    @Volatile
    private var pendingExportFileName: String? = null
    private var pendingSaveRequest: String? = null

    @Volatile
    private var exportLaunchInFlight: Boolean = false

    @Volatile
    private var lastRouteHash: String = ""

    private var pendingRestoreHash: String = ""
    private var mainFrameFailed = false
    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private var vpnDismissed = false
    private var vpnNetworkCallback: ConnectivityManager.NetworkCallback? = null
    private var backCheckInFlight = false
    private val backCheckSeq = AtomicLong(0L)
    private var activeJsDialog: AlertDialog? = null
    private val popupWebViews = mutableSetOf<WebView>()
    private var rendererRetryRequired = false
    private var pageLoadDeferred = false

    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) {
        // Foreground service runs regardless of notification permission outcome.
    }

    private val fileChooserLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val callback = filePathCallback
        filePathCallback = null
        if (callback == null) return@registerForActivityResult
        if (result.resultCode != RESULT_OK || result.data == null) {
            callback.onReceiveValue(null)
            return@registerForActivityResult
        }
        val data = result.data!!
        val uris = mutableListOf<Uri>()
        data.clipData?.let { clip ->
            for (i in 0 until clip.itemCount) {
                clip.getItemAt(i)?.uri?.let { uris.add(it) }
            }
        }
        if (uris.isEmpty()) {
            data.data?.let { uris.add(it) }
        }
        callback.onReceiveValue(if (uris.isEmpty()) null else uris.toTypedArray())
    }

    private fun reportSaveResult(requestId: String?, status: String) {
        if (isFinishing || isDestroyed) return
        fun fallback() {
            if (isFinishing || isDestroyed) return
            val message = when (status) {
                "saved" -> getString(R.string.toast_saved)
                "busy" -> getString(R.string.toast_export_busy)
                "cancelled" -> getString(R.string.toast_save_cancelled)
                else -> getString(R.string.toast_save_failed, getString(R.string.save_retry))
            }
            Toast.makeText(this, message, Toast.LENGTH_SHORT).show()
        }
        if (requestId == null) {
            fallback()
            return
        }
        val detail = JSONObject().put("id", requestId).put("status", status)
        // dispatchEvent returns false only when the originating page handled the result.
        val js = "window.dispatchEvent(new CustomEvent('nodemaster-save-result',{cancelable:true,detail:$detail}))"
        runCatching {
            webView.evaluateJavascript(js) { handled -> if (handled != "false") fallback() }
        }.onFailure { fallback() }
    }

    private fun completeSave(status: String) {
        val requestId = pendingSaveRequest
        pendingSaveRequest = null
        pendingExportFileName = null
        exportLaunchInFlight = false
        reportSaveResult(requestId, status)
    }

    private val createDocumentLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val tempFile = pendingExportFileName?.let { File(exportTempDir(), it) }
        pendingExportFileName = null
        if (result.resultCode != RESULT_OK) {
            deleteTempFileAsync(tempFile)
            completeSave("cancelled")
            return@registerForActivityResult
        }
        val uri = result.data?.data
        if (uri == null || tempFile == null || !tempFile.isFile || ioExecutor.isShutdown) {
            deleteTempFileAsync(tempFile)
            completeSave("failed")
            return@registerForActivityResult
        }
        // Keep the busy flag set until the destination stream has closed successfully.
        exportLaunchInFlight = true
        runCatching {
            ioExecutor.execute {
                val status = try {
                    FileInputStream(tempFile).use { input ->
                        contentResolver.openOutputStream(uri, "wt")?.use { out ->
                            input.copyTo(out)
                            out.flush()
                        } ?: throw IllegalStateException("无法打开目标文件输出流")
                    }
                    "saved"
                } catch (_: Exception) {
                    "failed"
                } finally {
                    runCatching { tempFile.delete() }
                }
                runOnUiThread { completeSave(status) }
            }
        }.onFailure {
            deleteTempFileAsync(tempFile)
            completeSave("failed")
        }
    }

    private fun exportTempDir(): File = File(cacheDir, "exports").apply { mkdirs() }

    private fun deleteTempFileAsync(file: File?) {
        if (file == null) return
        if (!ioExecutor.isShutdown) {
            runCatching { ioExecutor.execute { runCatching { file.delete() } } }
                .onFailure { runCatching { file.delete() } }
        } else {
            runCatching { file.delete() }
        }
    }

    private fun pruneStaleExports() {
        if (ioExecutor.isShutdown) return
        runCatching {
            ioExecutor.execute {
                val cutoff = System.currentTimeMillis() - EXPORT_STALE_MS
                val keepName = pendingExportFileName
                exportTempDir().listFiles()?.forEach { file ->
                    if (file.name != keepName && file.lastModified() < cutoff) {
                        runCatching { file.delete() }
                    }
                }
            }
        }
    }

    private val serverStateListener: (NodeMasterService.ServerState) -> Unit = { state ->
        renderServerState(state)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (savedInstanceState != null) {
            lastRouteHash = savedInstanceState.getString(STATE_LAST_ROUTE_HASH) ?: ""
            pendingExportFileName = savedInstanceState.getString(STATE_PENDING_EXPORT_FILE)
        }
        WindowCompat.setDecorFitsSystemWindows(window, false)
        setContentView(R.layout.activity_main)

        rootContainer = findViewById(R.id.rootContainer)
        vpnBanner = findViewById(R.id.vpnBanner)
        vpnBannerText = findViewById(R.id.vpnBannerText)
        vpnBannerClose = findViewById(R.id.vpnBannerClose)
        webView = findViewById(R.id.webView)
        loadingOverlay = findViewById(R.id.loadingOverlay)
        loadingBrand = findViewById(R.id.loadingBrand)
        loadingSpinner = findViewById(R.id.loadingSpinner)
        loadingStatus = findViewById(R.id.loadingStatus)
        errorActions = findViewById(R.id.errorActions)
        retryButton = findViewById(R.id.retryButton)
        exportLogButton = findViewById(R.id.exportLogButton)

        applyThemeAppearance(resources.configuration)
        applySafeAreaInsets()
        setupWebView()
        setupBackHandler()

        vpnBannerClose.setOnClickListener {
            vpnDismissed = true
            vpnBanner.visibility = View.GONE
        }
        retryButton.setOnClickListener {
            rendererRetryRequired = false
            mainFrameFailed = false
            loadedSessionKey = ""
            startBackendService()
        }
        exportLogButton.setOnClickListener {
            triggerExportAppLog()
        }

        pruneStaleExports()
        requestNotificationPermissionIfNeeded()
        registerVpnMonitor()
        NodeMasterService.addListener(serverStateListener)
        startBackendService()
    }

    override fun onStart() {
        super.onStart()
        if (pageLoadDeferred) {
            pageLoadDeferred = false
            renderServerState(NodeMasterService.currentState)
        }
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        applyThemeAppearance(newConfig)
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        if (lastRouteHash.isNotEmpty()) {
            outState.putString(STATE_LAST_ROUTE_HASH, lastRouteHash)
        }
        pendingExportFileName?.let { outState.putString(STATE_PENDING_EXPORT_FILE, it) }
    }

    override fun onDestroy() {
        NodeMasterService.removeListener(serverStateListener)
        unregisterVpnMonitor()
        if (isFinishing) {
            val staleName = pendingExportFileName
            pendingExportFileName = null
            if (staleName != null) {
                runCatching { File(exportTempDir(), staleName).delete() }
            }
        }
        disposeWebView(webView)
        ioExecutor.shutdown()
        super.onDestroy()
    }

    private fun disposeWebView(view: WebView) {
        activeJsDialog?.dismiss()
        activeJsDialog = null
        filePathCallback?.onReceiveValue(null)
        filePathCallback = null
        backCheckInFlight = false
        backCheckSeq.incrementAndGet()
        for (popup in popupWebViews.toList()) {
            runCatching { popup.destroy() }
        }
        popupWebViews.clear()
        (view.parent as? ViewGroup)?.removeView(view)
        view.destroy()
    }

    private fun applyThemeAppearance(config: Configuration) {
        val isDark = (config.uiMode and Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES
        val groundColor = if (isDark) 0xFF0F111A.toInt() else 0xFFF4F5F9.toInt()
        val accentColor = if (isDark) 0xFF7B6CE6.toInt() else 0xFF4F3FB0.toInt()
        val mutedColor = if (isDark) 0xFF9AA3BD.toInt() else 0xFF5F677D.toInt()
        val vpnBgColor = if (isDark) 0xFF2C2210.toInt() else 0xFFFFF6E5.toInt()
        val vpnFgColor = if (isDark) 0xFFFCD34D.toInt() else 0xFF805112.toInt()

        WindowInsetsControllerCompat(window, window.decorView).apply {
            isAppearanceLightStatusBars = !isDark
            isAppearanceLightNavigationBars = !isDark
        }

        window.decorView.setBackgroundColor(groundColor)
        rootContainer.setBackgroundColor(groundColor)
        webView.setBackgroundColor(groundColor)
        loadingOverlay.setBackgroundColor(groundColor)
        loadingBrand.setTextColor(accentColor)
        loadingSpinner.indeterminateTintList = ColorStateList.valueOf(accentColor)
        loadingStatus.setTextColor(mutedColor)
        vpnBanner.setBackgroundColor(vpnBgColor)
        vpnBannerText.setTextColor(vpnFgColor)
        vpnBannerClose.setTextColor(vpnFgColor)
    }

    private fun applySafeAreaInsets() {
        ViewCompat.setOnApplyWindowInsetsListener(rootContainer) { view, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or
                    WindowInsetsCompat.Type.displayCutout() or
                    WindowInsetsCompat.Type.ime()
            )
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED
            ) {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    private fun startBackendService() {
        showLoading(getString(R.string.loading_starting))
        val intent = Intent(this, NodeMasterService::class.java).apply {
            action = NodeMasterService.ACTION_START
        }
        ContextCompat.startForegroundService(this, intent)
    }

    private fun renderServerState(state: NodeMasterService.ServerState) {
        when (state) {
            NodeMasterService.ServerState.Idle,
            NodeMasterService.ServerState.Starting -> {
                showLoading(getString(R.string.loading_starting))
            }
            is NodeMasterService.ServerState.Running -> {
                if (pageLoadDeferred) return
                if (rendererRetryRequired) {
                    showError(getString(R.string.renderer_failed))
                    return
                }
                activePort = state.port
                activeToken = state.authToken
                val sessionKey = "${state.sessionId}:${state.port}:${state.authToken}"
                if (loadedSessionKey != sessionKey) {
                    loadedSessionKey = sessionKey
                    mainFrameFailed = false
                    val safeHash = if (Regex("^#[A-Za-z0-9/_-]+$").matches(lastRouteHash)) lastRouteHash else ""
                    pendingRestoreHash = safeHash
                    val url = "http://127.0.0.1:${state.port}/?token=${Uri.encode(state.authToken)}$safeHash"
                    webView.loadUrl(url)
                } else if (webView.visibility == View.VISIBLE && !mainFrameFailed) {
                    loadingOverlay.visibility = View.GONE
                }
            }
            is NodeMasterService.ServerState.Stopping -> {
                activePort = -1
                activeToken = ""
                loadedSessionKey = ""
                webView.visibility = View.INVISIBLE
                showLoading(state.reason ?: "正在安全停止本地服务…")
            }
            is NodeMasterService.ServerState.Stopped -> {
                activePort = -1
                activeToken = ""
                loadedSessionKey = ""
                showError(state.reason ?: getString(R.string.toast_service_stopped))
            }
            is NodeMasterService.ServerState.Error -> {
                activePort = -1
                activeToken = ""
                loadedSessionKey = ""
                showError("本地服务启动失败：${state.message}")
            }
        }
    }

    private fun showLoading(message: String) {
        loadingOverlay.visibility = View.VISIBLE
        loadingSpinner.visibility = View.VISIBLE
        errorActions.visibility = View.GONE
        loadingStatus.text = message
    }

    private fun showError(message: String) {
        webView.visibility = View.INVISIBLE
        loadingOverlay.visibility = View.VISIBLE
        loadingSpinner.visibility = View.GONE
        errorActions.visibility = View.VISIBLE
        loadingStatus.text = message
    }

    private fun isAllowedLocalUrl(uri: Uri?): Boolean {
        if (uri == null || activePort <= 0) return false
        val scheme = uri.scheme?.lowercase(Locale.US) ?: return false
        val host = uri.host?.lowercase(Locale.US) ?: return false
        return scheme == "http" && (host == "127.0.0.1" || host == "localhost") && uri.port == activePort
    }

    private fun openExternalUrl(uri: Uri) {
        val scheme = uri.scheme?.lowercase(Locale.US)
        if (scheme != "http" && scheme != "https") return
        if (isAllowedLocalUrl(uri)) return
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri))
        } catch (_: ActivityNotFoundException) {
            Toast.makeText(this, R.string.toast_no_browser, Toast.LENGTH_SHORT).show()
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupWebView() {
        val cookieManager = CookieManager.getInstance()
        cookieManager.setAcceptCookie(true)
        cookieManager.setAcceptThirdPartyCookies(webView, false)

        with(webView.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            setSupportZoom(false)
            builtInZoomControls = false
            displayZoomControls = false
            useWideViewPort = true
            loadWithOverviewMode = true
            setSupportMultipleWindows(true)
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
        }

        webView.addJavascriptInterface(AndroidBridge(), "AndroidBridge")

        webView.webViewClient = object : WebViewClient() {
            @RequiresApi(Build.VERSION_CODES.O)
            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                if (view !== webView || isDestroyed) return true
                val parent = view.parent as? ViewGroup ?: return true
                val index = parent.indexOfChild(view)
                val params = view.layoutParams
                // A crash can repeat on loading the same page. Only auto-reload after OS eviction.
                rendererRetryRequired = detail.didCrash() || view.visibility != View.VISIBLE
                pageLoadDeferred = !lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED)
                loadedSessionKey = ""
                disposeWebView(view)
                webView = WebView(this@MainActivity).apply {
                    id = R.id.webView
                    visibility = View.INVISIBLE
                }
                parent.addView(webView, index, params)
                applyThemeAppearance(resources.configuration)
                setupWebView()
                showLoading(getString(R.string.loading_starting))
                renderServerState(NodeMasterService.currentState)
                return true
            }

            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val uri = request?.url ?: return true
                if (isAllowedLocalUrl(uri)) {
                    return false
                }
                openExternalUrl(uri)
                return true
            }

            override fun shouldInterceptRequest(
                view: WebView?,
                request: WebResourceRequest?
            ): WebResourceResponse? {
                val uri = request?.url ?: return super.shouldInterceptRequest(view, request)
                val scheme = uri.scheme?.lowercase(Locale.US)
                // Enforce loopback-only policy even for POST/subframe/subresource requests
                // that bypass shouldOverrideUrlLoading.
                if (scheme == "http" || scheme == "https") {
                    if (!isAllowedLocalUrl(uri)) {
                        return WebResourceResponse(
                            "text/plain",
                            "utf-8",
                            403,
                            "Forbidden",
                            emptyMap(),
                            ByteArrayInputStream(ByteArray(0))
                        )
                    }
                }
                return super.shouldInterceptRequest(view, request)
            }

            override fun onPageStarted(view: WebView?, url: String?, favicon: android.graphics.Bitmap?) {
                super.onPageStarted(view, url, favicon)
                if (view !== webView || isDestroyed) return
                val parsed = url?.let(Uri::parse)
                if (isAllowedLocalUrl(parsed)) {
                    mainFrameFailed = false
                }
            }

            override fun doUpdateVisitedHistory(view: WebView?, url: String?, isReload: Boolean) {
                super.doUpdateVisitedHistory(view, url, isReload)
                if (view !== webView || isDestroyed) return
                val parsed = url?.let(Uri::parse) ?: return
                if (isAllowedLocalUrl(parsed)) {
                    val frag = parsed.fragment
                    if (!frag.isNullOrBlank()) {
                        lastRouteHash = "#$frag"
                    }
                }
            }

            override fun onReceivedError(
                view: WebView?,
                request: WebResourceRequest?,
                error: WebResourceError?,
            ) {
                super.onReceivedError(view, request, error)
                if (view !== webView || isDestroyed || request?.isForMainFrame != true) return
                mainFrameFailed = true
                loadedSessionKey = ""
                val codeText = if (error != null) {
                    "ERR_${error.errorCode}"
                } else {
                    "NETWORK"
                }
                // Replace native WebView error page immediately so ?token=... URL is never displayed.
                view?.loadUrl("about:blank")
                showError(getString(R.string.error_page_load, codeText))
            }

            override fun onReceivedHttpError(
                view: WebView?,
                request: WebResourceRequest?,
                errorResponse: WebResourceResponse?,
            ) {
                super.onReceivedHttpError(view, request, errorResponse)
                if (view !== webView || isDestroyed || request?.isForMainFrame != true) return
                val status = errorResponse?.statusCode ?: return
                if (status >= 400) {
                    mainFrameFailed = true
                    loadedSessionKey = ""
                    view?.loadUrl("about:blank")
                    showError(getString(R.string.error_page_load, "HTTP $status"))
                }
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                if (view !== webView || isDestroyed || mainFrameFailed) return
                CookieManager.getInstance().flush()
                val parsed = url?.let(Uri::parse)
                if (activePort > 0 && isAllowedLocalUrl(parsed)) {
                    val frag = parsed?.fragment
                    if (!frag.isNullOrBlank()) {
                        lastRouteHash = "#$frag"
                        pendingRestoreHash = ""
                    } else if (pendingRestoreHash.startsWith("#") && pendingRestoreHash.length > 1) {
                        val restore = pendingRestoreHash
                        pendingRestoreHash = ""
                        if (Regex("^#[A-Za-z0-9/_-]+$").matches(restore)) {
                            view?.evaluateJavascript("window.location.hash = '$restore';", null)
                        }
                    }
                    webView.visibility = View.VISIBLE
                    loadingOverlay.visibility = View.GONE
                }
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onJsConfirm(
                view: WebView?,
                url: String?,
                message: String?,
                result: JsResult?
            ): Boolean {
                if (result == null) return false
                if (isFinishing || isDestroyed) {
                    result.cancel()
                    return true
                }
                val handled = AtomicBoolean(false)
                fun confirmOnce() {
                    if (handled.compareAndSet(false, true)) result.confirm()
                }
                fun cancelOnce() {
                    if (handled.compareAndSet(false, true)) result.cancel()
                }
                activeJsDialog?.dismiss()
                val dialog = AlertDialog.Builder(this@MainActivity)
                    .setTitle(R.string.dialog_confirm_title)
                    .setMessage(message ?: "")
                    .setPositiveButton(R.string.dialog_confirm_ok) { _, _ -> confirmOnce() }
                    .setNegativeButton(R.string.dialog_confirm_cancel) { _, _ -> cancelOnce() }
                    .setOnCancelListener { cancelOnce() }
                    .setOnDismissListener {
                        cancelOnce()
                        if (activeJsDialog === it) activeJsDialog = null
                    }
                    .create()
                activeJsDialog = dialog
                dialog.show()
                return true
            }

            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?
            ): Boolean {
                this@MainActivity.filePathCallback?.onReceiveValue(null)
                this@MainActivity.filePathCallback = filePathCallback
                val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    // Use broad MIME type so Android pickers allow .txt/.csv/.json/.yaml/.yml/.conf
                    type = "*/*"
                    putExtra(
                        Intent.EXTRA_MIME_TYPES,
                        arrayOf(
                            "text/*",
                            "application/json",
                            "application/x-yaml",
                            "text/yaml",
                            "application/octet-stream"
                        )
                    )
                }
                return try {
                    fileChooserLauncher.launch(intent)
                    true
                } catch (_: Exception) {
                    this@MainActivity.filePathCallback = null
                    false
                }
            }

            override fun onCreateWindow(
                view: WebView?,
                isDialog: Boolean,
                isUserGesture: Boolean,
                resultMsg: Message?
            ): Boolean {
                val transport = resultMsg?.obj as? WebView.WebViewTransport ?: return false
                val tempWebView = WebView(this@MainActivity)
                popupWebViews.add(tempWebView)
                fun destroyTemp(targetView: WebView?) {
                    if (targetView == null) return
                    popupWebViews.remove(targetView)
                    runCatching { targetView.destroy() }
                }
                tempWebView.webChromeClient = object : WebChromeClient() {
                    override fun onCloseWindow(window: WebView?) {
                        destroyTemp(window ?: tempWebView)
                    }
                }
                tempWebView.webViewClient = object : WebViewClient() {
                    override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                        destroyTemp(view)
                        return true
                    }

                    override fun shouldOverrideUrlLoading(v: WebView?, request: WebResourceRequest?): Boolean {
                        val target = request?.url
                        if (target != null) {
                            if (isAllowedLocalUrl(target)) {
                                webView.loadUrl(target.toString())
                            } else {
                                openExternalUrl(target)
                            }
                        }
                        destroyTemp(v ?: tempWebView)
                        return true
                    }

                    override fun shouldInterceptRequest(
                        v: WebView?,
                        request: WebResourceRequest?
                    ): WebResourceResponse? {
                        val target = request?.url
                        if (target != null && !isAllowedLocalUrl(target)) {
                            return WebResourceResponse(
                                "text/plain",
                                "utf-8",
                                403,
                                "Forbidden",
                                emptyMap(),
                                ByteArrayInputStream(ByteArray(0))
                            )
                        }
                        return super.shouldInterceptRequest(v, request)
                    }
                }
                transport.webView = tempWebView
                resultMsg.sendToTarget()
                return true
            }

            override fun onCloseWindow(window: WebView?) {
                if (window != null && window !== webView) {
                    popupWebViews.remove(window)
                    runCatching { window.destroy() }
                }
            }
        }
    }

    private fun setupBackHandler() {
        val callback = object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.visibility != View.VISIBLE) {
                    delegateSystemBack(this)
                    return
                }
                if (backCheckInFlight) return
                backCheckInFlight = true
                val seq = backCheckSeq.incrementAndGet()
                val js = "(function(){var ds=document.querySelectorAll('dialog[open]');if(!ds.length)return false;var top=ds[ds.length-1];top.dispatchEvent(new Event('cancel',{cancelable:true}));return true;})()"
                val currentView = webView
                val timeoutRunnable = Runnable {
                    if (!backCheckSeq.compareAndSet(seq, seq + 1)) return@Runnable
                    backCheckInFlight = false
                    if (isFinishing || isDestroyed) return@Runnable
                    if (currentView === webView && webView.canGoBack()) {
                        webView.goBack()
                    } else {
                        delegateSystemBack(this)
                    }
                }
                mainHandler.postDelayed(timeoutRunnable, BACK_CHECK_TIMEOUT_MS)
                currentView.evaluateJavascript(js) { raw ->
                    mainHandler.removeCallbacks(timeoutRunnable)
                    if (!backCheckSeq.compareAndSet(seq, seq + 1) || currentView !== webView) return@evaluateJavascript
                    backCheckInFlight = false
                    if (isFinishing || isDestroyed) return@evaluateJavascript
                    if (raw == "true") return@evaluateJavascript
                    if (webView.canGoBack()) {
                        webView.goBack()
                    } else {
                        delegateSystemBack(this)
                    }
                }
            }
        }
        onBackPressedDispatcher.addCallback(this, callback)
    }

    private fun delegateSystemBack(callback: OnBackPressedCallback) {
        callback.isEnabled = false
        try {
            onBackPressedDispatcher.onBackPressed()
        } finally {
            if (!isFinishing && !isDestroyed) {
                callback.isEnabled = true
            }
        }
    }

    private fun isVpnActive(): Boolean {
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return false
        val active = cm.activeNetwork
        val activeCaps = active?.let { cm.getNetworkCapabilities(it) }
        if (activeCaps?.hasTransport(NetworkCapabilities.TRANSPORT_VPN) == true) {
            return true
        }
        return false
    }

    private fun updateVpnBannerVisibility() {
        val vpnOn = isVpnActive()
        runOnUiThread {
            if (!vpnOn) {
                vpnBanner.visibility = View.GONE
            } else if (!vpnDismissed) {
                vpnBanner.visibility = View.VISIBLE
            }
        }
    }

    private fun registerVpnMonitor() {
        updateVpnBannerVisibility()
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
        val cb = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) = updateVpnBannerVisibility()
            override fun onLost(network: Network) = updateVpnBannerVisibility()
            override fun onCapabilitiesChanged(network: Network, networkCapabilities: NetworkCapabilities) =
                updateVpnBannerVisibility()
        }
        runCatching {
            cm.registerDefaultNetworkCallback(cb)
            vpnNetworkCallback = cb
        }
    }

    private fun unregisterVpnMonitor() {
        val cb = vpnNetworkCallback ?: return
        vpnNetworkCallback = null
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
        runCatching { cm.unregisterNetworkCallback(cb) }
    }

    private fun launchSaveTextDocument(filename: String, content: String, mimeType: String, requestId: String? = null) {
        if (isFinishing || isDestroyed) return
        if (exportLaunchInFlight || pendingExportFileName != null) {
            reportSaveResult(requestId, "busy")
            return
        }
        pendingSaveRequest = requestId
        val safeName = filename
            .replace(Regex("[\\\\/\\r\\n\\u0000]"), "_")
            .trim()
            .ifEmpty { "nodemaster-export.txt" }
        val normalizedMime = mimeType.substringBefore(';').trim().ifEmpty { "text/plain" }
        exportLaunchInFlight = true
        val tokenName = "export-${UUID.randomUUID()}.tmp"
        val tempFile = File(exportTempDir(), tokenName)

        if (ioExecutor.isShutdown) {
            completeSave("failed")
            return
        }
        runCatching {
            ioExecutor.execute {
                try {
                    tempFile.writeText(content, Charsets.UTF_8)
                } catch (_: Exception) {
                    runCatching { tempFile.delete() }
                    runOnUiThread { completeSave("failed") }
                    return@execute
                }
                runOnUiThread {
                    if (isFinishing || isDestroyed) {
                        exportLaunchInFlight = false
                        deleteTempFileAsync(tempFile)
                        return@runOnUiThread
                    }
                    pendingExportFileName = tokenName
                    val intent = Intent(Intent.ACTION_CREATE_DOCUMENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = normalizedMime
                        putExtra(Intent.EXTRA_TITLE, safeName)
                    }
                    try {
                        createDocumentLauncher.launch(intent)
                    } catch (_: Exception) {
                        deleteTempFileAsync(tempFile)
                        completeSave("failed")
                    }
                }
            }
        }.onFailure {
            deleteTempFileAsync(tempFile)
            completeSave("failed")
        }
    }

    private fun triggerExportAppLog() {
        if (ioExecutor.isShutdown) return
        runCatching {
            ioExecutor.execute {
            val file = NodeMasterService.logFile(applicationContext)
            if (!file.isFile || file.length() == 0L) {
                runOnUiThread {
                    Toast.makeText(this, R.string.toast_log_empty, Toast.LENGTH_SHORT).show()
                }
                return@execute
            }
            val maxBytes = 1024L * 1024L
            val content = try {
                RandomAccessFile(file, "r").use { raf ->
                    val len = raf.length()
                    val start = (len - maxBytes).coerceAtLeast(0L)
                    raf.seek(start)
                    val buf = ByteArray((len - start).toInt())
                    raf.readFully(buf)
                    var text = String(buf, Charsets.UTF_8)
                    val token = activeToken
                    if (token.isNotEmpty()) {
                        text = text.replace(token, "[REDACTED]")
                    }
                    text
                }
            } catch (e: Exception) {
                runOnUiThread {
                    Toast.makeText(
                        this,
                        getString(R.string.toast_save_failed, e.message ?: e.javaClass.simpleName),
                        Toast.LENGTH_LONG
                    ).show()
                }
                return@execute
            }

            val stamp = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date())
            val filename = "nodemaster-app-$stamp.log"
            runOnUiThread {
                launchSaveTextDocument(filename, content, "text/plain")
            }
            }
        }
    }

    @Keep
    inner class AndroidBridge {
        @JavascriptInterface
        fun copyText(text: String?): Boolean = runCatching {
            // The JS interface already runs on a worker thread. Return the actual binder result.
            val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            clipboard.setPrimaryClip(ClipData.newPlainText("NodeMaster", text.orEmpty()))
            true
        }.getOrDefault(false)

        @JavascriptInterface
        fun saveTextFileWithResult(requestId: String, filename: String?, content: String?, mimeType: String?) {
            runOnUiThread {
                launchSaveTextDocument(filename ?: "nodemaster.txt", content.orEmpty(), mimeType ?: "text/plain", requestId)
            }
        }

        @JavascriptInterface
        fun saveTextFile(filename: String?, content: String?, mimeType: String?) {
            val safeName = filename ?: "nodemaster.txt"
            val body = content ?: ""
            val mime = mimeType ?: "text/plain"
            runOnUiThread {
                launchSaveTextDocument(safeName, body, mime)
            }
        }

        @JavascriptInterface
        fun exportAppLog() {
            runOnUiThread {
                triggerExportAppLog()
            }
        }
    }
}
