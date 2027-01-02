from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

DB_PATH = Path(__file__).resolve().parent / "mathnote.db"

app = FastAPI(title="수학노트 (MathNote) API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content TEXT NOT NULL DEFAULT '',
                strokes_json TEXT NOT NULL DEFAULT '[]',
                images_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS unanswered_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                line_text TEXT NOT NULL UNIQUE,
                resolved_hint TEXT NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


init_db()


class StrokePoint(BaseModel):
    x: float
    y: float


class Stroke(BaseModel):
    id: str
    points: list[StrokePoint]


class NotePayload(BaseModel):
    content: str = ""
    strokes: list[Stroke] = Field(default_factory=list)
    images: dict[str, str] = Field(default_factory=dict)


class HintRequest(BaseModel):
    content: str = ""


class LineHint(BaseModel):
    lineIndex: int
    status: str  # "ok" | "check" | "question"
    hint: str


def _is_empty(content: str, strokes: list[Any], images: dict[str, str]) -> bool:
    return content.strip() == "" and len(strokes) == 0 and len(images) == 0


def _extract_first_line(content: str, strokes: list[Any], images: dict[str, str]) -> str:
    for raw_line in content.splitlines():
        cleaned = re.sub(r"\[\[img:[^\]]+\]\]", "", raw_line).strip()
        if cleaned:
            return cleaned[:80]
    if images:
        return "이미지 노트"
    if strokes:
        return "손글씨 노트"
    return "빈 노트"


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/notes")
def list_notes() -> list[dict[str, Any]]:
    with _get_conn() as conn:
        rows = conn.execute(
            "SELECT id, content, strokes_json, images_json, created_at, updated_at FROM notes ORDER BY updated_at DESC, id DESC"
        ).fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        strokes = json.loads(r["strokes_json"] or "[]")
        images = json.loads(r["images_json"] or "{}")
        if _is_empty(r["content"], strokes, images):
            continue
        result.append(
            {
                "id": r["id"],
                "first_line": _extract_first_line(r["content"], strokes, images),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
        )
    return result


@app.get("/api/notes/{note_id}")
def get_note(note_id: int) -> dict[str, Any]:
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT id, content, strokes_json, images_json, created_at, updated_at FROM notes WHERE id = ?",
            (note_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="노트를 찾을 수 없습니다.")
    return {
        "id": row["id"],
        "content": row["content"],
        "strokes": json.loads(row["strokes_json"] or "[]"),
        "images": json.loads(row["images_json"] or "{}"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@app.post("/api/notes")
def create_note(payload: NotePayload) -> dict[str, Any]:
    strokes_data = [s.model_dump() for s in payload.strokes]
    if _is_empty(payload.content, strokes_data, payload.images):
        raise HTTPException(status_code=400, detail="빈 노트는 저장하지 않습니다.")
    now = _now_iso()
    strokes_json = json.dumps(strokes_data, ensure_ascii=False)
    images_json = json.dumps(payload.images, ensure_ascii=False)
    with _get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO notes (content, strokes_json, images_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (payload.content, strokes_json, images_json, now, now),
        )
        conn.commit()
        note_id = cur.lastrowid
    return {
        "id": note_id,
        "content": payload.content,
        "strokes": strokes_data,
        "images": payload.images,
        "created_at": now,
        "updated_at": now,
    }


@app.put("/api/notes/{note_id}")
def update_note(note_id: int, payload: NotePayload) -> dict[str, Any]:
    strokes_data = [s.model_dump() for s in payload.strokes]
    strokes_json = json.dumps(strokes_data, ensure_ascii=False)
    images_json = json.dumps(payload.images, ensure_ascii=False)
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT id, content, strokes_json, images_json, created_at, updated_at FROM notes WHERE id = ?",
            (note_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="노트를 찾을 수 없습니다.")

        if _is_empty(payload.content, strokes_data, payload.images):
            conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
            conn.commit()
            return {"id": note_id, "deleted": True}

        changed = (
            row["content"] != payload.content
            or row["strokes_json"] != strokes_json
            or row["images_json"] != images_json
        )
        updated_at = _now_iso() if changed else row["updated_at"]
        if changed:
            conn.execute(
                """
                UPDATE notes
                SET content = ?, strokes_json = ?, images_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (payload.content, strokes_json, images_json, updated_at, note_id),
            )
            conn.commit()

    return {
        "id": note_id,
        "content": payload.content,
        "strokes": strokes_data,
        "images": payload.images,
        "created_at": row["created_at"],
        "updated_at": updated_at,
    }


def _safe_eval_arith(expr: str) -> float | None:
    cleaned = expr.replace("×", "*").replace("÷", "/").replace("−", "-").strip()
    if not re.fullmatch(r"[0-9+\-*/().\s]+", cleaned):
        return None
    try:
        val = eval(cleaned, {"__builtins__": {}}, {})  # noqa: S307
        if isinstance(val, (int, float)):
            return float(val)
    except Exception:
        return None
    return None


@app.post("/api/ai-hints")
def generate_hints(req: HintRequest) -> dict[str, list[LineHint]]:
    """
    정답을 직접 알려주지 않고, 사용자가 작성한 각 줄의 식/문장을 점검해
    타당한 단계와 다시 살펴볼 단계에 대한 짧은 힌트/질문을 반환합니다.
    """
    lines = req.content.splitlines()
    hints: list[LineHint] = []
    non_empty_indices = [
        i for i, ln in enumerate(lines)
        if re.sub(r"\[\[img:[^\]]+\]\]", "", ln).strip()
    ]

    if not non_empty_indices:
        return {"hints": []}

    for idx in non_empty_indices:
        line = re.sub(r"\[\[img:[^\]]+\]\]", "", lines[idx]).strip()
        if "=" in line:
            parts = line.split("=")
            if len(parts) == 2:
                lhs, rhs = parts[0].strip(), parts[1].strip()
                v_l = _safe_eval_arith(lhs)
                v_r = _safe_eval_arith(rhs)
                if v_l is not None and v_r is not None:
                    if abs(v_l - v_r) < 1e-9:
                        hints.append(
                            LineHint(
                                lineIndex=idx,
                                status="ok",
                                hint="등호 양쪽의 계산 값이 서로 같아 타당한 식입니다. 다음 단계로 이어가 보세요.",
                            )
                        )
                    else:
                        hints.append(
                            LineHint(
                                lineIndex=idx,
                                status="check",
                                hint="등호 왼쪽과 오른쪽의 계산 결과가 다릅니다. 연산 순서나 부호를 다시 확인해 볼까요?",
                            )
                        )
                    continue
            hints.append(
                LineHint(
                    lineIndex=idx,
                    status="question",
                    hint="이 등식에서 구하려는 미지수나 양변에 같은 연산을 적용한 근거를 한 번 더 점검해 보세요.",
                )
            )
        elif any(op in line for op in ("+", "-", "*", "/", "×", "÷")):
            hints.append(
                LineHint(
                    lineIndex=idx,
                    status="question",
                    hint="식의 계산 순서를 괄호나 곱셈·나눗셈 우선순위에 맞게 정리해 보면 다음 흐름이 보입니다.",
                )
            )
        elif idx == non_empty_indices[0]:
            hints.append(
                LineHint(
                    lineIndex=idx,
                    status="question",
                    hint="문제에서 주어진 조건과 구해야 할 목표를 먼저 밑줄이나 식으로 구분해 볼까요?",
                )
            )

    return {"hints": hints}


class UnansweredLine(BaseModel):
    lineIndex: int
    text: str


class FallbackRequest(BaseModel):
    lines: list[UnansweredLine] = Field(default_factory=list)


def _solve_on_server(text: str) -> tuple[str, str]:
    """클라이언트 LLM이 답변하지 못한 수식/문장을 서버에서 보강 추론합니다."""
    cleaned = re.sub(r"\[\[img:[^\]]+\]\]", "", text).strip()
    try:
        import sympy as sp  # type: ignore

        x, y = sp.symbols("x y")
        if "=" in cleaned:
            lhs_s, rhs_s = cleaned.split("=", 1)
            lhs_e = sp.sympify(lhs_s.replace("^", "**").replace("²", "**2"))
            rhs_e = sp.sympify(rhs_s.replace("^", "**").replace("²", "**2"))
            sol = sp.solve(sp.Eq(lhs_e, rhs_e), x)
            if sol:
                return ("ok", f"[서버 SymPy] 방정식의 해: x = {sol}")
        else:
            expr = sp.sympify(cleaned.replace("^", "**").replace("²", "**2"))
            factored = sp.factor(expr)
            if str(factored) != str(expr):
                return ("question", f"[서버 SymPy] 인수분해/정리 결과: {factored}")
            evaluated = sp.simplify(expr)
            return ("question", f"[서버 SymPy] 식 정리 결과: {evaluated}")
    except Exception:
        pass

    if any(k in cleaned for k in ("증명", "보여라", "성립함", "왜")):
        return (
            "question",
            "[서버 보강] 증명 문제는 ① 가정(주어진 조건)과 ② 결론(보여야 할 식)을 분리한 뒤, 정의나 반례로 연결해 보세요.",
        )
    if any(k in cleaned for k in ("최댓값", "최솟값", "최대", "최소")):
        return (
            "question",
            "[서버 보강] 최댓값·최솟값은 완전제곱식 변환, 산술·기하평균 부등식, 또는 도함수 f'(x)=0 지점에서 찾아보세요.",
        )
    return (
        "question",
        "[서버 보강] 주어진 문장/식에서 미지수를 정하고 조건을 등식이나 부등식으로 먼저 세워보세요.",
    )


@app.post("/api/llm-fallback")
def llm_fallback(req: FallbackRequest) -> dict[str, list[LineHint]]:
    """
    클라이언트(자체LLM/온디바이스LLM)가 답변하지 못한 줄을 서버에서 보강 처리하고
    unanswered_logs 테이블에 축적하여 LLM 성능을 지속적으로 향상시킵니다.
    """
    if not req.lines:
        return {"hints": []}

    now = _now_iso()
    hints: list[LineHint] = []

    with _get_conn() as conn:
        for item in req.lines:
            text = item.text.strip()
            if not text:
                continue
            row = conn.execute(
                "SELECT id, resolved_hint FROM unanswered_logs WHERE line_text = ?",
                (text,),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE unanswered_logs SET hit_count = hit_count + 1, updated_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                hints.append(
                    LineHint(
                        lineIndex=item.lineIndex,
                        status="question",
                        hint=row["resolved_hint"],
                    )
                )
            else:
                status, resolved = _solve_on_server(text)
                conn.execute(
                    """
                    INSERT INTO unanswered_logs (line_text, resolved_hint, hit_count, created_at, updated_at)
                    VALUES (?, ?, 1, ?, ?)
                    """,
                    (text, resolved, now, now),
                )
                hints.append(
                    LineHint(
                        lineIndex=item.lineIndex,
                        status=status,
                        hint=resolved,
                    )
                )
        conn.commit()

    return {"hints": hints}
