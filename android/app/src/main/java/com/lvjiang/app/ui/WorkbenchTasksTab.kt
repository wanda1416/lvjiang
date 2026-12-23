package com.lvjiang.app

import android.content.Intent
import android.provider.Settings
import android.text.Editable
import android.text.TextWatcher
import android.view.View
import android.widget.LinearLayout
import android.widget.ScrollView
import androidx.appcompat.app.AlertDialog
import com.google.android.material.checkbox.MaterialCheckBox
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.tabs.TabLayout
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
import org.json.JSONArray
import org.json.JSONObject

internal fun WorkbenchUi.tasks() {
    status.optJSONObject("sync")?.optString("execution_username").orEmpty()
        .let { if (it.isNotEmpty()) taskUser = it }
    ensureParameterUser()
    val tabs = TabLayout(activity).apply { tabMode = TabLayout.MODE_FIXED }
    host.addView(tabs)
    tabs.addTab(tabs.newTab().setText("日常任务"), taskSection == "SINGLE")
    tabs.addTab(tabs.newTab().setText("批量执行"), taskSection == "BATCH")
    tabs.addOnTabSelectedListener(object : TabLayout.OnTabSelectedListener {
        override fun onTabSelected(tab: TabLayout.Tab) {
            taskSection = if (tab.position == 0) "SINGLE" else "BATCH"
            activity.invalidateOptionsMenu()
            show("TASKS")
        }
        override fun onTabUnselected(tab: TabLayout.Tab) {}
        override fun onTabReselected(tab: TabLayout.Tab) {}
    })
    if (taskSection == "BATCH") { batchPage(); return }
    singleTasks()
}

