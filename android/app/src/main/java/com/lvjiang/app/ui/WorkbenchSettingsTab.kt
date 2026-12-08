package com.lvjiang.app

import android.content.Intent
import android.graphics.BitmapFactory
import android.graphics.Typeface
import android.net.Uri
import android.util.Base64
import android.view.View
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.view.ContextThemeWrapper
import com.google.android.material.button.MaterialButton
import com.google.android.material.color.MaterialColors
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.materialswitch.MaterialSwitch
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
import org.json.JSONObject

internal fun WorkbenchUi.settings() {
    val tools = card()
    sectionTitle(tools, "运行与维护")
    fun entry(parent: LinearLayout, title: String, summary: String, action: () -> Unit) {
        parent.addView(SettingsUi.row(activity, title, summary).apply { setOnClickListener { action() } })
    }
    entry(tools, "权限", "无障碍、悬浮窗与通知") { openTools("PERMISSIONS") }
    val snapRow = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = android.view.Gravity.CENTER_VERTICAL
        minimumHeight = (64 * resources.displayMetrics.density).toInt()
    }
    val snapTexts = column()
    snapTexts.addView(SettingsUi.label(activity, activity.getString(R.string.float_snap_label), 16f))
    snapTexts.addView(SettingsUi.label(activity, "拖到屏幕边缘自动收起为细把手", 13f, secondary = true))
    snapRow.addView(snapTexts, LinearLayout.LayoutParams(0, -2, 1f))
    val snapPrefs = activity.getSharedPreferences("float_tasks", android.content.Context.MODE_PRIVATE)
    val snapSwitch = MaterialSwitch(activity).apply {
        isChecked = snapPrefs.getBoolean("snap_enabled", false)
        setOnCheckedChangeListener { _, checked ->
            snapPrefs.edit().putBoolean("snap_enabled", checked).apply()
        }
    }
    snapRow.addView(snapSwitch)
    tools.addView(snapRow)
    entry(tools, "高级功能", "屏幕标定、Shizuku 与电脑连接") { openTools("ADVANCED") }
    entry(tools, "自检与诊断", "检查环境、复制与分享报告") { openTools("DIAGNOSTICS") }
    accountCard()
    val about = card()
    sectionTitle(about, "关于与反馈")
    val releaseNotesRow = SettingsUi.row(activity, "发布说明", "正在读取版本…")
    about.addView(releaseNotesRow)
    releaseNotesRow.isEnabled = false
    val releaseNotesSummary = summaryText(releaseNotesRow)
    request({ PyBridge.publicContent(activity, "version") }) { result ->
        releaseNotesSummary.text = if (result.optBoolean("ok")) {
            "当前版本 ${result.optString("version")}，查看发布记录"
        } else {
            result.optString("message")
        }
        if (result.optBoolean("ok")) {
            releaseNotesRow.isEnabled = true
            releaseNotesRow.setOnClickListener {
                runCatching { activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(result.optString("url")))) }
                    .onFailure { toast("未找到可打开链接的浏览器") }
            }
        }
    }
    val checkUpdateRow = SettingsUi.row(activity, "检查更新", "当前版本 ${BuildConfig.VERSION_NAME}，点击检查更新")
    about.addView(checkUpdateRow)
    val checkUpdateSummary = summaryText(checkUpdateRow)
    checkUpdateRow.setOnClickListener { checkForUpdate(checkUpdateRow, checkUpdateSummary) }
    entry(about, "公告", "查看适用于当前版本的公告") { publicContent("notices") }
    entry(about, "反馈联系", "查看联系二维码，可手动刷新") { publicContent("qrcode") }
    entry(about, "关于", "律匠 · ${BuildConfig.VERSION_NAME}") { showAbout() }
}

private fun summaryText(row: LinearLayout): TextView =
    (row.getChildAt(0) as LinearLayout).getChildAt(1) as TextView

