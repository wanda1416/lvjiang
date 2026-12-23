package com.lvjiang.app

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.AccessibilityService.ScreenshotResult
import android.accessibilityservice.AccessibilityServiceInfo
import android.graphics.Bitmap
import android.graphics.Path
import android.graphics.RectF
import android.util.Log
import android.view.Display
import android.view.accessibility.AccessibilityEvent
import java.nio.ByteBuffer
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * A11yService — 截图与输入的主通道。
 *
 * 为什么不用 Shizuku 当主通道：Shizuku 的无 root 模式必须由 adb 引导启动
 * （它本质是个跑在 shell uid 的 app_process 进程），手机重启一次就失效，
 * 要用户重新进开发者选项配对无线调试。无障碍服务只需在设置里开一次开关，
 * 开关状态持久化在 secure settings 里，重启保留，且能用 adb 直接写入
 * （开发期可全自动开启，不依赖人工点击）。
 *
 * 本服务不监听任何界面事件，只把系统赋予无障碍服务的两项能力借出来：
 *   - takeScreenshot()  整屏截图（Android 11+）
 *   - dispatchGesture() 手势注入（点击/滑动/推住不放）
 *   - performGlobalAction() 系统 BACK/HOME
 * 因此 accessibilityEventTypes 配成 none，不产生任何事件回调开销。
 */
class A11yService : AccessibilityService() {

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
        Log.i(TAG, "无障碍服务已连接")
        // 幂等：App.onCreate 已启动过则直接返回；这里兜底进程由系统为绑定服务而拉起的情况
        AgentServer.start()
    }

    override fun onUnbind(intent: android.content.Intent?): Boolean {
        instance = null
        Log.i(TAG, "无障碍服务已断开")
        return super.onUnbind(intent)
    }

    override fun onDestroy() {
        instance = null
        super.onDestroy()
    }

    /** 不监听事件：本服务只借用截图与手势能力 */
    override fun onAccessibilityEvent(event: AccessibilityEvent?) = Unit

    override fun onInterrupt() = Unit

    companion object {
        private const val TAG = "A11yService"

        /**
         * 服务实例由系统创建，无法自己 new，只能在 onServiceConnected 里登记。
         * 拿不到就说明无障碍开关没开（或被系统关掉了）。
         */
        @Volatile
        @JvmStatic
        var instance: A11yService? = null
            private set
    }
}

/**
 * A11yBridge — 无障碍能力的同步门面，供 Python 侧调用。
 *
 * 系统给的截图与手势 API 都是异步回调式，而工作流引擎是同步的顺序脚本，
 * 所以这里统一用 CountDownLatch 折叠成阻塞调用。所有方法都不抛异常。
 *
 * 手势方法一律「成功返回 null，失败返回具体原因」：失败有四种互不相干的来源
 * （服务未连接 / dispatchGesture 拒绝 / 被取消 / 等回调超时），压成一个 Boolean
 * 之后调用方只能猜，而这条链最终是要显示给用户看的。截图仍返回 null 表示失败，
 * 全局动作沿用系统 performGlobalAction 的 Boolean。
 *
 * 注意 Kotlin object 在 Chaquopy 里要走 A11yBridge.INSTANCE：编译后那些方法
 * 仍是实例方法，挂在编译器生成的 INSTANCE 静态字段上。
 */
/**
 * 时间线上的一路触点。字段与 PC 协议的 `gesture.strokes[]` 一一对应，
 * 不在两端各起一套名字。
 */
data class TimelineStroke(
    val startMs: Long,
    val moveMs: Long,
    val holdMs: Long,
    val x1: Int,
    val y1: Int,
    val x2: Int,
    val y2: Int,
)

object A11yBridge {
    /**
     * onCancelled 的原因文案。设备端 Python A11yInput 与 AgentServer 据此识别打断。
     * 改字必须同时改 Python 的 GESTURE_CANCELLED_MARK。
     */
    const val GESTURE_CANCELLED =
        "手势被系统取消（真实触摸、系统弹窗或其他无障碍服务打断）"

