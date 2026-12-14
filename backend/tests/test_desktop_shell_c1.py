"""验证 C1 的冻结态路径、桌面生命周期与同体协议入口。"""

import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app import config, desktop_shell
from backend.app.main import create_app
from backend.app.services import capabilities_service
from backend.app.services.bili import client


def test_webview_download_setting():
    """启动前启用原生下载保存对话框。"""
    webview = SimpleNamespace(settings={"ALLOW_DOWNLOADS": False})
    desktop_shell._configure_webview(webview)
    assert webview.settings["ALLOW_DOWNLOADS"] is True


@pytest.mark.parametrize(("uri", "navigation", "new_window"), [
    ("http://127.0.0.1:8765/", "allow", "external"),
    ("http://127.0.0.1:8765/api/export.pdf?inline=1", "allow", "external"),
    ("http://127.0.0.1:8766/", "external", "external"),
    ("http://127.0.0.1/", "external", "external"),
    ("http://localhost:8765/", "external", "external"),
    ("https://127.0.0.1:8765/", "external", "external"),
    ("http://example.org/", "external", "external"),
    ("https://example.org/", "external", "external"),
    ("http://127.0.0.1:invalid/", "block", "block"),
    ("http:example.org", "block", "block"),
    ("about:blank", "block", "block"),
    ("about:srcdoc", "block", "block"),
    ("blob:http://127.0.0.1:8765/example", "block", "block"),
    ("data:text/plain,test", "block", "block"),
    ("javascript:void(0)", "block", "block"),
])
def test_webview_navigation_decisions(uri, navigation, new_window):
    """主文档仅保留本机同源地址，新窗口仅交接 HTTP(S) 地址。"""
    assert desktop_shell._navigation_action(uri, 8765) == navigation
    assert desktop_shell._navigation_action(uri, 8765, new_window=True) == new_window


def test_webview_guards_attach_after_initialization(monkeypatch):
    """替换组件默认弹窗回调，并用事件参数验证取消和外链交接。"""
    class Event(list):
        """模拟 CLR 事件的注册和移除操作。"""

        def __iadd__(self, callback):
            """订阅事件。"""
            self.append(callback)
            return self

        def __isub__(self, callback):
            """取消订阅。"""
            self.remove(callback)
            return self

    def default_popup(*_):
        """组件默认回调应由守卫替换。"""
        pytest.fail("调用了默认弹窗处理器")

    opened = []
    monkeypatch.setattr(desktop_shell.webbrowser, "open", opened.append)
    control = SimpleNamespace(CoreWebView2=None, CoreWebView2InitializationCompleted=Event())
    browser = SimpleNamespace(webview=control, on_new_window_request=default_popup)
    desktop_shell._install_webview2_guards(SimpleNamespace(native=SimpleNamespace(browser=browser)), 8765)
    core = SimpleNamespace(NavigationStarting=Event(), NewWindowRequested=Event([default_popup]),
                           FrameNavigationStarting=Event())
    control.CoreWebView2 = core
    control.CoreWebView2InitializationCompleted[0](control, SimpleNamespace(IsSuccess=True))
    navigation, = core.NavigationStarting
    popup, = core.NewWindowRequested
    assert not core.FrameNavigationStarting

    for uri, cancel in [("http://127.0.0.1:8765/", False), ("https://example.org/", True), ("about:srcdoc", True)]:
        args = SimpleNamespace(Uri=uri, Cancel=False)
        navigation(core, args)
        assert args.Cancel is cancel
    for uri in ("about:blank", "https://example.net/"):
        args = SimpleNamespace(Uri=uri, Handled=False)
        popup(core, args)
        assert args.Handled is True
    assert opened == ["https://example.org/", "https://example.net/"]


def test_frozen_startup_without_readonly_source(tmp_path, monkeypatch):
    """公开冻结启动得到空课程库，且 SPA 不会接管已关闭的文档路由。"""
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(config, "READONLY_REPLAY_ROOT", config.PROJECT_ROOT / ".unconfigured" / "replay_root")
    monkeypatch.setattr(config, "is_frozen", lambda: True)
    dist = tmp_path / "frontend" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("CourseHub", encoding="utf-8")
    monkeypatch.setattr(config, "resolve_resource_path", lambda *parts: tmp_path.joinpath(*parts))
    with TestClient(create_app()) as client:
        assert client.get("/").text == "CourseHub"
        assert client.get("/api/courses").json() == []
        assert all(client.get(route).status_code == 404 for route in ("/docs", "/redoc", "/openapi.json"))


