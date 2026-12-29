package cn.yingmen.companion

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.gestures.detectDragGestures
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.zIndex
import kotlin.math.roundToInt

@Composable
internal fun Stage(
    modifier: Modifier,
    mode: LayoutMode,
    cameraMain: Boolean,
    cameraEnabled: Boolean,
    front: Boolean,
    clean: Boolean,
    access: BoardAccess?,
    mirror: Mirror,
    onStatus: (Mirror) -> Unit,
    onConnect: () -> Unit,
    onEnable: () -> Unit,
    onSwap: () -> Unit,
    onClean: () -> Unit,
) {
    // Fractions preserve the selected corner across rotation, resizing and immersive mode.
    var x by rememberSaveable { mutableFloatStateOf(1f) }
    var y by rememberSaveable { mutableFloatStateOf(.92f) }
    val density = LocalDensity.current
    BoxWithConstraints(modifier) {
        val gap = 10.dp
        val half = maxWidth / 2
        val pipWidth = if (maxWidth > maxHeight) (maxHeight * .63f).coerceIn(116.dp, 245.dp)
            else (maxWidth * .39f).coerceIn(116.dp, 220.dp)
        val pipHeight = (pipWidth * if (cameraMain) .78f else 1.16f).coerceAtMost(maxHeight * .6f)
        val dx = with(density) { (maxWidth - gap * 2 - pipWidth).toPx().coerceAtLeast(1f) }
        val dy = with(density) { (maxHeight - gap * 2 - pipHeight).toPx().coerceAtLeast(1f) }
        val inset = mode == LayoutMode.Inset
        val corners = RoundedCornerShape(if (clean && mode != LayoutMode.Split) 0.dp else 22.dp)
        val miniShape = RoundedCornerShape(18.dp)
        fun tile(main: Boolean): Modifier {
            val bounds = when {
                mode == LayoutMode.Split -> return Modifier
                    .absoluteOffset(x = if (main) 0.dp else half)
                    .width(half).fillMaxHeight().background(Color.Black)
                main -> Modifier.fillMaxSize()
                inset -> return Modifier.zIndex(1f).offset {
                    IntOffset(gap.roundToPx() + (x * dx).roundToInt(), gap.roundToPx() + (y * dy).roundToInt())
                }.size(pipWidth, pipHeight)
                    .clip(miniShape).border(1.dp, Color.White.copy(alpha = .26f), miniShape)
                    .background(Navy)
                    .pointerInput(dx, dy) {
                        detectDragGestures { change, movement ->
                            change.consume()
                            x = (x + movement.x / dx).coerceIn(0f, 1f)
                            y = (y + movement.y / dy).coerceIn(0f, 1f)
                        }
                    }
                else -> error("Secondary tile is hidden in full-screen mode")
            }
            return bounds.clip(corners).background(Panel)
        }
        // Keep the PreviewView at one composition site when swapping/resizing the two sources.
        if (cameraMain || mode != LayoutMode.Full) {
            Box(tile(cameraMain)) {
                PhoneCamera(cameraEnabled, front, inset && !cameraMain, onEnable,
                    if (inset && !cameraMain) onSwap else onClean)
            }
        }
        if (!cameraMain || mode != LayoutMode.Full) {
            Box(tile(!cameraMain)) {
                BoardPanel(access, mirror, inset && cameraMain, onStatus, onConnect,
                    if (inset && cameraMain) onSwap else onClean)
            }
        }
    }
}
