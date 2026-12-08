package com.lvjiang.app

import android.content.Intent
import android.view.View
import android.widget.LinearLayout
import androidx.appcompat.view.ContextThemeWrapper
import com.google.android.material.button.MaterialButton
import com.google.android.material.color.MaterialColors
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.tabs.TabLayout
import org.json.JSONArray
import org.json.JSONObject

internal fun WorkbenchUi.users() {
    if (browseUser.isEmpty()) browseUser = status.optJSONObject("sync")?.optString("execution_username").orEmpty()
    browseUserChanged(browseUser)
    val userBar = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = android.view.Gravity.CENTER_VERTICAL
    }
    host.addView(userBar, LinearLayout.LayoutParams(-1, -2).apply {
        bottomMargin = (4 * activity.resources.displayMetrics.density).toInt()
    })
    button(userBar, "当前查看：${SettingsUi.userLabel(browseUser).ifEmpty { "未选择" }}  ▾") {
        switchBrowsingUser()
    }.layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
    button(userBar, "用户管理") {
        activity.startActivity(Intent(activity, UserSettingsActivity::class.java))
    }
    val tabs = TabLayout(activity).apply {
        addTab(newTab().setText("用户数据"))
        addTab(newTab().setText("备战方案"))
        addTab(newTab().setText("战斗属性"))
        getTabAt(when (userSection) { "LOADOUT" -> 1; "COMBAT" -> 2; else -> 0 })?.select()
    }
    host.addView(tabs, LinearLayout.LayoutParams(-1, -2).apply {
        bottomMargin = (12 * activity.resources.displayMetrics.density).toInt()
    })
    tabs.addOnTabSelectedListener(object : TabLayout.OnTabSelectedListener {
        override fun onTabSelected(tab: TabLayout.Tab) {
            userSection = when (tab.position) { 1 -> "LOADOUT"; 2 -> "COMBAT"; else -> "DATA" }
            show("USERS")
        }
        override fun onTabUnselected(tab: TabLayout.Tab) {}
        override fun onTabReselected(tab: TabLayout.Tab) {}
    })
    if (browseUser.isEmpty()) { text(host, "选择用户后查看数据和备战。"); return }
    if (userSection != "DATA") { loadouts(); return }
    val username = browseUser
    request({ PyBridge.profileView(activity, username) }) { result ->
        if (!result.optBoolean("ok")) { text(host, result.optString("message")); return@request }
        dataItems = objects(result.optJSONArray("items"))
        renderDataView(username)
    }
}

private fun WorkbenchUi.renderDataView(username: String) {
    dataContent?.let { host.removeView(it) }
    val content = column()
    dataContent = content
    host.addView(content, LinearLayout.LayoutParams(-1, -2))

    if (dataItems.isEmpty()) { text(content, "暂无可展示的数据项"); return }

    val groups = dataItems.groupBy { "${it.optString("model")}:${it.optString("group")}" }
    if (dataGroupFilter.isNotEmpty() && dataGroupFilter !in groups) dataGroupFilter = ""
    if (groups.size > 1) renderGroupFilter(content, groups)
    val visible = if (dataGroupFilter.isEmpty()) groups else groups.filterKeys { it == dataGroupFilter }
    visible.forEach { (_, entries) -> renderGroupCard(content, entries, username) }
}

