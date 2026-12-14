"""从真实文件和 HTTP 入口验证往年卷的拆页、识别、刷题与印刷流程。"""

import io
import tempfile
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pymupdf
import pytest
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

from backend.app import config
from backend.app.database import init_db
from backend.app.main import create_app
from backend.app.services import past_exam_service as exams

SLUG = "geometry-lab"
BASE = f"/api/courses/{SLUG}/past-exams"
CORRECT = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]


def _ok(response, status=200):
    """业务请求失败时展示服务端消息。"""
    assert response.status_code == status, response.text
    return response.json()


def _png(image):
    """把内存中的 OpenCV 图像编码为真实 PNG 上传内容。"""
    success, data = cv2.imencode(".png", image)
    assert success
    return data.tobytes()


def _zip(entries):
    """按给定成员名和顺序构造内存 ZIP。"""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, content in entries:
            bundle.writestr(name, content)
    return stream.getvalue()


def _font(size):
    """选择本机用于印刷中文题面的字体。"""
    for path in ("msyh.ttc", "NotoSansCJK-Regular.ttc",
                 "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    pytest.fail("构造中文实拍题面需要微软雅黑或 Noto Sans CJK 字体")


@pytest.fixture(scope="module")
def photo():
    """将有阴影的印刷页透视投影到桌面，保留已知纸张角点和三色墨迹位置。"""
    width, height = 830, 1080
    page = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(page)
    draw.text((77, 96), "三、计算题", font=_font(46), fill="black")
    draw.text((77, 217), "1. 如图，求三角形的面积。", font=_font(38), fill="black")
    draw.text((118, 282), "底为八厘米，高为六厘米。", font=_font(38), fill="black")
    draw.text((77, 850), "2. 边长为四厘米，计算正方形的周长。", font=_font(38), fill="black")
    draw.line([(155, 395), (155, 601), (488, 601), (155, 395)], fill="black", width=5)
    draw.arc((574, 365, 721, 452), 5, 342, fill=(215, 33, 35), width=9)
    draw.line([(610, 438), (637, 463), (705, 385)], fill=(215, 33, 35), width=8)
    draw.line([(551, 706), (613, 748), (700, 669)], fill=(28, 57, 191), width=10)
    # 沿纸面叠加渐变，避免把整页固定曝光误当成去阴影。
    shade = np.linspace(0.64, 0.96, width, dtype=np.float32)[None, :, None]
    flat = cv2.cvtColor((np.asarray(page) * shade).astype(np.uint8), cv2.COLOR_RGB2BGR)
    dst = np.float32([[104, 67], [913, 101], [859, 1193], [57, 1125]])
    src = np.float32([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]])
    image = cv2.warpPerspective(flat, cv2.getPerspectiveTransform(src, dst), (990, 1250),
                                borderValue=(63, 72, 73))
    return flat, image, dst / np.float32([989, 1249])


@pytest.fixture
def client(conn):
    """在独立数据库中建一门带本校章节关键词的试验课。"""
    with conn:
        conn.execute("INSERT INTO courses(slug,name) VALUES(?,?)", (SLUG, "几何学"))
        conn.execute("""INSERT INTO chapters(course_slug,chapter_code,title,key_points_json)
                        VALUES(?,?,?,?)""", (SLUG, "Ch1", "平面面积", '["三角形","平行四边形"]'))
    with TestClient(create_app()) as api:
        yield api


def _upload(client, files, **fields):
    """通过上传表单提交一份单文件或混合格式的试卷。"""
    multipart = [("files", (name, data)) for name, data in files]
    return client.post(f"{BASE}/upload", files=multipart,
                       data={"title": "几何学期末试卷", "exam_year": "2025", **fields})


def _download_image(client, url):
    """读取浏览器可访问的图片并核对缓存策略。"""
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    image = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
    assert image is not None
    return image


