package com.lvjiang.app

import android.content.Context
import android.util.Log
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import org.json.JSONObject
import java.io.File

/**
 * PyBridge — Chaquopy 调用的唯一入口。
 *
 * 三处都要用 Python（MainActivity 自检、FloatService 任务、后续的引导页），
 * 各写一遍 `if (!Python.isStarted()) Python.start(...)` 迟早会漏，
 * 而 Python.start 重复调用会直接抛异常。统一收在这里。
 *
 * 所有方法都是阻塞的，必须在工作线程调用；Python 侧任务本身是异步的
 * （start 立刻返回，靠 status 轮询看进度），所以这里的阻塞都是毫秒级，
 * 唯一的例外是首次 ensureStarted（解释器初始化 + 模块导入，秒级）。
 */
object PyBridge {

    private const val TAG = "PyBridge"
    // 顺序即加载顺序：yysls_tuning、yysls_linger 与 yysls_story 声明依赖 yysls，必须排在其后。
    private const val CONFIGURED_APPS = "task_history,yysls,yysls_tuning,yysls_linger,yysls_story"
    private const val MODULE = "lvjiang.runtime.ondevice.task_runner"
    private const val SETTINGS_MODULE = "lvjiang.runtime.ondevice.task_settings"
    private const val USER_SETTINGS_MODULE = "lvjiang.runtime.ondevice.user_settings"
    private const val CALIB_MODULE = "lvjiang.runtime.ondevice.screen_calib_api"
    private const val OFFLINE_MODULE = "lvjiang.runtime.ondevice.offline"
    private const val ACCOUNT_MODULE = "lvjiang.runtime.ondevice.account_api"
    private const val UPDATE_MODULE = "lvjiang.runtime.ondevice.update_api"

    @Volatile
    private var startFailure: String? = null
    private var presetInitialized = false

    /** 启动解释器（幂等）。失败原因会被记住，避免每次调用都重跑一遍必然失败的初始化。 */
    @Synchronized
    fun ensureStarted(context: Context): String? {
        startFailure?.let { return it }
        return try {
            if (!Python.isStarted()) {
                Python.start(AndroidPlatform(context.applicationContext))
            }
            Python.getInstance()
                .getModule("lvjiang.runtime.ondevice.plugins")
                .callAttr("configure_apps", CONFIGURED_APPS)
            if (!presetInitialized) {
                val preset = File(context.cacheDir, "lvjiang-preset.zip")
                context.assets.open("lvjiang-preset.zip").use { input ->
                    preset.outputStream().use { output -> input.copyTo(output) }
                }
                val result = JSONObject(Python.getInstance().getModule("lvjiang.runtime.ondevice.bootstrap")
                    .callAttr("initialize", preset.absolutePath).toString())
                if (!result.optBoolean("ok")) throw IllegalStateException(result.optString("message"))
                presetInitialized = true
            }
            null
        } catch (e: Throwable) {
            val msg = "Python 启动失败：${e.message}"
            Log.e(TAG, msg, e)
            startFailure = msg
            msg
        }
    }

    private fun module(context: Context, name: String = MODULE): PyObject {
        ensureStarted(context)?.let { throw IllegalStateException(it) }
        return Python.getInstance().getModule(name)
    }

    /**
     * 调 task_runner 的某个函数，返回解析好的 JSON 对象。
     *
     * Python 侧的四个入口都返回 JSON 文本且自己吞掉异常，所以正常路径不会抛；
     * 能抛到这里的只有「解释器/模块层面就没起来」，统一包装成
     * `{ok:false, message:...}`，调用方不必再写一层 try。
     */
    private fun callJson(
        context: Context,
        fn: String,
        vararg args: Any?,
        moduleName: String = MODULE,
    ): JSONObject {
        return try {
            JSONObject(module(context, moduleName).callAttr(fn, *args).toString())
        } catch (e: Throwable) {
            Log.e(TAG, "调用 $fn 失败", e)
            JSONObject().apply {
                put("ok", false)
                put("state", "failed")
                put("message", "${e.javaClass.simpleName}: ${e.message}")
            }
        }
    }

    /** 可执行任务清单：`{ok, tasks:[{id,name,source}], error}` */
    fun listTasks(context: Context): JSONObject = callJson(context, "list_tasks")
    fun listUsers(context: Context): JSONObject = callJson(context, "list_users")
    fun getUserSettings(context: Context, username: String): JSONObject =
        callJson(context, "get_user", username, moduleName = USER_SETTINGS_MODULE)

