# Cohavora WebRTC SDK

使用同一份 [版本清单](source.json) 构建 Windows x64 和 Android ARM64 SDK。清单固定 WebRTC 提交、Chromium 构建依赖提交、平台补丁和 GN 模板。Windows 在原生 Windows 工作区运行，Android 在 WSL 工作区运行。

`--workspace` 指向含 `src` 的现有工作区。先同步该平台的 WebRTC 依赖，再准备工具链和前缀头。脚本从工具所在目录读取清单。如果工具 checkout 的 HEAD 与清单中的源码提交不同，将 `--workspace` 指向已同步到清单提交的另一个构建工作区。Windows 和 WSL 的构建工作区各自保留依赖和 Ninja 缓存。

Windows 使用已有的 GN、Ninja、按配置生成的 BoringSSL 前缀头和 oneVPL 静态库。`--windows-encoder-include` 指向包含 AMF 和 `ffnvcodec` 头文件的目录。

```powershell
python "$webrtcToolCheckout/tools_webrtc/cohavora_sdk/build_sdk.py" --platform win-x64 --workspace $winWebrtcWorkspace --windows-encoder-include $winEncoderInclude --sdk-root $winSdkRoot --execute
```

Android 使用 WSL 中已准备的 Android NDK、Chromium Clang、`out/cohavora-clang` 编译器 wrapper 和 `out/cohavora-prefix` 前缀头。工具 checkout 可以通过 WSL 的 Windows 挂载路径访问。

```bash
python3 "$webrtc_tool_checkout/tools_webrtc/cohavora_sdk/build_sdk.py" --platform android-arm64 --workspace "$android_webrtc_workspace" --sdk-root "$android_sdk_root" --execute
```

省略 `--execute` 可只核对提交及已应用的补丁。执行时仅对干净且提交匹配的依赖仓应用缺失的补丁。默认使用全部逻辑核构建 Debug 和 Release，可用 `--configurations Release` 单独构建 Release。

SDK 输出位于 `<sdk-root>/<platform>/<commit>-<fingerprint>`，脚本通过 `WEBRTC_SDK` 打印实际路径。`metadata/package.json` 记录源码、依赖补丁、GN 参数和静态库校验值。

在 Cohavora 产品仓，将 `WEBRTC_ROOT` 指向该 SDK 目录。Windows 已配置配对的 E2EE overlay 时，继续使用与 overlay 配对的审查 profile。独立接入包含 Debug 和 Release 的 Windows SDK 时，可将 SDK 的 `metadata/package.json` 指定为 `COHAVORA_WEBRTC_PACKAGE_PROFILE`。

HarmonyOS NEXT（`ohos-arm64` / `ohos-x86_64`）使用独立入口 `build_webrtc_ohos.py`，在 WSL 工作区构建 Debug/Release `libwebrtc.a`。需要 DevEco Studio 的 OHOS native NDK（用环境变量 `OHOS_SDK_NATIVE` 指向其 `native` 目录），并先准备 `webrtc-patches` 中的 musl 补丁（脚本会幂等应用）。

```bash
python3 build_webrtc_ohos.py --arch all --config all --jobs $(nproc)
python3 build_webrtc_ohos.py --arch all --config all --jobs $(nproc) --execute
```

不带 `--execute` 仅打印计划。SDK 输出位于 `<sdk-base>/ohos-<arch>/7f7e8b66d8-ohos`（`--sdk-base` 或 `COHAVORA_WEBRTC_SDK_BASE`），`metadata/package.json` 记录源码提交、GN 参数与静态库校验值；`RTC_ENABLE_H265` 由消费端定义。设备运行时验证不属于本构建脚本。
