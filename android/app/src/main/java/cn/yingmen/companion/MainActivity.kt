package cn.yingmen.companion

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Bundle
import android.provider.Settings
import android.view.Window
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LifecycleEventEffect
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider

class MirrorSession : ViewModel() {
    internal var access by mutableStateOf<BoardAccess?>(null)
}

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge(SystemBarStyle.dark(0), SystemBarStyle.dark(0))
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val session = ViewModelProvider(this)[MirrorSession::class.java]
        setContent {
            MaterialTheme(colorScheme = darkColorScheme(
                primary = Mint, onPrimary = Navy, surface = Panel, onSurface = Color.White,
                background = Navy, onBackground = Color.White,
            )) {
                CompanionScreen(window, session)
            }
        }
    }
}

private fun Context.cameraAllowed() = ContextCompat.checkSelfPermission(
    this, Manifest.permission.CAMERA,
) == PackageManager.PERMISSION_GRANTED

@Composable
private fun CompanionScreen(window: Window, session: MirrorSession) {
    val context = LocalContext.current
    val prefs = remember { context.getSharedPreferences("companion", Context.MODE_PRIVATE) }
    var host by remember { mutableStateOf(prefs.getString("board", "").orEmpty()) }
    val access = session.access
    var settings by rememberSaveable { mutableStateOf(false) }
    var mode by rememberSaveable { mutableStateOf(LayoutMode.Split) }
    var cameraMain by rememberSaveable { mutableStateOf(true) }
    var front by rememberSaveable { mutableStateOf(prefs.getBoolean("front", false)) }
    var clean by rememberSaveable { mutableStateOf(false) }
    var wantCamera by rememberSaveable { mutableStateOf(context.cameraAllowed()) }
    var allowed by remember { mutableStateOf(context.cameraAllowed()) }
    var permissionHelp by rememberSaveable { mutableStateOf(false) }
    val enabled = wantCamera && allowed
    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) {
        allowed = it
        permissionHelp = !it
    }
    LifecycleEventEffect(Lifecycle.Event.ON_RESUME) { allowed = context.cameraAllowed() }
    val enableCamera = {
        wantCamera = true
        if (!context.cameraAllowed()) permission.launch(Manifest.permission.CAMERA)
    }
    val showBoard = !cameraMain || mode != LayoutMode.Full
    var mirror by remember(access, showBoard) {
        mutableStateOf(Mirror(when {
            !showBoard -> Link.Paused
            access != null -> Link.Opening
            else -> Link.Idle
        }))
    }
    val toggle = { clean = !clean }
    val swap = { cameraMain = !cameraMain }
    BackHandler(clean) { clean = false }
    LaunchedEffect(clean, window) {
        val bars = WindowCompat.getInsetsController(window, window.decorView)
        bars.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        if (clean) bars.hide(WindowInsetsCompat.Type.systemBars())
        else bars.show(WindowInsetsCompat.Type.systemBars())
    }

    val padding = if (clean) Modifier else Modifier.safeDrawingPadding()
    Column(
        Modifier.fillMaxSize().background(Navy).then(padding),
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        if (!clean) {
            Header(mirror.link, mirror.link.label, enabled && (cameraMain || mode != LayoutMode.Full),
                onConnect = { settings = true },
                onFlip = {
                    front = !front
                    prefs.edit().putBoolean("front", front).apply()
                },
                onClean = toggle,
            )
        }
        Stage(
            Modifier.fillMaxWidth().weight(1f), mode, cameraMain, enabled, front, clean, access, mirror,
            onStatus = { mirror = it },
            onConnect = { clean = false; settings = true },
            onEnable = { if (clean) clean = false else enableCamera() },
            onSwap = swap,
            onClean = toggle,
        )
        if (!clean) {
            Spacer(Modifier.height(4.dp))
            ModeBar(mode, onMode = {
                if (it == LayoutMode.Split) cameraMain = true
                mode = it
            }, onSwap = swap)
            Spacer(Modifier.height(4.dp))
        }
    }
    if (settings) {
        BoardSettings(host, mirror, access, enabled,
            onClose = { settings = false },
            onChange = { next ->
                if (next != null) {
                    host = next.host
                    prefs.edit().putString("board", host).apply()
                    if (!showBoard) mode = LayoutMode.Split
                }
                session.access = next
                settings = false
            },
            onCamera = {
                settings = false
                if (enabled) wantCamera = false
                else {
                    if (mode == LayoutMode.Full) cameraMain = true
                    enableCamera()
                }
            },
        )
    }
    if (permissionHelp) {
        AlertDialog(
            onDismissRequest = { permissionHelp = false },
            title = { Text("相机权限未开启") },
            text = { Text("仍可查看开发板相机和应门界面。需要本机取景时，请在应用权限中允许使用相机。") },
            confirmButton = {
                TextButton(onClick = {
                    permissionHelp = false
                    context.startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                        Uri.parse("package:" + context.packageName)))
                }) { Text("去设置") }
            },
            dismissButton = { TextButton(onClick = {
                permissionHelp = false
                mode = LayoutMode.Full
                cameraMain = false
                wantCamera = false
            }) { Text("只看开发板") } },
        )
    }
}

