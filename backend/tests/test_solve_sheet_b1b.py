"""验证 B1-b 的取题、结构化写回、双格式出稿和提交包。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pymupdf
import pytest
from docx import Document
from docx.oxml.ns import qn
from jsonschema import Draft202012Validator, FormatChecker
from PIL import Image

from backend.app import config
from doc_composer import probe_composer_tools, select_packet_questions
from doc_composer.solve_sheet import _formula


ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "contracts" / "schemas"


@pytest.mark.parametrize(("latex", "expected"), [
    ("f_X(x)", "f_X (x)"),
    ("F_Y(y)", "F_Y (y)"),
    ("p_0(x)", "p_0 (x)"),
    ("p_0  (x)", "p_0 (x)"),
    (r"\alpha_i(x)", "α_i (x)"),
    (r"p_\alpha(x)", "p_α (x)"),
    ("f_{X,Y}(x,y)", "f_(X,Y)(x,y)"),
    ("x^2(t)", "x^2 (t)"),
    (r"\sin(x)", "sin (x)"),
    ("f(x)", "f(x)"),
    ("Pr(A)", "P r(A)"),
])
def test_typst_script_atom_boundary(latex, expected):
    """只给跟随括号的未分组单原子脚本添加分隔。"""
    assert _formula(latex, typst=True) == expected
    if latex == "f_X(x)":
        assert _formula(latex, typst=False) == latex


def test_typst_compiles_script_atoms(tmp_path):
    """用 Typst 编译隔离后的公式，确认括号中的变量留在正文基线。"""
    typst = probe_composer_tools()["typst_bin"]
    if not typst:
        pytest.skip("未安装 Typst CLI")
    source, output = tmp_path / "formula.typ", tmp_path / "formula.pdf"
    formulas = ("f_X(x)", "F_Y(y)", "p_0(x)", r"p_\alpha(x)", "f_{X,Y}(x,y)", "x^2(t)", "f(x)")
    source.write_text("\n\n".join(f"$ {_formula(formula, typst=True)} $" for formula in formulas), encoding="utf-8")
    result = subprocess.run([typst, "compile", str(source), str(output)], capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    with pymupdf.open(output) as pdf:
        spans = [span for block in pdf[0].get_text("dict")["blocks"]
                 for line in block["lines"] for span in line["spans"]]
        assert spans[0]["size"] > spans[1]["size"]
        assert spans[2]["size"] == spans[0]["size"]
        assert "(" in spans[2]["text"]


def read_json(path):
    return Path(path).read_text(encoding="utf-8-sig")


def validate(name, value):
    schema = json.loads(read_json(SCHEMAS / f"{name}.schema.json"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)


def run_cli(tmp_path, *args, code=0, env=None):
    """走真实 CLI 入口并校验成功和错误两种信封。"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "backend.app.cli",
         "solve-sheet", *map(str, args), "--json"],
        cwd=ROOT,
        env={**os.environ, "WORKBENCH_DATA_DIR": str(tmp_path / "data"), **(env or {})},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    envelope = json.loads(result.stdout)
    validate("cli-envelope", envelope)
    assert envelope["exit_code"] == code
    return envelope


@pytest.fixture
def packet(tmp_path):
    """构造题号与序号不同、含题干图和旧解答的八题包。"""
    root = tmp_path / "source"
    assets = root / "assets"
    assets.mkdir(parents=True)
    Image.new("RGB", (160, 60), "steelblue").save(assets / "diagram.png")
    fixture = ROOT / "contracts/fixtures/valid/assignment_solved_structured.json"
    value = json.loads(read_json(fixture))
    template = value["questions"][0]
    ids = ["1", "2", "8.1", "4", "5", "6", "7", "8"]
    value["questions"] = [
        {
            **template,
            "qid": qid,
            "chapter": "第一章 极限" if i % 2 == 0 else None,
            "stem_markdown": f"【第二章 导数】题面 {qid}" if i % 2 else f"题面 {qid}",
            "assets": ["assets/diagram.png"] if i == 0 else [],
            "figures": [],
            "standard_solution": f"旧解答 {qid}",
        }
        for i, qid in enumerate(ids)
    ]
    value["range_filter"] = {"mode": "all", "spec": None, "selected_qids": ids}
    validate("assignment-packet", value)
    (root / "packet.json").write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return root


