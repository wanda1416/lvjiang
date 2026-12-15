package com.lvjiang.app

import android.accessibilityservice.GestureDescription
import android.net.LocalServerSocket
import android.net.LocalSocket
import android.os.Build
import android.os.Process
import android.util.Log
import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.EOFException
import java.io.IOException
import java.io.File
import java.io.RandomAccessFile
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.atomic.AtomicInteger

/**
 * AgentServer — 把设备端的无障碍 / Shizuku 能力借给 PC 端用的代理通道。
 *
 * PC 端（src/lvjiang/core/android/agent.py）经 `adb forward tcp:<port> localabstract:lvjiang-agent`
 * 连进来，之后截图走 takeScreenshot、点击/拖拽/推住走 dispatchGesture、BACK/HOME 走
 * performGlobalAction —— 替代 PC 端原先的 `adb shell input tap/swipe` 与 `screencap -p`：
 * 手势是同步落地的（回调后才返回），推住不放能真正停住，而 `input swipe` 两者都做不到。
 *
 * 线协议（PC 与这里各一份实现，改一边必须同步改另一边）：
 *   请求：4 字节大端长度 + UTF-8 JSON `{"op": "...", ...}`
 *   响应：4 字节大端长度 + UTF-8 JSON 头；若头里有 `"bin": N`，后面紧跟 N 字节二进制负载
 * 同一连接上请求串行，一问一答；服务端对所有 op 加全局锁，跨连接也串行。
 *
 * 安全：abstract 命名空间的 socket 设备上任何进程都能连，所以只接受 adbd（shell uid 2000 /
 * root）和本进程自己的连接，其余直接断开 —— 否则任意 app 都能往屏幕上注入手势。
 *
 * 生命周期跟着进程走：App.onCreate 启动，进程死则随之消失。无障碍开关打开时系统会
 * 常驻绑定本进程，因此对用户来说"开了无障碍 = 代理在线"，不需要额外的开关。
 */
object AgentServer {

    val SOCKET_NAME = if (BuildConfig.APPLICATION_ID == "com.lvjiang.app") "lvjiang-agent" else "lvjiang-agent-${BuildConfig.APPLICATION_ID.substringAfterLast('.')}"
    const val PROTOCOL_VERSION = 4

    private const val TAG = "AgentServer"

    /** 请求体上限：正常请求只有几十字节，超出一律视为异常连接 */
    private const val MAX_REQUEST_BYTES = 1 shl 20

    /** 执行租约超过该时长没有心跳就释放，允许下一条连接重新建立 */
    private const val LEASE_TTL_MS = 15_000L
    /** PC 端心跳间隔；网络抖动时允许漏掉 2 次 */
    private const val HEARTBEAT_INTERVAL_MS = 5_000L

    private const val UID_ROOT = 0
    private const val UID_SHELL = 2000

    /**
     * session 目录里**不允许导出到 PC** 的文件。
     * `account_token` 是本机登录令牌（凭据），PC 端做分析/备份用不到；
     * `instance.id`、`account.json` 属于本机身份，一并挡住，避免 PC 侧误存。
     */
    private val SESSION_EXPORT_DENY = setOf("account_token", "instance.id", "account.json")

    /** PNG 文件头，用于判定 Shizuku screencap 回的是图还是错误文本 */
    private val PNG_MAGIC = byteArrayOf(0x89.toByte(), 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A)

    @Volatile
    private var server: LocalServerSocket? = null

    private val activeClients = AtomicInteger(0)

    @Volatile
    private var connectedSinceMs = 0L

    @Volatile
    private var lastOp = ""

    @Volatile
    private var lastOpOk = false

    @Volatile
    private var lastOpAtMs = 0L

    /** 应用 Context（App.onCreate 登记），标定覆盖层要用；无障碍服务在时优先用它的 */
    @Volatile
    var appContext: android.content.Context? = null

    /** 所有 op 串行：手势与截图本来就不该并发，省掉各桥接对象的并发考虑 */
    val executionLock = Any()
    /** 租约状态只由这个锁保护；心跳不走 executionLock，避免被长手势卡住 */
    private val leaseLock = Any()
    @Volatile private var pcOwner: Long? = null
    @Volatile private var pcOwnerClientId: String? = null
    @Volatile private var pcOwnerSocket: LocalSocket? = null
    @Volatile private var pcOwnerToken: String? = null
    @Volatile private var pcOwnerEpoch: Long = 0L
    @Volatile private var pcOwnerHeartbeatMs: Long = 0L
    private var uploadFile: File? = null
    private var uploadPreserveTaskParams = true
    private var uploadPreserveBatchConfig = true
    private var uploadSize = 0L
    private var uploadHash = ""
    private val controlOps = setOf("screenshot", "tap", "long_press", "swipe", "hold_move", "gesture", "key", "shell", "calib_set", "calib_clear", "calib_mark")
    /** 会驱动设备或修改标定状态的 op 必须持有租约；截图只读，允许诊断连接使用 */
    private val leaseRequiredOps = controlOps - "screenshot"

    fun pcControlsDevice(): Boolean = synchronized(leaseLock) {
        expireLeaseIfNeededLocked()
        pcOwner != null
    }

    private fun nowMs(): Long = System.currentTimeMillis()

