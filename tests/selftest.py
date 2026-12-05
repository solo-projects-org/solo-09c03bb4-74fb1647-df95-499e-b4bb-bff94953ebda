#!/usr/bin/env python3
"""端到端自测：不依赖网络与 Docker，使用 Flask 测试客户端 + 临时 SQLite。

运行：
    python3 tests/selftest.py
需要 Flask（生产依赖见 requirements.txt）。
"""
import io
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 本机系统 Python 无 pip/Flask 时，允许通过 EXTRA_PYLIBS 指向独立依赖目录
# （Docker/venv 内正常安装 Flask 后无需设置）。
_extra = os.environ.get("EXTRA_PYLIBS")
if _extra:
    sys.path.insert(0, _extra)

from app import create_app  # noqa: E402

SAMPLE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] %s" % name)
    else:
        FAIL += 1
        print("  [FAIL] %s %s" % (name, detail))


def upload(client, path, content, field="file", note=None):
    data = {field: (io.BytesIO(content.encode("utf-8")), "up.csv")}
    if note is not None:
        data["note"] = note
    return client.post(path, data=data, content_type="multipart/form-data",
                       follow_redirects=True)


def sample(name):
    with open(os.path.join(SAMPLE_DIR, name), "rb") as fh:
        return fh.read().decode("utf-8")


def body(resp):
    return resp.get_data(as_text=True)