    fun createUser(context: Context, username: String): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束 PC 任务")
        else callJson(context, "create_user", username, moduleName = USER_SETTINGS_MODULE)
    }

    fun saveUserAttributes(context: Context, username: String, payload: String, baseline: String): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束 PC 任务")
        else callJson(context, "save_attributes", username, payload, baseline, moduleName = USER_SETTINGS_MODULE)
    }
    fun selectUser(context: Context, username: String): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) {
            JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束 PC 任务")
        } else {
            callJson(context, "select_user", username)
        }
    }

    /** 启动任务：`{ok, message}`。ok=false 时任务未启动，message 可直接 toast。 */
    fun startTask(context: Context, taskId: String, username: String = ""): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) {
            JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束 PC 任务")
        } else {
            callJson(context, "start_task", taskId, "", username)
        }
    }

    /** 请求停止：`{ok, message}` */
    fun stopTask(context: Context): JSONObject = callJson(context, "stop_task")
    fun pauseTask(context: Context): JSONObject = callJson(context, "pause_task")

    /**
     * 继续：暂停的手机任务不占用控制器，PC 可以在这期间接管设备；
     * 接管期间必须拒绝继续，否则两端会同时往屏幕上发输入。
     */
    fun resumeTask(context: Context): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) {
            JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束 PC 任务")
        } else {
            callJson(context, "resume_task")
        }
    }
    fun applySync(context: Context, path: String, preserveTaskParams: Boolean, preserveBatchConfig: Boolean): JSONObject =
        callJson(context, "apply_sync", path, preserveTaskParams, preserveBatchConfig, moduleName = OFFLINE_MODULE)
    fun historyTransfer(context: Context, operation: String, payload: String): JSONObject =
        callJson(context, "request", operation, payload, moduleName = "lvjiang.runtime.ondevice.history_transfer")

    // ── 账户（登录/登出/状态/同步）────────────────────────────
    fun accountStatus(context: Context): JSONObject =
        callJson(context, "account_status", moduleName = ACCOUNT_MODULE)
    fun accountDevices(context: Context): JSONObject =
        callJson(context, "account_devices", moduleName = ACCOUNT_MODULE)
    fun accountLogin(context: Context, login: String, password: String): JSONObject =
        callJson(context, "account_login", login, password, moduleName = ACCOUNT_MODULE)
    fun accountLogout(context: Context): JSONObject =
        callJson(context, "account_logout", moduleName = ACCOUNT_MODULE)
    fun accountSync(context: Context): JSONObject =
        callJson(context, "account_sync", moduleName = ACCOUNT_MODULE)
    fun accountHeartbeatStart(context: Context): JSONObject =
        callJson(context, "account_heartbeat_start", moduleName = ACCOUNT_MODULE)
    fun accountHeartbeatStop(context: Context): JSONObject =
        callJson(context, "account_heartbeat_stop", moduleName = ACCOUNT_MODULE)
    fun accountProfileStatus(context: Context): JSONObject =
        callJson(context, "account_profile_status", moduleName = ACCOUNT_MODULE)
    fun accountClearProfile(context: Context): JSONObject =
        callJson(context, "account_clear_profile", moduleName = ACCOUNT_MODULE)

    fun checkRuntime(context: Context, ocr: Boolean = true, screenRepetitions: Int = 0): JSONObject =
        callJson(context, "check_runtime", ocr, screenRepetitions, moduleName = OFFLINE_MODULE)

    /** 状态快照：`{state, task_name, message, elapsed, stopping, logs}` */
    fun status(context: Context): JSONObject = callJson(context, "get_status")

    fun listTaskSettings(context: Context, username: String, scope: String = "user"): JSONObject =
        callJson(context, "list_settings", username, scope, moduleName = SETTINGS_MODULE)

    fun getTaskSettings(context: Context, username: String, taskId: String, scope: String = "user"): JSONObject =
        callJson(context, "get_settings", username, taskId, scope, moduleName = SETTINGS_MODULE)

    fun previewTaskSettings(context: Context, username: String, taskId: String, payload: String,
                            scope: String = "user"): JSONObject =
        callJson(context, "preview_parameters", username, taskId, payload, scope, moduleName = SETTINGS_MODULE)

    fun saveTaskSettings(context: Context, username: String, taskId: String, token: String,
                         payload: String, reset: Boolean = false, scope: String = "user"): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) {
            JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束 PC 任务")
        } else {
            callJson(context, "save_settings", username, taskId, token, payload, reset, scope, moduleName = SETTINGS_MODULE)
        }
    }

    private const val BATCH_MODULE = "lvjiang.runtime.ondevice.batch"
    fun batchEditor(context: Context, groupId: String = ""): JSONObject = callJson(context, "editor", groupId, moduleName = BATCH_MODULE)
    fun batchLifecycle(context: Context, workflows: String, values: String): JSONObject = callJson(context, "lifecycle_preview", workflows, values, moduleName = BATCH_MODULE)
    fun saveBatchDefinition(context: Context, groupId: String, token: String, payload: String): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束")
        else callJson(context, "save_definition", groupId, token, payload, moduleName = BATCH_MODULE)
    }
    fun deleteBatchDefinition(context: Context, groupId: String, token: String): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束")
        else callJson(context, "delete_definition", groupId, token, moduleName = BATCH_MODULE)
    }
    fun batchView(context: Context, groupId: String = ""): JSONObject = callJson(context, "view", groupId, moduleName = BATCH_MODULE)
    fun batchHistory(context: Context, runId: String = ""): JSONObject = callJson(context, "history", runId, moduleName = BATCH_MODULE)
    fun sortBatchUsers(context: Context, groupId: String): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束")
        else callJson(context, "sort_users", groupId, moduleName = BATCH_MODULE)
    }
    fun saveBatch(context: Context, groupId: String, payload: String, reset: Boolean = false): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束")
        else callJson(context, "save", groupId, payload, reset, moduleName = BATCH_MODULE)
    }
    fun prepareBatch(context: Context, groupId: String): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束")
        else callJson(context, "prepare", groupId, moduleName = BATCH_MODULE)
    }
    fun startBatch(context: Context, groupId: String, token: String): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束")
        else callJson(context, "start", groupId, token, moduleName = BATCH_MODULE)
    }
    private const val QUEUE_MODULE = "lvjiang.runtime.ondevice.queue"
    fun pushDeviceQueue(context: Context, planJson: String): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束")
        else callJson(context, "push", planJson, moduleName = QUEUE_MODULE)
    }
    fun startDeviceQueue(context: Context, queueId: String = ""): JSONObject = synchronized(AgentServer.executionLock) {
        if (AgentServer.pcControlsDevice()) JSONObject().put("ok", false).put("message", "PC 正在执行，请先结束")
        else callJson(context, "start", queueId, moduleName = QUEUE_MODULE)
    }
    fun deviceQueueStatus(context: Context, queueId: String = "", sinceSeq: Int = 0): JSONObject =
        callJson(context, "status", queueId, sinceSeq, moduleName = QUEUE_MODULE)
    fun skipDeviceQueueTask(context: Context): JSONObject =
        callJson(context, "skip_current", moduleName = QUEUE_MODULE)
    fun stopDeviceQueue(context: Context): JSONObject =
        callJson(context, "stop", moduleName = QUEUE_MODULE)
    fun cancelAllDeviceQueue(context: Context): JSONObject =
        callJson(context, "cancel_all", moduleName = QUEUE_MODULE)

    private const val WORKBENCH_MODULE = "lvjiang.runtime.ondevice.workbench"
    private const val LOADOUT_VIEW_MODULE = "lvjiang.apps.yysls.runtime.ondevice.loadout_view"
    fun loadoutPlans(context: Context, username: String): JSONObject =
        callJson(context, "list_plans", username, moduleName = LOADOUT_VIEW_MODULE)
    fun loadoutView(context: Context, username: String, planId: String, scheme: String, base: String, assumptions: String): JSONObject =
        callJson(context, "plan_view", username, planId, scheme, base, assumptions, moduleName = LOADOUT_VIEW_MODULE)
    fun equipmentPool(context: Context, username: String, offset: Int): JSONObject =
        callJson(context, "equipment_pool", username, offset, moduleName = LOADOUT_VIEW_MODULE)
    fun taskCatalog(context: Context, username: String): JSONObject =
        callJson(context, "task_catalog", username, moduleName = WORKBENCH_MODULE)
    fun profileView(context: Context, username: String): JSONObject =
        callJson(context, "profile_view", username, moduleName = WORKBENCH_MODULE)
    fun profileAllUsers(context: Context, model: String, key: String): JSONObject =
        callJson(context, "profile_all_users", model, key, moduleName = WORKBENCH_MODULE)
    fun profileHistory(context: Context, username: String, model: String, key: String, offset: Int): JSONObject =
        callJson(context, "profile_history", username, model, key, offset, moduleName = WORKBENCH_MODULE)
    fun taskHistory(context: Context, runId: String = ""): JSONObject =
        callJson(context, "task_history", runId, moduleName = WORKBENCH_MODULE)
    fun publicContent(context: Context, kind: String, refresh: Boolean = false): JSONObject =
        callJson(context, "public_content", kind, refresh, moduleName = WORKBENCH_MODULE)
    /** 应用内更新：校验下载到的 APK（三态 verified: true/false/null）。 */
    fun verifyApk(context: Context, path: String, version: String): JSONObject =
        callJson(context, "verify_apk", path, version, moduleName = UPDATE_MODULE)

    fun respondInteraction(context: Context, requestId: String, accepted: Boolean): JSONObject =
        callJson(context, "respond_interaction", requestId, accepted)

    /** 屏幕标定接口（CalibActivity 用）：calib_info / calib_capture / calib_locate / calib_solve / calib_save / … */
    fun calib(context: Context, fn: String, vararg args: Any?): JSONObject =
        callJson(context, fn, *args, moduleName = CALIB_MODULE)
}