def _native_pdf():
    """生成有两页独立原生文本的数字 PDF。"""
    with pymupdf.open() as pdf:
        for text in ("1. Compute the area.", "2. Find the angle."):
            page = pdf.new_page(width=360, height=504)
            page.insert_text((35, 73), text, fontsize=16)
        return pdf.tobytes()


def _word(with_picture=False):
    """生成含六种题型、独立表格和可选内嵌线图的中文 Word 试卷。"""
    document = Document()
    for line in (
        "一、选择题", "1. 下列哪个图形是三角形？", "A. 圆形", "B. 直角三角形", "C. 正方形", "D. 五边形",
        "参考答案：B", "解析：三角形有三条边。", "二、判断题", "2、正方形有四条边。",
        "三、填空题", "（3）三角形内角和为____度。", "四、计算题", "4. 求平行四边形的面积。",
    ):
        document.add_paragraph(line)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "底为六厘米"
    table.cell(0, 1).text = "高为三厘米"
    if with_picture:
        sketch = np.full((140, 230), 255, np.uint8)
        cv2.polylines(sketch, [np.int32([[12, 121], [54, 11], [217, 11], [172, 121]])], True, 0, 5)
        document.add_picture(io.BytesIO(_png(sketch)))
    for line in ("五、证明题", "5. 证明两条直线平行。", "六、简答题", "6. 说明推理过程。"):
        document.add_paragraph(line)
    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


def _gray(image):
    """取得单通道亮度以测量纸色和线条。"""
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image


def test_photo_corners_and_cleaning(photo):
    """量化自动找边、纸色漂白、两种彩笔独立擦除与保线效果。"""
    flat, image, expected = photo
    corners = np.asarray(exams.detect_document_corners(image))
    assert corners.shape == (4, 2)
    np.testing.assert_allclose(corners, expected, atol=0.035)
    blank = np.full((400, 300, 3), 220, np.uint8)
    np.testing.assert_allclose(exams.detect_document_corners(blank),
                               [[0.01, 0.01], [0.99, 0.01], [0.99, 0.99], [0.01, 0.99]])

    def clean(red, blue):
        """在同一透视坐标系中改变用色开关。"""
        return _gray(exams.clean_exam_page_image(flat, CORRECT, {
            "remove_red": red, "remove_blue": blue, "bleach_strength": 0.85, "auto_deskew": False,
        }))

    ink = clean(False, False)
    red = clean(True, False)
    both = clean(True, True)
    red_patch = np.s_[350:475, 560:735]
    blue_patch = np.s_[655:762, 534:718]
    ink_red = np.count_nonzero(ink[red_patch] < 170)
    ink_blue = np.count_nonzero(ink[blue_patch] < 170)
    assert min(ink_red, ink_blue) > 500
    assert np.count_nonzero(red[red_patch] < 170) < ink_red * 0.12
    assert np.count_nonzero(red[blue_patch] < 170) > ink_blue * 0.85
    assert np.count_nonzero(both[blue_patch] < 170) < ink_blue * 0.12
    for roi in (np.s_[390:610, 145:494], np.s_[215:280, 74:560]):
        before = np.count_nonzero(_gray(flat)[roi] < 90)
        assert before > 900
        assert np.count_nonzero(both[roi] < 90) >= before * 0.83
    paper = np.s_[765:840, 80:312]
    assert np.median(both[paper]) > np.median(_gray(flat)[paper]) + 45
    assert np.median(both[paper]) >= 250


def test_auto_deskew_only_corrects_small_angles():
    """用文字行水平投影衡量纠偏效果，超出阈值的版面应保留方向。"""
    canvas = Image.new("RGB", (900, 660), "white")
    draw = ImageDraw.Draw(canvas)
    font = _font(32)
    for y in range(85, 580, 68):
        draw.text((95, y), "逐行阅读并写出这道计算题的完整解答。", fill="black", font=font)
    for angle in (3.2, 11.0):
        rotated = np.asarray(canvas.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor="white"))
        raw = _gray(exams.clean_exam_page_image(rotated, CORRECT, {"auto_deskew": False}))
        upright = _gray(exams.clean_exam_page_image(rotated, CORRECT, {"auto_deskew": True}))
        if angle > 7.0:
            np.testing.assert_array_equal(raw, upright)
        else:
            original_energy = np.sum(np.mean(raw < 128, axis=1) ** 2)
            upright_energy = np.sum(np.mean(upright < 128, axis=1) ** 2)
            assert upright_energy > original_energy * 1.35


