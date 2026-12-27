package com.bookworkshop.android

import android.annotation.SuppressLint
import android.app.DownloadManager
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.os.Process
import android.provider.Settings
import android.text.TextUtils
import android.util.Base64
import android.view.Gravity
import android.view.View
import android.view.inputmethod.InputMethodManager
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.URLUtil
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.browser.customtabs.CustomTabsIntent
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.webkit.WebViewAssetLoader
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.nio.charset.StandardCharsets
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.zip.ZipFile

class MainActivity : AppCompatActivity() {

    companion object {
        const val ACTION_OAUTH_RETURN = "com.bookworkshop.android.ACTION_OAUTH_RETURN"
        private const val PREFS_NAME = "bookworkshop_client_prefs"
        private const val KEY_CLIENT_MODE = "client_mode"
        private const val KEY_SERVER_URL = "server_url"
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val workerExecutor: ExecutorService = Executors.newFixedThreadPool(4)

    private lateinit var rootContainer: FrameLayout
    private lateinit var loadingView: LinearLayout
    private lateinit var statusTextView: TextView
    private var webView: WebView? = null
    private var bridgeModule: PyObject? = null
    private var activeWebDir: File? = null
    private var activeRemoteServerUrl: String = ""
    private var lastImeVisible: Boolean = false

    private lateinit var backCallback: OnBackPressedCallback

    private fun clientPrefs() = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    private fun getSavedClientMode(): String {
        val raw = clientPrefs().getString(KEY_CLIENT_MODE, "local")?.trim()?.lowercase() ?: "local"
        return if (raw == "server") "server" else "local"
    }

    private fun getSavedServerUrl(): String {
        return clientPrefs().getString(KEY_SERVER_URL, "")?.trim()?.trimEnd('/') ?: ""
    }

    private fun restartActivityCleanly() {
        mainHandler.postDelayed({
            try {
                val intent = packageManager.getLaunchIntentForPackage(packageName)
                if (intent != null) {
                    intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
                    startActivity(intent)
                }
                finishAffinity()
            } catch (_: Exception) {
            }
            Process.killProcess(Process.myPid())
        }, 240L)
    }

    private fun hideKeyboardInternal() {
        mainHandler.post {
            try {
                WindowInsetsControllerCompat(window, rootContainer).hide(WindowInsetsCompat.Type.ime())
            } catch (_: Exception) {
            }
            try {
                val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
                imm?.hideSoftInputFromWindow(rootContainer.windowToken, 0)
            } catch (_: Exception) {
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun setSystemBarColorInternal(bgHex: String, isDark: Boolean) {
        mainHandler.post {
            try {
                val color = Color.parseColor(bgHex)
                rootContainer.setBackgroundColor(color)
                window.statusBarColor = color
                window.navigationBarColor = color
                WindowInsetsControllerCompat(window, window.decorView).apply {
                    isAppearanceLightStatusBars = !isDark
                    isAppearanceLightNavigationBars = !isDark
                }
            } catch (_: Exception) {
            }
        }
    }

    private fun probeServerHealthSync(serverUrl: String, timeoutMs: Int): Pair<Boolean, String> {
        val base = serverUrl.trim().trimEnd('/')
        if (!base.startsWith("http://") && !base.startsWith("https://")) {
            return Pair(false, "올바른 서버 주소가 아닙니다.")
        }
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL("$base/api/health").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                instanceFollowRedirects = true
                setRequestProperty("Accept", "application/json")
            }
            val code = conn.responseCode
            if (code != 200) {
                Pair(false, "HTTP $code")
            } else {
                val body = conn.inputStream.bufferedReader(StandardCharsets.UTF_8).use { it.readText() }
                if (body.contains("\"mode\"") && body.contains("\"server\"")) {
                    Pair(true, "")
                } else {
                    Pair(false, "BookWorkshop 서버 응답이 올바르지 않습니다.")
                }
            }
        } catch (exc: Exception) {
            Pair(false, exc.message ?: exc.toString())
        } finally {
            try {
                conn?.disconnect()
            } catch (_: Exception) {
            }
        }
    }

    private fun sendShellResult(reqId: String, payload: JSONObject) {
        val b64 = Base64.encodeToString(
            payload.toString().toByteArray(StandardCharsets.UTF_8),
            Base64.NO_WRAP,
        )
        val safeReqId = reqId.replace("'", "\\'")
        mainHandler.post {
            webView?.evaluateJavascript(
                "window.BW && window.BW._onAndroidShellResultBase64 && window.BW._onAndroidShellResultBase64('$safeReqId', '$b64');",
                null,
            )
        }
    }

    inner class AndroidShellBridge {
        @JavascriptInterface
        fun getShellInfo(): String {
            val obj = JSONObject()
            obj.put("platform", "android")
            obj.put("client_mode", getSavedClientMode())
            obj.put("server_url", getSavedServerUrl())
            obj.put("app_version", BuildConfig.BUNDLED_APP_VERSION)
            obj.put("android_version_code", BuildConfig.ANDROID_VERSION_CODE)
            return obj.toString()
        }

        @JavascriptInterface
        fun checkShellUpdateAsync(reqId: String, repo: String) {
            workerExecutor.execute {
                val res = JSONObject()
                res.put("update_target", "android_shell")
                res.put("current_version", BuildConfig.BUNDLED_APP_VERSION)
                res.put("android_version_code", BuildConfig.ANDROID_VERSION_CODE)
                try {
                    val cleanRepo = repo.trim()
                        .removePrefix("https://github.com/")
                        .removePrefix("http://github.com/")
                        .trim('/')
                    if (cleanRepo.isBlank()) {
                        res.put("ok", true)
                        res.put("configured", false)
                        res.put("has_update", false)
                        sendShellResult(reqId, res)
                        return@execute
                    }
                    if (!Regex("""^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$""").matches(cleanRepo)) {
                        res.put("ok", false)
                        res.put("error", "올바른 GitHub 저장소 형식이 아닙니다.")
                        sendShellResult(reqId, res)
                        return@execute
                    }
                    var conn: HttpURLConnection? = null
                    val code: Int
                    val bodyText: String
                    try {
                        conn = (URL("https://api.github.com/repos/$cleanRepo/releases/latest").openConnection() as HttpURLConnection).apply {
                            requestMethod = "GET"
                            connectTimeout = 10000
                            readTimeout = 10000
                            instanceFollowRedirects = true
                            setRequestProperty("Accept", "application/vnd.github+json")
                            setRequestProperty("User-Agent", "BookWorkshop-Android")
                        }
                        code = conn.responseCode
                        val stream = if (code in 200..299) conn.inputStream else conn.errorStream
                        bodyText = stream?.bufferedReader(StandardCharsets.UTF_8)?.use { it.readText() } ?: ""
                    } finally {
                        try {
                            conn?.disconnect()
                        } catch (_: Exception) {
                        }
                    }
                    if (code == 404) {
                        res.put("ok", true)
                        res.put("configured", true)
                        res.put("repo", cleanRepo)
                        res.put("has_update", false)
                        sendShellResult(reqId, res)
                        return@execute
                    }
                    if (code !in 200..299) {
                        res.put("ok", false)
                        res.put("error", "GitHub API 오류 (HTTP $code)")
                        sendShellResult(reqId, res)
                        return@execute
                    }
                    val rel = JSONObject(bodyText)
                    val tag = rel.optString("tag_name", "").trim()
                    val relBody = rel.optString("body", "")
                    val htmlUrl = rel.optString("html_url", "")
                    val assets = rel.optJSONArray("assets") ?: JSONArray()
                    val requiredCode = Regex("""android_min_code\s*[:=]\s*(\d+)""", RegexOption.IGNORE_CASE)
                        .find(relBody)?.groupValues?.get(1)?.toIntOrNull() ?: 0

                    var apkName = ""
                    var apkUrl = ""
                    var apkSize = 0L
                    for (i in 0 until assets.length()) {
                        val a = assets.optJSONObject(i) ?: continue
                        val name = a.optString("name", "")
                        val dl = a.optString("browser_download_url", "")
                        if (name == "BookWorkshop-android-debug.apk" && dl.startsWith("https://")) {
                            apkName = name
                            apkUrl = dl
                            apkSize = a.optLong("size", 0L)
                            break
                        }
                        if (apkUrl.isBlank() && name.lowercase().endsWith(".apk") && dl.startsWith("https://")) {
                            apkName = name
                            apkUrl = dl
                            apkSize = a.optLong("size", 0L)
                        }
                    }
                    val hasUpdate = requiredCode > BuildConfig.ANDROID_VERSION_CODE && apkUrl.startsWith("https://")
                    res.put("ok", true)
                    res.put("configured", true)
                    res.put("repo", cleanRepo)
                    res.put("has_update", hasUpdate)
                    res.put("latest_version", tag.trimStart('v', 'V'))
                    res.put("tag_name", tag)
                    res.put("release_url", htmlUrl)
                    res.put("release_notes", relBody)
                    res.put("update_type", if (hasUpdate) "apk" else "")
                    res.put("asset_name", apkName)
                    res.put("asset_size", apkSize)
                    res.put("download_url", apkUrl)
                    res.put("apk_download_url", apkUrl)
                    res.put("required_android_code", requiredCode)
                    sendShellResult(reqId, res)
                } catch (exc: Exception) {
                    res.put("ok", false)
                    res.put("error", "업데이트 확인 실패: ${exc.message ?: exc}")
                    sendShellResult(reqId, res)
                }
            }
        }

        @JavascriptInterface
        fun installShellUpdateAsync(reqId: String, apkUrl: String) {
            workerExecutor.execute {
                val res = JSONObject()
                try {
                    val cleanUrl = apkUrl.trim()
                    if (!cleanUrl.startsWith("https://")) {
                        res.put("ok", false)
                        res.put("error", "안전한 HTTPS APK 주소가 필요합니다.")
                        sendShellResult(reqId, res)
                        return@execute
                    }
                    val updatesDir = File(filesDir, "updates")
                    updatesDir.mkdirs()
                    val tmpFile = File(updatesDir, "BookWorkshop-update.apk.tmp")
                    val destApk = File(updatesDir, "BookWorkshop-update.apk")
                    if (tmpFile.exists()) tmpFile.delete()
                    var conn: HttpURLConnection? = null
                    try {
                        conn = (URL(cleanUrl).openConnection() as HttpURLConnection).apply {
                            requestMethod = "GET"
                            connectTimeout = 15000
                            readTimeout = 60000
                            instanceFollowRedirects = true
                            setRequestProperty("User-Agent", "BookWorkshop-Android")
                        }
                        val code = conn.responseCode
                        if (code !in 200..299) {
                            res.put("ok", false)
                            res.put("error", "APK 다운로드 실패 (HTTP $code)")
                            sendShellResult(reqId, res)
                            return@execute
                        }
                        conn.inputStream.use { input ->
                            tmpFile.outputStream().use { output ->
                                input.copyTo(output)
                            }
                        }
                    } finally {
                        try {
                            conn?.disconnect()
                        } catch (_: Exception) {
                        }
                    }
                    if (!tmpFile.isFile || tmpFile.length() < 1024L) {
                        tmpFile.delete()
                        res.put("ok", false)
                        res.put("error", "다운로드된 APK 파일이 비정상적으로 작습니다.")
                        sendShellResult(reqId, res)
                        return@execute
                    }
                    val hasManifest = try {
                        ZipFile(tmpFile).use { zf -> zf.getEntry("AndroidManifest.xml") != null }
                    } catch (_: Exception) {
                        false
                    }
                    if (!hasManifest) {
                        tmpFile.delete()
                        res.put("ok", false)
                        res.put("error", "유효한 APK 파일이 아닙니다.")
                        sendShellResult(reqId, res)
                        return@execute
                    }
                    if (destApk.exists()) destApk.delete()
                    if (!tmpFile.renameTo(destApk)) {
                        tmpFile.copyTo(destApk, overwrite = true)
                        tmpFile.delete()
                    }
                    val status = AndroidAppUpdater().installApk(destApk.absolutePath)
                    when (status) {
                        "needs_permission" -> {
                            res.put("ok", true)
                            res.put("needs_install_permission", true)
                            res.put("message", "안드로이드 설정에서 '이 출처 허용'을 켠 뒤 다시 「지금 업데이트」를 눌러 주세요.")
                        }
                        "launched" -> {
                            res.put("ok", true)
                            res.put("apk_installer_launched", true)
                            res.put("message", "안드로이드 설치 화면이 열렸습니다. '업데이트'를 눌러 완료하세요.")
                        }
                        else -> {
                            res.put("ok", false)
                            res.put("error", "APK 설치 화면을 열지 못했습니다: $status")
                        }
                    }
                    sendShellResult(reqId, res)
                } catch (exc: Exception) {
                    res.put("ok", false)
                    res.put("error", "APK 업데이트 실패: ${exc.message ?: exc}")
                    sendShellResult(reqId, res)
                }
            }
        }

        @JavascriptInterface
        fun setServerConfig(mode: String, url: String): Boolean {
            val cleanMode = if (mode.trim().lowercase() == "server") "server" else "local"
            val cleanUrl = url.trim().trimEnd('/')
            if (cleanMode == "server" && !cleanUrl.startsWith("http://") && !cleanUrl.startsWith("https://")) {
                return false
            }
            clientPrefs().edit()
                .putString(KEY_CLIENT_MODE, cleanMode)
                .putString(KEY_SERVER_URL, cleanUrl)
                .apply()
            restartActivityCleanly()
            return true
        }

        @JavascriptInterface
        fun switchToLocalMode(): Boolean {
            clientPrefs().edit().putString(KEY_CLIENT_MODE, "local").apply()
            restartActivityCleanly()
            return true
        }

        @JavascriptInterface
        fun switchToLocalModeWithGdrivePull(): Boolean {
            try {
                val globalDir = File(filesDir, "global")
                globalDir.mkdirs()
                File(globalDir, "pending_gdrive_pull.flag").writeText("1\n", StandardCharsets.UTF_8)
            } catch (_: Exception) {
            }
            clientPrefs().edit().putString(KEY_CLIENT_MODE, "local").apply()
            restartActivityCleanly()
            return true
        }

        @JavascriptInterface
        fun openRemoteUrl(): Boolean {
            val url = activeRemoteServerUrl
            if (url.isBlank()) return false
            mainHandler.post { webView?.loadUrl(url) }
            return true
        }

        @JavascriptInterface
        fun probeServerAsync() {
            val url = activeRemoteServerUrl
            workerExecutor.execute {
                val (ok, err) = probeServerHealthSync(url, 2000)
                val safeErr = err
                    .replace("\\", "\\\\")
                    .replace("'", "\\'")
                    .replace("\n", " ")
                    .replace("\r", " ")
                mainHandler.post {
                    webView?.evaluateJavascript(
                        "window.__bwProbeResult && window.__bwProbeResult($ok, '$safeErr');",
                        null,
                    )
                }
            }
        }

        @JavascriptInterface
        fun hideKeyboard() = hideKeyboardInternal()

        @JavascriptInterface
        fun setSystemBarColor(bgHex: String, isDark: Boolean) = setSystemBarColorInternal(bgHex, isDark)
    }

    inner class RemoteUiOnlyBridge {
        @JavascriptInterface
        fun hideKeyboard() = hideKeyboardInternal()

        @JavascriptInterface
        fun setSystemBarColor(bgHex: String, isDark: Boolean) = setSystemBarColorInternal(bgHex, isDark)
    }

    inner class AndroidBrowserOpener {
        fun open(url: String): Boolean {
            if (url.isBlank()) return false
            mainHandler.post { openExternalUrl(url) }
            return true
        }
    }

    inner class AndroidAppUpdater {
        fun restartApp(): Boolean {
            mainHandler.postDelayed({
                try {
                    val intent = packageManager.getLaunchIntentForPackage(packageName)
                    if (intent != null) {
                        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
                        startActivity(intent)
                    }
                    finishAffinity()
                } catch (_: Exception) {
                }
                Process.killProcess(Process.myPid())
            }, 280L)
            return true
        }

        fun installApk(apkPath: String): String {
            val apkFile = File(apkPath)
            if (!apkFile.isFile) return "missing_file"
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && !packageManager.canRequestPackageInstalls()) {
                mainHandler.post {
                    try {
                        val settingsIntent = Intent(
                            Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                            Uri.parse("package:$packageName"),
                        ).apply {
                            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        }
                        startActivity(settingsIntent)
                    } catch (_: Exception) {
                    }
                }
                return "needs_permission"
            }
            return try {
                val apkUri = FileProvider.getUriForFile(
                    this@MainActivity,
                    "${packageName}.fileprovider",
                    apkFile,
                )
                mainHandler.post {
                    try {
                        val installIntent = Intent(Intent.ACTION_VIEW).apply {
                            setDataAndType(apkUri, "application/vnd.android.package-archive")
                            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
                        }
                        startActivity(installIntent)
                    } catch (_: Exception) {
                    }
                }
                "launched"
            } catch (exc: Exception) {
                "error:${exc.message ?: exc}"
            }
        }
    }

    inner class BookWorkshopJsBridge {
        @JavascriptInterface
        fun invoke(reqId: String, method: String, argsJson: String) {
            workerExecutor.execute {
                val mod = bridgeModule
                val responseJson = if (mod == null) {
                    """{"ok":false,"error":"안드로이드 백엔드가 아직 초기화되지 않았습니다."}"""
                } else {
                    try {
                        mod.callAttr("dispatch_api", method, argsJson).toString()
                    } catch (exc: Exception) {
                        val safeMsg = (exc.message ?: exc.toString())
                            .replace("\\", "\\\\")
                            .replace("\"", "\\\"")
                            .replace("\n", " ")
                        """{"ok":false,"error":"$safeMsg"}"""
                    }
                }
                val b64 = Base64.encodeToString(
                    responseJson.toByteArray(StandardCharsets.UTF_8),
                    Base64.NO_WRAP,
                )
                val safeReqId = reqId.replace("'", "\\'")
                mainHandler.post {
                    webView?.evaluateJavascript(
                        "window.BW && window.BW._onAndroidResultBase64 && window.BW._onAndroidResultBase64('$safeReqId', '$b64');",
                        null,
                    )
                }
            }
        }

        @JavascriptInterface
        fun hideKeyboard() = hideKeyboardInternal()

        @JavascriptInterface
        fun setSystemBarColor(bgHex: String, isDark: Boolean) = setSystemBarColorInternal(bgHex, isDark)
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        rootContainer = FrameLayout(this)
        rootContainer.setBackgroundColor(Color.parseColor("#FAF6F7"))

        loadingView = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(48, 48, 48, 48)
        }
        loadingView.addView(ProgressBar(this))
        statusTextView = TextView(this).apply {
            text = getString(R.string.loading_message)
            textSize = 15f
            setTextColor(Color.parseColor("#333333"))
            gravity = Gravity.CENTER
            setPadding(0, 32, 0, 0)
        }
        loadingView.addView(statusTextView)
        rootContainer.addView(
            loadingView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )

        ViewCompat.setOnApplyWindowInsetsListener(rootContainer) { view, insets ->
            val sysBars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            val imeVisible = insets.isVisible(WindowInsetsCompat.Type.ime()) && ime.bottom > sysBars.bottom
            val bottom = maxOf(sysBars.bottom, ime.bottom)
            view.setPadding(sysBars.left, sysBars.top, sysBars.right, bottom)
            if (imeVisible != lastImeVisible) {
                lastImeVisible = imeVisible
                notifyWebImeState(imeVisible)
            }
            WindowInsetsCompat.CONSUMED
        }

        setContentView(rootContainer)

        backCallback = object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                val activeWeb = webView
                if (activeWeb == null) {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                    return
                }
                activeWeb.evaluateJavascript(
                    "(function(){ return Boolean(window.BW && window.BW.app && window.BW.app.handleAndroidBack && window.BW.app.handleAndroidBack()); })()",
                ) { result ->
                    if (result != "true") {
                        isEnabled = false
                        onBackPressedDispatcher.onBackPressed()
                    }
                }
            }
        }
        onBackPressedDispatcher.addCallback(this, backCallback)

        val savedMode = getSavedClientMode()
        val savedServerUrl = getSavedServerUrl()
        if (savedMode == "server" && (savedServerUrl.startsWith("http://") || savedServerUrl.startsWith("https://"))) {
            activeRemoteServerUrl = savedServerUrl
            statusTextView.text = "서버에 연결하는 중…"
            workerExecutor.execute {
                val (ok, err) = probeServerHealthSync(savedServerUrl, 1500)
                mainHandler.post {
                    setupAndShowRemoteServerWebView(savedServerUrl, startWithConnecting = !ok, initialError = err)
                }
            }
        } else {
            bootPythonBackend()
        }
    }

    private fun notifyWebImeState(imeVisible: Boolean) {
        mainHandler.post {
            webView?.evaluateJavascript(
                "window.BW && window.BW._onAndroidImeChanged && window.BW._onAndroidImeChanged($imeVisible);",
                null,
            )
        }
    }

    private fun readOptionalOAuthAsset(): String? {
        return try {
            assets.open("oauth_client_secret.json")
                .bufferedReader(StandardCharsets.UTF_8)
                .use { it.readText() }
        } catch (_: Exception) {
            null
        }
    }

    private fun parseVersionNums(ver: String): List<Int> {
        val nums = Regex("""\d+""").findAll(ver).map { it.value.toIntOrNull() ?: 0 }.toList()
        return if (nums.isNotEmpty()) nums else listOf(0)
    }

    private fun isVersionGte(candidate: String, baseline: String): Boolean {
        val a = parseVersionNums(candidate)
        val b = parseVersionNums(baseline)
        val width = maxOf(a.size, b.size)
        for (i in 0 until width) {
            val av = if (i < a.size) a[i] else 0
            val bv = if (i < b.size) b[i] else 0
            if (av != bv) return av > bv
        }
        return true
    }

    private fun readBundleAppVersion(bundleRoot: File): String {
        val initFile = File(bundleRoot, "app/__init__.py")
        if (!initFile.isFile) return "0.0.0"
        return try {
            val text = initFile.readText(Charsets.UTF_8)
            val m = Regex("""APP_VERSION\s*=\s*["']([^"']+)["']""").find(text)
            m?.groupValues?.get(1)?.trim() ?: "0.0.0"
        } catch (_: Exception) {
            "0.0.0"
        }
    }

    private fun isValidBundleDir(bundleRoot: File): Boolean {
        val appDir = File(bundleRoot, "app")
        return File(appDir, "__init__.py").isFile &&
            File(appDir, "main.py").isFile &&
            File(appDir, "android_bridge.py").isFile &&
            File(appDir, "web/index.html").isFile
    }

    private fun resolveBundleCandidates(): List<Pair<String, File?>> {
        val bundlesDir = File(filesDir, "global/bundles").canonicalFile
        val activeFile = File(bundlesDir, "active.json")
        val bundledVer = BuildConfig.BUNDLED_APP_VERSION
        val result = mutableListOf<Pair<String, File?>>()
        val seen = mutableSetOf<String>()
        if (activeFile.isFile) {
            try {
                val obj = JSONObject(activeFile.readText(Charsets.UTF_8))
                for ((kind, key) in listOf("active" to "dir", "previous" to "previous_dir")) {
                    val sub = obj.optString(key, "").trim()
                    if (sub.isEmpty()) continue
                    val cand = File(bundlesDir, sub).canonicalFile
                    if (!cand.path.startsWith(bundlesDir.path + File.separator)) continue
                    if (cand.path in seen || !isValidBundleDir(cand)) continue
                    if (isVersionGte(readBundleAppVersion(cand), bundledVer)) {
                        result.add(kind to cand)
                        seen.add(cand.path)
                    }
                }
            } catch (_: Exception) {
            }
        }
        result.add("bundled" to null)
        return result
    }

    private fun disableBrokenBundle(failedKind: String, failedDir: File) {
        val bundlesDir = File(filesDir, "global/bundles")
        val activeFile = File(bundlesDir, "active.json")
        if (!activeFile.isFile) return
        val bundledVer = BuildConfig.BUNDLED_APP_VERSION
        try {
            val obj = JSONObject(activeFile.readText(Charsets.UTF_8))
            if (failedKind == "active" && obj.optString("dir", "") == failedDir.name) {
                val prevName = obj.optString("previous_dir", "").trim()
                val prevDir = File(bundlesDir, prevName)
                if (
                    prevName.isNotEmpty() &&
                    prevName != failedDir.name &&
                    isValidBundleDir(prevDir) &&
                    isVersionGte(readBundleAppVersion(prevDir), bundledVer)
                ) {
                    obj.put("dir", prevName)
                    obj.put("version", readBundleAppVersion(prevDir))
                    obj.put("previous_dir", "")
                } else {
                    obj.put("dir", "")
                    obj.put("version", "")
                }
                activeFile.writeText(obj.toString(2) + "\n", Charsets.UTF_8)
            } else if (failedKind == "previous" && obj.optString("previous_dir", "") == failedDir.name) {
                obj.put("previous_dir", "")
                activeFile.writeText(obj.toString(2) + "\n", Charsets.UTF_8)
            }
        } catch (_: Exception) {
        }
    }

    private fun purgeAppModulesInPython(py: Python) {
        val sys = py.getModule("sys")
        val modules = sys.get("modules") ?: return
        val keys = py.builtins.callAttr("list", modules.callAttr("keys")).asList()
        for (k in keys) {
            val name = k.toString()
            if (name == "app" || name.startsWith("app.")) {
                modules.callAttr("pop", name, null)
            }
        }
        py.getModule("importlib").callAttr("invalidate_caches")
    }

    private fun setPythonCandidatePath(py: Python, candDir: File?, allCandidatePaths: Set<String>) {
        val sysPath = py.getModule("sys").get("path") ?: return
        val current = py.builtins.callAttr("list", sysPath).asList()
        for (item in current) {
            val s = item.toString()
            if (s in allCandidatePaths) {
                try {
                    sysPath.callAttr("remove", s)
                } catch (_: Exception) {
                }
            }
        }
        if (candDir != null) {
            sysPath.callAttr("insert", 0, candDir.absolutePath)
        }
    }

    private fun bootPythonBackend() {
        workerExecutor.execute {
            try {
                if (!Python.isStarted()) {
                    Python.start(AndroidPlatform(this))
                }
                val py = Python.getInstance()
                val bundledSecret = readOptionalOAuthAsset()
                val candidates = resolveBundleCandidates()
                val allCandidatePaths = candidates.mapNotNull { it.second?.absolutePath }.toSet()
                var lastExc: Exception? = null
                var loadedMod: PyObject? = null
                var chosenWebDir: File? = null

                for ((kind, candDir) in candidates) {
                    try {
                        setPythonCandidatePath(py, candDir, allCandidatePaths)
                        purgeAppModulesInPython(py)
                        val mod = py.getModule("app.android_bridge")
                        mod.callAttr(
                            "init_android_backend",
                            filesDir.absolutePath,
                            AndroidBrowserOpener(),
                            bundledSecret,
                            AndroidAppUpdater(),
                            BuildConfig.ANDROID_VERSION_CODE,
                        )
                        loadedMod = mod
                        chosenWebDir = candDir?.let { File(it, "app/web") }
                        break
                    } catch (exc: Exception) {
                        lastExc = exc
                        if (candDir != null) {
                            disableBrokenBundle(kind, candDir)
                        }
                    }
                }

                if (loadedMod == null) {
                    throw lastExc ?: IllegalStateException("BookWorkshop 앱 모듈을 불러올 수 없습니다.")
                }
                bridgeModule = loadedMod
                activeWebDir = chosenWebDir
                mainHandler.post { setupAndShowWebView() }
            } catch (exc: Exception) {
                mainHandler.post {
                    statusTextView.text = "Python 백엔드 초기화 실패:\n${exc.message ?: exc}"
                }
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupAndShowWebView() {
        if (isFinishing || isDestroyed) return

        val assetLoaderBuilder = WebViewAssetLoader.Builder()
        val bundleWeb = activeWebDir
        if (bundleWeb != null && bundleWeb.isDirectory) {
            assetLoaderBuilder.addPathHandler(
                "/assets/web/",
                WebViewAssetLoader.InternalStoragePathHandler(this, bundleWeb),
            )
        }
        val assetLoader = assetLoaderBuilder
            .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(this))
            .build()

        val wv = WebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.useWideViewPort = true
            settings.loadWithOverviewMode = true
            addJavascriptInterface(BookWorkshopJsBridge(), "BookWorkshopAndroid")
            addJavascriptInterface(AndroidShellBridge(), "BookWorkshopAndroidShell")

            webViewClient = object : WebViewClient() {
                override fun shouldInterceptRequest(
                    view: WebView,
                    request: WebResourceRequest,
                ): WebResourceResponse? {
                    return assetLoader.shouldInterceptRequest(request.url)
                }

                override fun shouldOverrideUrlLoading(
                    view: WebView,
                    request: WebResourceRequest,
                ): Boolean {
                    val uri = request.url
                    if (uri.host == "appassets.androidplatform.net") {
                        return false
                    }
                    if (uri.scheme == "http" || uri.scheme == "https") {
                        openExternalUrl(uri.toString())
                        return true
                    }
                    return false
                }
            }
        }

        webView = wv
        rootContainer.addView(
            wv,
            0,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )
        loadingView.visibility = View.GONE
        wv.clearCache(true)
        wv.loadUrl("https://appassets.androidplatform.net/assets/web/index.html")
    }

    private fun buildRemoteConnectingHtml(serverUrl: String, detail: String): String {
        val safeUrl = TextUtils.htmlEncode(serverUrl)
        val safeDetail = TextUtils.htmlEncode(if (detail.isNotBlank()) detail else "서버 응답을 기다리는 중…")
        return """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>서버 연결 중</title>
<style>
  * { box-sizing:border-box; }
  body { margin:0; padding:24px; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#FAF6F7; color:#2c2225; font-family:-apple-system,BlinkMacSystemFont,"Noto Sans KR",sans-serif; }
  .card { width:100%; max-width:390px; background:#fff; border:1px solid #e7d8dd; border-radius:20px; padding:24px;
          box-shadow:0 10px 28px rgba(44,34,37,.08); }
  .head { display:flex; align-items:center; gap:12px; margin-bottom:10px; }
  .spinner { width:22px; height:22px; border-radius:50%; border:3px solid #f0dce2; border-top-color:#e06c88;
             animation:spin 0.9s linear infinite; flex-shrink:0; }
  @keyframes spin { to { transform:rotate(360deg); } }
  h1 { margin:0; font-size:18px; }
  .url { margin:4px 0 8px; font-size:12.5px; color:#6c5960; word-break:break-all; }
  .status { padding:10px 12px; border-radius:10px; background:#faf3f5; border:1px solid #eddce1;
            font-size:13px; color:#5b484f; line-height:1.5; margin-bottom:14px; }
  button { width:100%; padding:12px; border-radius:10px; font-size:14px; font-weight:700; cursor:pointer; margin-top:8px; border:none; }
  .pri { background:#e06c88; color:#fff; }
  .sec { background:#f4ecee; color:#2c2225; border:1px solid #dfd0d5; }
  .addr { display:flex; gap:8px; margin-top:14px; }
  input { flex:1; padding:10px 12px; border:1px solid #d9c5cb; border-radius:10px; font-size:14px; }
  .addr-btn { width:auto; margin-top:0; padding:10px 14px; white-space:nowrap; }
</style></head><body>
<div class="card">
  <div class="head"><div class="spinner"></div><h1>서버에 연결하는 중…</h1></div>
  <div class="url">$safeUrl</div>
  <div class="status" id="statusText">자동으로 3초마다 재시도합니다.<br>$safeDetail</div>
  <button class="pri" onclick="BookWorkshopAndroidShell.switchToLocalModeWithGdrivePull()">☁️ 로컬 전환 + Google Drive 최신본 받기</button>
  <button class="sec" onclick="BookWorkshopAndroidShell.switchToLocalMode()">💻 로컬 모드로 전환</button>
  <button class="sec" onclick="BookWorkshopAndroidShell.openRemoteUrl()">📡 오프라인 캐시로 열기</button>
  <div class="addr">
    <input id="srvUrl" type="url" value="$safeUrl" placeholder="https://book.example.com">
    <button class="sec addr-btn" onclick="BookWorkshopAndroidShell.setServerConfig('server', document.getElementById('srvUrl').value)">🌐 변경</button>
  </div>
</div>
<script>
  (function () {
    var attempts = 0;
    var statusEl = document.getElementById("statusText");
    window.__bwProbeResult = function (ok, err) {
      if (ok) {
        if (statusEl) statusEl.textContent = "서버에 연결되었습니다! 작업실을 여는 중…";
        BookWorkshopAndroidShell.openRemoteUrl();
        return;
      }
      if (statusEl) statusEl.textContent = "자동으로 3초마다 재시도합니다 (" + attempts + "회 실패). " + (err || "");
    };
    function tick() {
      attempts += 1;
      if (statusEl) statusEl.textContent = "서버 연결 재시도 중 (" + attempts + "회)…";
      BookWorkshopAndroidShell.probeServerAsync();
    }
    setTimeout(tick, 1200);
    setInterval(tick, 3000);
  })();
</script>
</body></html>"""
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupAndShowRemoteServerWebView(
        serverUrl: String,
        startWithConnecting: Boolean = false,
        initialError: String = "",
    ) {
        if (isFinishing || isDestroyed) return
        val serverHost = try {
            Uri.parse(serverUrl).host?.lowercase() ?: ""
        } catch (_: Exception) {
            ""
        }
        val cookieManager = CookieManager.getInstance()
        cookieManager.setAcceptCookie(true)

        val wv = WebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.cacheMode = WebSettings.LOAD_DEFAULT
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.useWideViewPort = true
            settings.loadWithOverviewMode = true
            cookieManager.setAcceptThirdPartyCookies(this, true)
            addJavascriptInterface(AndroidShellBridge(), "BookWorkshopAndroidShell")
            addJavascriptInterface(RemoteUiOnlyBridge(), "BookWorkshopAndroid")

            setDownloadListener { url, userAgent, contentDisposition, mimeType, _ ->
                try {
                    val req = DownloadManager.Request(Uri.parse(url))
                    val cookies = CookieManager.getInstance().getCookie(url)
                    if (!cookies.isNullOrBlank()) {
                        req.addRequestHeader("Cookie", cookies)
                    }
                    if (!userAgent.isNullOrBlank()) {
                        req.addRequestHeader("User-Agent", userAgent)
                    }
                    req.setMimeType(mimeType)
                    val fname = URLUtil.guessFileName(url, contentDisposition, mimeType)
                    req.setTitle(fname)
                    req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                    req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, fname)
                    val dm = getSystemService(Context.DOWNLOAD_SERVICE) as? DownloadManager
                    dm?.enqueue(req)
                } catch (_: Exception) {
                    openExternalUrl(url)
                }
            }

            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(
                    view: WebView,
                    request: WebResourceRequest,
                ): Boolean {
                    val uri = request.url
                    val host = uri.host?.lowercase() ?: ""
                    val scheme = uri.scheme?.lowercase() ?: ""
                    if (host == serverHost || host.endsWith(".cloudflareaccess.com") || host == "cloudflareaccess.com") {
                        return false
                    }
                    if (scheme == "http" || scheme == "https") {
                        openExternalUrl(uri.toString())
                        return true
                    }
                    return false
                }

                override fun onReceivedError(
                    view: WebView,
                    request: WebResourceRequest,
                    error: WebResourceError,
                ) {
                    super.onReceivedError(view, request, error)
                    if (request.isForMainFrame) {
                        val desc = error.description?.toString() ?: "네트워크 오류"
                        view.loadDataWithBaseURL(
                            null,
                            buildRemoteConnectingHtml(serverUrl, desc),
                            "text/html",
                            "UTF-8",
                            null,
                        )
                    }
                }
            }
        }

        webView = wv
        rootContainer.addView(
            wv,
            0,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            ),
        )
        loadingView.visibility = View.GONE
        if (startWithConnecting) {
            wv.loadDataWithBaseURL(
                null,
                buildRemoteConnectingHtml(serverUrl, initialError),
                "text/html",
                "UTF-8",
                null,
            )
        } else {
            wv.loadUrl(serverUrl)
        }
    }

    private fun openExternalUrl(url: String) {
        val uri = Uri.parse(url)
        try {
            val customTabs = CustomTabsIntent.Builder().build()
            customTabs.launchUrl(this, uri)
        } catch (_: Exception) {
            try {
                startActivity(Intent(Intent.ACTION_VIEW, uri))
            } catch (_: Exception) {
                // Ignore if no browser is available on the device
            }
        }
    }

    private fun notifyWebAuthResume() {
        mainHandler.post {
            webView?.evaluateJavascript(
                "window.BW && window.BW.app && window.BW.app.syncGdriveAuthOnResume && window.BW.app.syncGdriveAuthOnResume();",
                null,
            )
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (intent.action == ACTION_OAUTH_RETURN || intent.data?.scheme == "bookworkshop") {
            notifyWebAuthResume()
        }
    }

    override fun onResume() {
        super.onResume()
        notifyWebAuthResume()
    }

    override fun onPause() {
        super.onPause()
        val mod = bridgeModule ?: return
        workerExecutor.execute {
            try {
                mod.callAttr("flush_android_backend")
            } catch (_: Exception) {
            }
        }
    }

    override fun onDestroy() {
        val mod = bridgeModule
        bridgeModule = null
        if (mod != null) {
            try {
                mod.callAttr("shutdown_android_backend")
            } catch (_: Exception) {
            }
        }
        webView?.destroy()
        webView = null
        workerExecutor.shutdown()
        super.onDestroy()
    }
}