private fun WorkbenchUi.accountCard() {
    val accountCardLayout = card()
    sectionTitle(accountCardLayout, "账户")

    deviceIdBlock(accountCardLayout)

    val loginRow = SettingsUi.row(activity, "登录状态", "正在检查登录状态…")
    accountCardLayout.addView(loginRow)
    loginRow.isEnabled = false
    accountSummary = summaryText(loginRow)
    loginRow.setOnClickListener { showAccountActions() }

    val deviceRow = SettingsUi.row(activity, "设备", "登录后可查看本账号的在线设备", summaryMaxLines = 2)
    accountCardLayout.addView(deviceRow)
    deviceSummary = summaryText(deviceRow)
    deviceRow.setOnClickListener { showDevices() }

    val sourceRow = SettingsUi.row(activity, "数据同步", "正在读取同步状态…", summaryMaxLines = 2)
    sourceRow.setOnClickListener { showProfileSource() }
    accountCardLayout.addView(sourceRow)
    profileSourceSummary = summaryText(sourceRow)
    request({ PyBridge.accountProfileStatus(activity) }) { updateProfileSourceSummary(it) }

    request({ PyBridge.accountStatus(activity) }) { result ->
        if (!result.optBoolean("ok")) {
            summaryText(loginRow).text = result.optString("message")
            return@request
        }
        setDeviceId(result.optString("instance_id"))
        if (result.optBoolean("logged_in")) {
            val who = result.optString("display_name").ifEmpty { result.optString("login") }
            summaryText(loginRow).text = if (result.has("online") && !result.optBoolean("online")) {
                "已登录 $who · 网络不可用，点此重试同步"
            } else {
                "已登录 $who · 点击同步或登出"
            }
            lastLoginError = ""
            loginRow.isEnabled = true
            refreshDeviceSummary()
        } else {
            val orphaned = result.optBoolean("orphaned")
            summaryText(loginRow).text = when {
                orphaned -> result.optString("message").ifEmpty { "请重新登录" } + " · 点击登录"
                lastLoginError.isNotEmpty() -> "登录失败：$lastLoginError · 点击重试"
                else -> "未登录 · 点击登录并同步数据"
            }
            loginRow.isEnabled = true
            loginRow.setOnClickListener { showLoginDialog() }
        }
    }
}

private fun WorkbenchUi.deviceIdBlock(parent: LinearLayout) {
    val header = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = android.view.Gravity.CENTER_VERTICAL
    }
    header.addView(SettingsUi.label(activity, "设备 ID", 14f).apply {
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
    }, LinearLayout.LayoutParams(0, -2, 1f))
    header.addView(SettingsUi.iconButton(
        activity, R.drawable.ic_content_copy, "复制设备 ID") { copyDeviceId() })
    parent.addView(header, LinearLayout.LayoutParams(-1, -2))

    val value = SettingsUi.label(activity, "正在读取…", 14f).apply {
        setTextIsSelectable(true)
        typeface = Typeface.MONOSPACE
        setPadding(0, 0, 0, 0)
    }
    deviceIdText = value
    parent.addView(value, LinearLayout.LayoutParams(-1, -2))

    parent.addView(SettingsUi.label(
        activity, "请勿随意向他人泄露，这是重置密码的唯一凭据", 12f, secondary = true))
}

private fun WorkbenchUi.setDeviceId(value: String) {
    deviceIdValue = value.trim()
    deviceIdText?.text = deviceIdValue.ifEmpty { "读取失败，请重新进入本页" }
}

private fun WorkbenchUi.copyDeviceId() = copyToClipboard(deviceIdValue, deviceIdText)