private fun WorkbenchUi.batchPage() {
    val loading = text(host, "正在读取批量配置…")
    request({ PyBridge.batchView(activity, batchGroup) }) { data ->
        host.removeView(loading)
        if (!data.optBoolean("ok")) {
            text(host, data.optString("message"))
            if (taskSection == "BATCH") button(host, "新建批量配置") {
                activity.startActivity(Intent(activity, BatchConfigActivity::class.java))
            }
            return@request
        }
        batchData = data; batchGroup = data.optString("group_id")
        val summary = card()
        val readonly = data.optBoolean("readonly") || AgentServer.pcControlsDevice()
        if (readonly) text(summary, if (AgentServer.pcControlsDevice()) "设备由电脑控制，请先结束电脑任务。" else "执行中，结束后可修改本次选择。", 12f)
        button(summary, data.optString("name") + "  ▾") {
            val groups = objects(data.optJSONArray("groups"))
            MaterialAlertDialogBuilder(activity).setTitle("选择配置组")
                .setItems(groups.map { it.optString("name") }.toTypedArray()) { _, which ->
                    batchGroup = groups[which].optString("id"); show("TASKS")
                }.show()
        }.isEnabled = !readonly
        val draft = data.getJSONObject("draft")
        val unitKey = data.optString("unit_key", "user")
        fun selection(entries: Boolean): JSONObject =
            if (!entries) draft.getJSONObject("tasks")
            else if (unitKey == "user") draft.getJSONObject("users")
            else draft.getJSONObject("units").getJSONObject(unitKey)
        fun line(label: String, value: String, action: () -> Unit) {
            val row = LinearLayout(activity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = android.view.Gravity.CENTER_VERTICAL
                minimumHeight = (56 * resources.displayMetrics.density).toInt()
            }
            text(row, label, 16f).layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
            text(row, value, 14f)
            text(row, "›", 24f).setPadding((16 * activity.resources.displayMetrics.density).toInt(), 0, 0, 0)
            summary.addView(row)
            row.isEnabled = !readonly; row.isClickable = true; row.isFocusable = true
            val attr = android.util.TypedValue()
            activity.theme.resolveAttribute(android.R.attr.selectableItemBackground, attr, true)
            row.setBackgroundResource(attr.resourceId)
            row.setOnClickListener { action() }
        }
        line("任务", "${selection(false).getJSONArray("checked").length()} 项") { batchSelection(false) }
        line(if (unitKey == "user") "用户" else "单元", "${selection(true).getJSONArray("checked").length()} 项") { batchSelection(true) }
        val lifecycleCount = data.optJSONObject("lifecycle")?.length() ?: 0
        val execSummary = "${draft.optInt("rounds", 1)} 轮 · ${if (draft.optBoolean("unattended")) "无人值守" else "有人值守"}" +
            if (lifecycleCount > 0) " · 含阶段参数" else ""
        line("执行", execSummary) { batchOptions() }
        line("任务参数", if (parameterGlobal) "全部用户" else SettingsUi.userLabel(parameterUser).ifEmpty { "全部用户" }) { batchTaskParams() }
        line("配置组设置", "工作流、默认项与排序") {
            activity.startActivity(Intent(activity, BatchConfigActivity::class.java).putExtra("group_id", batchGroup))
        }
        if (data.optInt("unavailable_users") > 0 || (data.optJSONArray("unavailable_tasks")?.length() ?: 0) > 0) {
            text(summary, "部分配置项在手机不可用，当前仅展示可执行项。", 12f)
        }
        val hasSelection = selection(false).getJSONArray("checked").length() > 0 && selection(true).getJSONArray("checked").length() > 0
        if (!hasSelection) text(host, "请至少选择一个任务和一个执行单元。", 12f)
        button(host, "准备批量执行", primary = true) {
            request({ FloatService.prepareBatch(activity, batchGroup) }) { result -> toast(result.optString("message")) }
        }.isEnabled = !readonly && hasSelection
        button(host, "恢复默认选择") {
            request({ PyBridge.saveBatch(activity, batchGroup, "{}", true) }) { result ->
                if (!result.optBoolean("ok")) toast(result.optString("message")) else show("TASKS")
            }
        }.isEnabled = !readonly
        button(host, "查看当前进度") { batchProgress() }.visibility =
            if (status.optJSONObject("batch")?.optString("group_id").orEmpty().isNotEmpty()) View.VISIBLE else View.GONE
        val recent = card(); sectionTitle(recent, "最近批次")
        request({ PyBridge.batchHistory(activity) }) { history ->
            if (!history.optBoolean("ok")) text(recent, history.optString("message"))
            val records = objects(history.optJSONArray("records"))
            if (records.isEmpty()) text(recent, "还没有手机批量记录")
            records.forEach { record ->
                recent.addView(SettingsUi.row(activity, record.optString("config_name"),
                    "${mapOf("completed" to "已完成", "failed" to "失败", "stopped" to "已结束", "running" to "运行中")[record.optString("status")] ?: record.optString("status")} · ${record.optString("started_at")}").apply {
                    setOnClickListener { showBatchResult(record.optString("batch_run_id")) }
                })
            }
        }
    }
}

internal fun WorkbenchUi.showBatchResult(runId: String) {
    request({ PyBridge.batchHistory(activity, runId) }) { result ->
        if (!result.optBoolean("ok")) { toast(result.optString("message")); return@request }
        val content = SettingsUi.dialogContent(activity)
        val record = result.optJSONObject("record") ?: JSONObject()
        val labels = mapOf("completed" to "已完成", "failed" to "失败", "stopped" to "已结束", "running" to "运行中", "skipped" to "已跳过")
        text(content, labels[record.optString("status")] ?: record.optString("status"), 16f)
        if (record.optString("error_message").isNotEmpty()) text(content, record.optString("error_message"))
        objects(result.optJSONArray("tasks")).groupBy { it.optString("username") }.forEach { (user, tasks) ->
            text(content, SettingsUi.userLabel(user), 16f)
            tasks.forEach { task ->
                val totalMs = task.optLong("duration_ms", 0L)
                val activeMs = if (task.isNull("active_duration_ms")) totalMs else task.optLong("active_duration_ms", totalMs)
                val durationText = if (totalMs - activeMs >= 1000L) "${activeMs / 1000} 秒（总 ${totalMs / 1000} 秒）" else "${activeMs / 1000} 秒"
                content.addView(SettingsUi.row(activity, task.optString("task_name"),
                    "${labels[task.optString("status")] ?: task.optString("status")} · $durationText").apply {
                    setOnClickListener {
                        request({ PyBridge.taskHistory(activity, task.optString("task_run_id")) }) { detail ->
                            if (!detail.optBoolean("ok")) toast(detail.optString("message"))
                            else detail(task.optString("task_name"), task.optString("error_message") + "\n" + detail.optString("log"))
                        }
                    }
                })
            }
        }
        if (result.optString("report").isNotEmpty()) button(content, "查看完整报告") { detail("批次报告", result.optString("report")) }
        MaterialAlertDialogBuilder(activity).setTitle(record.optString("config_name").ifEmpty { "批次结果" })
            .setView(SettingsUi.dialogScroll(activity, content)).setPositiveButton("关闭", null).show()
    }
}

