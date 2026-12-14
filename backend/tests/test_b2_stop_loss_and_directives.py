"""验证反向筛题、考前口令、课程规程和 v10 迁移。"""

from contextlib import closing

from fastapi.testclient import TestClient

from backend.app.database import CURRENT_SCHEMA_VERSION, get_connection, init_db
from backend.app.main import create_app


def test_reverse_filter_requires_every_method_and_uses_original_questions(conn):
    """跨章节综合题需全会，排除章节和未标注题不可混入考前口令。"""
    with conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES ('methods', '方法测试'), ('sparse', '稀疏考点')")
        conn.execute(
            """INSERT INTO chapters(id, course_slug, chapter_code, title, syllabus_status,
                                    key_points_json, question_patterns_json) VALUES
               (1,'methods','a','甲章','core','["配方法；完全平方、二次函数"]','[]'),
               (2,'methods','b','乙章','core','[]','["待定系数法"]'),
               (3,'methods','c','丙章','excluded','["三角换元"]','[]')"""
        )
        conn.executemany(
            """INSERT INTO quiz_questions(id,course_slug,chapter_id,question_type,stem,answer_json,
                                         explanation,source_origin,section_label)
               VALUES (?,?,?,'short',?,'"原答案"',?,?,?)""",
            [
                (1, 'methods', 1, '用配方法求解。', '', 'homework', ''),
                (2, 'methods', 1, '用配方法求解。', '还须使用待定系数法。', 'past_exam', ''),
                (3, 'methods', 3, '用配方法和三角换元。', '', 'homework', ''),
                (4, 'methods', 1, '求这个方程的解。', '', 'custom', ''),
                (5, 'methods', None, '求这个方程的解。', '', 'custom', ''),
                (6, 'sparse', None, '求参数。', '', 'chaoxing', '代入法，消元法'),
            ],
        )
        conn.execute("INSERT INTO fsrs_states(question_id,due_at) SELECT id,CURRENT_TIMESTAMP FROM quiz_questions")

    client = TestClient(create_app())
    base = '/api/courses/methods/quiz'
    tags = {row['tag']: row for row in client.get(base + '/method-tags').json()['tags']}
    assert set(tags) == {'配方法', '完全平方', '二次函数', '待定系数法'}
    assert tags['配方法']['question_count'] == 2
    assert tags['配方法']['source_kinds'] == ['homework', 'past_exam']
    assert tags['待定系数法']['chapter_title'] == '乙章'
    sparse = client.get('/api/courses/sparse/quiz/method-tags').json()['tags']
    assert [(item['tag'], item['question_count']) for item in sparse] == [('代入法', 1), ('消元法', 1)]

    response = client.post(base + '/reverse-filter', json={'mastered_tags': [' 配 方 法 '], 'remaining_minutes': 29})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['matched_count'] == result['excluded_count'] == 2
    assert result['excluded_reasons'] == ['待定系数法', '未标注方法']
    assert [row['question']['id'] for row in result['matched_questions']] == [1, 4]
    assert result['matched_questions'][0]['source_badge'] == '作业题'
    assert result['rush_mode'] and result['quick_drill_card']['hide_videos']
    assert result['quick_drill_card']['cues'][0]['question_ids'] == [1, 4]
    assert result['quick_drill_card']['cues'][0]['sample_stem'] == '用配方法求解。'

    result = client.post(base + '/reverse-filter', json={
        'mastered_tags': ['配方法入门', '待定系数'], 'remaining_minutes': 30, 'source_origins': ['past_exam'],
    }).json()
    assert result['matched_count'] == 1 and result['excluded_count'] == 0
    assert result['matched_questions'][0]['matched_methods'] == ['配方法', '待定系数法']
    assert '还须使用待定系数法。' in result['matched_questions'][0]['one_liner_cue']
    assert result['quick_drill_card'] is None
    result = client.post(base + '/reverse-filter', json={
        'mastered_tags': ['配方法'], 'remaining_minutes': 29, 'limit': 1,
    }).json()
    assert result['matched_count'] == 2 and len(result['matched_questions']) == 1
    assert result['quick_drill_card']['cues'][0]['question_ids'] == [1]
    result = client.post(base + '/reverse-filter', json={'mastered_tags': ['未标注方法'], 'remaining_minutes': 1}).json()
    assert result['matched_count'] == 0 and result['quick_drill_card']['cues'] == []
    assert client.post(base + '/reverse-filter', json={'mastered_tags': ['配方法'], 'extra': True}).status_code == 422


