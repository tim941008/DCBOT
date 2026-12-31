package com.minicloud.host

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.provider.Settings
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.text.InputType
import android.view.View
import android.widget.EditText
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.FileProvider
import androidx.lifecycle.lifecycleScope
import com.minicloud.host.databinding.ActivityMainBinding
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.io.File
import java.io.FileOutputStream

data class HostStatus(
    val online: Boolean,
    val botRunning: Boolean = false,
    val mcpRunning: Boolean = false,
    val tunnelRunning: Boolean = false,
    val tunnelMode: String = "off",
    val mcpUrl: String = "",
    val entry: String = "main.py",
    val uptimeSec: Int = 0,
    val mcpUptimeSec: Int = 0,
    val tunnelUptimeSec: Int = 0,
    val restarts: Int = 0,
    val voiceReady: Boolean? = null,
    val busyTask: String? = null,
    val autoDeploy: Boolean = true,
    val deployedSha: String = "",
    val lastCheck: String = "",
    val apiVersion: Int = 1,
    val memUsedMb: Int = 0,
    val memTotalMb: Int = 0,
    val memPercent: Double = 0.0,
    val diskFreeGb: Double = 0.0,
    val load1m: Double? = null,
    val batteryPct: Int? = null,
    val batteryTemp: Double? = null,
    val logs: List<String> = emptyList()
)

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private val hostBaseUrl = "http://127.0.0.1:8080"
    private val startCmd = "cd ~/DCBot && termux-wake-lock && python run_host.py"
    private val upgradeHostCmd = "cp -f /sdcard/DCBot/run_host.py ~/DCBot/ && pkill -f run_host.py; cd ~/DCBot && termux-wake-lock && python run_host.py"
    private var currentLanUrl: String? = null
    private var currentTailscaleUrl: String? = null
    private var currentMcpUrl: String? = null
    private var logFilter: String = "all"
    private var lastLogs: List<String> = emptyList()

    private var lastHostOnline = false
    private var lastApiVersion = 1
    private var currentEntryScript = "main.py"
    private var suppressSwitchListener = false
    private var suppressAutoDeployListener = false
    private var pendingSwitchTarget: Boolean? = null

    private val ssoLoginLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK) {
            val link = result.data?.getStringExtra(SsoLoginActivity.EXTRA_TOKEN_LINK)
            if (!link.isNullOrBlank()) {
                submitMoodleBind(link)
            }
        }
    }
    private var pendingSwitchUntilMs: Long = 0L

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        binding.tvAppVersion.text = "目前版本：v${currentVersionName()}"
        setupButtons()
        refreshNetworkUrls()
        startPollingLoop()
    }

    override fun onResume() {
        super.onResume()
        refreshNetworkUrls()
    }

    private fun setupButtons() {
        binding.switchBotPower.setOnCheckedChangeListener { _, isChecked ->
            if (suppressSwitchListener) return@setOnCheckedChangeListener
            if (isChecked) {
                if (lastHostOnline) {
                    markPendingSwitch(true)
                    binding.tvSwitchHint.text = "正在啟動 DC 機器人..."
                    sendAction("start", "已開啟 DC 機器人")
                } else {
                    setSwitchCheckedSilently(false)
                    launchTermuxWithCommand(startCmd, "Termux 啟動指令")
                }
            } else {
                if (lastHostOnline) {
                    markPendingSwitch(false)
                    binding.tvSwitchHint.text = "正在停止 DC 機器人..."
                    sendAction("stop", "已停止 DC 機器人")
                }
            }
        }

        binding.btnRestart.setOnClickListener {
            markPendingSwitch(true)
            sendAction("restart", "正在重啟 DC 機器人...")
        }
        binding.btnClearLogs.setOnClickListener { sendAction("clear", "日誌已清除") }
        binding.btnCopyLogs.setOnClickListener { copyText("機器人日誌", binding.tvLogs.text.toString()) }
        binding.btnGithubUpdate.setOnClickListener {
            if (!lastHostOnline || lastApiVersion < 3) {
                Toast.makeText(this, "請先升級手機上的 run_host.py 至最新版", Toast.LENGTH_LONG).show()
            } else {
                sendAction("github-update", "正在從 GitHub 拉取最新程式碼...")
            }
        }
        binding.switchAutoDeploy.setOnCheckedChangeListener { _, isChecked ->
            if (suppressAutoDeployListener) return@setOnCheckedChangeListener
            if (!lastHostOnline || lastApiVersion < 3) {
                setAutoDeployCheckedSilently(!isChecked)
                Toast.makeText(this, "請先升級手機上的 run_host.py 至最新版", Toast.LENGTH_LONG).show()
                return@setOnCheckedChangeListener
            }
            val body = JSONObject().put("enabled", isChecked).toString()
            sendAction("auto-deploy", if (isChecked) "已開啟自動部署" else "已關閉自動部署", body)
        }
        binding.btnSyncCode.setOnClickListener {
            runMaintenanceEndpoint("sync", "已開始同步最新程式碼與課表字型")
        }
        binding.btnFixVoice.setOnClickListener {
            runMaintenanceEndpoint("fix-voice", "已開始安裝 davey 語音套件（約 1~3 分鐘）")
        }
        binding.btnChangeEntry.setOnClickListener {
            showEntryScriptDialog()
        }
        binding.btnUpgradeHost.setOnClickListener {
            launchTermuxWithCommand(upgradeHostCmd, "升級主機腳本指令")
        }

        binding.btnCopyLan.setOnClickListener {
            currentLanUrl?.let { copyText("區網控制台網址", it) }
        }
        binding.btnCopyTailscale.setOnClickListener {
            currentTailscaleUrl?.let { copyText("Tailscale 外網網址", it) }
        }
        binding.btnCopyMcpUrl.setOnClickListener {
            currentMcpUrl?.let { copyText("MCP 公開網址", it) }
        }
        binding.btnRestartMcp.setOnClickListener {
            sendAction("restart-mcp", "正在重啟 MCP Server...")
        }
        binding.btnRestartTunnel.setOnClickListener {
            sendAction("restart-tunnel", "正在重啟 HTTPS Tunnel...")
        }
        binding.btnSelfRestart.setOnClickListener {
            sendAction("self-restart", "雲端主機即將重啟...")
        }

        binding.tabLogAll.setOnClickListener { setLogFilter("all") }
        binding.tabLogBot.setOnClickListener { setLogFilter("bot") }
        binding.tabLogMcp.setOnClickListener { setLogFilter("mcp") }
        binding.tabLogTunnel.setOnClickListener { setLogFilter("tunnel") }

        binding.btnCheckUpdate.setOnClickListener { checkForUpdate() }
        binding.btnMoodleBind.setOnClickListener { startMoodleSsoBind() }
        refreshMoodleBindStatus()

        binding.btnOpenTermux.setOnClickListener {
            launchTermuxWithCommand(startCmd, "Termux 啟動指令")
        }
    }

    private fun currentVersionName(): String = try {
        @Suppress("DEPRECATION")
        packageManager.getPackageInfo(packageName, 0).versionName ?: "0.0.0"
    } catch (_: Exception) {
        "0.0.0"
    }

    private fun compareVersions(a: String, b: String): Int {
        fun parts(v: String) = v.trim().removePrefix("android-v").removePrefix("v")
            .split(".").map { it.takeWhile { ch -> ch.isDigit() }.toIntOrNull() ?: 0 }
        val pa = parts(a)
        val pb = parts(b)
        for (i in 0 until maxOf(pa.size, pb.size)) {
            val diff = (pa.getOrElse(i) { 0 }) - (pb.getOrElse(i) { 0 })
            if (diff != 0) return diff
        }
        return 0
    }

    private fun checkForUpdate() {
        binding.btnCheckUpdate.isEnabled = false
        Toast.makeText(this, "正在檢查更新...", Toast.LENGTH_SHORT).show()
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) {
                try {
                    val conn = (URL("https://api.github.com/repos/tim941008/DCBOT/releases/latest")
                        .openConnection() as HttpURLConnection).apply {
                        requestMethod = "GET"
                        connectTimeout = 8000
                        readTimeout = 10000
                        setRequestProperty("Accept", "application/vnd.github+json")
                        setRequestProperty("User-Agent", "DCBotManager-Android")
                    }
                    val code = conn.responseCode
                    if (code !in 200..299) {
                        conn.disconnect()
                        return@withContext Triple<String?, String?, String?>(
                            null, null, "檢查更新失敗（HTTP $code），請稍後再試"
                        )
                    }
                    val body = conn.inputStream.bufferedReader().use { it.readText() }
                    conn.disconnect()
                    val obj = JSONObject(body)
                    val tag = obj.optString("tag_name", "")
                    var apkUrl: String? = null
                    var apkName: String? = null
                    val assets = obj.optJSONArray("assets")
                    if (assets != null) {
                        for (i in 0 until assets.length()) {
                            val asset = assets.optJSONObject(i) ?: continue
                            val name = asset.optString("name", "")
                            if (name.endsWith(".apk", ignoreCase = true)) {
                                apkName = name
                                apkUrl = asset.optString("browser_download_url", "").ifBlank { null }
                                break
                            }
                        }
                    }
                    if (tag.isBlank()) {
                        Triple(null, null, "檢查更新失敗：讀不到最新版本資訊")
                    } else if (apkUrl == null) {
                        Triple(tag, null, "最新版 $tag 沒有附 APK，請稍後再試")
                    } else {
                        Triple(tag, apkUrl, apkName)
                    }
                } catch (_: Exception) {
                    Triple<String?, String?, String?>(null, null, "檢查更新失敗，請確認網路連線後再試")
                }
            }
            binding.btnCheckUpdate.isEnabled = true
            val (tag, apkUrl, extra) = result
            if (tag == null || apkUrl == null) {
                Toast.makeText(this@MainActivity, extra ?: "檢查更新失敗，請稍後再試", Toast.LENGTH_LONG).show()
                return@launch
            }
            val current = currentVersionName()
            if (compareVersions(tag, current) <= 0) {
                Toast.makeText(this@MainActivity, "已是最新版（v$current）", Toast.LENGTH_SHORT).show()
                return@launch
            }
            val latest = tag.removePrefix("android-v").removePrefix("v")
            AlertDialog.Builder(this@MainActivity)
                .setTitle("有新版本 v$latest")
                .setMessage("目前版本 v$current，最新版本 v$latest。\n下載完成後會跳出系統安裝畫面，點安裝即可更新。")
                .setPositiveButton("下載並安裝") { _, _ -> downloadAndInstall(apkUrl, extra ?: "DCBotManager.apk") }
                .setNegativeButton("稍後再說", null)
                .show()
        }
    }

    private fun downloadAndInstall(apkUrl: String, apkName: String) {
        binding.btnCheckUpdate.isEnabled = false
        Toast.makeText(this, "正在下載更新...", Toast.LENGTH_SHORT).show()
        lifecycleScope.launch {
            val file = withContext(Dispatchers.IO) {
                try {
                    val dir = File(getExternalFilesDir(null) ?: cacheDir, "updates").apply { mkdirs() }
                    val out = File(dir, apkName)
                    val conn = (URL(apkUrl).openConnection() as HttpURLConnection).apply {
                        requestMethod = "GET"
                        connectTimeout = 10000
                        readTimeout = 30000
                        instanceFollowRedirects = true
                        setRequestProperty("User-Agent", "DCBotManager-Android")
                    }
                    if (conn.responseCode !in 200..299) {
                        conn.disconnect()
                        return@withContext null
                    }
                    conn.inputStream.use { input ->
                        FileOutputStream(out).use { output -> input.copyTo(output) }
                    }
                    conn.disconnect()
                    if (out.length() > 0) out else null
                } catch (_: Exception) {
                    null
                }
            }
            binding.btnCheckUpdate.isEnabled = true
            if (file == null) {
                Toast.makeText(this@MainActivity, "下載更新失敗，請確認網路後再試", Toast.LENGTH_LONG).show()
                return@launch
            }
            installApk(file)
        }
    }

    private fun installApk(file: File) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O &&
            !packageManager.canRequestPackageInstalls()
        ) {
            Toast.makeText(this, "請先允許「安裝不明應用程式」，再回來點檢查更新", Toast.LENGTH_LONG).show()
            try {
                startActivity(
                    Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES)
                        .setData(Uri.parse("package:$packageName"))
                )
            } catch (_: Exception) {
            }
            return
        }
        try {
            val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", file)
            val intent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(uri, "application/vnd.android.package-archive")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
            startActivity(intent)
        } catch (_: Exception) {
            Toast.makeText(this, "無法開啟安裝畫面，請至 GitHub Release 手動下載 APK", Toast.LENGTH_LONG).show()
        }
    }


    private fun discordUserId(): String =
        getSharedPreferences("host_settings", Context.MODE_PRIVATE)
            .getString("discord_user_id", "")?.trim().orEmpty()

    private fun refreshMoodleBindStatus() {
        val id = discordUserId()
        binding.tvMoodleBindStatus.text = if (id.isBlank()) {
            "在 App 內登入學校 SSO，自動完成綁定"
        } else {
            "Discord ID：$id（點按鈕重新綁定）"
        }
    }

    private fun startMoodleSsoBind() {
        if (!lastHostOnline) {
            Toast.makeText(this, "背景主機尚未開啟，請先啟動 Termux", Toast.LENGTH_SHORT).show()
            return
        }
        val id = discordUserId()
        if (id.isBlank()) {
            showDiscordIdDialog()
            return
        }
        AlertDialog.Builder(this)
            .setTitle("🎓 SSO 綁定 Moodle")
            .setMessage("將開啟學校 SSO 登入頁，綁定到 Discord ID：$id\n密碼只在學校頁面輸入，App 不會保存。")
            .setPositiveButton("開始登入") { _, _ ->
                ssoLoginLauncher.launch(Intent(this, SsoLoginActivity::class.java))
            }
            .setNeutralButton("修改 Discord ID") { _, _ -> showDiscordIdDialog() }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun showDiscordIdDialog() {
        val input = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_NUMBER
            setText(discordUserId())
            hint = "例如：123456789012345678"
            setPadding(48, 32, 48, 24)
        }
        AlertDialog.Builder(this)
            .setTitle("設定 Discord ID")
            .setMessage("填你的 Discord 使用者 ID（17~20 位數字，在 Discord 開啟開發者模式後長按頭像複製）：")
            .setView(input)
            .setPositiveButton("儲存並登入") { _, _ ->
                val id = input.text.toString().trim()
                if (!id.matches(Regex("\\d{17,20}"))) {
                    Toast.makeText(this, "Discord ID 格式不正確", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                getSharedPreferences("host_settings", Context.MODE_PRIVATE)
                    .edit().putString("discord_user_id", id).apply()
                refreshMoodleBindStatus()
                ssoLoginLauncher.launch(Intent(this, SsoLoginActivity::class.java))
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun submitMoodleBind(link: String) {
        binding.btnMoodleBind.isEnabled = false
        binding.tvMoodleBindStatus.text = "正在驗證並保存綁定..."
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) {
                try {
                    val body = JSONObject()
                        .put("discord_user_id", discordUserId())
                        .put("link", link)
                        .toString()
                    val conn = (URL("$hostBaseUrl/api/moodle-bind")
                        .openConnection() as HttpURLConnection).apply {
                        requestMethod = "POST"
                        connectTimeout = 5000
                        readTimeout = 30000
                        doOutput = true
                        setRequestProperty("Content-Type", "application/json; charset=utf-8")
                    }
                    conn.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
                    val code = conn.responseCode
                    val stream = if (code in 200..299) conn.inputStream else conn.errorStream
                    val text = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
                    conn.disconnect()
                    Pair(code in 200..299, JSONObject(text))
                } catch (_: Exception) {
                    Pair(false, JSONObject().put("message", "連不上背景主機，請確認 Termux 主機已開啟"))
                }
            }
            binding.btnMoodleBind.isEnabled = true
            val (ok, obj) = result
            if (ok && obj.optBoolean("ok", false)) {
                val account = obj.optString("account", "")
                val count = obj.optInt("course_count", 0)
                binding.tvMoodleBindStatus.text = "✅ 已綁定：$account（$count 門課）"
                AlertDialog.Builder(this@MainActivity)
                    .setTitle("✅ SSO 綁定成功")
                    .setMessage("Moodle 帳號：$account\n讀取到修課數：$count 門\n只保存加密後的 Token，現在可在 Discord 用 /moodle 了。")
                    .setPositiveButton("好", null)
                    .show()
            } else {
                val msg = obj.optString("message", "綁定失敗，請重新 SSO 登入")
                binding.tvMoodleBindStatus.text = "❌ 綁定失敗，點按鈕重試"
                AlertDialog.Builder(this@MainActivity)
                    .setTitle("綁定失敗")
                    .setMessage(msg)
                    .setPositiveButton("好", null)
                    .show()
            }
        }
    }

    private fun runMaintenanceEndpoint(endpoint: String, defaultMsg: String) {
        if (!lastHostOnline) {
            Toast.makeText(this, "背景主機尚未開啟，請先啟動 Termux", Toast.LENGTH_SHORT).show()
            return
        }
        if (lastApiVersion < 2) {
            Toast.makeText(this, "請先點上方「複製升級主機指令並開啟 Termux」更新 run_host.py", Toast.LENGTH_LONG).show()
            return
        }
        sendAction(endpoint, defaultMsg)
    }

    private fun showEntryScriptDialog() {
        if (!lastHostOnline || lastApiVersion < 2) {
            Toast.makeText(this, "需先連線新版主機（run_host.py）才能切換啟動腳本", Toast.LENGTH_SHORT).show()
            return
        }
        val input = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT
            setText(currentEntryScript)
            hint = "例如：main.py"
            setPadding(48, 32, 48, 24)
        }
        AlertDialog.Builder(this)
            .setTitle("設定啟動腳本")
            .setMessage("輸入 ~/DCBot 目錄下的 .py 檔名（預設為 main.py）：")
            .setView(input)
            .setPositiveButton("套用並重啟") { _, _ ->
                val target = input.text.toString().trim()
                if (target.isEmpty() || !target.endsWith(".py")) {
                    Toast.makeText(this, "請輸入有效的 .py 檔名", Toast.LENGTH_SHORT).show()
                } else {
                    val body = JSONObject().put("entry", target).toString()
                    sendAction("entry", "已切換啟動腳本為 $target", body)
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun markPendingSwitch(target: Boolean) {
        pendingSwitchTarget = target
        pendingSwitchUntilMs = SystemClock.elapsedRealtime() + 4500L
        setSwitchCheckedSilently(target)
    }

    private fun setSwitchCheckedSilently(checked: Boolean) {
        if (binding.switchBotPower.isChecked == checked) return
        suppressSwitchListener = true
        binding.switchBotPower.isChecked = checked
        suppressSwitchListener = false
    }

    private fun setAutoDeployCheckedSilently(checked: Boolean) {
        if (binding.switchAutoDeploy.isChecked == checked) return
        suppressAutoDeployListener = true
        binding.switchAutoDeploy.isChecked = checked
        suppressAutoDeployListener = false
    }

    private fun launchTermuxWithCommand(cmd: String, label: String) {
        val runIntent = Intent("com.termux.RUN_COMMAND").apply {
            setClassName("com.termux", "com.termux.app.RunCommandService")
            putExtra("com.termux.RUN_COMMAND_PATH", "/data/data/com.termux/files/usr/bin/bash")
            putExtra("com.termux.RUN_COMMAND_ARGUMENTS", arrayOf("-lc", cmd))
            putExtra("com.termux.RUN_COMMAND_WORKDIR", "/data/data/com.termux/files/home/DCBot")
            putExtra("com.termux.RUN_COMMAND_BACKGROUND", true)
        }

        val canRunService = packageManager.resolveService(runIntent, 0) != null
        if (canRunService) {
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    startForegroundService(runIntent)
                } else {
                    startService(runIntent)
                }
                Toast.makeText(this, "已呼叫 Termux 背景執行，請稍候...", Toast.LENGTH_SHORT).show()
                return
            } catch (_: Exception) {
            }
        }

        copyText(label, cmd)
        val launch = packageManager.getLaunchIntentForPackage("com.termux")
        if (launch != null) {
            Toast.makeText(this, "已複製指令並開啟 Termux，貼上按 Enter 即可", Toast.LENGTH_LONG).show()
            startActivity(launch)
        } else {
            Toast.makeText(this, "找不到 Termux App", Toast.LENGTH_SHORT).show()
        }
    }

    private fun refreshNetworkUrls() {
        val addrs = NetworkUtils.getAddresses()
        if (addrs.lanIp != null) {
            currentLanUrl = "http://${addrs.lanIp}:8080"
            binding.tvLanUrl.text = "區網：$currentLanUrl"
            binding.btnCopyLan.visibility = View.VISIBLE
        } else {
            currentLanUrl = null
            binding.tvLanUrl.text = "區網：尚未連上 Wi-Fi"
            binding.btnCopyLan.visibility = View.GONE
        }

        if (addrs.tailscaleIp != null) {
            currentTailscaleUrl = "http://${addrs.tailscaleIp}:8080"
            binding.tvTailscaleUrl.text = "外網：$currentTailscaleUrl"
            binding.btnCopyTailscale.visibility = View.VISIBLE
        } else {
            currentTailscaleUrl = null
            binding.tvTailscaleUrl.text = "外網：未偵測到 Tailscale（裝 Tailscale 即可外網連）"
            binding.btnCopyTailscale.visibility = View.GONE
        }
    }

    private fun startPollingLoop() {
        lifecycleScope.launch {
            while (isActive) {
                val st = fetchStatus()
                renderStatus(st)
                delay(2000)
            }
        }
    }

    private suspend fun fetchStatus(): HostStatus = withContext(Dispatchers.IO) {
        try {
            val conn = (URL("$hostBaseUrl/api/status").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 1500
                readTimeout = 2000
            }
            val code = conn.responseCode
            if (code !in 200..299) {
                conn.disconnect()
                return@withContext HostStatus(online = false)
            }
            val body = conn.inputStream.bufferedReader().use { it.readText() }
            conn.disconnect()
            val obj = JSONObject(body)
            val logsArr = obj.optJSONArray("logs")
            val list = mutableListOf<String>()
            if (logsArr != null) {
                val startIdx = maxOf(0, logsArr.length() - 60)
                for (i in startIdx until logsArr.length()) {
                    list.add(logsArr.optString(i))
                }
            }
            val voiceReady = if (obj.has("voice_ready")) obj.optBoolean("voice_ready", false) else null
            val busyTask = if (obj.isNull("busy_task")) null else obj.optString("busy_task", "").ifBlank { null }
            val sysObj = obj.optJSONObject("system")
            HostStatus(
                online = true,
                botRunning = obj.optBoolean("running", false),
                mcpRunning = obj.optBoolean("mcp_running", false),
                tunnelRunning = obj.optBoolean("tunnel_running", false),
                tunnelMode = obj.optString("tunnel_mode", "off"),
                mcpUrl = obj.optString("mcp_url", ""),
                entry = obj.optString("entry", "main.py"),
                uptimeSec = obj.optInt("uptime", 0),
                mcpUptimeSec = obj.optInt("mcp_uptime", 0),
                tunnelUptimeSec = obj.optInt("tunnel_uptime", 0),
                restarts = obj.optInt("restarts", 0),
                voiceReady = voiceReady,
                busyTask = busyTask,
                autoDeploy = obj.optBoolean("auto_deploy", true),
                deployedSha = obj.optString("deployed_sha", ""),
                lastCheck = obj.optString("last_check", ""),
                apiVersion = obj.optInt("api_version", 1),
                memUsedMb = sysObj?.optInt("mem_used_mb", 0) ?: 0,
                memTotalMb = sysObj?.optInt("mem_total_mb", 0) ?: 0,
                memPercent = sysObj?.optDouble("mem_percent", 0.0) ?: 0.0,
                diskFreeGb = sysObj?.optDouble("disk_free_gb", 0.0) ?: 0.0,
                load1m = if (sysObj != null && sysObj.has("load_1m")) sysObj.optDouble("load_1m") else null,
                batteryPct = if (sysObj != null && sysObj.has("battery_pct") && !sysObj.isNull("battery_pct")) sysObj.optInt("battery_pct") else null,
                batteryTemp = if (sysObj != null && sysObj.has("battery_temp") && !sysObj.isNull("battery_temp")) sysObj.optDouble("battery_temp") else null,
                logs = list
            )
        } catch (_: Exception) {
            HostStatus(online = false)
        }
    }

    private fun sendAction(action: String, toastMsg: String, jsonBody: String? = null) {
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) {
                try {
                    val conn = (URL("$hostBaseUrl/api/$action").openConnection() as HttpURLConnection).apply {
                        requestMethod = "POST"
                        connectTimeout = 2500
                        readTimeout = 4000
                        doOutput = true
                        if (jsonBody != null) {
                            setRequestProperty("Content-Type", "application/json; charset=utf-8")
                        }
                    }
                    conn.outputStream.use { out ->
                        if (jsonBody != null) {
                            out.write(jsonBody.toByteArray(Charsets.UTF_8))
                        }
                    }
                    val code = conn.responseCode
                    val stream = if (code in 200..299) conn.inputStream else conn.errorStream
                    val respText = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
                    conn.disconnect()
                    val serverMsg = try {
                        JSONObject(respText).optString("message", "")
                    } catch (_: Exception) {
                        ""
                    }
                    Pair(code in 200..299, serverMsg)
                } catch (_: Exception) {
                    Pair(false, "")
                }
            }
            if (result.first) {
                val msg = result.second.ifBlank { toastMsg }
                Toast.makeText(this@MainActivity, msg, Toast.LENGTH_SHORT).show()
                delay(450)
                renderStatus(fetchStatus())
            } else {
                pendingSwitchTarget = null
                val err = result.second.ifBlank { "尚未連上背景主機，請先開啟 Termux" }
                Toast.makeText(this@MainActivity, err, Toast.LENGTH_SHORT).show()
            }
        }
    }

    private fun renderStatus(st: HostStatus) {
        lastHostOnline = st.online
        lastApiVersion = st.apiVersion
        currentEntryScript = st.entry
        binding.tvEntryScript.text = "啟動腳本：${st.entry}"

        if (!st.online) {
            pendingSwitchTarget = null
            setSwitchCheckedSilently(false)
            binding.tvSwitchHint.text = "背景主機未開啟，打開開關可啟動 Termux"
            binding.tvStatusBadge.text = "● 主機未開啟"
            binding.btnRestart.isEnabled = false
            binding.tvStatusBadge.setBackgroundResource(R.drawable.bg_badge_offline)
            binding.tvSubtitle.text = "無法連線至本機背景服務 (Port 8080)"
            binding.tvStats.text = "運行時間：--  ·  自動重啟：--"
            binding.tvVoiceStatus.text = "語音：主機未連線"
            binding.tvSystemMetrics.visibility = View.GONE
            binding.tvMcpBadge.text = "未連線"
            binding.tvMcpBadge.setBackgroundResource(R.drawable.bg_badge_offline)
            binding.tvMcpDetail.text = "等待背景主機啟動"
            binding.tvTunnelBadge.text = "未連線"
            binding.tvTunnelBadge.setBackgroundResource(R.drawable.bg_badge_offline)
            binding.tvTunnelDetail.text = "等待背景主機啟動"
            binding.layoutMcpUrl.visibility = View.GONE
            binding.btnRestartMcp.isEnabled = false
            binding.btnRestartTunnel.isEnabled = false
            binding.btnSelfRestart.isEnabled = false
            binding.tvBusyTask.visibility = View.GONE
            binding.layoutUpgradeHost.visibility = View.GONE
            binding.layoutOfflineHelp.visibility = View.VISIBLE
            binding.btnSyncCode.isEnabled = false
            binding.btnFixVoice.isEnabled = false
            binding.btnGithubUpdate.isEnabled = false
            lastLogs = emptyList()
            binding.tvLogs.text = "尚未偵測到背景主機...\n若手機剛重開機，點上方「複製指令並開啟 Termux」，貼上後按 Enter 即可。"
            return
        }

        // System telemetry bar
        val metricParts = mutableListOf<String>()
        if (st.memTotalMb > 0) {
            metricParts.add("🧠 RAM ${st.memUsedMb}/${st.memTotalMb}MB (${st.memPercent.toInt()}%)")
        }
        if (st.diskFreeGb > 0) {
            metricParts.add("💾 剩餘 ${st.diskFreeGb}GB")
        }
        st.batteryPct?.let { pct ->
            val tempStr = st.batteryTemp?.let { " ${it}°C" } ?: ""
            metricParts.add("🔋 ${pct}%$tempStr")
        }
        if (metricParts.isNotEmpty()) {
            binding.tvSystemMetrics.visibility = View.VISIBLE
            binding.tvSystemMetrics.text = metricParts.joinToString("  ·  ")
        } else {
            binding.tvSystemMetrics.visibility = View.GONE
        }

        // Cloud Services (MCP + Tunnel)
        val hasV5 = st.apiVersion >= 5
        binding.btnRestartMcp.isEnabled = hasV5
        binding.btnRestartTunnel.isEnabled = hasV5
        binding.btnSelfRestart.isEnabled = hasV5

        if (st.mcpRunning) {
            binding.tvMcpBadge.text = "● 運行中"
            binding.tvMcpBadge.setBackgroundResource(R.drawable.bg_badge_online)
            binding.tvMcpDetail.text = "127.0.0.1:8765 · 運行 ${formatUptime(st.mcpUptimeSec)}"
        } else {
            binding.tvMcpBadge.text = "○ 未啟動"
            binding.tvMcpBadge.setBackgroundResource(R.drawable.bg_badge_offline)
            binding.tvMcpDetail.text = "設定 MCP_API_KEY 後自動啟動"
        }

        if (st.tunnelRunning) {
            binding.tvTunnelBadge.text = "● ${st.tunnelMode}"
            binding.tvTunnelBadge.setBackgroundResource(R.drawable.bg_badge_online)
            binding.tvTunnelDetail.text = "公開 HTTPS 通道已連線 · 運行 ${formatUptime(st.tunnelUptimeSec)}"
        } else {
            binding.tvTunnelBadge.text = "○ 未啟動"
            binding.tvTunnelBadge.setBackgroundResource(R.drawable.bg_badge_offline)
            binding.tvTunnelDetail.text = if (hasV5) "模式：${st.tunnelMode}" else "升級 run_host.py 後自動納管"
        }

        if (st.mcpUrl.isNotBlank()) {
            currentMcpUrl = st.mcpUrl
            binding.tvMcpUrl.text = st.mcpUrl
            binding.layoutMcpUrl.visibility = View.VISIBLE
        } else {
            currentMcpUrl = null
            binding.layoutMcpUrl.visibility = View.GONE
        }

        binding.layoutOfflineHelp.visibility = View.GONE
        binding.layoutUpgradeHost.visibility = if (st.apiVersion < 3) View.VISIBLE else View.GONE
        binding.tvSubtitle.text = "已連線本機 Termux 背景主機（${st.entry}）"
        binding.tvStats.text = "運行時間：${formatUptime(st.uptimeSec)}  ·  自動重啟：${st.restarts} 次"

        setAutoDeployCheckedSilently(st.autoDeploy)
        val shaText = if (st.deployedSha.isNotBlank()) "目前 ${st.deployedSha}" else "等待首次檢查"
        val checkText = if (st.lastCheck.isNotBlank()) " · 上次檢查 ${st.lastCheck}" else ""
        binding.tvAutoDeployHint.text = if (st.apiVersion < 3) {
            "需更新 run_host.py 後啟用"
        } else {
            "$shaText$checkText"
        }

        binding.tvVoiceStatus.text = when (st.voiceReady) {
            true -> "語音：已就緒 (davey)"
            false -> "語音：未安裝 davey"
            null -> "語音：需更新主機腳本"
        }

        if (!st.busyTask.isNullOrBlank()) {
            binding.tvBusyTask.visibility = View.VISIBLE
            binding.tvBusyTask.text = "⏳ 任務執行中：${st.busyTask}..."
            binding.btnSyncCode.isEnabled = false
            binding.btnFixVoice.isEnabled = false
            binding.btnGithubUpdate.isEnabled = false
        } else {
            binding.tvBusyTask.visibility = View.GONE
            val ready = st.apiVersion >= 2
            binding.btnSyncCode.isEnabled = ready
            binding.btnFixVoice.isEnabled = ready
            binding.btnGithubUpdate.isEnabled = st.apiVersion >= 3
        }

        val now = SystemClock.elapsedRealtime()
        val pending = pendingSwitchTarget
        if (pending != null && now < pendingSwitchUntilMs && st.botRunning != pending) {
            setSwitchCheckedSilently(pending)
            binding.tvSwitchHint.text = if (pending) "正在啟動 DC 機器人..." else "正在停止 DC 機器人..."
        } else {
            pendingSwitchTarget = null
            setSwitchCheckedSilently(st.botRunning)
            binding.tvSwitchHint.text = if (st.botRunning) {
                "目前執行中 · 關閉開關即可停止"
            } else {
                "目前已停止 · 打開開關即可啟動"
            }
        }

        binding.btnRestart.isEnabled = st.botRunning
        if (st.botRunning) {
            binding.tvStatusBadge.text = "● 運行中"
            binding.tvStatusBadge.setBackgroundResource(R.drawable.bg_badge_online)
        } else {
            binding.tvStatusBadge.text = "○ 已停止"
            binding.tvStatusBadge.setBackgroundResource(R.drawable.bg_badge_offline)
        }

        lastLogs = st.logs
        renderFilteredLogs()
    }

    private fun setLogFilter(filter: String) {
        logFilter = filter
        val tabs = listOf(
            "all" to binding.tabLogAll,
            "bot" to binding.tabLogBot,
            "mcp" to binding.tabLogMcp,
            "tunnel" to binding.tabLogTunnel
        )
        for ((key, tv) in tabs) {
            val active = key == filter
            tv.setBackgroundResource(if (active) R.drawable.bg_badge_online else R.drawable.bg_badge_offline)
            tv.setTextColor(getColor(if (active) R.color.text_primary else R.color.text_secondary))
        }
        renderFilteredLogs()
    }

    private fun renderFilteredLogs() {
        val filtered = lastLogs.filter { line ->
            when (logFilter) {
                "mcp" -> line.contains("[MCP]")
                "tunnel" -> line.contains("[TUNNEL]")
                "bot" -> !line.contains("[MCP]") && !line.contains("[TUNNEL]")
                else -> true
            }
        }
        binding.tvLogs.text = if (filtered.isEmpty()) {
            "目前沒有符合條件的日誌..."
        } else {
            filtered.asReversed().joinToString("\n")
        }
    }

    private fun formatUptime(sec: Int): String {
        if (sec <= 0) return "0 秒"
        val h = sec / 3600
        val m = (sec % 3600) / 60
        val s = sec % 60
        return when {
            h > 0 -> "${h} 小時 ${m} 分 ${s} 秒"
            m > 0 -> "${m} 分 ${s} 秒"
            else -> "${s} 秒"
        }
    }

    private fun copyText(label: String, text: String) {
        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        cm.setPrimaryClip(ClipData.newPlainText(label, text))
        Toast.makeText(this, "已複製：$text", Toast.LENGTH_SHORT).show()
    }
}