def test_reprocess_track1_and_safe_downloads(client, photo):
    """从原图重新裁纸，下载标准 300 DPI A4 印刷图，并检查路径边界。"""
    _, image, expected = photo
    paper = _ok(_upload(client, [("手机实拍.png", _png(image))], semester="秋", source_label="期末"), 201)
    pid = paper["id"]
    assert paper["page_count"] == 1 and paper["semester"] == "秋"
    item, = paper["pages"]
    avail, = _ok(client.get(BASE))
    assert avail["id"] == pid
    np.testing.assert_array_equal(_download_image(client, item["original_image_url"]), image)
    initial = _download_image(client, item["cleaned_image_url"])
    adjusted = expected.copy()
    adjusted[[0, 3], 0] += 0.09
    args = {"corners": adjusted.tolist(), "remove_red": True, "remove_blue": True,
            "bleach_strength": 1.0, "auto_deskew": False}
    page = _ok(client.patch(f"{BASE}/{pid}/pages/1/process", json=args))
    np.testing.assert_allclose(page["corners"], adjusted)
    changed = _download_image(client, page["cleaned_image_url"])
    assert initial.shape[1] - changed.shape[1] > 50
    assert _ok(client.get(f"{BASE}/{pid}"))["pages"][0]["options"]["remove_blue"] is True

    result = _ok(client.post(f"{BASE}/{pid}/build-track1"))
    assert result["page_count"] == 1 and result["paper_id"] == pid
    assert Path(result["pdf_path"]).name == f"past_exam_{SLUG}_{pid}_track1_scan.pdf"
    download = client.get(result["download_url"])
    assert download.status_code == 200 and download.headers["content-type"] == "application/pdf"
    filename = Path(result["pdf_path"]).name
    assert download.headers["content-disposition"] == f'attachment; filename="{filename}"'
    assert client.get(result["download_url"], params={"inline": "false"}).headers[
        "content-disposition"
    ] == download.headers["content-disposition"]
    preview = client.get(result["download_url"], params={"inline": "1"})
    assert preview.headers["content-disposition"] == f'inline; filename="{filename}"'
    assert preview.headers["cache-control"] == "no-cache"
    assert preview.content == download.content
    with pymupdf.open(stream=download.content) as pdf:
        assert len(pdf) == 1
        first = pdf[0]
        assert first.rect.width == pytest.approx(595.28, abs=0.1)
        assert first.rect.height == pytest.approx(841.89, abs=0.1)
        bitmap, = first.get_images()
        assert bitmap[2:4] == (2480, 3508)
        actual = pymupdf.Pixmap(pdf, bitmap[0])
        samples = np.frombuffer(actual.samples, np.uint8).reshape(actual.height, actual.width, actual.n)
        assert samples[:120, :, :].min() == 255 and samples[:, :120, :].min() == 255
        assert np.count_nonzero(samples < 90) > 1000

    asset = f"/api/past-exams/assets/{SLUG}/{pid}"
    export = result["download_url"].rsplit("/", 1)[0]
    sibling = page["cleaned_image_url"].rsplit("/", 1)[1]
    for url in (f"{asset}/private/any.png", f"{asset}/raw/..%5Cworkbench.db",
                f"{asset}/raw/..%5Ccleaned%5C{sibling}",
                f"{asset}/cleaned/..%2Fworkbench.db", f"{export}/..%5Cworkbench.db",
                f"{export}/..%2Fworkbench.db"):
        assert client.get(url).status_code in (400, 403, 404, 422)