def test_directive_sources_refresh_and_archive(conn, tmp_path):
    """刷新四类规程的原文定位，隔离课程、源文件及已确认卡片。"""
    source = tmp_path / 'data' / '课堂记录.txt'
    original = '== [1] 08:12 ==\n下节课随机点名。请带笔记。\n[00:15] 本章不考！\n'
    source.write_text(original, encoding='utf-8')
    with conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES ('rules','规程测试'), ('other','另一门课')")
        conn.execute(
            """INSERT INTO inbox_items(course_slug,item_id,kind,title,body_markdown,is_tombstoned) VALUES
               ('rules','live','notice','作业公告','重复率不得超过 15%。',0),
               ('rules','gone','notice','旧公告','本次新增删除题。',1),
               ('other','live','notice','其他课程','下节课检查其他课笔记。',0)"""
        )
        conn.execute(
            """INSERT INTO kb_documents(doc_id,course_slug,kind,ref_id,title,content_text,is_deleted) VALUES
               ('doc1','rules','inbox_notice','live','作业公告','先提交报告；再上传压缩包。',0),
               ('doc2','rules','inbox_notice','gone','旧公告','下周抽查过期资料。',0),
               ('doc3','rules','asr','','旧转写','下周抽查已删除的讲义。',1),
               ('doc4','rules','transcript','','转写','[17:20] 随堂小测占 5%。',0)"""
        )
        conn.execute(
            """INSERT INTO course_sources(course_slug,source_file,source_type,size_bytes,mtime_ns)
               VALUES ('rules',?,'asr',0,0)""", (str(source),),
        )
        conn.execute(
            """INSERT INTO evidence_items(course_slug,source_type,source_file,locator,quote)
               VALUES ('rules','pdf','作业说明.pdf','p3 L12','报告命名格式见附件。')"""
        )

    client = TestClient(create_app())
    base = '/api/courses/rules/directives'
    manual = client.post(base, json={'category': 'exam_shift', 'title': '补录考试要求'})
    assert manual.status_code == 201
    manual_id = manual.json()['id']
    first = client.post(base + '/refresh')
    assert first.status_code == 200, first.text
    cards = {row['quote']: row for row in first.json()['directives']}
    assert cards['重复率不得超过 15%。']['category'] == 'plagiarism_rule'
    assert cards['先提交报告；再上传压缩包。']['category'] == 'two_step_submit'
    assert cards['下节课随机点名。']['anchor'] == '[08:12]'
    assert cards['本章不考！']['anchor'] == '[00:15]'
    assert cards['本章不考！']['source_file'] == source.name
    assert cards['随堂小测占 5%。']['anchor'] == '[17:20]'
    assert cards['报告命名格式见附件。']['anchor'] == 'p3 L12'
    assert len(cards) == 7
    assert client.post(base + '/refresh').json() == first.json()
    assert source.read_text(encoding='utf-8') == original

    checked_id = cards['重复率不得超过 15%。']['id']
    assert client.patch(f'{base}/{checked_id}', json={'is_acknowledged': True}).json()['is_acknowledged']
    with conn:
        conn.execute("UPDATE inbox_items SET is_tombstoned=1 WHERE course_slug='rules'")
    latest = client.post(base + '/refresh').json()['directives']
    assert any(row['id'] == checked_id and row['is_acknowledged'] for row in latest)
    assert all(row['quote'] != '先提交报告；再上传压缩包。' for row in latest)
    assert any(row['id'] == manual_id and row['is_manual'] for row in latest)
    assert client.get(base).json()['directives'] == latest
    assert client.patch(f'/api/courses/other/directives/{manual_id}', json={'detail': '越界'}).status_code == 404
    assert client.delete(f'{base}/{manual_id}').status_code == 204

    with conn:
        conn.execute("UPDATE courses SET is_archived=1 WHERE slug='rules'")
    assert client.get(base).status_code == 200
    assert client.post(base + '/refresh').status_code == 409
    assert client.post(base, json={'category': 'exam_shift', 'title': '归档后新增'}).status_code == 409
    assert client.patch(f'{base}/{checked_id}', json={'is_acknowledged': False}).status_code == 409
    assert client.delete(f'{base}/{checked_id}').status_code == 409


def test_v9_to_v10_directives_migration(conn):
    """旧库升级重建规程表，保留旧课程并启用外键级联。"""
    with conn:
        conn.execute("INSERT INTO courses(slug,name) VALUES ('legacy','迁移样本')")
        conn.execute('DROP TABLE course_directives')
        conn.execute('PRAGMA user_version=9')
    path = init_db()
    init_db(path)
    with closing(get_connection(path)) as reopened, reopened:
        assert reopened.execute('PRAGMA user_version').fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert reopened.execute("SELECT name FROM courses WHERE slug='legacy'").fetchone()[0] == '迁移样本'
        reopened.execute(
            "INSERT INTO course_directives(course_slug,category,title) VALUES ('legacy','exam_shift','旧课要求')"
        )
        reopened.execute("DELETE FROM courses WHERE slug='legacy'")
        assert reopened.execute('SELECT COUNT(*) FROM course_directives').fetchone()[0] == 0
