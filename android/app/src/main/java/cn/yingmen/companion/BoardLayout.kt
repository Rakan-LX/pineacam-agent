package cn.yingmen.companion

import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Path
import android.graphics.Rect
import android.graphics.Typeface
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.nativeCanvas
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.viewinterop.AndroidView
import android.view.TextureView
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

// Same logical coordinates as ui/board_renderer.py. The decoder draws only inside VIDEO.
private val background = 0xff010c18.toInt()
private val white = 0xfffbf8f1.toInt()
private val muted = 0xffa4c3da.toInt()
private val mint = 0xff42f4dd.toInt()
private val dim = 0xff64859a.toInt()

@Composable
internal fun BoardLayout(view: TextureView, frame: Frame?) {
    val painter = remember { PanelPainter() }
    BoxWithConstraints(
        Modifier.aspectRatio(4f / 3f).background(Color(background))
            .semantics { contentDescription = "应门本地界面" },
    ) {
        val unit = maxWidth / 640
        AndroidView(
            factory = { view },
            modifier = Modifier.absoluteOffset(unit * 15, unit * 16)
                .size(unit * 528, unit * 297)
                .clip(RoundedCornerShape(unit * 16))
                .semantics { contentDescription = "开发板相机" },
        )
        Canvas(Modifier.fillMaxSize().semantics {
            contentDescription = frame?.let { it.title + " " + it.detail } ?: "等待界面同步"
        }) {
            val canvas = drawContext.canvas.nativeCanvas
            val saved = canvas.save()
            canvas.scale(size.width / 640f, size.height / 480f)
            painter.paint(canvas, frame)
            canvas.restoreToCount(saved)
        }
    }
}