internal fun WorkbenchUi.batchProgressSummary(): String {
    val batch = status.optJSONObject("batch") ?: return "尚未启动批量"
    return objects(batch.optJSONArray("rows")).groupBy { it.optString("entry") }.entries.joinToString("\n\n") { group ->
        group.key + "\n" + group.value.joinToString("\n") { "${it.optString("task_name")}    ${it.optString("status")}" }
    }.ifEmpty { status.optString("message") }
}

internal fun WorkbenchUi.batchProgress() {
    val content = column().apply { val pad = (24 * resources.displayMetrics.density).toInt(); setPadding(pad, 0, pad, pad) }
    batchProgressText = text(content, batchProgressSummary())
    val scroll = ScrollView(activity).apply { addView(content) }
    val dialog = MaterialAlertDialogBuilder(activity).setTitle("批量进度").setView(scroll).setPositiveButton("关闭", null).create()
    dialog.setOnDismissListener { batchProgressText = null }; dialog.show()
}

private fun WorkbenchUi.saveBatchDraft(draft: JSONObject) {
    request({ PyBridge.saveBatch(activity, batchGroup, draft.toString()) }) { result ->
        if (!result.optBoolean("ok")) toast(result.optString("message")) else show("TASKS")
    }
}

private fun WorkbenchUi.batchOptions() {
    val draft = JSONObject(batchData.getJSONObject("draft").toString())
    val content = column().apply { setPadding(24, 8, 24, 8) }
    val rounds = TextInputEditText(activity).apply { inputType = android.text.InputType.TYPE_CLASS_NUMBER; setText(draft.optInt("rounds", 1).toString()) }
    val wrapper = TextInputLayout(activity).apply { hint = "执行轮数"; addView(rounds) }; content.addView(wrapper)
    val unattended = MaterialCheckBox(activity).apply {
        text = "无人值守"; isChecked = draft.optBoolean("unattended"); isEnabled = batchData.optBoolean("can_unattended")
    }; content.addView(unattended)
    if (!unattended.isEnabled) text(content, "配置组未设置异常恢复工作流", 12f)
    val paramsRoot = draft.optJSONObject("workflow_params") ?: JSONObject().also { draft.put("workflow_params", it) }
    val lifecycle = batchData.optJSONObject("lifecycle") ?: JSONObject()
    val phaseTitles = mapOf("batch_setup" to "批次准备", "prepare_item" to "条目准备", "finish_item" to "条目收尾", "batch_teardown" to "批次收尾", "recover_unattended" to "异常恢复")
    for ((phase, title) in phaseTitles) {
        val phaseData = lifecycle.optJSONObject(phase) ?: continue
        val definitions = objects(phaseData.optJSONArray("definitions"))
        if (definitions.isEmpty()) continue
        val params = JSONObject(phaseData.optJSONObject("values")?.toString() ?: "{}")
        paramsRoot.optJSONObject(phase)?.let { saved -> for (key in saved.keys()) params.put(key, saved.get(key)) }
        content.addView(SettingsUi.row(activity, "$title 参数", "调整").apply {
            isEnabled = !batchData.optBoolean("readonly")
            setOnClickListener { editLifecycleParams(phase, title, params) { updated -> paramsRoot.put(phase, updated) } }
        })
    }
    val dialog = MaterialAlertDialogBuilder(activity).setTitle("执行").setView(content).setNegativeButton("取消", null).setPositiveButton("保存", null).create()
    dialog.setOnShowListener {
        dialog.getButton(android.app.AlertDialog.BUTTON_POSITIVE).setOnClickListener {
            val value = rounds.text.toString().toIntOrNull()
            if (value == null || value !in 1..999) { rounds.error = "请输入 1–999"; return@setOnClickListener }
            draft.put("rounds", value).put("unattended", unattended.isChecked).put("workflow_params", paramsRoot)
            saveBatchDraft(draft); dialog.dismiss()
        }
    }
    dialog.show()
}

