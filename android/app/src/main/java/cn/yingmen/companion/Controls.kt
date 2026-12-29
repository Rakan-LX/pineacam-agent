package cn.yingmen.companion

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.IconButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

internal val Mint = Color(0xFF38ECD6)
internal val Amber = Color(0xFFFFBB66)
internal val Faint = Color(0xFFA1BFD1)
internal val Navy = Color(0xFF03111E)
internal val Panel = Color(0xFF0D2233)
internal val Line = Color(0xFF204053)

internal enum class Symbol { Camera, Flip, Split, Pip, Full, Swap, Clean, Chevron }
internal enum class LayoutMode(val title: String, val symbol: Symbol) {
    Split("分屏", Symbol.Split), Inset("画中画", Symbol.Pip), Full("全屏", Symbol.Full)
}

@Composable
private fun Mark(symbol: Symbol, color: Color, side: Dp = 22.dp) {
    Canvas(Modifier.size(side)) {
        scale(size.width / 24f, pivot = Offset.Zero) {
            val pen = Stroke(1.75f, cap = StrokeCap.Round)
            fun line(x: Int, y: Int, x2: Int, y2: Int) {
                drawLine(color, Offset(x.toFloat(), y.toFloat()),
                    Offset(x2.toFloat(), y2.toFloat()), pen.width, StrokeCap.Round)
            }
            when (symbol) {
                Symbol.Camera -> {
                    drawRoundRect(color, Offset(2f, 6f), Size(20f, 15f), CornerRadius(4f), style = pen)
                    drawCircle(color, 4f, Offset(12f, 13.5f), style = pen)
                    line(8, 3, 16, 3)
                }
                Symbol.Flip -> {
                    drawArc(color, 200f, 132f, false, Offset(3f, 3f), Size(18f, 18f), style = pen)
                    drawArc(color, 20f, 132f, false, Offset(3f, 3f), Size(18f, 18f), style = pen)
                    line(16, 8, 21, 8)
                    line(21, 8, 21, 3)
                    line(3, 16, 3, 21)
                    line(3, 16, 8, 16)
                    drawCircle(color, 2.5f, Offset(12f, 12f))
                }
                Symbol.Pip, Symbol.Full, Symbol.Split -> {
                    drawRoundRect(color, Offset(2f, 4f), Size(20f, 16f), CornerRadius(3f), style = pen)
                    if (symbol == Symbol.Split) line(12, 4, 12, 20)
                    if (symbol == Symbol.Pip) {
                        drawRoundRect(color, Offset(12f, 11f), Size(7f, 6f), CornerRadius(1f))
                    }
                }
                Symbol.Swap -> {
                    line(3, 8, 20, 8)
                    line(16, 4, 20, 8)
                    line(21, 16, 4, 16)
                    line(4, 16, 8, 20)
                }
                Symbol.Clean -> {
                    for (x in listOf(3, 21)) for (y in listOf(3, 21)) {
                        line(x, y, if (x == 3) 9 else 15, y)
                        line(x, y, x, if (y == 3) 9 else 15)
                    }
                }
                Symbol.Chevron -> {
                    line(7, 10, 12, 15)
                    line(12, 15, 17, 10)
                }
            }
        }
    }
}

@Composable
private fun Tool(icon: Symbol, description: String, action: () -> Unit) {
    IconButton(
        onClick = action,
        modifier = Modifier.semantics { contentDescription = description },
    ) { Mark(icon, Color.White) }
}