    private fun clearLeaseLocked(closeSocket: Boolean = false) {
        val socket = pcOwnerSocket
        pcOwner = null
        pcOwnerClientId = null
        pcOwnerSocket = null
        pcOwnerToken = null
        pcOwnerHeartbeatMs = 0L
        FloatService.setPcConnected(false)
        if (closeSocket && socket != null) {
            try {
                socket.close()
            } catch (_: IOException) {
            }
        }
    }

    private fun expireLeaseIfNeededLocked(now: Long = nowMs()): Boolean {
        val owner = pcOwner ?: return false
        if (now - pcOwnerHeartbeatMs <= LEASE_TTL_MS) return false
        Log.i(TAG, "执行租约超过 ${LEASE_TTL_MS}ms 无心跳，释放给新连接")
        clearLeaseLocked(closeSocket = true)
        return true
    }

    private fun leaseInfoLocked(header: JSONObject): JSONObject {
        pcOwnerToken?.let { header.put("lease_token", it) }
        header.put("lease_epoch", pcOwnerEpoch)
        header.put("lease_ttl_ms", LEASE_TTL_MS)
        header.put("heartbeat_interval_ms", HEARTBEAT_INTERVAL_MS)
        return header
    }

    private fun leaseBusyLocked(): Pair<JSONObject, ByteArray?> {
        val header = JSONObject()
            .put("ok", false)
            .put("error", "设备已被另一条 PC 执行连接占用")
            .put("retryable", true)
            .put("error_code", "lease_busy")
            .put("lease_epoch", pcOwnerEpoch)
            .put("lease_ttl_ms", LEASE_TTL_MS)
            .put("heartbeat_interval_ms", HEARTBEAT_INTERVAL_MS)
        pcOwnerClientId?.let { header.put("holder_client_id", it) }
        if (pcOwnerHeartbeatMs > 0) {
            header.put("holder_age_ms", (nowMs() - pcOwnerHeartbeatMs).coerceAtLeast(0L))
        }
        Log.w(TAG, "设备已被另一条 PC 执行连接占用")
        return header to null
    }

    private fun ownsLease(threadId: Long): Boolean = synchronized(leaseLock) {
        expireLeaseIfNeededLocked()
        pcOwner == threadId
    }

    private fun heartbeat(req: JSONObject): Pair<JSONObject, ByteArray?> {
        val clientId = req.optString("client_id", "").trim()
        val token = req.optString("lease_token", "").trim()
        val epoch = req.optLong("lease_epoch", 0L)
        synchronized(leaseLock) {
            val now = nowMs()
            val expired = expireLeaseIfNeededLocked(now)
            val valid = (
                pcOwner != null
                && token.isNotEmpty()
                && token == pcOwnerToken
                && (epoch <= 0L || epoch == pcOwnerEpoch)
                && (clientId.isEmpty() || clientId == pcOwnerClientId)
            )
            if (valid) {
                pcOwnerHeartbeatMs = now
                return ok(leaseInfoLocked(JSONObject().put("lease_valid", true)))
            }
            val header = JSONObject()
                .put("ok", true)
                .put("lease_valid", false)
                .put("reason", if (expired) "lease_expired" else "lease_lost")
                .put("lease_epoch", pcOwnerEpoch)
                .put("lease_ttl_ms", LEASE_TTL_MS)
                .put("heartbeat_interval_ms", HEARTBEAT_INTERVAL_MS)
            pcOwnerClientId?.let { header.put("holder_client_id", it) }
            return header to null
        }
    }

    private fun localTaskState(): String =
        PyBridge.status(requireNotNull(appContext)).optString("state")

    /**
     * 任务还活着（含已暂停）：下发配置这类要独占配置的操作仍然要拦，
     * 否则会被一个随时可能继续的任务读到半套配置。历史回传只读终态记录，
     * 不受此限制。
     */
    private fun localTaskAlive(): Boolean =
        localTaskState() in setOf("running", "pausing", "paused", "stopping")

    /**
     * 任务正在驱动设备：只有这几种状态才会和代理抢屏幕。
     * 暂停后手机不再发输入，另一端可以接管；接管期间继续被拒绝，
     * 见 PyBridge.resumeTask。
     */
    private fun localTaskDriving(): Boolean =
        localTaskState() in setOf("running", "pausing", "stopping")

    fun isRunning(): Boolean = server != null

    fun activeConnectionCount(): Int = activeClients.get()

    fun isPcConnected(): Boolean = activeConnectionCount() > 0

    fun lastCommandSummary(): String = when {
        lastOp.isEmpty() -> "尚无指令"
        lastOpOk -> "$lastOp 成功"
        else -> "$lastOp 失败"
    }

    /** 幂等启动；socket 名被占用（极少见）只记日志，不影响 app 其它功能 */
    @Synchronized
    fun start() {
        if (server != null) return
        val s = try {
            LocalServerSocket(SOCKET_NAME)
        } catch (e: IOException) {
            Log.e(TAG, "监听 $SOCKET_NAME 失败", e)
            return
        }
        server = s
        Thread({ acceptLoop(s) }, "lvjiang-agent-accept").apply {
            isDaemon = true
            start()
        }
        Log.i(TAG, "代理通道已监听 localabstract:$SOCKET_NAME")
    }