@pytest.mark.parametrize(("items", "chapter", "mode", "expected"), [
    (None, None, "all", ["1", "2", "8.1", "4", "5", "6", "7", "8"]),
    ("1", None, "single", ["1"]),
    ("8.1", None, "single", ["8.1"]),
    ("1,3,5-8", None, "items", ["1", "8.1", "5", "6", "7", "8"]),
    ("8.1,5-6", None, "items", ["8.1", "5", "6"]),
    (None, "极限", "chapter", ["1", "8.1", "5", "7"]),
    (None, "导数", "chapter", ["2", "4", "6", "8"]),
])
def test_range(packet, items, chapter, mode, expected):
    selected, scope = select_packet_questions(
        json.loads(read_json(packet / "packet.json")), items_spec=items, chapter=chapter
    )
    assert [q["qid"] for q in selected] == expected
    assert scope == {"mode": mode, "spec": items or chapter, "selected_qids": expected}


@pytest.mark.parametrize(("items", "chapter"), [
    ("0", None), ("9", None), ("7-5", None), ("3-9", None),
    ("1,missing", None), ("1,,3", None), (None, "不存在的章"), ("1", "极限"),
])
def test_invalid_range(packet, items, chapter):
    with pytest.raises(ValueError):
        select_packet_questions(
            json.loads(read_json(packet / "packet.json")), items_spec=items, chapter=chapter
        )


def test_extract_merge_review_and_html(tmp_path, packet):
    extracted = tmp_path / "selected"
    out = tmp_path / "out"
    no_typst = {"COURSEHUB_TYPST_BIN": ""}
    run_cli(tmp_path, "--packet-dir", packet, "--packet-out", extracted,
            "--out-dir", out, "--mode", "extract-only")
    path = extracted / "packet.json"
    value = json.loads(read_json(path))
    validate("assignment-packet", value)
    assert value["stage"] == "questions_only"
    assert value["solution_markdown"] is None
    assert value["review"] == {"human_confirmed": False, "confirmed_at": None}
    assert all(q.get(k) is None for q in value["questions"] for k in
               ("standard_solution", "answer_markdown", "detailed_explanation", "final_answer"))
    assert "旧解答" not in (out / "题单.md").read_text(encoding="utf-8")
    assert not list(out.glob("*.docx"))

    args = ["--packet-dir", extracted, "--out-dir", out, "--items", "1,3"]
    before = path.read_bytes()
    for extra in ([], ["--mode", "extract-only"]):
        error = run_cli(tmp_path, *args, *extra, "--human-confirmed", code=7)
        assert error["error"]["type"] == "PACKET_NOT_READY"
        assert path.read_bytes() == before

    solutions = tmp_path / "answers.md"
    solutions.write_text(
        "## 1\n【规范作答】\n由定义化简。\n结果为 2。\n【详解】\n验算第一题。\n"
        "## 8.1\n【规范作答】\n两边同除非零系数。\n【详解】\n验算第三题。\n【最终答案】\n3\n",
        encoding="utf-8",
    )
    error = run_cli(tmp_path, *args, "--solutions-from", solutions, "--strict", env=no_typst, code=8)
    assert error["error"]["type"] == "DEPENDENCY_MISSING"
    assert path.read_bytes() == before

    result = run_cli(tmp_path, *args, "--solutions-from", solutions, env=no_typst)["data"]
    assert result["degraded"]
    page = Path(result["artifacts"]["html"]).read_text(encoding="utf-8")
    assert all(text in page for text in ("答案速查表", "【规范作答】", "【详解】", "data:image/png;base64,"))
    assert "http://" not in page and "https://" not in page
    assert not list(out.glob("*.pdf"))
    assert Path(result["artifacts"]["docx"]).is_file()

    value = json.loads(read_json(path))
    validate("assignment-packet", value)
    assert value["stage"] == "solved"
    assert value["range_filter"]["selected_qids"] == ["1", "8.1"]
    assert value["review"] == {"human_confirmed": False, "confirmed_at": None}
    assert value["questions"][0]["final_answer"] == "结果为 2。"
    assert value["questions"][1]["standard_solution"] is None

    run_cli(tmp_path, *args, "--human-confirmed", env=no_typst)
    confirmed = json.loads(read_json(path))
    validate("assignment-packet", confirmed)
    assert confirmed["review"]["human_confirmed"] and confirmed["review"]["confirmed_at"]
    selected_qids = set(confirmed["range_filter"]["selected_qids"])
    handwritten = [q["standard_solution"] for q in confirmed["questions"] if q["qid"] in selected_qids]
    assert handwritten == ["由定义化简。\n结果为 2。", "两边同除非零系数。"]
    run_cli(tmp_path, *args, env=no_typst)
    assert json.loads(read_json(path))["review"] == {"human_confirmed": False, "confirmed_at": None}