def test_zip_and_pdf_batch_order(client):
    """同批 ZIP 按自然序展开，数字 PDF 每页保留各自的文本和 220 DPI 图。"""
    small = np.full((200, 140, 3), 170, np.uint8)
    large = np.full((300, 185, 3), 214, np.uint8)
    bundle = _zip([("页面/图10.png", _png(large)), ("说明.txt", b"ignored"), ("页面/图2.png", _png(small))])
    jpeg = cv2.imencode(".jpg", small)[1].tobytes()
    paper = _ok(_upload(client, [("图片集.zip", bundle), ("试卷原件.pdf", _native_pdf()),
                                  ("补拍一.jpg", jpeg), ("补拍二.JPEG", jpeg)],
                        auto_process="false"), 201)
    pages = paper["pages"]
    assert paper["page_count"] == len(pages) == 6
    assert [p["page_num"] for p in pages] == [1, 2, 3, 4, 5, 6]
    assert [(p["height"], p["width"]) for p in pages[:2]] == [small.shape[:2], large.shape[:2]]
    assert [(p["width"], p["height"]) for p in pages[2:4]] == [(1100, 1540)] * 2
    assert [p["native_text"].strip() for p in pages[2:4]] == ["1. Compute the area.", "2. Find the angle."]
    assert [(p["height"], p["width"]) for p in pages[4:]] == [small.shape[:2]] * 2
    assert all(not p["cleaned_image_path"] for p in pages)


@pytest.mark.parametrize("member", ["../unexpected.png", r"nested\..\unexpected.txt", "/absolute.png",
                                    "C:/absolute.png"])
def test_zip_member_validation_is_atomic(client, member):
    """不合规成员即使排在合法项后、或不是图片，也不能留下半卷。"""
    content = _png(np.full((200, 140, 3), 230, np.uint8))
    response = _upload(client, [("样卷.zip", _zip([("首页.png", content), (member, content)]))])
    assert response.status_code in (400, 403, 422)
    assert _ok(client.get(BASE)) == []
    folder = config.get_data_dir() / "courses" / SLUG / "past_exams"
    assert not list(folder.rglob("*.png"))


def test_real_ocr_attaches_the_geometry_figure(client, photo):
    """实际运行 RapidOCR 后按图形所在高度归题，并在两份重排 PDF 中查到线图。"""
    _, image, _ = photo
    paper = _ok(_upload(client, [("期末卷.webp", cv2.imencode(".webp", image)[1].tobytes())]), 201)
    url = f"{BASE}/{paper['id']}"
    questions = _ok(client.post(f"{url}/extract-questions", json={"use_byom_vlm": False}))
    page, = _ok(client.get(url))["pages"]
    assert page["native_text"] == "" and "三角形" in page["ocr_text"] and page["ocr_blocks"]
    question, = [q for q in questions if "三角形" in q["stem"]]
    other, = [q for q in questions if "周长" in q["stem"]]
    assert not other["figure_paths"]
    assert question["question_type"] == "calc"
    assert question["chapter_id"] and "平面面积" in question["chapter_label"]
    figures = [_download_image(client, u) for u in question["figure_urls"]]
    assert figures and any(f.shape[1] >= 275 and f.shape[0] >= 170 for f in figures)
    assert all(0.002 <= (_gray(f) < 128).mean() < 0.55 for f in figures)
    result = _ok(client.post(f"{url}/build-track2"))
    for key in ("clean_pdf_url", "solution_pdf_url"):
        response = client.get(result[key])
        assert response.status_code == 200
        with pymupdf.open(stream=response.content) as pdf:
            assert any(p.get_images() for p in pdf)
            assert "三角形" in "".join("".join(p.get_text().split()) for p in pdf)