private fun WorkbenchUi.editLifecycleParams(
    phase: String,
    title: String,
    params: JSONObject,
    onDone: (JSONObject) -> Unit,
) {
    val values = JSONObject(batchData.getJSONObject("draft").getJSONObject("workflow_params").toString())
    values.put(phase, params)
    request({ PyBridge.batchLifecycle(activity, batchData.getJSONObject("workflows").toString(), values.toString()) }) { result ->
        if (!result.optBoolean("ok")) { toast(result.optString("message")); return@request }
        val phaseView = result.getJSONObject("phases").getJSONObject(phase)
        var edited = JSONObject(phaseView.getJSONObject("values").toString())
        val body = SettingsUi.dialogContent(activity)
        val rows = column(); body.addView(rows)
        val dialog = MaterialAlertDialogBuilder(activity).setTitle(title)
            .setView(SettingsUi.dialogScroll(activity, body))
            .setNegativeButton("取消", null)
            .setPositiveButton("确定") { _, _ -> onDone(edited) }.create()
        var definitions = objects(phaseView.getJSONArray("definitions"))
        var pending: Runnable? = null
        var draw: () -> Unit = {}
        fun refresh() {
            if (!dialog.isShowing) return
            values.put(phase, edited)
            pending?.let { rows.removeCallbacks(it) }
            val action = Runnable {
                request({ PyBridge.batchLifecycle(activity, batchData.getJSONObject("workflows").toString(), values.toString()) }) { preview ->
                    if (!dialog.isShowing || !preview.optBoolean("ok")) return@request
                    val view = preview.getJSONObject("phases").getJSONObject(phase)
                    val fresh = objects(view.getJSONArray("definitions"))
                    if (fresh.map { it.optString("name") } != definitions.map { it.optString("name") }) {
                        definitions = fresh
                        edited = JSONObject(view.getJSONObject("values").toString())
                        draw()
                    }
                }
            }
            pending = action; rows.postDelayed(action, 250)
        }
        draw = {
            rows.removeAllViews()
            if (definitions.isEmpty()) text(rows, "没有可配置参数", 12f)
            for (definition in definitions) {
                val name = definition.optString("name"); val heading = definition.optString("label", name)
                when (definition.optString("type", "select")) {
                    "bool" -> rows.addView(MaterialCheckBox(activity).apply {
                        text = heading; isChecked = edited.optBoolean(name)
                        setOnCheckedChangeListener { _, checked -> edited.put(name, checked); refresh() }
                    })
                    "number", "text" -> {
                        val number = definition.optString("type") == "number"
                        val box = TextInputLayout(activity).apply { hint = heading; if (number) helperText = "范围：${definition.optInt("min", 0)}～${definition.optInt("max", 999999)}" }
                        val edit = TextInputEditText(activity).apply {
                            setText(edited.opt(name)?.toString().orEmpty())
                            setSingleLine(!definition.optBoolean("multiline"))
                            inputType = if (number) android.text.InputType.TYPE_CLASS_NUMBER or android.text.InputType.TYPE_NUMBER_FLAG_SIGNED else android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_FLAG_MULTI_LINE
                        }
                        box.addView(edit); rows.addView(box)
                        edit.addTextChangedListener(object : TextWatcher {
                            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
                            override fun afterTextChanged(s: Editable?) {}
                            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) { edited.put(name, s?.toString().orEmpty()); refresh() }
                        })
                    }
                    else -> {
                        val options = definition.optJSONArray("options") ?: JSONArray()
                        val pairs = (0 until options.length()).map { index ->
                            val value = options.get(index)
                            if (value is JSONObject) value.optString("value") to value.optString("label", value.optString("value"))
                            else value.toString() to value.toString()
                        }
                        val multiple = definition.optString("type") == "checkgroup"
                        rows.addView(SettingsUi.row(activity, heading, if (multiple) "选择项目" else pairs.firstOrNull { it.first == edited.optString(name) }?.second ?: "请选择").apply {
                            setOnClickListener {
                                if (multiple) {
                                    val flags = pairs.map { edited.optJSONObject(name)?.optBoolean(it.first) == true }.toBooleanArray()
                                    MaterialAlertDialogBuilder(activity).setTitle(heading).setMultiChoiceItems(pairs.map { it.second }.toTypedArray(), flags) { _, index, selected -> flags[index] = selected }
                                        .setPositiveButton("确定") { _, _ -> edited.put(name, JSONObject().apply { pairs.forEachIndexed { index, pair -> put(pair.first, flags[index]) } }); refresh(); draw() }
                                        .setNegativeButton("取消", null).show()
                                } else MaterialAlertDialogBuilder(activity).setTitle(heading).setItems(pairs.map { it.second }.toTypedArray()) { _, index -> edited.put(name, pairs[index].first); refresh(); draw() }.show()
                            }
                        })
                    }
                }
            }
        }
        draw(); dialog.setOnDismissListener { pending?.let { rows.removeCallbacks(it) } }; dialog.show()
    }
}