def test_word_pdf_and_submit_pack(tmp_path, packet):
    if not probe_composer_tools()["typst_available"]:
        pytest.skip("真 PDF 与逐页 PNG 需要 Typst")
    out = tmp_path / "print"
    solutions = tmp_path / "solutions.json"
    formula = r"$$\lim_{x\to0}\frac{\sin{x}}{x}=1,\quad\sqrt{4}=2$$"
    answers = {
        "1": {
            "standard_solution": "代入公式。\n" + formula,
            "final_answer": "1",
            "detailed_explanation": "检查极限条件。\n" * 45,
            "figures": [{"path": "assets/diagram.png", "placement": "solution", "caption": "作答配图"}],
        },
        "8.1": {
            "standard_solution": r"由 $\lambda\approx 2$ 及 $\unknown{z}$ 得结论。",
            "final_answer": "2",
            "detailed_explanation": "详解专用文字。",
            "figures": [{"path": "assets/diagram.png", "placement": "explanation", "caption": "详解配图"}],
        },
    }
    solutions.write_text(json.dumps({"answers": answers}, ensure_ascii=False), encoding="utf-8")
    result = run_cli(tmp_path, "--packet-dir", packet, "--out-dir", out, "--items", "1,3",
                     "--solutions-from", solutions, "--strict", "--with-submit-pack")["data"]
    files = {k: Path(v) for k, v in result["artifacts"].items()}
    assert files["pdf"].read_bytes().startswith(b"%PDF")
    with pymupdf.open(files["pdf"]) as pdf:
        text = "".join(p.get_text() for p in pdf)
        assert all(label in text for label in ("答案速查表", "规范作答", "详解"))
        assert [entry[1] for entry in pdf.get_toc() if entry[1] in answers] == ["1", "8.1"]
        assert pdf.page_count >= 2
        images = sorted(files["images"].glob("*.png"))
        assert [p.name for p in images] == [f"{i:02}.png" for i in range(1, len(pdf) + 1)]
        for image in images:
            with Image.open(image) as raster:
                assert raster.format == "PNG" and raster.width > 500

    doc = Document(files["docx"])
    assert [[cell.text for cell in row.cells] for row in doc.tables[0].rows] == [
        ["题号", "最终答案"], ["1", "1"], ["8.1", "2"],
    ]
    assert [p.text for p in doc.paragraphs if p.style.name == "Heading 2"] == ["1", "8.1"]
    frames = [p for p in doc.paragraphs if p.text.startswith("【规范作答】")]
    assert len(frames) == 2
    for p in frames:
        assert p._p.xpath("./w:pPr/w:shd")[0].get(qn("w:fill")) == "EEF4FB"
        left = p._p.xpath("./w:pPr/w:pBdr/w:left")[0]
        assert (left.get(qn("w:color")), left.get(qn("w:sz"))) == ("2B6CB0", "20")
    assert len(doc.inline_shapes) == 2
    assert any("详解配图" in p.text and "【详解】" in p.text for p in doc.paragraphs)
    pasted = files["text"].read_text(encoding="utf-8")
    assert "代入公式" in pasted and "最终答案" in pasted and "详解专用文字" not in pasted
    assert files["instructions"].stat().st_size > 0
    manifest = json.loads(read_json(files["manifest"]))
    by_name = {Path(a["path"]).name: a for a in manifest["artifacts"]}
    assert by_name[files["pdf"].name]["pages_min"] == 1
    assert "规范作答" in by_name[files["pdf"].name]["contains"]
    assert by_name[files["docx"].name]["min_bytes"] == 1024
    assert "packet.json" in by_name and manifest["claims"]

    gate = Path.home() / ".agents/skills/course-homework/references/delivery_gate.py"
    if gate.is_file():
        run = subprocess.run([sys.executable, "-X", "utf8", str(gate), str(files["manifest"])],
                             capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert run.returncode == 0, (run.stdout, run.stderr)
        assert "GATE: PASS" in run.stdout
    else:
        pytest.skip("当前环境未安装 course-homework 的实际 delivery_gate.py")


@pytest.mark.parametrize("flag", ["--out-dir", "--packet-out"])
def test_readonly_destinations(tmp_path, packet, flag):
    protected = tmp_path / "readonly"
    protected.mkdir()
    original = (packet / "packet.json").read_bytes()
    out = protected / "result" if flag == "--out-dir" else tmp_path / "result"
    target = protected / "packet" if flag == "--packet-out" else tmp_path / "packet"
    result = run_cli(tmp_path, "--packet-dir", packet, "--out-dir", out, "--packet-out", target,
                     "--mode", "extract-only", env={"COURSEHUB_REPLAY_ROOT": str(protected)}, code=2)
    assert result["error"]["type"] == "USAGE"
    assert list(protected.iterdir()) == []
    assert (packet / "packet.json").read_bytes() == original
