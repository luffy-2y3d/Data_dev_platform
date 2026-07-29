#!/usr/bin/env python3
"""标签跑数 SQL 静态检查器(只解析、绝不执行)。

Ported from dayu_AI_dev_label/dayu-sql-reviewer. 用 sqlglot(mysql dialect)解析 OB 跑数 SQL,
机械 flag 已知生产反模式,产出 finding 清单。已知坑:`DELETE /*+ */ FROM` 在 mysql dialect 下
解析失败,故先按 `;` 切句再逐句解析——一句坏的不影响其余句的 AST 检查;文本类检查直接看原文。

Library entry point: ``review_sql(sql, config=None) -> list[dict]``.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path

logging.getLogger("sqlglot").setLevel(logging.ERROR)
warnings.filterwarnings("ignore", message=".*unsupported syntax.*Falling back.*")

DEFAULT_CONFIG = {
    "large_tables": [
        "dwd_base.t_sipo_patent_copyright",
        "dwd_base.t_sipo_patent_info",
    ],
    "patent_copyright_table": "dwd_base.t_sipo_patent_copyright",
    "patent_copyright_current_owner_role": "当前专利权人",
    "temp_schema": "x_process_tmp",
    "result_table_pattern": "tmp_t_label_value_week_inc",
    "groupby_dedup_threshold": 3,
    "v_date_param": "${v_date}",
}

RULES = [
    {"id": "misleading-gp-head", "severity": "info",
     "summary": "文件头 -- GP sql 误导(OB 引擎),建议删除", "ref": "R-LESSON2"},
    {"id": "missing-partition-key-60", "severity": "error",
     "summary": "x_process_tmp 建表缺 PARTITION BY KEY(<pk>) PARTITIONS 60", "ref": "R-SPEC1"},
    {"id": "non-idempotent-temp", "severity": "error",
     "summary": "x_process_tmp 建表前无 DROP TABLE IF EXISTS(非幂等)", "ref": "R-SPEC4"},
    {"id": "billion-row-correlated-subquery", "severity": "error",
     "summary": "对亿级大表做相关 EXISTS/IN(SELECT) 过滤;应小维表落盘 hash join", "ref": "R-OB1"},
    {"id": "numeric-join-cast", "severity": "warn",
     "summary": "JOIN/WHERE 双侧 CAST(... AS CHAR) 关联;类型一致应直接 =", "ref": "R-OB5"},
    {"id": "patent-copyright-current-owner", "severity": "error",
     "summary": "读取专利权人表时缺 role='当前专利权人' 范围条件", "ref": "R-SPEC7"},
    {"id": "groupby-multicol-dedup", "severity": "warn",
     "summary": "GROUP BY 多列疑似去重;应 INSERT IGNORE+主键 或 SELECT DISTINCT", "ref": "R-OB2"},
    {"id": "missing-parallel-hint", "severity": "info",
     "summary": "大 INSERT/DELETE 缺 ENABLE_PARALLEL_DML / PARALLEL hint", "ref": "R-SPEC3"},
    {"id": "result-table-missing-index", "severity": "warn",
     "summary": "结果表缺 INDEX idx_label_id(label_id)", "ref": "R-SPEC2"},
    {"id": "delete-hint-position", "severity": "error",
     "summary": "DELETE /*+ */ FROM 位置错(应 DELETE FROM t /*+ */,sqlglot 无法解析)", "ref": "R-LESSON1"},
    {"id": "hardcoded-date-not-vdate", "severity": "warn",
     "summary": "WHERE 出现硬编码日期字面量;应参数化 ${v_date}", "ref": "R-SPEC6"},
]

_SEVERITY = {r["id"]: r["severity"] for r in RULES}

CREATE_RE = re.compile(r"create\s+table\s+(?:if\s+not\s+exists\s+)?([`\"\w.]+)", re.I)
DROP_RE = re.compile(r"drop\s+table\s+(?:if\s+exists\s+)?([`\"\w.]+)", re.I)
INDEX_RE = re.compile(r"create\s+(?:unique\s+)?index\s+\S+\s+on\s+([`\"\w.]+)", re.I)
DML_RE = re.compile(r"^\s*(?:insert\s+ignore|insert|replace|delete|update)\b", re.I)
DELETE_HINT_RE = re.compile(r"\bdelete\s+/\*+", re.I)
DATE_LIT_RE = re.compile(r"['\"]\d{4}[-/]?\d{2}[-/]?\d{2}['\"]")
PARAM_RE = re.compile(r"\$\{[^}]+\}")
GP_HEAD_RE = re.compile(r"(?im)^\s*--\s*GP\b")


@dataclass
class Stmt:
    idx: int
    text: str
    code: str
    expr: object | None


def _clean_ident(name: str) -> str:
    return name.strip().strip("`\"")


def _strip_leading_comments(text: str) -> str:
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if text[i:i + 2] == "--":
            j = text.find("\n", i)
            i = n if j == -1 else j + 1
        elif text[i:i + 2] == "/*":
            j = text.find("*/", i + 2)
            i = n if j == -1 else j + 2
        else:
            break
    return text[i:]


def split_sql(sql: str) -> list[str]:
    """按 `;` 切句,尊重单/双引号与 -- 行注释、/* */ 块注释。"""
    stmts, buf = [], []
    i, n = 0, len(sql)
    in_s = in_d = False
    while i < n:
        ch = sql[i]
        two = sql[i:i + 2]
        if in_s:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    buf.append("'"); i += 2; continue
                in_s = False
            i += 1; continue
        if in_d:
            buf.append(ch)
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    buf.append('"'); i += 2; continue
                in_d = False
            i += 1; continue
        if two == "--":
            j = sql.find("\n", i)
            buf.append(sql[i:n if j == -1 else j])
            i = n if j == -1 else j
            continue
        if two == "/*":
            j = sql.find("*/", i + 2)
            k = n if j == -1 else j + 2
            buf.append(sql[i:k]); i = k; continue
        if ch == "'":
            in_s = True; buf.append(ch); i += 1; continue
        if ch == '"':
            in_d = True; buf.append(ch); i += 1; continue
        if ch == ";":
            t = "".join(buf).strip()
            if t:
                stmts.append(t)
            buf = []; i += 1; continue
        buf.append(ch); i += 1
    t = "".join(buf).strip()
    if t:
        stmts.append(t)
    return stmts


def _parse(text: str):
    """逐句解析。${v_date} 等参数先替换成占位串,避开 dialect 问题。"""
    try:
        from sqlglot import parse
        from sqlglot.errors import ParseError
    except ImportError:
        return None
    safe = PARAM_RE.sub("'__PARAM__'", text)
    try:
        exprs = parse(safe, read="mysql")
    except ParseError:
        return None
    except Exception:
        return None
    return exprs[0] if exprs else None


def _qualify(table) -> str:
    db = (table.db or "").lower()
    name = (table.name or "").lower()
    return f"{db}.{name}" if db else name


def _is_char_cast(node) -> bool:
    try:
        from sqlglot import exp
    except ImportError:
        return False
    return (
        isinstance(node, exp.Cast)
        and node.to is not None
        and "CHAR" in node.to.sql().upper()
    )


def _emit(findings, rule_id, stmt_idx, message, evidence=""):
    findings.append({
        "rule_id": rule_id,
        "severity": _SEVERITY[rule_id],
        "statement": stmt_idx,
        "message": message,
        "evidence": (evidence or "").strip()[:200],
    })


def _check_gp_head(sql, cfg, findings):
    match = next((ln.strip() for ln in sql.splitlines() if GP_HEAD_RE.match(ln)), "")
    if match:
        _emit(findings, "misleading-gp-head", -1,
              "文件头含 '-- GP sql' 类误导注释;引擎实为 OceanBase(MySQL 兼容),建议删除。",
              match)


def _track_indexes(stmt, indexed):
    for m in INDEX_RE.finditer(stmt.code):
        indexed.add(_clean_ident(m.group(1)).lower())


def _check_idempotent(stmt, cfg, findings, dropped):
    for m in DROP_RE.finditer(stmt.code):
        dropped.add(_clean_ident(m.group(1)).lower())
    cm = CREATE_RE.search(stmt.code)
    if not cm:
        return
    target = _clean_ident(cm.group(1)).lower()
    if cfg["temp_schema"].lower() in target and target not in dropped:
        _emit(findings, "non-idempotent-temp", stmt.idx,
              f"{target} 建表前无 DROP TABLE IF EXISTS,非幂等(重跑报已存在)。",
              f"CREATE TABLE {target}")


def _check_partition(stmt, cfg, findings):
    cm = CREATE_RE.search(stmt.code)
    if not cm:
        return
    target = _clean_ident(cm.group(1)).lower()
    if cfg["temp_schema"].lower() not in target:
        return
    if "PARTITION BY" not in stmt.code.upper():
        _emit(findings, "missing-partition-key-60", stmt.idx,
              f"{target} 缺 PARTITION BY KEY(<pk>) PARTITIONS 60(OB 分布一致性要求)。",
              f"CREATE TABLE {target}")


def _check_result_index(stmt, cfg, findings, indexed):
    cm = CREATE_RE.search(stmt.code)
    if not cm:
        return
    target = _clean_ident(cm.group(1)).lower()
    if cfg["result_table_pattern"].lower() not in target:
        return
    if target in indexed:
        return
    if "idx_label_id" in stmt.code.lower():
        return
    _emit(findings, "result-table-missing-index", stmt.idx,
          f"{target} 缺 INDEX idx_label_id(label_id)(共享下游按 label_id 过滤)。",
          f"CREATE TABLE {target}")


def _check_parallel_hint(stmt, cfg, findings):
    if not DML_RE.match(stmt.code):
        return
    up = stmt.code.upper()
    if "ENABLE_PARALLEL_DML" not in up or "PARALLEL(" not in up:
        _emit(findings, "missing-parallel-hint", stmt.idx,
              "大 INSERT/DELETE 缺并行 hint /*+ ENABLE_PARALLEL_DML PARALLEL(32) ... */。")


def _check_delete_hint(stmt, cfg, findings):
    if DELETE_HINT_RE.search(stmt.code):
        _emit(findings, "delete-hint-position", stmt.idx,
              "DELETE /*+ */ FROM 位置错;应写 DELETE FROM t /*+ */ "
              "(前者 sqlglot mysql 无法解析,且 plan 静态分类会漏)。")


def _check_hardcoded_date(stmt, cfg, findings):
    if DATE_LIT_RE.search(stmt.code):
        _emit(findings, "hardcoded-date-not-vdate", stmt.idx,
              f"WHERE/ON 出现硬编码日期字面量;应参数化为 {cfg['v_date_param']}。",
              DATE_LIT_RE.search(stmt.code).group(0))


def _check_correlated_subquery(stmt, cfg, findings):
    if stmt.expr is None:
        return
    try:
        from sqlglot import exp
    except ImportError:
        return
    large = {t.lower() for t in cfg["large_tables"]}
    tables = {_qualify(t) for t in stmt.expr.find_all(exp.Table)}
    has_exists = any(True for _ in stmt.expr.find_all(exp.Exists))
    if tables & large and has_exists:
        _emit(findings, "billion-row-correlated-subquery", stmt.idx,
              "对亿级大表做相关 EXISTS 过滤;应小维表落盘成 60 分区小表后 hash join。",
              ", ".join(sorted(tables & large)))
        return
    for ex in stmt.expr.find_all(exp.Exists):
        inner = {_qualify(t) for t in ex.find_all(exp.Table)}
        if inner & large:
            _emit(findings, "billion-row-correlated-subquery", stmt.idx,
                  "EXISTS 子查询引用亿级大表;应改为与小表 hash join。",
                  ", ".join(sorted(inner & large)))


def _check_numeric_cast_join(stmt, cfg, findings):
    if stmt.expr is None:
        return
    try:
        from sqlglot import exp
    except ImportError:
        return
    seen = False
    for eq in stmt.expr.find_all(exp.EQ):
        if _is_char_cast(eq.this) and _is_char_cast(eq.expression):
            seen = True
            break
    if seen:
        _emit(findings, "numeric-join-cast", stmt.idx,
              "JOIN/WHERE 双侧 CAST(... AS CHAR) 关联;两侧类型一致时应直接 = "
              "a.col = b.col,字符转换只留到写 VARCHAR 目标字段的最终投影。")


def _check_patent_copyright_current_owner(stmt, cfg, findings):
    """Require the current-owner predicate for every copyright table alias."""
    if stmt.expr is None:
        return
    try:
        from sqlglot import exp
    except ImportError:
        return

    target = cfg["patent_copyright_table"].lower()
    owner_role = cfg["patent_copyright_current_owner_role"]
    tables = [t for t in stmt.expr.find_all(exp.Table) if _qualify(t) == target]
    if not tables:
        return

    aliases = {(t.alias_or_name or t.name).lower() for t in tables}
    allow_unqualified = len(tables) == 1
    covered = set()
    for eq in stmt.expr.find_all(exp.EQ):
        for column, literal in ((eq.this, eq.expression), (eq.expression, eq.this)):
            if not isinstance(column, exp.Column) or not isinstance(literal, exp.Literal):
                continue
            if column.name.lower() != "role" or str(literal.this) != owner_role:
                continue
            qualifier = (column.table or "").lower()
            if qualifier in aliases:
                covered.add(qualifier)
            elif not qualifier and allow_unqualified:
                covered.update(aliases)

    missing = aliases - covered
    if missing:
        evidence = ", ".join(sorted(missing))
        _emit(findings, "patent-copyright-current-owner", stmt.idx,
              "读取 dwd_base.t_sipo_patent_copyright 时必须显式限定 "
              f"{evidence}.role = '{owner_role}'。",
              f"missing aliases: {evidence}")


def _check_groupby_dedup(stmt, cfg, findings):
    if stmt.expr is None:
        return
    try:
        from sqlglot import exp
    except ImportError:
        return
    thr = cfg["groupby_dedup_threshold"]
    for grp in stmt.expr.find_all(exp.Group):
        if len(list(grp.expressions)) < thr:
            continue
        aggs = list(stmt.expr.find_all(exp.AggFunc))
        if not aggs or all(isinstance(a, exp.Count) for a in aggs):
            _emit(findings, "groupby-multicol-dedup", stmt.idx,
                  f"GROUP BY {len(list(grp.expressions))} 列疑似去重;应 INSERT IGNORE+主键 "
                  "或 SELECT DISTINCT,避免大结果多列排序/哈希聚合。")
            break


def review_sql(sql: str, config: dict | None = None) -> list[dict]:
    cfg = dict(DEFAULT_CONFIG)
    if config:
        cfg.update(config)
    findings: list[dict] = []
    _check_gp_head(sql, cfg, findings)

    parsed = []
    for idx, text in enumerate(split_sql(sql)):
        parsed.append(Stmt(idx, text, _strip_leading_comments(text), _parse(text)))

    indexed = set()
    for s in parsed:
        _track_indexes(s, indexed)

    dropped = set()
    for s in parsed:
        _check_idempotent(s, cfg, findings, dropped)
        _check_partition(s, cfg, findings)
        _check_result_index(s, cfg, findings, indexed)
        _check_parallel_hint(s, cfg, findings)
        _check_delete_hint(s, cfg, findings)
        _check_hardcoded_date(s, cfg, findings)
        _check_correlated_subquery(s, cfg, findings)
        _check_numeric_cast_join(s, cfg, findings)
        _check_patent_copyright_current_owner(s, cfg, findings)
        _check_groupby_dedup(s, cfg, findings)
    return findings


def _load_config(path: str | None) -> dict | None:
    if not path:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _print_human(findings, sql_path):
    by_sev = {"error": [], "warn": [], "info": []}
    for f in findings:
        by_sev[f["severity"]].append(f)
    print(f"# SQL Review — {sql_path}")
    print(f"合计 {len(findings)} 条: error {len(by_sev['error'])} / "
          f"warn {len(by_sev['warn'])} / info {len(by_sev['info'])}")
    for sev in ("error", "warn", "info"):
        for f in by_sev[sev]:
            print(f"  [{sev}] #{f['statement']} {f['rule_id']}: {f['message']}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="标签跑数 SQL 静态检查器")
    sub = parser.add_subparsers(dest="action", required=True)

    p_check = sub.add_parser("check", help="检查 SQL 文件")
    p_check.add_argument("file")
    p_check.add_argument("--config")
    p_check.add_argument("--json", action="store_true", dest="as_json")
    p_check.add_argument("--out")

    sub.add_parser("list-rules", help="列出规则目录")

    args = parser.parse_args(argv)

    if args.action == "list-rules":
        for r in RULES:
            print(f"{r['severity']:<6} {r['id']:<32} [{r['ref']}] {r['summary']}")
        return 0

    sql = Path(args.file).read_text(encoding="utf-8")
    findings = review_sql(sql, _load_config(args.config))
    payload = json.dumps(findings, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8")
    if args.as_json:
        print(payload)
    else:
        _print_human(findings, args.file)
    return 1 if any(f["severity"] == "error" for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