    /** 保持段微动的最小振幅（像素）：再小就会被触摸去抖滤掉 */
    private const val MIN_WIGGLE_PX = 2f

    /** 微动段数上限：路程换时间，但别让 PathMeasure 背上几千段 */
    private const val MAX_WIGGLE_SEGMENTS = 800f


    private const val TAG = "A11yBridge"

    /** 截图回调线程池：单线程够用，截图本身是串行的 */
    private val executor = Executors.newSingleThreadExecutor()

    @Volatile
    private var lastScreenshotError: String? = null

    fun getLastScreenshotError(): String? = lastScreenshotError

    private fun screenshotFailed(reason: String) {
        lastScreenshotError = reason
        Log.w(TAG, reason)
        RuntimeDiagnostics.recordMessage("capture_failed", reason)
    }

    /** 无障碍服务是否已连接（唯一的「通道可用」判据） */
    fun isReady(): Boolean = A11yService.instance != null

    /**
     * 整屏截图，返回 [宽, 高, RGBA 字节] 三元组；失败返回 null。
     *
     * 刻意不编码成 PNG：Python 侧拿 RGBA 裸字节可以直接 numpy.frombuffer + reshape，
     * 省掉「PNG 压缩 → imdecode 解压」这一对纯浪费的往返。
     *
     * takeScreenshot 由框架限流：距上一次请求 <=333ms 即返回
     * ERROR_TAKE_SCREENSHOT_INTERVAL_TIME_SHORT（时间戳按服务连接记录，被限流的
     * 请求不更新它）。节拍由调用方补齐，Python 侧统一在截图后端里做。
     */
    fun displayGeometry(): IntArray {
        val (w, h) = ScreenMap.screenSize()
        return intArrayOf(ScreenMap.rotation(), w, h)
    }

    fun screenshotRgba(timeoutMs: Long = 5000): Array<Any>? {
        lastScreenshotError = null
        val service = A11yService.instance ?: run {
            screenshotFailed("无障碍服务未连接")
            return null
        }

        val latch = CountDownLatch(1)
        val result = AtomicReference<Array<Any>?>(null)
        var accepting = true // 由 result 的 monitor 保护，超时后的回调只释放资源。
        var outOfMemory: OutOfMemoryError? = null

        service.takeScreenshot(
            Display.DEFAULT_DISPLAY,
            executor,
            object : AccessibilityService.TakeScreenshotCallback {
                override fun onSuccess(screenshot: ScreenshotResult) {
                    try {
                        synchronized(result) {
                            if (accepting) result.set(toRgba(screenshot))
                        }
                    } catch (e: Throwable) {
                        if (e is OutOfMemoryError) outOfMemory = e
                        screenshotFailed("截图转换失败：${e.javaClass.simpleName}: ${e.message}")
                        Log.e(TAG, "截图转换失败", e)
                    } finally {
                        // HardwareBuffer 不释放会很快耗尽缓冲区，后续截图全部失败
                        screenshot.hardwareBuffer.close()
                        latch.countDown()
                    }
                }

                override fun onFailure(errorCode: Int) {
                    val reason = when (errorCode) {
                        AccessibilityService.ERROR_TAKE_SCREENSHOT_INTERVAL_TIME_SHORT -> "截图请求间隔过短"
                        AccessibilityService.ERROR_TAKE_SCREENSHOT_NO_ACCESSIBILITY_ACCESS -> "无障碍截图权限不可用"
                        AccessibilityService.ERROR_TAKE_SCREENSHOT_INVALID_DISPLAY -> "截图显示器无效"
                        else -> "系统截图失败"
                    }
                    screenshotFailed("$reason（errorCode=$errorCode）")
                    latch.countDown()
                }
            },
        )

        if (!latch.await(timeoutMs, TimeUnit.MILLISECONDS)) {
            synchronized(result) {
                accepting = false
                result.set(null)
            }
            screenshotFailed("截图回调超时 ${timeoutMs}ms")
            return null
        }
        outOfMemory?.let { throw it }
        return synchronized(result) {
            accepting = false
            result.getAndSet(null) // 转移所有权，系统保留回调时也不再保留整屏像素。
        }
    }

