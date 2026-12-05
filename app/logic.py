"""核心业务逻辑：CSV 解析、换表、隔离分类、合格摘录查询、影印版引文迁移。"""
import csv
import hashlib
import io
import json
from datetime import datetime

# 清单字段（标准名 -> 可接受的中文/英文表头）
LIST_FIELDS = {
    "ref": ("编号", "ref", "id", "题号", "摘录编号"),
    "issue": ("报期", "issue", "newspaper_issue"),
    "edition": ("影印版", "edition", "facsimile"),
    "page_start": ("起始页", "起止页起", "start_page", "page_start", "from"),
    "page_end": ("终止页", "起止页止", "end_page", "page_end", "to"),
}

# 对照表字段
MAPPING_FIELDS = {
    "issue": ("报期", "issue", "newspaper_issue"),
    "edition": ("影印版", "edition", "facsimile"),
    "facs_page": ("影印页", "facsimile_page", "facs_page", "facs"),
    "base_page": ("底本页", "馆藏底本页", "base_page", "base"),
}


class UploadError(Exception):
    """上传内容不合法（表头缺失、行错误、空文件等）。"""


def decode_bytes(raw):
    """优先 UTF-8（含 BOM），失败再尝试 GBK。"""
    if raw is None:
        return ""
    for enc in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _build_header_map(fieldnames, spec):
    """把实际表头映射到标准字段名，返回 {标准名: 实际列名}。"""
    if not fieldnames:
        raise UploadError("CSV 缺少表头行")
    normalized = {(c or "").strip(): c for c in fieldnames}
    header_map = {}
    missing = []
    for std, aliases in spec.items():
        found = None
        for alias in aliases:
            if alias in normalized:
                found = normalized[alias]
                break
        if found is None:
            missing.append(spec[std][0])
        else:
            header_map[std] = found
    if missing:
        raise UploadError("CSV 缺少必需列：%s" % "、".join(missing))
    return header_map


def _parse_page(value, line_no, label):
    text = (value or "").strip()
    if not text:
        raise UploadError("第 %d 行%s为空" % (line_no, label))
    try:
        num = int(text)
    except ValueError:
        raise UploadError("第 %d 行%s不是整数：%r" % (line_no, label, text))
    if num <= 0:
        raise UploadError("第 %d 行%s必须为正整数：%r" % (line_no, label, text))
    return num


def parse_list_csv(raw):
    """解析训练摘录 / 评测引文清单。

    返回 list[dict(ref, issue, edition, page_start, page_end)]。
    """
    text = decode_bytes(raw)
    reader = csv.DictReader(io.StringIO(text))
    header_map = _build_header_map(reader.fieldnames, LIST_FIELDS)
    rows = []
    seen = set()
    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values() if v):
            continue  # 跳过空行
        ref = (row.get(header_map["ref"]) or "").strip()
        issue = (row.get(header_map["issue"]) or "").strip()
        edition = (row.get(header_map["edition"]) or "").strip()
        if not ref:
            raise UploadError("第 %d 行编号为空" % line_no)
        if not issue:
            raise UploadError("第 %d 行报期为空（编号 %s）" % (line_no, ref))
        if not edition:
            raise UploadError("第 %d 行影印版为空（编号 %s）" % (line_no, ref))
        page_start = _parse_page(row.get(header_map["page_start"]), line_no, "起始页")
        page_end = _parse_page(row.get(header_map["page_end"]), line_no, "终止页")
        if page_start > page_end:
            raise UploadError(
                "第 %d 行起始页 %d 大于终止页 %d（编号 %s）"
                % (line_no, page_start, page_end, ref)
            )
        key = (ref, issue, edition)
        if key in seen:
            raise UploadError("第 %d 行编号重复：%s（同报期同影印版）" % (line_no, ref))
        seen.add(key)
        rows.append(
            dict(
                ref=ref,
                issue=issue,
                edition=edition,
                page_start=page_start,
                page_end=page_end,
            )
        )
    if not rows:
        raise UploadError("CSV 没有任何数据行")
    return rows