private fun WorkbenchUi.batchSelection(entries: Boolean) {
    val draft = JSONObject(batchData.getJSONObject("draft").toString())
    val unitKey = batchData.optString("unit_key", "user")
    val selection = if (!entries) draft.getJSONObject("tasks") else if (unitKey == "user") draft.getJSONObject("users") else draft.getJSONObject("units").getJSONObject(unitKey)
    val items = objects(batchData.optJSONArray(if (entries) "entries" else "tasks")).toMutableList()
    val checked = (0 until selection.getJSONArray("checked").length()).map { selection.getJSONArray("checked").getString(it) }.toMutableSet()
    val content = column().apply { val pad = (16 * resources.displayMetrics.density).toInt(); setPadding(pad, 0, pad, 0) }
    val toolbar = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = android.view.Gravity.CENTER_VERTICAL
    }
    content.addView(toolbar)
    val list = column(); content.addView(list)
    fun render() {
        list.removeAllViews()
        items.forEachIndexed { index, item ->
            val row = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER_VERTICAL }
            val check = MaterialCheckBox(activity).apply {
                text = item.optString("name"); isChecked = item.optString("id") in checked
                setOnCheckedChangeListener { _, selected -> if (selected) checked.add(item.optString("id")) else checked.remove(item.optString("id")) }
            }
            row.addView(check, LinearLayout.LayoutParams(0, -2, 1f))
            fun move(delta: Int) { val next = index + delta; if (next in items.indices) { java.util.Collections.swap(items, index, next); render() } }
            button(row, "↑") { move(-1) }.apply { isEnabled = index > 0; contentDescription = "上移"; minWidth = 0; minimumWidth = 0; setPadding(0, 0, 0, 0); layoutParams = LinearLayout.LayoutParams((36 * resources.displayMetrics.density).toInt(), -2) }
            button(row, "↓") { move(1) }.apply { isEnabled = index < items.lastIndex; contentDescription = "下移"; minWidth = 0; minimumWidth = 0; setPadding(0, 0, 0, 0); layoutParams = LinearLayout.LayoutParams((36 * resources.displayMetrics.density).toInt(), -2) }
            row.setOnLongClickListener { view -> view.startDragAndDrop(android.content.ClipData.newPlainText("batch-order", item.optString("id")), View.DragShadowBuilder(view), item.optString("id"), 0); true }
            check.setOnLongClickListener { row.startDragAndDrop(android.content.ClipData.newPlainText("batch-order", item.optString("id")), View.DragShadowBuilder(row), item.optString("id"), 0); true }
            row.setOnDragListener { _, event ->
                if (event.action == android.view.DragEvent.ACTION_DROP) {
                    val from = items.indexOfFirst { it.optString("id") == event.localState as? String }
                    if (from >= 0 && from != index) { val moved = items.removeAt(from); items.add(index, moved); render() }
                }; true
            }
            list.addView(row)
        }
    }
    button(toolbar, "全选") {
        checked.clear()
        items.forEach { checked.add(it.optString("id")) }
        render()
    }.apply { layoutParams = LinearLayout.LayoutParams(0, -2, 1f); isEnabled = items.isNotEmpty() }
    button(toolbar, "反选") {
        val ids = items.map { it.optString("id") }.toSet()
        checked.retainAll(ids)
        ids.forEach { if (!checked.remove(it)) checked.add(it) }
        render()
    }.apply { layoutParams = LinearLayout.LayoutParams(0, -2, 1f); isEnabled = items.isNotEmpty() }
    render()
    val scroll = ScrollView(activity).apply { addView(content) }
    val builder = MaterialAlertDialogBuilder(activity).setTitle(if (entries) "执行单元" else "任务").setView(scroll).setNegativeButton("取消", null).setPositiveButton("保存") { _, _ ->
        selection.put("order", JSONArray(items.map { it.optString("id") })).put("checked", JSONArray(items.map { it.optString("id") }.filter { it in checked })); saveBatchDraft(draft)
    }
    val sort = batchData.optJSONObject("profile_sort")
    if (entries && sort != null) builder.setNeutralButton("按指定排序") { _, _ ->
        val selectedGroup = batchGroup
        selection.put("order", JSONArray(items.map { it.optString("id") })).put("checked", JSONArray(items.map { it.optString("id") }.filter { it in checked }))
        request({ PyBridge.saveBatch(activity, selectedGroup, draft.toString()) }) { saved ->
            if (!saved.optBoolean("ok")) toast(saved.optString("message")) else request({ PyBridge.sortBatchUsers(activity, selectedGroup) }) { result -> toast(result.optString("message")); if (result.optBoolean("ok")) show("TASKS") }
        }
    }
    val dialog = builder.create()
    dialog.setOnShowListener { if (entries && sort != null) { dialog.getButton(android.app.AlertDialog.BUTTON_NEUTRAL).isEnabled = sort.optBoolean("enabled"); if (!sort.optBoolean("enabled")) toast(sort.optString("label")) } }
    dialog.show()
}

