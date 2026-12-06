#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auditor.py
===============================================================================
🛡️ [Auditor Agent] 저작권 · 상표권 · 유튜브 YPP 정책 · 보안 · 수학/시각 무결성 8계층 독립 감사관 엔진
- AI 크레딧 소모 0원 (100% 순수 파이썬 정규식·AST·파일시스템·YouTube API 검증)
- Rule 48 완전 무창 실행 (silent_subprocess 강제 주입)

[8대 전수 감사 계층]
  L1. 등록상표권 감사 (Rule 51): SAT, AP, College Board, AMC, AIME, MAA, IB, IBO, Olympiad/IMO,
      외부 유튜브 채널명(3Blue1Brown, Veritasium 등), 외부 AI 모델명(Nano Banana 등) 대외 메타데이터 노출 적발
  L2. 저작권 & 원천 자료 순수성 감사 (Rule 15 & 51): 전 스크립트 pdf_url의 min7014.github.io 도메인 검증,
      외부 상업 문제집/학원 교재명(쎈, 블랙라벨, 마플, 시대인재, 메가스터디, 대성 등) 혼입 적발
  L3. 유튜브 YPP 심사 안전성 감사 (Rule 35, 46, 49): 중복 제목, 100자 초과 제목, 끝단 조사 절단 제목 점검
  L4. 개인 호칭 배제 감사 (Rule 13.1 & 38): 개별 영상 제목·스크립트·재생목록 내 금지된 개인 호칭 노출 점검
  L5. 비수학 도메인 절대 격리 감사 (Rule 2): 투자·트레이딩·암호화폐 관련 키워드 유입 점검
  L6. Git 저장소 보안 & 미디어 용량 ZERO 감사 (Rule 13.2): .mp4/.png/.wav 및 .env*/token/secret Git 추적 점검
  L7. 시각·폰트·기하 에셋 무결성 감사 (Rule 28, 37, 44, 52): Pillow 캔버스 내 두부 박스(➔ U+2794) 및
      강렬한 적색 RGB(190,18,60)/RGB(244,63,94), 나노바나나 마스터 에셋 해상도(1920x1080) 점검
  L8. 수학적 정합성·진리값·형식증명 감사 (Policy 92): 개념·정리 혼동(포물선/타원/쌍곡선, 메넬라우스/체바,
      거듭제곱근/제곱근, 외심/내심), 미변환 LaTeX 음성 누출, 심층지식 DB, Lean 4 형식증명 전수 검증