    @Synchronized
    fun stop() {
        val s = server ?: return
        server = null
        try {
            s.close()
        } catch (_: IOException) {
        }
        Log.i(TAG, "代理通道已关闭")
    }

    private fun acceptLoop(s: LocalServerSocket) {
        while (server === s) {
            val client = try {
                s.accept()
            } catch (e: IOException) {
                if (server === s) Log.w(TAG, "accept 失败", e)
                break
            }
            Thread({ serve(client) }, "lvjiang-agent-conn").apply {
                isDaemon = true
                start()
            }
        }
    }

    private fun serve(client: LocalSocket) {
        var counted = false
        try {
            val uid = try {
                client.peerCredentials.uid
            } catch (e: IOException) {
                -1
            }
            if (uid != UID_ROOT && uid != UID_SHELL && uid != Process.myUid()) {
                Log.w(TAG, "拒绝来自 uid=$uid 的连接（只接受 adb / 本进程）")
                return
            }
            val count = activeClients.incrementAndGet()
            counted = true
            if (count == 1) {
                connectedSinceMs = System.currentTimeMillis()
                lastOp = ""
                lastOpOk = false
                lastOpAtMs = 0L
            }
            // PC 控制期间隐藏悬浮球并收起面板，避免进入 screencap/scrcpy 截图，
            // 也避免用户从悬浮面板并行发起另一套操作。
            // 仅连接不占用执行；control_begin 才隐藏悬浮入口。
            val input = DataInputStream(client.inputStream.buffered())
            val output = DataOutputStream(client.outputStream.buffered())
            while (true) {
                val len = try {
                    input.readInt()
                } catch (_: EOFException) {
                    return
                }
                if (len <= 0 || len > MAX_REQUEST_BYTES) {
                    Log.w(TAG, "请求长度非法 $len，断开")
                    return
                }
                val buf = ByteArray(len)
                input.readFully(buf)
                val (header, payload) = handle(String(buf, Charsets.UTF_8), client)
                writeResponse(output, header, payload)
            }
        } catch (e: IOException) {
            Log.d(TAG, "连接结束: ${e.message}")
        } finally {
            if (counted) {
                synchronized(leaseLock) {
                    if (pcOwner == Thread.currentThread().id && pcOwnerSocket === client) {
                        clearLeaseLocked(closeSocket = false)
                    }
                }
                val remaining = activeClients.decrementAndGet().coerceAtLeast(0)
                if (remaining == 0) {
                    connectedSinceMs = 0L
                    FloatService.setPcConnected(false)
                }
            }
            try {
                client.close()
            } catch (_: IOException) {
            }
        }
    }

    private fun writeResponse(out: DataOutputStream, header: JSONObject, payload: ByteArray?) {
        if (payload != null) header.put("bin", payload.size)
        val bytes = header.toString().toByteArray(Charsets.UTF_8)
        out.writeInt(bytes.size)
        out.write(bytes)
        if (payload != null) out.write(payload)
        out.flush()
    }

    // ─── 请求分发 ───────────────────────────────────────────

    /**
     * 处理一条请求，返回 (JSON 头, 二进制负载或 null)。
     * 与 socket 无关，便于自检里直接调用。任何异常都折叠成 ok=false，连接不会因此断掉。
     */
    fun handle(requestJson: String, client: LocalSocket? = null): Pair<JSONObject, ByteArray?> {
        val req = try {
            JSONObject(requestJson)
        } catch (e: Exception) {
            return fail("请求不是合法 JSON: ${e.message}")
        }
        val op = req.optString("op", "")
        // 心跳不走 executionLock：长手势/截图持锁时仍必须能续租，否则会被误判掉线。
        if (op == "control_heartbeat") {
            return heartbeat(req)
        }
        if (op == "offline_start") {
            val context = appContext ?: return fail("应用尚未初始化")
            if (pcControlsDevice()) return fail("PC 正在控制设备，请先停止 PC 任务")
            val startErr = FloatService.ensureStarted(context)
            if (startErr != null) return fail(startErr)
        }
        val result = try {
            synchronized(executionLock) {
                if (op in controlOps && localTaskDriving()) {
                    fail("手机离线任务正在执行，请先结束任务")
                } else if (op in leaseRequiredOps && !ownsLease(Thread.currentThread().id)) {
                    leaseBusyLocked()
                } else {
                    dispatch(op, req, client)
                }
            }
        } catch (e: Throwable) {
            Log.e(TAG, "op=$op 执行异常", e)
            fail("$op 执行异常: $e")
        }
        if (op.isNotEmpty() && op != "ping" && op != "status") {
            lastOp = op
            lastOpOk = result.first.optBoolean("ok", false)
            lastOpAtMs = System.currentTimeMillis()
        }
        return result
    }