private fun WorkbenchUi.batchTaskParams() {
    val draft = batchData.getJSONObject("draft")
    val unitKey = batchData.optString("unit_key", "user")
    val checkedTaskIds = strings(draft.getJSONObject("tasks").optJSONArray("checked")).toSet()
    val tasks = objects(batchData.optJSONArray("tasks")).filter { it.optString("id") in checkedTaskIds }
    val checkedEntryIds = strings(
        (if (unitKey == "user") draft.getJSONObject("users") else draft.getJSONObject("units").getJSONObject(unitKey))
            .optJSONArray("checked")
    ).toSet()
    val scopedUsers = if (unitKey == "user") {
        objects(batchData.optJSONArray("entries"))
            .map { it.optString("id") }
            .filter { it.isNotEmpty() && it in checkedEntryIds }
    } else {
        emptyList()
    }
    if (!parameterGlobal && parameterUser !in scopedUsers) {
        parameterGlobal = true
        parameterUser = ""
    }
    val content = column().apply { val pad = (16 * resources.displayMetrics.density).toInt(); setPadding(pad, 8, pad, 0) }
    val scopeLabels = listOf("全部用户") + scopedUsers.map { SettingsUi.userLabel(it) }
    val scopeBtn = button(content, "") {}
    val list = column(); content.addView(list)
    fun refreshScopeText() {
        val label = if (parameterGlobal) "全部用户" else SettingsUi.userLabel(parameterUser).ifEmpty { "全部用户" }
        scopeBtn.text = "编辑范围：$label  ▾"
    }
    refreshScopeText()
    scopeBtn.setOnClickListener {
        val checked = if (parameterGlobal) 0 else scopedUsers.indexOf(parameterUser) + 1
        MaterialAlertDialogBuilder(activity).setTitle("选择编辑范围")
            .setSingleChoiceItems(scopeLabels.toTypedArray(), checked) { picker, index ->
                picker.dismiss()
                parameterGlobal = index == 0
                parameterUser = if (index == 0) "" else scopedUsers[index - 1]
                refreshScopeText()
                show("TASKS")
            }.setNegativeButton("取消", null).show()
    }
    if (tasks.isEmpty()) {
        text(list, "请先在「任务」中选择要执行的任务。", 12f)
    } else {
        tasks.forEach { item ->
            list.addView(SettingsUi.row(activity, item.optString("name"), "编辑参数").apply {
                setOnClickListener {
                    openTaskSettings(Intent(activity, TaskSettingsActivity::class.java)
                        .putExtra("username", if (parameterGlobal) taskUser else parameterUser)
                        .putExtra("task_id", item.optString("id"))
                        .putExtra("scope", if (parameterGlobal) "global" else "user"))
                }
            })
        }
    }
    MaterialAlertDialogBuilder(activity).setTitle("任务参数")
        .setView(ScrollView(activity).apply { addView(content) })
        .setPositiveButton("关闭", null).show()
}