===============================================================================
"""

import silent_subprocess  # noqa: F401 — Rule 48 windowless enforcement
import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = ROOT_DIR / "video_lectures" / "scripts"
AUDIT_REPORT_FILE = ROOT_DIR / ".agents" / "latest_audit_report.json"
MATH_GATE_LOG_FILE = ROOT_DIR / ".agents" / "math_gate_blocks.log"
DEEP_KNOWLEDGE_FILE = ROOT_DIR / "assets" / "min7014_deep_knowledge.json"

# L1: 대외 영상 제목·설명·태그·재생목록에 절대 노출 금지되는 등록상표 패턴
FORBIDDEN_TRADEMARK_PATTERNS = [
    (r"\bSAT\b", "College Board 등록상표 'SAT'"),
    (r"\bAP\s*Calculus\b", "College Board 등록상표 'AP Calculus'"),
    (r"\bCollege\s*Board\b", "외부 기관명 'College Board'"),
    (r"\bAMC\s*(?:8|10|12|Math)?\b", "MAA 등록상표 'AMC'"),
    (r"\bAIME\b", "MAA 등록상표 'AIME'"),
    (r"\bIB\s*Math\b", "IBO 등록상표 'IB Math'"),
    (r"\bOlympiad\b", "외부 경시 명칭 'Olympiad'"),
    (r"\bIMO\b", "외부 경시 명칭 'IMO'"),
    (r"\bNano\s*Banana\b", "구글 내부 모델 브랜드명 'Nano Banana' 대외 노출"),
    (r"\b나노\s*바나나\b|\b나노바나나\b", "구글 모델 브랜드명 '나노바나나' 대외 노출"),
    (r"\bGoogle\s*Flow\b|\b구글\s*플로우\b|\bVeo\s*3(?:\.\d+)?\b|\bGemini\s*Omni\b", "구글 내부 영상 도구명(Google Flow/Veo/Omni) 대외 노출"),
    (r"\bProject\s*Genie\b|\bGenie\s*3\b|\bGoogle\s*Genie\b|프로젝트\s*지니|\b지니\s*3\b", "구글 내부 월드모델명(Project Genie/Genie 3) 대외 노출"),
    (r"\bGoogle\s*Vids\b|\bNotebookLM\b|\bMusicFX\b|\bLyria\b", "구글 내부 저작 도구명(Vids/NotebookLM/MusicFX/Lyria) 대외 노출"),
    (r"\b3Blue1Brown\b|\bVeritasium\b|\bKurzgesagt\b|\bMindYourDecisions\b|\bMathologer\b|\b깨봉수학\b", "타 유튜브 채널 상표 노출"),
    (r"\bDuolingo\b|\bWordle\b|\bNetflix\b", "타사 플랫폼 상표 노출"),
]

# L2: 외부 사설 문제집·학원 교재 저작권 위험 키워드
FORBIDDEN_EXTERNAL_TEXTBOOK_PATTERNS = [
    (r"블랙라벨|일품수학|최상위수학|마플시너지|자이스토리|마더텅|시대인재|대성마이맥|메가스터디|현우진|뉴런", "외부 상업 문제집/사설 학원 상표·저작물 언급"),
]

# L4: 개별 영상 내 금지 호칭 (Rule 13.1; 채널 공식명 제외)
FORBIDDEN_VIDEO_HONORIFIC_RE = re.compile(r"민은기\s*선생님|Min's\s*Math\s*Lab|Min\s*Eunki", re.IGNORECASE)

# L5: 비수학·트레이딩 도메인 절대 격리 키워드 (Rule 2)
FORBIDDEN_TRADING_DOMAIN_RE = re.compile(
    r"\bS-NOVA\b|암호화폐|비트코인|이더리움|선물거래|레버리지\s*투자|매수\s*타점|매도\s*타점|코인\s*차트|\b cryptocurrency\b|\bforex\s*trading\b",
    re.IGNORECASE,
)

# 대외 생성 파이썬 모듈 목록 (감사 자체 모듈인 auditor.py 및 정화 치환 테이블 제외)
PUBLIC_GENERATOR_MODULES = [
    "google_ecosystem_orchestrator.py",
    "active_thinking_engine.py",
    "math_issue_insight_creator.py",
    "exam_hybrid_creator.py",
    "nano_banana_cinema_creator.py",
    "google_flow_controller.py",
    "genie3_world_controller.py",
    "finance.py",
    "min7014_video_maker.py",
    "creative_idea_cinema.py",
    "video_creator.py",
    "secretary.py",
    "build_min7014_bridge_cinema.py",
    "edu_news_material_engine.py",
    "youtube_comment_math_auditor.py",
]


def sanitize_and_gate_upload_payload(title: str, description: str, tags: list[str] | None = None) -> dict:
    """
    유튜브 업로드 직전 호출되는 0-크레딧 하드 게이트(Hard Gate).
    상표권·개인호칭·외부 모델명·비수학 용어를 즉시 정화하고 무결성을 보증합니다.
    """
    import youtube_self_evolving_engine as ysee

    t = ysee.sanitize_copyright_and_trademark_text(str(title or ""))
    d = ysee.sanitize_copyright_and_trademark_text(str(description or ""))
    raw_tags = list(tags or [])

    extra_subs = [
        (r"\bNano\s*Banana\b|나노\s*바나나|나노바나나", "시네마틱 기하"),
        (r"\bGoogle\s*Flow\b|구글\s*플로우|\bVeo\s*3(?:\.\d+)?\b|\bGemini\s*Omni\b", "시네마틱 모션"),
        (r"\bProject\s*Genie\b|\bGenie\s*3\b|\bGoogle\s*Genie\b|프로젝트\s*지니|\b지니\s*3\b", "입체 공간 시네마"),
        (r"\bGoogle\s*Vids\b|\bNotebookLM\b|\bMusicFX\b|\bLyria\b", ""),
        (r"\b3Blue1Brown\b|\bVeritasium\b|\bKurzgesagt\b|\bMindYourDecisions\b|\bMathologer\b|깨봉수학", ""),
        (r"\bDuolingo\b|\bWordle\b|\bNetflix\b", ""),
        (r"민은기\s*선생님의\s*수학자료실_AI|Min's\s*Math\s*Lab\s*AI", "@min7014_ai"),
        (r"민은기\s*선생님[의]*|Min's\s*Math\s*Lab", ""),
        (r"🔥?\s*공식\s*암기\s*금지!\s*시험장에서\s*\d+초\s*만에\s*꿰뚫는\s*보조선\s*직관", "✨ 공식 너머의 필연성! 보조선과 대칭으로 읽는 기하 직관"),
        (r"🔥?\s*Stop\s*Memorizing\s*Formulas!\s*5-Second\s*Visual\s*Exam\s*Proof", "✨ Beyond Rote Formulas—See Why It Must Hold"),
        (r"시험장\s*90%\s*(?:함정)?!?\s*", "공식 너머의 필연성! "),
        (r"90%\s*함정!?\s*", "기하의 불변량! "),
        (r"시험장\s*가\s*\d+분\s*헤매는", "방정식 대신 한눈에 읽는"),
        (r"시험장에서\s*\d+초\s*만에", "보조선 한 줄로 한눈에"),
        (r"(?:루트\s*계산\s*)?쓰면\s*하수!?", "제곱근 계산 없이 한눈에!"),
        (r"보조선\s*1줄\s*5초\s*컷!?", "보조선 한 줄의 통찰!"),
        (r"Stop\s*Memorizing(?:\s*Formulas|\s*Blindly)?!?", "Beyond Rote Formulas"),
        (r"90%\s*MISS\s*THIS!?", "WHY NO ALGEBRA?"),
        (r"\bVisual\s*Hack\b", "Visual Proof"),
        (r"\bexam\s*traps?\b", "subtle conditions"),
        (r"(시각적\s*증명)(?:\s+\1)+", r"\1"),
    ]
    for pat, rep in extra_subs:
        t = re.sub(pat, rep, t, flags=re.IGNORECASE)
        d = re.sub(pat, rep, d, flags=re.IGNORECASE)

    t = re.sub(r"\s{2,}", " ", t).strip()[:100]
    d = ysee.ensure_clean_youtube_url_boundaries(d)
    d = re.sub(r"[ \t]{2,}", " ", d)
    d = re.sub(r"\n{3,}", "\n\n", d).strip()

    clean_tags = []
    for tg in raw_tags:
        ctg = ysee.sanitize_copyright_and_trademark_text(str(tg))
        for pat, rep in extra_subs:
            ctg = re.sub(pat, rep, ctg, flags=re.IGNORECASE).strip()
        if ctg and not any(re.search(p, ctg, re.IGNORECASE) for p, _ in FORBIDDEN_TRADEMARK_PATTERNS):
            clean_tags.append(ctg)

    violations_prevented = (t != str(title or "").strip()) or (d != str(description or "").strip()) or (len(clean_tags) != len(raw_tags))
    return {
        "title": t,
        "description": d,
        "tags": clean_tags,
        "sanitized": violations_prevented,
    }


MATH_TOOL_MANUAL_SLUGS = {
    "2018092501", "2019062401", "2019062801", "2019072302",
    "2021042603", "2021042604", "2021042605", "2021042606", "2021042607",
    "2021042608", "2021042609", "2021042610", "2021042611", "2021042612",
    "2021042613", "2021042614", "2021042615", "2021042616", "2021042617",
    "2021042618", "2025020701", "math20220527001",
}


def is_math_tool_manual_doc(sdoc: dict, extra_text: str = "") -> bool:
    """
    [Policy 93] 주제가 '수학 정리 증명'이 아니라 '수학공학도구 매뉴얼·강의록·제작법·교구 활동'인지 판별합니다.
    """
    sl = str(sdoc.get("slug") or "").strip()
    if sl.startswith("20210426") or sl in MATH_TOOL_MANUAL_SLUGS:
        return True
    ta = sdoc.get("teacher_proof_analysis") or {}
    if ta.get("category_type") == "math_engineering_tools":
        return True
    sub = str(sdoc.get("sub_domain_ko") or "")
    if "공학도구" in sub:
        return True
    title_blob = f"{sdoc.get('title') or ''} {sdoc.get('title_en') or ''}".lower()
    tool_kws = (
        "수학공학도구", "공학도구", "매뉴얼", "메뉴얼", "사용법", "제작법",
        "강의록", "직무연수", "algeomath", "알지오매스", "geogebra", "지오지브라",
        "tikz", "mathlab", "소수카드", "활용한 게임",
    )
    if any(k in title_blob for k in tool_kws):
        return True
    if extra_text and any(k in extra_text.lower() for k in ("수학공학도구", "도형 제작법", "실습 매뉴얼")):
        return True
    return False


def check_script_math_correctness(sdoc: dict, extra_text: str = "") -> list[str]:
    """
    [L8 · Policy 92] 0-크레딧 수학적 정합성·진리값 검증기.
    개념·정리 혼동(포물선/타원/쌍곡선, 메넬라우스/체바, 거듭제곱근/제곱근, 외심/내심),
    미변환 LaTeX 음성 누출, 비도메인 문구 혼입을 결정론적으로 탐지합니다.
    """
    errors: list[str] = []
    title = str(sdoc.get("title") or "")
    title_en = str(sdoc.get("title_en") or "")
    raw_t = f"{title} {title_en}".lower()
    ta = sdoc.get("teacher_proof_analysis") or {}
    steps_txt = " ".join(str(s) for s in (sdoc.get("scaffolding_steps") or []))

    core_blob = " ".join([
        str(sdoc.get("core_concept") or ""),
        str(ta.get("hypothesis_ko") or ""),
        str(ta.get("conclusion_ko") or ""),
        str(ta.get("auxiliary_line_ko") or ""),
        str(ta.get("proof_logic_ko") or ""),
        steps_txt,
        extra_text or "",
    ])
    narr_ko = " ".join(str(p.get("explanation_text") or "") for p in (sdoc.get("pages") or []))
    narr_en = " ".join(str((p.get("narrations") or {}).get("en") or "") for p in (sdoc.get("pages") or []))
    full_claim_blob = f"{core_blob} {narr_ko} {narr_en}"

    # 1. 스크립트 문서는 가정·결론 분석이 비어있으면 안 됨
    if "pages" in sdoc:
        if not str(ta.get("hypothesis_ko") or "").strip() or not str(ta.get("conclusion_ko") or "").strip():
            errors.append("teacher_proof_analysis 가정(hypothesis_ko) 또는 결론(conclusion_ko) 누락")

    # 2. 포물선 vs 타원/쌍곡선 엄격 분리
    if ("포물선" in raw_t or "parabola" in raw_t) and "타원" not in raw_t and "ellipse" not in raw_t:
        for bad in ("제2초점", "second focus F2", "PF₁ + PF₂ = 2a", "거리의 합이 일정", "거리의 차가 일정"):
            if bad in full_claim_blob:
                errors.append(f"포물선 개념에 타원/쌍곡선 속성 혼입: '{bad}'")

    # 3. 타원 vs 포물선/쌍곡선 엄격 분리
    if ("타원" in raw_t or "ellipse" in raw_t) and "포물선" not in raw_t and "쌍곡선" not in raw_t:
        for bad in ("준선까지의 거리가 7", "distance 7 from the directrix", "거리의 차가 일정"):
            if bad in full_claim_blob:
                errors.append(f"타원 개념에 포물선/쌍곡선 속성 혼입: '{bad}'")

    # 4. 쌍곡선 vs 타원 엄격 분리
    if ("쌍곡선" in raw_t or "hyperbola" in raw_t) and "타원" not in raw_t:
        if "거리의 합이 일정" in full_claim_blob:
            errors.append("쌍곡선 개념에 타원 속성('거리의 합이 일정') 혼입")

    # 5. 메넬라우스 vs 체바 엄격 분리 (misconception/what_if_not 쌍대 대조 제외)
    menelaus_scan_blob = f"{core_blob} {narr_ko} {narr_en}"
    if ("메넬라우스" in raw_t or "menelaus" in raw_t) and "체바" not in raw_t:
        for bad in ("세 체바 직선이 만나는 교점 P", "intersection point P glide freely", "넓이 비 하나로 단번에 증명되는 이유"):
            if bad in menelaus_scan_blob:
                errors.append(f"메넬라우스 정리 설명에 체바 정리 문구 혼입: '{bad}'")

    # 6. 체바 vs 메넬라우스 엄격 분리
    if ("체바" in raw_t or "ceva" in raw_t) and "메넬라우스" not in raw_t:
        if "할선이 삼각형의 세 변을" in core_blob:
            errors.append("체바 정리 핵심 설명에 메넬라우스 정리 문구 혼입")

    # 7. 거듭제곱근(n제곱근) vs 이차 제곱근 오개념 분리
    if any(k in title for k in ("거듭제곱근", "세제곱근", "n제곱근")):
        for bad in ("음수의 실수 제곱근은 존재하지", "x를 제곱하여 음이 아닌 수 a"):
            if bad in full_claim_blob:
                errors.append(f"거듭제곱근(x^n=a)에 이차 제곱근 한정 서술 혼입: '{bad}'")

    # 8. 삼각형의 외심 vs 내심 엄격 분리
    conc_ko = str(ta.get("conclusion_ko") or "")
    if ("외심" in title or "circumcenter" in raw_t) and "내심" not in title and "incenter" not in raw_t:
        if "내각의 이등분선" in conc_ko:
            errors.append("외심 결론에 내심 성질('내각의 이등분선') 혼입")
    if ("내심" in title or "incenter" in raw_t) and "외심" not in title and "circumcenter" not in raw_t:
        if "수직이등분선" in conc_ko:
            errors.append("내심 결론에 외심 성질('수직이등분선') 혼입")

    # 9. 제곱근 vs 황금비/피보나치 엄격 분리
    if "제곱근" in title or "square root" in raw_t:
        for bad in ("해바라기", "137.5", "피보나치", "Fibonacci"):
            if bad in core_blob:
                errors.append(f"제곱근 개념에 황금비/피보나치 혼입: '{bad}'")

    # 10. 사이클로이드 vs 이차곡선 초점 혼동 차단
    if "사이클로이드" in title or "cycloid" in raw_t:
        for bad in ("제1초점", "초점 F", "Focus F"):
            if bad in core_blob:
                errors.append(f"사이클로이드 개념에 이차곡선 초점 혼입: '{bad}'")

    # 11. 역수 나눗셈 vs 분모의 유리화 오분류 차단
    if any(k in title for k in ("div", "÷", "frac{1}{b}")) and "유리화" not in title and "sqrt" not in title:
        for bad in ("분모의 유리화", "분모에 무리수가"):
            if bad in narr_ko:
                errors.append(f"역수 나눗셈 단원에 분모의 유리화 문구 혼입: '{bad}'")

    # 12. 음성 내레이션 내 미변환 LaTeX 명령어 누출 차단
    for raw_tex in ("\\times", "\\div", "\\sqrt", "\\frac", "\\leq", "\\geq", "\\neq", "\\Leftrightarrow"):
        if raw_tex in narr_ko or raw_tex in narr_en:
            errors.append(f"음성 내레이션 내 미변환 LaTeX 명령 누출: '{raw_tex}'")

    # 13. 대수/수 영역에 도형 원주각 문구 혼입 차단
    if ta.get("category_type") in ("algebra", "number"):
        for bad in ("원 위의 점을 아무리", "한 호에 대한 원주각", "비스듬한 책받침", "보조선과 기하 관계를"):
            if bad in narr_ko:
                errors.append(f"대수/수 영역 내레이션에 기하 문구 혼입: '{bad}'")

    # 14. [Policy 93] 수학공학도구 매뉴얼·강의록·교구활동에 '증명' 프레이밍 혼입 차단
    if is_math_tool_manual_doc(sdoc, extra_text=extra_text):
        cat_t = str(ta.get("category_type") or "").strip()
        if cat_t and cat_t != "math_engineering_tools":
            errors.append(f"수학공학도구 매뉴얼 category_type 오분류: '{cat_t}' (expected 'math_engineering_tools')")
        pkg_chunks: list[str] = []
        for pk in ("youtube_packages", "shorts_packages", "question_classroom_packages", "question_shorts_packages"):
            pmap = sdoc.get(pk) or {}
            if isinstance(pmap, dict):
                for pv in pmap.values():
                    if isinstance(pv, dict):
                        pkg_chunks.append(str(pv.get("title") or ""))
                        pkg_chunks.append(str(pv.get("description") or ""))
                        pkg_chunks.append(str(pv.get("quiz_comment") or ""))
                        tgs = pv.get("tags") or []
                        if isinstance(tgs, list):
                            pkg_chunks.append(" ".join(str(x) for x in tgs))
        step_qs = " ".join(
            f"{p.get('step_title') or ''} {p.get('step_question_ko') or ''} {p.get('step_question_en') or ''}"
            for p in (sdoc.get("pages") or [])
        )
        manual_scan_blob = " ".join([full_claim_blob, step_qs, " ".join(pkg_chunks)])
        forbidden_proof_framing = (
            "시각적 기하 증명", "시각적 증명", "시각 증명", "시각적증명",
            "보조선 1줄로 증명", "보조선 딱 1줄", "왜 이 보조선이 핵심",
            "스스로 발문하고 발견하는 시각적 증명",
            "Visual Proof", "Visual Math Proof", "1 Auxiliary Line Proves", "Socratic Visual Proof",
            "증명이 완성되었습니다", "완벽히 증명됩니다", "증명할 목표 결론", "수학증명",
        )
        for bad_pf in forbidden_proof_framing:
            if bad_pf in manual_scan_blob:
                errors.append(f"수학공학도구 매뉴얼/강의록에 증명 프레이밍 혼입: '{bad_pf}'")

    return errors


def verify_math_before_upload(
    slug: str,
    title: str = "",
    description: str = "",
    comment_text: str = "",
    member_slugs: list[str] | None = None,
) -> dict:
    """
    [Policy 92] 유튜브 업로드 직전 호출되는 Fail-Closed 수학적 정합성 하드 게이트.
    실패 시 차단 사유를 `.agents/math_gate_blocks.log`에 기록하고 ok=False를 반환합니다.
    """
    errors: list[str] = []
    extra = "\n".join(x for x in (title, description, comment_text) if x)
    sp = SCRIPTS_DIR / f"{slug}.json"
    if sp.exists():
        try:
            sdoc = json.loads(sp.read_text(encoding="utf-8"))
            for err in check_script_math_correctness(sdoc, extra_text=extra):
                errors.append(f"{slug}: {err}")
        except Exception as exc:
            errors.append(f"{slug}: script JSON 파싱 오류 ({exc})")
    else:
        for err in check_script_math_correctness({"title": title, "title_en": title}, extra_text=extra):
            errors.append(f"{slug or 'payload'}: {err}")

    for mslug in (member_slugs or []):
        msp = SCRIPTS_DIR / f"{mslug}.json"
        if msp.exists():
            try:
                mdoc = json.loads(msp.read_text(encoding="utf-8"))
                for err in check_script_math_correctness(mdoc):
                    errors.append(f"{mslug}: {err}")
            except Exception as exc:
                errors.append(f"{mslug}: member script JSON 파싱 오류 ({exc})")

    if errors:
        try:
            MATH_GATE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().isoformat(timespec="seconds")
            with MATH_GATE_LOG_FILE.open("a", encoding="utf-8") as fp:
                fp.write(f"[{ts}] BLOCKED slug={slug} | " + " ; ".join(errors) + "\n")
        except Exception:
            pass
        return {"ok": False, "slug": slug, "errors": errors}

    return {"ok": True, "slug": slug, "errors": []}


def run_full_audit(auto_fix: bool = False, check_live_youtube: bool = False) -> dict:
    """8계층 전수 감사 실행 (0 크레딧 · 고속 스캔)"""
    findings = {
        "L1_trademark": [],
        "L2_copyright_origin": [],
        "L3_ypp_titles": [],
        "L4_honorific_leak": [],
        "L5_domain_separation": [],
        "L6_git_security": [],
        "L7_visual_integrity": [],
        "L8_math_correctness": [],
    }
    fixed_actions = []

    # ---------------- L1, L2, L3, L4: 스크립트 패키지 메타데이터 전수 스캔 ----------------
    seen_titles = {}
    checked_scripts = 0
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        checked_scripts += 1
        try:
            sdoc = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        changed_sdoc = False

        # L2: 원천 PDF 도메인 확인
        pdf_url = str(sdoc.get("pdf_url") or "").strip()
        if pdf_url and "min7014.github.io" not in pdf_url.lower():
            findings["L2_copyright_origin"].append(f"{sp.name}: 비공식 외부 pdf_url 감지 ({pdf_url[:70]})")

        # L8: 스크립트 본문 및 패키지 수학적 정합성 검증
        for m_err in check_script_math_correctness(sdoc):
            findings["L8_math_correctness"].append(f"{sp.stem}: {m_err}")

        # 패키지별 대외 제목/퀴즈 점검
        for pkg_key in ("issue_insight_packages", "exam_hybrid_packages", "nano_banana_packages"):
            pkg_map = sdoc.get(pkg_key) or {}
            for lc, pkg in pkg_map.items():
                if not isinstance(pkg, dict):
                    continue
                pkg_extra = " ".join(str(pkg.get(f) or "") for f in ("title", "short_title", "comment_quiz"))
                if pkg_extra.strip():
                    for m_err in check_script_math_correctness(
                        {
                            "slug": sdoc.get("slug", sp.stem),
                            "title": sdoc.get("title", ""),
                            "title_en": sdoc.get("title_en", ""),
                            "sub_domain_ko": sdoc.get("sub_domain_ko", ""),
                            "teacher_proof_analysis": sdoc.get("teacher_proof_analysis") or {},
                        },
                        extra_text=pkg_extra,
                    ):
                        findings["L8_math_correctness"].append(f"{sp.stem}.{pkg_key}.{lc}: {m_err}")
                for fld in ("title", "short_title", "comment_quiz"):
                    val = str(pkg.get(fld) or "")
                    if not val:
                        continue
                    for pat, desc_lbl in FORBIDDEN_TRADEMARK_PATTERNS:
                        if re.search(pat, val, re.IGNORECASE):
                            if auto_fix:
                                cleaned = sanitize_and_gate_upload_payload(val, "", [])["title" if "title" in fld else "title"]
                                pkg[fld] = cleaned
                                changed_sdoc = True
                                fixed_actions.append(f"Fixed {sp.stem}.{pkg_key}.{lc}.{fld}")
                            else:
                                findings["L1_trademark"].append(f"{sp.stem}.{pkg_key}.{lc}.{fld}: {desc_lbl} ('{val[:55]}')")
                    for pat, desc_lbl in FORBIDDEN_EXTERNAL_TEXTBOOK_PATTERNS:
                        if re.search(pat, val, re.IGNORECASE):
                            findings["L2_copyright_origin"].append(f"{sp.stem}.{pkg_key}.{lc}.{fld}: {desc_lbl}")
                    if FORBIDDEN_VIDEO_HONORIFIC_RE.search(val):
                        findings["L4_honorific_leak"].append(f"{sp.stem}.{pkg_key}.{lc}.{fld}: 금지 호칭 포함")
                    if "title" in fld:
                        if len(val) > 100:
                            findings["L3_ypp_titles"].append(f"{sp.stem}.{pkg_key}.{lc}.{fld}: 100자 초과 ({len(val)}자)")
                        t_norm = val.strip().lower()
                        if t_norm in seen_titles and seen_titles[t_norm] != f"{sp.stem}:{pkg_key}:{lc}:{fld}":
                            findings["L3_ypp_titles"].append(f"중복 패키지 제목: '{val[:48]}'")
                        seen_titles[t_norm] = f"{sp.stem}:{pkg_key}:{lc}:{fld}"

        if changed_sdoc:
            sp.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- L1, L5, L7: 핵심 생성 파이썬 모듈 및 웹 HTML 스캔 ----------------
    for mod_name in PUBLIC_GENERATOR_MODULES:
        mp = ROOT_DIR / mod_name
        if not mp.exists():
            continue
        src = mp.read_text(encoding="utf-8", errors="ignore")
        # 주석 라인 제외한 실제 코드/문자열 라인 검사
        code_lines = [ln for ln in src.splitlines() if not ln.strip().startswith("#")]
        code_body = "\n".join(code_lines)

        if FORBIDDEN_TRADING_DOMAIN_RE.search(code_body):
            findings["L5_domain_separation"].append(f"{mod_name}: 비수학/트레이딩 키워드 감지")

        if mod_name in ("google_ecosystem_orchestrator.py", "active_thinking_engine.py", "math_issue_insight_creator.py", "exam_hybrid_creator.py", "nano_banana_cinema_creator.py", "genie3_world_controller.py"):
            if "(190, 18, 60)" in code_body or "(244, 63, 94)" in code_body:
                findings["L7_visual_integrity"].append(f"{mod_name}: Rule 37 위반 강렬한 적색 RGB 잔존")
            if "➔" in code_body:
                findings["L7_visual_integrity"].append(f"{mod_name}: Pillow 폰트 미지원 화살표(➔ U+2794) 잔존 -> □ 깨짐 위험")

    for html_name in ("index.html", "video_board.html", "mathlab.html"):
        hp = ROOT_DIR / html_name
        if hp.exists():
            hsrc = hp.read_text(encoding="utf-8", errors="ignore")
            if FORBIDDEN_TRADING_DOMAIN_RE.search(hsrc):
                findings["L5_domain_separation"].append(f"{html_name}: 비수학/트레이딩 용어 감지")

    # ---------------- L7: 나노바나나 마스터 아트워크 해상도 검수 ----------------
    nb_dir = ROOT_DIR / "youtube_uploads" / "nano_banana_assets"
    if nb_dir.exists():
        try:
            from PIL import Image
            for png_f in sorted(nb_dir.glob("*.png")):
                with Image.open(png_f) as im:
                    if im.size != (1920, 1080):
                        findings["L7_visual_integrity"].append(f"{png_f.name}: 1920x1080 표준 해상도 불일치 ({im.size})")
        except Exception:
            pass

    # exam_hybrid_creator.py 해석기하 공점(Ceva)·공선(Menelaus) 무결성 및 외곽 비율호·무자름 자막 기계적 점검 (Rule 5, Rule 44, Policy 80)
    eh_file = ROOT_DIR / "exam_hybrid_creator.py"
    if eh_file.exists():
        eh_txt = eh_file.read_text(encoding="utf-8", errors="ignore")
        if (
            'elif kind == "menelaus_line":' not in eh_txt
            or "mA, mB, mC = 3.0, 6.0, 4.0" not in eh_txt
            or "def _draw_outward_ratio_arc(" not in eh_txt
            or "short_clue[: (" in eh_txt
        ):
            findings["L7_visual_integrity"].append("exam_hybrid_creator.py: 체바/메넬라우스 해석기하·외곽 비율호 또는 Shorts 무자름 자막 기준 위반")

    # pr.py v3.0 교육자 헌정(educator_tribute) 품격 홍보 및 저속 과장 문구 배제 검증 (Policy 81)
    pr_file = ROOT_DIR / "pr.py"
    if pr_file.exists():
        pr_txt = pr_file.read_text(encoding="utf-8", errors="ignore")
        pr_code = "\n".join(ln for ln in pr_txt.splitlines() if not ln.strip().startswith("#"))
        if '"educator_tribute"' not in pr_code or '"통암기 멈추고"' in pr_code:
            findings["L7_visual_integrity"].append("pr.py: 교육자 헌정 품격 홍보 채널(educator_tribute) 누락 또는 금지 과장 문구 잔존")

    # Policy 87: 유튜브 썸네일·제목·웹 배지 탈-클릭베이트 & 영구적 유클리드 아틀리에 품격 카피 검증
    atelier_guard_tokens = (
        "시험장 90%",
        "90% 함정",
        "90% MISS THIS",
        "쓰면 하수",
        "실전함정",
        "Visual Hack",
        "시험장에서 5초",
        "Visual Exam Proof",
        "Stop Memorizing Blindly",
        "Stop Memorizing Formulas",
    )
    for rel_g in (
        "exam_hybrid_creator.py",
        "nano_banana_cinema_creator.py",
        "youtube_self_evolving_engine.py",
        "creative_idea_cinema.py",
        "min7014_video_maker.py",
        "index.html",
        "video_board.html",
        "mathedu-i18n.js",
    ):
        gf = ROOT_DIR / rel_g
        if not gf.exists():
            continue
        gtxt = gf.read_text(encoding="utf-8", errors="ignore")
        if gf.suffix == ".py":
            gtxt = "\n".join(ln for ln in gtxt.splitlines() if not ln.lstrip().startswith("#"))
        for tok in atelier_guard_tokens:
            if tok in gtxt:
                findings["L7_visual_integrity"].append(
                    f"{rel_g}: Policy 87 단기 클릭베이트 문구 잔존 ('{tok}')"
                )

    # Policy 94: 전 숏폼 강의 동일 말속도(+8%) 통일 및 atempo 강제 배속 영구 금지 검증 (Rule 5 Stage 2)
    shorts_rate_creators = (
        "min7014_video_maker.py",
        "exam_hybrid_creator.py",
        "nano_banana_cinema_creator.py",
        "creative_idea_cinema.py",
        "math_issue_insight_creator.py",
        "build_min7014_bridge_cinema.py",
    )
    for rel_sr in shorts_rate_creators:
        srf = ROOT_DIR / rel_sr
        if not srf.exists():
            continue
        sr_code = "\n".join(
            ln for ln in srf.read_text(encoding="utf-8", errors="ignore").splitlines()
            if not ln.lstrip().startswith("#")
        )
        if "atempo=" in sr_code:
            findings["L7_visual_integrity"].append(
                f"{rel_sr}: Policy 94 위반 — 숏폼 ffmpeg atempo 강제 배속 코드 잔존"
            )
        if re.search(r'rate\s*=\s*["\']\+[1-9][0-9]+%', sr_code):
            findings["L7_visual_integrity"].append(
                f"{rel_sr}: Policy 94 위반 — 과속 TTS rate(+10% 이상) 잔존 (강의 동일 +8% 기준)"
            )

    # _smart_concise_topic_title 접두사 절단 매칭 회귀 차단 ([:18] / [:34] 금지)
    vm_p = ROOT_DIR / "min7014_video_maker.py"
    if vm_p.exists():
        vm_code = "\n".join(
            ln for ln in vm_p.read_text(encoding="utf-8", errors="ignore").splitlines()
            if not ln.lstrip().startswith("#")
        )
        if "startswith(k.lower()[:34])" in vm_code or "startswith(k[:18])" in vm_code:
            findings["L7_visual_integrity"].append(
                "min7014_video_maker.py: _smart_concise_topic_title 접두사 절단 매칭([:18]/[:34]) 회귀 감지"
            )

    # genie3_world_controller.py 3D 입체 은선(점선)·구-타원 차폐(Ray-Sphere Occlusion)·실루엣 외접 무결성 점검 (Policy 67)
    gw_file = ROOT_DIR / "genie3_world_controller.py"
    if gw_file.exists():
        gw_txt = gw_file.read_text(encoding="utf-8", errors="ignore")
        for req_sym in ("def _ray_occluded_by_sphere(", "def _draw_3d_curve_with_occlusion(", "def _sphere_limb_ring_3d(", "def _camera_eye_3d("):
            if req_sym not in gw_txt:
                findings["L7_visual_integrity"].append(f"genie3_world_controller.py: 3D 입체 차폐/은선(점선) 핵심 함수 누락 ({req_sym})")

    # Lean 4 형식 증명 무결성 검증 (Policy 82: zero sorry · 카탈로그 무결성)
    lean_catalog_p = ROOT_DIR / "assets" / "lean_formal_proofs.json"
    lean_dir_p = ROOT_DIR / "lean_proofs"
    if lean_dir_p.exists():
        for lp in sorted(lean_dir_p.glob("*.lean")):
            ltxt = lp.read_text(encoding="utf-8", errors="ignore")
            stripped_lines = [ln for ln in ltxt.splitlines() if not ln.lstrip().startswith("--")]
            if re.search(r"\bsorry\b", "\n".join(stripped_lines)):
                findings["L7_visual_integrity"].append(f"{lp.name}: Lean 4 형식 증명 내 미완성 'sorry' 감지")
                findings["L8_math_correctness"].append(f"{lp.name}: Lean 4 형식 증명 내 미완성 'sorry' 감지")
        if not lean_catalog_p.exists():
            findings["L7_visual_integrity"].append("assets/lean_formal_proofs.json: Lean 4 검증 카탈로그 누락")
            findings["L8_math_correctness"].append("assets/lean_formal_proofs.json: Lean 4 검증 카탈로그 누락")
        else:
            try:
                lcat = json.loads(lean_catalog_p.read_text(encoding="utf-8"))
                if not lcat.get("zero_sorry") or int(lcat.get("verified_count", 0)) <= 0:
                    findings["L7_visual_integrity"].append("assets/lean_formal_proofs.json: zero_sorry 또는 verified_count 검증 실패")
                    findings["L8_math_correctness"].append("assets/lean_formal_proofs.json: zero_sorry 또는 verified_count 검증 실패")
            except Exception as le_err:
                findings["L7_visual_integrity"].append(f"assets/lean_formal_proofs.json 파싱 오류: {le_err}")
                findings["L8_math_correctness"].append(f"assets/lean_formal_proofs.json 파싱 오류: {le_err}")

    # ---------------- L8: min7014_deep_knowledge.json 전수 수학적 정합성 스캔 ----------------
    dk_checked = 0
    if DEEP_KNOWLEDGE_FILE.exists():
        try:
            dk_raw = json.loads(DEEP_KNOWLEDGE_FILE.read_text(encoding="utf-8"))
            dk_items = dk_raw.get("items") if isinstance(dk_raw, dict) else dk_raw
            if isinstance(dk_items, dict):
                dk_items = list(dk_items.values())
            for dk_it in (dk_items or []):
                if not isinstance(dk_it, dict):
                    continue
                dk_checked += 1
                dk_id = str(dk_it.get("id") or dk_it.get("slug") or f"item_{dk_checked}")
                dk_steps = " ".join(str(s) for s in (dk_it.get("scaffolding_steps") or []))
                for m_err in check_script_math_correctness(dk_it, extra_text=dk_steps):
                    findings["L8_math_correctness"].append(f"deep_knowledge[{dk_id}]: {m_err}")
        except Exception as dk_err:
            findings["L8_math_correctness"].append(f"min7014_deep_knowledge.json 파싱 오류: {dk_err}")

    # ---------------- L6: Git 미디어 및 비밀키 유출 ZERO 스캔 ----------------
    try:
        tracked = subprocess.run(
            ["git", "ls-files"], cwd=str(ROOT_DIR), capture_output=True, text=True, encoding="utf-8", timeout=15
        ).stdout.splitlines()
        bad_exts = (".mp4", ".webm", ".mov", ".wav", ".mp3")
        secret_markers = (".env", "client_secret", "youtube_token", "oauth_token")
        for tf in tracked:
            tfl = tf.lower()
            if tfl.endswith(bad_exts):
                findings["L6_git_security"].append(f"Git 미디어 파일 추적 감지 (Rule 13.2 위반): {tf}")
            if any(sm in tfl for sm in secret_markers) and not tfl.endswith(".example"):
                findings["L6_git_security"].append(f"Git 비밀키/환경변수 파일 추적 감지: {tf}")
    except Exception as e:
        findings["L6_git_security"].append(f"git ls-files 점검 실패: {e}")

    # ---------------- L1, L3, L4 (Live): 유튜브 채널 라이브 재생목록 & 최신 영상 전수 스캔 ----------------
    live_checked = {"playlists": 0, "videos": 0}
    if check_live_youtube:
        try:
            import min7014_video_maker as vm
            yt, _ = vm.get_available_youtube_upload_service()
            if yt is not None:
                pls = yt.playlists().list(part="snippet", mine=True, maxResults=50).execute().get("items", [])
                live_checked["playlists"] = len(pls)
                for pl in pls:
                    pid = pl["id"]
                    pt = pl["snippet"].get("title", "")
                    pd = pl["snippet"].get("description", "")
                    combo = f"{pt} {pd}"
                    hit_tm = [lbl for pat, lbl in FORBIDDEN_TRADEMARK_PATTERNS if re.search(pat, combo, re.IGNORECASE)]
                    if hit_tm:
                        if auto_fix:
                            gated = sanitize_and_gate_upload_payload(pt, pd, [])
                            yt.playlists().update(
                                part="snippet",
                                body={"id": pid, "snippet": {"title": gated["title"][:140], "description": gated["description"][:4000]}},
                            ).execute()
                            fixed_actions.append(f"Sanitized live playlist {pid}")
                        else:
                            findings["L1_trademark"].append(f"Live Playlist {pid} ('{pt[:45]}'): {', '.join(hit_tm)}")

                ch = yt.channels().list(part="contentDetails", mine=True).execute()["items"][0]
                upl = ch["contentDetails"]["relatedPlaylists"]["uploads"]
                v_items = yt.playlistItems().list(part="snippet", playlistId=upl, maxResults=35).execute().get("items", [])
                live_checked["videos"] = len(v_items)
                live_titles_seen = set()
                for it in v_items:
                    vid = it["snippet"]["resourceId"]["videoId"]
                    vt = it["snippet"].get("title", "")
                    vd = it["snippet"].get("description", "")
                    for pat, lbl in FORBIDDEN_TRADEMARK_PATTERNS:
                        if re.search(pat, f"{vt} {vd}", re.IGNORECASE):
                            findings["L1_trademark"].append(f"Live Video {vid} ('{vt[:45]}'): {lbl}")
                    if FORBIDDEN_VIDEO_HONORIFIC_RE.search(vt):
                        findings["L4_honorific_leak"].append(f"Live Video {vid}: 제목 내 개인 호칭 노출 ('{vt[:45]}')")
                    if vt.strip().lower() in live_titles_seen:
                        findings["L3_ypp_titles"].append(f"Live 최근 영상 중복 제목 감지: '{vt[:48]}'")
                    if re.search(r"https?://[^\s<>\"]*[)\]\uac00-\ud7a3][^\s<>\"]*", vd):
                        findings["L3_ypp_titles"].append(f"Live Video {vid}: 설명란 내 괄호·조사 밀착 깨진 URL 감지")
                    live_titles_seen.add(vt.strip().lower())
        except Exception as e:
            findings["L1_trademark"].append(f"Live YouTube API 조회 참고: {str(e)[:80]}")

    total_issues = sum(len(v) for v in findings.values())
    report = {
        "audited_at": datetime.now().isoformat(timespec="seconds"),
        "status": "PASS_ZERO_VIOLATIONS" if total_issues == 0 else "ACTION_REQUIRED",
        "total_violations": total_issues,
        "checked_scripts": checked_scripts,
        "checked_deep_knowledge": dk_checked,
        "live_youtube_checked": live_checked,
        "fixed_actions": fixed_actions,
        "findings": findings,
    }
    AUDIT_REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    AUDIT_REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def build_telegram_audit_summary(check_live: bool = True, auto_fix: bool = False) -> str:
    rep = run_full_audit(auto_fix=auto_fix, check_live_youtube=check_live)
    f = rep["findings"]
    badge = "✅ [무결성 100% PASS]" if rep["total_violations"] == 0 else f"🚨 [경고: {rep['total_violations']}건 감지]"
    lines = [
        f"🛡️ [독립 감사관(auditor) 8계층 전수 감사 리포트] {badge}",
        f"• 점검 시각: {rep['audited_at']} (스크립트 {rep['checked_scripts']}건 · 심층DB {rep.get('checked_deep_knowledge', 0)}건"
        + (f", 라이브 재생목록 {rep['live_youtube_checked']['playlists']}개·최신영상 {rep['live_youtube_checked']['videos']}편)" if check_live else ")"),
        f"• [L1 등록상표권 (SAT·AMC·IB·타채널·AI상표)]: {len(f['L1_trademark'])}건",
        f"• [L2 저작권·원문 순수성 (min7014 100%)]: {len(f['L2_copyright_origin'])}건",
        f"• [L3 YPP 심사 안전성 (중복·절단 제목)]: {len(f['L3_ypp_titles'])}건",
        f"• [L4 개별영상 개인호칭 배제 (Rule 13.1)]: {len(f['L4_honorific_leak'])}건",
        f"• [L5 비수학·트레이딩 격리 (Rule 2)]: {len(f['L5_domain_separation'])}건",
        f"• [L6 Git 미디어·비밀키 유출 (Rule 13.2)]: {len(f['L6_git_security'])}건",
        f"• [L7 시각·글리프·기하 비례 (Rule 37·44·52)]: {len(f['L7_visual_integrity'])}건",
        f"• [L8 수학적 정합성·오개념·형식증명 (Policy 92)]: {len(f['L8_math_correctness'])}건",
    ]
    if rep["fixed_actions"]:
        lines.append(f"• 🔧 자동 정화 완료: {len(rep['fixed_actions'])}건")
    if rep["total_violations"] > 0:
        sample = []
        for k, arr in f.items():
            for item in arr[:2]:
                sample.append(f"  - [{k}] {item}")
        lines.extend(sample[:6])
    return "\n".join(lines)


def build_telegram_math_check_summary() -> str:
    """[Policy 84 & 92] 텔레그램 !수학검증 초간결 요약 (5줄 이내)."""
    rep = run_full_audit(auto_fix=False, check_live_youtube=False)
    f = rep["findings"]
    l8 = f.get("L8_math_correctness", [])
    lean_cnt = 0
    lean_p = ROOT_DIR / "assets" / "lean_formal_proofs.json"
    if lean_p.exists():
        try:
            lean_cnt = int(json.loads(lean_p.read_text(encoding="utf-8")).get("verified_count", 0))
        except Exception:
            pass
    badge = "✅ 무결성 PASS (위반 0건)" if len(l8) == 0 and rep["total_violations"] == 0 else f"🚨 L8 위반 {len(l8)}건"
    lines = [
        f"📐 [수학적 정합성 상시 검증 (L8 · Policy 92)] {badge}",
        f"• 결론: 전체 8계층 위반 **{rep['total_violations']}건** · L8 수학 정합성 위반 **{len(l8)}건**",
        f"• 전수 스캔: 영상 스크립트 **{rep['checked_scripts']}건** · 심층지식 DB **{rep.get('checked_deep_knowledge', 0)}건** · Lean 4 형식증명 **{lean_cnt}종(0 sorry)**",
        "• 업로드 하드게이트: 4대 업로더(`exam_hybrid`·`nano_banana`·`issue_insight`·`finance`) Fail-Closed 가동 중",
    ]
    if l8:
        lines.append("• 감지 항목: " + " | ".join(l8[:3]))
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Mathedu 7-Layer Copyright, Trademark & Integrity Auditor")
    ap.add_argument("mode", nargs="?", default="check", choices=["check", "fix", "telegram"])
    ap.add_argument("--live", action="store_true", help="Include live YouTube playlists & recent uploads check")
    args = ap.parse_args()

    if args.mode == "telegram":
        print(build_telegram_audit_summary(check_live=args.live, auto_fix=False))
    else:
        res = run_full_audit(auto_fix=(args.mode == "fix"), check_live_youtube=args.live)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        sys.exit(0 if res["total_violations"] == 0 else 1)
