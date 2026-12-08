package com.lvjiang.app

import android.content.Context
import android.os.Handler
import android.os.Looper
import org.json.JSONObject
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 进程内统一运行状态轮询总线：多个 Activity 共用同一条 1s 轮询通道，
 * 避免每个编辑页独立启动 PyBridge.status 轮询线程造成重复跨语言调用。
 */
object RuntimeStatusBus {
    private const val POLL_INTERVAL_MS = 1000L
    private val main = Handler(Looper.getMainLooper())
    private val executor = Executors.newSingleThreadExecutor()
    private val listeners = CopyOnWriteArraySet<(JSONObject) -> Unit>()
    private val polling = AtomicBoolean(false)
    private val inFlight = AtomicBoolean(false)

    @Volatile
    private var appContext: Context? = null

    @Volatile
    var latest: JSONObject = JSONObject()
        private set

    private val tick = object : Runnable {
        override fun run() {
            if (listeners.isEmpty()) {
                polling.set(false)
                return
            }
            val ctx = appContext
            if (ctx != null && inFlight.compareAndSet(false, true)) {
                executor.execute {
                    val snapshot = runCatching { PyBridge.status(ctx) }.getOrNull()
                    inFlight.set(false)
                    if (snapshot != null) {
                        latest = snapshot
                        main.post { dispatch(snapshot) }
                    }
                }
            }
            main.postDelayed(this, POLL_INTERVAL_MS)
        }
    }

    private fun dispatch(snapshot: JSONObject) {
        for (listener in listeners) {
            runCatching { listener(snapshot) }
        }
    }

    fun subscribe(context: Context, listener: (JSONObject) -> Unit) {
        appContext = context.applicationContext
        listeners.add(listener)
        if (latest.length() > 0) {
            main.post { if (listener in listeners) listener(latest) }
        }
        if (polling.compareAndSet(false, true)) {
            main.post(tick)
        }
    }

    fun unsubscribe(listener: (JSONObject) -> Unit) {
        listeners.remove(listener)
        if (listeners.isEmpty()) {
            main.removeCallbacks(tick)
            polling.set(false)
        }
    }

    fun refreshNow(context: Context) {
        appContext = context.applicationContext
        if (listeners.isEmpty()) return
        main.removeCallbacks(tick)
        polling.set(true)
        main.post(tick)
    }
}
