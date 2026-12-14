"""在工作台数据目录中解析 multipart，边接收边限制体积。"""

from contextlib import ExitStack
from tempfile import TemporaryFile

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from starlette.formparsers import MultiPartException, MultiPartParser

from .. import config


class _UploadParser(MultiPartParser):
    """文件首字节到达前换用仓内临时文件，并逐片统计文件大小。"""

    def __init__(self, headers, stream, directory, stack, file_limit, max_files):
        super().__init__(headers, stream, max_files=max_files)
        self.directory = directory
        self.stack = stack
        self.file_limit = file_limit

    def on_headers_finished(self):
        """沿用框架的字段解析与计数，仅替换尚未写入的文件句柄。"""
        super().on_headers_finished()
        upload = self._current_part.file
        if upload is not None:
            upload.file.close()
            upload.file = self.stack.enter_context(TemporaryFile(dir=self.directory))
            self.file_bytes = 0

    def on_part_data(self, data, start, end):
        """在框架排队写入分片之前拒绝超限文件。"""
        if self._current_part.file is not None:
            self.file_bytes += end - start
            if self.file_bytes > self.file_limit:
                raise HTTPException(413, "单个上传文件超过大小上限")
        super().on_part_data(data, start, end)


class WorkspaceUploadRoute(APIRoute):
    """在 FastAPI 提取 File/Form 参数前完成有界解析，保留接口校验与文档。"""

    def upload_limits(self) -> tuple[int, int, int]:
        """返回单文件上限、整个请求上限及允许的文件个数。"""
        raise NotImplementedError

    def get_route_handler(self):
        """把同一份已解析表单交给处理函数，并在请求结束时清理暂存。"""
        handle = super().get_route_handler()

        async def receive(request: Request):
            """直接从 ASGI 流计数，兼容未声明 Content-Length 的上传。"""
            if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
                return await handle(request)
            file_limit, total_limit, max_files = self.upload_limits()

            async def limited_stream():
                """限制包含普通表单字段在内的总接收字节。"""
                received = 0
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > total_limit:
                        raise HTTPException(413, "上传请求超过大小上限")
                    yield chunk

            directory = config.assert_safe_write_path(config.get_data_dir() / "upload_tmp")
            directory.mkdir(exist_ok=True)
            with ExitStack() as stack:
                parser = _UploadParser(request.headers, limited_stream(), directory, stack, file_limit, max_files)
                try:
                    request._form = await parser.parse()
                except MultiPartException as exc:
                    raise HTTPException(400, "上传表单无效") from exc
                return await handle(request)

        return receive
