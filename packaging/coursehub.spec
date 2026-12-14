# -*- mode: python ; coding: utf-8 -*-
"""冻结 CourseHub 的桌面、CLI 和 MCP 入口，以及各模式共用的离线资源。"""

import importlib.metadata as metadata
import hashlib
import json
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules


root = Path(SPECPATH).resolve().parent
if not (root / "frontend/dist/index.html").is_file():
    raise SystemExit("Missing frontend/dist/index.html. Build the frontend first.")

entry = Path(workpath) / "start_coursehub.py"
entry.parent.mkdir(parents=True, exist_ok=True)
entry.write_text(
    '''import os
import sys
from pathlib import Path
from backend.app.config import READONLY_ROOTS, default_user_data_dir, is_readonly_configured

if sys.argv[1:2] not in (["cli"], ["mcp"]) and (sys.stdout is None or sys.stderr is None):
    _base = Path(os.environ.get("WORKBENCH_DATA_DIR", "").strip() or default_user_data_dir())
    _path = (_base / "logs" / "app.log").resolve()
    _readonly = [path.resolve() for path in READONLY_ROOTS if is_readonly_configured(path)]
    if not _path.is_relative_to(_base.resolve()) or any(_path.is_relative_to(p.resolve()) for p in _readonly):
        raise SystemExit("Invalid CourseHub log directory")
    _path.parent.mkdir(parents=True, exist_ok=True)
    if _path.is_file() and _path.stat().st_size > 2 * 1024 * 1024:
        _backup = _path.with_suffix(".log.1").resolve()
        if not _backup.is_relative_to(_base.resolve()) or any(_backup.is_relative_to(p.resolve()) for p in _readonly):
            raise SystemExit("Invalid CourseHub log backup path")
        _path.replace(_path.with_suffix(".log.1"))
    _log = _path.open("a", encoding="utf-8", errors="replace", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log
    if sys.stderr is None:
        sys.stderr = _log

from backend.app.desktop_shell import main

if __name__ == "__main__":
    raise SystemExit(main())
''',
    encoding="utf-8",
)


def runtime_module(name):
    """只收集运行模块，跳过库内测试包、测试脚本和样例。"""
    return all(part not in {"test", "tests", "testing", "examples", "benchmarks"}
               and not part.startswith(("test_", "pytest", "_pytest", "pluggy", "hypothesis"))
               and "pytest_plugin" not in part
               and "_hypothesis_plugin" not in part
               for part in name.split("."))


schema_names = ("assignment-packet", "cli-envelope", "course-inbox-manifest", "prompt-envelope")
schema_files = [f"schemas/{name}.schema.json" for name in schema_names]
runtime_lock = entry.with_name("contracts.lock.json")
runtime_lock.write_text(json.dumps({
    "schema_version": "1.0",
    "files": {name: hashlib.sha256((root / "contracts" / name).read_bytes()).hexdigest()
              for name in schema_files},
}, indent=2) + "\n", encoding="utf-8")
data = [(str(root / "frontend/dist"), "frontend/dist")]
data += [(str(root / "contracts" / name), "contracts/schemas") for name in schema_files]
data += [
    (str(runtime_lock), "contracts"),
    (str(root / "skills/course-hub/SKILL.md"), "skills/course-hub"),
    (str(root / "OFL.txt"), "licenses/frontend/katex"),
]
binaries = []
hidden = []
for package in (
    "pymupdf", "rapidocr_onnxruntime", "onnxruntime", "markitdown", "magika", "docx", "pptx",
    "webview", "pythonnet", "jsonschema", "jsonschema_specifications", "rfc3987_syntax", "lark",
    "img2pdf", "rapidfuzz", "PIL",
):
    package_data, package_binaries, package_modules = collect_all(
        package, include_py_files=False, filter_submodules=runtime_module,
    )
    data.extend(package_data)
    binaries.extend(package_binaries)
    hidden.extend(package_modules)

for package in (
    "backend", "doc_composer", "uvicorn", "fastapi", "starlette", "pydantic", "keyring.backends",
    "clr_loader", "anyio", "httpx", "httpcore", "h11", "multipart", "python_multipart",
):
    hidden.extend(collect_submodules(package, filter=runtime_module))

a = Analysis(
    [str(entry)],
    pathex=[str(root)],
    datas=data,
    binaries=binaries,
    hiddenimports=sorted(set(hidden)),
    excludes=[
        "backend.tests", "pytest", "_pytest", "pluggy", "PyInstaller", "_pyinstaller_hooks_contrib",
        "anyio.pytest_plugin", "hypothesis", "pydantic.v1._hypothesis_plugin",
        "tkinter", "matplotlib", "scipy", "pandas", "torch", "notebook", "IPython",
    ],
)


def runtime_asset(row):
    """排除第三方钩子附带的测试资料，保留运行时模型、配置和字体。"""
    parts = Path(row[0].replace("\\", "/")).parts
    return not {"tests", "testdata", "test_data"}.intersection(part.casefold() for part in parts[:-1])


a.datas = [row for row in a.datas if runtime_asset(row)]

# 从 Analysis 展开的模块和原生扩展反查实际随包的 Python wheel。
owners = metadata.packages_distributions()
modules = {name.replace("\\", "/").split("/")[0].split(".")[0] for name, _, _ in (*a.pure, *a.binaries)}
distributions = {dist for module in modules for dist in owners.get(module, ())} | {"PyInstaller"}
inventory = ["# Python components", "", "| Package | Version | Source |", "| --- | --- | --- |",
             f"| CPython | {sys.version.split()[0]} | [Python](https://www.python.org/downloads/) |"]
for name in sorted(distributions, key=str.casefold):
    dist = metadata.distribution(name)
    inventory.append(f"| {name} | {dist.version} | [PyPI](https://pypi.org/project/{name}/{dist.version}/) |")
    for resource in dist.files or ():
        if ".." in resource.parts or not resource.name.upper().startswith(
            ("LICENSE", "LICENCE", "NOTICE", "COPYING", "THIRDPARTYNOTICES", "THIRD_PARTY_NOTICES")
        ):
            continue
        source = Path(dist.locate_file(resource))
        if source.is_file():
            a.datas.append((f"licenses/{name}/{resource.as_posix()}", str(source), "DATA"))

python_license = Path(sys.base_prefix) / "LICENSE.txt"
if not python_license.is_file():
    raise SystemExit("Missing CPython LICENSE.txt in the base Python installation.")
a.datas.append(("licenses/Python/LICENSE.txt", str(python_license), "DATA"))
inventory_path = entry.with_name("PYTHON_COMPONENTS.md")
inventory_path.write_text("\n".join(inventory) + "\n", encoding="utf-8")
a.datas.append(("licenses/PYTHON_COMPONENTS.md", str(inventory_path), "DATA"))

for package in ("react", "react-dom", "scheduler", "vite", "katex", "marked", "mermaid", "dompurify", "highlight.js", "lucide-react"):
    for source in (root / "frontend/node_modules" / package).glob("LICENSE*"):
        if source.is_file():
            a.datas.append((f"licenses/frontend/{package}/{source.name}", str(source), "DATA"))

pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="CourseHub", console=False, strip=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="CourseHub")
