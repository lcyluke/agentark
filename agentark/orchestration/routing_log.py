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
from datetime import datetime, timedelta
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

# 影子模式字段(2026-09-14): 模型判定与规则判定并行记录,不接管
_SHADOW_COLUMNS = (
    ("shadow_agent", "TEXT"),       # 影子模型判定的Agent
    ("shadow_confidence", "REAL"),  # 模型置信度(KNN predict_proba)
    ("shadow_top3", "TEXT"),        # top3候选JSON
    ("shadow_model", "TEXT"),       # 模型版本标识
)


def _ensure_shadow_columns(conn: sqlite3.Connection):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_log)")}
    for name, typ in _SHADOW_COLUMNS:
        if name not in cols:
            conn.execute(f"ALTER TABLE routing_log ADD COLUMN {name} {typ}")


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.executescript(_SCHEMA)
    _ensure_shadow_columns(conn)
    return conn


SHADOW_URL = os.environ.get("FLEET_SHADOW_URL", "http://127.0.0.1:3459/route")


def _query_shadow(message: str) -> Optional[dict]:
    """调用影子推理服务。超时/未启动都静默返回None,绝不拖慢主流程。"""
    try:
        import urllib.request
        req = urllib.request.Request(
            SHADOW_URL,
            data=json.dumps({"message": message[:500]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            return json.loads(resp.read())
    except Exception:
        return None  # 影子服务没开=正常情况,静默


def log_route(message: str, result, source: str = "rule") -> int:
    """记录一次路由决策。result 是 message_router.RouteResult。

    影子模式(2026-09-14): 同时调用本地KNN模型服务,模型判定与规则
    判定并排落库对比——模型不接管路由,只攒证据。
    返回日志行 id（用于后续 correct_route）。
    任何异常都不向外抛——日志失败绝不能影响路由主流程。
    """
    shadow = _query_shadow(message)
    try:
        with _conn() as conn:
            cur = conn.execute(
                "INSERT INTO routing_log "
                "(ts, message, project, category, agent_profile, confidence, keywords, source, "
                " shadow_agent, shadow_confidence, shadow_top3, shadow_model) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now().isoformat(timespec="seconds"),
                    message[:2000],
                    result.project,
                    result.category,
                    result.agent_profile,
                    float(result.confidence),
                    json.dumps(result.keywords_matched, ensure_ascii=False),
                    source,
                    shadow.get("agent_profile") if shadow else None,
                    shadow.get("confidence") if shadow else None,
                    json.dumps(shadow.get("top3", []), ensure_ascii=False) if shadow else None,
                    shadow.get("model") if shadow else None,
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


def maturity() -> dict:
    """R0-R5 成熟度等级 + 距下一级进度（数据驱动，防拍脑袋）。

    等级定义与 Parsimo-Smart-MRouter-Train/ROADMAP.md 对齐:
      R0 规则正则主路由（基线）
      R1 KNN影子运行     — 影子判定落库≥1条
      R2 KNN切主就绪     — 金标签≥100 且 模型acc-规则acc≥10pp
      R3 缓存+主动学习   — 日志≥1000 且 金标≥300 且 模型金标acc≥85%
      R4 决策模型上线    — 金标≥3000 且 模型金标acc≥90%（ECE<5%另行人工评审）
      R5 自主优化        — 金标≥10000 且 近30天纠正率<2%
    """
    try:
        with _conn() as conn:
            total = conn.execute("SELECT COUNT(*) FROM routing_log").fetchone()[0]
            shadow_covered = conn.execute(
                "SELECT COUNT(*) FROM routing_log WHERE shadow_agent IS NOT NULL"
            ).fetchone()[0]
            gold = conn.execute(
                "SELECT COUNT(*) FROM routing_log "
                "WHERE corrected_to IS NOT NULL AND shadow_agent IS NOT NULL"
            ).fetchone()[0]
            rule_right = conn.execute(
                "SELECT COUNT(*) FROM routing_log "
                "WHERE corrected_to IS NOT NULL AND shadow_agent IS NOT NULL "
                "AND agent_profile = corrected_to"
            ).fetchone()[0]
            model_right = conn.execute(
                "SELECT COUNT(*) FROM routing_log "
                "WHERE corrected_to IS NOT NULL AND shadow_agent IS NOT NULL "
                "AND shadow_agent = corrected_to"
            ).fetchone()[0]
            cutoff = (datetime.now() - timedelta(days=30)).isoformat(timespec="seconds")
            t30 = conn.execute(
                "SELECT COUNT(*) FROM routing_log WHERE ts >= ?", (cutoff,)
            ).fetchone()[0]
            c30 = conn.execute(
                "SELECT COUNT(*) FROM routing_log "
                "WHERE ts >= ? AND corrected_to IS NOT NULL", (cutoff,)
            ).fetchone()[0]
    except Exception as e:
        return {"error": str(e)}

    rule_acc = rule_right / gold if gold else None
    model_acc = model_right / gold if gold else None
    gap = (model_right - rule_right) / gold if gold else None
    corr30 = (c30 / t30) if t30 else None

    # 判据三元组: (达标?, 显示文本, 进度0~1)
    def num(label, cur, need):
        return (cur >= need, f"{label} {cur}/{need}", min(cur / need, 1.0))

    def acc(label, cur, need):
        if cur is None:
            return (False, f"{label} 待评估(需金标)/{need:.0%}", 0.0)
        return (cur >= need, f"{label} {cur:.1%}/{need:.0%}", min(cur / need, 1.0))

    gap_item = (
        gap is not None and gap >= 0.10,
        "模型-规则 " + (f"{gap * 100:+.1f}pp/+10pp" if gap is not None else "待评估(需金标)"),
        min(max(gap, 0.0) / 0.10, 1.0) if gap is not None else 0.0,
    )
    corr_item = (
        corr30 is not None and corr30 < 0.02,
        "近30天纠正率 " + (f"{corr30:.1%}/<2%" if corr30 is not None else "无近30天数据"),
        1.0 if (corr30 is not None and corr30 < 0.02) else 0.0,
    )

    levels = [
        ("R0", "规则正则主路由", []),
        ("R1", "KNN影子运行", [num("影子判定", shadow_covered, 1)]),
        ("R2", "KNN切主就绪", [num("金标签", gold, 100), gap_item]),
        ("R3", "缓存+主动学习", [num("日志", total, 1000),
                                num("金标签", gold, 300),
                                acc("模型金标acc", model_acc, 0.85)]),
        ("R4", "决策模型上线", [num("金标签", gold, 3000),
                               acc("模型金标acc", model_acc, 0.90)]),
        ("R5", "自主优化", [num("金标签", gold, 10000), corr_item]),
    ]

    current = 0
    for i, (_code, _name, crits) in enumerate(levels):
        if all(c[0] for c in crits):
            current = i
        else:
            break

    cur_code, cur_name, _ = levels[current]
    if current + 1 < len(levels):
        nxt_code, nxt_name, crits = levels[current + 1]
        unmet = [c[1] for c in crits if not c[0]]
        met = [c[1] for c in crits if c[0]]
        progress = round(sum(c[2] for c in crits) / len(crits), 3) if crits else 1.0
        promotion = f"{cur_code} → {nxt_code}: " + " · ".join(unmet or ["判据已达标,待执行切换动作"])
    else:
        nxt_code = nxt_name = None
        unmet, met = [], []
        progress = 1.0
        promotion = f"{cur_code}: 已到顶级"

    return {
        "level": cur_code,
        "level_name": cur_name,
        "next_level": nxt_code,
        "next_name": nxt_name,
        "promotion": promotion,
        "progress_to_next": progress,
        "met": met,
        "unmet": unmet,
    }


def shadow_compare() -> dict:
    """影子模式对比报告:规则vs模型分歧率、金标签上各自的准确率。

    切主判据(写死在这里,防止将来凭感觉拍脑袋):
      金标签样本≥100 且 模型准确率高于规则≥10个百分点 → 可以切主
    """
    try:
        with _conn() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM routing_log WHERE shadow_agent IS NOT NULL"
            ).fetchone()[0]
            agree = conn.execute(
                "SELECT COUNT(*) FROM routing_log "
                "WHERE shadow_agent IS NOT NULL AND shadow_agent = agent_profile"
            ).fetchone()[0]
            # 金标签上的准确率对比(corrected_to=人工确认的正确答案)
            gold = conn.execute(
                "SELECT COUNT(*) FROM routing_log "
                "WHERE corrected_to IS NOT NULL AND shadow_agent IS NOT NULL"
            ).fetchone()[0]
            rule_right = conn.execute(
                "SELECT COUNT(*) FROM routing_log "
                "WHERE corrected_to IS NOT NULL AND shadow_agent IS NOT NULL "
                "AND agent_profile = corrected_to"
            ).fetchone()[0]
            model_right = conn.execute(
                "SELECT COUNT(*) FROM routing_log "
                "WHERE corrected_to IS NOT NULL AND shadow_agent IS NOT NULL "
                "AND shadow_agent = corrected_to"
            ).fetchone()[0]
            report = {
                "shadow_covered": total,
                "agree": agree,
                "agree_rate": round(agree / total, 3) if total else None,
                "gold_labels": gold,
                "rule_acc_on_gold": round(rule_right / gold, 3) if gold else None,
                "model_acc_on_gold": round(model_right / gold, 3) if gold else None,
                "switch_criteria": "gold>=100 且 model_acc - rule_acc >= 0.10",
            }
            # R0-R5 成熟度: 当前等级+距下一级进度(详见 maturity() 与仓库 ROADMAP.md)
            m = maturity()
            if "error" not in m:
                report["maturity_level"] = f"{m['level']} {m['level_name']}"
                report["promotion"] = m["promotion"]
                report["progress_to_next"] = m["progress_to_next"]
            return report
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
    elif len(sys.argv) > 1 and sys.argv[1] == "shadow":
        print(json.dumps(shadow_compare(), ensure_ascii=False, indent=2))
    elif len(sys.argv) > 1 and sys.argv[1] == "maturity":
        print(json.dumps(maturity(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(stats(), ensure_ascii=False, indent=2))