    private fun dispatch(op: String, req: JSONObject, client: LocalSocket? = null): Pair<JSONObject, ByteArray?> = when (op) {
        "ping", "status" -> ok(status())
        "screenshot" -> screenshot(req)
        "tap" -> tap(req)
        "long_press" -> longPress(req)
        "swipe" -> swipe(req)
        "hold_move" -> holdMove(req)
        "gesture" -> gesture(req)
        "key" -> key(req)
        "shell" -> shell(req)
        "calib_get" -> ok(calibInfo())
        "calib_set" -> calibSet(req)
        "calib_clear" -> calibClear()
        "calib_mark" -> calibMark(req)
        "calib_hide" -> calibHide()
        "float_icon" -> floatIcon(req)
        "control_begin" -> {
            if (localTaskDriving()) {
                fail("手机离线任务正在执行，请先结束任务")
            } else {
                val reqClientId = req.optString("client_id", "").trim()
                val reqToken = req.optString("lease_token", "").trim()
                val reqEpoch = req.optLong("lease_epoch", 0L)
                synchronized(leaseLock) {
                    val now = nowMs()
                    expireLeaseIfNeededLocked(now)
                    val sameThread = pcOwner == Thread.currentThread().id
                    val sameClient = (
                        !sameThread
                        && pcOwner != null
                        && reqClientId.isNotEmpty()
                        && reqClientId == pcOwnerClientId
                    )
                    when {
                        sameThread -> {
                            pcOwnerHeartbeatMs = now
                            ok(leaseInfoLocked(JSONObject()))
                        }
                        pcOwner != null && !sameClient -> leaseBusyLocked()
                        else -> {
                            val staleSocket = pcOwnerSocket
                            val tokenMatches = (
                                sameClient
                                && reqToken.isNotEmpty()
                                && reqToken == pcOwnerToken
                                && (reqEpoch <= 0L || reqEpoch == pcOwnerEpoch)
                            )
                            pcOwner = Thread.currentThread().id
                            pcOwnerClientId = reqClientId.ifEmpty { null }
                            pcOwnerSocket = client
                            if (!tokenMatches) {
                                pcOwnerToken = UUID.randomUUID().toString()
                                pcOwnerEpoch += 1L
                            }
                            pcOwnerHeartbeatMs = now
                            FloatService.setPcConnected(true)
                            if (staleSocket != null && staleSocket !== client) {
                                Log.i(TAG, "接管执行租约，关闭旧连接")
                                try {
                                    staleSocket.close()
                                } catch (_: IOException) {
                                }
                            }
                            ok(leaseInfoLocked(JSONObject()))
                        }
                    }
                }
            }
        }
        "control_end" -> {
            val reqToken = req.optString("lease_token", "").trim()
            val reqEpoch = req.optLong("lease_epoch", 0L)
            synchronized(leaseLock) {
                if (
                    pcOwner == Thread.currentThread().id
                    && (
                        reqToken.isEmpty()
                        || (reqToken == pcOwnerToken && (reqEpoch <= 0L || reqEpoch == pcOwnerEpoch))
                    )
                ) {
                    clearLeaseLocked(closeSocket = false)
                }
            }
            ok()
        }
        "offline_status" -> {
            val result = PyBridge.status(requireNotNull(appContext))
            if (!result.has("ok")) result.put("ok", true)
            Pair(result, null)
        }
        "offline_batch_view" -> Pair(PyBridge.batchView(requireNotNull(appContext), req.optString("group_id")), null)
        "offline_batch_history" -> Pair(PyBridge.batchHistory(requireNotNull(appContext), req.optString("run_id")), null)
        "offline_batch_prepare" -> Pair(FloatService.prepareBatch(requireNotNull(appContext), req.getString("group_id")), null)
        "offline_batch_start" -> Pair(PyBridge.startBatch(requireNotNull(appContext), req.getString("group_id"), req.getString("token")), null)
        "offline_queue_push" -> Pair(PyBridge.pushDeviceQueue(requireNotNull(appContext), req.getString("plan")), null)
        "offline_queue_start" -> Pair(PyBridge.startDeviceQueue(requireNotNull(appContext), req.optString("queue_id")), null)
        "offline_queue_status" -> Pair(PyBridge.deviceQueueStatus(requireNotNull(appContext), req.optString("queue_id"), req.optInt("since_seq", 0)), null)
        "offline_queue_skip" -> Pair(PyBridge.skipDeviceQueueTask(requireNotNull(appContext)), null)
        "offline_queue_stop" -> Pair(PyBridge.stopDeviceQueue(requireNotNull(appContext)), null)
        "offline_queue_cancel_all" -> Pair(PyBridge.cancelAllDeviceQueue(requireNotNull(appContext)), null)
        "offline_tasks" -> Pair(PyBridge.listTasks(requireNotNull(appContext)), null)
        "offline_users" -> Pair(PyBridge.listUsers(requireNotNull(appContext)), null)
        "offline_pause" -> Pair(PyBridge.pauseTask(requireNotNull(appContext)), null)
        "offline_resume" -> Pair(PyBridge.resumeTask(requireNotNull(appContext)), null)
        "offline_stop" -> Pair(PyBridge.stopTask(requireNotNull(appContext)), null)
        "offline_start" -> {
            val context = requireNotNull(appContext)
            if (pcControlsDevice()) fail("PC 正在控制设备，请先停止 PC 任务")
            else Pair(PyBridge.startTask(context, req.getString("task_id"), req.optString("username", "")), null)
        }
        "offline_diagnostics" -> ok(JSONObject().put("report", PyBridge.checkRuntime(
            requireNotNull(appContext), true, req.optInt("screen_repetitions", 0))))
        // 历史导出只读终态记录，任务运行中也可以回传；运行中的任务与未结束批次
        // 由导出查询自行跳过，结束后再回传即可补齐。
        "history_begin", "history_chunk", "history_end" -> {
            if (op == "history_begin" && pcControlsDevice()) fail("PC 正在控制设备，请先结束 PC 任务再回传历史")
            else Pair(PyBridge.historyTransfer(requireNotNull(appContext), op.removePrefix("history_"), req.toString()), null)
        }
        "offline_sync_begin" -> beginSync(req)
        "offline_sync_chunk" -> syncChunk(req)
        "offline_sync_commit" -> commitSync()
        // 会话库只读导出：PC 把 config/session 下的文件拉到本机临时目录做分析
        // （对照 / 备份），绝不回写手机。只读字节，不改手机上的任何数据。
        "session_list" -> sessionList()
        "session_file" -> sessionFile(req)
        else -> fail("未知 op: $op")
    }