private fun WorkbenchUi.ensureParameterUser() {
    if (parameterGlobal || parameterUser.isNotEmpty() || taskUser.isEmpty()) return
    parameterUser = taskUser
}

private fun WorkbenchUi.chooseParameterUser() {
    request({ PyBridge.listUsers(activity) }) { data ->
        if (!data.optBoolean("ok")) { toast(data.optString("message")); return@request }
        val names = strings(data.optJSONArray("users"))
        val labels = listOf("全部用户") + names.map { SettingsUi.userLabel(it) }
        val checked = when {
            parameterGlobal -> 0
            parameterUser in names -> names.indexOf(parameterUser) + 1
            else -> -1
        }
        MaterialAlertDialogBuilder(activity).setTitle("选择参数用户")
            .setSingleChoiceItems(labels.toTypedArray(), checked) { dialog, index ->
                dialog.dismiss()
                parameterGlobal = index == 0
                parameterUser = if (index == 0) "" else names[index - 1]
                show("TASKS")
            }.setNegativeButton("取消", null).show()
    }
}

private fun WorkbenchUi.singleTasks() {
    val header = card()
    status.optJSONObject("sync")?.optString("execution_username").orEmpty()
        .let { if (it.isNotEmpty()) taskUser = it }
    if (taskUser.isEmpty()) {
        request({ PyBridge.listUsers(activity) }) { data ->
            taskUser = data.optString("selected")
            if (taskUser.isNotEmpty()) show("TASKS") else text(header, "请先创建用户或从 PC 同步用户资料。")
        }
        return
    }
    ensureParameterUser()
    val choices = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = android.view.Gravity.CENTER_VERTICAL
    }
    header.addView(choices)
    button(choices, "参数用户：${if (parameterGlobal) "全部用户" else SettingsUi.userLabel(parameterUser).ifEmpty { "未选择" }}") {
        chooseParameterUser()
    }.layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
    button(choices, "刷新") { show("TASKS") }
    val loading = text(host, "正在读取任务…")
    request({ PyBridge.taskCatalog(activity, taskUser) }) { result ->
        host.removeView(loading)
        if (!result.optBoolean("ok")) { text(host, result.optString("message")); return@request }
        val all = objects(result.optJSONArray("tasks"))
        val searchBox = TextInputLayout(activity).apply {
            hint = "搜索名称或说明"
            boxBackgroundMode = TextInputLayout.BOX_BACKGROUND_OUTLINE
            val radius = 12 * resources.displayMetrics.density
            setBoxCornerRadii(radius, radius, radius, radius)
            setStartIconDrawable(R.drawable.ic_search)
        }
        val search = TextInputEditText(searchBox.context).apply { setSingleLine(); textSize = 16f; setText(query) }
        searchBox.addView(search, LinearLayout.LayoutParams(-1, -2))
        header.addView(searchBox, LinearLayout.LayoutParams(-1, -2).apply { topMargin = (8 * activity.resources.displayMetrics.density).toInt() })
        val filters = listOf("") + all.map { it.optString("group") }.distinct()
        if (group !in filters) group = ""
        val groupButton = button(header, "分组：${group.ifEmpty { "全部" }}") {}
        val list = column().also { host.addView(it) }
        fun render() {
            list.removeAllViews()
            val found = all.filter {
                (group.isEmpty() || it.optString("group") == group) &&
                    (it.optString("name") + it.optString("note")).contains(query, ignoreCase = true)
            }
            if (found.isEmpty()) text(list, "没有符合条件的任务")
            found.forEach { task ->
                val reason = task.optString("reason")
                list.addView(SettingsUi.row(activity, task.optString("name"),
                    "${task.optString("group")} · ${if (task.optBoolean("configurable")) "可配置" else "无需参数"}\n${reason.ifEmpty { task.optString("note") }}",
                    summaryMaxLines = if (reason.isEmpty()) 3 else null, indentSummary = true).apply {
                    setOnClickListener { taskDetail(task) }
                })
            }
        }
        groupButton.setOnClickListener {
            MaterialAlertDialogBuilder(activity).setTitle("任务分组").setItems(filters.map { it.ifEmpty { "全部" } }.toTypedArray()) { _, index ->
                group = filters[index]; groupButton.text = "分组：${group.ifEmpty { "全部" }}"; render()
            }.show()
        }
        search.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) { query = s.toString(); render() }
            override fun afterTextChanged(s: Editable?) {}
        })
        render()
    }
}