    /**
     * HardwareBuffer 包成的 Bitmap 是 HARDWARE config，不能直接读像素，
     * 必须先 copy 成 ARGB_8888 才能拷进 ByteBuffer。
     */
    private fun toRgba(screenshot: ScreenshotResult): Array<Any> {
        val hardware = Bitmap.wrapHardwareBuffer(screenshot.hardwareBuffer, screenshot.colorSpace)
            ?: throw IllegalStateException("wrapHardwareBuffer 返回 null")
        try {
            val bitmap = hardware.copy(Bitmap.Config.ARGB_8888, false)
                ?: throw IllegalStateException("copy 到 ARGB_8888 失败")
            try {
                val buffer = ByteBuffer.allocate(bitmap.byteCount)
                bitmap.copyPixelsToBuffer(buffer)
                return arrayOf(bitmap.width, bitmap.height, buffer.array())
            } finally {
                bitmap.recycle()
            }
        } finally {
            hardware.recycle()
        }
    }

    // 所有手势的坐标都是调用方在截图上量出来的，进来先过一遍 ScreenMap（截图空间 → 输入空间，
    // 绝大多数设备是恒等）。映射放在这个注入口而不是各调用方：PC 代理通道与设备端 Python
    // 通道都经过这里，标定一次两边同时生效。

    private fun pointsBounds(x1: Int, y1: Int, x2: Int = x1, y2: Int = y1): RectF =
        RectF(
            minOf(x1, x2).toFloat(),
            minOf(y1, y2).toFloat(),
            maxOf(x1, x2).toFloat(),
            maxOf(y1, y2).toFloat(),
        )

    /** 单点点击；durationMs 是按住时长。成功返回 null，失败返回原因 */
    fun tap(x: Int, y: Int, durationMs: Long = 50): String? {
        val p = ScreenMap.mapPoint(x, y)
        val path = Path().apply { moveTo(p[0].toFloat(), p[1].toFloat()) }
        return dispatch(path, 0, durationMs, pointsBounds(p[0], p[1]))
    }

    /** 直线滑动。成功返回 null，失败返回原因 */
    fun swipe(x1: Int, y1: Int, x2: Int, y2: Int, durationMs: Long): String? {
        val a = ScreenMap.mapPoint(x1, y1)
        val b = ScreenMap.mapPoint(x2, y2)
        val path = Path().apply {
            moveTo(a[0].toFloat(), a[1].toFloat())
            lineTo(b[0].toFloat(), b[1].toFloat())
        }
        return dispatch(path, 0, durationMs, pointsBounds(a[0], a[1], b[0], b[1]))
    }

    /**
     * 长按：dispatchGesture 单个 stroke 的时长上限约 1 分钟，实际业务里
     * 长按都是几百毫秒到几秒，直接用 stroke 时长表达即可。
     */
    fun longPress(x: Int, y: Int, durationMs: Long): String? {
        val p = ScreenMap.mapPoint(x, y)
        val path = Path().apply { moveTo(p[0].toFloat(), p[1].toFloat()) }
        return dispatch(path, 0, durationMs, pointsBounds(p[0], p[1]))
    }