private fun WorkbenchUi.copyToClipboard(value: String, anchor: View?) {
    if (value.isEmpty()) { toast("设备 ID 还没读到，请稍后再试"); return }
    val clipboard = activity.getSystemService(android.content.Context.CLIPBOARD_SERVICE) as? android.content.ClipboardManager
    if (clipboard == null) { toast("系统剪贴板不可用"); return }
    val clip = android.content.ClipData.newPlainText("律匠设备 ID", value)
    if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.TIRAMISU) {
        clip.description.extras = android.os.PersistableBundle().apply {
            putBoolean(android.content.ClipDescription.EXTRA_IS_SENSITIVE, true)
        }
    }
    clipboard.setPrimaryClip(clip)
    if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.TIRAMISU) {
        toast("设备 ID 已复制")
    }
    anchor?.announceForAccessibility("设备 ID 已复制")
}

private fun WorkbenchUi.refreshDeviceSummary() {
    deviceSummary?.text = "正在读取在线设备…"
    request({ PyBridge.accountDevices(activity) }) { updateDeviceSummary(it) }
}

private fun WorkbenchUi.updateDeviceSummary(result: JSONObject) {
    val target = deviceSummary ?: return
    if (!result.optBoolean("ok")) {
        target.text = "设备列表暂不可用 · 点此重试"
        return
    }
    if (!result.optBoolean("logged_in")) {
        target.text = "登录后可查看本账号的在线设备"
        return
    }
    val devices = objects(result.optJSONArray("devices"))
    target.text = if (devices.isEmpty()) "本账号下还没有登记设备"
        else "在线 ${devices.count { it.optBoolean("online") }} 台 · 共 ${devices.size} 台设备"
}

private fun WorkbenchUi.showDevices() {
    request({ PyBridge.accountDevices(activity) }) { result ->
        if (!result.optBoolean("logged_in")) {
            showLoginDialog()
            return@request
        }
        if (!result.optBoolean("ok")) {
            toast(result.optString("message").ifEmpty { "设备列表暂不可用" })
            updateDeviceSummary(result)
            return@request
        }
        updateDeviceSummary(result)
        val devices = objects(result.optJSONArray("devices"))
        val content = SettingsUi.dialogContent(activity)
        if (devices.isEmpty()) text(content, "本账号下还没有登记设备。", 14f)
        val gap = (8 * activity.resources.displayMetrics.density).toInt()
        devices.forEachIndexed { index, device ->
            if (index > 0) content.addView(View(activity), LinearLayout.LayoutParams(-1, gap))
            val name = (device.optString("name").ifEmpty { device.optString("id").take(8) }) +
                if (device.optBoolean("self")) "（本机）" else ""
            val row = LinearLayout(activity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = android.view.Gravity.CENTER_VERTICAL
            }
            val texts = column()
            texts.addView(SettingsUi.label(activity, name, 16f))
            val detail = listOf(
                device.optString("platform").ifEmpty { "—" },
                device.optString("status").ifEmpty { "—" },
                device.optString("since"),
            ).filter { it.isNotEmpty() }.joinToString(" · ")
            texts.addView(SettingsUi.label(activity, detail, 12f, secondary = true))
            row.addView(texts, LinearLayout.LayoutParams(0, -2, 1f))
            val deviceId = device.optString("id")
            var copyButton: View? = null
            copyButton = SettingsUi.iconButton(
                activity, R.drawable.ic_content_copy, "复制该设备的 ID") {
                copyToClipboard(deviceId, copyButton)
            }
            row.addView(copyButton)
            content.addView(row, LinearLayout.LayoutParams(-1, -2))
        }
        MaterialAlertDialogBuilder(activity).setTitle("在线设备")
            .setView(SettingsUi.dialogScroll(activity, content))
            .setPositiveButton("关闭", null)
            .show()
    }
}

