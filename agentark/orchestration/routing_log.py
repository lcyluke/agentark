#!/usr/bin/env python3
"""
routing_log.py — 路由决策落库（数据飞轮第一块板）

2026-09-14 新增。此前 message_router.py 的每次路由决策都是算完即丢，
没有任何历史记录——这意味着永远攒不出训练数据。本模块把每次决策
写进 SQLite，为将来训练真正的路由策略模型（decision model，参考
Cloudflare Clef / Strands Decider 的做法）积累真实分布的标注对。

表设计（最小够用，不过度设计）:
    routing_log
        id            自增主键
        ts            ISO时间戳
        message       原始用户消息（截断到2000字符，防止超长灌库）
        project       规则判定的项目 key
        category      规则判定的类别
        agent_profile 规则判定的目标 Agent
        confidence    规则给出的置信度（当前是启发式值，仅作弱标签参考）
        keywords      命中的关键词（JSON数组）
        source        决策来源: "rule"（当前正则）/ 将来可能是 "model"
        corrected_to  人工纠正后的正确去向（NULL=未纠正；非NULL的行是金标签）
        corrected_at  纠正时间

用法:
    from orchestration.routing_log import log_route, correct_route, stats

    log_route(message, result)          # analyze() 之后调一行
    correct_route(log_id, "apex-pm")    # 发现路由错了，事后补纠正
    stats()                             # 看当前攒了多少数据/纠正率

数据库位置: ~/.hermes/auth/routing_log.db
（与授权引擎的 grants.db 同目录，都属于舰队编排层的持久化数据）
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

DB_PATH = Path(os.environ.get(
    "ROUTING_LOG_DB",
    Path.home() / ".hermes" / "auth" / "routing_log.db",
))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS routing_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    message       TEXT NOT NULL,
    project       TEXT NOT NULL,
    category      TEXT NOT NULL,
    agent_profile TEXT NOT NULL,
    confidence    REAL NOT NULL,
    keywords      TEXT NOT NULL DEFAULT '[]',
    source        TEXT NOT NULL DEFAULT 'rule',
    corrected_to  TEXT,
    corrected_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_routing_log_ts ON routing_log(ts);
CREATE INDEX IF NOT EXISTS idx_routing_log_corrected ON routing_log(corrected_to)
    WHERE corrected_to IS NOT NULL;
"""


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.executescript(_SCHEMA)
    return conn


def log_route(message: str, result, source: str = "rule") -> int:
    """记录一次路由决策。result 是 message_router.RouteResult。

    返回日志行 id（用于后续 correct_route）。
    任何异常都不向外抛——日志失败绝不能影响路由主流程。
    """
    try:
        with _conn() as conn:
            cur = conn.execute(
                "INSERT INTO routing_log "
                "(ts, message, project, category, agent_profile, confidence, keywords, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now().isoformat(timespec="seconds"),
                    message[:2000],
                    result.project,
                    result.category,
                    result.agent_profile,
                    float(result.confidence),
                    json.dumps(result.keywords_matched, ensure_ascii=False),
                    source,
                ),
            )
            return int(cur.lastrowid or 0)
    except Exception:
        return 0  # 静默失败，不影响主流程


def correct_route(log_id: int, correct_profile: str) -> bool:
    """人工纠正某条路由记录的正确去向。纠正过的行就是训练用金标签。"""
    try:
        with _conn() as conn:
            cur = conn.execute(
                "UPDATE routing_log SET corrected_to = ?, corrected_at = ? WHERE id = ?",
                (correct_profile, datetime.now().isoformat(timespec="seconds"), log_id),
            )
            return cur.rowcount > 0
    except Exception:
        return False


def stats() -> dict:
    """数据飞轮仪表盘：攒了多少条、纠正了多少、各Agent分布。"""
    try:
        with _conn() as conn:
            total = conn.execute("SELECT COUNT(*) FROM routing_log").fetchone()[0]
            corrected = conn.execute(
                "SELECT COUNT(*) FROM routing_log WHERE corrected_to IS NOT NULL"
            ).fetchone()[0]
            by_agent = dict(conn.execute(
                "SELECT agent_profile, COUNT(*) FROM routing_log GROUP BY agent_profile"
            ).fetchall())
            return {
                "total": total,
                "corrected": corrected,
                "correction_rate": round(corrected / total, 3) if total else 0.0,
                "by_agent": by_agent,
                "db": str(DB_PATH),
            }
    except Exception as e:
        return {"error": str(e)}


def export_training_set(out_path: str = "", min_rows: int = 0) -> str:
    """导出训练集 JSONL: {"text": 消息, "label": 去向, "weak": 是否弱标签}

    纠正过的行用 corrected_to 当标签（金标签 weak=false），
    未纠正的行用 agent_profile 当标签（弱标签 weak=true——规则判定≠一定正确）。
    """
    out = Path(out_path) if out_path else DB_PATH.parent / "routing_train.jsonl"
    with _conn() as conn:
        rows = conn.execute(
            "SELECT message, agent_profile, corrected_to FROM routing_log"
        ).fetchall()
    if len(rows) < min_rows:
        return f"仅 {len(rows)} 条（需 {min_rows}），未导出"
    with open(out, "w", encoding="utf-8") as f:
        for msg, rule_label, gold_label in rows:
            f.write(json.dumps({
                "text": msg,
                "label": gold_label or rule_label,
                "weak": gold_label is None,
            }, ensure_ascii=False) + "\n")
    return str(out)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "export":
        print(export_training_set())
    else:
        print(json.dumps(stats(), ensure_ascii=False, indent=2))
