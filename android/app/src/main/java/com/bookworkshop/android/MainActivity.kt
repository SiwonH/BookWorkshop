package com.bookworkshop.android

import android.animation.ObjectAnimator
import android.animation.ValueAnimator
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.graphics.Rect
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.Process
import android.provider.Settings
import android.util.Base64
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.ViewTreeObserver
import android.view.inputmethod.InputMethodManager
import android.webkit.JavascriptInterface
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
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
import org.json.JSONObject
import java.io.File
import java.nio.charset.StandardCharsets
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    companion object {
        const val ACTION_OAUTH_RETURN = "com.bookworkshop.android.ACTION_OAUTH_RETURN"
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val workerExecutor: ExecutorService = Executors.newFixedThreadPool(4)

    private lateinit var rootContainer: FrameLayout
    private lateinit var loadingView: LinearLayout
    private lateinit var statusTextView: TextView
    private var webView: WebView? = null
    private var bridgeModule: PyObject? = null
    private var activeWebDir: File? = null
    private var lastImeVisible: Boolean = false
    private var legacyImeLayoutListener: ViewTreeObserver.OnGlobalLayoutListener? = null
    private var uiRevealed: Boolean = false
    private var emblemPulse: ObjectAnimator? = null
    private val revealFallbackRunnable = Runnable { revealWebViewIfPending() }

    private lateinit var backCallback: OnBackPressedCallback

    private fun parseColorSafe(raw: String?, fallback: Int): Int {
        val clean = raw?.trim().orEmpty()
        if (clean.isEmpty()) return fallback
        return try {
            Color.parseColor(clean)
        } catch (_: Exception) {
            fallback
        }
    }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    private fun revealWebViewIfPending() {
        if (uiRevealed) return
        uiRevealed = true
        mainHandler.removeCallbacks(revealFallbackRunnable)
        emblemPulse?.cancel()
        emblemPulse = null
        loadingView.animate()
            .alpha(0f)
            .setDuration(150L)
            .withEndAction {
                loadingView.visibility = View.GONE
                loadingView.alpha = 1f
                (loadingView.parent as? ViewGroup)?.removeView(loadingView)
                webView?.requestFocus(View.FOCUS_DOWN)
            }
            .start()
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
        fun restartInput() {
            mainHandler.post {
                val wv = webView ?: return@post
                try {
                    if (!wv.hasFocus()) {
                        wv.requestFocus()
                    }
                    val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
                    imm?.restartInput(wv)
                } catch (_: Exception) {
                }
            }
        }

        @JavascriptInterface
        fun setSystemBarColor(bgHex: String, isDark: Boolean) = setSystemBarColorInternal(bgHex, isDark)

        @JavascriptInterface
        fun saveLaunchTheme(
            bgHex: String,
            accentHex: String,
            textHex: String,
            mutedHex: String,
            isDark: Boolean,
        ) {
            try {
                getSharedPreferences("bw_launch_theme", Context.MODE_PRIVATE).edit()
                    .putString("bg_hex", bgHex.trim())
                    .putString("accent_hex", accentHex.trim())
                    .putString("text_hex", textHex.trim())
                    .putString("muted_hex", mutedHex.trim())
                    .putBoolean("is_dark", isDark)
                    .apply()
            } catch (_: Exception) {
            }
        }

        @JavascriptInterface
        fun notifyUiReady() {
            mainHandler.post { revealWebViewIfPending() }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val prefs = getSharedPreferences("bw_launch_theme", Context.MODE_PRIVATE)
        val savedBgHex = prefs.getString("bg_hex", "#F6E7EC") ?: "#F6E7EC"
        val savedAccentHex = prefs.getString("accent_hex", "#D46887") ?: "#D46887"
        val savedTextHex = prefs.getString("text_hex", "#342228") ?: "#342228"
        val savedMutedHex = prefs.getString("muted_hex", "#785B66") ?: "#785B66"
        val savedIsDark = prefs.getBoolean("is_dark", false)

        val bgColor = parseColorSafe(savedBgHex, Color.parseColor("#F6E7EC"))
        val accentColor = parseColorSafe(savedAccentHex, Color.parseColor("#D46887"))
        val textColor = parseColorSafe(savedTextHex, Color.parseColor("#342228"))
        val mutedColor = parseColorSafe(savedMutedHex, Color.parseColor("#785B66"))
        val softAccent = Color.argb(
            38,
            Color.red(accentColor),
            Color.green(accentColor),
            Color.blue(accentColor),
        )
        val borderAccent = Color.argb(
            110,
            Color.red(accentColor),
            Color.green(accentColor),
            Color.blue(accentColor),
        )

        rootContainer = FrameLayout(this)
        rootContainer.setBackgroundColor(bgColor)
        setSystemBarColorInternal(savedBgHex, savedIsDark)

        val emblemBadge = TextView(this).apply {
            text = "B"
            textSize = 26f
            typeface = Typeface.create(Typeface.SERIF, Typeface.BOLD)
            setTextColor(accentColor)
            gravity = Gravity.CENTER
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dp(16).toFloat()
                setColor(softAccent)
                setStroke(maxOf(1, dp(1)), borderAccent)
            }
            layoutParams = LinearLayout.LayoutParams(dp(56), dp(56))
        }

        val brandTitle = TextView(this).apply {
            text = "BookWorkshop"
            textSize = 15.5f
            typeface = Typeface.create(Typeface.SANS_SERIF, Typeface.BOLD)
            setTextColor(textColor)
            gravity = Gravity.CENTER
            setPadding(0, dp(14), 0, 0)
        }

        loadingView = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(bgColor)
            isClickable = true
            setPadding(dp(24), dp(24), dp(24), dp(24))
        }
        loadingView.addView(emblemBadge)
        loadingView.addView(brandTitle)
        statusTextView = TextView(this).apply {
            text = ""
            textSize = 12.5f
            setTextColor(mutedColor)
            gravity = Gravity.CENTER
            setPadding(0, dp(6), 0, 0)
        }
        loadingView.addView(statusTextView)
        emblemPulse = ObjectAnimator.ofFloat(emblemBadge, View.ALPHA, 1f, 0.58f).apply {
            duration = 900L
            repeatMode = ValueAnimator.REVERSE
            repeatCount = ValueAnimator.INFINITE
            start()
        }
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
            val bottom = maxOf(sysBars.bottom, ime.bottom)
            if (
                view.paddingLeft != sysBars.left ||
                view.paddingTop != sysBars.top ||
                view.paddingRight != sysBars.right ||
                view.paddingBottom != bottom
            ) {
                view.setPadding(sysBars.left, sysBars.top, sysBars.right, bottom)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                val imeVisible = insets.isVisible(WindowInsetsCompat.Type.ime()) && ime.bottom > sysBars.bottom
                if (imeVisible != lastImeVisible) {
                    lastImeVisible = imeVisible
                    notifyWebImeState(imeVisible)
                }
            }
            WindowInsetsCompat.CONSUMED
        }

        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) {
            val decor = window.decorView
            val listener = ViewTreeObserver.OnGlobalLayoutListener {
                val rect = Rect()
                decor.getWindowVisibleDisplayFrame(rect)
                val rootH = decor.height
                val imeVisible = rootH > 0 && (rootH - rect.bottom) > dp(140)
                if (imeVisible != lastImeVisible) {
                    lastImeVisible = imeVisible
                    notifyWebImeState(imeVisible)
                }
            }
            legacyImeLayoutListener = listener
            decor.viewTreeObserver.addOnGlobalLayoutListener(listener)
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
        bootPythonBackend()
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

    @SuppressLint("SetJavaScriptEnabled", "ClickableViewAccessibility")
    private fun setupAndShowWebView() {
        if (isFinishing || isDestroyed) return
        if (BuildConfig.DEBUG) {
            WebView.setWebContentsDebuggingEnabled(true)
        }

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
            isFocusable = true
            isFocusableInTouchMode = true
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.useWideViewPort = true
            settings.loadWithOverviewMode = true
            settings.setSupportZoom(false)
            settings.builtInZoomControls = false
            settings.displayZoomControls = false
            setOnTouchListener { v, event ->
                if (event.action == MotionEvent.ACTION_DOWN && !v.hasFocus()) {
                    v.requestFocus()
                }
                false
            }
            addJavascriptInterface(BookWorkshopJsBridge(), "BookWorkshopAndroid")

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
        wv.requestFocus(View.FOCUS_DOWN)
        uiRevealed = false
        mainHandler.removeCallbacks(revealFallbackRunnable)
        mainHandler.postDelayed(revealFallbackRunnable, 5000L)
        wv.clearCache(true)
        wv.loadUrl("https://appassets.androidplatform.net/assets/web/index.html")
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
        mainHandler.removeCallbacks(revealFallbackRunnable)
        emblemPulse?.cancel()
        emblemPulse = null
        legacyImeLayoutListener?.let { listener ->
            try {
                window.decorView.viewTreeObserver.removeOnGlobalLayoutListener(listener)
            } catch (_: Exception) {
            }
        }
        legacyImeLayoutListener = null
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