private fun WorkbenchUi.showLoginDialog() {
    val content = SettingsUi.dialogContent(activity)
    text(content, "登录账号后，本机数据与云端保持同步。", 14f)
    val loginLayout = TextInputLayout(activity).apply {
        hint = "账户名"
        boxBackgroundMode = TextInputLayout.BOX_BACKGROUND_OUTLINE
        layoutParams = LinearLayout.LayoutParams(-1, -2).apply {
            topMargin = (8 * resources.displayMetrics.density).toInt()
        }
    }
    val loginEdit = TextInputEditText(loginLayout.context).apply {
        setSingleLine()
        inputType = android.text.InputType.TYPE_CLASS_TEXT
    }
    loginLayout.addView(loginEdit)
    val passwordLayout = TextInputLayout(activity).apply {
        hint = "密码"
        boxBackgroundMode = TextInputLayout.BOX_BACKGROUND_OUTLINE
        endIconMode = TextInputLayout.END_ICON_PASSWORD_TOGGLE
        layoutParams = LinearLayout.LayoutParams(-1, -2).apply {
            topMargin = (10 * resources.displayMetrics.density).toInt()
        }
    }
    val passwordEdit = TextInputEditText(passwordLayout.context).apply {
        setSingleLine()
        inputType = android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD
    }
    passwordLayout.addView(passwordEdit)
    content.addView(loginLayout)
    content.addView(passwordLayout)
    val dialog = MaterialAlertDialogBuilder(activity).setTitle("账户登录")
        .setView(SettingsUi.dialogScroll(activity, content))
        .setNegativeButton("取消", null)
        .setPositiveButton("登录") { _, _ ->
            val login = loginEdit.text.toString().trim()
            val password = passwordEdit.text.toString()
            if (login.isEmpty() || password.isEmpty()) { toast("请填写账户名与密码"); return@setPositiveButton }
            lastLoginError = ""
            accountSummary?.text = "正在登录并同步…"
            requestSticky({ PyBridge.accountLogin(activity, login, password) }) { result ->
                if (!result.optBoolean("ok")) {
                    val message = result.optString("message").ifEmpty { "登录失败" }
                    lastLoginError = message
                    accountSummary?.text = "登录失败：$message · 点击重试"
                    toast("登录失败：$message")
                    return@requestSticky
                }
                val who = result.optString("login")
                lastLoginError = ""
                accountSummary?.text = "已登录 $who · 正在同步…"
                toast("已登录 $who")
                if (page == "SETTINGS") show("SETTINGS")
                requestSticky({ PyBridge.accountSync(activity) }) { sync ->
                    if (!sync.optBoolean("ok")) {
                        toast(if (sync.optBoolean("offline")) {
                            "已登录，但网络不可用，稍后再同步"
                        } else {
                            "已登录；同步未完成：${sync.optString("message")}"
                        })
                    }
                }
            }
        }
        .setNeutralButton("注册") { _, _ ->
            runCatching {
                activity.startActivity(Intent(Intent.ACTION_VIEW,
                    Uri.parse("https://lvjiang.wyxj.net/#/register")))
            }.onFailure { toast("未找到可打开链接的浏览器") }
        }
        .create()
    dialog.show()
}

private fun WorkbenchUi.updateProfileSourceSummary(result: JSONObject) {
    val pending = result.optInt("pending_push", 0)
    val lastAt = result.optString("last_sync_at")
    val failure = result.optString("last_sync_error")
    val base = when {
        failure.isNotEmpty() -> "上次同步失败：$failure"
        pending > 0 -> "有 $pending 条变更待同步"
        lastAt.isNotEmpty() -> "已同步 · $lastAt"
        else -> "云端同步就绪"
    }
    profileSourceSummary?.text = base
}

