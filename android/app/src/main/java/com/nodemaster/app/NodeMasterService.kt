package com.nodemaster.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.URL
import java.security.SecureRandom
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

class NodeMasterService : Service() {

    sealed class ServerState {
        data object Idle : ServerState()
        data object Starting : ServerState()
        data class Running(val port: Int, val authToken: String, val logPath: String, val sessionId: Long) : ServerState()
        data class Stopping(val reason: String? = null) : ServerState()
        data class Stopped(val reason: String? = null) : ServerState()
        data class Error(val message: String) : ServerState()
    }

    companion object {
        private const val TAG = "NodeMasterService"
        const val ACTION_START = "com.nodemaster.app.action.START"
        const val ACTION_STOP = "com.nodemaster.app.action.STOP"

        private const val CHANNEL_ID = "nodemaster_local_server"
        private const val NOTIFICATION_ID = 1001
        private const val PREFERRED_PORT = 18765
        private const val HEALTH_TIMEOUT_MS = 15_000L
        private const val STOP_TIMEOUT_SEC = 8.0
        private const val WAKE_LOCK_TIMEOUT_MS = 6L * 60L * 60L * 1000L

        private val mainHandler = Handler(Looper.getMainLooper())
        private val listeners = CopyOnWriteArraySet<(ServerState) -> Unit>()

        // Process-wide serial executor shared across all Service instances to prevent
        // stop -> quick-restart races and stale stop callbacks killing newer sessions.
        private val lifecycleExecutor = Executors.newSingleThreadExecutor { runnable ->
            Thread(runnable, "nodemaster-lifecycle").apply { isDaemon = true }
        }
        private val sessionCounter = AtomicLong(0L)
        private val activeSessionId = AtomicLong(0L)

        @Volatile
        var currentState: ServerState = ServerState.Idle
            private set

        fun addListener(listener: (ServerState) -> Unit) {
            listeners.add(listener)
            mainHandler.post { if (listener in listeners) listener(currentState) }
        }

        fun removeListener(listener: (ServerState) -> Unit) {
            listeners.remove(listener)
        }

        private fun publishState(state: ServerState) {
            currentState = state
            mainHandler.post {
                if (currentState !== state) return@post
                for (listener in listeners) {
                    listener(state)
                }
            }
        }

        fun dataDirectory(context: Context): File {
            return File(context.filesDir, "nodemaster").apply { mkdirs() }
        }

        fun logFile(context: Context): File {
            return File(File(dataDirectory(context), "logs"), "app.log")
        }
    }

    @Volatile
    private var wakeLock: PowerManager.WakeLock? = null

    @Volatile
    private var networkCallback: ConnectivityManager.NetworkCallback? = null