    /** 列出 config/session 下的文件（名字 + 大小），供 PC 端发现要拉哪些。 */
    private fun sessionList(): Pair<JSONObject, ByteArray?> {
        val root = sessionRoot()
        val files = JSONArray()
        root?.listFiles()?.filter { it.isFile && it.name !in SESSION_EXPORT_DENY }
            ?.sortedBy { it.name }?.forEach {
                files.put(JSONObject().put("name", it.name).put("size", it.length()))
            }
        return ok(JSONObject().put("files", files))
    }

    /** 按字节回传 session 下的单个文件。只接受纯文件名（拒绝任何路径段）。 */
    private fun sessionFile(req: JSONObject): Pair<JSONObject, ByteArray?> {
        val name = req.optString("name")
        if (name.isEmpty() || name.contains('/') || name.contains('\\') || name.contains(".."))
            return fail("非法文件名")
        if (name in SESSION_EXPORT_DENY) return fail("该文件不允许导出: $name")
        val root = sessionRoot() ?: return fail("session 目录不存在")
        val target = File(root, name)
        if (!target.isFile) return fail("文件不存在: $name")
        if (target.canonicalFile.parentFile != root.canonicalFile) return fail("越界路径")
        return try {
            okBin(JSONObject().put("name", name).put("size", target.length()),
                target.readBytes())
        } catch (e: IOException) {
            fail("读取失败: ${e.message}")
        }
    }

    private fun sessionRoot(): File? {
        val root = File(requireNotNull(appContext).filesDir, "lvjiang/config/session")
        return if (root.isDirectory) root else null
    }

    private fun status(): JSONObject = JSONObject().apply {
        put("protocol", PROTOCOL_VERSION)
        put("offline_protocol", 4)
        put("history_protocol", 1)
        put("float_running", FloatService.isRunning)
        put("pc_controlling", pcControlsDevice())
        put("app", BuildConfig.VERSION_NAME)
        put("sdk", Build.VERSION.SDK_INT)
        put("a11y", A11yBridge.isReady())
        // 本机同时可注入的手势笔划上限：AOSP 为 10，厂商 ROM 可能不同。它直接
        // 决定一条输入时间线能写几路并发触点，所以报上去让 PC 侧能提前拦，而不是
        // 等用户跑到一半被 A11yService 拒绝。静态 API，不依赖无障碍是否开启。
        put("max_strokes", GestureDescription.getMaxStrokeCount())
        put("shizuku", ShellBridge.isShizukuAlive())
        put("shizuku_granted", ShellBridge.hasPermission())
        // 屏幕映射：非恒等时 PC 端在连接日志里提示一句，免得用户不知道点击坐标被改写过
        put("calib_identity", ScreenMap.current().isIdentity)
        put("screen", screenInfo())
        put("pc_connected", isPcConnected())
        put("pc_connections", activeConnectionCount())
        put("pc_connected_since_ms", connectedSinceMs)
        put("last_op", lastOp)
        put("last_op_ok", lastOpOk)
        put("last_op_at_ms", lastOpAtMs)
    }

    private fun beginSync(req: JSONObject): Pair<JSONObject, ByteArray?> {
        if (localTaskAlive() || pcControlsDevice()) return fail("请先结束设备上的任务再同步")
        if (req.opt("preserve_batch_config") !is Boolean) return fail("请更新 PC：同步必须明确选择是否保留手机批量配置")
        if (req.opt("preserve_task_params") !is Boolean) return fail("请更新 PC：同步必须明确选择是否保留手机任务参数")
        val size = req.getLong("size")
        if (size <= 0 || size > 256L * 1024 * 1024) return fail("同步包大小非法")
        uploadFile?.delete()
        uploadFile = File.createTempFile("offline-sync-", ".zip", requireNotNull(appContext).cacheDir)
        uploadSize = size
        uploadHash = req.getString("sha256")
        uploadPreserveTaskParams = req.getBoolean("preserve_task_params")
        uploadPreserveBatchConfig = req.getBoolean("preserve_batch_config")
        return ok()
    }

    private fun syncChunk(req: JSONObject): Pair<JSONObject, ByteArray?> {
        val file = uploadFile ?: return fail("请先开始同步")
        val offset = req.getLong("offset")
        val bytes = Base64.decode(req.getString("data"), Base64.DEFAULT)
        if (offset < 0 || bytes.size > 256 * 1024 || offset + bytes.size > uploadSize) return fail("同步分块大小非法")
        RandomAccessFile(file, "rw").use {
            if (offset < it.length()) {
                if (offset + bytes.size > it.length()) return fail("同步分块顺序不一致")
                it.seek(offset)
                val existing = ByteArray(bytes.size)
                it.readFully(existing)
                if (!existing.contentEquals(bytes)) return fail("重传分块内容不一致")
            } else {
                if (offset != it.length()) return fail("同步分块顺序不一致")
                it.seek(offset)
                it.write(bytes)
            }
        }
        return ok()
    }

