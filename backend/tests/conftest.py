"""使用独立的 SQLite 文件与镜像目录运行每项测试。"""

import os
import shutil
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.app.database import get_connection, init_db
from backend.app.services import byom_client


@pytest.fixture(autouse=True)
def memory_keyring(monkeypatch):
    """隔离每个测试的凭据读写，避免接触本机系统凭据库。"""
    entries = {}
    monkeypatch.setattr(byom_client, "keyring", SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=1),
        get_password=lambda service, account: entries.get((service, account)),
        set_password=lambda service, account, secret: entries.__setitem__((service, account), secret),
        delete_password=lambda service, account: entries.pop((service, account)),
    ))
    return entries


@pytest.fixture
def tmp_path(request):
    """在 Windows 项目缓存内继承父目录 ACL，避免 Python 3.14 的 0700 屏蔽沙箱身份。"""
    base = request.config.getoption("basetemp")
    cache = request.config.rootpath / ".pytest_cache"
    if os.name != "nt" or not base or Path(base).absolute() != cache / "tmp":
        yield request.getfixturevalue("tmp_path")
        return
    base = Path(base)
    directory = base / uuid4().hex
    try:
        directory.mkdir(parents=True)
    except PermissionError:
        # 旧 pytest 已用私有 ACL 创建 tmp 时，仍在同一项目缓存中隔离运行。
        directory = cache / ("tmp-" + uuid4().hex)
        directory.mkdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    """把全部工作台输出限制在临时数据目录，测试结束关闭数据库。"""
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path / "data"))
    with closing(get_connection(init_db())) as connection:
        yield connection