def parse_mapping_csv(raw):
    """解析页码对照表。

    返回 list[dict(issue, edition, facs_page, base_page)]。
    """
    text = decode_bytes(raw)
    reader = csv.DictReader(io.StringIO(text))
    header_map = _build_header_map(reader.fieldnames, MAPPING_FIELDS)
    rows = []
    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values() if v):
            continue
        issue = (row.get(header_map["issue"]) or "").strip()
        edition = (row.get(header_map["edition"]) or "").strip()
        if not issue:
            raise UploadError("第 %d 行报期为空" % line_no)
        if not edition:
            raise UploadError("第 %d 行影印版为空" % line_no)
        facs_page = _parse_page(row.get(header_map["facs_page"]), line_no, "影印页")
        base_page = _parse_page(row.get(header_map["base_page"]), line_no, "底本页")
        # 注意：文件内允许同一影印页重复出现，是否冲突（同页对应不同底本页）
        # 由 swap_mapping 在事务内统一判定，冲突时整表退回。
        rows.append(
            dict(
                issue=issue,
                edition=edition,
                facs_page=facs_page,
                base_page=base_page,
            )
        )
    if not rows:
        raise UploadError("对照表没有任何数据行")
    return rows


def replace_entries(conn, kind, rows):
    """整表替换训练摘录或评测引文（在调用方事务内执行）。"""
    if kind not in ("training", "eval"):
        raise ValueError("kind must be training or eval")
    conn.execute("DELETE FROM entries WHERE kind = ?", (kind,))
    conn.executemany(
        """
        INSERT INTO entries (ref, kind, issue, edition, page_start, page_end)
        VALUES (:ref, :kind, :issue, :edition, :page_start, :page_end)
        """,
        [dict(kind=kind, **r) for r in rows],
    )


def swap_mapping(conn, rows, note=""):
    """整表更换页码对照。

    - 同一 (报期, 影印版, 影印页) 对应多个不同底本页 -> 整表退回，
      记录为 rejected 版本，当前生效版本保持不变。
    - 成功 -> 新写入一个 active 版本并返回 (version_id, None)。
    - 冲突 -> 返回 (None, reject_reason)。
    """
    # 冲突检测：同影印页 -> 不同底本页
    facs_to_bases = {}
    for r in rows:
        key = (r["issue"], r["edition"], r["facs_page"])
        facs_to_bases.setdefault(key, set()).add(r["base_page"])
    conflicts = {k: sorted(v) for k, v in facs_to_bases.items() if len(v) > 1}
    # with conn: 在已有事务中为保存点，在自动提交模式下开启新事务，两种调用都兼容。
    with conn:
        if conflicts:
            reason_parts = [
                "%s / %s 影印第 %d 页同时对应底本第 %s 页"
                % (issue, edition, facs, "、".join(str(p) for p in bases))
                for (issue, edition, facs), bases in sorted(conflicts.items())
            ]
            reason = "；".join(reason_parts)
            cur = conn.execute(
                """
                INSERT INTO mapping_versions (created_at, status, note, reject_reason)
                VALUES (?, 'rejected', ?, ?)
                """,
                (datetime.now().isoformat(timespec="seconds"), note, reason),
            )
            rejected_id = cur.lastrowid
            conn.executemany(
                """
                INSERT INTO mapping_entries (version_id, issue, edition, facs_page, base_page)
                VALUES (:version_id, :issue, :edition, :facs_page, :base_page)
                """,
                [dict(version_id=rejected_id, **r) for r in rows],
            )
            return None, reason

        cur = conn.execute(
            """
            INSERT INTO mapping_versions (created_at, status, note, reject_reason)
            VALUES (?, 'active', ?, '')
            """,
            (datetime.now().isoformat(timespec="seconds"), note),
        )
        version_id = cur.lastrowid
        conn.executemany(
            """
            INSERT INTO mapping_entries (version_id, issue, edition, facs_page, base_page)
            VALUES (:version_id, :issue, :edition, :facs_page, :base_page)
            """,
            [dict(version_id=version_id, **r) for r in rows],
        )
    return version_id, None


