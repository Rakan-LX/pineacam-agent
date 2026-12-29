package cn.yingmen.companion

import android.os.SystemClock
import java.io.IOException
import java.net.Proxy
import java.time.LocalDate
import java.time.format.DateTimeParseException
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.channels.awaitClose
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.buffer
import kotlinx.coroutines.flow.callbackFlow
import kotlinx.coroutines.flow.flow
import okhttp3.Call
import okhttp3.Credentials
import okhttp3.Callback
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import org.json.JSONException
import org.json.JSONObject

// Only the fixed visual vocabulary of ui/board_state.py is accepted from the LAN.
internal enum class Phase(val wire: String, val title: String, val detail: String = "") {
    Standby("standby", "您好，欢迎来访", "麦克风亮起后，请直接说话"),
    Connecting("connecting", "正在连接", "请稍候"),
    Listening("listening", "我在听，请讲"),
    Thinking("thinking", "请稍候", "正在确认"),
    Speaking("speaking", "请听我说"),
    Done("done", "已确认，谢谢", "本次接待已结束"),
}

internal data class Eyes(
    val left: Float = .72f,
    val right: Float = .72f,
    val width: Float = 1f,
    val height: Float = 1f,
    val x: Float = 0f,
    val y: Float = 0f,
    val smile: Float = .15f,
    val arc: Float = 0f,
    val glow: Float = .4f,
)

internal data class Frame(
    val phase: Phase,
    val eyes: Eyes,
    val wave: List<Float>,
    val time: String,
    val date: LocalDate,
    val serviceOnline: Boolean,
    val cue: String,
    val network: String,
    val sound: String,
    val controls: Boolean,
) {
    val title get() = when (cue) {
        "stopping" -> "正在结束接待"
        "unavailable" -> "接待暂不可用"
        else -> phase.title
    }
    val detail get() = when (cue) {
        "stopping" -> "谢谢来访"
        "unavailable" -> "正在尝试重新连接"
        else -> phase.detail
    }
}

private val timePattern = Regex("([01][0-9]|2[0-3]):[0-5][0-9]")
private fun JSONObject.number(key: String, low: Float = 0f, high: Float = 1f): Float {
    val n = getDouble(key).toFloat()
    require(n.isFinite())
    return n.coerceIn(low, high)
}

private fun decodeFrame(text: String): Frame? {
    val root = JSONObject(text)
    require(root.getInt("schema") == 1)
    // A just-started server publishes a minimal standby snapshot before the first draw.
    if (!root.has("eyes") && root.optString("phase") == "standby") return null
    val phase = Phase.entries.find { it.wire == root.getString("phase") }
        ?: throw JSONException("phase")
    val eye = root.getJSONObject("eyes")
    val bars = root.getJSONArray("wave")
    require(bars.length() == 17)
    val time = root.getString("clock_hm")
    require(timePattern.matches(time))
    val panel = root.optJSONObject("panel") ?: return null
    return Frame(
        phase,
        with(eye) {
            Eyes(
                number("open_l", high = 1.2f), number("open_r", high = 1.2f),
                number("width_scale", .4f, 1.6f), number("height_scale", .4f, 1.6f),
                number("look_x", -1f), number("look_y", -1f),
                number("smile"), number("happy_arc"), number("glow"),
            )
        },
        List(17) { bars.getDouble(it).toFloat().also { n -> require(n.isFinite()) }.coerceIn(0f, 1f) },
        time,
        LocalDate.parse(root.getString("date")),
        root.getBoolean("connected"),
        panel.getString("cue"),
        panel.getString("link").also { require(it in setOf("wifi", "offline", "unknown")) },
        panel.getString("sound").also { require(it in setOf("mic", "muted", "speaker")) },
        panel.getBoolean("controls"),
    )
}

private val http by lazy {
    OkHttpClient.Builder()
        .proxy(Proxy.NO_PROXY)
        .followRedirects(false)
        .followSslRedirects(false)
        .retryOnConnectionFailure(false)
        .connectTimeout(3, TimeUnit.SECONDS)
        .readTimeout(2500, TimeUnit.MILLISECONDS)
        .build()
}

private fun connection(access: BoardAccess): Flow<Frame?> = callbackFlow {
    val host = access.host
    require(isBoardAddress(host))
    val request = Request.Builder()
        .url("http://$host:18766/ui/tablet")
        .header("Authorization", Credentials.basic("yingmen", access.code))
        .header("Accept", "text/event-stream")
        .header("Accept-Encoding", "identity")
        .build()
    val call = http.newCall(request)
    fun finish() {
        trySend(null)
        close()
    }
    call.enqueue(object : Callback {
        override fun onFailure(call: Call, e: IOException) = finish()

        override fun onResponse(call: Call, response: Response) {
            response.use {
                if (it.code != 200 || it.header("Content-Type")?.substringBefore(';') != "text/event-stream") {
                    return finish()
                }
                val source = it.body?.source() ?: return finish()
                var last = SystemClock.elapsedRealtime()
                try {
                    while (!call.isCanceled()) {
                        // The board sends one compact JSON line per event. Heartbeats do not
                        // extend the lifetime of a previously displayed listening/speaking cue.
                        val line = source.readUtf8LineStrict(8192)
                        if (line.startsWith("data:")) {
                            val frame = decodeFrame(line.substring(5))
                            if (frame != null) {
                                last = SystemClock.elapsedRealtime()
                                if (trySend(frame).isClosed) return
                            }
                        }
                        if (SystemClock.elapsedRealtime() - last > 2000) return finish()
                    }
                } catch (_: IOException) {
                    finish()
                } catch (_: JSONException) {
                    finish()
                } catch (_: IllegalArgumentException) {
                    finish()
                } catch (_: DateTimeParseException) {
                    finish()
                }
            }
        }
    })
    awaitClose { call.cancel() }
}.buffer(Channel.CONFLATED)

internal fun boardFeed(access: BoardAccess): Flow<Frame?> = flow {
    var backoff = 1000L
    while (true) {
        connection(access).collect {
            if (it != null) backoff = 1000L
            emit(it)
        }
        delay(backoff)
        backoff = (backoff * 2).coerceAtMost(8000L)
    }
}