def test_recrop_refreshes_ocr_and_preserves_edited_answer(client, conn):
    """重新裁正后更新题干和文字框，同时保留已校订答案及关联题卡。"""
    image = np.full((440, 570, 3), 242, np.uint8)
    paper = _ok(_upload(client, [("裁角练习.png", _png(image))]), 201)
    pid = paper["id"]
    url = f"{BASE}/{pid}"
    stems = ["旧题干", "清晰题干"]
    calls = []

    def recognize(path):
        """模拟裁角前后移动的识别框和不同的题干置信结果。"""
        index = len(calls)
        calls.append(path)
        output = []
        for j, value in enumerate(("一、计算题", "1. " + stems[index], "参考答案：原稿答案")):
            top = 32 + j * 65 + index * 11
            box = [[20, top], [290, top], [290, top + 26], [20, top + 26]]
            output.append((box, value, 0.97))
        return output, []

    first, = exams.extract_and_segment_questions(conn, SLUG, pid, ocr_runner=recognize)
    assert first.stem == stems[0] and first.answer_text == "原稿答案"
    _ok(client.patch(f"{url}/questions/{first.id}", json={"answer_text": "手工答案"}))
    _ok(client.post(f"{url}/send-to-quiz", json={"to_wrongbook": True}))
    saved, = _ok(client.get(url))["questions"]
    adjusted = [[0.04, 0.03], [0.96, 0.06], [0.93, 0.97], [0.03, 0.97]]
    _ok(client.patch(f"{url}/pages/1/process", json={"corners": adjusted}))
    second, = exams.extract_and_segment_questions(conn, SLUG, pid, ocr_runner=recognize)
    assert len(calls) == 2
    assert second.stem == stems[1] and second.answer_text == "手工答案"
    assert second.id == first.id and second.sent_to_quiz_id == saved["sent_to_quiz_id"]
    page, = _ok(client.get(url))["pages"]
    assert page["ocr_blocks"][1]["box"][0][1] == 108 and stems[1] in page["ocr_text"]
    assert _ok(client.post(f"{url}/send-to-quiz", json={})) == {"added_count": 0, "skipped_count": 1}