def get_active_version_id(conn):
    row = conn.execute(
        "SELECT id FROM mapping_versions WHERE status = 'active' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["id"] if row else None


def _page_range(start, end):
    return range(start, end + 1)


def classify(conn, version_id):
    """按指定对照版本计算所有训练摘录的处置结果。

    返回 dict:
      issues:   {issue: {'status': 'active'|'paused', 'reason': str}}
      training: list[dict(entry 行 + status + eval_refs + missing_pages)]
      eval:     list[dict(entry 行 + missing_pages)]
    状态：quarantined（隔离）/ pending（待核）/ qualified（合格）/
          paused（该期暂停供数）
    """
    entries = conn.execute(
        "SELECT * FROM entries ORDER BY kind DESC, issue, ref"
    ).fetchall()
    mapping_rows = conn.execute(
        "SELECT issue, edition, facs_page, base_page FROM mapping_entries "
        "WHERE version_id = ?",
        (version_id,),
    ).fetchall() if version_id else []

    # (issue, edition, facs_page) -> base_page
    facs_lookup = {
        (r["issue"], r["edition"], r["facs_page"]): r["base_page"] for r in mapping_rows
    }

    def base_pages_for(entry):
        """返回 (底本页集合, 缺对照的影印页列表)。"""
        bases, missing = set(), []
        for p in _page_range(entry["page_start"], entry["page_end"]):
            base = facs_lookup.get((entry["issue"], entry["edition"], p))
            if base is None:
                missing.append(p)
            else:
                bases.add(base)
        return bases, missing

    eval_rows = [e for e in entries if e["kind"] == "eval"]
    training_rows = [e for e in entries if e["kind"] == "training"]

    # 每期评测引文的底本页并集与缺页情况
    issue_eval_bases, issue_eval_missing = {}, {}
    issue_eval_detail = {}
    for e in eval_rows:
        bases, missing = base_pages_for(e)
        issue_eval_bases.setdefault(e["issue"], set()).update(bases)
        issue_eval_missing.setdefault(e["issue"], set()).update(missing)
        issue_eval_detail.setdefault(e["issue"], []).append(dict(e, missing_pages=missing))

    issues = {}
    all_issues = sorted({e["issue"] for e in entries})
    for issue in all_issues:
        missing = sorted(issue_eval_missing.get(issue, set()))
        if missing:
            issues[issue] = dict(
                status="paused",
                reason="评测引文 %s 缺对照影印页：%s"
                % (
                    "、".join(d["ref"] for d in issue_eval_detail.get(issue, [])
                              if d["missing_pages"]),
                    "、".join(str(p) for p in missing),
                ),
            )
        else:
            issues[issue] = dict(status="active", reason="")

    eval_out = []
    for e in eval_rows:
        _, missing = base_pages_for(e)
        eval_out.append(dict(e, missing_pages=missing))

    training_out = []
    for t in training_rows:
        issue_status = issues.get(t["issue"], dict(status="active"))["status"]
        bases, missing = base_pages_for(t)
        shared = []
        if not missing:
            eval_set = issue_eval_bases.get(t["issue"], set())
            if bases & eval_set:
                shared = sorted(
                    e["ref"]
                    for e in eval_rows
                    if e["issue"] == t["issue"]
                    and base_pages_for(e)[0] & bases
                )
        if issue_status == "paused":
            status = "paused"
        elif missing:
            status = "pending"
        elif shared:
            status = "quarantined"
        else:
            status = "qualified"
        training_out.append(
            dict(
                t,
                status=status,
                eval_refs=shared,
                missing_pages=missing,
                base_pages=sorted(bases),
            )
        )

    return dict(issues=issues, training=training_out, eval=eval_out)


def qualified_refs(conn, version_id):
    """供下载：仅合格摘录（暂停期不供数，缺对照待核、共用底本页隔离均排除）。

    返回 list[sqlite3.Row]，在调用处立即物化为列表，保证整次下载固定在同一版。
    """
    result = classify(conn, version_id)
    return [t for t in result["training"] if t["status"] == "qualified"]


# ---------------------------------------------------------------------------
# 影印版引文迁移：把某报期原影印版的评测引文，按底本页序列等价迁入目标影印版
# ---------------------------------------------------------------------------

class MigrationError(Exception):
    """迁移参数本身不合法（同源/目标影印版、无引文等），不构成可留痕的批次。"""


def _mapping_lookup(conn, version_id):
    """生效对照表 -> {(issue, edition, facs_page): base_page}。"""
    rows = conn.execute(
        "SELECT issue, edition, facs_page, base_page FROM mapping_entries "
        "WHERE version_id = ?",
        (version_id,),
    ).fetchall() if version_id else []
    return {
        (r["issue"], r["edition"], r["facs_page"]): r["base_page"] for r in rows
    }


def base_sequence(entry, issue, edition, lookup):
    """把一条引文的逐页影印页翻成底本页序列（重复页照算，保持顺序）。

    返回 (base_seq, missing_facs_pages)。
    """
    seq, missing = [], []
    for facs in _page_range(entry["page_start"], entry["page_end"]):
        base = lookup.get((issue, edition, facs))
        if base is None:
            missing.append(facs)
        else:
            seq.append(base)
    return seq, missing


def _find_equivalent_segments(dst_pages, wanted):
    """在目标版 (facs_page -> base_page) 中找底本页序列与 wanted 完全一致的
    全部连续影印页段。

    目标版一段连续影印页 [a..b] 逐页翻回底本页的序列必须与 wanted 逐位相同
    （重复页照算）。返回 [(段起页, 段止页), ...]，按起页升序。
    """
    if not dst_pages or not wanted:
        return []
    ordered = sorted(dst_pages.items())  # [(facs_page, base_page), ...] 按页升序
    n = len(wanted)
    segments = []
    for i in range(0, len(ordered) - n + 1):
        window = ordered[i:i + n]
        # 必须是连续影印页（页码相邻），且逐页底本序列完全一致
        if all(window[j + 1][0] == window[j][0] + 1 for j in range(n - 1)) and \
                [base for _, base in window] == wanted:
            segments.append((window[0][0], window[-1][0]))
    return segments


def plan_migration(conn, version_id, issue, src_edition, dst_edition):
    """试算一次影印版迁移，不落库、不改清单。

    规则：
      1. 原引文任一影印页在当前对照表缺底本页 -> 缺对照退回；
      2. 目标版已有同题号时，底本页序列必须完全相同（相同则保留目标版那条），
         序列不同 -> 整批退回；
      3. 其余引文在目标版找底本页序列完全一致的连续页段，找不到 -> 整批退回，
         找到多段 -> 取起页最小的一段；
      4. 任意一条触发退回，整批不生效，errors 给出全部涉及题号与原因。

    返回 dict:
      ok, mapping_version, issue, src_edition, dst_edition,
      actions: [{ref, kind: merge|move, src_start, src_end, base_seq,
                 dst_start, dst_end, same_ref_in_dst}],
      errors:  [{ref, reason}],
      fingerprints 供提交时并发校验。
    """
    if src_edition == dst_edition:
        raise MigrationError("原影印版与目标影印版不能相同")
    lookup = _mapping_lookup(conn, version_id)

    src_rows = conn.execute(
        "SELECT * FROM entries WHERE kind = 'eval' AND issue = ? AND edition = ? "
        "ORDER BY ref",
        (issue, src_edition),
    ).fetchall()
    if not src_rows:
        raise MigrationError("报期 %s 的影印版「%s」下没有评测引文" % (issue, src_edition))
    dst_rows = conn.execute(
        "SELECT * FROM entries WHERE kind = 'eval' AND issue = ? AND edition = ? "
        "ORDER BY ref",
        (issue, dst_edition),
    ).fetchall()
    dst_by_ref = {r["ref"]: r for r in dst_rows}

    # 目标版该报期的影印页 -> 底本页（仅保留生效对照中存在的页）
    dst_pages = {
        facs: base
        for (iss, ed, facs), base in lookup.items()
        if iss == issue and ed == dst_edition
    }

    actions, errors = [], []
    for entry in src_rows:
        ref = entry["ref"]
        base_seq, missing = base_sequence(entry, issue, src_edition, lookup)
        if missing:
            errors.append(dict(
                ref=ref,
                reason="缺对照：原影印版「%s」影印页 %s 在生效对照（#%s）中无底本页"
                % (src_edition, "、".join(str(p) for p in missing), version_id),
            ))
            continue

        if ref in dst_by_ref:
            dst_entry = dst_by_ref[ref]
            dst_seq, dst_missing = base_sequence(
                dst_entry, issue, dst_edition, lookup
            )
            if dst_missing or dst_seq != base_seq:
                errors.append(dict(
                    ref=ref,
                    reason="同题号「%s」在目标影印版已存在，但底本页序列不同"
                    "（原：%s；目标：%s）"
                    % (ref, "、".join(map(str, base_seq)),
                       "、".join(map(str, dst_seq)) if not dst_missing
                       else "目标引文缺对照页 " + "、".join(map(str, dst_missing))),
                ))
                continue
            actions.append(dict(
                ref=ref, kind="merge",
                src_start=entry["page_start"], src_end=entry["page_end"],
                dst_start=dst_entry["page_start"], dst_end=dst_entry["page_end"],
                base_seq=base_seq, same_ref_in_dst=True,
            ))
            continue

        segments = _find_equivalent_segments(dst_pages, base_seq)
        if not segments:
            errors.append(dict(
                ref=ref,
                reason="目标影印版「%s」找不到底本页序列等价的连续页段（需序列：%s）"
                % (dst_edition, "、".join(map(str, base_seq))),
            ))
            continue
        dst_start, dst_end = segments[0]  # 已按起页升序，取起页最小
        actions.append(dict(
            ref=ref, kind="move",
            src_start=entry["page_start"], src_end=entry["page_end"],
            dst_start=dst_start, dst_end=dst_end,
            base_seq=base_seq, same_ref_in_dst=False,
        ))

    return dict(
        ok=not errors,
        mapping_version=version_id,
        issue=issue,
        src_edition=src_edition,
        dst_edition=dst_edition,
        actions=actions,
        errors=errors,
        fingerprint=eval_fingerprint(conn, issue, src_edition, dst_edition),
    )


def eval_fingerprint(conn, issue, src_edition, dst_edition):
    """两版评测引文当前内容的指纹；提交时重算比对，变了就要求重试。"""
    rows = conn.execute(
        "SELECT ref, edition, page_start, page_end FROM entries "
        "WHERE kind = 'eval' AND issue = ? AND edition IN (?, ?) "
        "ORDER BY ref, edition",
        (issue, src_edition, dst_edition),
    ).fetchall()
    payload = json.dumps(
        [[r["ref"], r["edition"], r["page_start"], r["page_end"]] for r in rows],
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def record_migration_batch(conn, plan, status, reject_reason="", note=""):
    """留痕一次迁移批次（applied / rejected / stale），返回批次号。"""
    cur = conn.execute(
        """
        INSERT INTO migration_batches
            (created_at, issue, src_edition, dst_edition, status,
             mapping_version, note, reject_reason, plan_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now().isoformat(timespec="seconds"),
            plan["issue"], plan["src_edition"], plan["dst_edition"], status,
            plan["mapping_version"], note, reject_reason,
            json.dumps(plan["actions"], ensure_ascii=False),
        ),
    )
    return cur.lastrowid


def apply_migration(conn, plan):
    """在调用方事务内执行迁移：删除原影印版引文，写入/保留目标影印版引文。

    调用前必须已用 eval_fingerprint 与生效版本号完成并发校验。
    返回迁入后目标版新增的引文条数（merge 类不计）。
    """
    issue, src, dst = plan["issue"], plan["src_edition"], plan["dst_edition"]
    conn.execute(
        "DELETE FROM entries WHERE kind = 'eval' AND issue = ? AND edition = ?",
        (issue, src),
    )
    inserted = 0
    for act in plan["actions"]:
        if act["kind"] == "merge":
            continue  # 同题号同序列：原样保留目标版那条
        conn.execute(
            """
            INSERT INTO entries (ref, kind, issue, edition, page_start, page_end)
            VALUES (?, 'eval', ?, ?, ?, ?)
            """,
            (act["ref"], issue, dst, act["dst_start"], act["dst_end"]),
        )
        inserted += 1
    return inserted
