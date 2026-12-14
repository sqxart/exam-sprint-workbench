"""启动 CourseHub 桌面窗口，或透传同一程序的 CLI 与 MCP 子命令。"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import socket
import sys
import threading
import webbrowser
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from typing import Literal
from urllib.parse import urlsplit

from . import config

if os.name == "nt":
    import _winapi
    import msvcrt

_MUTEX_NAME = "Local\\CourseHubSingleInstanceMutex"
_TITLE = "CourseHub 考前指挥舱"
_DEFAULT_PORT = 8765
_LOG_LIMIT = 2 * 1024 * 1024


@contextmanager
def single_instance_mutex(name: str = _MUTEX_NAME, *, enabled: bool = True):
    """用 Windows 命名互斥对象的存续期标记实例，退出时释放句柄。"""
    if not enabled or os.name != "nt":
        yield True
        return

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    try:
        # 不取得互斥对象的所有权，名称随最后一个句柄关闭而消失。
        yield error != 183  # ERROR_ALREADY_EXISTS
    finally:
        kernel32.CloseHandle(handle)


def _show_message_box(title: str, message: str) -> None:
    """在 Windows 上显示原生提示，其他平台写入标准错误流。"""
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(0, message, title, 0x40)
    else:
        print(message, file=sys.stderr)


@contextmanager
def _desktop_stdio():
    """为冻结桌面进程或缺少标准流的 GUI 进程打开 UTF-8 日志。"""
    if not (config.is_frozen() or sys.stdout is None or sys.stderr is None):
        yield
        return

    log_path = config.assert_safe_write_path(config.get_data_dir() / "logs" / "app.log")
    # 冻结入口已打开同一日志时复用它，Windows 禁止轮转仍在写入的文件。
    for stream in (sys.stdout, sys.stderr):
        if getattr(stream, "name", None) == str(log_path):
            with redirect_stdout(stream), redirect_stderr(stream):
                yield
            return

    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.is_file() and log_path.stat().st_size > _LOG_LIMIT:
        backup = config.assert_safe_write_path(log_path.with_suffix(".log.1"))
        log_path.replace(backup)
    with log_path.open("a", encoding="utf-8", errors="replace", buffering=1) as stream:
        with redirect_stdout(stream), redirect_stderr(stream):
            yield


def _bind_listener(host: str, preferred_port: int = _DEFAULT_PORT, max_tries: int = 10) -> socket.socket:
    """绑定并持有首个可用监听套接字，端口 0 交给系统分配。"""
    if not 0 <= preferred_port <= 65535 or max_tries < 1:
        raise ValueError("端口须在 0 到 65535 之间，尝试次数须为正整数")
    bind_host = "127.0.0.1" if host.lower() == "localhost" else host
    ports = (0,) if preferred_port == 0 else range(preferred_port, min(preferred_port + max_tries, 65536))
    for port in ports:
        for family, kind, protocol, _, address in socket.getaddrinfo(bind_host, port, type=socket.SOCK_STREAM):
            listener = socket.socket(family, kind, protocol)
            try:
                if os.name == "nt":
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind(address)
                listener.listen()
                return listener
            except OSError:
                listener.close()
    raise OSError(f"从端口 {preferred_port} 开始未找到可用监听端口")


def _wait_for_health(host: str, port: int, timeout: float = 15.0) -> bool:
    """轮询本机健康接口，确认数据库等启动工作已经完成。"""
    deadline = monotonic() + timeout
    while (remaining := deadline - monotonic()) > 0:
        connection = HTTPConnection(host, port, timeout=min(0.6, remaining))
        try:
            connection.request("GET", "/api/health")
            response = connection.getresponse()
            if response.status == 200:
                payload = json.loads(response.read())
                if isinstance(payload, dict) and payload.get("status") == "ok":
                    return True
        except (OSError, HTTPException, ValueError):
            pass
        finally:
            connection.close()
        sleep(max(0, min(0.1, deadline - monotonic())))
    return False


def _write_smoke_health(url: str, port: int, data_dir: Path) -> None:
    """为实机冒烟测试写出服务地址和当前进程信息。"""
    requested_path = os.environ.get("COURSEHUB_HEALTH_FILE")
    if not requested_path:
        return
    path = Path(requested_path).resolve()
    if any(path.is_relative_to(root.resolve()) for root in config.READONLY_ROOTS):
        raise PermissionError("禁止向只读外部源目录写入健康文件")
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先写临时文件再替换，外部探针发现目标文件时即可读到完整 JSON。
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"status": "ok", "url": url, "port": port, "pid": os.getpid(), "data_dir": str(data_dir)},
                      stream, ensure_ascii=False)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def detect_webview2_runtime() -> str | None:
    """查询 Windows 系统和当前用户安装的 WebView2 Runtime 版本。"""
    if os.name != "nt":
        return None
    import winreg

    guid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    subkey = rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"
    locations = (
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
        (winreg.HKEY_CURRENT_USER, 0),
    )
    for hive, view in locations:
        try:
            with winreg.OpenKey(hive, subkey, access=winreg.KEY_READ | view) as key:
                version, _ = winreg.QueryValueEx(key, "pv")
                if isinstance(version, str) and version.strip() not in ("", "0.0.0.0"):
                    return version.strip()
        except OSError:
            continue
    return None


def _configure_webview(webview) -> None:
    """在原生窗口启动前启用下载。"""
    webview.settings["ALLOW_DOWNLOADS"] = True


def _navigation_action(uri: str, port: int, *, new_window: bool = False) -> Literal["allow", "external", "block"]:
    """判定顶层导航或新窗口请求，同源页面仅在主窗口内保留。"""
    try:
        address = urlsplit(uri)
        uri_port = address.port
    except ValueError:
        return "block"
    if address.scheme not in ("http", "https") or not address.hostname:
        return "block"
    origin = (address.scheme, address.hostname, 80 if uri_port is None else uri_port)
    if not new_window and origin == ("http", "127.0.0.1", port):
        return "allow"
    return "external"


def _install_webview2_guards(window, port: int) -> None:
    """在 WinForms UI 线程上替换弹窗处理，订阅 WebView2 顶层导航。"""
    logger = logging.getLogger(__name__)

    def open_external(uri: str) -> None:
        """交接已通过协议校验的链接，避免把 URL 写入日志。"""
        try:
            webbrowser.open(uri)
        except Exception:
            logger.warning("无法使用系统浏览器打开外部链接。")

    def on_navigation(_sender, event) -> None:
        """取消离开同源页面的顶层导航，再按协议决定是否交接。"""
        uri = str(event.Uri)
        action = _navigation_action(uri, port)
        if action != "allow":
            event.Cancel = True
        if action == "external":
            open_external(uri)

    def on_new_window(_sender, event) -> None:
        """接管 WebView2 创建新窗口的操作。"""
        event.Handled = True
        uri = str(event.Uri)
        if _navigation_action(uri, port, new_window=True) == "external":
            open_external(uri)

    def attach(core, browser) -> None:
        """子框架使用独立的 FrameNavigationStarting，保留 PDF 和 srcdoc 预览。"""
        try:
            core.NavigationStarting += on_navigation
            # pywebview 会自行打开任意弹窗 URI，必须替换默认处理器。
            core.NewWindowRequested -= browser.on_new_window_request
            core.NewWindowRequested += on_new_window
        except Exception:
            logger.warning("无法完整挂载 WebView2 导航守卫。")

    try:
        # before_show 在 WinForms UI 线程同步执行。此时控件已创建，初始化可能仍在进行。
        browser = window.native.browser
        control = browser.webview
        core = control.CoreWebView2
        if core is not None:
            attach(core, browser)
        else:
            def on_initialized(sender, event) -> None:
                """初始化成功后接管 pywebview 已注册的事件。"""
                if event.IsSuccess:
                    attach(sender.CoreWebView2, browser)
                else:
                    logger.warning("WebView2 初始化失败，无法挂载导航守卫。")

            control.CoreWebView2InitializationCompleted += on_initialized
    except Exception:
        logger.warning("当前桌面组件不支持挂载 WebView2 导航守卫。")


def _open_desktop(args: argparse.Namespace, server, server_thread: threading.Thread, url: str, data_dir: Path) -> None:
    """打开 WebView2，必要时改用系统浏览器，并响应冒烟关闭计时。"""
    smoke_ms = os.environ.get("COURSEHUB_SMOKE_CLOSE_AFTER_MS")
    smoke_delay = max(0, int(smoke_ms)) / 1000 if smoke_ms else None
    webview = None
    address = urlsplit(url)
    if not args.browser_fallback and address.hostname != "127.0.0.1" and os.name == "nt":
        logging.getLogger(__name__).warning("桌面守卫仅支持 IPv4 回环地址，将使用系统默认浏览器。")
    elif not args.browser_fallback:
        if os.name == "nt" and detect_webview2_runtime() is None:
            _show_message_box(_TITLE, "未检测到 Microsoft Edge WebView2 Runtime，将使用系统默认浏览器。")
        else:
            try:
                import webview
            except (ImportError, OSError):
                _show_message_box(_TITLE, "桌面窗口组件不可用，将使用系统默认浏览器。")
    if webview is None:
        webbrowser.open(url)
        if smoke_delay is None:
            while server_thread.is_alive():
                server_thread.join(timeout=0.5)
        else:
            server_thread.join(timeout=smoke_delay)
        return

    _configure_webview(webview)
    storage = config.assert_safe_write_path(data_dir / "webview2")
    storage.mkdir(parents=True, exist_ok=True)
    window = webview.create_window(_TITLE, url=url, width=1380, height=880, min_size=(1024, 680))

    if os.name == "nt":
        def before_show() -> None:
            """在原生窗口进入消息循环前准备 WebView2 守卫。"""
            _install_webview2_guards(window, address.port or 80)

        window.events.before_show += before_show
    else:
        logging.getLogger(__name__).warning("当前平台不提供 WebView2 导航守卫。")

    def on_closed() -> None:
        """窗口关闭时通知 Uvicorn 停止服务。"""
        server.should_exit = True

    window.events.closed += on_closed
    timer = None
    if smoke_delay is not None:
        # 窗口显示后才调用 destroy，避免与原生窗口的创建竞争。
        timer = threading.Timer(smoke_delay, window.destroy)
        timer.daemon = True
        window.events.shown += timer.start
    try:
        webview.start(gui="edgechromium" if os.name == "nt" else None,
                      private_mode=False, storage_path=str(storage))
    finally:
        if timer is not None:
            timer.cancel()


def _run_desktop(args: argparse.Namespace) -> int:
    """在 GUI 主线程之外托管 FastAPI，并在窗口退出后停止服务。"""
    import uvicorn

    from .main import create_app

    data_dir = config.get_data_dir()
    with _bind_listener(args.host, _DEFAULT_PORT if args.port is None else args.port,
                        max_tries=10 if args.port is None else 1) as listener:
        bound_host, bound_port = listener.getsockname()[:2]
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bound_host, bound_host)
        url_host = f"[{host}]" if ":" in host else host
        url = f"http://{url_host}:{bound_port}"
        server = uvicorn.Server(uvicorn.Config(
            create_app(), host=bound_host, port=bound_port, access_log=False, log_config=None,
            timeout_keep_alive=2, timeout_graceful_shutdown=1,
        ))
        # 旧版 Uvicorn 通过此方法安装信号处理器，桌面主线程负责保持响应。
        server.install_signal_handlers = lambda: None
        server_thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]},
                                         name="CourseHubFastAPI", daemon=True)
        server_thread.start()
        try:
            if not _wait_for_health(host, bound_port):
                _show_message_box(_TITLE, "本地服务未能在 15 秒内启动，请查看日志。")
                return 1
            _write_smoke_health(url, bound_port, data_dir)
            _open_desktop(args, server, server_thread, url, data_dir)
        except KeyboardInterrupt:
            pass
        finally:
            server.should_exit = True
            server_thread.join(timeout=2)
            if server_thread.is_alive():
                server.force_exit = True
                server_thread.join(timeout=2)
    return 0


def _windows_stdio(stack: ExitStack, handle_id: int, mode: str):
    """复制继承的 Windows 标准句柄，关闭 Python 流时保留原有句柄。"""
    try:
        handle = _winapi.GetStdHandle(handle_id)
        if handle in (None, 0, _winapi.INVALID_HANDLE_VALUE):
            return None
        process = _winapi.GetCurrentProcess()
        duplicate = _winapi.DuplicateHandle(process, handle, process, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
        try:
            flags = os.O_RDONLY if mode == "r" else os.O_WRONLY
            fd = msvcrt.open_osfhandle(duplicate, flags | os.O_BINARY)
        except OSError:
            _winapi.CloseHandle(duplicate)
            raise
        return stack.enter_context(os.fdopen(fd, mode, encoding="utf-8", errors="replace", buffering=1))
    except OSError:
        return None


def _cli_stdout(stack: ExitStack):
    """恢复 CLI 的父进程输出管道，或连接父控制台及空设备。"""
    if os.name == "nt":
        stream = _windows_stdio(stack, _winapi.STD_OUTPUT_HANDLE, "w")
        if stream is not None:
            return stream
        if ctypes.windll.kernel32.AttachConsole(ctypes.c_uint(-1).value):
            try:
                return stack.enter_context(open("CONOUT$", "w", encoding="utf-8", buffering=1))
            except OSError:
                pass
    return stack.enter_context(open(os.devnull, "w", encoding="utf-8"))


def _run_protocol(command: str, args: list[str]) -> int:
    """在导入协议入口前恢复缺失的流，确保诊断和协议输出使用独立通道。"""
    with ExitStack() as stack:
        if command == "cli" and sys.stdout is None:
            stack.enter_context(redirect_stdout(_cli_stdout(stack)))
        if sys.stderr is None:
            stderr = None
            if command == "cli" and os.name == "nt":
                stderr = _windows_stdio(stack, _winapi.STD_ERROR_HANDLE, "w")
            if stderr is None:
                stderr = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
            stack.enter_context(redirect_stderr(stderr))

        if command == "cli":
            from .cli import main as cli_main

            return cli_main(args)

        stdin = sys.stdin
        try:
            if os.name == "nt" and config.is_frozen():
                if stdin is None:
                    sys.stdin = _windows_stdio(stack, _winapi.STD_INPUT_HANDLE, "r")
                if sys.stdout is None:
                    stdout = _windows_stdio(stack, _winapi.STD_OUTPUT_HANDLE, "w")
                    stack.enter_context(redirect_stdout(stdout))
            if sys.stdin is None or sys.stdout is None:
                return 1

            from .mcp_server import main as mcp_main

            return int(mcp_main() or 0)
        finally:
            sys.stdin = stdin


def main(argv: list[str] | None = None) -> int:
    """按首个参数分发 CLI、MCP 或桌面入口，并返回退出码。"""
    raw_args = sys.argv[1:] if argv is None else argv
    if raw_args and raw_args[0] in ("cli", "mcp"):
        return _run_protocol(raw_args[0], raw_args[1:])

    parser = argparse.ArgumentParser(description="启动 CourseHub 考前指挥舱")
    parser.add_argument("--host", default="127.0.0.1", help="本地监听地址")
    parser.add_argument("--port", type=int, help="监听端口，0 由系统分配，省略时尝试 8765 至 8774")
    parser.add_argument("--data-dir", type=Path, help="指定工作台数据目录")
    parser.add_argument("--browser-fallback", action="store_true", help="使用系统默认浏览器")
    parser.add_argument("--allow-multi", action="store_true", help="允许多个实例，仅用于测试")
    args = parser.parse_args(raw_args)
    if args.port is not None and not 0 <= args.port <= 65535:
        parser.error("--port 须在 0 到 65535 之间")
    if args.data_dir is not None:
        os.environ["WORKBENCH_DATA_DIR"] = str(args.data_dir)
        config.reload_readonly_roots()

    with single_instance_mutex(enabled=not args.allow_multi) as acquired:
        if not acquired:
            _show_message_box("CourseHub", "CourseHub 已经在运行中。\n如需多开请先关闭现有窗口。")
            return 0
        with _desktop_stdio():
            try:
                return _run_desktop(args)
            finally:
                logging.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