def test_packaging_generates_runtime_contract_lock_and_includes_font_license(tmp_path):
    """执行 spec 的资源声明，确认运行锁摘要及字体许可证路径。"""
    root = Path(__file__).resolve().parents[2]
    spec = (root / "packaging/coursehub.spec").read_text(encoding="utf-8")
    declaration = spec[spec.index("schema_names ="):spec.index("binaries = []")]
    namespace = {"root": root, "entry": tmp_path / "entry.py", "hashlib": hashlib, "json": json}
    exec(declaration, namespace)
    lock = json.loads((tmp_path / "contracts.lock.json").read_text(encoding="utf-8"))["files"]
    expected = {p.relative_to(root / "contracts").as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (root / "contracts/schemas").glob("*.schema.json")}
    assert len(lock) == 4 and lock == expected
    assert (str(root / "OFL.txt"), "licenses/frontend/katex") in namespace["data"]
    assert "SIL OPEN FONT LICENSE Version 1.1" in (root / "OFL.txt").read_text(encoding="utf-8")


def test_source_resource_root(tmp_path, monkeypatch):
    """源码态优先使用测试项目根，缺少文件时回到真实仓库。"""
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    parts = ("contracts", "schemas", "prompt-envelope.schema.json")
    assert config.exe_dir() == config.resource_root() == tmp_path.resolve()
    original = config.resolve_resource_path(*parts)
    assert original == config._SOURCE_ROOT.joinpath(*parts)
    assert original.is_file()
    substitute = tmp_path.joinpath(*parts)
    substitute.parent.mkdir(parents=True)
    substitute.touch()
    assert config.resolve_resource_path(*parts) == substitute


def test_frozen_resource_root(tmp_path, monkeypatch):
    """冻结态优先使用内部目录，并兼容可执行文件旁的外置资源。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    internal = tmp_path / "_internal"
    monkeypatch.setattr(sys, "_MEIPASS", str(internal), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "CourseHub.exe"))
    assert config.exe_dir() == tmp_path
    assert config.resource_root() == internal
    assert config.resolve_resource_path("asset") == internal / "asset"
    (tmp_path / "asset").touch()
    assert config.resolve_resource_path("asset") == tmp_path / "asset"
    internal.mkdir()
    (internal / "asset").touch()
    assert config.resolve_resource_path("asset") == internal / "asset"
    monkeypatch.delattr(sys, "_MEIPASS")
    assert config.resource_root() == tmp_path


def test_data_root_priority(tmp_path, monkeypatch):
    """显式路径覆盖旧源码库，冻结态和新安装均使用用户数据目录。"""
    source = tmp_path / "source"
    monkeypatch.setattr(config, "PROJECT_ROOT", source)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("WORKBENCH_DATA_DIR", "   ")
    monkeypatch.delenv("COURSEHUB_REPLAY_ROOT", raising=False)
    monkeypatch.delenv("COURSEHUB_QUIZ_ROOT", raising=False)
    default = tmp_path / ("local" if os.name == "nt" else "xdg") / "CourseHub"
    assert config.get_data_dir() == default
    legacy = source / "workspace_data"
    legacy.mkdir(parents=True)
    (legacy / "workbench.db").touch()
    assert config.get_data_dir() == legacy
    monkeypatch.setenv("WORKBENCH_DATA_DIR", f" {tmp_path / 'override'} ")
    assert config.get_data_dir() == tmp_path / "override"
    monkeypatch.setattr(sys, "frozen", True)
    assert config.get_data_dir() == tmp_path / "override"
    monkeypatch.delenv("WORKBENCH_DATA_DIR")
    assert config.get_data_dir() == default
    placeholder = config._resolve_readonly_root("COURSEHUB_REPLAY_ROOT", "readonly_replay_root", "replay_root")
    assert not config.is_readonly_configured(placeholder)
    assert not placeholder.parent.exists()
    with pytest.raises(PermissionError):
        config.assert_safe_write_path(source / "other.db")


def test_subprocess_window_kwargs():
    """Windows 子进程带无窗口标记，其他系统不传 Windows 专用参数。"""
    expected = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    assert config.subprocess_window_kwargs() == expected


def test_frozen_bili_does_not_restart_exe(monkeypatch):
    """冻结进程跳过需要 Python 解释器的分集 SDK 回退。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(client.subprocess, "run", lambda *a, **kw: pytest.fail("冻结态启动了子进程"))
    assert client._sdk_pagelist("BV123", 1) == []