@Composable
private fun BoardSettings(
    host: String,
    mirror: Mirror,
    access: BoardAccess?,
    enabled: Boolean,
    onClose: () -> Unit,
    onChange: (BoardAccess?) -> Unit,
    onCamera: () -> Unit,
) {
    var input by rememberSaveable(host) { mutableStateOf(host) }
    var pin by remember(input) { mutableStateOf("") }
    val addressValid = isBoardAddress(input)
    val reuse = access != null && input == access.host && pin.isEmpty() && mirror.link != Link.Pair
    val valid = addressValid && (pin.length == 6 || reuse)
    val connect = {
        if (valid) onChange(BoardAccess(input, if (reuse) checkNotNull(access).code else pin))
    }
    AlertDialog(
        onDismissRequest = onClose,
        containerColor = Panel,
        title = { Text("连接开发板相机和应门界面") },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Text("轻点板端「应门」画面，选择「平板预览」。请在同一可信局域网内使用。", color = Faint)
                Spacer(Modifier.height(16.dp))
                OutlinedTextField(
                    value = input,
                    onValueChange = { input = it.trim().take(24) },
                    singleLine = true,
                    label = { Text("开发板 IP 地址") },
                    placeholder = { Text("192.168.1.100") },
                    isError = input.isNotEmpty() && !addressValid,
                    keyboardOptions = KeyboardOptions(
                        keyboardType = KeyboardType.Uri, imeAction = ImeAction.Next,
                    ),
                    keyboardActions = KeyboardActions(onDone = { connect() }),
                    supportingText = {
                        Text(if (input.isNotEmpty() && !addressValid) "请填写内网 IPv4 地址，无需端口"
                            else "RTSP  ·  8554/camera  ·  H.264")
                    },
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = pin,
                    onValueChange = { value -> pin = value.filter { it in '0'..'9' }.take(6) },
                    singleLine = true,
                    label = { Text(if (reuse) "沿用本次连接码" else "板上显示的 6 位连接码") },
                    visualTransformation = PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(
                        keyboardType = KeyboardType.NumberPassword, imeAction = ImeAction.Done,
                    ),
                    keyboardActions = KeyboardActions(onDone = { connect() }),
                    modifier = Modifier.fillMaxWidth(),
                )
                if (access != null) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text(mirror.link.label, color = Mint, modifier = Modifier.weight(1f))
                        TextButton(onClick = { onChange(null) }) { Text("断开连接") }
                    }
                    if (mirror.decoder.isNotEmpty()) Text("解码器  " + mirror.decoder, color = Faint, fontSize = 12.sp)
                }
                Spacer(Modifier.height(12.dp))
                HorizontalDivider(color = Line)
                Spacer(Modifier.height(14.dp))
                Text("本机取景", color = Color.White, fontSize = 16.sp)
                Spacer(Modifier.height(6.dp))
                Text("左侧为本机相机，右侧为开发板相机和应门界面。轻点画面隐藏或恢复控件。", color = Faint)
                TextButton(onClick = onCamera) { Text(if (enabled) "关闭本机相机" else "开启本机相机") }
            }
        },
        confirmButton = {
            Button(enabled = valid, onClick = connect) {
                Text(if (reuse) "重新连接" else "连接")
            }
        },
        dismissButton = {
            TextButton(onClick = onClose) { Text(if (host.isBlank()) "稍后连接" else "关闭") }
        },
    )
}
