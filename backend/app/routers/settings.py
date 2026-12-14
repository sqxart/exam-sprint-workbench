"""工作台健康状态、脱敏模型设置及课堂回放同步指南。"""

from fastapi import APIRouter, HTTPException

from .. import config
from ..models.schemas import (
    ByomSettingsPublic, ByomSettingsUpdateRequest, CaptureGuide, CaptureGuideStep, HealthResponse,
    ReadonlySourceInfo, ReadonlySources,
)
from ..services import byom_client
from . import open_db

router = APIRouter(prefix="/api", tags=["工作台设置"])


@router.get("/health")
def health() -> HealthResponse:
    """报告课程数、两个只读源的可用性以及当前模型配置。"""
    settings = byom_client.get_public_settings()
    local_model = settings.provider == "ollama" and byom_client._local_endpoint(
        settings.base_url or "http://127.0.0.1:11434")
    with open_db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM courses").fetchone()[0]
    return HealthResponse(course_count=total, readonly_sources=ReadonlySources(
        replay_root=ReadonlySourceInfo(path=str(config.READONLY_REPLAY_ROOT), exists=config.READONLY_REPLAY_ROOT.is_dir()),
        quiz_root=ReadonlySourceInfo(path=str(config.READONLY_QUIZ_ROOT), exists=config.READONLY_QUIZ_ROOT.is_dir())),
        byom_configured=bool(settings.provider != "none" and settings.model and (settings.has_api_key or local_model)))


@router.get("/settings/byom")
def byom_settings() -> ByomSettingsPublic:
    """只返回模型公开参数与密钥掩码。"""
    return byom_client.get_public_settings()


@router.put("/settings/byom")
def save_settings(req: ByomSettingsUpdateRequest) -> ByomSettingsPublic:
    """保存请求中显式提交的配置，响应使用脱敏模型。"""
    try:
        return byom_client.update_settings(req)
    except byom_client.CredentialStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@router.get("/settings/capture-guide")
def capture_guide() -> CaptureGuide:
    """说明如何在本课回放、原始资料清单与工作台索引之间核对课次。"""
    return CaptureGuide(
        title="课堂回放采集与同步指南", readonly_replay_root=str(config.READONLY_REPLAY_ROOT),
        steps=[
            CaptureGuideStep(step=1, title="确认目标课次", command_or_hint="课程平台 → 本课程 → 课堂回放列表",
                             detail="用本人可查看的回放列表核对课程全名、授课日期和节次。"),
            CaptureGuideStep(step=2, title="核对已有回放清单", command_or_hint="视频直链清单*.txt",
                             detail="在只读根目录的清单中按课程名查找课次，对照日期确认资料已收录。"),
            CaptureGuideStep(step=3, title="同步课程资料", command_or_hint="打开课程档案，选择「同步回放」",
                             detail="工作台读取本课的回放目录、课堂转写、复习材料与共享清单，并更新本地索引。"),
            CaptureGuideStep(step=4, title="检查资料与原话", command_or_hint="在课程档案查看资料数与来源定位",
                             detail="按文件名、页码或课堂时间戳核对证据。其他目录的讲义可用「扫描资料」单独选入。"),
        ],
        sync_tip="新资料就绪后再次同步，大小和修改时间均未变化的文件会被跳过。",
    )