    @Volatile
    private var instanceSessionId: Long = 0L

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ensureNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                shutdownAndStop(getString(R.string.toast_service_stopped), startId)
                return START_NOT_STICKY
            }
            else -> {
                promoteToForeground(getString(R.string.notif_starting))
                startPythonServerSerialized()
                return START_NOT_STICKY
            }
        }
    }

    // Android 15 (API 35) dataSync foreground service timeout handler:
    // detach foreground & stop service immediately while serializing Python server teardown.
    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "Foreground service timeout reached (startId=$startId, fgsType=$fgsType); shutting down cleanly")
        shutdownAndStop("已达到 Android 15 前台服务时长上限，服务已安全停止", startId)
    }

    // Android 14 (API 34) fallback timeout hook.
    @Deprecated("Deprecated in Android 15 in favor of two-arg onTimeout")
    override fun onTimeout(startId: Int) {
        Log.w(TAG, "Foreground service timeout reached (startId=$startId); shutting down cleanly")
        shutdownAndStop("前台服务已超时并安全停止", startId)
    }

    override fun onDestroy() {
        unregisterDnsCallback()
        releaseWakeLock()
        val ownedSession = instanceSessionId
        if (ownedSession != 0L && ownedSession == activeSessionId.get()) {
            val state = currentState
            if (state is ServerState.Running || state is ServerState.Starting) {
                scheduleSessionStop(ownedSession, getString(R.string.toast_service_stopped))
            }
        }
        super.onDestroy()
    }

    private fun ensureNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                getString(R.string.notif_channel_name),
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = getString(R.string.notif_channel_desc)
                setShowBadge(false)
            }
            val nm = getSystemService(NotificationManager::class.java)
            nm?.createNotificationChannel(channel)
        }
    }

    private fun buildNotification(contentText: String): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val openPending = PendingIntent.getActivity(
            this,
            0,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val stopIntent = Intent(this, NodeMasterService::class.java).apply {
            action = ACTION_STOP
        }
        val stopPending = PendingIntent.getService(
            this,
            1,
            stopIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_sys_data_bluetooth)
            .setContentTitle(getString(R.string.notif_title))
            .setContentText(contentText)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setContentIntent(openPending)
            .addAction(0, getString(R.string.notif_action_stop), stopPending)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .build()
    }

    private fun promoteToForeground(contentText: String) {
        val notification = buildNotification(contentText)
        val serviceType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        } else {
            0
        }
        ServiceCompat.startForeground(this, NOTIFICATION_ID, notification, serviceType)
    }

    private fun updateNotification(contentText: String) {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
        nm?.notify(NOTIFICATION_ID, buildNotification(contentText))
    }

    private fun acquireWakeLock() {
        if (wakeLock?.isHeld == true) return
        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
        val wl = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "NodeMaster::ServerWakeLock").apply {
            setReferenceCounted(false)
        }
        runCatching {
            wl.acquire(WAKE_LOCK_TIMEOUT_MS)
            wakeLock = wl
        }.onFailure {
            Log.w(TAG, "Failed to acquire PARTIAL_WAKE_LOCK", it)
        }
    }

    private fun releaseWakeLock() {
        val wl = wakeLock
        wakeLock = null
        if (wl != null) {
            runCatching {
                if (wl.isHeld) wl.release()
            }
        }
    }

    private fun readActiveDnsServers(): List<String> {
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return emptyList()
        val linkProps = runCatching { cm.getLinkProperties(cm.activeNetwork) }.getOrNull() ?: return emptyList()
        return extractDnsServers(linkProps)
    }

    private fun extractDnsServers(linkProperties: LinkProperties): List<String> {
        return linkProperties.dnsServers
            .mapNotNull { it.hostAddress?.trim() }
            .filter { it.isNotEmpty() }
            .distinct()
    }

    private fun registerDnsCallback(sessionId: Long) {
        if (networkCallback != null) return
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
        val cb = object : ConnectivityManager.NetworkCallback() {
            // Keep only the latest link snapshot while Chaquopy is busy.
            private val pending = AtomicReference<List<String>?>(null)

            override fun onLost(network: Network) = enqueueDns(emptyList())

            override fun onLinkPropertiesChanged(network: Network, linkProperties: LinkProperties) {
                enqueueDns(extractDnsServers(linkProperties))
            }

            private fun enqueueDns(dns: List<String>) {
                if (activeSessionId.get() != sessionId || pending.getAndSet(dns) != null) return
                lifecycleExecutor.execute {
                    val latest = pending.getAndSet(null) ?: return@execute
                    if (activeSessionId.get() != sessionId || !Python.isStarted()) return@execute
                    runCatching {
                        val entry = Python.getInstance().getModule("nodemaster.android_entry")
                        entry.callAttr("update_dns", latest.toTypedArray())
                    }.onFailure {
                        Log.w(TAG, "Failed to refresh DNS", it)
                    }
                }
            }
        }
        runCatching {
            cm.registerDefaultNetworkCallback(cb)
            networkCallback = cb
        }.onFailure {
            Log.w(TAG, "Failed to register DNS NetworkCallback", it)
        }
    }

    private fun unregisterDnsCallback() {
        val cb = networkCallback ?: return
        networkCallback = null
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
        runCatching { cm.unregisterNetworkCallback(cb) }
    }

    private fun generateAuthToken(): String {
        val bytes = ByteArray(32)
        SecureRandom().nextBytes(bytes)
        return Base64.encodeToString(bytes, Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
    }

    private fun startPythonServerSerialized() {
        val existing = currentState
        if (existing is ServerState.Starting && instanceSessionId != 0L && instanceSessionId == activeSessionId.get()) {
            return
        }
        if (existing is ServerState.Running && existing.sessionId == activeSessionId.get() && instanceSessionId == existing.sessionId) {
            updateNotification(getString(R.string.notif_running, existing.port))
            publishState(existing)
            return
        }

        val sessionId = sessionCounter.incrementAndGet()
        instanceSessionId = sessionId
        activeSessionId.set(sessionId)
        publishState(ServerState.Starting)
        acquireWakeLock()

        lifecycleExecutor.execute {
            if (activeSessionId.get() != sessionId) {
                return@execute
            }
            try {
                if (!Python.isStarted()) {
                    Python.start(AndroidPlatform(applicationContext))
                }
                val py = Python.getInstance()
                val entry = py.getModule("nodemaster.android_entry")

                // Ensure any leftover server from a previous Service instance is fully stopped first.
                val stoppedPrev = entry.callAttr("stop_server", STOP_TIMEOUT_SEC).toBoolean()
                if (!stoppedPrev) {
                    throw IllegalStateException("上一个本地服务实例仍在退出，请稍后重试")
                }
                if (activeSessionId.get() != sessionId) {
                    return@execute
                }

                val dataDir = dataDirectory(applicationContext).absolutePath
                val token = generateAuthToken()
                val dnsServers = readActiveDnsServers()
                val pyDns: PyObject? = if (dnsServers.isNotEmpty()) {
                    PyObject.fromJava(dnsServers.toTypedArray())
                } else {
                    null
                }
                val actualPort = entry.callAttr(
                    "start_server",
                    dataDir,
                    token,
                    pyDns,
                    PREFERRED_PORT
                ).toInt()

                if (!pollHealthReady(actualPort, sessionId)) {
                    runCatching { entry.callAttr("stop_server", STOP_TIMEOUT_SEC) }
                    if (activeSessionId.get() != sessionId) {
                        return@execute
                    }
                    throw IllegalStateException("本机服务启动超时，/api/health 探活未通过")
                }

                if (activeSessionId.get() != sessionId) {
                    runCatching { entry.callAttr("stop_server", STOP_TIMEOUT_SEC) }
                    return@execute
                }

                val logPath = logFile(applicationContext).absolutePath
                // Serialize the ownership check and registration with onDestroy / ACTION_STOP.
                mainHandler.post {
                    if (activeSessionId.get() != sessionId) return@post
                    registerDnsCallback(sessionId)
                    runCatching { updateNotification(getString(R.string.notif_running, actualPort)) }
                        .onFailure { Log.w(TAG, "Failed to update foreground notification", it) }
                    publishState(ServerState.Running(actualPort, token, logPath, sessionId))
                }
            } catch (t: Throwable) {
                Log.e(TAG, "Failed to start NodeMaster backend", t)
                mainHandler.post {
                    if (!activeSessionId.compareAndSet(sessionId, 0L)) return@post
                    releaseWakeLock()
                    publishState(ServerState.Error(t.message ?: t.javaClass.simpleName))
                    ServiceCompat.stopForeground(this@NodeMasterService, ServiceCompat.STOP_FOREGROUND_REMOVE)
                    stopSelf()
                }
            }
        }
    }

    private fun pollHealthReady(port: Int, sessionId: Long): Boolean {
        val deadline = SystemClock.elapsedRealtime() + HEALTH_TIMEOUT_MS
        val url = URL("http://127.0.0.1:$port/api/health")
        while (SystemClock.elapsedRealtime() < deadline && activeSessionId.get() == sessionId) {
            var conn: HttpURLConnection? = null
            try {
                // Bypass system VPN/HTTP proxy explicitly for loopback health probe.
                conn = (url.openConnection(Proxy.NO_PROXY) as HttpURLConnection).apply {
                    requestMethod = "GET"
                    connectTimeout = 1000
                    readTimeout = 1000
                    useCaches = false
                }
                if (conn.responseCode == 200) {
                    return true
                }
            } catch (_: Exception) {
                // Retry until deadline
            } finally {
                conn?.disconnect()
            }
            try {
                Thread.sleep(150)
            } catch (_: InterruptedException) {
                return false
            }
        }
        return false
    }

    private fun scheduleSessionStop(targetSessionId: Long, reason: String) {
        // Atomically claim ownership of stopping targetSessionId.
        // If already superseded by a newer session (or already stopped), keep current state untouched.
        if (targetSessionId == 0L || !activeSessionId.compareAndSet(targetSessionId, 0L)) {
            return
        }
        val stopping = ServerState.Stopping(reason)
        publishState(stopping)
        lifecycleExecutor.execute {
            // If a newer Service instance already started a new session, NEVER stop it.
            if (activeSessionId.get() != 0L) {
                return@execute
            }
            val stoppedCleanly = runCatching {
                if (Python.isStarted()) {
                    Python.getInstance()
                        .getModule("nodemaster.android_entry")
                        .callAttr("stop_server", STOP_TIMEOUT_SEC)
                        .toBoolean()
                } else {
                    true
                }
            }.onFailure {
                Log.w(TAG, "Error stopping Python server", it)
            }.getOrDefault(false)

            mainHandler.post {
                if (activeSessionId.get() != 0L || currentState !== stopping) return@post
                if (stoppedCleanly) {
                    publishState(ServerState.Stopped(reason))
                } else {
                    publishState(ServerState.Error("本地服务停服超时，请稍后重试重启"))
                }
            }
        }
    }

    private fun shutdownAndStop(reason: String, startId: Int? = null) {
        val targetSession = if (instanceSessionId != 0L) instanceSessionId else activeSessionId.get()
        instanceSessionId = 0L
        unregisterDnsCallback()
        releaseWakeLock()
        scheduleSessionStop(targetSession, reason)
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        if (startId != null) {
            stopSelf(startId)
        } else {
            stopSelf()
        }
    }
}
