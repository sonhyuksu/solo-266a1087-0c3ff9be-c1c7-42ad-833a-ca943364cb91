"""Candidate settlement contract rehearsal (dry run before switching interfaces).

A rehearsal freezes a candidate column contract and verifies it against the
*current* published original of 1-7 days.  It never touches publications, blobs
or ``days``: publishing keeps using the live settlement contract throughout, so
a broken candidate can never block or alter a day-end release.

Stored results are only trusted while they were produced for the day's current
revision (``verified_rev == days.current_rev``).  When a day is republished the
old verdict silently stops counting and the page shows the newer revision as
pending re-verification; ``reverify`` on that single day is enough to settle it.

A rehearsal can only be enabled when every selected day currently verifies OK
*and* the live settlement contract is still exactly the one that was in place
when the rehearsal started.
"""

import json
import uuid

from . import convert, db, domain
from .errors import AppError, Conflict, NotFound, Unprocessable, Unavailable

MIN_DAYS = 1
MAX_DAYS = 7

STATE_PENDING = "pending"
STATE_PASS = "passed"
STATE_FAIL = "failed"

_KEEP_ISSUES = 200


class RehearsalService:
    def __init__(self, conn_factory, store):
        self.conn_factory = conn_factory
        self.store = store

    # ------------------------------------------------------------------
    # public reads
    # ------------------------------------------------------------------
    def state(self):
        conn = self.conn_factory()
        try:
            active = db.get_active_rehearsal(conn)
            rehearsal = self._latest(conn)
            payload = {
                "active": None,
                "rehearsal": None,
                "days": [],
                "can_enable": False,
                "blocked_reasons": [],
            }
            if active is not None:
                payload["active"] = {
                    "id": active["id"],
                    "enabled_at": active["enabled_at"],
                    "version": active["enabled_version"],
                    "fingerprint": active["candidate_fingerprint"],
                    "columns": _columns_or_empty(active),
                }
            if rehearsal is not None:
                payload["rehearsal"] = self._rehearsal_payload(rehearsal)
                payload["days"] = self._day_payloads(conn, rehearsal)
                reasons = self._blocked_reasons(conn, rehearsal, payload["days"])
                payload["blocked_reasons"] = reasons
                payload["can_enable"] = not reasons
            return payload
        finally:
            conn.close()

    def history(self, limit=20):
        conn = self.conn_factory()
        try:
            items = []
            for row in db.list_rehearsals(conn)[:limit]:
                payload = self._rehearsal_payload(row)
                payload["summary"] = _summarise(self._day_payloads(conn, row))
                items.append(payload)
            return items
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # creation
    # ------------------------------------------------------------------
    def create(self, columns, days):
        columns = domain.validate_columns(columns)
        days = _clean_days(days)
        conn = self.conn_factory()
        try:
            rehearsal_id = uuid.uuid4().hex
            with db.transaction(conn, immediate=True):
                # Read the baseline inside the write lock so the recorded
                # "contract in force when the rehearsal started" cannot race a
                # concurrent contract edit.
                current = db.get_contract(conn, "settlement")
                db.create_rehearsal(
                    conn,
                    rehearsal_id=rehearsal_id,
                    columns=columns,
                    base_settlement=current,
                )
                for day in days:
                    db.set_rehearsal_day(
                        conn, rehearsal_id, day, self._evaluate(conn, columns, day)
                    )
            rehearsal = db.get_rehearsal(conn, rehearsal_id)
            payload = self._rehearsal_payload(rehearsal)
            day_payloads = self._day_payloads(conn, rehearsal)
            reasons = self._blocked_reasons(conn, rehearsal, day_payloads)
            return 201, {
                "rehearsal": payload,
                "days": day_payloads,
                "can_enable": not reasons,
                "blocked_reasons": reasons,
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # verification
    # ------------------------------------------------------------------
    def reverify_day(self, rehearsal_id, day):
        conn = self.conn_factory()
        try:
            rehearsal = db.get_rehearsal(conn, rehearsal_id)
            if rehearsal is None:
                raise NotFound("演练不存在", code="rehearsal_not_found")
            selected = {row["day"] for row in db.list_rehearsal_days(conn, rehearsal_id)}
            if day not in selected:
                raise NotFound("该日期不在本次演练的入选范围内", code="day_not_selected")
            with db.transaction(conn, immediate=True):
                db.set_rehearsal_day(
                    conn, rehearsal_id, day,
                    self._evaluate(conn, rehearsal["candidate_columns"], day),
                )
            days = self._day_payloads(conn, rehearsal)
            reasons = self._blocked_reasons(conn, rehearsal, days)
            return 200, {
                "rehearsal": self._rehearsal_payload(rehearsal),
                "days": days,
                "can_enable": not reasons,
                "blocked_reasons": reasons,
            }
        finally:
            conn.close()

    def reverify_all(self, rehearsal_id):
        conn = self.conn_factory()
        try:
            rehearsal = db.get_rehearsal(conn, rehearsal_id)
            if rehearsal is None:
                raise NotFound("演练不存在", code="rehearsal_not_found")
            selected = [row["day"] for row in db.list_rehearsal_days(conn, rehearsal_id)]
            with db.transaction(conn, immediate=True):
                for day in selected:
                    db.set_rehearsal_day(
                        conn, rehearsal_id, day,
                        self._evaluate(conn, rehearsal["candidate_columns"], day),
                    )
            days = self._day_payloads(conn, rehearsal)
            reasons = self._blocked_reasons(conn, rehearsal, days)
            return 200, {
                "rehearsal": self._rehearsal_payload(rehearsal),
                "days": days,
                "can_enable": not reasons,
                "blocked_reasons": reasons,
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # enable
    # ------------------------------------------------------------------
    def enable(self, rehearsal_id):
        conn = self.conn_factory()
        try:
            with db.transaction(conn, immediate=True):
                rehearsal = db.get_rehearsal(conn, rehearsal_id)
                if rehearsal is None:
                    raise NotFound("演练不存在", code="rehearsal_not_found")
                if rehearsal["enabled_at"] is not None:
                    raise Conflict(
                        "该候选契约已经启用，无需重复启用",
                        code="rehearsal_already_enabled",
                    )

                current = db.get_contract(conn, "settlement")
                if (
                    current["version"] != rehearsal["base_settlement_version"]
                    or current["fingerprint"] != rehearsal["base_settlement_fingerprint"]
                ):
                    raise Conflict(
                        "结算契约在演练开始后已变更，本次演练的结论不再适用；"
                        "现行结算契约保持不变",
                        code="contract_changed_since_start",
                    )

                days = self._day_payloads(conn, rehearsal)
                reasons = self._blocked_reasons(conn, rehearsal, days)
                if reasons:
                    raise Unprocessable(
                        "入选日期的当前正式版尚未全部通过核验，不能启用候选契约；"
                        "现行结算契约保持不变",
                        code="rehearsal_not_passed",
                        details={"blocked_reasons": reasons},
                    )

                updated = db.update_contract(conn, "settlement", rehearsal["candidate_columns"])
                db.mark_rehearsal_enabled(conn, rehearsal_id, updated["version"])
                enabled = db.get_rehearsal(conn, rehearsal_id)
            return 200, {
                "enabled": {
                    "id": enabled["id"],
                    "version": enabled["enabled_version"],
                    "fingerprint": enabled["candidate_fingerprint"],
                    "columns": _columns_or_empty(enabled),
                },
                "contract": updated,
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # automatic re-verification after a day is republished
    # ------------------------------------------------------------------
    def on_day_published(self, day):
        """Re-run every rehearsal that selected ``day`` against its new revision.

        Called best-effort *after* the publish transaction has committed.  It
        never touches publications and its failures must never influence the
        day-end release; an incomplete run simply leaves the day marked as
        pending re-verification.
        """
        day = _check_day(day)
        conn = self.conn_factory()
        try:
            for row in db.list_rehearsals(conn):
                selected = {
                    item["day"] for item in db.list_rehearsal_days(conn, row["id"])
                }
                if day not in selected:
                    continue
                columns = json.loads(row["candidate_columns"])
                try:
                    with db.transaction(conn, immediate=True):
                        result = self._evaluate(conn, columns, day)
                        # A concurrent publish since the read above would make
                        # this verdict stale; that is handled on read.
                        db.set_rehearsal_day(conn, row["id"], day, result)
                except Exception:  # noqa: BLE001 - best effort by design
                    current_rev = db.day_revision(conn, day)
                    try:
                        with db.transaction(conn, immediate=True):
                            db.set_rehearsal_day(
                                conn,
                                row["id"],
                                day,
                                {
                                    "state": STATE_PENDING,
                                    "verified_rev": current_rev,
                                    "error": "新版自动核验未完成，待复验",
                                },
                            )
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _latest(self, conn):
        rows = db.list_rehearsals(conn)
        for row in rows:
            return row
        return None

    def _rehearsal_payload(self, rehearsal):
        return {
            "id": rehearsal["id"],
            "candidate_columns": _columns_or_empty(rehearsal),
            "candidate_fingerprint": rehearsal["candidate_fingerprint"],
            "base_settlement_version": rehearsal["base_settlement_version"],
            "base_settlement_fingerprint": rehearsal["base_settlement_fingerprint"],
            "created_at": rehearsal["created_at"],
            "enabled_at": rehearsal["enabled_at"],
            "enabled_version": rehearsal["enabled_version"],
        }

    def _day_payloads(self, conn, rehearsal):
        stored = {row["day"]: row for row in db.list_rehearsal_days(conn, rehearsal["id"])}
        days = sorted(stored)
        pointers = _current_revs(conn, days)
        payloads = []
        for day in days:
            row = stored[day]
            current_rev = pointers.get(day, 0)
            entry = self._day_payload(conn, rehearsal, row, current_rev)
            payloads.append(entry)
        return payloads

    def _day_payload(self, conn, rehearsal, row, current_rev):
        """Expose one of two page states: ``passed`` or ``pending``.

        The stored outcome (pass / fail / could-not-run) is kept as ``result``.
        Anything that is not a pass *for the day's current revision* is shown as
        pending re-verification: a newer revision whose verdict has not arrived,
        a verdict that could not be produced, or a failed verification.  All of
        them block enabling and can be settled with a single-day re-verify.
        """
        verified_rev = row["verified_rev"]
        stored_state = row["state"]
        if current_rev == 0:
            state = STATE_PENDING
            result = stored_state
            stale = True
            note = row["error"] or "该日尚无正式发布，无法核验"
        elif verified_rev is None:
            state = STATE_PENDING
            result = STATE_PENDING
            stale = True
            note = row["error"] or "尚未完成核验"
        elif verified_rev != current_rev:
            state = STATE_PENDING
            result = STATE_PENDING
            stale = True
            if stored_state == STATE_FAIL:
                note = (
                    f"入选后该日已改版到 r{current_rev}；r{verified_rev} 核验未通过，"
                    "待按新版复验"
                )
            else:
                note = (
                    f"入选后该日已改版到 r{current_rev}，"
                    f"r{verified_rev} 的核验结论已失效，待复验"
                )
        else:
            stale = False
            result = stored_state
            if stored_state == STATE_PASS:
                state = STATE_PASS
                note = f"当前正式版 r{current_rev} 核验通过"
            else:
                state = STATE_PENDING
                if stored_state == STATE_FAIL:
                    note = "当前正式版核验未通过，待复验：" + (row["error"] or "数据不兼容")
                else:
                    note = row["error"] or "核验未完成，待复验"

        payload = {
            "day": row["day"],
            "state": state,
            "result": result,
            "stale": stale,
            "verified_rev": verified_rev,
            "current_rev": current_rev,
            "verified_at": row["verified_at"],
            "missing_columns": row["missing_columns"],
            "issues": row["issues"],
            "issue_count": row["issue_count"],
            "issues_truncated": row["issues_truncated"],
            "bad_row_count": row["bad_row_count"],
            "row_count": row["row_count"],
            "error": row["error"],
            "note": note,
            "original_name": None,
            "original_sha256": None,
        }
        if verified_rev is not None:
            publication = db.get_publication(conn, row["day"], verified_rev)
            if publication is not None:
                payload["original_name"] = publication["original_name"]
                payload["original_sha256"] = publication["original_sha256"]
        return payload

    def _blocked_reasons(self, conn, rehearsal, days):
        reasons = []
        if not days:
            reasons.append("本次演练没有入选日期")
        for entry in days:
            if entry["state"] == STATE_PASS:
                continue
            reasons.append(f"{entry['day']} 待复验：{entry['note']}")
        current = db.get_contract(conn, "settlement")
        if (
            current["version"] != rehearsal["base_settlement_version"]
            or current["fingerprint"] != rehearsal["base_settlement_fingerprint"]
        ):
            reasons.append("演练开始后结算契约已变更")
        return reasons

    def _evaluate(self, conn, columns, day):
        """Verify the candidate contract against the day's current original.

        A result of ``failed`` means the candidate was actually tried and the
        day's data does not satisfy it.  When verification could not be carried
        out at all (no publication, missing/unreadable original) the day is
        left ``pending`` so it can be re-verified later.
        """
        current_rev = db.day_revision(conn, day)
        if current_rev == 0:
            return _pending(None, "该日尚无正式发布，无法核验", None)
        publication = db.get_publication(conn, day, current_rev)
        if publication is None:
            return _pending(current_rev, "该日正式发布记录缺失，无法核验", None)
        try:
            raw = self.store.read_bytes(publication["original_sha256"])
        except Unavailable:
            return _pending(current_rev, "该日当前正式版的原件缺失，无法核验", None)
        try:
            parsed = convert.parse_csv_bytes(raw)
        except convert.CsvProblem:
            return _pending(current_rev, "该日当前正式版的原件无法解析，无法核验", None)

        outcome = convert.convert(parsed, columns)
        if outcome["status"] == "ok":
            return {
                "state": STATE_PASS,
                "verified_rev": current_rev,
                "missing_columns": [],
                "issues": [],
                "issue_count": 0,
                "bad_row_count": 0,
                "row_count": outcome["row_count"],
                "issues_truncated": False,
                "error": None,
            }
        issues = outcome["issues"]
        error = None
        if outcome["missing_columns"]:
            error = "缺少候选契约必需列：" + "、".join(outcome["missing_columns"])
        elif outcome["bad_row_count"]:
            error = f"{outcome['bad_row_count']} 行的整数列无法转换"
        return {
            "state": STATE_FAIL,
            "verified_rev": current_rev,
            "missing_columns": outcome["missing_columns"],
            "issues": issues[:_KEEP_ISSUES],
            "issue_count": len(issues),
            "bad_row_count": outcome["bad_row_count"],
            "row_count": outcome["row_count"],
            "issues_truncated": outcome["issues_truncated"],
            "error": error,
        }


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def _pending(rev, message, row_count):
    return {
        "state": STATE_PENDING,
        "verified_rev": rev,
        "missing_columns": [],
        "issues": [],
        "issue_count": 0,
        "bad_row_count": 0,
        "row_count": row_count,
        "issues_truncated": False,
        "error": message,
    }


def _clean_days(days):
    if isinstance(days, (str, bytes)) or not isinstance(days, (list, tuple)):
        raise AppError("请选择 1 至 7 个已发布日期", code="invalid_days")
    cleaned = []
    for day in days:
        cleaned.append(_check_day(day))
    unique = sorted(set(cleaned))
    if not MIN_DAYS <= len(unique) <= MAX_DAYS:
        raise AppError(
            f"请选择 {MIN_DAYS} 至 {MAX_DAYS} 个已发布日期（不重复）",
            code="invalid_days",
        )
    return unique


def _check_day(day):
    from datetime import date

    if (
        not isinstance(day, str)
        or len(day) != 10
        or not day[:4].isdigit()
        or day[4] != "-"
        or day[7] != "-"
        or not day[5:7].isdigit()
        or not day[8:].isdigit()
    ):
        raise AppError("日期格式必须为 YYYY-MM-DD", code="invalid_day")
    try:
        parsed = date.fromisoformat(day)
    except ValueError:
        raise AppError("日期不是有效日期", code="invalid_day") from None
    if parsed.isoformat() != day:
        raise AppError("日期格式必须为 YYYY-MM-DD", code="invalid_day")
    return day


def _current_revs(conn, days):
    if not days:
        return {}
    placeholders = ",".join("?" for _ in days)
    rows = conn.execute(
        f"SELECT day, current_rev FROM days WHERE day IN ({placeholders})", tuple(days)
    ).fetchall()
    return {row["day"]: int(row["current_rev"]) for row in rows}


def _summarise(days):
    counts = {STATE_PASS: 0, STATE_FAIL: 0, STATE_PENDING: 0}
    for entry in days:
        counts[entry["result"]] = counts.get(entry["result"], 0) + 1
    return {
        "days": len(days),
        "passed": counts[STATE_PASS],
        "failed": counts[STATE_FAIL],
        "pending": counts[STATE_PENDING],
    }


def _columns_or_empty(rehearsal):
    columns = rehearsal.get("candidate_columns")
    if isinstance(columns, str):
        columns = json.loads(columns)
    return columns
