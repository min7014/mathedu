#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fix_all_shorts_speech_rate.py
===============================================================================
[Policy 94] 전 유튜브 숏폼(#Shorts) 강의 동일 말속도(+8%, atempo 배속 ZERO)
전수 감사 · 단계별 재렌더링 · 라이브 유튜브 교체 큐 관리 엔진

- 기준 강의: https://www.youtube.com/watch?v=16t8YjLWYf0 (rate="+8%", atempo 없음)
- 문제 숏폼: https://www.youtube.com/shorts/bl9aJcODAw4 (rate="+18%" + atempo 압축)
- 지원 명령:
  1) --audit               : 전 스크립트·로컬 MP4·라이브 URL 전수 감사 & 티어 분류
  2) --fix-tier0           : 핵심 타겟(bl9aJcODAw4, 2012100302, bridge, nano_banana, issue_insight) 즉시 재렌더링
  3) --fix-all --workers 3 : Tier 0 -> Tier 1(라이브 415편) -> Tier 2(잔여 로컬 전수) 체크포인트 재개 가능 일괄 수리
  4) --replace-youtube --limit N : OAuth 정상 시 라이브 숏폼 안전 삭제·재업로드 교체 (만료 시 라이브 URL 보존)
===============================================================================
"""

import silent_subprocess  # noqa: F401 — Rule 48 Windows 무창 실행 강제

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

SCRIPTS_DIR = ROOT_DIR / "video_lectures" / "scripts"
AUDIT_PATH = ROOT_DIR / "video_lectures" / "shorts_speech_rate_audit.json"
REPLACE_QUEUE_PATH = ROOT_DIR / "video_lectures" / "shorts_speech_rate_replace_queue.json"
PROGRESS_PATH = ROOT_DIR / "video_lectures" / "shorts_speech_rate_progress.json"
BRIDGE_SHORT_PATH = ROOT_DIR / "youtube_uploads" / "bridge_min7014_to_min7014_ai" / "min7014_to_min7014_ai_bridge_shorts.mp4"

TARGET_SPEECH_RATE = "+8%"

EDITION_SPECS = [
    # (edition, url_field, pkg_field, is_nested_short_mp4, path_builder)
    ("short_q", "question_shorts_urls", "question_shorts_packages", False, lambda s, lc: ROOT_DIR / "video_lectures" / "shorts" / f"{s}_short_q_{lc}.mp4"),
    ("short_std", "shorts_urls", "shorts_packages", False, lambda s, lc: ROOT_DIR / "video_lectures" / "shorts" / f"{s}_short_{lc}.mp4"),
    ("short_idea", "creative_idea_shorts_urls", "creative_idea_shorts_packages", False, lambda s, lc: ROOT_DIR / "video_lectures" / "shorts" / f"{s}_short_idea_{lc}.mp4"),
    ("exam_hybrid", "exam_hybrid_shorts_urls", "exam_hybrid_packages", True, lambda s, lc: ROOT_DIR / "youtube_uploads" / "exam_hybrid" / f"{s}_exam_short_{lc}.mp4"),
    ("nano_banana", "nano_banana_shorts_urls", "nano_banana_packages", True, lambda s, lc: ROOT_DIR / "youtube_uploads" / "nano_banana" / f"{s}_nb_short_{lc}.mp4"),
    ("issue_insight", "issue_insight_shorts_urls", "issue_insight_packages", True, lambda s, lc: ROOT_DIR / "youtube_uploads" / "issue_insight" / f"{s}_issue_short_{lc}.mp4"),
]

_STATE_LOCK = threading.Lock()
_SLUG_LOCKS: dict[str, threading.Lock] = {}
_SLUG_LOCKS_GUARD = threading.Lock()
_BP_CACHE_LOCK = threading.Lock()
_BP_CACHES: dict[str, dict[str, dict]] = {}


def _get_slug_lock(slug: str) -> threading.Lock:
    with _SLUG_LOCKS_GUARD:
        if slug not in _SLUG_LOCKS:
            _SLUG_LOCKS[slug] = threading.Lock()
        return _SLUG_LOCKS[slug]


def _read_json(path: Path, default=None):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except (PermissionError, OSError):
            if attempt == 4:
                raise
            time.sleep(0.15)


def _send_telegram_safe(text: str) -> None:
    try:
        import mathedu_telegram_bridge as tg
        tg.send_msg(text)
    except Exception:
        pass


def _is_item_fixed(sdoc: dict, edition: str, lang: str, mp4_path: Path) -> bool:
    if not mp4_path.exists():
        return False
    if edition == "bridge_short":
        prog = _read_json(PROGRESS_PATH, {}) or {}
        rec = (prog.get("items") or {}).get("bridge_short:__bridge__:ko") or {}
        return rec.get("status") == "fixed" and rec.get("speech_rate") == TARGET_SPEECH_RATE

    pkg_field = {
        "short_q": "question_shorts_packages",
        "short_std": "shorts_packages",
        "short_idea": "creative_idea_shorts_packages",
        "exam_hybrid": "exam_hybrid_packages",
        "nano_banana": "nano_banana_packages",
        "issue_insight": "issue_insight_packages",
    }[edition]
    pkg = ((sdoc.get(pkg_field) or {}).get(lang) or {})
    if not isinstance(pkg, dict):
        return False
    if edition in ("exam_hybrid", "nano_banana", "issue_insight"):
        return pkg.get("short_speech_rate") == TARGET_SPEECH_RATE and pkg.get("short_atempo_speedup") is False
    return pkg.get("speech_rate") == TARGET_SPEECH_RATE and pkg.get("atempo_speedup") is False


def _probe_duration(mp4_path: Path, ffprobe_exe: str | None) -> float | None:
    if not mp4_path.exists() or not ffprobe_exe:
        return None
    try:
        import min7014_video_maker as vmaker
        return round(float(vmaker.get_media_duration_seconds(mp4_path, ffprobe_exe)), 2)
    except Exception:
        return None


def _discover_disk_shorts() -> dict[tuple[str, str, str], Path]:
    """디스크에 존재하는 모든 숏폼 MP4를 (edition, slug, lang) 키로 수집합니다."""
    found: dict[tuple[str, str, str], Path] = {}

    for p in (ROOT_DIR / "video_lectures" / "shorts").glob("*.mp4"):
        bn = p.name
        for lc in ("ko", "en"):
            if bn.endswith(f"_short_q_{lc}.mp4"):
                found[("short_q", bn[:-len(f"_short_q_{lc}.mp4")], lc)] = p
            elif bn.endswith(f"_short_idea_{lc}.mp4"):
                found[("short_idea", bn[:-len(f"_short_idea_{lc}.mp4")], lc)] = p
            elif bn.endswith(f"_short_{lc}.mp4"):
                found[("short_std", bn[:-len(f"_short_{lc}.mp4")], lc)] = p

    for p in (ROOT_DIR / "youtube_uploads" / "shorts").glob("*.mp4"):
        bn = p.name
        for lc in ("ko", "en"):
            if bn.endswith(f"_short_q_{lc}.mp4"):
                found.setdefault(("short_q", bn[:-len(f"_short_q_{lc}.mp4")], lc), p)
            elif bn.endswith(f"_short_{lc}.mp4"):
                found.setdefault(("short_std", bn[:-len(f"_short_{lc}.mp4")], lc), p)

    for p in (ROOT_DIR / "video_lectures" / "question_classroom").glob("*_short_q_*.mp4"):
        bn = p.name
        for lc in ("ko", "en"):
            if bn.endswith(f"_short_q_{lc}.mp4"):
                found.setdefault(("short_q", bn[:-len(f"_short_q_{lc}.mp4")], lc), p)

    for p in (ROOT_DIR / "youtube_uploads" / "exam_hybrid").glob("*_exam_short_*.mp4"):
        bn = p.name
        for lc in ("ko", "en"):
            if bn.endswith(f"_exam_short_{lc}.mp4"):
                found[("exam_hybrid", bn[:-len(f"_exam_short_{lc}.mp4")], lc)] = p

    for p in (ROOT_DIR / "youtube_uploads" / "nano_banana").glob("*_nb_short_*.mp4"):
        bn = p.name
        for lc in ("ko", "en"):
            if bn.endswith(f"_nb_short_{lc}.mp4"):
                found[("nano_banana", bn[:-len(f"_nb_short_{lc}.mp4")], lc)] = p

    for p in (ROOT_DIR / "youtube_uploads" / "issue_insight").glob("*_issue_short_*.mp4"):
        bn = p.name
        for lc in ("ko", "en"):
            if bn.endswith(f"_issue_short_{lc}.mp4"):
                found[("issue_insight", bn[:-len(f"_issue_short_{lc}.mp4")], lc)] = p

    if BRIDGE_SHORT_PATH.exists():
        found[("bridge_short", "__bridge__", "ko")] = BRIDGE_SHORT_PATH

    return found


def build_audit_and_tasks() -> dict:
    """전수 감사 실행 + Tier 0/1/2 작업 목록 및 라이브 교체 큐 생성."""
    import min7014_video_maker as vmaker

    ffprobe_exe = shutil.which("ffprobe")
    disk_map = _discover_disk_shorts()
    existing_rq = _read_json(REPLACE_QUEUE_PATH, {}) or {}
    prev_rq_by_vid = {
        it.get("video_id"): it
        for it in (existing_rq.get("items") or [])
        if isinstance(it, dict) and it.get("video_id")
    }

    sdoc_cache: dict[str, dict] = {}
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        try:
            sdoc_cache[sp.stem] = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue

    tasks_by_key: dict[tuple[str, str, str], dict] = {}

    def _ensure_task(edition: str, slug: str, lang: str, mp4_path: Path, yt_url: str = "", sdoc: dict | None = None):
        key = (edition, slug, lang)
        vid = vmaker.extract_youtube_video_id(yt_url) if yt_url else ""
        fixed = _is_item_fixed(sdoc or {}, edition, lang, mp4_path)
        pkg_field = {
            "short_q": "question_shorts_packages",
            "short_std": "shorts_packages",
            "short_idea": "creative_idea_shorts_packages",
            "exam_hybrid": "exam_hybrid_packages",
            "nano_banana": "nano_banana_packages",
            "issue_insight": "issue_insight_packages",
        }.get(edition, "")
        pkg = (((sdoc or {}).get(pkg_field) or {}).get(lang) or {}) if pkg_field else {}
        yt_replaced = bool(isinstance(pkg, dict) and pkg.get("speech_rate_youtube_replaced"))
        prev = tasks_by_key.get(key)
        if prev:
            if yt_url and not prev["youtube_url"]:
                prev["youtube_url"] = yt_url
                prev["video_id"] = vid
            if yt_replaced:
                prev["youtube_replaced"] = True
            return
        tasks_by_key[key] = {
            "key": f"{edition}:{slug}:{lang}",
            "edition": edition,
            "slug": slug,
            "lang": lang,
            "local_mp4": str(mp4_path.relative_to(ROOT_DIR)).replace("\\", "/"),
            "exists_local": mp4_path.exists(),
            "youtube_url": yt_url,
            "video_id": vid,
            "fixed": fixed,
            "youtube_replaced": yt_replaced,
            "tier": 2,
        }

    # 1) 모든 스크립트 JSON의 라이브 URL 및 패키지 스캔
    for slug, sdoc in sdoc_cache.items():
        for edition, url_field, pkg_field, _, path_fn in EDITION_SPECS:
            urls = sdoc.get(url_field) or {}
            pkgs = sdoc.get(pkg_field) or {}
            langs = set(urls.keys()) | set(pkgs.keys())
            for lc in sorted(langs):
                if lc not in ("ko", "en"):
                    continue
                yt_u = (urls.get(lc) or "").strip()
                mp4_p = path_fn(slug, lc)
                if yt_u or mp4_p.exists() or (edition, slug, lc) in disk_map:
                    _ensure_task(edition, slug, lc, disk_map.get((edition, slug, lc), mp4_p), yt_u, sdoc)

    # 2) 디스크에만 있는 MP4(예: script JSON에 패키지 미기록분) 보완
    for (edition, slug, lc), mp4_p in sorted(disk_map.items()):
        sdoc = sdoc_cache.get(slug, {})
        _ensure_task(edition, slug, lc, mp4_p, "", sdoc)

    # 3) Tier 분류 (Tier 0 -> Tier 1 -> Tier 2)
    for key, t in tasks_by_key.items():
        ed, slug, lc = key
        is_tier0 = (
            (slug == "2016012801" and ed in ("short_q", "short_std"))
            or (slug == "2012100302" and ed in ("exam_hybrid", "short_q", "short_std"))
            or ed in ("bridge_short", "nano_banana", "issue_insight")
        )
        if is_tier0:
            t["tier"] = 0
        elif t["video_id"]:
            t["tier"] = 1
        else:
            t["tier"] = 2

    # 정렬: bl9aJcODAw4 (2016012801 short_q ko) 최우선 0번 -> 나머지 Tier 0 -> Tier 1 -> Tier 2
    def _sort_key(t: dict):
        is_bl9 = 0 if (t["video_id"] == "bl9aJcODAw4" or (t["slug"] == "2016012801" and t["edition"] == "short_q" and t["lang"] == "ko")) else 1
        ed_order = {"short_q": 0, "exam_hybrid": 1, "nano_banana": 2, "issue_insight": 3, "bridge_short": 4, "short_std": 5, "short_idea": 6}.get(t["edition"], 9)
        return (is_bl9, t["tier"], ed_order, t["slug"], t["lang"])

    ordered_tasks = sorted(tasks_by_key.values(), key=_sort_key)

    # Tier 0 실제 ffprobe 길이 측정
    for t in ordered_tasks:
        if t["tier"] == 0:
            t["duration_sec"] = _probe_duration(ROOT_DIR / t["local_mp4"], ffprobe_exe)

    # 라이브 교체 큐 구성 (bl9aJcODAw4가 반드시 0번)
    replace_items = []
    for t in ordered_tasks:
        if not t["video_id"]:
            continue
        prev = prev_rq_by_vid.get(t["video_id"], {})
        is_replaced = bool(prev.get("youtube_replaced", False) or t.get("youtube_replaced", False))
        replace_items.append({
            "video_id": t["video_id"],
            "youtube_url": t["youtube_url"],
            "edition": t["edition"],
            "slug": t["slug"],
            "lang": t["lang"],
            "local_mp4": t["local_mp4"],
            "local_fixed": t["fixed"],
            "youtube_replaced": is_replaced,
            "new_video_id": prev.get("new_video_id", ""),
            "new_youtube_url": prev.get("new_youtube_url", ""),
            "replaced_at": prev.get("replaced_at", ""),
        })

    tier_counts = Counter(t["tier"] for t in ordered_tasks)
    ed_counts = Counter(t["edition"] for t in ordered_tasks)
    fixed_counts = Counter(t["edition"] for t in ordered_tasks if t["fixed"])
    live_ed_counts = Counter((t["edition"], t["lang"]) for t in ordered_tasks if t["video_id"])

    audit_doc = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target_speech_rate": TARGET_SPEECH_RATE,
        "atempo_allowed": False,
        "total_unique_shorts": len(ordered_tasks),
        "total_live_youtube_shorts": len(replace_items),
        "total_fixed": sum(1 for t in ordered_tasks if t["fixed"]),
        "total_pending": sum(1 for t in ordered_tasks if not t["fixed"]),
        "tier_counts": {f"tier_{k}": v for k, v in sorted(tier_counts.items())},
        "edition_counts": dict(sorted(ed_counts.items())),
        "edition_fixed_counts": dict(sorted(fixed_counts.items())),
        "live_youtube_by_edition_lang": {f"{e}:{l}": c for (e, l), c in sorted(live_ed_counts.items())},
        "tier0_items": [t for t in ordered_tasks if t["tier"] == 0],
        "tasks": ordered_tasks,
    }
    _write_json(AUDIT_PATH, audit_doc)

    replace_doc = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target_speech_rate": TARGET_SPEECH_RATE,
        "total_live_shorts": len(replace_items),
        "local_fixed_ready": sum(1 for r in replace_items if r["local_fixed"] and not r["youtube_replaced"]),
        "youtube_replaced_done": sum(1 for r in replace_items if r["youtube_replaced"]),
        "items": replace_items,
    }
    _write_json(REPLACE_QUEUE_PATH, replace_doc)
    return audit_doc


def _get_blueprint_for(edition: str, slug: str) -> dict:
    with _BP_CACHE_LOCK:
        if edition == "exam_hybrid":
            if "exam_hybrid" not in _BP_CACHES:
                import exam_hybrid_creator as eh
                _BP_CACHES["exam_hybrid"] = {b["slug"]: b for b in eh.get_all_ranked_exam_blueprints(max_dynamic=1000)}
            return _BP_CACHES["exam_hybrid"][slug]
        elif edition == "nano_banana":
            if "nano_banana" not in _BP_CACHES:
                import nano_banana_cinema_creator as nb
                _BP_CACHES["nano_banana"] = {b["slug"]: b for b in nb.get_all_available_flow_blueprints()}
            bp = _BP_CACHES["nano_banana"].get(slug)
            if bp is None:
                import nano_banana_cinema_creator as nb
                bp = nb.build_dynamic_flow_blueprint_from_script(slug)
                _BP_CACHES["nano_banana"][slug] = bp
            return bp
        elif edition == "issue_insight":
            if "issue_insight" not in _BP_CACHES:
                import math_issue_insight_creator as ii
                _BP_CACHES["issue_insight"] = {b["slug"]: b for b in ii.get_ranked_issue_insight_blueprints(max_dynamic=500)}
            return _BP_CACHES["issue_insight"][slug]
    raise KeyError(f"Unknown blueprint edition={edition}, slug={slug}")


def _render_single_task(task: dict, ffprobe_exe: str | None) -> dict:
    import min7014_video_maker as vmaker

    edition = task["edition"]
    slug = task["slug"]
    lang = task["lang"]
    mp4_path = ROOT_DIR / task["local_mp4"]
    before_dur = _probe_duration(mp4_path, ffprobe_exe)

    s_lock = _get_slug_lock(slug)
    with s_lock:
        if edition == "short_std":
            vmaker.render_youtube_short_vertical(slug_key=slug, lang_code=lang)
        elif edition == "short_q":
            vmaker.render_question_short_vertical(slug_key=slug, lang_code=lang)
        elif edition == "short_idea":
            import creative_idea_cinema as cic
            cic.render_creative_idea_short_vertical(slug_key=slug, lang_code=lang)
        elif edition == "exam_hybrid":
            import exam_hybrid_creator as eh
            bp = _get_blueprint_for("exam_hybrid", slug)
            eh.render_exam_hybrid_bundle(bp, lang_code=lang, short_only=True)
        elif edition == "nano_banana":
            import nano_banana_cinema_creator as nb
            bp = _get_blueprint_for("nano_banana", slug)
            nb.render_nano_banana_bundle(bp, lang_code=lang, short_only=True)
        elif edition == "issue_insight":
            import math_issue_insight_creator as ii
            bp = _get_blueprint_for("issue_insight", slug)
            ii.render_issue_insight_bundle(bp, lang_code=lang, short_only=True)
        elif edition == "bridge_short":
            import build_min7014_bridge_cinema as bbc
            bbc.render_shorts_bridge_video(BRIDGE_SHORT_PATH)
        else:
            raise ValueError(f"Unsupported edition: {edition}")

    after_dur = _probe_duration(mp4_path, ffprobe_exe)
    return {
        "key": task["key"],
        "edition": edition,
        "slug": slug,
        "lang": lang,
        "video_id": task.get("video_id", ""),
        "before_dur_sec": before_dur,
        "after_dur_sec": after_dur,
        "speech_rate": TARGET_SPEECH_RATE,
        "atempo_speedup": False,
        "status": "fixed",
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _update_progress_and_queue(res: dict) -> None:
    with _STATE_LOCK:
        prog = _read_json(PROGRESS_PATH, {"items": {}}) or {"items": {}}
        prog.setdefault("items", {})[res["key"]] = res
        prog["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        prog["fixed_count"] = sum(1 for v in prog["items"].values() if v.get("status") == "fixed")
        prog["error_count"] = sum(1 for v in prog["items"].values() if v.get("status") == "error")
        _write_json(PROGRESS_PATH, prog)

        vid = res.get("video_id")
        if vid and res.get("status") == "fixed":
            rq = _read_json(REPLACE_QUEUE_PATH, None)
            if isinstance(rq, dict):
                changed = False
                for it in rq.get("items") or []:
                    if it.get("video_id") == vid and not it.get("local_fixed"):
                        it["local_fixed"] = True
                        it["after_dur_sec"] = res.get("after_dur_sec")
                        changed = True
                if changed:
                    rq["local_fixed_ready"] = sum(1 for r in rq["items"] if r.get("local_fixed") and not r.get("youtube_replaced"))
                    rq["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    _write_json(REPLACE_QUEUE_PATH, rq)


def _install_catalog_throttle():
    """대량 배치 시 update_video_catalog()의 다중 스레드 경합 및 불필요한 매회 전체 재작성을 방지합니다."""
    import min7014_video_maker as vmaker
    orig_fn = vmaker.update_video_catalog
    cat_lock = threading.Lock()
    counter = {"n": 0}

    def _throttled_update_catalog():
        with cat_lock:
            counter["n"] += 1
            if counter["n"] % 25 == 0:
                return orig_fn()
        return None

    vmaker.update_video_catalog = _throttled_update_catalog
    return orig_fn


def run_fix_tasks(tasks: list[dict], workers: int = 3, label: str = "fix") -> list[dict]:
    import min7014_video_maker as vmaker

    ffprobe_exe = shutil.which("ffprobe")
    # 공용 오디오 자원 미리 1회 생성 (스레드 경합 방지)
    vmaker.ensure_harmonic_chime_wav()
    vmaker.ensure_ambient_pad_wav()
    orig_update_catalog = _install_catalog_throttle()

    results = []
    tier1_notified = False
    tier1_keys = {t["key"] for t in tasks if t["tier"] in (0, 1) and t.get("video_id")}
    fixed_keys = set()

    try:
        if workers <= 1:
            for idx, t in enumerate(tasks, 1):
                try:
                    res = _render_single_task(t, ffprobe_exe)
                    print(f"[{label} {idx}/{len(tasks)}] FIXED {t['key']}: {res['before_dur_sec']}s -> {res['after_dur_sec']}s", flush=True)
                except Exception as e:
                    res = {"key": t["key"], "edition": t["edition"], "slug": t["slug"], "lang": t["lang"], "status": "error", "error": str(e)}
                    print(f"[{label} {idx}/{len(tasks)}] ERROR {t['key']}: {e}", flush=True)
                _update_progress_and_queue(res)
                results.append(res)
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                fut_map = {ex.submit(_render_single_task, t, ffprobe_exe): t for t in tasks}
                done_cnt = 0
                for fut in as_completed(fut_map):
                    t = fut_map[fut]
                    done_cnt += 1
                    try:
                        res = fut.result()
                        if res["status"] == "fixed":
                            fixed_keys.add(t["key"])
                        if done_cnt <= 20 or done_cnt % 25 == 0 or done_cnt == len(tasks):
                            print(f"[{label} {done_cnt}/{len(tasks)}] FIXED {t['key']}: {res['before_dur_sec']}s -> {res['after_dur_sec']}s", flush=True)
                    except Exception as e:
                        res = {"key": t["key"], "edition": t["edition"], "slug": t["slug"], "lang": t["lang"], "status": "error", "error": str(e)}
                        print(f"[{label} {done_cnt}/{len(tasks)}] ERROR {t['key']}: {e}", flush=True)
                    _update_progress_and_queue(res)
                    results.append(res)

                    if not tier1_notified and tier1_keys and tier1_keys.issubset(fixed_keys):
                        tier1_notified = True
                        _send_telegram_safe(
                            f"✅ [Policy 94 중간 보고] 라이브 업로드 숏폼 {len(tier1_keys)}편 로컬 강의 말속도(+8%, atempo 0%) 재렌더링 100% 완료! 잔여 로컬 숏폼 계속 진행 중..."
                        )
    finally:
        vmaker.update_video_catalog = orig_update_catalog
        orig_update_catalog()
        try:
            import manual_upload_rewriter as mur
            mur.prepare_manual_upload_folders()
        except Exception as e:
            print(f"[manual_upload_rewriter warning] {e}", flush=True)

    return results


def run_replace_youtube(limit: int = 5) -> int:
    """OAuth 정상 시 라이브 숏폼을 강의 말속도(+8%) 버전으로 안전 교체합니다."""
    import auditor as _aud
    import min7014_video_maker as vmaker
    from googleapiclient.http import MediaFileUpload

    health = vmaker.get_youtube_token_channel_health()
    if not health.get("ok"):
        print("⛔ [YouTube OAuth 만료/비정상] 라이브 숏폼 URL을 보존하고 대기합니다.")
        print(f"   상태: {json.dumps(health, ensure_ascii=False)}")
        print("   조치: `python -X utf8 min7014_video_maker.py --reauth-ai` 실행 후 `--replace-youtube` 재실행")
        return 0

    rq = _read_json(REPLACE_QUEUE_PATH, None)
    if not rq:
        build_audit_and_tasks()
        rq = _read_json(REPLACE_QUEUE_PATH, {"items": []})

    yt, tok_path = vmaker.get_available_youtube_upload_service()
    if yt is None:
        print("⛔ 사용 가능한 YouTube 업로드 API 토큰이 없습니다(할당량 소진 또는 만료). 라이브 URL 보존.")
        return 0

    replaced_now = 0
    stop_reason = "done"
    for item in rq.get("items") or []:
        if replaced_now >= limit:
            stop_reason = "limit"
            break
        if not item.get("local_fixed") or item.get("youtube_replaced"):
            continue
        old_vid = item["video_id"]
        slug = item["slug"]
        edition = item["edition"]
        lang = item["lang"]
        mp4_path = ROOT_DIR / item["local_mp4"]
        if not mp4_path.exists():
            continue

        sp = SCRIPTS_DIR / f"{slug}.json"
        if not sp.exists():
            continue
        sdoc = json.loads(sp.read_text(encoding="utf-8"))
        ffprobe_exe = shutil.which("ffprobe")
        dur_s = _probe_duration(mp4_path, ffprobe_exe) or 45.0

        # 에디션별 제목·설명·태그·첫댓글 구성
        title = ""
        desc = ""
        tags = ["Shorts", "MathShorts", "min7014_ai"]
        top_comment = ""
        url_field = ""
        pkg_field = ""
        is_en = lang == "en"

        if edition == "short_std":
            smeta = vmaker.build_youtube_short_metadata(sdoc, lang, dur_s)
            title, desc, tags = smeta["title"], smeta["description"], smeta["tags"]
            url_field, pkg_field = "shorts_urls", "shorts_packages"
        elif edition == "short_q":
            _ko_t, _en_t = vmaker.split_bilingual_title(sdoc.get("title", slug))
            clean_t = vmaker.latex_to_unicode_title(_en_t or sdoc.get("title_en") or _ko_t) if is_en else vmaker.latex_to_unicode_title(_ko_t)
            concise_t = vmaker._smart_concise_topic_title(clean_t, max_len=36 if not is_en else 44, lang=lang)
            q_yt_u = (sdoc.get("question_youtube_urls") or {}).get(lang) or (sdoc.get("youtube_urls") or {}).get(lang) or "https://www.youtube.com/@min7014_ai"
            board_link = f"https://min7014.github.io/mathedu/video_board.html?slug={slug}"
            is_tm = vmaker.is_math_tool_manual_topic(sdoc=sdoc)
            if is_tm:
                title = (
                    f"🛠️ [Interactive Math Tool #Shorts] {concise_t} — Key Dynamic Constraint"
                    if is_en
                    else f"🛠️ [수학공학도구 탐구 #Shorts] {concise_t} — 어떤 구속 조건이 핵심일까?"
                )
            else:
                title = (
                    f"❓ [Question-Asking Math #Shorts] {concise_t} — Why This Auxiliary Line?"
                    if is_en
                    else f"❓ [질문하는 수학 #Shorts] {concise_t} — 왜 이 보조선이 핵심일까?"
                )
            desc = (
                f"❓ [1080p Question-Asking Math Proof]\n👉 Full Lesson: {q_yt_u}\n📐 GeoGebra & MathLab: {board_link}\n🔔 Subscribe @min7014_ai: https://www.youtube.com/@min7014_ai?sub_confirmation=1\n\n[ID: {slug}_SHORT_Q_{lang.upper()}]\n#Shorts #Math #VisualProof #min7014_ai"
                if is_en
                else f"❓ [질문하는 수학 수업 1080p 본편]\n👉 본편 보기: {q_yt_u}\n📐 GeoGebra & MathLab 실험실: {board_link}\n🔔 @min7014_ai 구독하기: https://www.youtube.com/@min7014_ai?sub_confirmation=1\n\n[ID: {slug}_SHORT_Q_{lang.upper()}]\n#Shorts #질문하는수업 #수학 #시각적증명 #min7014_ai"
            )
            tags = ["Shorts", "QuestionAskingMath", "VisualProof", "min7014_ai"] if is_en else ["Shorts", "질문하는수업", "수학", "시각적증명", "min7014_ai"]
            url_field, pkg_field = "question_shorts_urls", "question_shorts_packages"
        elif edition == "exam_hybrid":
            bp = _get_blueprint_for("exam_hybrid", slug)
            title = bp["short_title_en"] if is_en else bp["short_title_ko"]
            long_u = (sdoc.get("exam_hybrid_urls") or {}).get(lang) or "https://www.youtube.com/@min7014_ai"
            desc = (
                f"🎬 Full 1080p Visual Proof: {long_u}\n🔔 Subscribe @min7014_ai!\n#Shorts #VisualProof #GeometryProof"
                if is_en
                else f"🎬 1080p 시각적 증명 풀버전: {long_u}\n🔔 @min7014_ai 구독!\n#Shorts #시각적증명 #도형보조선"
            )
            top_comment = bp["comment_quiz_en"] if is_en else bp["comment_quiz_ko"]
            url_field, pkg_field = "exam_hybrid_shorts_urls", "exam_hybrid_packages"
        elif edition == "nano_banana":
            bp = _get_blueprint_for("nano_banana", slug)
            title = bp["short_title_en"] if is_en else bp["short_title_ko"]
            long_u = (sdoc.get("nano_banana_urls") or {}).get(lang) or "https://www.youtube.com/@min7014_ai"
            desc = (
                f"🎬 Full 1080p Visual Proof: {long_u}\n🔔 Subscribe @min7014_ai!\n#Shorts #VisualProof #EuclideanGeometry"
                if is_en
                else f"🎬 1080p 오리지널 시각 증명 풀버전: {long_u}\n🔔 @min7014_ai 구독!\n#Shorts #시각적증명 #도형보조선"
            )
            top_comment = bp["comment_quiz_en"] if is_en else bp["comment_quiz_ko"]
            url_field, pkg_field = "nano_banana_shorts_urls", "nano_banana_packages"
        else:
            continue

        gated = _aud.sanitize_and_gate_upload_payload(title, desc, tags)
        title = vmaker.sanitize_youtube_title(gated["title"])
        desc = vmaker.sanitize_youtube_description(gated["description"])
        m_gate = _aud.verify_math_before_upload(slug, title, desc, top_comment)
        if not m_gate.get("ok"):
            print(f"🛑 [Math Gate Blocked] {slug}/{edition}/{lang}: {m_gate.get('errors')}")
            continue

        try:
            # Rule 13.3: 구버전 먼저 삭제 후 새 영상 업로드
            try:
                yt.videos().delete(id=old_vid).execute()
            except Exception as del_err:
                if "videoNotFound" not in str(del_err):
                    raise

            body = {
                "snippet": {
                    "title": title,
                    "description": desc,
                    "tags": gated["tags"],
                    "categoryId": "27",
                    "defaultLanguage": lang,
                    "defaultAudioLanguage": lang,
                },
                "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
            }
            media = MediaFileUpload(str(mp4_path), chunksize=4 * 1024 * 1024, resumable=True, mimetype="video/mp4")
            resp = yt.videos().insert(part="snippet,status", body=body, media_body=media).execute()
            new_vid = resp["id"]
            new_url = f"https://youtube.com/shorts/{new_vid}"

            if top_comment:
                try:
                    yt.commentThreads().insert(
                        part="snippet",
                        body={"snippet": {"videoId": new_vid, "topLevelComment": {"snippet": {"textOriginal": top_comment}}}},
                    ).execute()
                except Exception:
                    pass

            replaced_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            sdoc = json.loads(sp.read_text(encoding="utf-8"))
            sdoc.setdefault(url_field, {"ko": "", "en": ""})[lang] = new_url
            if isinstance((sdoc.get(pkg_field) or {}).get(lang), dict):
                sdoc[pkg_field][lang]["needs_youtube_upload"] = False
                sdoc[pkg_field][lang]["uploaded_video_id"] = new_vid
                sdoc[pkg_field][lang]["speech_rate_youtube_replaced"] = True
                sdoc[pkg_field][lang]["speech_rate_old_video_id"] = old_vid
                sdoc[pkg_field][lang]["speech_rate_replaced_at"] = replaced_at
            sp.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
            vmaker.update_video_catalog()

            # task-234가 갱신한 local_fixed 값을 보존하기 위해 최신 큐 파일을 다시 읽어 병합 저장
            fresh_rq = _read_json(REPLACE_QUEUE_PATH, rq) or rq
            for r_it in fresh_rq.get("items") or []:
                if r_it.get("video_id") == old_vid:
                    r_it["youtube_replaced"] = True
                    r_it["new_video_id"] = new_vid
                    r_it["new_youtube_url"] = new_url
                    r_it["replaced_at"] = replaced_at
            fresh_rq["youtube_replaced_done"] = sum(1 for r in fresh_rq.get("items") or [] if r.get("youtube_replaced"))
            fresh_rq["local_fixed_ready"] = sum(1 for r in fresh_rq.get("items") or [] if r.get("local_fixed") and not r.get("youtube_replaced"))
            fresh_rq["updated_at"] = replaced_at
            _write_json(REPLACE_QUEUE_PATH, fresh_rq)
            rq = fresh_rq

            _send_telegram_safe(
                f"♻️ [Policy 94 숏폼 말속도(+8%) 유튜브 교체 완료]\n• 기존: https://youtube.com/shorts/{old_vid}\n• 신규: {new_url}\n• 제목: {title}"
            )
            print(f"♻️ REPLACED {old_vid} -> {new_url} ({edition}/{slug}/{lang})", flush=True)
            replaced_now += 1
        except Exception as e:
            print(f"⚠️ [Replace Error ({old_vid})]: {e}", flush=True)
            if any(k in str(e) for k in ("quotaExceeded", "uploadLimitExceeded", "rateLimitExceeded")):
                vmaker.mark_token_quota_exhausted(tok_path, 900)
                stop_reason = "quota"
                break

    print(f"Replaced {replaced_now} live YouTube Shorts; stop_reason={stop_reason}", flush=True)
    return replaced_now


def main():
    parser = argparse.ArgumentParser(description="Unify all Shorts speech rate to lecture pace (+8%, zero atempo)")
    parser.add_argument("--audit", action="store_true", help="Audit all local & live Shorts and write audit/queue JSONs")
    parser.add_argument("--fix-tier0", action="store_true", help="Re-render Tier 0 priority Shorts synchronously")
    parser.add_argument("--fix-all", action="store_true", help="Re-render all pending Shorts (Tier 0 -> Tier 1 -> Tier 2)")
    parser.add_argument("--workers", type=int, default=3, help="Concurrent TTS/render workers (default: 3)")
    parser.add_argument("--replace-youtube", action="store_true", help="Delete & re-upload fixed Shorts on YouTube if OAuth is valid")
    parser.add_argument("--limit", type=int, default=5, help="Max live YouTube replacements per run")
    args = parser.parse_args()

    if not any((args.audit, args.fix_tier0, args.fix_all, args.replace_youtube)):
        args.audit = True

    audit_doc = None
    if any((args.audit, args.fix_tier0, args.fix_all)) or not REPLACE_QUEUE_PATH.exists():
        audit_doc = build_audit_and_tasks()

    if args.audit:
        print(json.dumps({
            "total_unique_shorts": audit_doc["total_unique_shorts"],
            "total_live_youtube_shorts": audit_doc["total_live_youtube_shorts"],
            "total_fixed": audit_doc["total_fixed"],
            "total_pending": audit_doc["total_pending"],
            "tier_counts": audit_doc["tier_counts"],
            "edition_counts": audit_doc["edition_counts"],
            "edition_fixed_counts": audit_doc["edition_fixed_counts"],
            "live_youtube_by_edition_lang": audit_doc["live_youtube_by_edition_lang"],
            "tier0_count": len(audit_doc["tier0_items"]),
        }, ensure_ascii=False, indent=2))

    if args.fix_tier0:
        t0 = [t for t in audit_doc["tasks"] if t["tier"] == 0 and not t["fixed"]]
        print(f"=== Running Tier 0 Synchronous Fix ({len(t0)} pending / {len(audit_doc['tier0_items'])} total) ===", flush=True)
        if t0:
            run_fix_tasks(t0, workers=1, label="Tier0")
        audit_doc = build_audit_and_tasks()
        print("Tier 0 post-audit durations:")
        for t in audit_doc["tier0_items"]:
            print(f"  {t['key']} (fixed={t['fixed']}, vid={t['video_id']}): {t.get('duration_sec')}s")

    if args.fix_all:
        pending = [t for t in audit_doc["tasks"] if not t["fixed"]]
        print(f"=== Running Full Batch Fix ({len(pending)} pending / {audit_doc['total_unique_shorts']} total, workers={args.workers}) ===", flush=True)
        if pending:
            run_fix_tasks(pending, workers=max(1, args.workers), label="Batch")
        audit_doc = build_audit_and_tasks()
        _send_telegram_safe(
            f"🎉 [Policy 94 전수 숏폼 말속도(+8%) 로컬 재렌더링 완료]\n"
            f"• 총 숏폼: {audit_doc['total_unique_shorts']}편 (완료 {audit_doc['total_fixed']}편 / 잔여 {audit_doc['total_pending']}편)\n"
            f"• 라이브 교체 대기: {audit_doc['total_live_youtube_shorts']}편"
        )

    if args.replace_youtube:
        cnt = run_replace_youtube(limit=max(1, args.limit))
        print(f"Replaced {cnt} live YouTube Shorts.")


if __name__ == "__main__":
    main()
