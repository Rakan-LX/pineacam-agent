# 应门伴侣 · Android

Android 伴侣 App，用于在局域网内配对连接松果 CAM 并同屏预览本机相机与开发板实时画面。

## 使用

1. 构建并安装调试包（支持 Android 8.0 及以上）。
2. 将开发板与安卓设备接入同一局域网，在开发板端开启「平板预览」获取 6 位连接码。
3. 在 App 中填写开发板局域网 IP 与连接码即可连接；支持分屏、画中画、全屏与镜头切换。

## 构建

需要 JDK 17、Android SDK 35、Gradle 8.11.1。在仓库根目录执行：

```bash
gradle -p android :app:assembleDebug
```

输出文件：`android/app/build/outputs/apk/debug/app-debug.apk`。