def main():
    tmp = tempfile.mkdtemp(prefix="newspaper-test-")
    db_path = os.path.join(tmp, "test.db")
    app = create_app({"DB_PATH": db_path, "DOWNLOAD_SLEEP": 0.2, "TESTING": True})
    client = app.test_client()

    print("== 1. 初始空状态 ==")
    html = body(client.get("/"))
    check("首页可打开", "报纸摘录隔离评测" in html)
    check("无对照版本时提示", "尚无生效对照表" in html)

    print("== 2. 上传校验 ==")
    r = upload(client, "/upload/training", "编号,报期,影印版,起始页\nT1,I1,A,1\n")
    check("缺列被拒绝", "缺少必需列" in body(r))
    r = upload(client, "/upload/training", "编号,报期,影印版,起始页,终止页\nT1,I1,A,5,3\n")
    check("起止页倒挂被拒绝", "起始页 5 大于终止页 3" in body(r))
    r = upload(client, "/upload/training", "编号,报期,影印版,起始页,终止页\nT1,I1,A,x,3\n")
    check("非整数页被拒绝", "不是整数" in body(r))
    r = upload(client, "/upload/training", "编号,报期,影印版,起始页,终止页\n")
    check("空数据被拒绝", "没有任何数据行" in body(r))
    r = upload(client, "/mapping/upload",
               "报期,影印版,影印页\nI1,A,1\n", note="缺列测试")
    check("对照表缺列被拒绝且不建版本", "缺少必需列" in body(r))
    with app.app_context():
        from app.db import get_db
        check("失败上传不留版本", get_db().execute(
            "SELECT COUNT(*) c FROM mapping_versions").fetchone()["c"] == 0)

    print("== 3. 载入样例并核对分类（对照 v1）==")
    r = client.post("/samples/load", follow_redirects=True)
    check("样例载入成功", "样例已载入" in body(r))
    html = body(client.get("/"))
    # v1: T001 与 E001 共用底本 102；T002(102) 与 E001 共用；T003(105,106) 与 E003(105) 共用
    check("T001 隔离并列出 E001", ("T001" in html and "E001" in html))
    check("T002 隔离（v1 影印3->底本102）", "T002" in html)
    check("T003 隔离（共用底本105）", "T003" in html)
    check("T004 待核（影印7 无对照）", "缺对照影印页：7" in html)
    check("1936-02 暂停供数（E005 影印13 缺对照）", "1936-02" in html and "暂停供数" in html)
    check("T005 因该期暂停而不供数", "T005" in html)

    with app.app_context():
        from app.db import get_db
        from app.logic import classify, get_active_version_id
        conn = get_db()
        vid = get_active_version_id(conn)
        result = classify(conn, vid)
        status = {t["ref"]: t["status"] for t in result["training"]}
        check("v1 状态 T001=quarantined", status["T001"] == "quarantined", str(status))
        check("v1 状态 T002=quarantined", status["T002"] == "quarantined", str(status))
        check("v1 状态 T003=quarantined", status["T003"] == "quarantined", str(status))
        check("v1 状态 T004=pending", status["T004"] == "pending", str(status))
        check("v1 状态 T005=paused（暂停优先于隔离判定）",
              status["T005"] == "paused", str(status))
        check("v1 状态 T006=qualified", status["T006"] == "qualified", str(status))
        t1 = next(t for t in result["training"] if t["ref"] == "T001")
        check("T001 涉及题号为 E001", t1["eval_refs"] == ["E001"], str(t1["eval_refs"]))
        check("1936-02 期状态 paused", result["issues"]["1936-02"]["status"] == "paused")
        check("1936-01 期状态 active", result["issues"]["1936-01"]["status"] == "active")

    print("== 4. v1 合格下载（流式、固定版本）==")
    r = client.get("/download/qualified.csv")
    text = body(r)
    check("下载响应头带版本号", r.headers.get("X-Mapping-Version") == "1")
    # v1 下 T001/T002/T003 隔离、T004 待核、T005 暂停，仅 T006 合格
    check("v1 合格下载仅含 T006", "T006" in text and "T001" not in text
          and "T002" not in text and "T005" not in text, text[:200])

    print("== 5. 换表 v2：T002 解除隔离、T004 转合格 ==")
    r = upload(client, "/mapping/upload", sample("sample_mapping_v2.csv"), note="v2 换表")
    check("v2 换表成功", "对照表更换成功，新生效版本 #2" in body(r))
    with app.app_context():
        from app.db import get_db
        from app.logic import classify, get_active_version_id
        conn = get_db()
        check("生效版本切到 2", get_active_version_id(conn) == 2)
        result = classify(conn, 2)
        status = {t["ref"]: t["status"] for t in result["training"]}
        check("v2 T001 仍隔离", status["T001"] == "quarantined", str(status))
        check("v2 T002 转合格", status["T002"] == "qualified", str(status))
        check("v2 T003 仍隔离（105 共用）", status["T003"] == "quarantined", str(status))
        check("v2 T004 转合格", status["T004"] == "qualified", str(status))
        check("v2 T005 仍随期暂停（暂停优先于隔离判定）",
              status["T005"] == "paused", str(status))
        check("v2 T006 保持合格", status["T006"] == "qualified", str(status))
        check("v2 1936-02 仍暂停", result["issues"]["1936-02"]["status"] == "paused")

    r = client.get("/download/qualified.csv")
    text = body(r)
    check("v2 下载头版本号=2", r.headers.get("X-Mapping-Version") == "2")
    check("v2 下载含 T002", "T002" in text)
    check("v2 下载含 T004", "T004" in text)
    check("v2 下载含 T006", "T006" in text)
    check("v2 下载不含隔离项 T001", "T001" not in text)
    check("v2 下载不含隔离项 T003", "T003" not in text)
    check("v2 下载不含暂停期 T005", "T005" not in text)

    print("== 6. 冲突对照表 v3：整表退回，继续按 v2 供数 ==")
    r = upload(client, "/mapping/upload", sample("sample_mapping_v3_conflict.csv"))
    html = body(r)
    check("冲突被退回并说明冲突页", "对照表已退回" in html and "第 3 页" in html)
    with app.app_context():
        from app.db import get_db
        from app.logic import get_active_version_id
        conn = get_db()
        check("退回后生效版本仍是 2", get_active_version_id(conn) == 2)
        row = conn.execute(
            "SELECT status, reject_reason FROM mapping_versions WHERE id = 3").fetchone()
        check("版本 #3 留痕为 rejected", row["status"] == "rejected" and "103" in row["reject_reason"])
    r = client.get("/download/qualified.csv")
    check("退回后下载仍按 v2", r.headers.get("X-Mapping-Version") == "2" and "T002" in body(r))

    print("== 7. 慢下载期间换表：本次下载固定旧版 ==")
    # 当前生效 v2；发起一个慢下载（v2 合格行 T002、T004，每行 0.2s）
    gen_resp = {}

    def slow_download():
        gen_resp["resp"] = client.get("/download/qualified.csv?slow=1")
        gen_resp["text"] = body(gen_resp["resp"])

    t = threading.Thread(target=slow_download)
    t.start()
    time.sleep(0.3)  # 等下载开始并产出 BOM/表头
    # 下载进行中换回 v1
    r = upload(client, "/mapping/upload", sample("sample_mapping_v1.csv"), note="下载中换表")
    check("下载进行中换表成功", "新生效版本 #4" in body(r))
    t.join(timeout=10)
    check("慢下载完成", "text" in gen_resp)
    check("慢下载响应头固定为发起时版本 v2(#2)",
          gen_resp["resp"].headers.get("X-Mapping-Version") == "2",
          gen_resp["resp"].headers.get("X-Mapping-Version"))
    check("慢下载内容仍是 v2 结果（含 T002/T004）",
          "T002" in gen_resp["text"] and "T004" in gen_resp["text"])
    r = client.get("/download/qualified.csv")
    check("换表后新下载使用新版 #4", r.headers.get("X-Mapping-Version") == "4")
    check("新下载按 v1 仅含 T006", "T006" in body(r) and "T002" not in body(r))

    print("== 8. 清单整表替换与英文表头兼容 ==")
    en_training = "ref,issue,edition,start_page,end_page\nTX1,1936-01,甲编,7,7\n"
    r = upload(client, "/upload/training", en_training)
    check("英文表头清单可上传并整表替换", "已整表替换，共 1 条" in body(r))
    html = body(client.get("/"))
    # 训练表只剩 TX1（T006 是训练表独有编号，版本说明里不会出现）
    check("旧训练摘录已被替换", "TX1" in html and "T006" not in html)
    # 恢复样例数据，保证页面演示可用
    client.post("/samples/load", follow_redirects=True)

    print("== 9. 迁移样例载入与成功场景试算 ==")
    r = client.post("/samples/migration/sample_eval_migration_ok.csv",
                    follow_redirects=True)
    check("迁移成功场景样例载入", "迁移样例已载入" in body(r))
    with app.app_context():
        from app.db import get_db
        from app.logic import get_active_version_id
        conn = get_db()
        vid = get_active_version_id(conn)
        check("迁移对照成为新生效版本", vid is not None and vid >= 5)
        # 载入前甲编 4 条、丙编 1 条（同题号 E104）
        n_jia = conn.execute(
            "SELECT COUNT(*) c FROM entries WHERE kind='eval' AND issue='1936-01' "
            "AND edition='甲编'").fetchone()["c"]
        n_bing = conn.execute(
            "SELECT COUNT(*) c FROM entries WHERE kind='eval' AND issue='1936-01' "
            "AND edition='丙编'").fetchone()["c"]
        check("样例：甲编 4 条、丙编 1 条", n_jia == 4 and n_bing == 1,
              "%d/%d" % (n_jia, n_bing))

    r = client.post("/migration/preview", data={
        "issue": "1936-01", "src_edition": "甲编", "dst_edition": "丙编",
    }, follow_redirects=False)
    check("试算返回预览页（不跳转）", r.status_code == 200)
    html = body(r)
    check("预览含确认提交表单", "/migration/commit" in html)
    check("E104 走同题号合并保留", "同题号合并保留" in html and "E104" in html)
    check("E101 走迁入", "E101" in html)
    # 底本页序列展示（E102 甲2-3 -> 102、102，重复页照算）
    check("重复页序列逐位展示 102、102", html.count("102") >= 2)
    # E103 底本 105 在丙编有两段（丙5 与 丙9），取起页最小 -> 丙 5–5
    check("多段命中取起页最小（E103 -> 丙 5–5）",
          ("E103" in html and "5–5" in html))

    with app.app_context():
        from app.db import get_db
        from app.logic import plan_migration, get_active_version_id
        conn = get_db()
        vid = get_active_version_id(conn)
        plan = plan_migration(conn, vid, "1936-01", "甲编", "丙编")
        check("试算整体可迁入", plan["ok"] is True, str(plan["errors"]))
        by_ref = {a["ref"]: a for a in plan["actions"]}
        check("E101 迁入丙 1–2", by_ref["E101"]["kind"] == "move"
              and (by_ref["E101"]["dst_start"], by_ref["E101"]["dst_end"]) == (1, 2),
              str(by_ref["E101"]))
        check("E102 重复底本页序列 [102,102] 命中丙 2–3",
              by_ref["E102"]["base_seq"] == [102, 102]
              and (by_ref["E102"]["dst_start"], by_ref["E102"]["dst_end"]) == (2, 3),
              str(by_ref["E102"]))
        check("E103 两段取最小起页 5",
              by_ref["E103"]["dst_start"] == 5, str(by_ref["E103"]))
        check("E104 同题号同序列=merge 且保留目标页 6–6",
              by_ref["E104"]["kind"] == "merge"
              and (by_ref["E104"]["dst_start"], by_ref["E104"]["dst_end"]) == (6, 6),
              str(by_ref["E104"]))
        fingerprint_ok = plan["fingerprint"]

    print("== 10. 提交成功：撤下原版引文、写入目标版、留痕 ==")
    r = client.post("/migration/commit", data={
        "issue": "1936-01", "src_edition": "甲编", "dst_edition": "丙编",
        "mapping_version": str(vid), "fingerprint": fingerprint_ok,
    }, follow_redirects=True)
    check("提交成功提示", "迁移成功" in body(r))
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        n_jia = conn.execute(
            "SELECT COUNT(*) c FROM entries WHERE kind='eval' AND issue='1936-01' "
            "AND edition='甲编'").fetchone()["c"]
        bing = conn.execute(
            "SELECT ref, page_start, page_end FROM entries "
            "WHERE kind='eval' AND issue='1936-01' AND edition='丙编' ORDER BY ref"
        ).fetchall()
        check("原影印版（甲编）引文已撤下", n_jia == 0, str(n_jia))
        check("目标版 4 条且页段正确",
              [(r["ref"], r["page_start"], r["page_end"]) for r in bing] ==
              [("E101", 1, 2), ("E102", 2, 3), ("E103", 5, 5), ("E104", 6, 6)],
              str([tuple(r) for r in bing]))
        # E104 仍是原目标条目（未被重复插入）
        check("E104 未重复写入",
              conn.execute("SELECT COUNT(*) c FROM entries WHERE ref='E104'")
              .fetchone()["c"] == 1)
        batch = conn.execute(
            "SELECT * FROM migration_batches ORDER BY id DESC LIMIT 1").fetchone()
        check("迁移批次留痕为 applied", batch["status"] == "applied"
              and batch["src_edition"] == "甲编" and batch["dst_edition"] == "丙编")
        # 训练摘录仍在，且继续按底本页筛查（classify 可正常运行）
        from app.logic import classify, get_active_version_id
        result = classify(conn, get_active_version_id(conn))
        check("迁移后训练摘录筛查照常运行",
              len(result["training"]) >= 1 and all(
                  t["status"] in ("qualified", "quarantined", "pending", "paused")
                  for t in result["training"]))

    print("== 11. 冲突场景：缺对照 / 无等价区间 / 同题序列不同，整批退回 ==")
    r = client.post("/samples/migration/sample_eval_migration_conflict.csv",
                    follow_redirects=True)
    check("冲突场景样例载入", "迁移样例已载入" in body(r))
    with app.app_context():
        from app.db import get_db
        from app.logic import plan_migration, get_active_version_id
        conn = get_db()
        vid = get_active_version_id(conn)
        plan = plan_migration(conn, vid, "1936-01", "甲编", "丙编")
        check("冲突场景试算判定不可迁入", plan["ok"] is False)
        err_refs = {e["ref"] for e in plan["errors"]}
        check("退回涉及 E201/E203/E204", {"E201", "E203", "E204"} <= err_refs,
              str(err_refs))
        reasons = {e["ref"]: e["reason"] for e in plan["errors"]}
        check("E201 缺对照", "缺对照" in reasons["E201"], reasons["E201"])
        check("E203 同题号序列不同", "序列不同" in reasons["E203"], reasons["E203"])
        check("E204 找不到等价区间", "找不到" in reasons["E204"], reasons["E204"])
        check("可迁入条目 E202/E205 仍给出试算",
              {a["ref"] for a in plan["actions"]} == {"E202", "E205"})

    r = client.post("/migration/preview", data={
        "issue": "1936-01", "src_edition": "甲编", "dst_edition": "丙编",
    })
    html = body(r)
    check("预览页列出全部退回题号",
          all(x in html for x in ("E201", "E203", "E204")) and "整批退回" in html)
    check("退回预览无确认提交按钮", "/migration/commit" not in html)
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        before = conn.execute(
            "SELECT ref, edition, page_start FROM entries "
            "WHERE kind='eval' ORDER BY ref, edition").fetchall()
        n_batch = conn.execute(
            "SELECT COUNT(*) c FROM migration_batches WHERE status='rejected'"
        ).fetchone()["c"]
    check("退回批次已留痕", n_batch >= 1, str(n_batch))
    # 整批退回后清单原样（含本来就能迁的 E202/E205 也不动）
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        after = conn.execute(
            "SELECT ref, edition, page_start FROM entries "
            "WHERE kind='eval' ORDER BY ref, edition").fetchall()
        check("退回后清单原样保留",
              [tuple(x) for x in before] == [tuple(x) for x in after])
        n_jia = conn.execute(
            "SELECT COUNT(*) c FROM entries WHERE kind='eval' AND edition='甲编'"
        ).fetchone()["c"]
        check("甲编引文一条未少（5 条）", n_jia == 5, str(n_jia))

    print("== 12. 提交前换表：版本号变化 -> 拒绝并保留清单 ==")
    # 重新载入成功场景，拿到一份可提交的计划
    client.post("/samples/migration/sample_eval_migration_ok.csv",
                follow_redirects=True)
    with app.app_context():
        from app.db import get_db
        from app.logic import plan_migration, get_active_version_id
        conn = get_db()
        vid = get_active_version_id(conn)
        plan = plan_migration(conn, vid, "1936-01", "甲编", "丙编")
        fingerprint_ok = plan["fingerprint"]
    # 提交前先换表（v1 成为新生效版本）
    upload(client, "/mapping/upload", sample("sample_mapping_v1.csv"),
           note="提交前换表")
    with app.app_context():
        from app.db import get_db
        from app.logic import get_active_version_id
        new_vid = get_active_version_id(get_db())
    check("换表后生效版本变化", new_vid != vid)
    r = client.post("/migration/commit", data={
        "issue": "1936-01", "src_edition": "甲编", "dst_edition": "丙编",
        "mapping_version": str(vid), "fingerprint": fingerprint_ok,
    }, follow_redirects=True)
    check("换表后提交被拒绝并提示重试", "请重试迁移" in body(r)
          and "对照" in body(r))
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        n_jia = conn.execute(
            "SELECT COUNT(*) c FROM entries WHERE kind='eval' AND edition='甲编'"
        ).fetchone()["c"]
        check("拒绝后甲编引文保留（4 条）", n_jia == 4, str(n_jia))

    print("== 13. 提交前两版引文变动：指纹变化 -> 拒绝并保留清单 ==")
    # 恢复迁移对照并重新试算
    client.post("/samples/migration/sample_eval_migration_ok.csv",
                follow_redirects=True)
    with app.app_context():
        from app.db import get_db
        from app.logic import plan_migration, get_active_version_id
        conn = get_db()
        vid = get_active_version_id(conn)
        plan = plan_migration(conn, vid, "1936-01", "甲编", "丙编")
        fingerprint_ok = plan["fingerprint"]
    # 试算后、提交前替换评测引文（模拟他人改表）
    upload(client, "/upload/eval",
           "编号,报期,影印版,起始页,终止页\nE999,1936-01,甲编,1,1\n")
    r = client.post("/migration/commit", data={
        "issue": "1936-01", "src_edition": "甲编", "dst_edition": "丙编",
        "mapping_version": str(vid), "fingerprint": fingerprint_ok,
    }, follow_redirects=True)
    check("引文变动后提交被拒绝并提示重试", "请重试迁移" in body(r)
          and "引文" in body(r))
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        refs = [r["ref"] for r in conn.execute(
            "SELECT ref FROM entries WHERE kind='eval' ORDER BY ref").fetchall()]
        check("拒绝后清单为换入的新表（E999），未被迁移覆盖",
              refs == ["E999"], str(refs))

    print("== 14. 参数校验与边界 ==")
    client.post("/samples/migration/sample_eval_migration_ok.csv",
                follow_redirects=True)
    r = client.post("/migration/preview", data={
        "issue": "1936-01", "src_edition": "甲编", "dst_edition": "甲编",
    }, follow_redirects=True)
    check("原/目标影印版相同被拒绝", "不能相同" in body(r))
    # 乙编在 1936-01 期下没有对照页 -> 全部找不到等价区间，整批退回
    r = client.post("/migration/preview", data={
        "issue": "1936-01", "src_edition": "甲编", "dst_edition": "乙编",
    })
    check("目标版无可用页段时整批退回", "整批退回" in body(r)
          and "找不到" in body(r))
    # 原影印版本身没有引文 -> 参数级报错，不生成批次
    r = client.post("/migration/preview", data={
        "issue": "1936-01", "src_edition": "乙编", "dst_edition": "丙编",
    }, follow_redirects=True)
    check("原版无引文时报错", "没有评测引文" in body(r))
    r = client.post("/migration/preview", data={
        "issue": "", "src_edition": "", "dst_edition": "",
    }, follow_redirects=True)
    check("缺参数被拒绝", "请选择报期" in body(r))
    html = body(client.get("/"))
    check("看板出现迁移入口与批次表", "评测引文影印版迁移" in html
          and "迁移试算" in html)
    check("看板含迁移样例按钮", "迁移演示样例" in html)
    # 恢复标准样例，页面打开即原有演示态
    client.post("/samples/load", follow_redirects=True)

    print("\n结果：%d 通过，%d 失败" % (PASS, FAIL))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
