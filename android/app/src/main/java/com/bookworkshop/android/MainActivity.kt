package com.bookworkshop.android

import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Base64
import android.view.Gravity
import android.view.View
import android.view.inputmethod.InputMethodManager
import android.webkit.JavascriptInterface
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.browser.customtabs.CustomTabsIntent
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.webkit.WebViewAssetLoader
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.nio.charset.StandardCharsets
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private val mainHandler = Handler(Looper.getMainLooper())
    private val workerExecutor: ExecutorService = Executors.newFixedThreadPool(4)

    private lateinit var rootContainer: FrameLayout
    private lateinit var loadingView: LinearLayout
    private lateinit var statusTextView: TextView
    private var webView: WebView? = null
    private var bridgeModule: PyObject? = null
    private var lastImeVisible: Boolean = false

    private lateinit var backCallback: OnBackPressedCallback

    inner class AndroidBrowserOpener {
        fun open(url: String): Boolean {
            if (url.isBlank()) return false
            mainHandler.post { openExternalUrl(url) }
            return true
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
        fun hideKeyboard() {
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
        @JavascriptInterface
        fun setSystemBarColor(bgHex: String, isDark: Boolean) {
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

    private fun bootPythonBackend() {
        workerExecutor.execute {
            try {
                if (!Python.isStarted()) {
                    Python.start(AndroidPlatform(this))
                }
                val py = Python.getInstance()
                val mod = py.getModule("app.android_bridge")
                val bundledSecret = readOptionalOAuthAsset()
                mod.callAttr("init_android_backend", filesDir.absolutePath, AndroidBrowserOpener(), bundledSecret)
                bridgeModule = mod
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

        val assetLoader = WebViewAssetLoader.Builder()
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