private class PanelPainter {
    private val ink = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        typeface = Typeface.create("sans-serif", Typeface.NORMAL)
    }
    private val bounds = Rect()
    private val speaker = Path().apply {
        moveTo(9f, 30f)
        lineTo(23f, 30f)
        lineTo(40f, 16f)
        lineTo(40f, 64f)
        lineTo(23f, 50f)
        lineTo(9f, 50f)
        close()
    }

    private fun pen(color: Int, stroke: Float = 0f): Paint {
        ink.color = color
        ink.style = if (stroke == 0f) Paint.Style.FILL else Paint.Style.STROKE
        ink.strokeWidth = stroke
        return ink
    }

    private fun Canvas.label(
        text: String, x: Float, y: Float, size: Int, color: Int = white,
        centered: Boolean = false, width: Int = 366, bold: Boolean = false,
    ) {
        if (text.isEmpty()) return
        pen(color)
        ink.textSize = size.toFloat()
        do {
            ink.getTextBounds(text, 0, text.length, bounds)
            if (bounds.width() <= width || ink.textSize <= 10f) break
            ink.textSize -= 1f
        } while (true)
        val left = x - bounds.left - if (centered) bounds.width() / 2 else 0
        val base = y - bounds.centerY()
        if (bold) drawText(text, left + 1, base, ink)
        drawText(text, left, base, ink)
    }

    private fun Canvas.icon(kind: String, x: Float, y: Float) {
        val saved = save()
        translate(x, y)
        scale(.25f, .25f)
        when (kind) {
            "wifi", "offline", "unknown" -> {
                val color = if (kind == "wifi") mint else dim
                for (r in intArrayOf(42, 26)) {
                    drawArc(40f - r, 57f - r, 40f + r, 57f + r, 222f, 96f, false, pen(color, 8f))
                }
                drawCircle(40f, 57f, 6f, pen(color))
                if (kind == "offline") {
                    drawLine(10f, 12f, 69f, 71f, pen(background, 13f))
                    drawLine(10f, 12f, 69f, 71f, pen(dim, 5f))
                }
            }
            "speaker" -> {
                drawPath(speaker, pen(mint, 5f))
                for (r in intArrayOf(16, 27)) {
                    drawArc(43f - r, 40f - r, 43f + r, 40f + r, -60f, 120f, false, ink)
                }
            }
            else -> {
                drawRoundRect(27f, 6f, 53f, 49f, 13f, 13f, pen(mint, 5f))
                drawArc(16f, 11f, 64f, 60f, 0f, 180f, false, ink)
                drawLine(40f, 60f, 40f, 72f, ink)
                drawLine(27f, 72f, 53f, 72f, ink)
                if (kind != "mic") {
                    drawLine(9f, 72f, 71f, 7f, pen(background, 13f))
                    drawLine(9f, 72f, 71f, 7f, pen(mint, 5f))
                }
            }
        }
        restoreToCount(saved)
    }

    private fun Canvas.face(eye: Eyes, listening: Boolean) {
        val saved = save()
        translate(48f, 336f)
        scale(.5f, .5f)
        val cx = 120f + (13 * eye.x).roundToInt()
        val cy = 65f + (15 * eye.y).roundToInt()
        val rx = (12 * eye.width).roundToInt().toFloat()
        val smile = (10 * eye.smile).roundToInt()
        val happy = eye.arc > .55f
        for (side in -1..1 step 2) {
            val x = cx + side * 33f
            val open = if (side == -1) eye.left else eye.right
            val ry = max(2, (25 * open * eye.height).roundToInt()).toFloat()
            val radius = min(rx, ry)
            val glow = 0xff02003e.toInt() or ((48 + 8 * (4 * eye.glow).roundToInt()) shl 8)
            for (spread in 16 downTo 0 step 4) {
                val color = if (spread == 0) 0xff24efdc.toInt()
                    else (glow and 0xffffff) or ((80 - spread * 4) shl 24)
                if (happy) {
                    drawArc(x - 14, cy - 10, x + 14, cy + 18, 188f, 164f, false, pen(color, 7f + spread))
                } else {
                    drawRoundRect(x - rx - spread, cy - ry - spread, x + rx + spread, cy + ry + spread,
                        radius + spread, radius + spread, pen(color))
                }
            }
            if (ry >= 11 && !happy) {
                drawLine(x - 6, cy - ry + 9, x - 2, cy - ry + 6, pen(0xffcffffc.toInt(), 3f))
            }
            if (listening) {
                drawArc(x - 11, cy - 36, x + 11, cy - 20, 197f, 146f, false, pen(mint, 3f))
                val center = 120f + side * 78f
                for (r in intArrayOf(13, 21)) {
                    drawArc(center - r, cy - r, center + r, cy + r,
                        if (side == -1) 122f else -58f, 116f, false, pen(mint, 2f))
                }
            }
        }
        for (dx in intArrayOf(-66, -59, 56, 63)) {
            drawLine(cx + dx, cy + 26, cx + dx + 4, cy + 20, pen(mint, 2f))
        }
        if (smile >= 5 && !happy) {
            drawOval(cx - 7, cy + 26, cx + 7, cy + 29 + smile * 3 / 2, pen(mint, 3f))
        } else {
            drawArc(cx - 10, cy + 24, cx + 10, cy + 35 + smile / 2, 20f, 140f, false, pen(mint, 3f))
        }
        restoreToCount(saved)
    }

    private fun Canvas.wave(frame: Frame) {
        val levels = frame.wave
        for (i in 0..36) {
            val u = i * levels.lastIndex / 36f
            val j = u.toInt()
            val level = levels[j] + (levels[min(j + 1, levels.lastIndex)] - levels[j]) * (u - j)
            val height = if (frame.phase == Phase.Listening) {
                val pulse = maxOf(0f, 1 - abs(i - 5) / 4f, 1 - abs(i - 29) / 4f)
                max((level - .1f) * 35, pulse * (7 + 6 * levels[8]))
            } else (level - .1f) * 21
            val r = (height * if (i % 2 == 0) 1f else .79f).roundToInt().coerceIn(1, 19)
            val x = 254f + (7.4f * i).roundToInt()
            drawLine(x, 417f - r, x, 417f + r, pen(mint, 1f))
            drawLine(x, 418f - r, x, 416f + r, pen(mint, 3f))
        }
    }

    private fun Canvas.button(left: Float, right: Float, text: String) {
        drawRoundRect(left, 245f, right, 295f, 15f, 15f, pen(0xff09202e.toInt()))
        drawRoundRect(left, 245f, right, 295f, 15f, 15f, pen(0xff467784.toInt(), 1f))
        label(text, (left + right) / 2, 270f, 18, centered = true)
    }

    fun paint(canvas: Canvas, frame: Frame?) = with(canvas) {
        drawCircle(30.5f, 46.5f, 5f, pen(0xff23f48e.toInt()))
        drawLine(202f, 349f, 202f, 439f, pen(0xff1a4150.toInt(), 1f))
        if (frame == null) {
            label("等待界面同步", 252f, 371f, 24, muted)
            return@with
        }
        val date = frame.date
        icon(frame.network, 579f, 99f)
        label(frame.time, 589f, 139f, 21, centered = true, width = 82)
        label("${date.monthValue}月${date.dayOfMonth}日", 589f, 162f, 11, muted, true, 82)
        label("星期" + "一二三四五六日"[date.dayOfWeek.value - 1], 589f, 179f, 11, muted, true, 82)
        label("推流已授权", 589f, 216f, 12, mint, true, 80)
        face(frame.eyes, frame.phase == Phase.Listening)
        val mode = when {
            !frame.serviceOnline -> "离线"
            frame.phase == Phase.Standby -> "待机"
            else -> "工作中"
        }
        val x = 108f - (28 + 16 * mode.length) / 2
        icon(frame.sound, x, 414f)
        label(mode, x + 28, 424f, 16, width = 70)
        label(frame.title, 252f, 371f, 30, bold = true)
        label(frame.detail, 252f, 411f, 19, muted)
        if (frame.detail.isEmpty() && (frame.phase == Phase.Listening || frame.phase == Phase.Speaking)) {
            wave(frame)
        }
        if (frame.controls) {
            button(40f, 188f, "隐藏画面")
            button(204f, 354f, "停止推流")
            button(370f, 518f, "返回桌面")
        }
    }
}
