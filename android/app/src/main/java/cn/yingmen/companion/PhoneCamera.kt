package cn.yingmen.companion

import androidx.camera.core.CameraSelector
import androidx.camera.core.CameraState
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import androidx.lifecycle.LiveData
import androidx.lifecycle.Observer
import androidx.lifecycle.compose.LocalLifecycleOwner

@Composable
internal fun PhoneCamera(
    enabled: Boolean,
    front: Boolean,
    mini: Boolean,
    onEnable: () -> Unit,
    onTap: () -> Unit,
) {
    val context = LocalContext.current
    val owner = LocalLifecycleOwner.current
    var retry by remember { mutableIntStateOf(0) }
    var error by remember(front, retry, enabled) { mutableStateOf<String?>(null) }

    if (!enabled) {
        CameraPrompt(mini, "开启本机相机", "画面仅在本机预览", onEnable)
        return
    }

    val view = remember(context) {
        PreviewView(context).apply {
            // TextureView allows rounded clipping, re-positioning and system screen capture.
            implementationMode = PreviewView.ImplementationMode.COMPATIBLE
            scaleType = PreviewView.ScaleType.FILL_CENTER
        }
    }
    Box(Modifier.fillMaxSize()) {
        AndroidView(factory = { view }, modifier = Modifier.fillMaxSize())
        if (error == null) {
            TapLayer(onTap)
        } else {
            CameraPrompt(mini, "重试相机", error.orEmpty()) { retry++ }
        }
    }

    DisposableEffect(owner, view, front, retry) {
        val future = ProcessCameraProvider.getInstance(context)
        var active = true
        val preview = Preview.Builder().build()
        var provider: ProcessCameraProvider? = null
        var cameraState: LiveData<CameraState>? = null
        val observer = Observer<CameraState> { state ->
            if (state.error != null) error = "请检查相机权限或相机占用"
            else if (state.type == CameraState.Type.OPEN) error = null
        }
        future.addListener({
            if (active) {
                try {
                    val cameras = future.get()
                    provider = cameras
                    val selector = if (front) CameraSelector.DEFAULT_FRONT_CAMERA
                        else CameraSelector.DEFAULT_BACK_CAMERA
                    if (!cameras.hasCamera(selector)) {
                        error = "当前镜头不可用，请切换镜头"
                    } else {
                        preview.setSurfaceProvider(view.surfaceProvider)
                        val camera = cameras.bindToLifecycle(owner, selector, preview)
                        cameraState = camera.cameraInfo.cameraState
                        cameraState?.observe(owner, observer)
                    }
                } catch (_: Exception) {
                    error = "请检查相机权限或切换镜头"
                }
            }
        }, ContextCompat.getMainExecutor(context))
        onDispose {
            active = false
            cameraState?.removeObserver(observer)
            provider?.unbind(preview)
            preview.setSurfaceProvider(null)
        }
    }
}
