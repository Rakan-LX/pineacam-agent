package cn.yingmen.companion

import android.view.TextureView
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Text
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle

@Composable
internal fun BoardPanel(
    access: BoardAccess?,
    mirror: Mirror,
    mini: Boolean,
    onStatus: (Mirror) -> Unit,
    onConnect: () -> Unit,
    onTap: () -> Unit,
) {
    val context = LocalContext.current
    val owner = LocalLifecycleOwner.current
    val status by rememberUpdatedState(onStatus)
    val view = remember(context, access) { TextureView(context) }
    var frame by remember(access) { mutableStateOf<Frame?>(null) }
    LaunchedEffect(owner, access, mirror.link) {
        if (access != null && mirror.link == Link.Linked) {
            owner.lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
                try {
                    boardFeed(access).collect { frame = it }
                } finally {
                    frame = null
                }
            }
        }
    }
    LaunchedEffect(owner, access, view) {
        if (access != null) {
            owner.lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
                status(Mirror(Link.Opening))
                try {
                    playCamera(context.applicationContext, view, access) { status(it) }
                } finally {
                    status(Mirror(Link.Opening))
                }
            }
        }
    }
    Box(Modifier.fillMaxSize().background(Color.Black), contentAlignment = Alignment.Center) {
        if (access != null) {
            key(view) { BoardLayout(view, frame) }
        }
        if (access != null && mirror.link == Link.Linked) {
            TapLayer(onTap)
        } else {
            Column(
                Modifier.fillMaxSize().background(Panel).clickable(onClick = onConnect)
                    .padding(horizontal = 12.dp),
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.Center,
            ) {
                if (mirror.link == Link.Opening || mirror.link == Link.Offline) {
                    CircularProgressIndicator(Modifier.size(26.dp), color = Mint, strokeWidth = 2.dp)
                } else {
                    Text("应门  ·  RTSP", fontSize = 12.sp, color = Mint)
                }
                Spacer(Modifier.height(10.dp))
                Text(mirror.link.label, color = Color.White, fontWeight = FontWeight.SemiBold,
                    fontSize = if (mini) 13.sp else 17.sp, textAlign = TextAlign.Center)
                if (!mini) {
                    Spacer(Modifier.height(6.dp))
                    Text(mirror.link.hint, fontSize = 13.sp, color = Faint, textAlign = TextAlign.Center)
                }
            }
        }
    }
}