private fun WorkbenchUi.showProfileSource() {
    request({ PyBridge.accountProfileStatus(activity) }) { result ->
        if (!result.optBoolean("ok")) { toast(result.optString("message")); return@request }
        val snapshot = result.optInt("snapshot_id", 0)
        val watermark = result.optInt("snapshot_remote_id", 0)
        val pending = result.optInt("pending_push", 0)
        val lines = mutableListOf("当前来源：云端")
        if (snapshot > 0) lines.add("云端快照 #$snapshot · 历史水位 $watermark")
        lines.add(if (pending > 0) "未同步变更 $pending 条" else "变更已全部同步")
        val failure = result.optString("last_sync_error")
        val lastAt = result.optString("last_sync_at")
        if (failure.isNotEmpty()) lines.add("上次同步失败：$failure")
        if (lastAt.isNotEmpty()) lines.add("最近一次同步 $lastAt")

        val content = SettingsUi.dialogContent(activity)
        val dialog = MaterialAlertDialogBuilder(activity)
            .setView(SettingsUi.dialogScroll(activity, content))
            .create()

        val titleBar = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = android.view.Gravity.CENTER_VERTICAL
        }
        titleBar.addView(TextView(activity).apply {
            text = "数据同步"
            textSize = 22f
        }, LinearLayout.LayoutParams(0, -2, 1f))
        titleBar.addView(profileActionButton("清除数据", destructive = true) {
            dialog.dismiss()
            confirmClearProfile()
        }, LinearLayout.LayoutParams(-2, -2))
        content.addView(titleBar, LinearLayout.LayoutParams(-1, -2).apply {
            bottomMargin = (6 * activity.resources.displayMetrics.density).toInt()
        })

        lines.forEach { text(content, it) }

        val bottom = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = android.view.Gravity.CENTER_VERTICAL
        }
        bottom.addView(profileActionButton("立即同步") { dialog.dismiss(); syncNow() },
            LinearLayout.LayoutParams(-2, -2))
        bottom.addView(View(activity), LinearLayout.LayoutParams(0, 1, 1f))
        bottom.addView(profileActionButton("关闭") { dialog.dismiss() },
            LinearLayout.LayoutParams(-2, -2))
        content.addView(bottom, LinearLayout.LayoutParams(-1, -2).apply {
            topMargin = (8 * activity.resources.displayMetrics.density).toInt()
        })

        dialog.show()
    }
}

private fun WorkbenchUi.profileActionButton(
    label: String,
    destructive: Boolean = false,
    action: () -> Unit,
): MaterialButton =
    MaterialButton(ContextThemeWrapper(activity, R.style.ThemeOverlay_Lvjiang_TextButton)).apply {
        text = label
        isAllCaps = false
        textSize = 14f
        if (destructive) {
            setTextColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorError))
        }
        setOnClickListener { action() }
    }

private fun WorkbenchUi.confirmClearProfile() {
    MaterialAlertDialogBuilder(activity).setTitle("清除本地总览数据")
        .setMessage("将删除手机上的全部总览数据并清空同步进度；下次同步自动从云端重建。")
        .setNegativeButton("取消", null)
        .setPositiveButton("清除") { _, _ ->
            request({ PyBridge.accountClearProfile(activity) }) { r ->
                if (r.optBoolean("ok")) refreshProfileSummary()
                toast(if (r.optBoolean("ok")) r.optString("message") else "失败：${r.optString("message")}")
            }
        }.show()
}

private fun WorkbenchUi.refreshProfileSummary() {
    request({ PyBridge.accountProfileStatus(activity) }) { updateProfileSourceSummary(it) }
}

private fun WorkbenchUi.showAccountActions() {
    val content = SettingsUi.dialogContent(activity)
    val actions = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = android.view.Gravity.CENTER_VERTICAL
    }
    actions.addView(profileActionButton("修改密码") {
        runCatching {
            activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse("https://lvjiang.wyxj.net")))
        }.onFailure { toast("未找到可打开链接的浏览器") }
    }, LinearLayout.LayoutParams(-2, -2))
    actions.addView(View(activity), LinearLayout.LayoutParams(0, 1, 1f))
    actions.addView(profileActionButton("退出登录", destructive = true) {
        MaterialAlertDialogBuilder(activity).setTitle("退出登录")
            .setMessage("退出后本机数据保留，但不再与云端同步。")
            .setNegativeButton("取消", null)
            .setPositiveButton("退出") { _, _ ->
                request({ PyBridge.accountLogout(activity) }) { result ->
                    toast(if (result.optBoolean("ok")) "已退出登录" else "退出失败：${result.optString("message")}")
                    show("SETTINGS")
                }
            }.show()
    }, LinearLayout.LayoutParams(-2, -2))
    content.addView(actions, LinearLayout.LayoutParams(-1, -2).apply {
        topMargin = (8 * activity.resources.displayMetrics.density).toInt()
    })
    MaterialAlertDialogBuilder(activity).setTitle("账户")
        .setView(SettingsUi.dialogScroll(activity, content))
        .setNegativeButton("关闭", null)
        .show()
}