def test_docx_native_quiz_and_typst(client, conn):
    """以 Word 原文贯穿六种题型，实测编辑、章节、错题卡与两份可检索的 Typst 卷。"""
    paper = _ok(_upload(client, [("中文期末.docx", _word(with_picture=True))], auto_process="false"), 201)
    url = f"{BASE}/{paper['id']}"
    native = "\n".join(p["native_text"] for p in paper["pages"])
    assert all(k in native for k in ("下列哪个图形", "底为六厘米", "高为三厘米", "说明推理过程"))
    shapes = []
    for page in paper["pages"]:
        preview = _gray(_download_image(client, page["original_image_url"]))
        contours, _ = cv2.findContours((preview < 128).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        shapes.extend(cv2.boundingRect(outline) for outline in contours)
    assert any(w >= 195 and h >= 103 and 1.5 < w / h < 2.2 for _, _, w, h in shapes)
    questions = _ok(client.post(f"{url}/extract-questions", json={"use_byom_vlm": False}))
    assert [q["question_type"] for q in questions] == ["single", "judge", "fill", "calc", "proof", "short_answer"]
    choice = questions[0]
    assert [o["text"] for o in choice["options"]] == ["圆形", "直角三角形", "正方形", "五边形"]
    assert "B" == choice["answer_text"] and "三条边" in choice["analysis_text"]
    assert choice["chapter_id"] and "平面面积" in choice["chapter_label"]
    assert "高为三厘米" in questions[3]["stem"]
    special = r"验证 # $ * _ @ < > [ ] \ / ` 的排印"
    changes = {"stem": special, "answer_text": "解答校验甲", "analysis_text": "解析校验乙",
               "question_type": "short_answer", "chapter_id": choice["chapter_id"]}
    updated = _ok(client.patch(f"{url}/questions/{questions[-1]['id']}", json=changes))
    assert all(updated[k] == v for k, v in changes.items())

    subset = {"question_ids": [choice["id"]], "to_wrongbook": True}
    assert _ok(client.post(f"{url}/send-to-quiz", json=subset)) == {"added_count": 1, "skipped_count": 0}
    all_ids = {"question_ids": None, "to_wrongbook": False}
    assert _ok(client.post(f"{url}/send-to-quiz", json=all_ids)) == {"added_count": 5, "skipped_count": 1}
    assert _ok(client.post(f"{url}/send-to-quiz", json=subset)) == {"added_count": 0, "skipped_count": 1}
    wrong, = _ok(client.get(f"/api/courses/{SLUG}/quiz/questions", params={"mode": "wrongbook"}))
    saved = _ok(client.get(url))["questions"]
    assert wrong["id"] == saved[0]["sent_to_quiz_id"] and wrong["answer"] == "B"
    assert len({q["sent_to_quiz_id"] for q in saved}) == 6
    states = conn.execute("""SELECT count(*) FROM fsrs_states f JOIN quiz_questions q
                             ON q.id=f.question_id WHERE q.course_slug=?""", (SLUG,)).fetchone()[0]
    assert states == 6

    result = _ok(client.post(f"{url}/build-track2"))
    assert result["question_count"] == 6 and result["paper_id"] == paper["id"]
    for kind in ("clean", "solution"):
        name = f"past_exam_{SLUG}_{paper['id']}_track2_{kind}.pdf"
        path = config.get_data_dir() / "exports" / name
        assert Path(result[f"{kind}_pdf_path"]).name == name and path.stat().st_size > 0
        response = client.get(result[f"{kind}_pdf_url"])
        assert response.status_code == 200 and response.content == path.read_bytes()
        with pymupdf.open(path) as pdf:
            assert len(pdf) >= 1
            text = "".join("".join(p.get_text().split()) for p in pdf)
            for fragment in ("姓名", "学号", "几何学", "2025", "正方形", "证明两条直线平行",
                             "".join(special.split())):
                assert fragment in text
            if kind == "solution":
                assert all(k in text for k in ("解答校验甲", "解析校验乙", "平面面积"))
            else:
                assert "解答校验甲" not in text and "解析校验乙" not in text


def test_schema_upgrade_and_readonly_paper_directory(client, conn, monkeypatch):
    """重复升级保留旧课程与卷页，卷目录指向只读区域时中止并回滚建档。"""
    photo = _png(np.full((160, 120, 3), 255, np.uint8))
    original = _ok(_upload(client, [("初稿.png", photo)], auto_process="false"), 201)
    init_db()
    init_db()
    assert _ok(client.get(f"{BASE}/{original['id']}")) == original
    assert conn.execute("SELECT name FROM courses WHERE slug=?", (SLUG,)).fetchone()[0] == "几何学"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    directory = config.get_data_dir() / "courses" / SLUG / "past_exams"
    protected = directory / f"paper_{original['id'] + 1}"
    monkeypatch.setattr(config, "READONLY_ROOTS", (*config.READONLY_ROOTS, protected))
    denied = _upload(client, [("第二份.png", photo)])
    assert denied.status_code == 403
    assert not protected.exists()
    assert [item["id"] for item in _ok(client.get(BASE))] == [original["id"]]


def test_large_upload_stays_in_memory_until_archived(client, monkeypatch):
    """超过默认表单缓冲阈值的原图也须直接归档到受保护的课程目录。"""
    def forbid_spool(self):
        """禁止将未分配卷号的上传内容写入系统临时文件。"""
        pytest.fail("上传原图在归档前写入了系统临时目录")

    monkeypatch.setattr(tempfile.SpooledTemporaryFile, "rollover", forbid_spool)
    image = np.random.default_rng(24).integers(0, 256, (660, 720, 3), dtype=np.uint8)
    content = _png(image)
    assert len(content) > 1024 * 1024
    paper = _ok(_upload(client, [("大幅扫描.png", content)], auto_process="false"), 201)
    np.testing.assert_array_equal(_download_image(client, paper["pages"][0]["original_image_url"]), image)