def test_listener_falls_back_to_next_port():
    """默认起始端口被占用时，持有同一优先端口段内的监听套接字。"""
    with ExitStack() as stack:
        try:
            stack.enter_context(desktop_shell._bind_listener("127.0.0.1", 8765, max_tries=1))
        except OSError:
            # 本机已有运行中实例占用 8765 时，同样满足起始端口已占用的前置条件。
            pass
        with desktop_shell._bind_listener("127.0.0.1") as listener:
            assert 8766 <= listener.getsockname()[1] <= 8774
            assert listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
        with pytest.raises(OSError):
            desktop_shell._bind_listener("127.0.0.1", 8765, max_tries=1)


def test_listener_exhausts_fixed_port_range():
    """十个优先端口全部占用后报告失败，显式端口 0 仍可独立分配。"""
    with ExitStack() as stack:
        for port in range(8765, 8775):
            try:
                stack.enter_context(desktop_shell._bind_listener("127.0.0.1", port, max_tries=1))
            except OSError:
                # 已有外部实例占用该端口时视为已占满，继续占满其余优先端口。
                pass
        with pytest.raises(OSError):
            desktop_shell._bind_listener("127.0.0.1")
        with desktop_shell._bind_listener("127.0.0.1", 0) as listener:
            assert listener.getsockname()[1] > 0


def test_single_instance_mutex():
    """用独立锁名测试同进程的重复获取、多开放行及关闭后重取。"""
    name = f"Local\\CourseHubTest-{uuid4()}"
    with desktop_shell.single_instance_mutex(name) as first:
        assert first
        with desktop_shell.single_instance_mutex(name) as second:
            assert second is (os.name != "nt")
        with desktop_shell.single_instance_mutex(name, enabled=False) as bypass:
            assert bypass
    with desktop_shell.single_instance_mutex(name) as reopened:
        assert reopened


def test_cli_dispatch_preserves_json(tmp_path, monkeypatch, capsys):
    """模拟冻结分发真实 CLI，且隔离外部工具体检。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(capabilities_service, "inspect_capabilities", lambda: {"tools": []})
    assert desktop_shell.main(["cli", "doctor", "--json"]) == 0
    output = capsys.readouterr()
    envelope = json.loads(output.out)
    assert envelope["exit_code"] == 0
    assert envelope["data"] == {"tools": []}
    assert output.err == ""
    assert not (tmp_path / "logs").exists()


def test_mcp_dispatch_preserves_stdio(monkeypatch, capsys):
    """模拟冻结分发真实 MCP 握手，保留管道对象和纯 JSON-RPC 输出。"""
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
    stdin = io.StringIO(json.dumps(request) + "\n")
    stdout = sys.stdout
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert desktop_shell.main(["mcp"]) == 0
    assert sys.stdin is stdin and sys.stdout is stdout
    output = capsys.readouterr()
    response = json.loads(output.out)
    assert response["jsonrpc"] == "2.0" and response["id"] == 1
    assert response["result"]["protocolVersion"] == "2024-11-05"
    assert output.err == ""


@pytest.mark.parametrize("command", ["cli", "mcp"])
def test_protocol_recovers_missing_stderr(command, monkeypatch, capsys):
    """无控制台启动时，诊断可写且不会污染协议标准输出。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(desktop_shell, "_windows_stdio", lambda *args: None)

    def run(*args):
        """模拟入口依赖的标准错误写入和协议输出。"""
        sys.stderr.write("诊断信息\n")
        print('{"ok": true}')
        return 0

    monkeypatch.setitem(sys.modules, f"backend.app.{'cli' if command == 'cli' else 'mcp_server'}",
                        SimpleNamespace(main=run))
    assert desktop_shell.main([command]) == 0
    assert sys.stderr is None
    assert capsys.readouterr() == ('{"ok": true}\n', "")


@pytest.mark.skipif(os.name != "nt", reason="需要 Windows 标准句柄")
def test_mcp_restores_inherited_pipes(monkeypatch, tmp_path):
    """在子进程清空 Python 标准流，验证真实 Windows 管道仍能完成握手。"""
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path))
    script = """
import sys
sys.frozen = True
sys.stdin = sys.stdout = sys.stderr = None
from backend.app.desktop_shell import main
raise SystemExit(main(['mcp']))
"""
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
    result = subprocess.run([sys.executable, "-X", "utf8", "-c", script], capture_output=True,
                            input=json.dumps(request) + "\n", encoding="utf-8", timeout=20, check=True)
    response = json.loads(result.stdout)
    assert response["id"] == 1 and response["result"]["protocolVersion"] == "2024-11-05"
    assert result.stderr == ""
    assert not (tmp_path / "logs").exists()