private fun WorkbenchUi.renderGroupFilter(parent: LinearLayout, groups: Map<String, List<JSONObject>>) {
    val options: List<Pair<String, String>> = listOf("" to "全部") + groups.map { (key, entries) ->
        val first = entries.first()
        key to "${first.optString("model_label")} · ${first.optString("group")}"
    }
    val labels = options.map { it.second }
    val current = options.firstOrNull { it.first == dataGroupFilter }?.second ?: "全部"

    val groupButton = button(parent, "分组：$current") {}
    groupButton.setOnClickListener {
        MaterialAlertDialogBuilder(activity).setTitle("选择分组")
            .setItems(labels.toTypedArray()) { _, index ->
                val (key, _) = options[index]
                if (dataGroupFilter != key) {
                    dataGroupFilter = key
                    renderDataView(browseUser)
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }
}

private fun WorkbenchUi.renderGroupCard(parent: LinearLayout, entries: List<JSONObject>, username: String) {
    val section = card(parent)
    val first = entries.first()
    sectionTitle(section, "${first.optString("model_label")} · ${first.optString("group")}")
    entries.forEach { entry ->
        val value = when {
            entry.optBoolean("locked") -> "[锁定]"
            !entry.optBoolean("collected") -> "未采集"
            else -> entry.optString("value") +
                if (entry.isNull("cap")) "" else "/${entry.optString("cap")}"
        }
        val row = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER_VERTICAL
            val pad = (10 * resources.displayMetrics.density).toInt()
            setPadding(0, pad, 0, pad)
            isClickable = true; isFocusable = true
            val ripple = android.util.TypedValue()
            activity.theme.resolveAttribute(android.R.attr.selectableItemBackground, ripple, true)
            setBackgroundResource(ripple.resourceId)
            setOnClickListener { profileHistory(username, entry, 0) }
        }
        section.addView(row)
        val body = column()
        row.addView(body, LinearLayout.LayoutParams(0, -2, 1f))
        val heading = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER_VERTICAL }
        body.addView(heading)
        text(heading, entry.optString("label"), 14f).layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        text(heading, value, 16f).apply { gravity = android.view.Gravity.END }
            .layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        val stamp = entry.optString("event_at").ifEmpty { entry.optString("updated_at") }
        val timestamp = runCatching {
            val date = runCatching { java.time.OffsetDateTime.parse(stamp).toLocalDateTime() }
                .getOrElse { java.time.LocalDateTime.parse(stamp) }
            date.format(java.time.format.DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm"))
        }.getOrDefault(stamp)
        if (timestamp.isNotEmpty()) text(body, timestamp, 12f).apply {
            setTextColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOnSurfaceVariant))
        }
        val allBtn = MaterialButton(ContextThemeWrapper(activity, R.style.ThemeOverlay_Lvjiang_TextButton)).apply {
            text = "对比全部"
            textSize = 12f
            isAllCaps = false
            minWidth = 0
            minimumWidth = 0
            val hPad = (10 * resources.displayMetrics.density).toInt()
            setPadding(hPad, 0, hPad, 0)
            setOnClickListener {
                allUsersFocus = entry
                show("ALL_USERS")
            }
        }
        row.addView(allBtn, LinearLayout.LayoutParams(-2, -2).apply {
            marginStart = (8 * activity.resources.displayMetrics.density).toInt()
            marginEnd = (4 * activity.resources.displayMetrics.density).toInt()
        })
        text(row, "›", 24f).apply { gravity = android.view.Gravity.CENTER }
            .layoutParams = LinearLayout.LayoutParams((24 * activity.resources.displayMetrics.density).toInt(), -2)
    }
}

internal fun WorkbenchUi.allUsers() {
    val focus = allUsersFocus ?: run { show("USERS"); return }
    val loading = text(host, "正在读取全部用户数据…")
    request({ PyBridge.profileAllUsers(activity, focus.optString("model"), focus.optString("key")) }) { result ->
        host.removeView(loading)
        if (!result.optBoolean("ok")) { text(host, result.optString("message")); return@request }
        val groups = objects(result.optJSONArray("groups"))
        if (groups.isEmpty()) text(host, "暂无可展示的数据项")
        groups.forEach { group ->
            val section = card()
            sectionTitle(section, group.optString("title"))
            objects(group.optJSONArray("items")).forEach { item ->
                val body = column()
                section.addView(body, LinearLayout.LayoutParams(-1, -2))
                val heading = LinearLayout(activity).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = android.view.Gravity.CENTER_VERTICAL
                }
                body.addView(heading)
                text(heading, item.optString("label"), 15f).apply { setTypeface(null, android.graphics.Typeface.BOLD) }
                    .layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
                if (!item.isNull("total")) {
                    text(heading, "合计 ${item.optString("total")}", 13f).apply {
                        setTextColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOnSurfaceVariant))
                    }
                }
                objects(item.optJSONArray("values")).forEach { entry ->
                    val row = LinearLayout(activity).apply {
                        orientation = LinearLayout.HORIZONTAL
                        gravity = android.view.Gravity.CENTER_VERTICAL
                        val pad = (4 * resources.displayMetrics.density).toInt()
                        setPadding((16 * resources.displayMetrics.density).toInt(), pad, 0, pad)
                    }
                    section.addView(row)
                    text(row, SettingsUi.userLabel(entry.optString("user")), 14f)
                        .layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
                    val raw = entry.optString("value", "")
                    val valueText = when {
                        !entry.optBoolean("collected") -> "未采集"
                        raw.isEmpty() -> "—"
                        item.isNull("cap") -> raw
                        else -> "$raw/${item.optString("cap")}"
                    }
                    text(row, valueText, 15f).apply { gravity = android.view.Gravity.END }
                        .layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
                }
            }
        }
    }
}

