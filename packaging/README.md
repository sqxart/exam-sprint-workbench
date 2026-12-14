# CourseHub Windows x64 便携包

解压后运行 `CourseHub.exe` 或 `start_coursehub.bat`。桌面窗口使用本机 WebView2 Runtime。数据默认写到 `%LOCALAPPDATA%\CourseHub`，也可通过 `WORKBENCH_DATA_DIR` 指定。CLI 和 MCP 客户端可直接调用 `CourseHub.exe cli <参数>` 与 `CourseHub.exe mcp`。

## 从源码构建

在仓库根目录使用 Windows x64 Python（项目当前使用 Python 3.14）与 Node.js/npm。已有 `.venv` 时可直接同步依赖。

```powershell
python -X utf8 -m venv .venv
.\.venv\Scripts\python.exe -X utf8 -m pip install -r backend/requirements.txt '.[desktop]'
.\.venv\Scripts\python.exe -X utf8 -m pip uninstall -y opencv-python
.\.venv\Scripts\python.exe -X utf8 -m pip install --force-reinstall --no-deps 'opencv-python-headless>=4.9.0'
powershell -NoProfile -ExecutionPolicy Bypass -File packaging/build_windows_exe.ps1
```

RapidOCR 的依赖元数据仍指定 `opencv-python`。两种 OpenCV wheel 共用 `cv2`，因此安装完依赖后需要移除 GUI wheel 并重装 headless wheel。后续重新同步依赖后也要执行这两步。如果环境中曾装过 OpenCV contrib wheel，先移除它，再重装 headless wheel。

使用 `-SkipFrontendBuild` 可复用已有 `frontend/dist`，脚本仍检查离线资源与 KaTeX 字体。使用 `-SkipPytest` 可跳过三组桌面、CLI 与 MCP 源码测试。产物位于 `dist/CourseHub/`，同级的 `CourseHub-windows-x64.zip` 可直接解压，`.zip.sha256` 用于核对压缩包。