    private fun commitSync(): Pair<JSONObject, ByteArray?> {
        val file = uploadFile ?: return fail("没有待应用的同步包")
        if (localTaskAlive() || pcControlsDevice()) return fail("请先结束任务再应用同步")
        try {
            if (file.length() != uploadSize) return fail("同步包未传输完整")
            val digest = MessageDigest.getInstance("SHA-256")
            file.inputStream().use { input ->
                val buffer = ByteArray(65536)
                while (true) {
                    val count = input.read(buffer)
                    if (count < 0) break
                    digest.update(buffer, 0, count)
                }
            }
            if (digest.digest().joinToString("") { "%02x".format(it) } != uploadHash) return fail("同步包校验失败")
            return Pair(PyBridge.applySync(requireNotNull(appContext), file.absolutePath, uploadPreserveTaskParams, uploadPreserveBatchConfig), null)
        } finally {
            file.delete()
            uploadFile = null
        }
    }

    // ─── 屏幕映射标定（截图坐标 → 输入坐标，见 ScreenMap / CalibOverlay）──────

    private fun screenInfo(): JSONObject {
        val (w, h) = ScreenMap.screenSize()
        return JSONObject().put("w", w).put("h", h).put("rotation", ScreenMap.rotation())
    }

    private fun calibInfo(): JSONObject {
        val (w, h) = ScreenMap.screenSize()
        val map = ScreenMap.current()
        return JSONObject()
            .put("key", ScreenMap.key(w, h))
            .put("screen", screenInfo())
            .put("calib", map.toJson())
            .put("identity", map.isIdentity)
            .put("stored", ScreenMap.file(w, h).exists())
            .put("overlay", CalibOverlay.size()?.let { JSONObject().put("w", it[0]).put("h", it[1]) } ?: JSONObject.NULL)
    }

    /** 保存当前朝向分辨率的仿射参数；缺省轴按恒等 */
    private fun calibSet(req: JSONObject): Pair<JSONObject, ByteArray?> {
        val map = ScreenMap(
            req.optDouble("sx", 1.0), req.optDouble("ox", 0.0),
            req.optDouble("sy", 1.0), req.optDouble("oy", 0.0),
        )
        if (listOf(map.sx, map.ox, map.sy, map.oy).any { it.isNaN() || it.isInfinite() }) {
            return fail("calib_set 参数必须是有限数")
        }
        if (map.sx <= 0 || map.sy <= 0) return fail("calib_set 缩放必须为正")
        val (w, h) = ScreenMap.screenSize()
        ScreenMap.save(w, h, map)
        return ok(calibInfo())
    }

    private fun calibClear(): Pair<JSONObject, ByteArray?> {
        val (w, h) = ScreenMap.screenSize()
        ScreenMap.save(w, h, ScreenMap())
        return ok(calibInfo())
    }

    /**
     * 在"(x, y) 经映射后将落到的像素"上画准星；`tap=true` 时再在同一位置点一下
     * （验证准星 == 手势落点）。需要悬浮窗权限，没授权时报错而不是静默。
     */
    private fun calibMark(req: JSONObject): Pair<JSONObject, ByteArray?> {
        val x = req.getInt("x")
        val y = req.getInt("y")
        val p = ScreenMap.mapPoint(x, y)
        val ctx = A11yService.instance?.applicationContext ?: appContext
            ?: return fail("拿不到 Context（进程未初始化）")
        try {
            CalibOverlay.mark(ctx, p[0], p[1], "$x,$y -> ${p[0]},${p[1]}")
        } catch (e: Throwable) {
            return fail("覆盖层显示失败（悬浮窗权限未授予？）: $e")
        }
        val header = calibInfo().put("px", JSONObject().put("x", p[0]).put("y", p[1]))
        if (!req.optBoolean("tap", false)) return ok(header)
        return withVia(req) { via ->
            // 走各桥接的 tap：它们内部会再做一次同样的映射，因此传原始 (x, y)
            val reason = if (via == "a11y") A11yBridge.tap(x, y, req.optLong("duration_ms", 50))
            else ShellBridge.tap(x, y).takeIf { it.isNotEmpty() }?.let { "shell 命令返回: $it" }
            if (reason == null) ok(header.put("via", via))
            else fail("标定点击未成功：$reason")
        }
    }

    private fun calibHide(): Pair<JSONObject, ByteArray?> {
        val ctx = A11yService.instance?.applicationContext ?: appContext
            ?: return fail("拿不到 Context（进程未初始化）")
        CalibOverlay.hide(ctx)
        return ok(JSONObject())
    }

    /**
     * 动态显隐悬浮球（截图 / 标定时把它藏掉，免得被截进画面）。
     * hidden 缺省 true；悬浮服务没在跑时 running=false，静默即可（本来就没图标）。
     */
    private fun floatIcon(req: JSONObject): Pair<JSONObject, ByteArray?> {
        val hidden = req.optBoolean("hidden", true)
        val running = FloatService.setIconHidden(hidden)
        return ok(JSONObject().put("running", running).put("hidden", hidden))
    }