/** 备战与战斗属性视图：切换假设/计算方案/基础属性时只局部刷新结果区，不再整页重建。 */
private fun WorkbenchUi.loadouts() {
    val username = browseUser
    val loading = text(host, "正在读取备战…")
    request({ PyBridge.loadoutPlans(activity, username) }) { data ->
        host.removeView(loading)
        if (!data.optBoolean("ok")) { text(host, data.optString("message")); return@request }
        val plans = objects(data.optJSONArray("plans"))
        if (plans.none { it.optString("id") == loadoutPlan }) {
            loadoutPlan = data.optString("selected")
            loadoutScheme = ""; loadoutBase = ""
        }
        val header = column().also { host.addView(it) }
        val choices = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER_VERTICAL }
        header.addView(choices)
        val planButton = button(choices, "备战：${plans.firstOrNull { it.optString("id") == loadoutPlan }?.optString("name") ?: "请选择"}") {}
        planButton.layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        planButton.isEnabled = plans.isNotEmpty()
        button(choices, "扫描装备（${data.optInt("equipment_count")}）") { equipmentPool(username, 0) }
        val content = column().also { host.addView(it) }
        planButton.setOnClickListener {
            MaterialAlertDialogBuilder(activity).setTitle("选择备战方案")
                .setSingleChoiceItems(plans.map { it.optString("name") }.toTypedArray(), plans.indexOfFirst { it.optString("id") == loadoutPlan }) { dialog, index ->
                    dialog.dismiss()
                    loadoutPlan = plans[index].optString("id")
                    loadoutScheme = ""; loadoutBase = ""
                    planButton.text = "备战：${plans[index].optString("name")}"
                    refreshLoadoutBody(username, content)
                }.setNegativeButton("取消", null).show()
        }
        if (loadoutPlan.isEmpty()) { text(content, "尚无备战方案，请先扫描或从电脑同步。"); return@request }
        refreshLoadoutBody(username, content)
    }
}

