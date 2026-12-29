package cn.yingmen.companion

import android.content.Context
import android.view.TextureView
import androidx.annotation.OptIn
import androidx.media3.common.MediaItem
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.DefaultLoadControl
import androidx.media3.exoplayer.DefaultRenderersFactory
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.analytics.AnalyticsListener
import androidx.media3.exoplayer.mediacodec.MediaCodecSelector
import androidx.media3.exoplayer.rtsp.RtspMediaSource
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.delay
import kotlinx.coroutines.withTimeoutOrNull

internal fun isBoardAddress(host: String): Boolean {
    val parts = host.split('.')
    if (parts.size != 4) return false
    val ip = parts.map {
        val value = it.toIntOrNull() ?: return false
        if (value !in 0..255 || it != value.toString()) return false
        value
    }
    return ip[0] == 10 || ip[0] == 172 && ip[1] in 16..31 || ip[0] == 192 && ip[1] == 168
}

internal enum class Link(val label: String, val hint: String) {
    Idle("连接开发板", "轻点这里连接开发板相机"),
    Paused("已断开", "轻点这里重新连接"),
    Opening("正在连接", "正在连接开发板相机"),
    Offline("正在重连", "检查网络或轻点这里修改地址"),
    Busy("预览已占用", "请先断开另一台设备"),
    Pair("请重新配对", "轻点板端「平板预览」获取新码"),
    Linked("已连接", ""),
}

internal data class Mirror(val link: Link, val decoder: String = "")

// Keep credentials off disk and out of data-class string representations.
internal class BoardAccess(val host: String, val code: String)

private fun PlaybackException.link(): Link {
    for (cause in generateSequence<Throwable>(this) { it.cause }) {
        when (cause.message?.substringAfterLast(' ')) {
            "401", "403" -> return Link.Pair
            "453" -> return Link.Busy
        }
    }
    return Link.Offline
}

@OptIn(UnstableApi::class)
internal suspend fun playCamera(
    context: Context,
    view: TextureView,
    access: BoardAccess,
    update: (Mirror) -> Unit,
) {
    require(isBoardAddress(access.host) && access.code.matches(Regex("[0-9]{6}")))
    val renderers = DefaultRenderersFactory(context)
        .setEnableDecoderFallback(true)
        .setMediaCodecSelector { mime, secure, tunneling ->
            MediaCodecSelector.DEFAULT.getDecoderInfos(mime, secure, tunneling)
                .sortedByDescending { it.hardwareAccelerated }
        }
    val load = DefaultLoadControl.Builder()
        .setBufferDurationsMs(180, 650, 80, 150)
        .setPrioritizeTimeOverSizeThresholds(true)
        .build()
    val player = ExoPlayer.Builder(context, renderers).setLoadControl(load).build()
    try {
        player.volume = 0f
        player.setVideoTextureView(view)
        val uri = "rtsp://yingmen:${access.code}@${access.host}:8554/camera"
        val source = RtspMediaSource.Factory().setForceUseRtpTcp(true).setTimeoutMs(3000)
        var backoff = 1000L
        while (true) {
            val ended = CompletableDeferred<Link>()
            val started = CompletableDeferred<Boolean>()
            var decoder = ""
            val stats = object : AnalyticsListener {
                override fun onVideoDecoderInitialized(
                    eventTime: AnalyticsListener.EventTime, decoderName: String,
                    initializedTimestampMs: Long, initializationDurationMs: Long,
                ) {
                    decoder = decoderName
                }
            }
            val listener = object : Player.Listener {
                override fun onRenderedFirstFrame() {
                    if (!ended.isCompleted) {
                        started.complete(true)
                        backoff = 1000L
                        update(Mirror(Link.Linked, decoder))
                    }
                }

                override fun onPlayerError(error: PlaybackException) {
                    ended.complete(error.link())
                    started.complete(false)
                }

                override fun onPlaybackStateChanged(state: Int) {
                    if (state == Player.STATE_ENDED) {
                        ended.complete(Link.Offline)
                        started.complete(false)
                    }
                }
            }
            player.addListener(listener)
            player.addAnalyticsListener(stats)
            val failure = try {
                player.setMediaSource(source.createMediaSource(MediaItem.fromUri(uri)))
                player.prepare()
                player.play()
                if (withTimeoutOrNull(8500) { started.await() } == null) Link.Offline else ended.await()
            } finally {
                player.removeListener(listener)
                player.removeAnalyticsListener(stats)
                player.stop()
                player.clearMediaItems()
            }
            update(Mirror(failure))
            if (failure == Link.Pair) awaitCancellation()
            delay(backoff)
            backoff = (backoff * 2).coerceAtMost(8000L)
        }
    } finally {
        player.clearVideoTextureView(view)
        player.release()
    }
}