    // ─── 通道选择 ───────────────────────────────────────────

    /**
     * 解析请求指定的通道：
     *   "a11y"  必须走无障碍；"shell" 必须走 Shizuku；
     *   "auto"（缺省）无障碍可用优先无障碍，否则 Shizuku，两者都没有报错。
     * 返回 null 表示不可用，错误文本已写进 err。
     */
    private fun resolveVia(req: JSONObject, err: StringBuilder): String? {
        val a11y = A11yBridge.isReady()
        val shell = ShellBridge.hasPermission()
        return when (val via = req.optString("via", "auto")) {
            "a11y" -> if (a11y) via else null.also { err.append("无障碍服务未连接") }
            "shell" -> if (shell) via else null.also { err.append("Shizuku 未激活或未授权") }
            else -> when {
                a11y -> "a11y"
                shell -> "shell"
                else -> null.also { err.append("无障碍服务未连接，且 Shizuku 未授权") }
            }
        }
    }

    private inline fun withVia(
        req: JSONObject,
        block: (via: String) -> Pair<JSONObject, ByteArray?>,
    ): Pair<JSONObject, ByteArray?> {
        val err = StringBuilder()
        val via = resolveVia(req, err) ?: return fail(err.toString())
        return block(via)
    }

    /** shell `input ...` 成功时无输出；非空一律当错误文本 */
    private fun shellResult(via: String, out: String): Pair<JSONObject, ByteArray?> =
        if (out.isEmpty()) ok(JSONObject().put("via", via))
        else fail("shell 命令返回: $out")

    /**
     * 手势结果：[reason] 为 null 表示成功，否则是设备端给出的具体原因。
     *
     * 不要把原因压回一句笼统的「被取消或超时」：PC 侧日志就是这条链的终点，
     * 服务未连接、dispatchGesture 被拒、被真实触摸打断和等回调超时要分别处理，
     * 看不到区别就只能去翻 logcat。
     *
     * 被系统取消时四路都带 error_code，方便对日志。retryable 只表示「这一下可以
     * 原样重发」：短点击才传 true。长按、滑动、推住可能已经把半截动作送进游戏。
     */
    private fun gestureResult(
        via: String,
        reason: String?,
        what: String,
        retryable: Boolean = false,
    ): Pair<JSONObject, ByteArray?> {
        if (reason == null) return ok(JSONObject().put("via", via))
        val cancelled = reason.contains(A11yBridge.GESTURE_CANCELLED)
        return if (cancelled) {
            fail(
                "$what 未成功：$reason",
                retryable = retryable,
                errorCode = "gesture_cancelled",
            )
        } else {
            fail("$what 未成功：$reason")
        }
    }

    // ─── 各 op ──────────────────────────────────────────────

    private fun screenshot(req: JSONObject): Pair<JSONObject, ByteArray?> = withVia(req) { via ->
        if (via == "a11y") {
            val timeout = req.optLong("timeout_ms", 5000)
            val got = A11yBridge.screenshotRgba(timeout)
                ?: return@withVia fail("takeScreenshot 失败（限流或服务异常）", retryable = true)
            val header = JSONObject()
                .put("via", via)
                .put("fmt", "rgba")
                .put("w", got[0] as Int)
                .put("h", got[1] as Int)
            okBin(header, got[2] as ByteArray)
        } else {
            val png = ShellBridge.screencapPng()
            if (png.size < PNG_MAGIC.size || !png.copyOf(PNG_MAGIC.size).contentEquals(PNG_MAGIC)) {
                return@withVia fail("screencap 返回的不是 PNG: ${String(png.copyOf(minOf(png.size, 80)))}")
            }
            okBin(JSONObject().put("via", via).put("fmt", "png"), png)
        }
    }

    private fun tap(req: JSONObject): Pair<JSONObject, ByteArray?> = withVia(req) { via ->
        val x = req.getInt("x")
        val y = req.getInt("y")
        if (via == "a11y") {
            gestureResult(
                via,
                A11yBridge.tap(x, y, req.optLong("duration_ms", 50)),
                "点击",
                retryable = true,
            )
        } else {
            shellResult(via, ShellBridge.tap(x, y))
        }
    }

    private fun longPress(req: JSONObject): Pair<JSONObject, ByteArray?> = withVia(req) { via ->
        val x = req.getInt("x")
        val y = req.getInt("y")
        val duration = req.optLong("duration_ms", 800)
        if (via == "a11y") {
            gestureResult(via, A11yBridge.longPress(x, y, duration), "长按")
        } else {
            shellResult(via, ShellBridge.swipe(x, y, x, y, duration.toInt()))
        }
    }

    private fun swipe(req: JSONObject): Pair<JSONObject, ByteArray?> = withVia(req) { via ->
        val x1 = req.getInt("x1")
        val y1 = req.getInt("y1")
        val x2 = req.getInt("x2")
        val y2 = req.getInt("y2")
        val duration = req.optLong("duration_ms", 300)
        if (via == "a11y") {
            gestureResult(via, A11yBridge.swipe(x1, y1, x2, y2, duration), "滑动")
        } else {
            shellResult(via, ShellBridge.swipe(x1, y1, x2, y2, duration.toInt()))
        }
    }