    private fun dispatch(path: Path, startTime: Long, durationMs: Long, bounds: RectF): String? {
        val service = A11yService.instance ?: run {
            Log.w(TAG, "手势失败：无障碍服务未连接")
            return "无障碍服务未连接（辅助开关被系统或省电策略关掉？）"
        }

        val stroke = android.accessibilityservice.GestureDescription.StrokeDescription(
            path, startTime, durationMs.coerceAtLeast(1),
        )
        val gesture = android.accessibilityservice.GestureDescription.Builder()
            .addStroke(stroke)
            .build()

        return FloatService.withOverlayTouchThrough(bounds) {
            val latch = CountDownLatch(1)
            var completed = false

            val ok = service.dispatchGesture(
                gesture,
                object : AccessibilityService.GestureResultCallback() {
                    override fun onCompleted(description: android.accessibilityservice.GestureDescription?) {
                        completed = true
                        latch.countDown()
                    }

                    override fun onCancelled(description: android.accessibilityservice.GestureDescription?) {
                        Log.w(TAG, "手势被取消")
                        latch.countDown()
                    }
                },
                null,
            )
            if (!ok) {
                Log.w(TAG, "dispatchGesture 返回 false（服务未就绪或手势非法）")
                return@withOverlayTouchThrough "dispatchGesture 返回 false（服务未就绪或手势非法）"
            }

            // 等回调而不是立即返回：上层脚本紧接着就要截图看结果，手势没落地就截等于白截。
            // 超时给足 stroke 时长 + 3s 余量。
            if (!latch.await(durationMs + 3000, TimeUnit.MILLISECONDS)) {
                Log.w(TAG, "等待手势回调超时")
                return@withOverlayTouchThrough "等待手势回调超时（${durationMs + 3000}ms 内系统没有回调）"
            }
            // 回调来了但不是 onCompleted，只剩 onCancelled 这一种可能
            if (completed) null
            else GESTURE_CANCELLED
        }
    }

    /**
     * 推到位后按住：移动 stroke（willContinue）+ 同一指针的 dwell stroke（continueStroke）。
     *
     * 为什么不是一条长 stroke：单 stroke 的 duration 是沿整条 path 的总时长，手指会在
     * durationMs 内**匀速滑完全程**，推摇杆时就成了"慢慢推"而不是"推到位停住"；
     * continueStroke 的 dwell 段 path 只有 1px，时长却是 holdMs，这才是按住不动。
     * 两段各等回调，总耗时 ≈ moveMs + holdMs。
     */
    fun holdMove(
        x1: Int, y1: Int, x2: Int, y2: Int, moveMs: Long, holdMs: Long,
    ): String? {
        val service = A11yService.instance ?: run {
            Log.w(TAG, "手势失败：无障碍服务未连接")
            return "无障碍服务未连接（辅助开关被系统或省电策略关掉？）"
        }
        val a = ScreenMap.mapPoint(x1, y1)
        val b = ScreenMap.mapPoint(x2, y2)
        val movePath = Path().apply {
            moveTo(a[0].toFloat(), a[1].toFloat())
            lineTo(b[0].toFloat(), b[1].toFloat())
        }
        val bounds = pointsBounds(a[0], a[1], b[0], b[1])
        return FloatService.withOverlayTouchThrough(bounds) {
            val moveStroke = android.accessibilityservice.GestureDescription.StrokeDescription(
                movePath, 0, moveMs.coerceAtLeast(1), holdMs > 0,
            )
            dispatchAndWait(service, moveStroke, moveMs)?.let {
                return@withOverlayTouchThrough "推到位阶段：$it"
            }
            if (holdMs <= 0) return@withOverlayTouchThrough null
            val dwellPath = Path().apply {
                moveTo(b[0].toFloat(), b[1].toFloat())
                lineTo(b[0] + 1f, b[1].toFloat())
            }
            val dwellStroke = moveStroke.continueStroke(dwellPath, 0, holdMs, false)
            dispatchAndWait(service, dwellStroke, holdMs)?.let { "按住阶段：$it" }
        }
    }

    /**
     * [timeline] 的 Chaquopy 入口：设备端 Python 用七个并行数组传各路触点，
     * 第 i 个元素合起来是一路。Chaquopy 把 Python 序列直接转成 Java 数组，
     * 省得在 Python 侧构造 TimelineStroke 与 List。
     */
    fun timelineArrays(
        startMs: LongArray, moveMs: LongArray, holdMs: LongArray,
        x1: IntArray, y1: IntArray, x2: IntArray, y2: IntArray,
    ): String? = timeline(
        startMs.indices.map { i ->
            TimelineStroke(
                startMs = startMs[i], moveMs = moveMs[i], holdMs = holdMs[i],
                x1 = x1[i], y1 = y1[i], x2 = x2[i], y2 = y2[i],
            )
        },
    )