def test_desktop_log_rotation(tmp_path, monkeypatch, capsys):
    """冻结 GUI 的标准流使用 UTF-8 行缓冲日志并轮转大文件。"""
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    log = tmp_path / "logs" / "app.log"
    log.parent.mkdir()
    previous = b"a" * (2 * 1024 * 1024 + 1)
    log.write_bytes(previous)
    with desktop_shell._desktop_stdio():
        print("窗口日志")
        print("服务日志", file=sys.stderr)
        assert log.read_text(encoding="utf-8") == "窗口日志\n服务日志\n"
    assert log.with_suffix(".log.1").read_bytes() == previous
    assert capsys.readouterr().out == ""


def test_desktop_browser_lifecycle(tmp_path, monkeypatch):
    """以真实 Uvicorn 和临时库验证就绪文件、浏览器降级及退出释放端口。"""
    data = tmp_path / "data"
    health = tmp_path / "health.json"
    monkeypatch.setenv("COURSEHUB_HEALTH_FILE", str(health))
    monkeypatch.setenv("COURSEHUB_SMOKE_CLOSE_AFTER_MS", "5")
    monkeypatch.setenv("COURSEHUB_REPLAY_ROOT", str(tmp_path / "replay"))
    monkeypatch.setenv("COURSEHUB_QUIZ_ROOT", str(tmp_path / "quiz"))
    monkeypatch.delenv("WORKBENCH_DATA_DIR", raising=False)
    for name in ("READONLY_REPLAY_ROOT", "READONLY_QUIZ_ROOT", "READONLY_ROOTS"):
        monkeypatch.setattr(config, name, getattr(config, name))
    opened = []
    monkeypatch.setattr(desktop_shell.webbrowser, "open", opened.append)
    assert desktop_shell.main(["--port", "0", "--allow-multi", "--browser-fallback", "--data-dir", str(data)]) == 0
    ready = json.loads(health.read_text(encoding="utf-8"))
    assert ready == {"status": "ok", "url": opened[0], "port": ready["port"], "pid": os.getpid(), "data_dir": str(data)}
    assert (data / "workbench.db").is_file()
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", ready["port"])) != 0


def test_webview_window_lifecycle(tmp_path, monkeypatch):
    """用假窗口验证显示后自动关闭、窗口尺寸及持久化存储。"""
    class Event:
        """支持 pywebview 的事件订阅和触发接口。"""

        def __iadd__(self, callback):
            """记录测试所需的唯一订阅回调。"""
            self.callback = callback
            return self

    before_show, shown, closed = Event(), Event(), Event()
    settings = {"ALLOW_DOWNLOADS": False}
    destroyed = threading.Event()
    server = SimpleNamespace(should_exit=False)
    url = "http://127.0.0.1:8765"

    def destroy():
        """模拟窗口关闭，唤醒等待结果的测试主线程。"""
        closed.callback()
        destroyed.set()

    def create_window(title, **kwargs):
        """验证窗口配置并返回只有生命周期接口的假窗口。"""
        assert title == "CourseHub 考前指挥舱"
        assert kwargs == {"url": url, "width": 1380, "height": 880, "min_size": (1024, 680)}
        assert settings["ALLOW_DOWNLOADS"] is True
        return SimpleNamespace(events=SimpleNamespace(before_show=before_show, shown=shown, closed=closed), destroy=destroy)

    def start(**kwargs):
        """模拟 GUI 消息循环，显示窗口后等待冒烟计时器触发。"""
        assert kwargs == {"gui": "edgechromium" if os.name == "nt" else None, "private_mode": False,
                          "storage_path": str(tmp_path / "webview2")}
        assert (tmp_path / "webview2").is_dir()
        assert not destroyed.is_set()
        if os.name == "nt":
            before_show.callback()
        shown.callback()
        assert destroyed.wait(timeout=2)

    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COURSEHUB_SMOKE_CLOSE_AFTER_MS", "5")
    monkeypatch.setattr(desktop_shell, "detect_webview2_runtime", lambda: "156.0")
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(create_window=create_window, start=start, settings=settings))
    desktop_shell._open_desktop(SimpleNamespace(browser_fallback=False), server, threading.Thread(), url, tmp_path)
    assert server.should_exit
