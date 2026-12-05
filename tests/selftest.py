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

    print("\n结果：%d 通过，%d 失败" % (PASS, FAIL))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