    /** 推到位后停住；shell 通道表达不了"停住"，只能把 hold 合并进 swipe 总时长 */
    private fun holdMove(req: JSONObject): Pair<JSONObject, ByteArray?> = withVia(req) { via ->
        val x1 = req.getInt("x1")
        val y1 = req.getInt("y1")
        val x2 = req.getInt("x2")
        val y2 = req.getInt("y2")
        val moveMs = req.optLong("move_ms", 300)
        val holdMs = req.optLong("hold_ms", 0)
        if (via == "a11y") {
            gestureResult(via, A11yBridge.holdMove(x1, y1, x2, y2, moveMs, holdMs), "推住")
        } else {
            shellResult(via, ShellBridge.swipe(x1, y1, x2, y2, (moveMs + holdMs).toInt()))
        }
    }

    /**
     * 输入时间线：多路触点一次并发下发，只有无障碍通道能做到。
     *
     * shell/ADB 走的是 `input`，单指且无法交错两个 pointer，所以这里直接报错
     * 而不是拆成多次顺序注入——顺序执行冒充并发，现象是"脚本点了没反应"，
     * 比明确失败难查得多。
     */
    private fun gesture(req: JSONObject): Pair<JSONObject, ByteArray?> = withVia(req) { via ->
        if (via != "a11y") {
            fail("输入时间线只能走无障碍通道，当前为 $via")
        } else {
            val arr = req.optJSONArray("strokes")
            if (arr == null || arr.length() == 0) {
                fail("strokes 为空")
            } else {
                val strokes = ArrayList<TimelineStroke>(arr.length())
                for (i in 0 until arr.length()) {
                    val o = arr.getJSONObject(i)
                    val pts = o.getJSONArray("points")
                    val a = pts.getJSONArray(0)
                    val b = if (pts.length() > 1) pts.getJSONArray(1) else a
                    strokes.add(
                        TimelineStroke(
                            startMs = o.optLong("start_ms", 0),
                            moveMs = o.optLong("move_ms", 0),
                            holdMs = o.optLong("hold_ms", 0),
                            x1 = a.getInt(0), y1 = a.getInt(1),
                            x2 = b.getInt(0), y2 = b.getInt(1),
                        ),
                    )
                }
                val error = A11yBridge.timeline(strokes)
                if (error == null) ok(JSONObject().put("via", via)) else fail(error)
            }
        }
    }

    /**
     * 按键：`name` 为 BACK/HOME 时无障碍能用 performGlobalAction；其它 keycode 只有
     * Shizuku 的 `input keyevent` 能发，无障碍通道下直接报错（不静默降级）。
     */
    private fun key(req: JSONObject): Pair<JSONObject, ByteArray?> {
        val name = req.optString("name", "").uppercase()
        val keycode = when {
            req.has("keycode") -> req.getInt("keycode")
            name == "BACK" -> 4
            name == "HOME" -> 3
            else -> return fail("key 需要 name=BACK/HOME 或 keycode")
        }
        val isGlobal = keycode == 4 || keycode == 3
        return withVia(req) { via ->
            when {
                via == "a11y" && isGlobal -> {
                    val done = if (keycode == 4) {
                        A11yBridge.globalBack()
                    } else {
                        A11yBridge.globalHome()
                    }
                    gestureResult(
                        via,
                        if (done) null else "performGlobalAction 返回 false",
                        "全局动作 $keycode",
                    )
                }
                via == "a11y" -> {
                    // 请求没强制通道、且 Shizuku 在，就转 shell 发 keyevent
                    if (req.optString("via", "auto") == "auto" && ShellBridge.hasPermission()) {
                        shellResult("shell", ShellBridge.execText("input", "keyevent", keycode.toString()))
                    } else {
                        fail("无障碍通道只支持 BACK/HOME，keycode=$keycode 需要 Shizuku")
                    }
                }
                else -> shellResult(via, ShellBridge.execText("input", "keyevent", keycode.toString()))
            }
        }
    }

    /** 任意 shell 命令（Shizuku），stdout 原样作二进制负载返回 */
    private fun shell(req: JSONObject): Pair<JSONObject, ByteArray?> {
        if (!ShellBridge.hasPermission()) return fail("Shizuku 未激活或未授权")
        val arr: JSONArray = req.optJSONArray("cmd") ?: return fail("shell 需要 cmd 数组")
        if (arr.length() == 0) return fail("shell cmd 为空")
        val cmd = Array(arr.length()) { arr.getString(it) }
        return okBin(JSONObject().put("via", "shell"), ShellBridge.exec(*cmd))
    }

    // ─── 响应构造 ───────────────────────────────────────────

    private fun ok(header: JSONObject = JSONObject()): Pair<JSONObject, ByteArray?> = header.put("ok", true) to null

    private fun okBin(header: JSONObject, payload: ByteArray): Pair<JSONObject, ByteArray?> =
        header.put("ok", true) to payload

    private fun fail(
        error: String,
        retryable: Boolean = false,
        errorCode: String? = null,
    ): Pair<JSONObject, ByteArray?> {
        Log.w(TAG, error)
        val header = JSONObject().put("ok", false).put("error", error)
        if (retryable) header.put("retryable", true)
        if (!errorCode.isNullOrEmpty()) header.put("error_code", errorCode)
        return header to null
    }
}