private fun WorkbenchUi.syncNow() {
    toast("正在同步…")
    request({ PyBridge.accountSync(activity) }) { result ->
        if (!result.optBoolean("ok")) { toast("同步失败：${result.optString("message")}"); return@request }
        if (result.optString("reason") == "no_snapshot") {
            toast("云端还没有快照；请先在电脑上刷新快照")
        } else if (result.optBoolean("synced")) {
            toast("同步完成：下行 ${result.optInt("pulled", 0)} 条，上行 ${result.optInt("pushed", 0)} 条")
        } else {
            toast("同步未完成：${result.optString("message")}")
        }
    }
}

private fun WorkbenchUi.showAbout() {
    request({ PyBridge.publicContent(activity, "about") }) { result ->
        if (!result.optBoolean("ok")) { toast(result.optString("message")); return@request }
        val content = SettingsUi.dialogContent(activity)
        text(content, "${result.optString("name")}  ${result.optString("version")}", 20f).gravity = android.view.Gravity.CENTER
        text(content, result.optString("description"), 16f).gravity = android.view.Gravity.CENTER
        text(content, result.optString("workflow"), 12f).gravity = android.view.Gravity.CENTER
        text(content, result.optString("technology"), 12f).gravity = android.view.Gravity.CENTER
        text(content, result.optString("source_notice"), 16f).gravity = android.view.Gravity.CENTER
        text(content, result.optString("license") + "\n" + result.optString("license_notice"), 12f).gravity = android.view.Gravity.CENTER
        text(content, result.optString("usage_notice") + result.optString("warranty_notice"), 12f)
        val links = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER }
        content.addView(links)
        for ((label, key) in listOf("GitHub" to "repository_url", "许可证" to "license_url")) {
            button(links, label) {
                runCatching { activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(result.optString(key)))) }
                    .onFailure { toast("未找到可打开链接的浏览器") }
            }
        }
        text(content, result.optString("copyright"), 12f).gravity = android.view.Gravity.CENTER
        MaterialAlertDialogBuilder(activity).setTitle("关于律匠").setView(SettingsUi.dialogScroll(activity, content)).setPositiveButton("关闭", null).show()
    }
}

private fun WorkbenchUi.publicContent(kind: String, refresh: Boolean = false) {
    toast(if (kind == "qrcode" && !refresh) "正在读取二维码…" else "正在获取最新内容…")
    request({ PyBridge.publicContent(activity, kind, refresh) }) { result ->
        if (!result.optBoolean("ok")) { toast("刷新失败：${result.optString("message")}"); return@request }
        if (kind == "notices") {
            val notices = objects(result.optJSONArray("notices")).joinToString("\n\n") {
                "${it.optString("title")}\n${it.optString("published_at")}\n${it.optString("body")}"
            }.ifEmpty { "暂无适用于当前版本的公告" }
            detail("公告", listOf(result.optString("message"), notices).filter { it.isNotBlank() }.joinToString("\n\n"))
        } else {
            val bytes = Base64.decode(result.optString("image"), Base64.DEFAULT)
            val bitmap = BitmapFactory.decodeByteArray(bytes, 0, bytes.size)
            if (bitmap == null) { toast("二维码图片无法读取，请重试"); return@request }
            val content = SettingsUi.dialogContent(activity)
            if (result.optString("message").isNotEmpty()) text(content, result.optString("message"))
            content.addView(ImageView(activity).apply { setImageBitmap(bitmap); adjustViewBounds = true; contentDescription = "反馈联系二维码" })
            MaterialAlertDialogBuilder(activity).setTitle("反馈联系").setView(SettingsUi.dialogScroll(activity, content))
                .setNeutralButton("刷新二维码") { _, _ -> publicContent("qrcode", true) }
                .setPositiveButton("关闭", null).show()
        }
    }
}