@Composable
internal fun Header(
    link: Link,
    label: String,
    cameraEnabled: Boolean,
    onConnect: () -> Unit,
    onFlip: () -> Unit,
    onClean: () -> Unit,
) {
    val dot = when {
        link == Link.Linked && label == link.label -> Mint
        link == Link.Idle || link == Link.Paused -> Faint
        else -> Amber
    }
    BoxWithConstraints(Modifier.fillMaxWidth()) {
        val narrow = maxWidth < 345.dp
        Row(Modifier.fillMaxWidth().height(52.dp), verticalAlignment = Alignment.CenterVertically) {
            if (!narrow) {
                Image(painterResource(R.drawable.yingmen), null, Modifier.size(44.dp))
                Text("应门", color = Color.White, fontWeight = FontWeight.Bold, fontSize = 19.sp,
                    letterSpacing = 1.sp)
                Spacer(Modifier.width(12.dp))
            }
            Box(Modifier.weight(1f).height(48.dp).clickable(role = Role.Button, onClick = onConnect),
                contentAlignment = Alignment.CenterStart) {
                Row(
                    Modifier.clip(CircleShape).background(Panel)
                        .padding(horizontal = 11.dp, vertical = 7.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Box(Modifier.size(7.dp).background(dot, CircleShape))
                    Spacer(Modifier.width(7.dp))
                    Text(label, color = Color.White, fontSize = 13.sp, maxLines = 1)
                    Spacer(Modifier.width(3.dp))
                    Mark(Symbol.Chevron, Faint, 17.dp)
                }
            }
            if (cameraEnabled) Tool(Symbol.Flip, "切换前后镜头", onFlip)
            Tool(Symbol.Clean, "隐藏控件，轻点画面恢复", onClean)
        }
    }
}

@Composable
internal fun ModeBar(
    mode: LayoutMode,
    onMode: (LayoutMode) -> Unit,
    onSwap: () -> Unit,
) {
    BoxWithConstraints(Modifier.widthIn(max = 530.dp).fillMaxWidth()) {
        val showIcons = maxWidth >= 342.dp
        Row(Modifier.height(56.dp), verticalAlignment = Alignment.CenterVertically) {
            Row(Modifier.weight(1f).background(Panel, CircleShape).padding(4.dp)) {
                LayoutMode.entries.forEach { item ->
                    val chosen = mode == item
                    val ink = if (chosen) Navy else Faint
                    Row(
                        Modifier.weight(1f).height(46.dp).clip(CircleShape)
                            .background(if (chosen) Mint else Color.Transparent)
                            .semantics { selected = chosen }
                            .clickable(role = Role.Tab) { onMode(item) },
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.Center,
                    ) {
                        if (showIcons) {
                            Mark(item.symbol, ink, 18.dp)
                            Spacer(Modifier.width(5.dp))
                        }
                        Text(item.title, color = ink, fontSize = 14.sp,
                            fontWeight = FontWeight.SemiBold, maxLines = 1)
                    }
                }
            }
            Spacer(Modifier.width(10.dp))
            Box(Modifier.background(Panel, CircleShape).border(1.dp, Line, CircleShape)) {
                Tool(Symbol.Swap, "互换本机相机和应门界面", onSwap)
            }
        }
    }
}

@Composable
internal fun TapLayer(onTap: () -> Unit) {
    Box(Modifier.fillMaxSize().clickable(
        interactionSource = remember { MutableInteractionSource() },
        indication = null,
        onClick = onTap,
    ))
}

@Composable
internal fun CameraPrompt(mini: Boolean, label: String, hint: String, onTap: () -> Unit) {
    Box(
        Modifier.fillMaxSize().background(
            Brush.radialGradient(listOf(Color(0xFF11384A), Color(0xFF081C2D))),
        ).clickable(role = Role.Button, onClick = onTap),
        contentAlignment = Alignment.Center,
    ) {
        Column(horizontalAlignment = Alignment.CenterHorizontally) {
            Box(Modifier.size(if (mini) 38.dp else 58.dp).background(Mint.copy(alpha = .09f), CircleShape),
                contentAlignment = Alignment.Center) {
                Mark(Symbol.Camera, Mint, if (mini) 20.dp else 30.dp)
            }
            Spacer(Modifier.height(if (mini) 5.dp else 13.dp))
            Text(if (mini) "开启相机" else label, color = Color.White,
                fontWeight = FontWeight.SemiBold, fontSize = if (mini) 12.sp else 17.sp)
            if (!mini) {
                Spacer(Modifier.height(6.dp))
                Text(hint, color = Faint, fontSize = 13.sp, maxLines = 1)
            }
        }
    }
}
