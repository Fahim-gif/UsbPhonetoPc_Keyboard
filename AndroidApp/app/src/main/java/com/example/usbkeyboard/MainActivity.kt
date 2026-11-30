package com.example.usbkeyboard

import android.annotation.SuppressLint
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.ForegroundColorSpan
import android.text.style.RelativeSizeSpan
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.Button
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.BufferedWriter
import java.io.IOException
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.InetSocketAddress
import java.net.Socket

class MainActivity : AppCompatActivity() {

    // ------------------------------------------------------------ constants
    private companion object {
        const val HOST = "127.0.0.1"          // reaches the PC through `adb reverse`
        const val PORT = 5000
        const val CONNECT_TIMEOUT_MS = 3000
        const val RETRY_DELAY_MS = 2000L
        const val PING_INTERVAL_MS = 5000L
        const val REPEAT_INITIAL_DELAY_MS = 400L
        const val REPEAT_INTERVAL_MS = 55L
        const val LONG_PRESS_MS = 500L

        val SHIFTED = mapOf(
            '1' to '!', '2' to '@', '3' to '#', '4' to '$', '5' to '%',
            '6' to '^', '7' to '&', '8' to '*', '9' to '(', '0' to ')',
            '-' to '_', '=' to '+', '[' to '{', ']' to '}', ';' to ':',
            '\'' to '"', ',' to '<', '.' to '>', '/' to '?', '`' to '~',
            '\\' to '|'
        )
        val REPEATABLE = setOf("BACKSPACE", "LEFT", "RIGHT", "UP", "DOWN", "SPACE", "DEL", "PGUP", "PGDN")
        val MOD_ORDER = listOf("CTRL", "ALT", "WIN", "SHIFT")
    }

    private enum class ConnState(
        val statusRes: Int,
        val lockRes: Int,
        val dotColor: Int,
        val keyboardUnlocked: Boolean,
        val buttonIsDisconnect: Boolean
    ) {
        DISCONNECTED(R.string.state_disconnected, R.string.lock_disconnected, 0xFFE53935.toInt(), false, false),
        CONNECTING(R.string.state_connecting, R.string.lock_connecting, 0xFFFFB300.toInt(), false, true),
        WAITING_PERMISSION(R.string.state_waiting, R.string.lock_waiting, 0xFFFFB300.toInt(), false, true),
        CONNECTED(R.string.state_connected, R.string.lock_waiting, 0xFF43A047.toInt(), true, true),
        DENIED(R.string.state_denied, R.string.lock_denied, 0xFFE53935.toInt(), false, false)
    }

    private enum class SessionResult { LOST, STOP }

    /** OFF -> ONCE (next key only) -> LOCK (stays down) -> OFF */
    private enum class ModState { OFF, ONCE, LOCK }

    // ---------------------------------------------------------------- state
    private val uiScope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private val mainHandler = Handler(Looper.getMainLooper())

    private var connectionJob: Job? = null
    @Volatile private var generation = 0
    @Volatile private var wantConnection = false
    @Volatile private var activeSocket: Socket? = null
    @Volatile private var outChannel: Channel<String>? = null

    private var state = ConnState.DISCONNECTED

    private val modState = mutableMapOf(
        "CTRL" to ModState.OFF, "ALT" to ModState.OFF,
        "WIN" to ModState.OFF, "SHIFT" to ModState.OFF
    )
    private var capsOn = false

    private lateinit var statusDot: View
    private lateinit var statusText: TextView
    private lateinit var connectButton: Button
    private lateinit var lockOverlay: TextView

    /** char key view -> base (unshifted) character */
    private val charKeys = LinkedHashMap<TextView, Char>()
    /** modifier name -> every key view for it (left + right) */
    private val modKeys = HashMap<String, MutableList<TextView>>()
    private var capsKey: TextView? = null

    // ------------------------------------------------------------ lifecycle
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        statusDot = findViewById(R.id.statusDot)
        statusText = findViewById(R.id.statusText)
        connectButton = findViewById(R.id.connectButton)
        lockOverlay = findViewById(R.id.lockOverlay)

        setupKeys(findViewById(R.id.keyboardContainer))
        refreshKeyLabels()