private fun WorkbenchUi.taskDetail(task: JSONObject) {
    val user = taskUser
    var taskDialog: AlertDialog? = null
    val parameterLabel = if (parameterGlobal) "全部用户"
        else "用户配置（${SettingsUi.userLabel(parameterUser)}）"
    val reason = when {
        status.optBoolean("busy") || AgentServer.pcControlsDevice() -> "已有任务在执行，请先结束"
        !A11yBridge.isReady() -> "请先在权限设置中开启无障碍服务"
        !Settings.canDrawOverlays(activity) -> "请先在权限设置中授予悬浮窗权限"
        else -> task.optString("reason")
    }
    val content = SettingsUi.dialogContent(activity)
    text(content, "执行用户：${SettingsUi.userLabel(user)}\n${task.optString("note")}\n" +
        "参数：$parameterLabel\n${reason.ifEmpty { "已具备准备条件，请确认游戏角色与所选用户一致。" }}")
    if (task.optBoolean("configurable")) button(content, "编辑参数") {
        taskDialog?.dismiss()
        openTaskSettings(Intent(activity, TaskSettingsActivity::class.java)
            .putExtra("username", if (parameterGlobal) user else parameterUser)
            .putExtra("task_id", task.optString("id"))
            .putExtra("scope", if (parameterGlobal) "global" else "user"))
    }
    if (!A11yBridge.isReady() || !Settings.canDrawOverlays(activity)) button(content, "权限设置") { taskDialog?.dismiss(); openTools("PERMISSIONS") }
    val dialog = MaterialAlertDialogBuilder(activity).setTitle(task.optString("name")).setView(SettingsUi.dialogScroll(activity, content))
        .setPositiveButton("准备任务", null).setNegativeButton("关闭", null).create()
    taskDialog = dialog
    dialog.setOnShowListener {
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).apply {
            isEnabled = reason.isEmpty()
            setOnClickListener {
                isEnabled = false
                request({ FloatService.prepareTask(activity, task.optString("id"), task.optString("name"), user) }) {
                    toast(it.optString("message")); dialog.dismiss()
                }
            }
        }
    }
    dialog.show()
}
