# CourseHub 第三方许可 / Third-party notices

CourseHub 源码依据 GNU Affero General Public License v3.0（`AGPL-3.0-only`）发布。Windows 便携包根目录的 `SOURCE.md` 记录构建版本、对应源码的获取方式和复建指引。分发者应按 AGPL 第 6 节为接收者提供对应源码。修改后的程序供远程用户通过网络交互时，源码提供义务见第 13 节。[完整许可正文](LICENSE)

PyMuPDF 和底层 MuPDF 由 Artifex 提供，采用 GNU AGPL-3.0 与 Artifex 商业许可双重授权。CourseHub 的开源分发采用 AGPL 条款，商业授权由 Artifex 单独提供。[PyMuPDF 许可](https://pymupdf.readthedocs.io/en/latest/about.html#license-and-copyright) · [Artifex 授权](https://artifex.com/licensing/)

## Python 解释器、运行库与引导程序

便携包的 `_internal/licenses/PYTHON_COMPONENTS.md` 记录该次构建实际收集到的 Python 发行包及版本。发行轮包提供的许可和第三方通知保存在 `_internal/licenses/` 下的同名包目录中。NumPy、OpenCV、ONNX Runtime 和 Pillow 的轮包内含原生库，各原生库的署名和许可见随轮包发布的文件。

| 组件 | 用途 | 许可及上游 |
| --- | --- | --- |
| CPython | Windows 解释器与标准库 | PSF-2.0，随附组件各有声明。[Python](https://docs.python.org/3/license.html) |
| RapidOCR (`rapidocr-onnxruntime`) | 离线 OCR 与内置模型 | Apache-2.0。[RapidOCR](https://github.com/RapidAI/RapidOCR) |
| ONNX Runtime | OCR 和文件类型识别的模型推理 | MIT。[ONNX Runtime](https://github.com/microsoft/onnxruntime/blob/main/LICENSE) |
| OpenCV Headless (`opencv-python-headless`) | 图像预处理 | Apache-2.0，轮包包含额外第三方通知。[OpenCV](https://github.com/opencv/opencv/blob/4.x/LICENSE) · [Python 轮包](https://github.com/opencv/opencv-python) |
| MarkItDown | 文档转 Markdown | MIT。[MarkItDown](https://github.com/microsoft/markitdown/blob/main/LICENSE) |
| Magika | 本地文件类型识别与内置模型 | Apache-2.0。[Magika](https://github.com/google/magika/blob/main/LICENSE) |
| python-docx、python-pptx | 读取和处理 Word、PowerPoint 文档 | MIT。[python-docx](https://github.com/python-openxml/python-docx/blob/master/LICENSE) · [python-pptx](https://github.com/scanny/python-pptx/blob/master/LICENSE) |
| FastAPI、Pydantic | 本地 API、请求和数据校验 | MIT。[FastAPI](https://github.com/fastapi/fastapi/blob/master/LICENSE) · [Pydantic](https://github.com/pydantic/pydantic/blob/main/LICENSE) |
| keyring、RapidFuzz | 凭据存储与文本匹配 | MIT。[keyring](https://github.com/jaraco/keyring/blob/main/LICENSE) · [RapidFuzz](https://github.com/rapidfuzz/RapidFuzz/blob/main/LICENSE) |
| Pillow | 图像读写和转换 | MIT-CMU，包含历史 PIL 版权声明。[Pillow](https://pillow.readthedocs.io/en/stable/about.html#license) |
| Starlette、Uvicorn、httpx | ASGI 框架、服务与 HTTP 客户端 | BSD-3-Clause。[Starlette](https://github.com/Kludex/starlette/blob/main/LICENSE.md) · [Uvicorn](https://github.com/Kludex/uvicorn/blob/main/LICENSE.md) · [httpx](https://github.com/encode/httpx/blob/master/LICENSE.md) |
| pywebview | Windows 桌面窗口与 WebView2 接入 | BSD-3-Clause。[pywebview](https://github.com/r0x0r/pywebview/blob/master/LICENSE) |
| pythonnet、clr-loader | Python 与 .NET 互操作 | MIT。[pythonnet](https://github.com/pythonnet/pythonnet/blob/master/LICENSE) · [clr-loader](https://github.com/pythonnet/clr-loader/blob/master/LICENSE) |
| NumPy | 像素及数值运算 | BSD-3-Clause，轮包附带第三方声明。[NumPy](https://github.com/numpy/numpy/blob/main/LICENSE.txt) |
| img2pdf | 图像打包为 PDF | LGPL-3.0-or-later。[img2pdf](https://gitlab.mister-muffin.de/josch/img2pdf) |
| PyInstaller | 构建单目录程序及随包引导程序 | GPL-2.0-or-later，附引导程序分发例外。部分文件适用 Apache-2.0。[PyInstaller 许可与例外](https://pyinstaller.org/en/stable/license.html) |

## 前端资源

`frontend/package-lock.json` 记录构建使用的 npm 包版本。Windows 包包含构建后的网页、样式和 KaTeX 本地字体。`_internal/licenses/frontend/` 存放安装的 npm 包所附许可文件。

| 组件 | 用途 | 许可及上游 |
| --- | --- | --- |
| React、ReactDOM | 工作台界面 | MIT。[React](https://github.com/facebook/react/blob/main/LICENSE) |
| Vite | 前端构建 | MIT。[Vite](https://github.com/vitejs/vite/blob/main/LICENSE.md) |
| Marked、Mermaid | Markdown 解析和图表渲染 | MIT。[Marked](https://github.com/markedjs/marked/blob/master/LICENSE.md) · [Mermaid](https://github.com/mermaid-js/mermaid/blob/develop/LICENSE) |
| DOMPurify | 清理 HTML | MPL-2.0 或 Apache-2.0。[DOMPurify](https://github.com/cure53/DOMPurify#license) |
| KaTeX JS/CSS | 数学公式渲染 | MIT。Copyright (c) 2013-2020 Khan Academy and other contributors。[KaTeX](https://github.com/KaTeX/KaTeX/blob/main/LICENSE) |
| KaTeX 随包字体 | 59 个本地数学字体文件（TTF、WOFF、WOFF2） | SIL Open Font License 1.1。Copyright (c) 2009-2010 Design Science, Inc.，Copyright (c) 2014-2018 Khan Academy。完整许可、版权及保留字体名称见包根目录及 `_internal/licenses/frontend/katex/OFL.txt`。[OFL.txt](OFL.txt) |
| Highlight.js | 代码语法高亮 | BSD-3-Clause。[Highlight.js](https://github.com/highlightjs/highlight.js/blob/main/LICENSE) |
| Lucide (`lucide-react`) | 界面图标 | ISC，源自 Feather 的图标保留其 MIT 声明。[Lucide](https://lucide.dev/license) |

## 可选外部工具

发行包不携带 7-Zip、LibreOffice（`soffice`）、Typst、Pandoc、`bili` CLI 或 `mineru`。需要解压、Office 转换、排版、B 站检索或增强文档解析时，可按需在本机安装对应工具。这些工具各自按上游条款发行。