        connectButton.setOnClickListener {
            if (state.buttonIsDisconnect) stopConnection() else startConnection()
        }

        applyState(ConnState.DISCONNECTED, null)
        startConnection() // auto-connect on launch; the button can retry / cancel
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) enterImmersiveMode()
    }

    override fun onDestroy() {
        super.onDestroy()
        wantConnection = false
        generation++
        connectionJob?.cancel()
        closeQuietly(activeSocket)
        mainHandler.removeCallbacksAndMessages(null)
        uiScope.cancel()
    }

    private fun enterImmersiveMode() {
        WindowCompat.setDecorFitsSystemWindows(window, true)
        WindowInsetsControllerCompat(window, window.decorView).apply {
            systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            hide(WindowInsetsCompat.Type.systemBars())
        }
    }

    // ------------------------------------------------------------ UI state
    private fun applyState(newState: ConnState, detail: String?) {
        state = newState

        val base = getString(newState.statusRes)
        statusText.text = if (detail.isNullOrEmpty()) base else "$base – $detail"

        (statusDot.background.mutate() as GradientDrawable).setColor(newState.dotColor)

        lockOverlay.setText(newState.lockRes)
        lockOverlay.visibility = if (newState.keyboardUnlocked) View.GONE else View.VISIBLE

        connectButton.setText(if (newState.buttonIsDisconnect) R.string.disconnect else R.string.connect_to_pc)

        if (!newState.keyboardUnlocked) {
            // Never leave a modifier latched while locked.
            var changed = capsOn
            capsOn = false
            for (k in modState.keys) {
                if (modState[k] != ModState.OFF) changed = true
                modState[k] = ModState.OFF
            }
            if (changed) refreshKeyLabels()
        }
    }

    /** Safe to call from any thread. Ignores callbacks from superseded sessions. */
    private fun postState(gen: Int, newState: ConnState, detail: String? = null) {
        if (gen != generation) return
        runOnUiThread {
            if (gen == generation && !isDestroyed) applyState(newState, detail)
        }
    }

    // ---------------------------------------------------------- key wiring
    private fun setupKeys(root: View) {
        if (root is ViewGroup) {
            for (i in 0 until root.childCount) setupKeys(root.getChildAt(i))
            return
        }
        val key = root as? TextView ?: return
        val tag = key.tag as? String ?: return
        when {
            tag == "c" -> {
                val base = key.text.toString().lowercase()[0]
                charKeys[key] = base
                if (!base.isLetter()) key.maxLines = 2
                bindKey(key, repeat = false) { typeChar(base) }
            }
            tag == "cbsl" -> {                       // backslash (set in code to avoid XML escaping)
                key.text = "\\"
                key.maxLines = 2
                charKeys[key] = '\\'
                bindKey(key, repeat = false) { typeChar('\\') }
            }
            tag == "caps" -> {
                capsKey = key
                bindKey(key, repeat = false) {
                    capsOn = !capsOn
                    refreshKeyLabels()
                }
            }
            tag.startsWith("mod:") -> {
                val name = tag.removePrefix("mod:")
                modKeys.getOrPut(name) { mutableListOf() }.add(key)
                bindModifier(key, name)
            }
            tag.startsWith("k:") -> {
                val name = tag.removePrefix("k:")
                bindKey(key, repeat = name in REPEATABLE) { sendPacket("key", name) }
            }
        }
    }

    @SuppressLint("ClickableViewAccessibility")
    private fun bindKey(view: TextView, repeat: Boolean, action: () -> Unit) {
        val repeater = object : Runnable {
            override fun run() {
                action()
                mainHandler.postDelayed(this, REPEAT_INTERVAL_MS)
            }
        }
        view.setOnTouchListener { v, ev ->
            when (ev.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    v.isPressed = true
                    v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
                    action()                       // fire on touch-down for minimum latency
                    if (repeat) mainHandler.postDelayed(repeater, REPEAT_INITIAL_DELAY_MS)
                }
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    v.isPressed = false
                    mainHandler.removeCallbacks(repeater)
                }
            }
            true
        }
    }

    /**
     * Ctrl / Alt / Win / Shift behave like sticky keys:
     *   tap  -> armed for the next key (blue), tap again -> locked (orange), again -> off.
     *   hold -> sends the bare key (e.g. holding Win opens the Start menu).
     */
    @SuppressLint("ClickableViewAccessibility")
    private fun bindModifier(view: TextView, name: String) {
        var longFired = false
        val longPress = Runnable {
            longFired = true
            view.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
            sendPacket("key", name, withMods = false)
        }
        view.setOnTouchListener { v, ev ->
            when (ev.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    longFired = false
                    v.isPressed = true
                    v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
                    mainHandler.postDelayed(longPress, LONG_PRESS_MS)
                }
                MotionEvent.ACTION_UP -> {
                    v.isPressed = false
                    mainHandler.removeCallbacks(longPress)
                    if (!longFired) {
                        modState[name] = when (modState[name]) {
                            ModState.OFF -> ModState.ONCE
                            ModState.ONCE -> ModState.LOCK
                            else -> ModState.OFF
                        }
                        refreshKeyLabels()
                    }
                }
                MotionEvent.ACTION_CANCEL -> {
                    v.isPressed = false
                    mainHandler.removeCallbacks(longPress)
                }
            }
            true
        }
    }

    private fun isOn(mod: String) = modState[mod] != ModState.OFF

    private fun activeMods(): List<String> = MOD_ORDER.filter { isOn(it) }

    /** After a real key is sent, one-shot modifiers are released; locked ones stay. */
    private fun releaseOneShotMods() {
        var changed = false
        for (k in modState.keys) {
            if (modState[k] == ModState.ONCE) {
                modState[k] = ModState.OFF
                changed = true
            }
        }
        if (changed) refreshKeyLabels()
    }

    private fun shifted(base: Char): Char =
        if (base.isLetter()) base.uppercaseChar() else SHIFTED[base] ?: base

    private fun typeChar(base: Char) {
        val nonShiftMod = isOn("CTRL") || isOn("ALT") || isOn("WIN")
        if (nonShiftMod) {
            // Shortcut style: send the plain key plus all modifiers (Ctrl+Shift+T, Alt+4...).
            sendPacket("char", base.toString())
        } else {
            val upper = if (base.isLetter()) (capsOn != isOn("SHIFT")) else isOn("SHIFT")
            val out = if (upper) shifted(base) else base
            sendPacket("char", out.toString(), withMods = false)
        }
        releaseOneShotMods()
    }

    /** Two-line key label; the symbol that will be typed is bright and large. */
    private fun dualLabel(top: Char, bottom: Char, shiftOn: Boolean): CharSequence {
        val dim = 0xFF8B93A7.toInt()
        val bright = 0xFFFFFFFF.toInt()
        val sb = SpannableStringBuilder("$top\n$bottom")
        sb.setSpan(RelativeSizeSpan(if (shiftOn) 1.0f else 0.75f), 0, 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        sb.setSpan(ForegroundColorSpan(if (shiftOn) bright else dim), 0, 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        sb.setSpan(RelativeSizeSpan(if (shiftOn) 0.75f else 1.0f), 2, 3, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        sb.setSpan(ForegroundColorSpan(if (shiftOn) dim else bright), 2, 3, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        return sb
    }

    private fun refreshKeyLabels() {
        val shift = isOn("SHIFT")
        for ((view, base) in charKeys) {
            if (base.isLetter()) {
                val up = capsOn != shift
                view.text = (if (up) shifted(base) else base).toString()
            } else {
                // Like a real PC keyboard: shifted symbol on top, normal one below.
                view.text = dualLabel(shifted(base), base, shift)
            }
        }
        for ((name, views) in modKeys) {
            val bg = when (modState[name]) {
                ModState.ONCE -> R.drawable.key_bg_active
                ModState.LOCK -> R.drawable.key_bg_lock
                else -> R.drawable.key_bg_mod
            }
            views.forEach { it.setBackgroundResource(bg) }
        }
        capsKey?.setBackgroundResource(if (capsOn) R.drawable.key_bg_lock else R.drawable.key_bg_mod)
    }

    // ------------------------------------------------------------- sending
    private fun sendPacket(type: String, value: String, withMods: Boolean = true) {
        if (state != ConnState.CONNECTED) return
        val obj = JSONObject().put("type", type).put("value", value)
        if (withMods) {
            val mods = activeMods()
            if (mods.isNotEmpty()) obj.put("mods", JSONArray(mods))
        }
        outChannel?.trySend(obj.toString())
        if (type == "key" && withMods) releaseOneShotMods()
    }

    // ---------------------------------------------------------- connection
    private fun startConnection() {
        // Supersede any existing session.
        connectionJob?.cancel()
        closeQuietly(activeSocket)

        wantConnection = true
        val gen = ++generation
        applyState(ConnState.CONNECTING, null)

        connectionJob = uiScope.launch(Dispatchers.IO) {
            while (isActive && wantConnection && gen == generation) {
                val result = runSession(gen)
                if (!isActive || !wantConnection || gen != generation) break
                if (result == SessionResult.STOP) break
                postState(gen, ConnState.DISCONNECTED, "retrying…")
                delay(RETRY_DELAY_MS)
            }
        }
    }

    private fun stopConnection() {
        wantConnection = false
        generation++                      // invalidates callbacks from the old session
        connectionJob?.cancel()
        closeQuietly(activeSocket)
        outChannel = null
        applyState(ConnState.DISCONNECTED, null)
    }

    /**
     * One full connection attempt: connect -> HELLO_KEYBOARD -> wait for permission
     * -> relay key packets until the link drops.
     */
    private suspend fun runSession(gen: Int): SessionResult = withContext(Dispatchers.IO) {
        val socket = Socket()
        val channel = Channel<String>(Channel.UNLIMITED)
        val helpers = mutableListOf<Job>()
        var result = SessionResult.LOST

        try {
            postState(gen, ConnState.CONNECTING)
            socket.tcpNoDelay = true          // zero typing latency
            socket.keepAlive = true
            socket.connect(InetSocketAddress(HOST, PORT), CONNECT_TIMEOUT_MS)
            if (gen != generation) return@withContext SessionResult.STOP
            activeSocket = socket

            val reader = BufferedReader(InputStreamReader(socket.getInputStream(), Charsets.UTF_8))
            val writer = BufferedWriter(OutputStreamWriter(socket.getOutputStream(), Charsets.UTF_8))

            // Writer coroutine: the only place that writes to the socket.
            helpers += launch {
                try {
                    for (line in channel) {
                        writer.write(line)
                        writer.write("\n")
                        writer.flush()
                    }
                } catch (e: IOException) {
                    closeQuietly(socket) // unblocks the reader -> triggers reconnect
                }
            }

            // Keep-alive so the PC can detect a dead link.
            helpers += launch {
                while (isActive) {
                    delay(PING_INTERVAL_MS)
                    channel.trySend("PING")
                }
            }

            outChannel = channel
            channel.trySend("HELLO_KEYBOARD")

            // Reader loop (blocking readLine; unblocked by closing the socket).
            while (true) {
                val line = reader.readLine() ?: break
                when (line.trim()) {
                    "PERMISSION_PENDING" -> postState(gen, ConnState.WAITING_PERMISSION)
                    "PERMISSION_GRANTED" -> postState(gen, ConnState.CONNECTED)
                    "PERMISSION_DENIED" -> {
                        wantConnection = false
                        postState(gen, ConnState.DENIED)
                        result = SessionResult.STOP
                        break
                    }
                    "DISCONNECT" -> {
                        wantConnection = false
                        postState(gen, ConnState.DISCONNECTED, "closed by PC")
                        result = SessionResult.STOP
                        break
                    }
                    else -> Unit // PONG, BUSY or unknown: ignore (BUSY ends in EOF -> retry)
                }
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            // connection refused / reset / unplugged -> fall through and retry
        } finally {
            if (gen == generation) outChannel = null
            if (activeSocket === socket) activeSocket = null
            channel.close()
            helpers.forEach { it.cancel() }
            closeQuietly(socket)
        }
        result
    }

    private fun closeQuietly(socket: Socket?) {
        try {
            socket?.close()
        } catch (_: IOException) {
        }
    }
}
