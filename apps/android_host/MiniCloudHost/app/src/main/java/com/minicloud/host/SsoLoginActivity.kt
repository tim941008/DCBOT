package com.minicloud.host

import android.annotation.SuppressLint
import android.content.Intent
import android.graphics.Bitmap
import android.net.Uri
import android.os.Bundle
import android.view.ViewGroup
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity

/**
 * Moodle SSO 登入頁：載入 launch.php，使用者在學校 SSO 頁面輸入帳密，
 * 登入成功後頁面會跳轉 dcbot://token=...，在此攔截並回傳 MainActivity。
 * 密碼只進學校頁面，App 不讀取、不保存。
 */
class SsoLoginActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private var finished = false

    companion object {
        const val EXTRA_TOKEN_LINK = "token_link"
        private const val LAUNCH_URL =
            "https://moodle2.ntust.edu.tw/admin/tool/mobile/launch.php" +
                "?service=moodle_mobile_app&passport=dcbot&urlscheme=dcbot&confirmed=1"
        // 只允許 Moodle 與台科大 SSO 網域（含其子網域）
        private val ALLOWED_HOSTS = setOf("moodle2.ntust.edu.tw", "ssoam2.ntust.edu.tw")

        fun isAllowedHost(host: String?): Boolean {
            if (host.isNullOrBlank()) return false
            val h = host.lowercase()
            return h in ALLOWED_HOSTS || h.endsWith(".ntust.edu.tw")
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        webView = WebView(this).apply {
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.cacheMode = WebSettings.LOAD_DEFAULT
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(
                    view: WebView?,
                    request: WebResourceRequest?
                ): Boolean {
                    val url = request?.url?.toString() ?: return true
                    return handleUrl(url)
                }

                @Deprecated("Deprecated in Java")
                override fun shouldOverrideUrlLoading(view: WebView?, url: String?): Boolean {
                    if (url.isNullOrBlank()) return true
                    return handleUrl(url)
                }

                override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                    if (!url.isNullOrBlank() && url.startsWith("dcbot://")) {
                        handleUrl(url)
                    }
                }
            }
        }
        setContentView(webView)
        webView.loadUrl(LAUNCH_URL)
    }

    /** 回傳 true 表示已攔截（不讓 WebView 繼續載入）。 */
    private fun handleUrl(url: String): Boolean {
        if (url.startsWith("dcbot://")) {
            if (!finished) {
                finished = true
                setResult(RESULT_OK, Intent().putExtra(EXTRA_TOKEN_LINK, url))
                finish()
            }
            return true
        }
        val host = try {
            Uri.parse(url).host
        } catch (_: Exception) {
            null
        }
        if (!isAllowedHost(host)) {
            Toast.makeText(this, "已阻擋非學校網域的跳轉", Toast.LENGTH_SHORT).show()
            return true
        }
        return false
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (webView.canGoBack()) {
            webView.goBack()
        } else {
            @Suppress("DEPRECATION")
            super.onBackPressed()
        }
    }

    override fun onDestroy() {
        webView.stopLoading()
        webView.destroy()
        super.onDestroy()
    }
}