private fun WorkbenchUi.refreshLoadoutBody(username: String, content: LinearLayout) {
    val token = ++loadoutRequest
    content.removeAllViews()
    text(content, "正在计算毕业率…")
    request({ PyBridge.loadoutView(activity, username, loadoutPlan, loadoutScheme, loadoutBase, loadoutAssumptions.toString()) }) { result ->
        if (token != loadoutRequest) return@request
        content.removeAllViews()
        if (!result.optBoolean("ok")) { text(content, result.optString("message")); return@request }
        if (userSection == "COMBAT") {
            val groups = objects(result.optJSONArray("combat_cards"))
            if (groups.isEmpty()) text(content, "请先在备战方案页选择有效的流派和基础属性。")
            groups.forEach { group ->
                val attributes = card(content)
                sectionTitle(attributes, group.optString("title"))
                objects(group.optJSONArray("items")).forEach { item ->
                    val row = LinearLayout(activity).apply {
                        orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER_VERTICAL
                        setPadding(0, (6 * resources.displayMetrics.density).toInt(), 0, (6 * resources.displayMetrics.density).toInt())
                    }
                    attributes.addView(row)
                    text(row, item.optString("label"), 13f).layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
                    text(row, if (item.optString("raw") == item.optString("effective")) item.optString("raw") else
                        "${item.optString("raw")} → ${item.optString("effective")}", 13f).apply {
                        gravity = android.view.Gravity.END
                    }.layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
                }
            }
            return@request
        }
        val summary = card(content)
        val metrics = result.optJSONObject("result")
        val metricsRow = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        summary.addView(metricsRow)
        text(metricsRow, if (metrics == null) "DPS —" else String.format(java.util.Locale.getDefault(), "DPS %,.0f", metrics.optDouble("dps")), 16f)
            .layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        text(metricsRow, if (metrics == null) "毕业率暂不可计算" else String.format(java.util.Locale.getDefault(), "毕业率 %.2f%%", metrics.optDouble("graduation_rate") * 100), 16f)
            .layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        val assumptions = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        summary.addView(assumptions)
        objects(result.optJSONArray("assumptions")).forEach { option ->
            assumptions.addView(MaterialButton(activity).apply {
                text = option.optString("label"); textSize = 12f; isAllCaps = false
                isCheckable = true; isChecked = option.optBoolean("checked")
                gravity = android.view.Gravity.CENTER; minWidth = 0
                setPadding(0, paddingTop, 0, paddingBottom)
                strokeWidth = if (isChecked) 0 else (1 * resources.displayMetrics.density).toInt()
                strokeColor = android.content.res.ColorStateList.valueOf(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOutline))
                backgroundTintList = android.content.res.ColorStateList.valueOf(if (isChecked)
                    MaterialColors.getColor(this, com.google.android.material.R.attr.colorSecondaryContainer) else android.graphics.Color.TRANSPARENT)
                setTextColor(MaterialColors.getColor(this, if (isChecked) com.google.android.material.R.attr.colorOnSecondaryContainer else com.google.android.material.R.attr.colorOnSurface))
                addOnCheckedChangeListener { _, checked ->
                    loadoutAssumptions.put(option.optString("key"), checked)
                    refreshLoadoutBody(username, content)
                }
            }, LinearLayout.LayoutParams(0, (48 * activity.resources.displayMetrics.density).toInt(), 1f).apply {
                if (assumptions.childCount > 0) marginStart = (4 * activity.resources.displayMetrics.density).toInt()
            })
        }
        if (result.optBoolean("contains_mock")) text(summary, "包含模拟装备，结果为模拟毕业率。", 12f)
        val reasons = result.optJSONArray("reasons") ?: JSONArray()
        if (reasons.length() > 0) text(summary, (0 until reasons.length()).joinToString("\n") { reasons.optString(it) })
        val selectors = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        summary.addView(selectors)
        fun selector(label: String, current: String, values: JSONArray?, currentLabel: String = current, optionObjects: JSONArray? = null, selected: (String) -> Unit) {
            val items = if (optionObjects != null) {
                (0 until optionObjects.length()).mapNotNull { i ->
                    val obj = optionObjects.optJSONObject(i) ?: return@mapNotNull null
                    val value = obj.optString("value")
                    val display = obj.optString("label").ifEmpty { value }
                    value to display
                }
            } else if (values != null) {
                (0 until values.length()).map {
                    val name = values.optString(it)
                    name to name
                }
            } else {
                emptyList()
            }
            val names = items.map { it.first }
            val labels = items.map { it.second }
            val displayCurrent = items.firstOrNull { it.first == current }?.second ?: currentLabel
            button(selectors, displayCurrent.ifEmpty { "选择$label" }) {
                MaterialAlertDialogBuilder(activity).setTitle(label).setSingleChoiceItems(labels.toTypedArray(), names.indexOf(current)) { dialog, index ->
                    dialog.dismiss(); selected(names[index]); refreshLoadoutBody(username, content)
                }.setNegativeButton("取消", null).show()
            }.apply {
                isEnabled = names.isNotEmpty(); textSize = 12f
                setPadding((6 * resources.displayMetrics.density).toInt(), paddingTop, (6 * resources.displayMetrics.density).toInt(), paddingBottom)
                setSingleLine(); setAutoSizeTextTypeUniformWithConfiguration(10, 12, 1, android.util.TypedValue.COMPLEX_UNIT_SP)
                layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
            }
        }
        selector("计算方案", result.optString("scheme"), result.optJSONArray("schemes")) { loadoutScheme = it }
        selector(
            "基础属性",
            result.optString("base_attribute"),
            result.optJSONArray("base_attributes"),
            currentLabel = result.optString("base_attribute_label").ifEmpty { result.optString("base_attribute") },
            optionObjects = result.optJSONArray("base_attribute_options"),
        ) { loadoutBase = it }
        if ((result.optJSONArray("schemes")?.length() ?: 0) == 0) text(summary, "请同步适用计算模型。", 12f)
        val equipment = card(content)
        sectionTitle(equipment, "方案装备")
        objects(result.optJSONArray("slots")).forEach { slot ->
            val item = slot.optJSONObject("equipment")
            val label = slot.optString("label")
            equipment.addView(SettingsUi.row(activity,
                if (item == null) label else "$label · ${item.optString("name")}",
                item?.optString("summary") ?: "尚未记录装备").apply {
                if (item != null) setOnClickListener { equipmentDetail(item) }
            })
        }
    }
}