    /**
     * 输入时间线：若干路触点各自在时间线上的起点，一次性并发下发。
     *
     * 关键是**一个** GestureDescription 装多条 stroke——同属一个手势才是真并发，
     * 拆成多次 dispatch 就退化成顺序执行，而 PC 侧看到的仍是"并发已生效"。
     * 每条 stroke 的 startTime 相对手势起点，系统按帧调度。
     *
     * 整组原子：任一路非法或被真实触摸打断，回调都是整组 onCancelled，不会留下
     * "一根手指还按着"的半截状态。所以这里也不做部分成功的返回。
     *
     * strokes 每项：startMs / moveMs / holdMs / (x1,y1) / (x2,y2)。落地方式见下面
     * 循环里的注释——时间线里的推杆是"直接按在目标点上保持"，没有滑动过程。
     * 未在真机验证：多路并发能否被游戏接受、本机 getMaxStrokeCount 的实际值，
     * 用 `python -m lvjiang.core.android.gesture_probe` 单独测。
     */
    fun timeline(strokes: List<TimelineStroke>): String? {
        val service = A11yService.instance ?: return "无障碍服务未连接"
        if (strokes.isEmpty()) return "时间线没有任何步骤"
        val maxStrokes = android.accessibilityservice.GestureDescription.getMaxStrokeCount()
        if (strokes.size > maxStrokes) {
            return "时间线有 ${strokes.size} 路触点，本机同时可注入上限为 $maxStrokes"
        }
        val maxDuration =
            android.accessibilityservice.GestureDescription.getMaxGestureDuration()
        val span = strokes.maxOf { it.startMs + it.moveMs + it.holdMs }
        if (span > maxDuration) {
            return "时间线总长 ${span}ms 超过本机单次手势上限 ${maxDuration}ms"
        }

        val builder = android.accessibilityservice.GestureDescription.Builder()
        val bounds = RectF()
        for ((index, s) in strokes.withIndex()) {
            val a = ScreenMap.mapPoint(s.x1, s.y1)
            val b = ScreenMap.mapPoint(s.x2, s.y2)
            val duration = (s.moveMs + s.holdMs).coerceAtLeast(1)
            val p = strokePath(a, b, s)
            val strokeBounds = pointsBounds(a[0], a[1], b[0], b[1])
            if (index == 0) bounds.set(strokeBounds) else bounds.union(strokeBounds)
            builder.addStroke(
                android.accessibilityservice.GestureDescription
                    .StrokeDescription(p, s.startMs, duration),
            )
        }

        val gesture = try {
            builder.build()
        } catch (e: IllegalStateException) {
            return "时间线手势非法: ${e.message}"
        }
        return FloatService.withOverlayTouchThrough(bounds) {
            val latch = CountDownLatch(1)
            var completed = false
            val ok = service.dispatchGesture(
                gesture,
                object : AccessibilityService.GestureResultCallback() {
                    override fun onCompleted(description: android.accessibilityservice.GestureDescription?) {
                        completed = true
                        latch.countDown()
                    }

                    override fun onCancelled(description: android.accessibilityservice.GestureDescription?) {
                        Log.w(TAG, "时间线手势被取消")
                        latch.countDown()
                    }
                },
                null,
            )
            if (!ok) return@withOverlayTouchThrough "dispatchGesture 返回 false（服务未就绪或手势非法）"
            latch.await(span + 2000, TimeUnit.MILLISECONDS)
            if (completed) null else "时间线手势未完成（可能被真实触摸取消）"
        }
    }

