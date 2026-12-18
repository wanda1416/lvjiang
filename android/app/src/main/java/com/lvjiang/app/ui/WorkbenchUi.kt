package com.lvjiang.app

import android.content.Intent
import android.graphics.BitmapFactory
import android.graphics.Typeface
import android.net.Uri
import android.os.Bundle
import android.provider.Settings
import android.text.Editable
import android.text.TextWatcher
import android.util.Base64
import android.view.View
import android.widget.*
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.view.ContextThemeWrapper
import com.google.android.material.button.MaterialButton
import com.google.android.material.card.MaterialCardView
import com.google.android.material.chip.Chip
import com.google.android.material.color.MaterialColors
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
import com.google.android.material.tabs.TabLayout
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.Executors

/** 浏览、编辑对象均为页面状态；选择执行用户和准备任务是明确的写操作。 */
class WorkbenchUi(
    internal val activity: AppCompatActivity,
    internal val host: LinearLayout,
    internal val openTools: (String) -> Unit,
    private val toggleFloat: () -> Unit,
    internal val openTaskSettings: (Intent) -> Unit,
    internal val browseUserChanged: (String) -> Unit,
    private val selectedTaskChanged: (String) -> Unit,
    private val subpageChanged: (String) -> Unit,
) {
    private val executor = Executors.newFixedThreadPool(2)
    private val controlExecutor = Executors.newSingleThreadExecutor()
    private var historyRequest = 0
    private var recentHistory: LinearLayout? = null
    private var lastHistoryState = ""
    internal var allUsersFocus: JSONObject? = null
    internal var dataItems: List<JSONObject> = emptyList()
    internal var dataGroupFilter = ""
    internal var dataContent: LinearLayout? = null
    private var generation = 0
    private var closed = false
    internal var page = ""
    internal var taskUser = ""
    internal var parameterUser = ""
    internal var parameterGlobal = false
    internal var browseUser = ""
    internal var userSection = "DATA"
    internal var loadoutPlan = ""
    internal var loadoutScheme = ""
    internal var loadoutBase = ""
    internal var loadoutRequest = 0
    internal var loadoutAssumptions = JSONObject()
    internal var taskSection = "SINGLE"
    internal var batchGroup = ""
    internal var batchData = JSONObject()
    internal var batchProgressText: TextView? = null
    internal var query = ""
    internal var group = ""
    internal var status = JSONObject()
    internal var lastLoginError = ""
    internal var accountSummary: TextView? = null
    internal var deviceSummary: TextView? = null
    internal var deviceIdText: TextView? = null
    internal var deviceIdValue = ""
    internal var profileSourceSummary: TextView? = null
    private var runtimeText: TextView? = null
    private var runtimeMeta: TextView? = null
    private var runtimeMessage: TextView? = null
    private var runtimeStatus: Chip? = null
    private var runtimeLog: TextView? = null
    private var logsButton: Button? = null
    private var logsExpanded = false
    private var selectedTaskText: TextView? = null
    private var executionUserText: TextView? = null
    private var executionUserCard: MaterialCardView? = null
    private var floatingButton: MaterialButton? = null
    private var floatingHint: TextView? = null
    private var controls: LinearLayout? = null
    private var controlKey = ""
    private val active = setOf("running", "pausing", "paused", "stopping")

    fun restore(bundle: Bundle?) {
        taskSection = bundle?.getString("task_section") ?: "SINGLE"
        batchGroup = bundle?.getString("batch_group").orEmpty()
        taskUser = bundle?.getString("task_user").orEmpty()
        if (bundle?.containsKey("parameter_user") == true) {
            parameterUser = bundle.getString("parameter_user").orEmpty()
            parameterGlobal = bundle.getBoolean("parameter_global")
        }
        browseUser = bundle?.getString("browse_user").orEmpty()
        userSection = bundle?.getString("user_section") ?: "DATA"
        loadoutPlan = bundle?.getString("loadout_plan").orEmpty()
        loadoutScheme = bundle?.getString("loadout_scheme").orEmpty()
        loadoutBase = bundle?.getString("loadout_base").orEmpty()
        loadoutAssumptions = runCatching { JSONObject(bundle?.getString("loadout_assumptions") ?: "{}") }.getOrDefault(JSONObject())
        query = bundle?.getString("task_query").orEmpty()
        group = bundle?.getString("task_group").orEmpty()
        logsExpanded = bundle?.getBoolean("logs_expanded") ?: false
    }

    fun save(bundle: Bundle) {
        bundle.putString("task_section", taskSection)
        bundle.putString("batch_group", batchGroup)
        bundle.putString("task_user", taskUser)
        bundle.putString("parameter_user", parameterUser)
        bundle.putBoolean("parameter_global", parameterGlobal)
        bundle.putString("browse_user", browseUser)
        bundle.putString("user_section", userSection)
        bundle.putString("loadout_plan", loadoutPlan)
        bundle.putString("loadout_scheme", loadoutScheme)
        bundle.putString("loadout_base", loadoutBase)
        bundle.putString("loadout_assumptions", loadoutAssumptions.toString())
        bundle.putString("task_query", query)
        bundle.putString("task_group", group)
        bundle.putBoolean("logs_expanded", logsExpanded)
    }

    fun close() { closed = true; generation++; executor.shutdownNow(); controlExecutor.shutdown() }
    internal fun column() = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
    internal fun text(parent: LinearLayout, value: String, size: Float = 14f) =
        SettingsUi.label(activity, value, size).apply {
            if (size >= 18f) setTypeface(null, android.graphics.Typeface.BOLD)
        }.also { parent.addView(it) }

    /** 卡片 / 分组标题：M3 Title Medium（16sp、字重 500），替掉原先的 18sp 粗体。 */
    internal fun sectionTitle(parent: LinearLayout, value: String) =
        SettingsUi.heading(activity, value).also { parent.addView(it) }
    internal fun button(parent: LinearLayout, value: String, primary: Boolean = false, action: () -> Unit) =
        MaterialButton(if (primary) activity else ContextThemeWrapper(activity, R.style.ThemeOverlay_Lvjiang_TextButton)).apply {
            text = value; isAllCaps = false; textSize = 14f
            setOnClickListener { action() }
        }.also {
            parent.addView(it, LinearLayout.LayoutParams(if (primary) -1 else -2, -2).apply {
                topMargin = if (parent.orientation == LinearLayout.HORIZONTAL) 0 else
                    (4 * activity.resources.displayMetrics.density).toInt()
            })
        }
    internal fun card(parent: LinearLayout = host): LinearLayout = column().apply {
        val pad = (16 * resources.displayMetrics.density).toInt()
        setPadding(pad, pad, pad, pad)
        val content = this
        parent.addView(MaterialCardView(activity).apply {
            radius = pad.toFloat(); cardElevation = 0f; strokeWidth = 0
            setCardBackgroundColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorSurfaceContainerLow))
            addView(content, FrameLayout.LayoutParams(-1, -2))
        }, LinearLayout.LayoutParams(-1, -2).apply { bottomMargin = (12 * resources.displayMetrics.density).toInt() })
    }
    internal fun toast(message: String) { Toast.makeText(activity, message, Toast.LENGTH_LONG).show() }
    internal fun request(load: () -> JSONObject, control: Boolean = false, done: (JSONObject) -> Unit) {
        val token = generation
        (if (control) controlExecutor else executor).execute {
            val result = try { load() } catch (e: Exception) {
                JSONObject().put("ok", false).put("message", e.message ?: "操作失败")
            }
            activity.runOnUiThread {
                if (!closed && !activity.isDestroyed && token == generation) done(result)
            }
        }
    }

    /**
     * 长耗时操作（登录/登出这类要等网络十秒以上的）专用：不走 generation 守卫，
     * 只在页面或 Activity 真的销毁时放弃。否则用户在这段时间里切个页签，结果
     * 就被静默丢弃——表现就是「点了登录什么都没发生」。
     */
    internal fun requestSticky(load: () -> JSONObject, done: (JSONObject) -> Unit) {
        executor.execute {
            val result = try { load() } catch (e: Exception) {
                JSONObject().put("ok", false).put("message", e.message ?: "操作失败")
            }
            activity.runOnUiThread { if (!closed && !activity.isDestroyed) done(result) }
        }
    }
    private fun action(load: () -> JSONObject) = request(load, control = true) { toast(it.optString("message")) }
    internal fun objects(array: JSONArray?): List<JSONObject> =
        if (array == null) emptyList() else (0 until array.length()).mapNotNull { array.optJSONObject(it) }
    internal fun strings(array: JSONArray?): List<String> =
        if (array == null) emptyList() else (0 until array.length()).map { array.getString(it) }

    /** 无障碍没开时「启动悬浮窗」变成「授权无障碍」，点了直接进系统无障碍页。 */
    private fun openAccessibilitySettings() {
        runCatching {
            activity.startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
        }.onFailure { Toast.makeText(activity, "打不开无障碍设置：${it.message}", Toast.LENGTH_LONG).show() }
    }

    internal fun detail(title: String, body: String) {
        val content = SettingsUi.dialogContent(activity)
        content.addView(SettingsUi.label(activity, body).apply { setTextIsSelectable(true) })
        MaterialAlertDialogBuilder(activity).setTitle(title).setView(SettingsUi.dialogScroll(activity, content))
            .setPositiveButton("关闭", null).show()
    }

    fun syncParameterUser(username: String, global: Boolean) {
        parameterGlobal = global
        parameterUser = if (global) "" else username
        if (page == "TASKS") show("TASKS")
    }

    fun show(next: String) {
        generation++
        page = next
        host.removeAllViews()
        dataContent = null
        runtimeText = null; runtimeLog = null; controls = null; controlKey = ""; recentHistory = null
        runtimeMeta = null; runtimeMessage = null; runtimeStatus = null; logsButton = null
        executionUserText = null; executionUserCard = null; selectedTaskText = null
        floatingButton = null; floatingHint = null
        accountSummary = null
        host.visibility = if (next in setOf("HOME", "TASKS", "USERS", "SETTINGS", "ALL_USERS", "ALL_HISTORY")) View.VISIBLE else View.GONE
        when (next) {
            "HOME" -> home()
            "TASKS" -> tasks()
            "USERS" -> users()
            "ALL_USERS" -> allUsers()
            "ALL_HISTORY" -> allHistory()
            "SETTINGS" -> settings()
        }
        subpageChanged(next)
    }

    fun allUsersLabel(): String = allUsersFocus?.optString("label").orEmpty()

    fun updateStatus(value: JSONObject) {
        status = value
        val selectedTask = FloatService.selectedTaskLabel(activity)
        selectedTaskChanged(selectedTask)
        selectedTaskText?.text = SettingsUi.shortLabel(selectedTask.ifEmpty { "未选择任务" }, 6)
        if (page != "HOME") return
        val state = status.optString("state", "idle")
        val user = status.optString("username").ifEmpty {
            status.optJSONObject("sync")?.optString("execution_username").orEmpty()
        }
        val title = mapOf("idle" to "待开始", "running" to "运行中", "pausing" to "正在暂停", "paused" to "等待操作",
            "stopping" to "正在结束", "done" to "流程结束", "failed" to "执行失败", "stopped" to "已停止")[state] ?: "状态不可用"
        val interaction = status.optJSONObject("interaction")
        val id = interaction?.optString("id").orEmpty()
        val message = if (id.isNotEmpty()) "等待确认" else status.optString("message").lineSequence().firstOrNull().orEmpty()
        val hasTask = status.optString("task_id").isNotEmpty()
        val runtime = status.optString("task_name").ifEmpty { "暂无运行任务" }
        runtimeText?.let { if (it.text.toString() != runtime) it.text = runtime }
        runtimeStatus?.apply {
            text = title
            val background = if (state == "failed") com.google.android.material.R.attr.colorErrorContainer else com.google.android.material.R.attr.colorSecondaryContainer
            val foreground = if (state == "failed") com.google.android.material.R.attr.colorOnErrorContainer else com.google.android.material.R.attr.colorOnSecondaryContainer
            chipBackgroundColor = android.content.res.ColorStateList.valueOf(MaterialColors.getColor(this, background))
            setTextColor(MaterialColors.getColor(this, foreground))
        }
        val elapsed = status.optDouble("elapsed", 0.0).toLong()
        val metadata = if (hasTask) "${SettingsUi.userLabel(user).ifEmpty { "未选择用户" }} · ${elapsed / 60}分${elapsed % 60}秒" else ""
        runtimeMeta?.let { it.text = metadata; it.visibility = if (metadata.isEmpty()) View.GONE else View.VISIBLE }
        val batch = status.optJSONObject("batch")
        batchProgressText?.text = batchProgressSummary()
        if (batch?.optString("group_id").orEmpty().isNotEmpty()) {
            runtimeMeta?.text = "${batch?.optString("current_entry").orEmpty()} · ${batch?.optString("current_task").orEmpty()}\n已处理 ${batch?.optInt("processed", 0)} / ${batch?.optInt("total", 0)} 项"
            runtimeMeta?.visibility = View.VISIBLE
            runtimeText?.setOnClickListener { batchProgress() }
        } else runtimeText?.setOnClickListener(null)
        runtimeMessage?.let {
            it.text = message.ifEmpty { if (hasTask) "" else "先选择用户和任务，再回到游戏启动。" }
            it.visibility = if (it.text.isEmpty()) View.GONE else View.VISIBLE
        }
        val canSelectUser = !status.optBoolean("busy") && !AgentServer.pcControlsDevice()
        executionUserCard?.isEnabled = canSelectUser
        executionUserText?.text = SettingsUi.userLabel(status.optJSONObject("sync")?.optString("execution_username").orEmpty())
            .ifEmpty { "尚未选择" } + if (canSelectUser) "" else "\n执行中不可切换"
        floatingButton?.apply {
            val started = FloatService.isRunning
            // 没开无障碍时起不了悬浮窗，按钮直接变成「授权无障碍」，点了去系统页
            val needsA11y = !started && !A11yBridge.isReady()
            text = when {
                started -> "关闭悬浮窗"
                needsA11y -> "授权无障碍"
                else -> "启动悬浮窗"
            }
            isEnabled = canSelectUser
            val background = if (!canSelectUser) com.google.android.material.R.attr.colorSurfaceContainerHighest
                else if (started) com.google.android.material.R.attr.colorSecondaryContainer else com.google.android.material.R.attr.colorPrimary
            val foreground = if (!canSelectUser) com.google.android.material.R.attr.colorOnSurfaceVariant
                else if (started) com.google.android.material.R.attr.colorOnSecondaryContainer else com.google.android.material.R.attr.colorOnPrimary
            backgroundTintList = android.content.res.ColorStateList.valueOf(MaterialColors.getColor(this, background))
            setTextColor(MaterialColors.getColor(this, foreground))
        }
        floatingHint?.text = when {
            AgentServer.pcControlsDevice() -> "设备正由电脑控制，请在电脑端暂停或结束任务。"
            !canSelectUser -> "执行中请使用上方的暂停或结束操作。"
            !FloatService.isRunning && !A11yBridge.isReady() -> "需要无障碍权限，点击后按系统提示授权。"
            !Settings.canDrawOverlays(activity) -> "需要悬浮窗权限，点击后按系统提示授权。"
            FloatService.isRunning -> "悬浮窗已开启，回到游戏后点击图标启动任务。"
            else -> "开启后回到游戏，从悬浮图标启动任务。"
        }
        val logs = status.optJSONArray("logs")
        val logText = if (logs == null || logs.length() == 0) "暂无运行日志" else
            (maxOf(0, logs.length() - 12) until logs.length()).joinToString("\n") { logs.optString(it) }
        runtimeLog?.let { if (it.text.toString() != logText) it.text = logText }
        val hasLogs = logs != null && logs.length() > 0
        runtimeLog?.visibility = if (logsExpanded && hasLogs) View.VISIBLE else View.GONE
        logsButton?.apply {
            visibility = if (hasLogs) View.VISIBLE else View.GONE
            text = if (logsExpanded) "收起日志" else "查看实时日志"
        }
        val historyState = "${status.optLong("log_generation")}/$state"
        if (state in setOf("done", "failed", "stopped") && !status.optBoolean("busy") && lastHistoryState != historyState) {
            lastHistoryState = historyState
            recentHistory?.let { loadHistory(it) }
        }
        val subject = if (status.optString("task_id").startsWith("batch:")) "批量" else "任务"
        val key = "$state/$id/$hasTask/$subject"
        if (key == controlKey) return
        controlKey = key
        controls?.let { area ->
            area.removeAllViews()
            area.visibility = if (state in active || hasTask) View.VISIBLE else View.GONE
            if (state in active) {
                val row = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
                area.addView(row)
                fun control(label: String, action: () -> Unit): Button = button(row, label, action = action).apply {
                    layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
                }
                if (id.isNotEmpty() && state != "stopping") {
                    control("确认") { action { PyBridge.respondInteraction(activity, id, true) } }
                    control("拒绝") { action { PyBridge.respondInteraction(activity, id, false) } }
                    text(area, interaction?.optString("message").orEmpty(), 16f)
                } else if (state == "running" || state == "paused") {
                    control(if (state == "paused") "继续$subject" else "暂停$subject") {
                        action { if (state == "paused") PyBridge.resumeTask(activity) else PyBridge.pauseTask(activity) }
                    }
                }
                control("结束$subject") { action { PyBridge.stopTask(activity) } }.isEnabled = state != "stopping"
            } else {
                button(area, if (subject == "批量") "查看批次结果" else "查看本次结果") {
                    if (subject == "批量" && status.optJSONObject("result")?.optString("batch_run_id").orEmpty().isNotEmpty()) showBatchResult(status.getJSONObject("result").getString("batch_run_id"))
                    else detail("本次结果", status.optString("message") + "\n" + resultSummary(status.optJSONObject("result")))
                }.isEnabled = status.optString("task_id").isNotEmpty()
            }
        }
    }

    private fun resultSummary(result: JSONObject?): String {
        val summary = listOf("summary", "message", "error").mapNotNull { key ->
            (result?.opt(key) as? String)?.takeIf { it.isNotBlank() }
        }.joinToString("\n")
        return summary.ifEmpty { "任务未提供业务结果摘要，请结合日志和游戏内结果核对。" }
    }

    private fun home() {
        val run = card()
        val heading = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER_VERTICAL }
        run.addView(heading)
        sectionTitle(heading, "当前任务").layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        runtimeStatus = Chip(activity).apply {
            text = "待开始"; textSize = 12f; isClickable = false; isCheckable = false; isFocusable = false
            chipStrokeWidth = 0f
            setEnsureMinTouchTargetSize(false)
            chipBackgroundColor = android.content.res.ColorStateList.valueOf(MaterialColors.getColor(this, com.google.android.material.R.attr.colorSecondaryContainer))
            setTextColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOnSecondaryContainer))
        }.also { heading.addView(it) }
        runtimeText = text(run, "正在读取运行状态…", 20f)
        runtimeMeta = text(run, "").apply { setTextColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOnSurfaceVariant)) }
        runtimeMessage = text(run, "").apply { setTextColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOnSurfaceVariant)) }
        controls = column().also { run.addView(it) }
        logsButton = button(run, "查看实时日志") { logsExpanded = !logsExpanded; updateStatus(status) }
        runtimeLog = text(run, "").apply { setTextIsSelectable(true) }
        val choices = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; isBaselineAligned = false }
        host.addView(choices, LinearLayout.LayoutParams(-1, -2).apply { bottomMargin = (12 * activity.resources.displayMetrics.density).toInt() })
        fun choice(title: String, icon: Int, description: String, action: () -> Unit): Pair<MaterialCardView, TextView> {
            val tile = MaterialCardView(activity).apply {
                radius = 16 * resources.displayMetrics.density; cardElevation = 0f; strokeWidth = 0
                isClickable = true; isFocusable = true
                setCardBackgroundColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorSurfaceContainerLow))
                setOnClickListener { action() }
            }
            val body = column().apply { val pad = (16 * resources.displayMetrics.density).toInt(); setPadding(pad, pad, pad, pad) }
            body.addView(ImageView(activity).apply {
                setImageResource(icon); imageTintList = android.content.res.ColorStateList.valueOf(MaterialColors.getColor(this, com.google.android.material.R.attr.colorPrimary))
            }, LinearLayout.LayoutParams((24 * activity.resources.displayMetrics.density).toInt(), (24 * activity.resources.displayMetrics.density).toInt()))
            text(body, title, 16f).setTypeface(null, android.graphics.Typeface.BOLD)
            val subtitle = text(body, description).apply { setTextColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOnSurfaceVariant)) }
            tile.addView(body, FrameLayout.LayoutParams(-1, -2))
            choices.addView(tile, LinearLayout.LayoutParams(0, -1, 1f).apply { if (choices.childCount > 0) marginStart = (12 * activity.resources.displayMetrics.density).toInt() })
            return tile to subtitle
        }
        val userChoice = choice("选择用户", R.drawable.ic_nav_users, "正在读取用户…") { selectExecutionUser() }
        executionUserCard = userChoice.first; executionUserText = userChoice.second
        val taskChoice = choice("选择任务", R.drawable.ic_nav_tasks,
            SettingsUi.shortLabel(FloatService.selectedTaskLabel(activity).ifEmpty { "前往选择" }, 6)) {
            openTools("TASKS")
        }
        selectedTaskText = taskChoice.second
        floatingButton = button(host, "启动悬浮窗", primary = true) {
            // 无障碍没开时这个按钮就是「授权无障碍」：直接把用户送到系统无障碍页
            if (!FloatService.isRunning && !A11yBridge.isReady()) openAccessibilitySettings()
            else toggleFloat()
        }
        floatingHint = text(host, "开启后回到游戏，从悬浮图标启动任务。", 12f).apply {
            setTextColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOnSurfaceVariant))
            layoutParams = LinearLayout.LayoutParams(-1, -2).apply { bottomMargin = (12 * activity.resources.displayMetrics.density).toInt() }
        }
        val recent = card()
        recentHistory = recent
        lastHistoryState = "${status.optLong("log_generation")}/${status.optString("state")}"
        val recentHeading = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER_VERTICAL }
        recent.addView(recentHeading)
        sectionTitle(recentHeading, "最新执行").layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        button(recentHeading, "查看全部") { show("ALL_HISTORY") }
        button(recentHeading, "刷新") { loadHistory(recent, limit = 8) }
        loadHistory(recent, limit = 8)
        updateStatus(status)
    }

    private fun allHistory() {
        val listCard = card()
        val heading = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER_VERTICAL }
        listCard.addView(heading)
        sectionTitle(heading, "执行记录（含单任务与批量）").layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        button(heading, "刷新") { loadHistory(listCard, limit = 100) }
        loadHistory(listCard, limit = 100)
    }

    private fun loadHistory(parent: LinearLayout, limit: Int = 8) {
        val requestId = ++historyRequest
        while (parent.childCount > 1) parent.removeViewAt(1)
        val loading = text(parent, "正在读取执行记录…")
        request({
            val single = PyBridge.taskHistory(activity)
            val batch = PyBridge.batchHistory(activity)
            JSONObject().put("single", single).put("batch", batch)
        }) { combined ->
            if (requestId != historyRequest) return@request
            parent.removeView(loading)
            val singleRes = combined.optJSONObject("single") ?: JSONObject()
            val batchRes = combined.optJSONObject("batch") ?: JSONObject()
            if (!singleRes.optBoolean("ok") && !batchRes.optBoolean("ok")) {
                text(parent, singleRes.optString("message").ifEmpty { batchRes.optString("message") })
                return@request
            }
            data class HistoryItem(val startedAt: String, val isBatch: Boolean, val raw: JSONObject)
            val merged = buildList {
                objects(singleRes.optJSONArray("records")).forEach {
                    add(HistoryItem(it.optString("started_at"), false, it))
                }
                objects(batchRes.optJSONArray("records")).forEach {
                    add(HistoryItem(it.optString("started_at"), true, it))
                }
            }.sortedByDescending { it.startedAt }.take(limit)
            if (merged.isEmpty()) {
                text(parent, "还没有手机执行记录")
                return@request
            }
            val singleLabels = mapOf("completed" to "流程结束", "failed" to "失败 / 中断", "stopped" to "已停止", "running" to "执行中")
            val batchLabels = mapOf("completed" to "已完成", "failed" to "失败", "stopped" to "已结束", "running" to "运行中")
            merged.forEach { item ->
                val record = item.raw
                if (item.isBatch) {
                    val state = batchLabels[record.optString("status")] ?: record.optString("status")
                    parent.addView(SettingsUi.row(activity, "[批量] ${record.optString("config_name")}",
                        "$state · ${record.optString("started_at")}").apply {
                        setOnClickListener { showBatchResult(record.optString("batch_run_id")) }
                    })
                } else {
                    val state = singleLabels[record.optString("status")].orEmpty()
                    val totalMs = record.optLong("duration_ms", 0L)
                    val activeMs = if (record.isNull("active_duration_ms")) totalMs else record.optLong("active_duration_ms", totalMs)
                    val durationText = if (totalMs - activeMs >= 1000L) "${activeMs / 1000} 秒（总 ${totalMs / 1000} 秒）" else "${activeMs / 1000} 秒"
                    parent.addView(SettingsUi.row(activity, record.optString("task_name"),
                        "${SettingsUi.userLabel(record.optString("username"))} · $state\n${record.optString("started_at")} · $durationText").apply {
                        setOnClickListener {
                            request({ PyBridge.taskHistory(activity, record.optString("task_run_id")) }) { data ->
                                if (!data.optBoolean("ok")) toast(data.optString("message")) else {
                                    val row = data.optJSONObject("record") ?: JSONObject()
                                    detail(record.optString("task_name"), "$state · ${SettingsUi.userLabel(row.optString("username"))}\n${row.optString("error_message")}\n${resultSummary(runCatching { JSONObject(data.optString("result")) }.getOrNull())}\n\n${data.optString("log")}")
                                }
                            }
                        }
                    })
                }
            }
        }
    }

    private fun chooseUser(current: String = "", selected: (String) -> Unit) {
        request({ PyBridge.listUsers(activity) }) { result ->
            if (!result.optBoolean("ok")) { toast(result.optString("message")); return@request }
            val array = result.optJSONArray("users") ?: JSONArray()
            val names = (0 until array.length()).map { array.getString(it) }
            if (names.isEmpty()) { toast("请先在用户管理中创建或同步用户"); return@request }
            MaterialAlertDialogBuilder(activity).setTitle("选择用户")
                .setSingleChoiceItems(names.map { SettingsUi.userLabel(it) }.toTypedArray(), names.indexOf(current)) { dialog, index ->
                    dialog.dismiss(); selected(names[index])
                }
                .setNegativeButton("取消", null).show()
        }
    }

    private fun selectExecutionUser() {
        if (status.optBoolean("busy") || AgentServer.pcControlsDevice()) { toast("请先结束当前任务再选择用户"); return }
        chooseUser(status.optJSONObject("sync")?.optString("execution_username").orEmpty()) { username ->
            request({
                PyBridge.selectUser(activity, username).apply {
                    if (optBoolean("ok")) put("status", PyBridge.status(activity))
                }
            }, control = true) { result ->
                toast(result.optString("message"))
                if (result.optBoolean("ok")) taskUser = username
                result.optJSONObject("status")?.let { updateStatus(it) }
            }
        }
    }

    fun browsingUsername(): String = browseUser
    fun switchBrowsingUser() {
        chooseUser(browseUser) {
            if (browseUser != it) { loadoutPlan = ""; loadoutScheme = ""; loadoutBase = ""; loadoutAssumptions = JSONObject() }
            browseUser = it; browseUserChanged(it); show("USERS")
        }
    }
}