private fun WorkbenchUi.equipmentDetail(item: JSONObject) {
    val content = SettingsUi.dialogContent(activity)
    text(content, item.optString("summary"), 13f).apply {
        setTextColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOnSurfaceVariant))
    }
    objects(item.optJSONArray("sections")).forEachIndexed { index, section ->
        if (index > 0) content.addView(View(activity).apply {
            setBackgroundColor(MaterialColors.getColor(this, com.google.android.material.R.attr.colorOutlineVariant))
        }, LinearLayout.LayoutParams(-1, (1 * activity.resources.displayMetrics.density).toInt()).apply {
            topMargin = (4 * activity.resources.displayMetrics.density).toInt()
            bottomMargin = (4 * activity.resources.displayMetrics.density).toInt()
        })
        objects(section.optJSONArray("items")).forEach { field ->
            val row = LinearLayout(activity).apply {
                orientation = LinearLayout.HORIZONTAL; gravity = android.view.Gravity.CENTER_VERTICAL
                val pad = (5 * resources.displayMetrics.density).toInt()
                setPadding(0, pad, 0, pad)
            }
            content.addView(row)
            val note = field.optString("note")
            val label = field.optString("label") + if (note == "转" || note == "原") " [$note]" else ""
            text(row, label, 14f).layoutParams = LinearLayout.LayoutParams(0, -2, 2f)
            text(row, field.optString("value"), 15f).apply { gravity = android.view.Gravity.END }
                .layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        }
    }
    val warnings = item.optJSONArray("warnings") ?: JSONArray()
    if (warnings.length() > 0) text(content, (0 until warnings.length()).joinToString("\n") { warnings.optString(it) }, 12f)
    if (item.optString("recorded_at").isNotEmpty()) text(content, "记录于 ${item.optString("recorded_at")}", 12f)
    MaterialAlertDialogBuilder(activity).setTitle(item.optString("name"))
        .setView(content).setPositiveButton("关闭", null).show()
}

private fun WorkbenchUi.equipmentPool(username: String, offset: Int) {
    request({ PyBridge.equipmentPool(activity, username, offset) }) { result ->
        if (!result.optBoolean("ok")) { toast(result.optString("message")); return@request }
        val content = SettingsUi.dialogContent(activity)
        val items = objects(result.optJSONArray("items"))
        if (items.isEmpty()) text(content, "尚无扫描装备，请先扫描或同步装备数据。")
        items.forEach { item ->
            content.addView(SettingsUi.row(activity, item.optString("name"), item.optString("summary")).apply {
                setOnClickListener { equipmentDetail(item) }
            })
        }
        val dialog = MaterialAlertDialogBuilder(activity).setTitle("扫描装备 · ${offset / 30 + 1} 页")
            .setView(SettingsUi.dialogScroll(activity, content)).setNegativeButton("关闭", null)
        if (offset > 0) dialog.setNeutralButton("上一页") { _, _ -> equipmentPool(username, maxOf(0, offset - 30)) }
        if (offset + items.size < result.optInt("total")) dialog.setPositiveButton("下一页") { _, _ -> equipmentPool(username, offset + 30) }
        dialog.show()
    }
}

private fun WorkbenchUi.profileHistory(user: String, entry: JSONObject, offset: Int) {
    request({ PyBridge.profileHistory(activity, user, entry.optString("model"), entry.optString("key"), offset) }) { result ->
        if (!result.optBoolean("ok")) { toast(result.optString("message")); return@request }
        val rows = objects(result.optJSONArray("records"))
        val opLabel = mapOf("meta" to "[锁定]", "reset" to "[重置]",
            "regen" to "[恢复]", "set" to "[更新]", "delta" to "[增量]")
        val body = rows.joinToString("\n\n") { row ->
            val op = row.optString("op_type").ifEmpty { row.optString("change_type") }
            val old = if (entry.optString("model") == "note") row.optString("old_value_text") else row.optString("old_value")
            val new = if (entry.optString("model") == "note") row.optString("value_text") else row.optString("new_value")
            "${opLabel[op] ?: ""} ${row.optString("event_at").ifEmpty { row.optString("ts") }}\n$old → $new\n${row.optString("source")} ${row.optString("reason")}".trim()
        }.ifEmpty { "暂无变更记录" }
        val content = SettingsUi.dialogContent(activity)
        content.addView(SettingsUi.label(activity, body).apply { setTextIsSelectable(true) })
        val dialog = MaterialAlertDialogBuilder(activity).setTitle("${entry.optString("label")} · ${offset / 50 + 1} 页")
            .setView(SettingsUi.dialogScroll(activity, content)).setNegativeButton("关闭", null)
        if (offset > 0) dialog.setNeutralButton("上一页") { _, _ -> profileHistory(user, entry, maxOf(0, offset - 50)) }
        if (offset + rows.size < result.optInt("total")) dialog.setPositiveButton("下一页") { _, _ -> profileHistory(user, entry, offset + 50) }
        dialog.show()
    }
}