private fun WorkbenchUi.checkForUpdate(row: LinearLayout? = null, summary: TextView? = null) {
    val previousText = summary?.text?.toString()
    row?.isEnabled = false
    summary?.text = "正在检查更新…"
    toast("正在检查更新…")
    request({ PyBridge.publicContent(activity, "check_update") }) { result ->
        row?.isEnabled = true
        if (!result.optBoolean("ok")) {
            summary?.text = previousText ?: "点击检查更新"
            toast("检查更新失败：${result.optString("message").ifBlank { "请稍后重试" }}")
            return@request
        }
        val current = result.optString("current_version").ifBlank { BuildConfig.VERSION_NAME }
        val latest = result.optString("latest_version")
        if (!result.optBoolean("has_update")) {
            summary?.text = "当前已是最新版本（v$current）"
            toast("当前已是最新版本")
            return@request
        }
        summary?.text = "发现新版本 v$latest"
        showUpdateAvailableDialog(result, current, latest)
    }
}

private fun WorkbenchUi.startUpdateDownload(
    apkUrl: String,
    apkName: String,
    version: String,
    releaseUrl: String,
) {
    val begin = {
        ApkUpdater.downloadAndInstall(activity, apkUrl, apkName, version) { toast(it) }
    }
    if (apkUrl.isBlank()) {
        if (releaseUrl.isNotBlank()) {
            runCatching { activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(releaseUrl))) }
                .onFailure { toast("未找到可打开链接的浏览器") }
        } else {
            toast("未找到可用的更新包下载地址")
        }
        return
    }
    if (!ApkUpdater.isRoaming(activity)) {
        begin()
        return
    }
    MaterialAlertDialogBuilder(activity)
        .setTitle("当前处于漫游网络")
        .setMessage("正在使用漫游网络下载更新包，可能产生额外流量费用。是否继续？")
        .setPositiveButton("继续更新") { _, _ -> begin() }
        .setNegativeButton("取消", null)
        .show()
}

private fun WorkbenchUi.showUpdateAvailableDialog(result: JSONObject, current: String, latest: String) {
    val releaseUrl = result.optString("release_url")
    val apkUrl = result.optString("apk_url")
    val apkName = result.optString("apk_name")
    val publishedAt = result.optString("published_at").take(10)
    val releaseBody = result.optString("body").trim()

    val content = SettingsUi.dialogContent(activity)
    val versionLine = buildString {
        append("发现新版本 v$latest（当前版本 v$current）")
        if (publishedAt.isNotEmpty()) append("\n发布日期：$publishedAt")
    }
    text(content, versionLine, 14f)
    if (releaseBody.isNotEmpty()) {
        text(content, "更新内容：\n$releaseBody", 13f)
    } else {
        text(content, "建议及时更新以获得最新功能与问题修复。", 13f)
    }
    text(content, "点击「立即更新」后将在后台下载安装包，下载完成后自动拉起安装。", 12f)

    val builder = MaterialAlertDialogBuilder(activity)
        .setTitle("发现新版本 v$latest")
        .setView(SettingsUi.dialogScroll(activity, content))
        .setPositiveButton("立即更新") { _, _ ->
            startUpdateDownload(apkUrl, apkName, latest, releaseUrl)
        }
        .setNegativeButton("暂不更新", null)
    if (releaseUrl.isNotBlank()) {
        builder.setNeutralButton("查看发布页") { _, _ ->
            runCatching { activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(releaseUrl))) }
                .onFailure { toast("未找到可打开链接的浏览器") }
        }
    }
    builder.show()
}