    /**
     * 时间线单路触点的路径：起终点相同是按住不动，否则"快速推到位 + 保持"。
     *
     * 为什么不能只按在终点上：游戏的摇杆**没有固定区域**，第一个触点就是中心，
     * 方向看之后手势往哪动。零位移的触点等于只给了个中心、没给方向，游戏会拿下
     * 一个触点（比如跳跃键）去猜方向——实测表现成"往前跳"，而脚本要的是后退。
     *
     * 为什么不能靠 continueStroke：续接段必须另起一次 dispatchGesture
     * （holdMove 就是那么做的），放进同一个 GestureDescription 就不是并发了。
     *
     * 所以保持段用**贴着终点沿同一轴的往复微动**把时间填满。一条 stroke 按弧长
     * 匀速插值，时间正比于路程：把微动路程设成推进路程的 hold/move 倍，推进段就
     * 正好占 moveMs、其余时间都在终点附近。振幅只有几像素，方向不变、幅度几乎
     * 不变，等效于推住。
     */
    private fun strokePath(a: IntArray, b: IntArray, s: TimelineStroke): Path {
        val path = Path()
        path.moveTo(a[0].toFloat(), a[1].toFloat())
        val dx = (b[0] - a[0]).toFloat()
        val dy = (b[1] - a[1]).toFloat()
        val dist = Math.hypot(dx.toDouble(), dy.toDouble()).toFloat()
        if (dist < 1f) {
            // 起终点重合：按住不动，单点 path 的时长就是按住时长
            return path
        }
        path.lineTo(b[0].toFloat(), b[1].toFloat())
        if (s.holdMs <= 0) return path

        val moveMs = s.moveMs.coerceAtLeast(1)
        val wiggleLen = dist * s.holdMs.toFloat() / moveMs.toFloat()
        // 段数设上限：路程换时间需要很多小段，但 PathMeasure 不该背上几千段
        val amplitude = Math.max(
            MIN_WIGGLE_PX, Math.ceil((wiggleLen / MAX_WIGGLE_SEGMENTS).toDouble()).toFloat(),
        )
        val segments = Math.ceil((wiggleLen / amplitude).toDouble()).toInt()
        val ux = dx / dist
        val uy = dy / dist
        val farX = b[0] + ux * amplitude
        val farY = b[1] + uy * amplitude
        for (i in 0 until segments) {
            if (i % 2 == 0) path.lineTo(farX, farY) else path.lineTo(b[0].toFloat(), b[1].toFloat())
        }
        return path
    }

    /** 系统全局动作：BACK / HOME（对应 Python 侧 press "ESC" / press "HOME"） */
    fun globalBack(): Boolean = globalAction(AccessibilityService.GLOBAL_ACTION_BACK)

    fun globalHome(): Boolean = globalAction(AccessibilityService.GLOBAL_ACTION_HOME)

    private fun globalAction(action: Int): Boolean {
        val service = A11yService.instance ?: run {
            Log.w(TAG, "全局动作失败：无障碍服务未连接")
            return false
        }
        return service.performGlobalAction(action)
    }

    private fun dispatchAndWait(
        service: AccessibilityService,
        stroke: android.accessibilityservice.GestureDescription.StrokeDescription,
        durationMs: Long,
    ): String? {
        val gesture = android.accessibilityservice.GestureDescription.Builder()
            .addStroke(stroke)
            .build()
        val latch = CountDownLatch(1)
        var completed = false
        val ok = service.dispatchGesture(
            gesture,
            object : AccessibilityService.GestureResultCallback() {
                override fun onCompleted(description: android.accessibilityservice.GestureDescription?) {
                    completed = true
                    latch.countDown()
                }

                override fun onCancelled(description: android.accessibilityservice.GestureDescription?) {
                    Log.w(TAG, "手势被取消")
                    latch.countDown()
                }
            },
            null,
        )
        if (!ok) {
            Log.w(TAG, "dispatchGesture 返回 false（服务未就绪或手势非法）")
            return "dispatchGesture 返回 false（服务未就绪或手势非法）"
        }
        if (!latch.await(durationMs + 3000, TimeUnit.MILLISECONDS)) {
            Log.w(TAG, "等待手势回调超时")
            return "等待手势回调超时（${durationMs + 3000}ms 内系统没有回调）"
        }
        return if (completed) null
        else GESTURE_CANCELLED
    }

    /** 服务能力自检信息，出问题时用来确认配置 xml 里的 flag 真的生效了 */
    fun capabilities(): String {
        val service = A11yService.instance ?: return "服务未连接"
        val info: AccessibilityServiceInfo = service.serviceInfo ?: return "serviceInfo 为 null"
        return "flags=0x${Integer.toHexString(info.flags)} capabilities=0x${
            Integer.toHexString(info.capabilities)
        }"
    }
}
