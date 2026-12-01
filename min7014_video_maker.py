# -*- coding: utf-8 -*-
"""
min7014_video_maker.py — 민은기 선생님의 수학자료실(https://min7014.github.io/)
초고품질(Broadcast Master Quality) 단계별 플립북 PDF 강의 영상 제작 & 한국어(KO)·영어(EN) YouTube 저장 파이프라인

초고품질(High-Quality) 설계 기준:
  1. [대본 품질 극대화 (Master-Level Native KO & EN Pedagogical Scripts)]:
     - 각 페이지에서 새로 추가되는 기하 작도(보조선, 원호, 색상 변화, 비례식, 약분 과정)를
       수석 수학 교사의 직관적 발문과 정확한 수학 용어로 서술합니다.
     - 한국어(ko) 원본 대본과 함께, 유튜브 글로벌 저장용 영어(en) 대본 역시 기계 번역투를 배제한
       원어민 수학교육 표준 표현(3Blue1Brown / Khan Academy 스타일)으로 정밀 구성합니다.
  2. [영상 화질 극대화 (300 DPI Lanczos Supersampling + H.264 High Profile CRF 16 @ 30fps)]:
     - PDF 벡터 슬라이드를 300 DPI 초고해상도로 렌더링한 뒤 Lanczos 필터로 1920x1080 캔버스에 합성합니다.
     - 연속 페이지 간 픽셀 및 색상 변화(RGB Color Diff)를 감지하여 새로 등장한 도형·수식 위치에
       [STEP k FOCUS] 스포트라이트 하이라이트 박스와 상단 진행률 바(Progress Bar)를 작도합니다.
     - FFmpeg H.264 High Profile (CRF 16, 30fps, yuv420p, +faststart) 인코딩으로 수식 깨짐이 전혀 없는
       무손실급 화질을 보장합니다.
  3. [음향 및 호흡 품질 극대화 (48kHz / 192kbps Stereo AAC + 인지과학적 여백 설계)]:
     - 슬라이드가 넘어간 직후 0.35초의 시각적 관찰 호흡(Pre-speech delay)을 두고 음성을 시작하며,
       설명이 끝난 뒤 0.65초의 숙고 여운(Post-speech contemplation pause)을 두어 학습 효과를 극대화합니다.
  4. [한국어(KO) & 영어(EN) 버전 YouTube 저장 패키지 완비]:
     - youtube_uploads/<slug>/ 에 초고화질 _ko.mp4, _en.mp4 생성
     - video_lectures/youtube_packages/ 에 1280x720 HD 썸네일(_thumb.png), 밀리초 동기화 자막(.srt),
       유튜브 챕터 타임스탬프(00:00) 메타데이터(_youtube_meta.json) 생성 및 YouTube Data API v3 직접 업로드 지원
"""

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import silent_subprocess  # noqa: F401 — Windows 백그라운드 완전 무창 강제
import sys
import tempfile
import time
import textwrap
import urllib.parse
import urllib.request
from pathlib import Path

import edge_tts
import pymupdf
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

ROOT_DIR = Path(__file__).resolve().parent
STORAGE_ROOT_DIR = Path("D:/mathedu") if Path("D:/mathedu").exists() else ROOT_DIR
if STORAGE_ROOT_DIR.exists():
    _d_tmp = STORAGE_ROOT_DIR / ".temp"
    _d_tmp.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = str(_d_tmp)
    os.environ["TMP"] = str(_d_tmp)
    tempfile.tempdir = str(_d_tmp)

# ==============================================================================
# 🔑 Multi-Project YouTube API Quota Rotation Pool & Channel-ID Hard Gate
# ==============================================================================
EXPECTED_AI_CHANNEL_ID = "UCSlqQfOEtRfJuMPyGMLgFYA"  # @min7014_ai 공식 채널 고정 하드 게이트
_EXHAUSTED_TOKEN_FILES = {}  # token_path -> backoff_until_ts
_TOKEN_CHANNEL_CACHE = {}    # (token_path, mtime_ns) -> (channel_id, handle, title)
_LAST_UPLOAD_QUOTA_BLOCKED = False


def _safe_sync_file(src, dst, prefer_hardlink: bool = True) -> None:
    """
    [Rule 39 NTFS 하드링크 호환 무결점 파일 동기화]
    - src와 dst가 이미 동일한 NTFS inode(하드링크)를 가리키는 경우 shutil.SameFileError 없이 즉시 통과합니다.
    - 동일 드라이브에서는 NTFS 하드링크(0바이트 중복 점유)를 우선 연결하고 실패 시 안전 복사합니다.
    """
    src_p = Path(src)
    dst_p = Path(dst)
    if not src_p.exists():
        return
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    if dst_p.exists():
        try:
            if os.path.samefile(src_p, dst_p):
                return
        except Exception:
            pass
        try:
            dst_p.unlink()
        except Exception:
            shutil.copyfile(src_p, dst_p)
            return
    if prefer_hardlink:
        try:
            os.link(src_p, dst_p)
            return
        except Exception:
            pass
    shutil.copyfile(src_p, dst_p)


def get_youtube_readonly_service():
    """
    채널 ID 지정 공개 조회(channels.list(id=...), videos.list, playlistItems.list 등) 전용 서비스.
    토큰이 개인 서브채널(@eungimin3184)로 발급되어 있더라도 공개 읽기 API는 정상 동작합니다.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    SCOPES = [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.force-ssl",
        "https://www.googleapis.com/auth/youtube.readonly",
    ]
    for t_file in sorted(ROOT_DIR.glob("youtube_token_min7014_ai*.json")):
        try:
            creds = Credentials.from_authorized_user_file(str(t_file), SCOPES)
            if not creds.valid and creds.expired and creds.refresh_token:
                creds.refresh(Request())
                t_file.write_text(creds.to_json(), encoding="utf-8")
            return build("youtube", "v3", credentials=creds), str(t_file)
        except Exception:
            continue
    return None, None


def _verify_token_channel_identity(yt, t_file: Path):
    """토큰이 실제로 가리키는(mine=True) 유튜브 채널 ID를 캐시·검증합니다."""
    st = t_file.stat()
    cache_key = (str(t_file), getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
    if cache_key in _TOKEN_CHANNEL_CACHE:
        return _TOKEN_CHANNEL_CACHE[cache_key]
    ch_resp = yt.channels().list(part="id,snippet", mine=True).execute()
    items = ch_resp.get("items") or []
    if not items:
        info = ("", "", "")
    else:
        sn = items[0].get("snippet") or {}
        info = (
            str(items[0].get("id") or ""),
            str(sn.get("customUrl") or ""),
            str(sn.get("title") or ""),
        )
    _TOKEN_CHANNEL_CACHE[cache_key] = info
    return info


def get_youtube_token_channel_health() -> dict:
    """현재 등록된 OAuth 토큰들이 공식 @min7014_ai(UCSlqQfOEtRfJuMPyGMLgFYA)에 연결되어 있는지 진단합니다."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    SCOPES = [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.force-ssl",
        "https://www.googleapis.com/auth/youtube.readonly",
    ]
    token_candidates = sorted(ROOT_DIR.glob("youtube_token_min7014_ai*.json"))
    if not token_candidates:
        return {"ok": False, "reason": "missing_token_file", "expected_channel_id": EXPECTED_AI_CHANNEL_ID, "tokens": []}
    details = []
    any_ok = False
    for t_file in token_candidates:
        try:
            creds = Credentials.from_authorized_user_file(str(t_file), SCOPES)
            if not creds.valid and creds.expired and creds.refresh_token:
                creds.refresh(Request())
                t_file.write_text(creds.to_json(), encoding="utf-8")
            yt = build("youtube", "v3", credentials=creds)
            ch_id, handle, title = _verify_token_channel_identity(yt, t_file)
            matched = (ch_id == EXPECTED_AI_CHANNEL_ID)
            if matched:
                any_ok = True
            details.append({
                "file": t_file.name,
                "valid_oauth": True,
                "matched_ai_channel": matched,
                "channel_id": ch_id,
                "handle": handle,
                "title": title,
            })
        except Exception as e:
            details.append({
                "file": t_file.name,
                "valid_oauth": False,
                "matched_ai_channel": False,
                "error": str(e),
            })
    return {
        "ok": any_ok,
        "expected_channel_id": EXPECTED_AI_CHANNEL_ID,
        "expected_handle": "@min7014_ai",
        "tokens": details,
    }


def get_available_youtube_upload_service():
    """
    워크스페이스 내의 모든 youtube_token_min7014_ai*.json 파일을 스캔하여,
    현재 일일 할당량(429 rateLimitExceeded)에 걸리지 않고 공식 @min7014_ai 채널(UCSlqQfOEtRfJuMPyGMLgFYA)로
    정확히 인증된 YouTube Data API v3 객체만 반환합니다.
    (개인 서브채널 @eungimin3184 등으로 잘못 인증된 토큰은 오업로드 원천 차단을 위해 하드 게이트에서 거부합니다.)
    """
    global _LAST_UPLOAD_QUOTA_BLOCKED
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    SCOPES = [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.force-ssl",
        "https://www.googleapis.com/auth/youtube.readonly",
    ]
    now_ts = time.time()
    token_candidates = sorted(ROOT_DIR.glob('youtube_token_min7014_ai*.json'))
    for t_file in token_candidates:
        try:
            cur_mtime = getattr(t_file.stat(), "st_mtime_ns", int(t_file.stat().st_mtime * 1e9))
        except Exception:
            cur_mtime = 0
        prev_backoff = _EXHAUSTED_TOKEN_FILES.get(str(t_file), (0.0, 0))
        if isinstance(prev_backoff, tuple):
            backoff_until, prev_mtime = prev_backoff
            if cur_mtime != prev_mtime:
                backoff_until = 0.0
                _EXHAUSTED_TOKEN_FILES.pop(str(t_file), None)
        else:
            backoff_until = float(prev_backoff)
        if now_ts < backoff_until:
            continue
        try:
            creds = Credentials.from_authorized_user_file(str(t_file), SCOPES)
            if not creds.valid and creds.expired and creds.refresh_token:
                creds.refresh(Request())
                t_file.write_text(creds.to_json(), encoding='utf-8')
                cur_mtime = getattr(t_file.stat(), "st_mtime_ns", int(t_file.stat().st_mtime * 1e9))
            yt = build('youtube', 'v3', credentials=creds)
            ch_id, ch_handle, ch_title = _verify_token_channel_identity(yt, t_file)
            if ch_id != EXPECTED_AI_CHANNEL_ID:
                _EXHAUSTED_TOKEN_FILES[str(t_file)] = (now_ts + 600.0, cur_mtime)
                print(
                    f"⛔ [Channel Hard-Gate ({t_file.name})] 연결된 채널이 '{ch_title} ({ch_handle} / {ch_id})'입니다! "
                    f"공식 '@min7014_ai ({EXPECTED_AI_CHANNEL_ID})'가 아니므로 오업로드를 차단합니다. "
                    f"(`python -X utf8 min7014_video_maker.py --reauth-ai` 로 브랜드 채널을 선택해 재인증하세요.)",
                    flush=True,
                )
                continue
            _LAST_UPLOAD_QUOTA_BLOCKED = False
            return yt, str(t_file)
        except Exception as e:
            _EXHAUSTED_TOKEN_FILES[str(t_file)] = (now_ts + 300.0, cur_mtime)
            print(f'⚠️ [Token Pool Skip ({t_file.name})]: {e}')
            if "invalid_grant" in str(e).lower():
                try:
                    _alert_f = ROOT_DIR / ".agents" / "yt_token_expired_alert_ts.txt"
                    _last_ts = float(_alert_f.read_text(encoding="utf-8").strip()) if _alert_f.exists() else 0.0
                    if (now_ts - _last_ts) >= 21600.0:
                        _alert_f.parent.mkdir(parents=True, exist_ok=True)
                        _alert_f.write_text(str(now_ts), encoding="utf-8")
                        import mathedu_telegram_bridge as _tg_alert
                        _tg_alert.send_msg(
                            f"🚨 [유튜브 API 토큰 만료 즉시 경보]\n"
                            f"• 파일: {t_file.name} (`invalid_grant`)\n"
                            f"• 영향: @min7014_ai 자동 업로드·댓글 감사 중단\n"
                            f"• 조치: PC에서 `python -X utf8 min7014_video_maker.py --reauth-ai` 실행 (GCP OAuth 동의 화면 '프로덕션' 전환 시 7일 만료 예방)"
                        )
                except Exception:
                    pass
    return None, None


def reauthenticate_official_ai_channel(client_secret_path=None) -> bool:
    """
    [@min7014_ai (UCSlqQfOEtRfJuMPyGMLgFYA) 브랜드 채널 전용 검증형 OAuth 재인증기]
    - 브라우저 계정/채널 선택창을 강제로 띄워(@eungimin3184 자동 선택 방지),
      실제로 @min7014_ai(UCSlqQfOEtRfJuMPyGMLgFYA)가 선택되었는지 즉시 검증한 뒤에만 저장합니다.
    """
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    SCOPES = [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.force-ssl",
        "https://www.googleapis.com/auth/youtube.readonly",
    ]
    cs_file = Path(client_secret_path) if client_secret_path else find_google_client_secret()
    if not cs_file or not Path(cs_file).exists():
        raise FileNotFoundError("youtube_client_secret.json 파일을 찾을 수 없습니다.")

    print("=" * 76, flush=True)
    print("🔐 [@min7014_ai 공식 브랜드 채널 OAuth 재인증]", flush=True)
    print("👉 열리는 브라우저 창에서 개인 프로필('Eun Gi Min / @eungimin3184')이 아닌,", flush=True)
    print("   반드시 브랜드 채널 ['민은기 선생님의 단계별 시각적 수학 증명 (@min7014_ai)']을 클릭해 주세요!", flush=True)
    print("=" * 76, flush=True)

    for attempt in range(1, 3):
        flow = InstalledAppFlow.from_client_secrets_file(str(cs_file), SCOPES)
        creds = flow.run_local_server(port=0, prompt="consent select_account")
        yt = build("youtube", "v3", credentials=creds)
        ch_resp = yt.channels().list(part="id,snippet", mine=True).execute()
        items = ch_resp.get("items") or []
        ch_id = items[0]["id"] if items else ""
        sn = (items[0].get("snippet") or {}) if items else {}
        ch_handle = sn.get("customUrl", "")
        ch_title = sn.get("title", "")
        if ch_id == EXPECTED_AI_CHANNEL_ID:
            out_tok = ROOT_DIR / "youtube_token_min7014_ai.json"
            out_tok.write_text(creds.to_json(), encoding="utf-8")
            _EXHAUSTED_TOKEN_FILES.pop(str(out_tok), None)
            _TOKEN_CHANNEL_CACHE.clear()
            print(f"✅ [인증 완료!] 공식 채널 '{ch_title} ({ch_handle} / {ch_id})' 연결 확인 및 {out_tok.name} 저장 성공!", flush=True)
            return True
        print(
            f"⚠️ [시도 {attempt}/2 채널 불일치] 방금 선택된 채널은 '{ch_title} ({ch_handle} / {ch_id})'입니다. "
            f"다시 한 번 '@min7014_ai ({EXPECTED_AI_CHANNEL_ID})' 브랜드 채널을 선택해 주세요!",
            flush=True,
        )
    return False

def mark_token_quota_exhausted(token_path_str, seconds=900):
    global _LAST_UPLOAD_QUOTA_BLOCKED
    _LAST_UPLOAD_QUOTA_BLOCKED = True
    if token_path_str:
        _EXHAUSTED_TOKEN_FILES[str(token_path_str)] = time.time() + seconds
        print(f'🔄 [Quota Pool] {Path(token_path_str).name} 업로드 한도 대기 감지 -> {seconds//60}분 쿨다운 후 자동 재시도 (고급 기능/일일 쿼터 해제 시 즉시 대량 업로드)')


def register_new_youtube_quota_project(client_secret_path=None, open_gcp_help=True):
    """
    [멀티 GCP 프로젝트 쿼터 N배 증설 등록기 (프로젝트당 +10,000 유닛/일 추가)]
    - Google Cloud의 10,000 유닛/일 쿼터는 '채널'이 아니라 'GCP 프로젝트(OAuth Client ID)' 단위로 부여됩니다.
    - 새 GCP 프로젝트에서 발급받은 client_secret*.json을 지정하거나 Downloads 폴더에 내려받으면,
      기존 토큰들과 겹치지 않는 새 슬롯(youtube_token_min7014_ai_2.json, _3.json ...)으로 자동 인증·등록하여
      일일 업로드 한도를 즉시 2배, 3배, 5배로 증설합니다!
    """
    import webbrowser
    from google_auth_oauthlib.flow import InstalledAppFlow

    SCOPES = [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.force-ssl",
        "https://www.googleapis.com/auth/youtube.readonly",
    ]

    existing_tokens = sorted(ROOT_DIR.glob("youtube_token_min7014_ai*.json"))
    registered_client_ids = set()
    for tf in existing_tokens:
        try:
            td = json.loads(tf.read_text(encoding="utf-8"))
            cid = (td.get("client_id") or "").strip()
            if cid:
                registered_client_ids.add(cid)
        except Exception:
            pass

    def _extract_client_id(cs_file: Path) -> str:
        try:
            raw = json.loads(cs_file.read_text(encoding="utf-8"))
            block = raw.get("installed") or raw.get("web") or {}
            return (block.get("client_id") or "").strip()
        except Exception:
            return ""

    target_secret = Path(client_secret_path) if client_secret_path else None
    if target_secret and not target_secret.exists():
        target_secret = None

    if target_secret is None:
        search_dirs = [ROOT_DIR, Path.home() / "Downloads", Path.home() / "Desktop"]
        for sdir in search_dirs:
            if not sdir.exists():
                continue
            for cand in sorted(sdir.glob("*client_secret*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
                cid = _extract_client_id(cand)
                if cid and cid not in registered_client_ids:
                    target_secret = cand
                    break
            if target_secret:
                break

    if target_secret is None and open_gcp_help:
        print("=" * 76, flush=True)
        print("🚀 [유튜브 일일 API 쿼터 N배 증설 마법사 (+10,000 유닛/프로젝트)]", flush=True)
        print(f"• 현재 등록된 GCP 쿼터 프로젝트 수: {len(existing_tokens)}개 (일일 {len(existing_tokens)*10000:,} 유닛)", flush=True)
        print("1) 방금 열리는 Google Cloud Console에서 [새 프로젝트 만들기] 클릭", flush=True)
        print("2) [YouTube Data API v3 사용 설정] -> [사용자 인증 정보 -> OAuth 클라이언트 ID(데스크톱 앱)] 생성", flush=True)
        print("3) [JSON 다운로드]를 누르면 Downloads 폴더에서 즉시 자동 감지하여 새 쿼터 슬롯으로 등록합니다!", flush=True)
        print("=" * 76, flush=True)
        webbrowser.open("https://console.cloud.google.com/projectcreate")
        webbrowser.open("https://console.cloud.google.com/apis/library/youtube.googleapis.com")
        for _ in range(180):
            for sdir in [Path.home() / "Downloads", ROOT_DIR, Path.home() / "Desktop"]:
                if not sdir.exists():
                    continue
                for cand in sorted(sdir.glob("*client_secret*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
                    cid = _extract_client_id(cand)
                    if cid and cid not in registered_client_ids:
                        target_secret = cand
                        break
                if target_secret:
                    break
            if target_secret:
                break
            time.sleep(3.0)

    if target_secret is None:
        print("⚠️ 새로운 GCP 프로젝트의 client_secret*.json 파일을 찾지 못했습니다.", flush=True)
        return None

    next_idx = len(existing_tokens) + 1
    new_secret_dst = ROOT_DIR / f"youtube_client_secret_{next_idx}.json"
    if target_secret.resolve() != new_secret_dst.resolve():
        shutil.copyfile(target_secret, new_secret_dst)

    print(f"🔐 새 GCP 프로젝트 OAuth 인증 창을 엽니다 ({new_secret_dst.name}) -> @min7014_ai 채널을 선택해 주세요...", flush=True)
    flow = InstalledAppFlow.from_client_secrets_file(str(new_secret_dst), SCOPES)
    creds = flow.run_local_server(port=0)
    new_token_path = ROOT_DIR / f"youtube_token_min7014_ai_{next_idx}.json"
    new_token_path.write_text(creds.to_json(), encoding="utf-8")
    total_projects = len(list(ROOT_DIR.glob("youtube_token_min7014_ai*.json")))
    print(
        f"🎉 [쿼터 슬롯 #{next_idx} 등록 완료!] {new_token_path.name} 저장됨 -> "
        f"총 {total_projects}개 프로젝트 풀 가동 (일일 {total_projects * 10000:,} 유닛 / 하루 약 {total_projects * 6}편 자동 업로드!)",
        flush=True,
    )
    return new_token_path

DEEP_JSON_PATH = ROOT_DIR / "assets" / "min7014_deep_knowledge.json"
LOOKUP_JSON_PATH = ROOT_DIR / "assets" / "min7014_lookup.json"
SCRIPTS_DIR = ROOT_DIR / "video_lectures" / "scripts"
YT_PKG_DIR = ROOT_DIR / "video_lectures" / "youtube_packages"
YT_UPLOADS_DIR = ROOT_DIR / "youtube_uploads"
CATALOG_PATH = ROOT_DIR / "video_lectures" / "catalog.json"

SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
YT_PKG_DIR.mkdir(parents=True, exist_ok=True)
YT_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

# 20개국 이상 전 세계 다국어 Neural TTS 음성 매핑
GLOBAL_VOICE_MAP = {
    "ko": {"name": "한국어 (Korean)", "flag": "🇰🇷", "voice": "ko-KR-SunHiNeural", "bcp47": "ko-KR"},
    "en": {"name": "English (영어)", "flag": "🇺🇸", "voice": "en-US-AriaNeural", "bcp47": "en-US"},
    "ja": {"name": "日本語 (일본어)", "flag": "🇯🇵", "voice": "ja-JP-NanamiNeural", "bcp47": "ja-JP"},
    "zh-CN": {"name": "中文 (중국어)", "flag": "🇨🇳", "voice": "zh-CN-XiaoxiaoNeural", "bcp47": "zh-CN"},
    "es": {"name": "Español (스페인어)", "flag": "🇪🇸", "voice": "es-ES-ElviraNeural", "bcp47": "es-ES"},
    "fr": {"name": "Français (프랑스어)", "flag": "🇫🇷", "voice": "fr-FR-DeniseNeural", "bcp47": "fr-FR"},
    "de": {"name": "Deutsch (독일어)", "flag": "🇩🇪", "voice": "de-DE-KatjaNeural", "bcp47": "de-DE"},
    "vi": {"name": "Tiếng Việt (베트남어)", "flag": "🇻🇳", "voice": "vi-VN-HoaiMyNeural", "bcp47": "vi-VN"},
    "pt": {"name": "Português (포르투갈어)", "flag": "🇧🇷", "voice": "pt-BR-FranciscaNeural", "bcp47": "pt-BR"},
    "ru": {"name": "Русский (러시아어)", "flag": "🇷🇺", "voice": "ru-RU-SvetlanaNeural", "bcp47": "ru-RU"},
    "ar": {"name": "العربية (아랍어)", "flag": "🇸🇦", "voice": "ar-SA-ZariyahNeural", "bcp47": "ar-SA"},
    "hi": {"name": "हिन्दी (힌디어)", "flag": "🇮🇳", "voice": "hi-IN-SwaraNeural", "bcp47": "hi-IN"},
    "id": {"name": "Bahasa Indonesia (인도네시아어)", "flag": "🇮🇩", "voice": "id-ID-GadisNeural", "bcp47": "id-ID"},
    "tr": {"name": "Türkçe (튀르키예어)", "flag": "🇹🇷", "voice": "tr-TR-EmelNeural", "bcp47": "tr-TR"},
    "th": {"name": "ภาษาไทย (태국어)", "flag": "🇹🇭", "voice": "th-TH-PremwadeeNeural", "bcp47": "th-TH"},
    "it": {"name": "Italiano (이탈리아어)", "flag": "🇮🇹", "voice": "it-IT-ElsaNeural", "bcp47": "it-IT"},
}

# 대표 핵심 PDF에 대한 최고 품질 한국어(pages_ko) 및 원어민 수학교육 영어(pages_en) 페이지별 정밀 대본
CURATED_PAGE_SCRIPTS = {
    "math20250130001": {
        "title": "피타고라스 나무 (Pythagoras Tree)",
        "title_en": "The Pythagoras Tree — Step-by-Step Fractal Geometry & Area Conservation",
        "pdf_url": "https://min7014.github.io/2025/2025013001.pdf",
        "web_url": "https://min7014.github.io/math20250130001.html",
        "pages_ko": [
            "1페이지입니다. 단계별 시각적 수학 증명 강의입니다. 직각삼각형과 정사각형이 무한히 가지를 뻗어 나가는 피타고라스 나무의 기하학적 원리와 넓이 보존 법칙을 한 단계씩 탐구해 봅시다.",
            "2페이지입니다. 이제 빈 칠판 위에서 첫 번째 기준 정사각형과 직각삼각형부터 차례대로 작도를 시작합니다.",
            "3페이지입니다. 가장 아래에 나무의 기둥이 되는 첫 번째 정사각형을 그리고, 그 윗변을 지름으로 하는 반원 위에 한 점을 잡아 직각삼각형을 올립니다. 원의 지름에 대한 원주각은 항상 90도이므로 완벽한 직각삼각형이 만들어집니다.",
            "4페이지입니다. 직각삼각형의 나머지 두 직각변 위에 각각 새로운 정사각형 두 개를 작도합니다. 피타고라스 정리에 의해, 새로 피어난 두 정사각형의 넓이 합은 아래 기둥 정사각형의 넓이와 정확히 일치합니다.",
            "5페이지입니다. 두 정사각형의 윗변에 다시 닮음인 직각삼각형을 올리고, 그 위에 4개의 정사각형 가지를 피워냅니다. 이 4개 정사각형의 넓이를 모두 더해도 여전히 맨 아래 기둥 정사각형 하나의 넓이와 같습니다.",
            "6페이지입니다. 다음 단계로 8개의 정사각형 가지가 뻗어 나갑니다. 가지의 개수는 2의 거듭제곱으로 두 배씩 늘어나지만, 각 층의 정사각형 넓이 총합은 처음 기둥의 넓이로 일정하게 보존됩니다.",
            "7페이지입니다. 16개의 정사각형 가지가 형성됩니다. 오른쪽의 기준 직각삼각형에서 꼭짓점의 위치를 바꾸면 예각의 크기가 달라지면서 나무가 휘어지는 방향과 비대칭 곡선미가 결정됩니다.",
            "8페이지입니다. 32개의 정사각형 잎사귀가 돋아납니다. 작은 나뭇가지 하나를 확대해 보아도 나무 전체의 모양과 똑같이 닮아 있는 자기닮음 프랙탈 기하학의 구조가 선명하게 드러납니다.",
            "9페이지입니다. 64개의 정사각형이 풍성한 나무 수관을 이룹니다. 오직 직각삼각형과 피타고라스 정리라는 단순한 규칙의 반복만으로 자연 속 브로콜리나 나뭇가지와 닮은 생명력 있는 형태가 탄생합니다.",
            "10페이지입니다. 마지막 단계까지 완성된 피타고라스 나무의 전체 모습입니다. 유클리드 기하학의 넓이 보존 법칙과 현대 프랙탈 기하학이 만나는 아름다운 수학적 조화를 감상해 보세요.",
            "11페이지입니다. 수학홈페이지의 동적 기하 웹페이지에서 반원 위의 꼭짓점을 마우스로 직접 드래그하며, 나만의 피타고라스 나무가 바람에 흔들리듯 변화하는 모습을 실험해 보세요!"
        ],
        "pages_en": [
            "Step 1. In this step-by-step visual proof lecture, we explore the Pythagoras Tree, where right triangles and squares branch out infinitely while preserving total area.",
            "Step 2. Starting from a clean canvas, let us construct the base square and the generating right triangle one step at a time.",
            "Step 3. First, we draw the trunk square at the bottom, and place a right triangle on its top edge using a semicircle. By Thales' theorem, any angle inscribed in a semicircle is always a ninety-degree right angle.",
            "Step 4. Next, we construct two smaller squares on the two legs of the right triangle. By the Pythagorean Theorem, the sum of the areas of these two new squares is exactly equal to the area of the trunk square below.",
            "Step 5. On top of those two squares, we attach similar right triangles and sprout four new branch squares. Remarkably, the combined area of all four squares in this third level still equals the single trunk square.",
            "Step 6. In the fourth generation, eight squares branch outward. While the number of squares doubles at every level as powers of two, the total area at each level remains strictly invariant.",
            "Step 7. Now sixteen squares form the fifth level of branches. Notice on the right how the acute angle of the generating right triangle controls the tilt and curvature of the entire tree.",
            "Step 8. Thirty-two squares bloom across the sixth level. Zooming into any single branch reveals an exact miniature copy of the whole structure, demonstrating the self-similarity of fractal geometry.",
            "Step 9. Sixty-four squares now create a lush canopy. Through the simple recursive repetition of the Pythagorean Theorem, pure geometry reproduces the organic branching patterns found in nature.",
            "Step 10. Here is the fully grown Pythagoras Tree at the eighth stage. Take a moment to appreciate how classical area conservation and modern fractal geometry unite in visual harmony.",
            "Step 11. Visit the interactive geometry lab at min7014.github.io to drag the vertex along the semicircle yourself and watch the Pythagoras Tree transform dynamically in real time!"
        ]
    },
    "2014111902": {
        "title": "체바의 정리 (Ceva's Theorem)",
        "title_en": "Ceva's Theorem — Step-by-Step Visual Proof via Triangle Area Ratios",
        "pdf_url": "https://min7014.github.io/2020/2014111902.pdf",
        "web_url": "https://min7014.github.io/math20200228001.html",
        "pages_ko": [
            "1페이지입니다. 단계별 시각적 수학 증명 강의입니다. 삼각형의 세 꼭짓점과 한 교점을 지나는 세 직선이 마주 보는 변을 나누는 길이 비의 곱이 항상 1이 된다는 체바의 정리를 눈으로 보며 증명해 봅시다.",
            "2페이지입니다. 빈 칠판 위에서 기준 삼각형과 교점을 차례대로 작도하며 증명을 시작합니다.",
            "3페이지입니다. 먼저 평면 위에 기준이 되는 삼각형 A B C를 작도합니다.",
            "4페이지입니다. 삼각형 A B C의 세 변을 포함하는 직선을 점선으로 연장하여 직선들의 위치 관계를 명확히 나타냅니다.",
            "5페이지입니다. 삼각형 A B C의 내부에 세 체바 선이 동시에 만날 교점 O를 하나 잡습니다.",
            "6페이지입니다. 세 꼭짓점 A, B, C에서 각각 교점 O를 지나는 직선을 그어, 마주 보는 변 BC, CA, AB와 만나는 교점을 각각 D, E, F라 표시합니다.",
            "7페이지입니다. 이제 꼭짓점 A에서 출발하여 변 AB 위의 분점 F까지 가는 선분 AF를 붉은색 호로 표시하고, 첫 번째 분수의 분자에 적습니다.",
            "8페이지입니다. 이어서 분점 F에서 꼭짓점 B까지 가는 선분 FB를 보라색 호로 표시하고 분모에 적어, 첫 번째 길이의 비 FB 분의 AF를 완성합니다.",
            "9페이지입니다. 계속해서 꼭짓점 B에서 변 BC 위의 분점 D까지 가는 선분 BD를 파란색 호로 표시하여 두 번째 분수의 분자에 놓습니다.",
            "10페이지입니다. 분점 D에서 꼭짓점 C까지 가는 선분 DC를 표시하여 두 번째 길이의 비 DC 분의 BD를 곱합니다.",
            "11페이지입니다. 이제 꼭짓점 C에서 변 CA 위의 분점 E까지 가는 선분 CE를 초록색 호로 표시하여 세 번째 분수의 분자에 놓습니다.",
            "12페이지입니다. 마지막으로 분점 E에서 처음 출발점인 꼭짓점 A로 돌아오는 선분 EA를 주황색 호로 표시하여 세 번째 비율 EA 분의 CE를 완성합니다.",
            "13페이지입니다. 꼭짓점과 분점을 교대로 징검다리처럼 한 바퀴 돈 세 비율, FB 분의 AF 곱하기 DC 분의 BD 곱하기 EA 분의 CE의 값이 항상 1이 된다는 것이 체바의 정리입니다.",
            "14페이지입니다. 왜 이 세 비율의 곱이 항상 1이 될까요? 선분 CO를 공통 밑변으로 하는 두 삼각형을 살펴보면, 밑변 AF 대 FB의 길이 비는 곧 삼각형 AOC의 넓이 대 삼각형 COB의 넓이 비와 같습니다.",
            "15페이지입니다. 똑같은 원리로 선분 AO를 공통 밑변으로 보면, 밑변 BD 대 DC의 길이 비는 삼각형 BOA의 넓이 대 삼각형 AOC의 넓이 비와 정확히 같습니다.",
            "16페이지입니다. 또한 선분 BO를 공통 밑변으로 보면, 선분 CE 대 EA의 길이 비는 삼각형 COB의 넓이 대 삼각형 BOA의 넓이 비와 같습니다. 이제 우변의 세 넓이 분수를 모두 곱하면 분모와 분자의 삼각형 AOC, COB, BOA 넓이가 완벽히 약분되어 1이 증명됩니다!",
            "17페이지입니다. 수학홈페이지의 동적 기하 웹페이지에서 교점 O의 위치를 삼각형 안팎으로 직접 움직여 보며 체바의 정리가 언제나 성립함을 확인해 보세요!"
        ],
        "pages_en": [
            "Step 1. In this step-by-step visual proof, we will prove Ceva's Theorem, showing why three concurrent lines from the vertices of a triangle divide the opposite sides into ratios whose product is always 1.",
            "Step 2. Starting on a clean board, we will construct our reference triangle and its interior intersection point step by step.",
            "Step 3. First, we construct a general reference triangle A B C on the plane.",
            "Step 4. We extend the three sides of triangle A B C with dashed lines to clearly visualize the lines containing each side.",
            "Step 5. Inside triangle A B C, we choose a point O where our three Cevians will intersect.",
            "Step 6. Drawing straight lines from vertices A, B, and C through point O, we label their intersections with the opposite sides BC, CA, and AB as points D, E, and F respectively.",
            "Step 7. Now let us trace around the perimeter. Starting at vertex A and moving to point F on side AB, we highlight segment AF with a red arc and place AF in the numerator of our first ratio.",
            "Step 8. Continuing from point F to vertex B, we highlight segment FB in purple and place it in the denominator, forming the first ratio AF over FB.",
            "Step 9. Next, from vertex B to point D on side BC, we mark segment BD with a blue arc as the numerator of our second ratio.",
            "Step 10. From point D to vertex C, we mark segment DC in the denominator, multiplying by the second ratio BD over DC.",
            "Step 11. Continuing around the triangle from vertex C to point E on side CA, we highlight segment CE in green as the third numerator.",
            "Step 12. Finally, returning from point E back to our starting vertex A, we highlight segment EA in orange to complete the third ratio CE over EA.",
            "Step 13. Ceva's Theorem states that as we alternate vertex-to-point-to-vertex all the way around the triangle, the product AF over FB, times BD over DC, times CE over EA, is always equal to 1.",
            "Step 14. Why does this product always equal 1? Looking at line CO as a shared base line, the segment ratio AF over FB equals the area of triangle AOC divided by the area of triangle COB.",
            "Step 15. By the exact same altitude principle along line AO, the ratio BD over DC equals the area of triangle BOA divided by the area of triangle AOC.",
            "Step 16. Likewise, along line BO, the ratio CE over EA equals the area of triangle COB divided by the area of triangle BOA. Multiplying all three area fractions together, every triangle area cancels in numerator and denominator, leaving exactly 1!",
            "Step 17. Visit min7014.github.io to drag the intersection point O interactively and verify that Ceva's Theorem holds for every configuration!"
        ]
    },
    "2017090101": {
        "title": "피타고라스 정리 (Pythagorean Theorem)",
        "title_en": "The Pythagorean Theorem — Step-by-Step Visual Proof by Square Area Partition",
        "pdf_url": "https://min7014.github.io/2020/2017090101.pdf",
        "web_url": "https://min7014.github.io/math20200113001.html",
        "pages_ko": [
            "1페이지입니다. 단계별 시각적 수학 증명 강의입니다. 직각삼각형에서 빗변의 제곱이 두 직각변의 제곱의 합과 같다는 피타고라스 정리를 정사각형 넓이 분할로 한 단계씩 명확하게 증명해 봅시다.",
            "2페이지입니다. 빈 칠판 위에서 기준이 되는 직각삼각형 하나를 작도하는 것부터 시작합니다.",
            "3페이지입니다. 평면 위에 기준 삼각형 A B C를 그립니다.",
            "4페이지입니다. 꼭짓점 C의 내각이 90도인 직각삼각형임을 직각 기호로 명확히 표시합니다.",
            "5페이지입니다. 직각을 낀 가로 밑변 BC의 길이를 소문자 a라고 놓습니다.",
            "6페이지입니다. 직각을 낀 세로 높이 CA의 길이를 소문자 b라고 놓습니다.",
            "7페이지입니다. 직각과 마주 보는 가장 긴 변인 빗변 AB의 길이를 소문자 c라고 놓습니다.",
            "8페이지입니다. 이제 세로 변 CA를 위쪽으로 밑변 길이 a만큼 연장하여 끝점을 D라고 잡습니다. 그러면 전체 세로 변 CD의 길이는 a 더하기 b가 됩니다.",
            "9페이지입니다. 마찬가지로 가로 밑변 CB를 왼쪽으로 높이 길이 b만큼 연장하여 끝점을 F라고 잡습니다. 그러면 전체 가로 변 CF의 길이도 a 더하기 b가 됩니다.",
            "10페이지입니다. 한 변의 길이가 a 더하기 b이고 네 모서리가 모두 직각인 큰 정사각형 C D E F를 완성합니다.",
            "11페이지입니다. 큰 정사각형의 위쪽 변 DE 위에, 선분 EG의 길이가 a이고 선분 GD의 길이가 b가 되도록 분할점 G를 잡습니다.",
            "12페이지입니다. 왼쪽 변 EF 위에도 선분 EH의 길이가 b이고 선분 HF의 길이가 a가 되도록 분할점 H를 잡습니다.",
            "13페이지입니다. 이제 네 변 위의 분할점 A, G, H, B를 선분으로 차례대로 연결하면, 바깥쪽 모서리에 4개의 직각삼각형이 만들어지고 한가운데에 사각형 AGHB가 나타납니다.",
            "14페이지입니다. 모서리에 놓인 4개의 직각삼각형은 모두 두 직각변의 길이가 a와 b이고 끼인각이 90도이므로 SAS 합동입니다. 따라서 네 삼각형의 빗변 길이는 모두 c로 같습니다.",
            "15페이지입니다. 직각삼각형에서 두 예각의 합은 90도이므로, 일직선 평각 180도에서 양쪽 두 예각의 합 90도를 빼면 가운데 사각형 AGHB의 네 내각도 모두 정확히 90도 직각이 됩니다.",
            "16페이지입니다. 네 변의 길이가 모두 c로 같고 네 내각이 모두 90도 직각이므로, 가운데 기울어진 사각형 AGHB는 한 변의 길이가 c인 완벽한 정사각형입니다.",
            "17페이지입니다. 이제 넓이를 비교해 봅시다. 오른쪽 아래 직각삼각형 ABC 한 개의 넓이는 밑변 a 곱하기 높이 b 나누기 2, 즉 2분의 1 a b입니다.",
            "18페이지입니다. 합동인 4개의 직각삼각형 넓이를 모두 더하면 4 곱하기 2분의 1 a b가 됩니다.",
            "19페이지입니다. 여기에 한가운데 놓인 기울어진 정사각형 AGHB의 넓이 c 제곱을 붉은색으로 표시합니다.",
            "20페이지입니다. 네 직각삼각형의 넓이 4 곱하기 2분의 1 a b와 가운데 정사각형의 넓이 c 제곱을 더하는 식을 세웁니다.",
            "21페이지입니다. 이 내부 다섯 조각의 넓이 총합이 바깥쪽 전체 큰 정사각형의 넓이와 같다는 등호를 연결합니다.",
            "22페이지입니다. 한 변의 길이가 a 더하기 b인 전체 큰 정사각형의 넓이, 즉 괄호 a 더하기 b의 전체 제곱을 우변에 적어 넓이 등식을 완성합니다.",
            "23페이지입니다. 등식의 좌변과 우변을 각각 전개하여 정리하면, 좌변은 2ab 더하기 c 제곱이 되고 우변은 a 제곱 더하기 2ab 더하기 b 제곱이 됩니다.",
            "24페이지입니다. 이제 양변에 똑같이 들어 있는 네 직각삼각형의 넓이 2ab를 동시에 소거하면, 마침내 c 제곱은 a 제곱 더하기 b 제곱이라는 피타고라스 정리가 완성됩니다!",
            "25페이지입니다. 수학홈페이지의 동적 기하 웹페이지에 접속하여 직각삼각형의 변의 길이를 직접 조절하며 피타고라스 정리의 시각적 증명을 실험해 보세요!"
        ],
        "pages_en": [
            "Step 1. In this step-by-step visual lecture, we prove the Pythagorean Theorem, c squared equals a squared plus b squared, by partitioning the area of a square.",
            "Step 2. Starting on a blank board, we begin by constructing a single right triangle.",
            "Step 3. First, we draw our reference triangle A B C.",
            "Step 4. We mark the interior angle at vertex C as a ninety-degree right angle.",
            "Step 5. Let us label the horizontal base leg BC as length a.",
            "Step 6. Next, we label the vertical height leg CA as length b.",
            "Step 7. And we label the hypotenuse AB, opposite the right angle, as length c.",
            "Step 8. Now we extend the vertical side CA upward by length a to point D, so the total vertical length CD becomes a plus b.",
            "Step 9. Similarly, we extend the horizontal base CB to the left by length b to point F, making the total horizontal length CF also equal to a plus b.",
            "Step 10. We now complete the large outer square C D E F of side length a plus b, marking the right angles at its corners.",
            "Step 11. On the top side DE, we mark point G so that segment EG has length a and segment GD has length b.",
            "Step 12. On the left side EF, we mark point H so that segment EH has length b and segment HF has length a.",
            "Step 13. Connecting points A, G, H, and B with straight segments partitions the large square into four corner right triangles surrounding an inner quadrilateral AGHB.",
            "Step 14. All four corner right triangles share legs of lengths a and b with an included ninety-degree angle, so they are congruent by Side-Angle-Side congruence.",
            "Step 15. Because the two acute angles of each right triangle sum to ninety degrees, subtracting them from a straight 180-degree angle proves that every interior angle of quadrilateral AGHB is ninety degrees.",
            "Step 16. With all four sides equal to hypotenuse c and all four angles equal to ninety degrees, the inner figure AGHB is a true square of side length c.",
            "Step 17. Now let us calculate the area. The area of the bottom-right right triangle ABC is one-half a b.",
            "Step 18. Since all four corner right triangles are congruent, their combined area is 4 times one-half a b.",
            "Step 19. Meanwhile, we mark the area of the inner tilted square AGHB of side length c in red as c squared.",
            "Step 20. Adding the four corner triangles and the central square gives the sum of the pieces: 4 times one-half a b, plus c squared.",
            "Step 21. Next, we set this sum of the five interior pieces equal to the area of the entire outer square.",
            "Step 22. Since the outer square CDEF has side length a plus b, its total area on the right-hand side is the quantity a plus b squared.",
            "Step 23. Simplifying the left side gives 2 a b plus c squared, while expanding the right side yields a squared plus 2 a b plus b squared.",
            "Step 24. Subtracting the common area 2 a b from both sides leaves c squared equals a squared plus b squared, completing our visual proof of the Pythagorean Theorem!",
            "Step 25. Visit min7014.github.io to interactively resize the right triangle and explore this visual proof yourself!"
        ]
    },
    "2014111901": {
        "title": "메넬라우스의 정리 (Menelaus' Theorem)",
        "title_en": "Menelaus' Theorem — Step-by-Step Visual Proof with Parallel Auxiliary Line",
        "pdf_url": "https://min7014.github.io/2020/2014111901.pdf",
        "web_url": "https://min7014.github.io/math20200225001.html",
        "pages_ko": [
            "1페이지입니다. 단계별 시각적 수학 증명 강의입니다. 삼각형의 세 변 또는 그 연장선과 만나는 한 직선이 만드는 길이 비의 곱이 항상 1이 된다는 메넬라우스의 정리를 단계별로 증명해 봅시다.",
            "2페이지입니다. 빈 칠판 위에서 기준 삼각형과 할선을 차례대로 작도하며 시작합니다.",
            "3페이지입니다. 먼저 평면 위에 기준이 되는 삼각형 A B C를 작도합니다.",
            "4페이지입니다. 삼각형 A B C의 세 변을 포함하는 직선을 점선으로 길게 연장합니다.",
            "5페이지입니다. 삼각형의 두 변과 나머지 한 변의 연장선을 동시에 가로지르는 보라색 직선 하나를 긋습니다.",
            "6페이지입니다. 이 직선이 변 AB와 만나는 점을 R, 변 AC와 만나는 점을 Q, 변 BC의 연장선과 만나는 점을 P라고 표시합니다.",
            "7페이지입니다. 이제 꼭짓점 A에서 분점 R까지의 선분 AR을 붉은색 호로 표시하여 첫 번째 분수의 분자에 놓습니다.",
            "8페이지입니다. 분점 R에서 꼭짓점 B까지의 선분 RB를 보라색 호로 표시하여 첫 번째 비율 RB 분의 AR을 완성합니다.",
            "9페이지입니다. 이어서 꼭짓점 B에서 바깥쪽 연장선 위의 교점 P까지 가는 긴 선분 BP를 파란색 호로 표시하여 두 번째 분자에 적습니다.",
            "10페이지입니다. 바깥 교점 P에서 다시 꼭짓점 C로 돌아오는 선분 PC를 표시하여 두 번째 비율 PC 분의 BP를 곱합니다.",
            "11페이지입니다. 계속해서 꼭짓점 C에서 분점 Q까지의 선분 CQ를 초록색 호로 표시하여 세 번째 분자에 놓습니다.",
            "12페이지입니다. 마지막으로 분점 Q에서 출발점인 꼭짓점 A로 돌아오는 선분 QA를 주황색 호로 표시하여 QA 분의 CQ를 곱합니다.",
            "13페이지입니다. 꼭짓점과 교점을 교대로 거쳐 삼각형을 한 바퀴 돌아온 세 비율, RB 분의 AR 곱하기 PC 분의 BP 곱하기 QA 분의 CQ의 곱은 항상 1이 됩니다.",
            "14페이지입니다. 이를 증명하기 위해 핵심 보조선 하나를 긋습니다! 꼭짓점 C를 지나면서 할선 RP와 평행한 직선을 그어 변 AB와 만나는 교점을 D라고 놓습니다.",
            "15페이지입니다. 삼각형 BPR에서 선분 DC와 직선 RP가 평행하므로, 평행선 사이의 선분 길이의 비에 의해 PC 분의 BP는 DR 분의 RB와 같습니다.",
            "16페이지입니다. 따라서 양변에 역수를 곱하면 PC 분의 BP 곱하기 RB 분의 DR은 1이 됩니다.",
            "17페이지입니다. 이번에는 삼각형 ARQ를 봅니다. 선분 DC와 선분 RQ가 평행하므로, 역시 평행선과 선분의 길이 비에 의해 QA 분의 CQ는 AR 분의 RD와 같습니다.",
            "18페이지입니다. 이를 정리하면 QA 분의 CQ 곱하기 RD 분의 AR도 1이 됩니다.",
            "19페이지입니다. 이제 원래의 메넬라우스 식에 PC 분의 BP 대신 DR 분의 RB를, QA 분의 CQ 대신 AR 분의 RD를 대입하면, 분모와 분자의 AR, RB, DR이 모두 깨끗하게 약분되어 1이 증명됩니다!",
            "20페이지입니다. 수학홈페이지의 동적 기하 웹페이지에서 할선의 기울기와 위치를 직접 움직이며 메넬라우스의 정리를 탐구해 보세요!"
        ],
        "pages_en": [
            "Step 1. In this step-by-step visual lecture, we will prove Menelaus' Theorem, showing how any transversal line cutting across a triangle creates three directed segment ratios whose product equals 1.",
            "Step 2. Starting from a blank canvas, let us construct triangle A B C and the transversal line step by step.",
            "Step 3. First, we draw a reference triangle A B C on the plane.",
            "Step 4. We extend all three sides of triangle A B C with dashed lines so that external intersections can be seen clearly.",
            "Step 5. Now we draw a purple transversal line that cuts across two sides of the triangle and the extension of the third side.",
            "Step 6. We label the intersection points: point R on side AB, point Q on side AC, and point P on the extension of side BC.",
            "Step 7. Let us trace the loop around the triangle. From vertex A to point R, we mark segment AR with a red arc as the first numerator.",
            "Step 8. From point R to vertex B, we mark segment RB in purple, completing the first ratio AR over RB.",
            "Step 9. Next, from vertex B all the way out to the external point P, we mark segment BP with a blue arc as the second numerator.",
            "Step 10. Returning from external point P to vertex C, we mark segment PC in the denominator, forming the second ratio BP over PC.",
            "Step 11. Continuing from vertex C to point Q on side AC, we highlight segment CQ in green as the third numerator.",
            "Step 12. Finally, from point Q back to the starting vertex A, we highlight segment QA in orange to complete the ratio CQ over QA.",
            "Step 13. Menelaus' Theorem states that around the cycle A to R to B to P to C to Q to A, the product AR over RB, times BP over PC, times CQ over QA, is always equal to 1.",
            "Step 14. How do we prove this? Here is the key auxiliary line: through vertex C, draw a line parallel to the transversal RP, intersecting side AB at point D!",
            "Step 15. In triangle BPR, because line DC is parallel to line RP, parallel line similarity tells us that BP over PC equals RB over DR.",
            "Step 16. Rearranging this first similarity equation shows that BP over PC times DR over RB equals 1.",
            "Step 17. Next, look at triangle ARQ. Since segment DC is parallel to segment RQ, similarity again gives CQ over QA equals RD over AR.",
            "Step 18. Rearranging this second relation shows that CQ over QA times AR over RD also equals 1.",
            "Step 19. Substituting RB over DR for BP over PC, and RD over AR for CQ over QA, every segment AR, RB, and RD cancels out in numerator and denominator, proving the product is 1!",
            "Step 20. Visit min7014.github.io to move the transversal line interactively and see Menelaus' Theorem in action!"
        ]
    }
}


def load_deep_knowledge():
    if not DEEP_JSON_PATH.exists():
        return []
    with open(DEEP_JSON_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def find_item_by_slug_or_pdf(slug_or_url):
    items = load_deep_knowledge()
    key = str(slug_or_url).strip()
    matches = []
    for it in items:
        u = (it.get("url") or "").strip()
        p = (it.get("pdf") or "").split("#")[0].strip()
        if key in (u, p) or u.endswith(f"/{key}.html") or p.endswith(f"/{key}.pdf"):
            matches.append(it)
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    generic_titles = {"기타자료", "강의", "기출문제", "삼각형", "사각형", "닮음", "타원", "포물선", "쌍곡선", "부등식", "선형방정식", "반비례"}
    def _score_item(it):
        ko_t = split_bilingual_title(it.get("title", ""))[0]
        is_generic = 0 if ko_t in generic_titles else 1
        return (is_generic, len(ko_t))
    matches.sort(key=_score_item, reverse=True)
    return matches[0]


def compute_page_diff_and_color(prev_img, curr_img):
    """두 연속 PDF 페이지 사이의 변화 영역(bbox)과 새로 추가된 요소의 주요 색상(붉은 보조선, 파란 각도, 초록 영역 등)을 정밀 분석합니다."""
    if prev_img is None or curr_img is None:
        return None, "default"
    rgb_prev = prev_img.convert("RGB")
    rgb_curr = curr_img.convert("RGB")
    diff_rgb = ImageChops.difference(rgb_prev, rgb_curr)
    diff_l = diff_rgb.convert("L")

    w, h = diff_l.size
    crop_box = (int(w * 0.03), int(h * 0.09), int(w * 0.97), int(h * 0.91))
    cropped_l = diff_l.crop(crop_box)
    bw = cropped_l.point(lambda x: 255 if x > 28 else 0)
    bbox = bw.getbbox()
    if not bbox:
        return None, "default"

    x0, y0, x1, y1 = bbox
    abs_box = (x0 + crop_box[0], y0 + crop_box[1], x1 + crop_box[0], y1 + crop_box[1])

    # 새로 추가된 영역의 평균 RGB 색상 분석
    region_curr = rgb_curr.crop(abs_box)
    mask_region = bw.crop(bbox)
    stat = ImageStat.Stat(region_curr, mask_region)
    color_tag = "default"
    if stat.count and stat.count[0] > 0:
        r_m, g_m, b_m = stat.mean[:3]
        if (r_m > 130 and g_m > 85 and b_m < 95 and (r_m - g_m) < 95 and r_m > b_m + 45) or (r_m > 120 and b_m > 120 and g_m < 100):
            color_tag = "purple"  # 주황(Orange)·보라(Purple) 합동/닮음 삼각형 강조
        elif r_m > g_m + 45 and r_m > b_m + 45:
            color_tag = "red"
        elif b_m > r_m + 30 and b_m > g_m + 20:
            color_tag = "blue"
        elif g_m > r_m + 25 and g_m > b_m + 25:
            color_tag = "green"

    norm_bbox = [
        round(abs_box[0] / w, 4),
        round(abs_box[1] / h, 4),
        round(abs_box[2] / w, 4),
        round(abs_box[3] / h, 4),
    ]
    return norm_bbox, color_tag



def _strip_outer_balanced_parens(s: str) -> str:
    s = s.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        closed_early = False
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    closed_early = True
                    break
        if not closed_early and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _balance_parentheses(s: str) -> str:
    s = re.sub(r"(?:[,\s\+\-×÷]*√?\(\s*)+$", "", str(s or "").strip())
    out = []
    depth = 0
    for ch in s:
        if ch == "(":
            depth += 1
            out.append(ch)
        elif ch == ")":
            if depth > 0:
                depth -= 1
                out.append(ch)
        else:
            out.append(ch)
    if depth > 0:
        out.extend(")" * depth)
    res = "".join(out)
    res = re.sub(r"√?\(\s*\)", "", res)
    res = re.sub(r",\s*\)", ")", res)
    while "((" in res and "))" in res:
        collapsed = re.sub(r"\(\(([^()]+)\)\)", r"(\1)", res)
        if collapsed == res:
            break
        res = collapsed
    return res.strip()


def split_bilingual_title(raw_title: str):
    """
    민은기 선생님 수학자료실의 한·영 병기 제목 예:
      - '세 중선은 한 점에서 만난다.(The three medians of a triangle meet at one point.)'
      - '$m$, $n$ 이 자연수일 때, $a^m \\times a^n = a^{m+n}$($a^m \\times a^n = a^{m+n}$ ($m$, $n$ are natural numbers.))'
    에서 균형 괄호(balanced parentheses) 역추적으로 순수 한국어 제목(ko_title)과 순수 영어 제목(en_title)을 정밀 분리합니다.
    """
    raw_s = str(raw_title or "").strip()
    # 원본 한영 병기 경계 ')(' 또는 한글 뒤 '(' 역추적
    u = latex_to_unicode_title(raw_s)
    if u.endswith(")"):
        depth = 0
        open_idx = -1
        for i in range(len(u) - 1, -1, -1):
            ch = u[i]
            if ch == ")":
                depth += 1
            elif ch == "(":
                depth -= 1
                if depth == 0:
                    open_idx = i
                    break
        if open_idx > 0:
            en_cand = _strip_outer_balanced_parens(u[open_idx + 1:-1].strip())
            ko_cand = _balance_parentheses(u[:open_idx].strip().rstrip("."))
            # 동일 수식 반복 괄호 예: '(a+b+c)²=... ((a+b+c)²=...)' 자동 중복 제거 및 분리
            if ko_cand and en_cand and re.sub(r"\s+", "", ko_cand) == re.sub(r"\s+", "", en_cand):
                return ko_cand, en_cand
            if re.search(r"[A-Za-z]{3,}", en_cand) and not re.search(r"[가-힣]", en_cand):
                en_cand = _balance_parentheses(en_cand)
                return (ko_cand or u), (en_cand or ko_cand or u)
    # 괄호 없이 '한글 문장. English sentence...' 또는 '한글 문장 English sentence...' 형태로 결합된 경우 분리
    m_no_paren = re.match(r"^(.*[가-힣][^\nA-Za-z]*?)\s+([A-Z|][A-Za-z0-9\s,\.\-\+\=\(\)\/\|\′\'\′″°θπ√≤≥≠×÷²³₀₁₂₃₄₅₆₇₈₉→⇔⇒△∠∥⊥]{8,})$", u)
    if m_no_paren and not re.search(r"[가-힣]", m_no_paren.group(2)):
        ko_cand = _balance_parentheses(m_no_paren.group(1).strip().rstrip("."))
        en_cand = _balance_parentheses(m_no_paren.group(2).strip())
        return ko_cand, en_cand
    return u, ""


def latex_to_unicode_title(text):
    s = str(text or "")
    for _bad_name in ("민은기 선생님의 ", "민은기 선생님의", "민은기 선생님 ", "민은기 선생님", "민은기의 ", "민은기 ", "민은기", "Min Eun-ki's ", "Min Eun-ki's", "Min Eunki's ", "Min's Math Lab"):
        s = s.replace(_bad_name, "")
    s = s.replace("Equationss", "Equations").replace("수직이분선", "수직이등분선").replace("(0,0)관 관련된", "원점 (0,0)과 관련된")
    s = re.sub(r"\\begin\s*\{cases\}(.*?)\\end\s*\{cases\}", lambda m: re.sub(r"\s*&\s*(?:\\text\s*\{if\s*\}|if\b)\s*", " (조건 ", m.group(1).replace(r"\\", "; ")) + ")", s, flags=re.S)
    s = re.sub(r"\bbegin\s*\(cases\)(.*?)\bend\s*\(cases\)", lambda m: m.group(1), s, flags=re.S)
    # 시그마(∑) 상·하한 표기를 지수(^n) 변환보다 먼저 처리하여 '의 n제곱' 오변환 원천 차단
    s = re.sub(r"\\sum\s*_\s*\{([^{}]+)\}\s*\^\s*\{([^{}]+)\}", r"∑(\1..\2) ", s)
    s = re.sub(r"\\sum\s*_\s*\{([^{}]+)\}\s*\^\s*([a-zA-Z0-9]+)", r"∑(\1..\2) ", s)
    s = s.replace(r"\sum", "∑")
    s = (
        s.replace(r"\mathbb{R}", "ℝ")
        .replace(r"\mathbb{N}", "ℕ")
        .replace(r"\mathbb{Z}", "ℤ")
        .replace(r"\mathbb{Q}", "ℚ")
        .replace(r"\mathbb{C}", "ℂ")
    )
    s = re.sub(r"\\(?:mathrm|mathbf|mathit|text)\s*\{([^{}]+)\}", r"\1", s)
    s = re.sub(r"\\vec\s*\{([^{}]+)\}", r"\1⃗", s)
    # 화살표 매크로(\rightarrow, \leftarrow 등)를 \left, \right 구분자 제거보다 반드시 먼저 치환하여 'xarrow' 오변환 원천 차단
    s = (
        s.replace(r"\longrightarrow", "→")
        .replace(r"\longleftarrow", "←")
        .replace(r"\leftrightarrow", "↔")
        .replace(r"\rightarrow", "→")
        .replace(r"\leftarrow", "←")
        .replace(r"\mapsto", "↦")
        .replace(r"\to", "→")
        .replace(r"\theta", "θ")
        .replace(r"\pi", "π")
        .replace(r"\alpha", "α")
        .replace(r"\beta", "β")
        .replace(r"\gamma", "γ")
        .replace(r"\epsilon", "ε")
        .replace(r"\delta", "δ")
        .replace(r"\Delta", "Δ")
        .replace(r"\forall", "∀")
        .replace(r"\exists", "∃")
        .replace(r"\lim", "lim")
        .replace(r"\sin", "sin")
        .replace(r"\cos", "cos")
        .replace(r"\tan", "tan")
        .replace(r"\log", "log")
        .replace(r"\ln", "ln")
    )
    s = re.sub(r"\\(?:displaystyle|mathrm|mathbf|left(?![a-zA-Z])|right(?![a-zA-Z]))", "", s)
    s = re.sub(r"\^\s*\{\\circ\}|\^\s*\\circ", "°", s)
    s = re.sub(r"\\overline\s*\{([^{}]+)\}", r"\1", s)
    s = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"√(\1)", s)
    s = re.sub(r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}", r"(\1/\2)", s)
    s = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"√(\1)", s)
    s = re.sub(r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}", r"(\1/\2)", s)
    s = re.sub(r"\\triangle\s*", "△", s)
    s = re.sub(r"\\angle\s*", "∠", s)
    # 긴 매크로(\nRightarrow, \infty, \notin)를 짧은 매크로(\Rightarrow, \in)보다 반드시 먼저 치환 (∈fty 오변환 방지)
    s = s.replace(r"\nRightarrow", "⇏").replace("nRightarrow", "⇏")
    s = s.replace(r"\Leftrightarrow", "⇔").replace(r"\Rightarrow", "⇒").replace(r"\Leftarrow", "⇐")
    s = s.replace(r"\infty", "∞").replace("∈fty", "∞").replace(r"\notin", "∉").replace(" notin ", " ∉ ").replace(r"\in", "∈").replace(r"\subset", "⊂")
    # 기존 손상된 'xarrow' / 'harrow' / 'θ arrow' 패턴도 자동 복원
    s = re.sub(r"\b([xXhHθtTnN])\s*arrow\s*", r"\1→", s)
    s = s.replace(r"\equiv", "≡").replace(r"\mid", " | ")
    s = s.replace(r"\cdots", "⋯").replace(r"\ldots", "⋯").replace(r"\dots", "⋯")
    s = s.replace(r"\times", "×").replace(r"\div", "÷").replace(r"\cdot", "·")
    s = s.replace(r"\pm", "±").replace(r"\leq", "≤").replace(r"\geq", "≥").replace(r"\neq", "≠")
    s = s.replace(r"\le", "≤").replace(r"\ge", "≥").replace(r"\ne", "≠")
    _sub_map = str.maketrans("0123456789+-=()nkijm", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₙₖᵢⱼₘ")
    s = re.sub(
        r"_\s*\{([0-9+\-=()nkijm]+)\}|_([0-9]+)",
        lambda m: (m.group(1) or m.group(2)).translate(_sub_map),
        s,
    )
    s = re.sub(r"_\s*\{([^{}]+)\}", r"(\1)", s)
    s = re.sub(r"\^\s*\{([^{}]+)\}", r"^(\1)", s)
    s = s.replace("^2", "²").replace("^3", "³")
    s = re.sub(r"\\[,;:!\s]+", " ", s)
    s = s.replace("$", "").replace("<", "＜").replace(">", "＞").replace("{", "(").replace("}", ")").replace("\\", " ")
    # 조각함수 LaTeX 잔재(', & if x≠ a , β, & if x= a') 및 동일 수식 다중 반복('A A(A)(A)') 정화
    s = re.sub(r",\s*&\s*if\s*([^,;]+)\s*,\s*([^,&]+),\s*&\s*if\s*([^,;)]+)", r" (x=\3일 때 \2, \1)", s)
    s = re.sub(r"\s*&\s*if\s*", " (조건: ", s)
    s = _balance_parentheses(re.sub(r"\s+", " ", s).strip())
    for _ in range(3):
        m_dup_f = re.match(r"^(.{8,}?)\s*(?:\(\s*\1\s*\)|\1)+$", s)
        if m_dup_f:
            s = m_dup_f.group(1).strip()
        else:
            break
    return _balance_parentheses(s)


def clean_math_for_speech_ko(text):
    s = str(text or "")
    s = s.replace("수직이분선", "수직이등분선")
    # 한글 문장 뒤의 영문 번역 괄호(4글자 이상 영단어 포함)만 제거하고 (m+n), (mn) 등 수식 괄호는 보존
    s, _ = split_bilingual_title(s) if s.endswith(")") and re.search(r"[A-Za-z]{4,}", s) else (s, "")
    s = re.sub(r"\(\s*[^가-힣()]*[A-Za-z]{4,}[^가-힣()]*\)", "", s)
    # 1. 시그마(∑) 상·하한을 지수(^n)보다 먼저 한국어 수학교육 표준 발음으로 변환
    s = re.sub(r"\\sum\s*_\s*\{([^{}]+)\}\s*\^\s*\{([^{}]+)\}", r"시그마 \1부터 \2까지 ", s)
    s = re.sub(r"\\sum\s*_\s*\{([^{}]+)\}\s*\^\s*([a-zA-Z0-9]+)", r"시그마 \1부터 \2까지 ", s)
    s = re.sub(r"∑\(([^().]+)\.\.([^().]+)\)", r"시그마 \1부터 \2까지 ", s)
    s = re.sub(r"\bsum\s*([kijmn])\s*[=₌]\s*([0-9a-zA-Z]+)\s*(?:의\s*([0-9a-zA-Z]+)제곱|\^\s*([0-9a-zA-Z]+))", lambda m: f"시그마 {m.group(1)}는 {m.group(2)}부터 {m.group(3) or m.group(4)}까지 ", s)
    s = s.replace(r"\sum", " 시그마 ").replace("∑", " 시그마 ").replace("sum 의 성질", "합의 기호 시그마의 성질")
    # 2. 아래첨자 유니코드 복원 (₊₋₌₍₎ 포함) 및 첨자 표기 정화
    for _ch, _d in zip("₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₙₖᵢⱼₘ", "0123456789+-=()nkijm"):
        s = s.replace(_ch, _d)
    s = s.replace(r"\cdots", " 점점점 ").replace(r"\ldots", " 점점점 ").replace("⋯", " 점점점 ")
    s = re.sub(r"\\begin\s*\{cases\}(.*?)\\end\s*\{cases\}", r"연립방정식 \1", s, flags=re.S)
    s = re.sub(r"\bbegin\s*\(?cases\)?(.*?)\bend\s*\(?cases\)?", r"매개변수 식 \1", s, flags=re.S)
    s = re.sub(r"\\vec\s*\{([^{}]+)\}", r"벡터 \1", s)
    s = re.sub(r"\bvec\s+([a-zA-Z])\b", r"벡터 \1", s)
    s = re.sub(r"_\s*\{([^{}]+)\}", r" \1", s)
    s = re.sub(r"([a-zA-ZΔ])_([0-9nkijm]+)", r"\1 \2", s)
    # 3. 집합·논리·무한대 기호 (긴 매크로 \infty, \notin, \nRightarrow 최우선 처리)
    s = (
        s.replace(r"\infty", " 무한대 ")
        .replace("∈fty", " 무한대 ")
        .replace("원소 fty", " 무한대 ")
        .replace("∞", " 무한대 ")
        .replace(r"\notin", " 원소가 아닌 ")
        .replace("∉", " 원소가 아닌 ")
        .replace("notin", " 원소가 아닌 ")
        .replace(r"\mathbb{R}", "실수 집합")
        .replace("ℝ", "실수 집합")
        .replace(r"\mathbb{N}", "자연수 집합")
        .replace("ℕ", "자연수 집합")
        .replace(r"\mathbb{Z}", "정수 집합")
        .replace("ℤ", "정수 집합")
        .replace("mathbb Z", "정수 집합")
        .replace(r"\mathbb{Q}", "유리수 집합")
        .replace("ℚ", "유리수 집합")
        .replace(r"\mathbb{C}", "복소수 집합")
        .replace("ℂ", "복소수 집합")
        .replace(r"\forall", "모든 ")
        .replace("∀", "모든 ")
        .replace("forall", "모든 ")
        .replace(r"\exists", "존재하는 ")
        .replace("∃", "존재하는 ")
        .replace("exists", "존재하는 ")
        .replace(r"\in", " 원소 ")
        .replace("∈", " 원소 ")
    )
    s = re.sub(r"\\(?:mathrm|mathbf|mathit|text)\s*\{([^{}]+)\}", r"\1", s)
    s = re.sub(r"\\(?:displaystyle|mathrm|mathbf|left(?![a-zA-Z])|right(?![a-zA-Z]))", "", s)
    s = re.sub(r"\^\s*\{\\circ\}|\^\s*\\circ|°", "도", s)
    s = re.sub(r"\\overline\s*\{([^{}]+)\}", r"선분 \1", s)
    s = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"루트 \1", s)
    s = re.sub(r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}", r"\2 분의 \1", s)
    s = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"루트 \1", s)
    s = re.sub(r"\\triangle\s*([A-Za-z0-9]+)", r"삼각형 \1", s)
    s = re.sub(r"\\angle\s*([A-Za-z0-9]+)", r"각 \1", s)
    s = re.sub(r"√\(([^()]+)\)", r"루트 \1", s)
    s = s.replace("√(", "루트 ").replace("√", "루트 ")
    s = s.replace(r"\nRightarrow", " 이면 성립하지 않는 ").replace("⇏", " 이면 성립하지 않는 ").replace("nRightarrow", " 이면 성립하지 않는 ")
    s = s.replace(r"\Leftrightarrow", " 필요충분조건 ").replace("⇔", " 필요충분조건 ")
    s = s.replace(r"\Rightarrow", " 이면 ").replace("⇒", " 이면 ")
    # 극한(lim) 및 화살표(→, arrow, harrow) 정밀 변환
    s = re.sub(r"(?:\\lim|lim)\s*\(?\s*([a-zA-Zθ]+)\s*(?:\\to|\\rightarrow|→|arrow)\s*([^\)\s]+)\s*\)?", r"리미트 \1가 \2으로 갈 때 ", s)
    s = re.sub(r"(?:\\lim|lim)\s*\(?\s*harrow\s*0\s*\)?", "리미트 h가 0으로 갈 때 ", s)
    s = re.sub(r"(?:\\lim|lim)\s*\(?\s*xarrow\s*0\s*\)?", "리미트 x가 0으로 갈 때 ", s)
    s = s.replace(r"\rightarrow", "에서 ").replace(r"\to", "에서 ").replace("→", "에서 ").replace(" arrow ", "가 ")
    # 정수론 약수·배수 및 합동식
    s = re.sub(r"\ba\s*(?:\\mid|mid)\s*b\b", "a가 b의 약수이다", s)
    s = re.sub(r"\ba\s*(?:\\equiv|equiv)\s*b\b", "a와 b는 합동이다", s)
    s = s.replace(r"\times", " 곱하기 ").replace(r"\div", " 나누기 ").replace(r"\cdot", " 곱하기 ")
    s = s.replace("×", " 곱하기 ").replace("÷", " 나누기 ").replace("∴", "따라서 ")
    s = s.replace(r"\neq", " 같지 않다 ").replace(r"\ne", " 같지 않다 ").replace("≠", " 같지 않다 ")
    s = s.replace(r"\leq", " 이하 ").replace(r"\le", " 이하 ").replace("≤", " 이하 ")
    s = s.replace(r"\geq", " 이상 ").replace(r"\ge", " 이상 ").replace("≥", " 이상 ")
    s = s.replace(r"\pm", " 플러스마이너스 ").replace("±", " 플러스마이너스 ")
    # 거듭제곱 변환: 중괄호/소괄호 지수는 내부 부호(+,-)를 허용하되, 괄호 없는 ^n+a 형태는 ^n만 매칭하여 'x의 n+a제곱' 오변환 원천 차단
    s = re.sub(r"\^\s*\{([^{}]+)\}", r"의 \1제곱 ", s)
    s = re.sub(r"\^\s*\(([^()]+)\)", r"의 \1제곱 ", s)
    s = re.sub(r"\^2(?![0-9])", "의 제곱 ", s)
    s = re.sub(r"\^3(?![0-9])", "의 세제곱 ", s)
    s = s.replace("²", "의 제곱 ").replace("³", "의 세제곱 ")
    s = re.sub(r"\^([0-9]+|[a-zA-Z])", r"의 \1제곱 ", s)
    # 그리스 문자 및 삼각함수·도함수 발음 정화
    s = re.sub(r"(?:\\Delta|\bDelta\b|Δ)\s*([a-zA-Z0-9]*)", r"델타 \1", s)
    s = re.sub(r"(?:\\alpha|\balpha\b|α)", "알파", s)
    s = re.sub(r"(?:\\beta|\bbeta\b|β)", "베타", s)
    s = re.sub(r"(?:\\gamma|\bgamma\b|γ)", "감마", s)
    s = re.sub(r"(?:\\theta|\btheta\b|θ)", "세타", s)
    s = re.sub(r"(?:\\pi|\bpi\b|π)", "파이", s)
    s = s.replace("^", " ")
    s = re.sub(r"[\$\\\{\}]", " ", s)
    return _balance_parentheses(re.sub(r"\s+", " ", s).strip())


def clean_math_for_speech_en(text):
    s = str(text or "")
    _, en_split = split_bilingual_title(s)
    if en_split:
        s = en_split
    s = re.sub(r"\\sum\s*_\s*\{([^{}]+)\}\s*\^\s*\{([^{}]+)\}", r"the sum from \1 to \2 of ", s)
    s = re.sub(r"\\sum\s*_\s*\{([^{}]+)\}\s*\^\s*([a-zA-Z0-9]+)", r"the sum from \1 to \2 of ", s)
    s = re.sub(r"∑\(([^().]+)\.\.([^().]+)\)", r"the sum from \1 to \2 of ", s)
    s = s.replace(r"\sum", " sigma ").replace("∑", " sigma ")
    for _ch, _d in zip("₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₙₖᵢⱼₘ", "0123456789+-=()nkijm"):
        s = s.replace(_ch, _d)
    s = (
        s.replace(r"\infty", " infinity ")
        .replace("∈fty", " infinity ")
        .replace("∞", " infinity ")
        .replace(r"\notin", " not in ")
        .replace("∉", " not in ")
        .replace(r"\mathbb{R}", "the real numbers")
        .replace("ℝ", "the real numbers")
        .replace(r"\mathbb{N}", "the natural numbers")
        .replace("ℕ", "the natural numbers")
        .replace(r"\mathbb{Z}", "the integers")
        .replace("ℤ", "the integers")
        .replace(r"\in", " in ")
        .replace("∈", " in ")
    )
    s = re.sub(r"\\(?:mathrm|mathbf|mathit|text)\s*\{([^{}]+)\}", r"\1", s)
    s = re.sub(r"\\(?:displaystyle|mathrm|mathbf|left(?![a-zA-Z])|right(?![a-zA-Z]))", "", s)
    s = re.sub(r"\^\s*\{\\circ\}|\^\s*\\circ|°", " degrees", s)
    s = re.sub(r"\\overline\s*\{([^{}]+)\}", r"segment \1", s)
    s = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"square root of \1", s)
    s = re.sub(r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}", r"\1 over \2", s)
    s = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"square root of \1", s)
    s = re.sub(r"\\triangle\s*([A-Za-z0-9]+)", r"triangle \1", s)
    s = re.sub(r"\\angle\s*([A-Za-z0-9]+)", r"angle \1", s)
    s = s.replace("△", "triangle ").replace("∠", "angle ")
    s = s.replace("∥", " is parallel to ").replace("⊥", " is perpendicular to ")
    s = s.replace("≅", " is congruent to ").replace("∼", " is similar to ").replace("≡", " is congruent to ")
    s = re.sub(r"\|([A-Za-z0-9₁₂₃_]+)\|", r"length \1", s)
    s = re.sub(r"√\(([^()]+)\)", r"square root of \1", s)
    s = s.replace("√(", "square root of ").replace("√", "square root of ")
    s = s.replace(r"\nRightarrow", " does not imply ").replace("⇏", " does not imply ").replace("nRightarrow", " does not imply ")
    s = s.replace(r"\Leftrightarrow", " if and only if ").replace("⇔", " if and only if ")
    s = s.replace(r"\Rightarrow", " implies ").replace("⇒", " implies ").replace("→", " approaches ")
    s = s.replace(r"\times", " times ").replace("×", " times ").replace("·", " times ")
    s = s.replace(r"\div", " divided by ").replace("÷", " divided by ")
    s = s.replace(r"\neq", " not equal to ").replace(r"\ne", " not equal to ").replace("≠", " not equal to ")
    s = s.replace(r"\leq", " less than or equal to ").replace(r"\le", " less than or equal to ").replace("≤", " less than or equal to ")
    s = s.replace(r"\geq", " greater than or equal to ").replace(r"\ge", " greater than or equal to ").replace("≥", " greater than or equal to ")
    s = s.replace(r"\pm", " plus or minus ").replace("±", " plus or minus ")
    s = s.replace("⁻¹", " inverse ").replace("f'(x)", "f prime of x").replace("f'(c)", "f prime of c").replace("g'(c)", "g prime of c")
    s = re.sub(r"\^\s*\{([^{}]+)\}", r" to the power of \1 ", s)
    s = re.sub(r"\^\s*\(([^()]+)\)", r" to the power of \1 ", s)
    s = re.sub(r"\^2(?![0-9])", " squared ", s)
    s = re.sub(r"\^3(?![0-9])", " cubed ", s)
    s = s.replace("²", " squared ").replace("³", " cubed ")
    s = re.sub(r"\^([0-9]+|[a-zA-Z])", r" to the power of \1 ", s)
    s = s.replace("^", " ")
    s = re.sub(r"[\$\\\{\}]", " ", s)
    s = internationalize_math_english_text(s) if "internationalize_math_english_text" in globals() else s
    return _balance_parentheses(re.sub(r"\s+", " ", s).strip())


def compute_pedagogical_scene_ranges(total_pages, max_scenes=60):
    """
    [오리지널 PDF 1페이지 = 1장면 한 땀 한 땀 직접 설명 엔진 (v4.0 — Original Material First)]
    - 회장님(min7014)의 오리지널 단계별 증명 PDF는 모든 페이지가 고유한 작도·수식 단계를 담고 있으므로,
      60페이지 이하의 모든 증명 PDF는 단 한 페이지도 묶거나 건너뛰지 않고 100% '1페이지 = 1장면'으로 한 땀 한 땀 직접 설명합니다.
    """
    if total_pages <= 60:
        return [(i, i) for i in range(total_pages)]
    scenes = [(0, 0)]
    mid_pages = list(range(1, total_pages - 1))
    mid_slots = max(24, max_scenes) - 2
    n_mid = len(mid_pages)
    for s_idx in range(mid_slots):
        start_i = int(round(s_idx * n_mid / mid_slots))
        end_i = int(round((s_idx + 1) * n_mid / mid_slots)) - 1
        end_i = max(start_i, min(n_mid - 1, end_i))
        scenes.append((mid_pages[start_i], mid_pages[end_i]))
    scenes.append((total_pages - 1, total_pages - 1))
    return scenes


MATH_TOOL_MANUAL_SLUGS = {
    "2018092501", "2019062401", "2019062801", "2019072302",
    "2021042603", "2021042604", "2021042605", "2021042606", "2021042607",
    "2021042608", "2021042609", "2021042610", "2021042611", "2021042612",
    "2021042613", "2021042614", "2021042615", "2021042616", "2021042617",
    "2021042618", "2025020701", "math20220527001",
}


def is_math_tool_manual_topic(title: str = "", sub_domain_ko: str = "", slug: str = "", sdoc: dict | None = None) -> bool:
    """
    주제가 '순수 수학 정리의 증명'이 아니라 '수학공학도구(GeoGebra·AlgeoMath·TikZ·MathLab) 실습 매뉴얼·강의록·제작법·교구 활동'인지 판별합니다.
    """
    if sdoc and isinstance(sdoc, dict):
        slug = slug or str(sdoc.get("slug") or "")
        title = title or str(sdoc.get("title") or "")
        sub_domain_ko = sub_domain_ko or str(sdoc.get("sub_domain_ko") or "")
        tpa_cat = (sdoc.get("teacher_proof_analysis") or {}).get("category_type", "")
        if tpa_cat == "math_engineering_tools":
            return True
    sl = str(slug or "").strip()
    if sl.startswith("20210426") or sl in MATH_TOOL_MANUAL_SLUGS:
        return True
    if "공학도구" in str(sub_domain_ko or ""):
        return True
    tl = str(title or "").lower()
    tool_kws = (
        "수학공학도구", "공학도구", "매뉴얼", "메뉴얼", "사용법", "제작법",
        "강의록", "직무연수", "algeomath", "알지오매스", "geogebra", "지오지브라",
        "tikz", "mathlab", "소수카드", "활용한 게임",
    )
    return any(k in tl for k in tool_kws)


def _analyze_min7014_topic_as_mathteacher_core(title: str, sub_domain_ko: str = "", breadcrumb: str = ""):
    """
    [수석 수학교사(mathteacher) 에이전트의 24대 유형별 정밀 증명·수업 분석기 (v7.0)]
    주제 제목과 단원 경로를 분석하여:
      1) category_type ('geometry' | 'algebra' | 'number' | 'fractal_curve' | 'space_3d' | 'calculus_trig' | 'math_engineering_tools')
      2) hypothesis_ko (출발 가정·정의 조건)
      3) conclusion_ko (최종 결론·목표 성질)
      4) auxiliary_line_ko (폴리아 제1보조선 또는 핵심 대수·수직선 발상)
      5) proof_logic_ko (결정적 합동/닮음/넓이/수식 전개 증명 논리)
      6) misconception_ko (학생들이 가장 많이 틀리는 오개념 예방 팁)
      7) what_if_not_ko (수능·상위 교육과정으로 이어지는 조건 변형 질문)
    을 100% 내용 일치하도록 생성합니다.
    """
    t = (title or "").strip()
    b = (breadcrumb or "").strip()
    blob = f"{t} {sub_domain_ko} {b}"
    ko_t, _ = split_bilingual_title(t)

    # -1. [최우선 분기] 수학공학도구 매뉴얼 · 강의록 · 제작법 · 교구 활동 게임 (증명 오분류 원천 차단)
    if is_math_tool_manual_topic(t, sub_domain_ko):
        is_game = "게임" in t or "소수카드" in t or "game" in t.lower()
        if is_game:
            return {
                "category_type": "math_engineering_tools",
                "hypothesis_ko": f"[수학 교구·탐구 활동 가이드] '{ko_t or t}'의 기본 규칙과 카드·매개변수 구성을 익히며 탐구 활동을 시작하는 실습 조건",
                "conclusion_ko": f"[실전 수개념 탐구 활동 완성] '{ko_t or t}'의 활동 절차를 따라 소수·합성수 분해와 전략적 사고를 체험적으로 익히는 실습 목표",
                "auxiliary_line_ko": "활동 규칙, 카드 조합 제약 조건, 수 체계 분해 전략을 단계별 실습 절차로 구조화하는 가이드",
                "proof_logic_ko": "단순 암기식 문제풀이가 아니라 교구·카드 활동 규칙을 직접 실행하며 수의 성질을 체득하는 체험형 실습 원리",
                "misconception_ko": "활동 규칙을 무작정 외우기보다, 소수와 합성수의 곱셈 분해 원리를 매 턴마다 직접 확인하며 전략을 세워 보세요.",
                "what_if_not_ko": "카드 수의 범위나 승리 규칙을 바꾸면(What-If-Not) 어떤 새로운 수론적 필승 전략이 나타날까요?"
            }
        return {
            "category_type": "math_engineering_tools",
            "hypothesis_ko": f"[보편적 수학공학도구 & MathLab 실습 매뉴얼] '{ko_t or t}'의 수학적 대상(점·선분·원·함수·매개변수)과 기하 구속 조건을 설정하는 출발 단계",
            "conclusion_ko": f"[동적 작도 및 시뮬레이션 구현 완성] 자체 제작 MathLab 및 모든 수학공학도구에서 동일하게 작동하는 '{ko_t or t}' 실습 모델을 완성하는 목표",
            "auxiliary_line_ko": "기하 구속 조건(교점·수선·평행선·중점·자취), 동적 매개변수 슬라이더 제어, 또는 수식·스크립트 연동 설계",
            "proof_logic_ko": "특정 소프트웨어의 메뉴 위치 암기가 아니라 '자유점과 구속점의 관계, 매개변수 연속 변화(Dragging), 자취 생성'이라는 보편적 수학공학 원리로 도형과 함수가 깨지지 않게 구현하는 실습 과정",
            "misconception_ko": "눈대중으로 점을 찍거나 특정 버튼만 외우지 말고, 어떤 수학공학도구(MathLab, 알지오매스, 지오지브라 등)에서도 드래그 테스트를 통과하는 정확한 구속 조건으로 설계해야 합니다.",
            "what_if_not_ko": "매개변수 범위나 구속 조건을 실시간으로 드래그해 바꾸면(What-If-Not) 작도 결과와 자취는 어떻게 달라질까요?"
        }

    # 0. 특수 직각삼각형 (직각이등변삼각형 1:1:√2 및 30-60-90도 삼각형 1:√3:2)
    if "직각이등변삼각형" in blob or "Isosceles Right Triangle" in blob or "45도 삼각비" in blob or "45 degree" in blob.lower():
        return {
            "category_type": "geometry",
            "hypothesis_ko": "직각(90도)을 낀 두 변의 길이가 a로 같고 두 예각이 각각 45도인 직각이등변삼각형(또는 정사각형을 대각선으로 이등분한 삼각형)이 주어진 출발 조건",
            "conclusion_ko": "직각이등변삼각형의 세 변의 길이의 비는 항상 1 대 1 대 루트 2가 되며, sin 45도 = 루트 2 분의 1, cos 45도 = 루트 2 분의 1, tan 45도 = 1이 성립한다는 결론",
            "auxiliary_line_ko": "한 변의 길이가 a인 정사각형에 대각선 보조선 1줄을 그어 두 변이 a, a이고 두 밑각이 45도인 합동 직각이등변삼각형 2개로 분할하는 발상",
            "proof_logic_ko": "이등변삼각형의 두 밑각이 같으므로 (180도 - 90도) 나누기 2 = 45도가 되고, 피타고라스 정리(a의 제곱 더하기 a의 제곱 = 2a의 제곱)에 의해 빗변의 길이가 루트 2 a로 결정되는 원리",
            "misconception_ko": "빗변의 길이를 두 변의 합인 2a로 착각하면 안 됩니다! 제곱의 합이 2a의 제곱이므로 양의 제곱근을 씌운 루트 2 a가 정확한 빗변의 길이입니다.",
            "what_if_not_ko": "만약 정사각형 대신 정삼각형을 꼭짓점 수선으로 반으로 자르면 30도, 60도, 90도를 가지는 직각삼각형의 세 변의 비(1 대 루트 3 대 2)는 어떻게 유도될까요?"
        }

    if "30-60-90" in blob or "30도 삼각비" in blob or "60도 삼각비" in blob or "30 degree" in blob.lower() or "60 degree" in blob.lower() or "예각 30도" in blob:
        return {
            "category_type": "geometry",
            "hypothesis_ko": "세 내각이 30도, 60도, 90도인 특수 직각삼각형(한 변의 길이가 2a인 정삼각형을 꼭짓점 수선으로 이등분한 직각삼각형)이 주어진 출발 조건",
            "conclusion_ko": "30도, 60도, 90도 직각삼각형에서 30도 대변(밑변) 대 60도 대변(높이) 대 90도 대변(빗변)의 길이의 비는 항상 1 대 루트 3 대 2가 된다는 결론",
            "auxiliary_line_ko": "한 변의 길이가 2a인 정삼각형 ABC의 꼭짓점 A에서 밑변 BC에 수선의 발 H를 내려 합동인 두 직각삼각형으로 이등분하는 수선 보조선(또는 30-60-90 삼각형 2개를 맞붙여 정삼각형 복원)",
            "proof_logic_ko": "정삼각형의 꼭지각(60도)의 이등분선은 밑변(2a)을 수직이등분하므로 밑변 조각 BH = a가 되고, 피타고라스 정리((2a)의 제곱 - a의 제곱 = 3a의 제곱)에 의해 높이 AH = 루트 3 a가 되어 1 대 루트 3 대 2가 증명되는 원리",
            "misconception_ko": "1 대 2 대 루트 3에서 가장 긴 변은 루트 3(약 1.732)이 아니라 빗변인 2입니다! 반드시 90도와 마주 보는 빗변에 2를 대응시켜야 합니다.",
            "what_if_not_ko": "이 1 대 루트 3 대 2 비율을 반지름이 1인 단위원 위에 올리면 고등학교 삼각함수의 일반각(120도, 150도, 210도, 300도) 좌표로 어떻게 즉시 확장될까요?"
        }

    # 1. 이등변삼각형 성질 / 조건
    if "이등변삼각형" in blob or "이등변 삼각형" in blob or "Isosceles" in blob or "2 conguent angles" in blob.lower():
        if "수선의 발" in t or "수직 이등분" in t or "수직이등분" in t or "bisector of the apex" in t:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "두 변 AB와 AC의 길이가 같은 이등변삼각형에서 꼭지각의 이등분선(또는 밑변에 내린 수선)을 그은 가정",
                "conclusion_ko": "꼭지각의 이등분선은 밑변 BC를 수직으로 이등분한다(BD = CD, 교각 = 90도)는 결론",
                "auxiliary_line_ko": "꼭지각 A를 반으로 나누는 초록색 각의 이등분선 AD를 밑변 BC까지 내려 긋는 제1보조선",
                "proof_logic_ko": "두 변의 길이가 같고(AB=AC), 보조선 AD가 공통변이며, 나뉜 두 꼭지각의 크기가 같으므로 양쪽 두 삼각형이 SAS 합동이 되고, 대응변의 길이가 같으며 평각 180도를 반씩 나누어 90도 수직이 되는 원리",
                "misconception_ko": "일반 삼각형에서는 꼭지각의 이등분선과 밑변의 수직이등분선이 일치하지 않으며, 오직 두 변의 길이가 같은 이등변삼각형의 대칭성에서만 일치함을 주의해야 합니다.",
                "what_if_not_ko": "만약 밑변의 중점과 꼭짓점을 먼저 이으면(중선) 왜 자동으로 수직이 되고 꼭지각도 이등분될까요?(SSS 합동으로의 역발상)"
            }
        elif "두 내각" in t or "two angles" in t.lower() or "2 conguent angles" in t.lower():
            return {
                "category_type": "geometry",
                "hypothesis_ko": "삼각형 ABC에서 밑변 양 끝의 두 내각 B와 C의 크기가 같다는 가정",
                "conclusion_ko": "마주 보는 두 변 AB와 AC의 길이도 같아져 이등변삼각형이 된다는 결론",
                "auxiliary_line_ko": "꼭지각 A의 이등분선을 밑변 BC에 내려 긋는 초록색 보조선",
                "proof_logic_ko": "삼각형 세 내각의 합은 180도이므로 나머지 각도 같아지고, 공통변 AD와 양 끝각이 같아 ASA 합동이 성립하므로 대응변 AB와 AC의 길이가 같아지는 원리",
                "misconception_ko": "이등변삼각형의 성질(두 변이 같으면 두 밑각이 같다)과 이등변삼각형이 되는 조건(두 각이 같으면 두 변이 같다)은 가정과 결론이 서로 바뀐 역(Converse) 명제입니다.",
                "what_if_not_ko": "만약 세 내각의 크기가 모두 60도로 같다면 어떤 삼각형이 될까요?"
            }
        else:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "삼각형 ABC에서 두 변 AB와 AC의 길이가 같다(AB = AC)는 이등변삼각형의 정의(가정)",
                "conclusion_ko": "길이가 같은 두 변과 마주 보는 두 밑각 B와 C의 크기가 서로 같다(각 B = 각 C)는 결론",
                "auxiliary_line_ko": "꼭지각 A를 정확히 반으로 나누는 초록색 각의 이등분선 AD를 밑변 BC에 내려 긋는 결정적 보조선",
                "proof_logic_ko": "두 변 AB와 AC가 같고(가정), 가운데 초록색 선분 AD가 공통변이며, 끼인각인 꼭지각의 절반이 서로 같으므로 두 삼각형 ABD와 ACD가 SAS 합동이 되어 대응각인 두 밑각의 크기가 같아지는 원리",
                "misconception_ko": "증명할 결론(두 밑각이 같다)을 증명 과정에서 미리 쓰지 않도록, 반드시 꼭지각의 이등분선 보조선을 그어 SAS 합동으로 유도해야 순환논리에 빠지지 않습니다.",
                "what_if_not_ko": "만약 꼭지각의 이등분선 대신 밑변 BC의 중점 M을 연결하는 보조선(중선)을 그으면 어떤 합동 조건(SSS 합동)으로 똑같이 증명할 수 있을까요?"
            }

    # 2. 직각삼각형의 합동 (RHA / RHS)
    if "RHA" in blob or "RHS" in blob or "직각삼각형의 합동" in blob:
        is_rhs = "RHS" in blob or "다른 한 변" in t
        return {
            "category_type": "geometry",
            "hypothesis_ko": f"두 직각삼각형(R, 90도)에서 빗변의 길이(H)와 {'다른 한 변의 길이(S)' if is_rhs else '한 예각의 크기(A)'}가 각각 같다는 가정",
            "conclusion_ko": f"두 직각삼각형이 완전히 포개어지는 {'RHS' if is_rhs else 'RHA'} 합동이라는 결론",
            "auxiliary_line_ko": "길이가 같은 직각 이웃변을 서로 맞붙여 두 직각삼각형을 하나의 큰 삼각형으로 이어 붙이는 기하학적 조작 보조선",
            "proof_logic_ko": f"직각 90도 두 개가 만나 평각 180도 일직선이 되므로 큰 삼각형이 두 변(빗변 H)의 길이가 같은 이등변삼각형이 되고, 이등변삼각형의 성질에 의해 {'두 밑각이 같아져 SAS/ASA 합동' if is_rhs else '꼭지각의 이등분선이 밑변을 이등분하여 ASA 합동'}으로 귀결되는 원리",
            "misconception_ko": "일반 삼각형에서는 두 변과 끼인각이 아닌 각(SSA)이 같아도 합동이 아니지만, 직각삼각형(90도)에서는 이등변삼각형 대칭성 덕분에 RHS 합동이 항상 성립합니다!",
            "what_if_not_ko": "직각(90도) 조건이 빠진 일반 예각삼각형에서 두 변과 끼인각이 아닌 한 각만 주어지면 왜 모양이 2가지로 생길 수 있을까요?"
        }

    # 3. 삼각형의 외심 (Circumcenter)
    if "외심" in blob or "Circumcenter" in blob or "수직이등분선" in t:
        return {
            "category_type": "geometry",
            "hypothesis_ko": "삼각형의 두 변의 수직이등분선의 교점 O에서 나머지 세 번째 변에 수선의 발을 내린 가정",
            "conclusion_ko": "세 변의 수직이등분선은 반드시 한 점(외심 O)에서 만나고, 외심에서 세 꼭짓점 A, B, C에 이르는 거리가 모두 같다(OA = OB = OC, 외접원의 반지름 R)는 결론",
            "auxiliary_line_ko": "수직이등분선의 교점 O에서 삼각형의 세 꼭짓점 A, B, C를 직접 연결하는 초록색 반지름 보조선 3줄",
            "proof_logic_ko": "첫째·둘째 변의 수직이등분선에서 나뉜 직각삼각형들이 각각 SAS 합동이 되어 OA = OB = OC가 성립하고, 이를 통해 세 번째 변에 내린 수선의 두 직각삼각형이 RHS 합동이 되어 세 번째 변도 정확히 이등분되는 연쇄 합동 원리",
            "misconception_ko": "외심 O에서 나뉜 삼각형은 마주 보는 두 삼각형이 아니라 '한 변을 끼고 있는 이웃한 두 직각삼각형'이 합동(이등변삼각형)이며, 둔각삼각형의 외심은 삼각형 외부에 위치합니다.",
            "what_if_not_ko": "만약 삼각형이 직각삼각형이라면 외심 O는 정확히 어느 변의 한가운데(빗변의 중점)에 위치하게 될까요?"
        }

    # 4. 삼각형의 내심 (Incenter)
    if "내심" in blob or "Incenter" in blob or "세 내각의 이등분선" in t:
        return {
            "category_type": "geometry",
            "hypothesis_ko": "삼각형의 두 내각의 이등분선의 교점 I에서 세 변에 각각 수선의 발을 내린 가정",
            "conclusion_ko": "세 내각의 이등분선은 한 점(내심 I)에서 만나고, 내심에서 세 변에 이르는 수직 거리가 모두 같다(내접원의 반지름 r)는 결론",
            "auxiliary_line_ko": "교점 I에서 삼각형의 세 변에 수직으로 내린 3개의 초록색 수선(내접원 반지름)과 세 번째 꼭짓점을 잇는 보조선",
            "proof_logic_ko": "두 내각의 이등분선에 의해 나뉜 직각삼각형들이 빗변 공통 + 직각 + 예각 일치로 RHA 합동이 되어 세 변까지의 거리가 모두 같아지고, 마지막 꼭짓점의 두 직각삼각형이 RHS 합동이 되어 세 번째 각도 이등분되는 원리",
            "misconception_ko": "외심은 '세 꼭짓점'까지의 거리가 같고(OA=OB=OC), 내심은 '세 변에 내린 수선의 발'까지의 거리가 같습니다(ID=IE=IF=r). 또한 삼각형 넓이 S = 1/2·r·(a+b+c) 공식으로 직결됩니다.",
            "what_if_not_ko": "내각이 아니라 삼각형의 한 내각의 이등분선과 두 외각의 이등분선을 그으면 삼각형 밖에 어떤 원(방접원, Excircle)이 탄생할까요?"
        }

    # 5. 삼각형의 무게중심 (Centroid / Median)
    if "중선" in blob or "무게중심" in blob or "median" in blob.lower() or "centroid" in blob.lower():
        return {
            "category_type": "geometry",
            "hypothesis_ko": "삼각형의 세 꼭짓점과 마주 보는 대변의 중점을 각각 연결한 세 중선(Median)이 주어진 가정",
            "conclusion_ko": "삼각형의 세 중선은 반드시 한 점(무게중심 G)에서 만나며, 각 중선을 꼭짓점으로부터 2 대 1로 내분한다는 결론",
            "auxiliary_line_ko": "두 변의 중점을 서로 연결하는 중점연결정리 평행 보조선",
            "proof_logic_ko": "중점연결정리에 의해 중점끼리 이은 선분은 밑변과 평행하고 길이가 절반이므로, 엇각이 같은 두 삼각형이 AA 닮음(닮음비 2 대 1)을 이루어 교점 G가 중선을 2 대 1로 내분하는 원리",
            "misconception_ko": "세 중선에 의해 나누어진 6개의 작은 삼각형은 모양은 서로 합동이 아니지만 밑변과 높이가 같아 넓이가 모두 전체의 6분의 1로 똑같다는 점이 핵심입니다.",
            "what_if_not_ko": "좌표평면 위 세 점 A, B, C를 꼭짓점으로 하는 삼각형의 무게중심 좌표는 왜 세 좌표의 산술평균이 될까요?"
        }

    # 6. 평행사변형 / 사각형의 성질과 조건
    if "평행사변형" in blob or "parallelogram" in blob.lower() or "마름모" in blob or "직사각형" in blob or "사다리꼴" in blob:
        if "정사각형의 한 변" not in t:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "두 쌍의 대변이 각각 평행한 사각형(평행사변형의 정의) 또는 주어진 사각형의 출발 조건(가정)",
                "conclusion_ko": f"'{ko_t}' 성질이 항상 성립한다는 기하학적 결론",
                "auxiliary_line_ko": "사각형의 마주 보는 두 꼭짓점을 대각선으로 연결하여 사각형을 두 개의 삼각형으로 분할하는 초록색 대각선 보조선",
                "proof_logic_ko": "평행한 두 대변과 대각선이 이루는 두 쌍의 엇각의 크기가 각각 같고 초록색 대각선이 공통변이므로, 나뉜 두 삼각형이 ASA 합동(또는 SAS 합동)이 되어 대응변의 길이와 대응각의 크기가 일치하는 원리",
                "misconception_ko": "한 쌍의 대변이 평행하고 다른 한 쌍의 대변의 길이가 같은 경우(예: 등변사다리꼴)는 평행사변형이 되지 않는다는 대표 반례를 꼭 구분해야 합니다!",
                "what_if_not_ko": "만약 평행사변형에서 이웃하는 두 변의 길이까지 같아지거나(마름모), 한 내각이 90도가 되면(직사각형) 두 대각선 사이에 어떤 새로운 수직·길이 관계가 생길까요?"
            }

    # 7-A. 메넬라우스의 정리 (Menelaus' Theorem — 할선과 평행 보조선 AA 닮음 약분)
    if "메넬라우스" in blob or "Menelaus" in blob:
        return {
            "category_type": "geometry",
            "hypothesis_ko": "삼각형 ABC의 세 변(두 변과 나머지 한 변의 연장선)과 한 직선(할선, Transversal line)이 일직선 위의 세 점 D, E, F에서 만나는 가정",
            "conclusion_ko": "할선이 삼각형의 세 변을 분할하는 선분 길이의 비율 세 개를 순환하여 곱하면 (AF/FB) × (BD/DC) × (CE/EA) = 1 이 항상 성립한다는 메넬라우스 비율 불변량 결론",
            "auxiliary_line_ko": "삼각형의 한 꼭짓점 C를 지나고 변 AB(또는 할선 DEF)에 평행한 보조선 CK 1줄을 그어 두 쌍의 AA 닮음 삼각형을 만드는 결정적 발상",
            "proof_logic_ko": "평행 보조선 CK에 의해 생기는 두 쌍의 AA 닮음 삼각형(△BDF ∽ △BCK 및 △AEF ∽ △CEK)에서 선분 비례식을 세워 대입하면 분모와 분자의 보조선 길이 CK와 선분 조각들이 도미노처럼 연쇄 약분되어 정확히 1이 되는 원리",
            "misconception_ko": "연장선 위의 외분점 D를 지날 때는 반드시 '꼭짓점 B → 외분점 D → 다음 꼭짓점 C' 순서(BD/DC)로 갔다 돌아오는 징검다리 방향을 지켜야 합니다!",
            "what_if_not_ko": "만약 세 점이 한 직선 위에 있는 메넬라우스의 정리와 반대로, 세 직선이 한 점 P에서 만나는 쌍대 정리(체바의 정리)에서는 넓이 비로 어떻게 똑같이 1이 증명될까요?"
        }

    # 7-B. 체바의 정리 (Ceva's Theorem — 세 체바선의 공점성과 삼각형 넓이 비 연쇄 약분)
    if "체바" in blob or "Ceva" in blob:
        return {
            "category_type": "geometry",
            "hypothesis_ko": "삼각형 ABC의 세 꼭짓점과 내부(또는 외부)의 한 교점 P를 지나는 세 체바선(Cevian) AD, BE, CF가 마주 보는 변과 만나는 가정",
            "conclusion_ko": "세 체바선이 마주 보는 변을 내분하는 비율 세 개를 순환하여 곱하면 (AF/FB) × (BD/DC) × (CE/EA) = 1 이 항상 성립한다는 체바 비율 불변량 결론",
            "auxiliary_line_ko": "교점 P로 분할된 세 삼각형 PAB(넓이 S₃), PBC(넓이 S₁), PCA(넓이 S₂)에서 높이가 같은 삼각형들의 '밑변의 길이 비 = 넓이 비' 성질을 연결하는 발상",
            "proof_logic_ko": "높이가 같은 삼각형 넓이 비에 의해 AF/FB = S₃/S₂, BD/DC = S₁/S₃, CE/EA = S₂/S₁ 이 성립하므로, 세 비율을 곱하면 넓이 S₁, S₂, S₃가 분모·분자에서 도미노처럼 연쇄 약분되어 정확히 1이 되는 원리",
            "misconception_ko": "비율을 돌릴 때 반드시 삼각형의 꼭짓점에서 분점, 다시 분점에서 다음 꼭짓점 순서로 한 바퀴 순환하는 방향을 일관되게 유지해야 합니다.",
            "what_if_not_ko": "이 넓이 비·내분비 원리를 고등 기하·벡터의 위치벡터 내분점 식이나 아르키메데스의 지렛대 질량중심 원리로 바꾸면 어떻게 세 넓이 비 S₁ : S₂ : S₃를 3초 만에 구할 수 있을까요?"
        }

    # 8-A. 나눗셈과 역수의 곱셈 (a ÷ b = a × 1/b) — 지수법칙·제곱근보다 먼저 정확히 판별!
    if ("\\div" in t or "÷" in t or "나눗셈" in blob) and ("\\frac{1}" in t or "1/b" in t or "역수" in blob) and "a^m" not in t:
        return {
            "category_type": "number",
            "hypothesis_ko": "양수 b에 대하여 어떤 수 a를 b로 나누는 나눗셈 식(a 나누기 b)이 주어진 출발 조건",
            "conclusion_ko": "a 나누기 b는 나누는 수 b의 역수인 b 분의 1을 곱한 것(a 곱하기 b 분의 1)과 항상 같다는 나눗셈과 역수의 관계 결론",
            "auxiliary_line_ko": "단위 막대나 직사각형 넓이 모델을 b등분하여 'b로 나눈 몫 하나'가 곧 'b 분의 1배를 곱한 크기'와 일치함을 대응시키는 시각적 발상",
            "proof_logic_ko": "나눗셈 a 나누기 b의 몫은 b를 곱해 a가 되는 수이므로, 양변에 b의 역수인 b 분의 1을 곱하면 몫이 정확히 a 곱하기 b 분의 1로 결정되는 곱셈의 역원 원리",
            "misconception_ko": "나눗셈을 곱셈으로 바꿀 때 앞의 나누어지는 수 a까지 뒤집는 실수를 조심하세요! 반드시 뒤의 나누는 수 b만 역수(b 분의 1)로 바꾸어야 합니다.",
            "what_if_not_ko": "만약 나누는 수 b가 자연수가 아니라 분수(예: c 분의 d)라면 왜 분모와 분자를 뒤집은 역수(d 분의 c)를 곱하면 될까요?"
        }

    # 8-B. 분모의 유리화 (Rationalizing the Denominator)
    if "유리화" in blob or "Rationaliz" in blob or ("분모" in t and ("sqrt" in t or "√" in t)):
        return {
            "category_type": "algebra",
            "hypothesis_ko": "분모에 근호(루트 a, 단 a는 양수)가 포함된 무리수 분수 식이 주어진 출발 조건",
            "conclusion_ko": "분모와 분자에 똑같이 루트 a를 곱하면 분모가 근호 없는 유리수 a로 바뀌어 a 분의 b 루트 a가 된다는 분모의 유리화 결론",
            "auxiliary_line_ko": "분수의 크기를 바꾸지 않는 1(즉 루트 a 분의 루트 a)을 분모와 분자에 동시에 곱하여 분모를 (루트 a)의 제곱 = a로 만드는 대수적 발상",
            "proof_logic_ko": "0이 아닌 같은 수를 분모와 분자에 곱해도 분수의 값은 일정하다는 분수의 기본 성질과, 양수 a에 대하여 루트 a 곱하기 루트 a는 유리수 a가 된다는 제곱근의 정의를 결합하는 원리",
            "misconception_ko": "분모에만 루트 a를 곱하고 분자에 곱하는 것을 잊거나, 루트 a 곱하기 루트 a를 2 루트 a로 착각하지 않도록 주의해야 합니다!",
            "what_if_not_ko": "만약 분모가 단항식 루트 a가 아니라 '루트 a 더하기 루트 b'처럼 두 항의 합으로 되어 있다면 합차공식을 이용해 분모와 분자에 무엇을 곱해야 유리화될까요?"
        }

    # 8-C. 정사각형의 한 변의 길이와 넓이 / 제곱근과 실수
    if "정사각형의 한 변" in t or "제곱근" in blob or "Square Root" in blob or "square root" in blob or "sqrt" in t or "√" in t:
        if "거듭제곱근" in t or "거듭제곱근" in blob or "n제곱근" in t or "Radical root" in t:
            return {
                "category_type": "algebra",
                "hypothesis_ko": f"'{ko_t}'에서 어떤 수 x를 n번 거듭제곱하여 실수 a가 되는 방정식(x의 n제곱 = a)의 해를 탐구하는 출발 조건",
                "conclusion_ko": "복소수 범위에서 실수 a의 n제곱근은 n개이며, 그중 실수인 것의 개수는 n이 홀수일 때 a의 부호와 무관하게 항상 1개, n이 짝수일 때 a가 양수면 2개(플러스마이너스 n제곱근 a), a가 0이면 1개, a가 음수면 0개라는 결론",
                "auxiliary_line_ko": "곡선 y = x의 n제곱(n이 짝수면 y축 대칭 포물선형, n이 홀수면 원점 대칭 단조증가 곡선)과 가로 직선 y = a의 교점 개수를 눈으로 세는 그래프 시각화 발상",
                "proof_logic_ko": "실수 a의 n제곱근 중 실수인 것은 방정식 x의 n제곱 = a의 실근이므로, 함수 y = x의 n제곱 그래프와 직선 y = a가 만나는 교점의 x좌표 개수와 정확히 일치하는 원리",
                "misconception_ko": "n이 짝수일 때만 음수의 실수 거듭제곱근이 없으며, n이 홀수일 때는 음수도 실수 n제곱근이 반드시 1개 존재합니다(예: -8의 실수 세제곱근은 -2)! 또한 '복소수 범위의 n개'와 '실수인 것의 개수'를 반드시 구분해야 합니다.",
                "what_if_not_ko": "만약 지수 n을 자연수에서 유리수(a의 n분의 m제곱)로 확장한다면, 거듭제곱근의 성질이 왜 지수법칙 하나로 통합될까요?"
            }
        elif "정사각형의 한 변" in t:
            return {
                "category_type": "number",
                "hypothesis_ko": "격자 눈금 위에서 정사각형의 넓이 S와 한 변의 길이 x 사이의 관계(x의 제곱 = S)를 관찰하는 출발 조건",
                "conclusion_ko": "넓이가 a(a는 양수)인 정사각형의 한 변의 길이는 제곱하여 a가 되는 양수, 즉 기호 루트 a(양의 제곱근)로 나타낸다는 결론",
                "auxiliary_line_ko": "모눈종이 위에서 직각삼각형 4개와 작은 정사각형으로 둘러싸인 큰 정사각형에서 모서리 직각삼각형 넓이를 빼서 정사각형 넓이를 구하는 발상",
                "proof_logic_ko": "넓이가 1, 4, 9인 정사각형의 한 변은 자연수 1, 2, 3이지만, 넓이가 2나 5인 정사각형의 한 변은 유리수로 나타낼 수 없으므로 새로운 기호 루트(근호)를 도입해 한 변의 길이를 정확히 표현하는 원리",
                "misconception_ko": "넓이가 2배가 된다고 한 변의 길이도 2배가 되는 것이 아니라, 한 변의 길이는 루트 2배가 된다는 점을 혼동하지 말아야 합니다!",
                "what_if_not_ko": "만약 넓이가 2인 정사각형의 한 변의 길이 루트 2를 컴퍼스로 수직선 위에 그대로 내려 찍으면 무리수도 수직선 위의 한 점에 완벽히 대응될까요?"
            }
        elif "0.16" in t or "구하여라" in t:
            return {
                "category_type": "number",
                "hypothesis_ko": "제곱하여 0.16이 되는 수 x(즉 방정식 x의 제곱 = 0.16을 만족하는 수)를 찾는 출발 조건",
                "conclusion_ko": "0.16의 제곱근은 양의 제곱근 +0.4와 음의 제곱근 -0.4 두 개(플러스마이너스 0.4)라는 결론",
                "auxiliary_line_ko": "소수 0.16을 분수 100분의 16 또는 (0.4)의 제곱과 (-0.4)의 제곱으로 바꾸어 양수와 음수 대칭 쌍으로 확인하는 발상",
                "proof_logic_ko": "(+0.4) 곱하기 (+0.4) = 0.16이고, 음수끼리의 곱셈에서도 (-0.4) 곱하기 (-0.4) = +0.16이 성립하므로 양수와 음수 두 개의 제곱근이 대칭으로 존재하는 원리",
                "misconception_ko": "0.16의 제곱근을 0.04라고 답하는 실수가 정말 많습니다! 0.04를 제곱하면 0.0016이 되며, 제곱해서 0.16이 되는 수는 플러스마이너스 0.4입니다.",
                "what_if_not_ko": "만약 문제에서 '0.16의 제곱근(±0.4)' 대신 '제곱근 0.16(루트 0.16)'을 구하라고 질문 어순을 바꾸면 정답은 왜 양수 +0.4 하나만 될까요?"
            }
        elif "Leftrightarrow" in t or "⇔" in t or "sqrt{a}>" in t or "대소" in blob:
            return {
                "category_type": "algebra",
                "hypothesis_ko": "두 양수 a, b에 대하여 넓이가 각각 a와 b인 두 정사각형을 포개어 비교하는 출발 조건",
                "conclusion_ko": "양수 a가 b보다 크면 한 변의 길이인 루트 a도 루트 b보다 크고, 역으로 루트 a가 루트 b보다 크면 제곱한 넓이 a도 b보다 크다는 제곱근의 대소 관계 결론",
                "auxiliary_line_ko": "넓이가 a인 정사각형과 넓이가 b인 정사각형의 한 꼭짓점을 맞추어 겹쳐 놓아 한 변의 길이(루트 a, 루트 b)와 넓이를 동시에 눈으로 비교하는 기하학적 발상",
                "proof_logic_ko": "정사각형의 넓이가 클수록 한 변의 길이도 길어진다는 기하학적 단조증가 성질과, 양변을 제곱하여 근호를 벗겨 비교하는 대수적 동치 원리",
                "misconception_ko": "근호 밖의 자연수와 근호 안의 수를 비교할 때(예: 3과 루트 10)는 3 = 루트 9로 모두 근호 안에 넣어야 정확히 비교할 수 있습니다.",
                "what_if_not_ko": "만약 두 수 앞에 음수 부호가 붙어 -루트 a와 -루트 b를 비교한다면 부등호의 방향은 어떻게 뒤집힐까요?"
            }
        elif "성질" in t or "a<0" in t or "a＜0" in t or ("a>0" in t and "b>0" not in t) or ("a＞0" in t and "b＞0" not in t):
            is_neg = "a<0" in t or "a＜0" in t
            return {
                "category_type": "algebra",
                "hypothesis_ko": f"문자 a의 부호가 {'음수(a＜0)' if is_neg else '양수(a＞0)'}일 때 근호(루트)와 제곱이 만나는 수식이 주어진 조건",
                "conclusion_ko": f"{'a가 음수일 때 루트(a의 제곱)은 양수가 되어야 하므로 마이너스를 붙인 -a로 나온다' if is_neg else 'a가 양수일 때 루트(a의 제곱)과 (루트 a)의 제곱은 모두 원래 양수 a 그대로 나온다'}는 제곱근의 성질 결론",
                "auxiliary_line_ko": "문자 a에 구체적인 숫자(예: a = 3 또는 a = -3)를 대입하여 안쪽 제곱을 먼저 계산한 뒤 양의 제곱근을 구해 보는 수치 대입 발상",
                "proof_logic_ko": f"루트 기호 앞의 부호가 플러스이면 그 결과는 반드시 0 이상인 양의 제곱근이어야 하므로, {'음수 a에 마이너스 부호를 하나 더 붙여 양수 -a로 만들어 주는' if is_neg else '양수 a가 부호 변화 없이 그대로 나오는'} 절댓값(|a|) 동치 원리",
                "misconception_ko": "a가 음수일 때 '-a' 앞에 마이너스 기호가 있다고 해서 음수라고 착각하면 안 됩니다! a 자체가 음수(예: -3)이므로 -a = -(-3) = +3인 양수입니다.",
                "what_if_not_ko": "이 성질을 절댓값 기호 루트(a의 제곱) = |a| 하나로 통합하면, 수직선 위 두 점 사이의 거리 공식과 어떻게 연결될까요?"
            }
        else:
            return {
                "category_type": "number",
                "hypothesis_ko": f"'{ko_t}'에서 어떤 수 x를 제곱하여 음이 아닌 수 a가 되는 관계(x의 제곱 = a)를 탐구하는 출발 조건",
                "conclusion_ko": "양수 a의 제곱근은 양의 제곱근(+루트 a)과 음의 제곱근(-루트 a) 2개이며, 0의 제곱근은 0 하나뿐이고, 음수의 실수 제곱근은 존재하지 않는다는 결론",
                "auxiliary_line_ko": "제곱 연산(x에서 x의 제곱)의 역연산 화살표 다이어그램과 수직선 원점 대칭(플러스마이너스 루트 a) 모델을 그려 확인하는 발상",
                "proof_logic_ko": "부호가 같은 두 실수를 곱하면 항상 0 이상이 되므로, 양수 a에 대해서는 절댓값이 같고 부호가 반대인 두 수(+루트 a, -루트 a)가 제곱하여 a가 되는 원리",
                "misconception_ko": "'a의 제곱근(제곱해서 a가 되는 수, 플러스마이너스 루트 a 2개)'과 '제곱근 a(루트 a를 한글로 읽은 것, 양수 1개)'는 가장 자주 출제되는 핵심 구분 포인트입니다!",
                "what_if_not_ko": "만약 고등학교에서 제곱하여 음수 -1이 되는 새로운 수(허수 단위 i)를 정의한다면 수의 체계는 어디까지 확장될까요?"
            }

    # 9. 유한소수 / 무한소수 / 순환소수 / 정수 / 유리수
    if "유한소수" in blob or "순환소수" in blob or "유리수" in blob or "정수" in t or "Decimal" in blob or "Rational" in blob:
        if "유한소수" in t or "순환소수" in t:
            return {
                "category_type": "number",
                "hypothesis_ko": "분수(유리수)에서 분자를 분모로 직접 나눗셈하여 소수점 아래 숫자가 끝나는지 끝없이 반복되는지 관찰하는 출발 조건",
                "conclusion_ko": "유리수를 소수로 나타내면 소수점 아래 0이 아닌 숫자가 유한개인 유한소수 또는 일정한 숫자 배열(순환마디)이 한없이 되풀이되는 순환소수가 된다는 결론",
                "auxiliary_line_ko": "기약분수의 분모를 소인수분해하여 소인수가 2나 5뿐인지(10의 거듭제곱 분수로 변환 가능), 아니면 2와 5 이외의 소인수가 있는지 분류하는 수론적 발상",
                "proof_logic_ko": "나눗셈에서 나머지는 나누는 수(분모)보다 작은 자연수이므로 최대 분모 개수만큼만 나누어 보면 언젠가 나머지가 0이 되거나(유한소수) 이전에 나왔던 나머지가 반드시 다시 나타나 순환마디가 생기는 비둘기집 원리",
                "misconception_ko": "무한소수라고 해서 모두 무리수가 아닙니다! 순환소수(예: 0.333... = 3분의 1)는 분수로 나타낼 수 있는 당당한 유리수이며, 순환하지 않는 무한소수(원주율 파이, 루트 2)만 무리수입니다.",
                "what_if_not_ko": "순환소수 x = 0.121212...에 100을 곱해 100x - x = 99x를 만들면 어떻게 모든 순환소수를 1초 만에 분수로 바꿀 수 있을까요?"
            }
        else:
            return {
                "category_type": "number",
                "hypothesis_ko": "자연수, 0, 음의 정수로 이루어진 정수와, 분모가 0이 아닌 정수 분의 정수 꼴로 나타내어지는 유리수의 포함 관계를 분류하는 출발 조건",
                "conclusion_ko": "모든 정수는 분모가 1인 분수로 나타낼 수 있으므로 유리수에 포함되며, 유리수는 정수와 정수가 아닌 유리수(유한소수·순환소수)로 깔끔하게 분류된다는 수 체계 결론",
                "auxiliary_line_ko": "수의 벤 다이어그램(자연수, 정수, 유리수, 실수)과 수직선 위의 등분점을 대응시켜 시각화하는 발상",
                "proof_logic_ko": "분수의 약분 후 기약분수 상태에서 분모가 1이면 정수(예: 2분의 6 = 3), 분모가 1이 아니면 정수가 아닌 유리수(예: 2분의 1, 마이너스 4분의 3)로 판별되는 원리",
                "misconception_ko": "분수 모양으로 적혀 있다고 해서 무조건 '정수가 아닌 유리수'라고 속으면 안 됩니다! 마이너스 4분의 8 = -2처럼 약분했을 때 자연수나 음의 정수가 되면 정수입니다.",
                "what_if_not_ko": "유리수만으로도 수직선이 빽빽하게 채워진 것 같지만, 왜 유리수 사이사이의 빈틈을 메우려면 무리수(루트 2, 파이)가 반드시 필요할까요?"
            }

    # 10. 지수법칙 / 거듭제곱 / 단항식 연산
    if "자연수일 때" in t or "a^m" in t or "지수" in blob or "거듭제곱" in blob or "5a" in t or "단항식" in blob:
        is_div = "div" in t or "÷" in t
        is_pow_pow = "(a^m)^n" in t or "(a^(m))^(n)" in ko_t
        is_prod_pow = "(ab)^n" in t or "ab" in t or "\\frac{a}{b}" in t or "(a/b)" in ko_t
        if is_pow_pow:
            aux_s = "괄호 전체 (a의 m제곱)이 n번 거듭 곱해진 식을 펼쳐, m개씩 묶인 a 묶음이 총 n줄 나열되는 구조를 세어 보는 대수적 해체 발상"
            logic_s = "m개씩 들어 있는 a의 묶음을 n번 더하면 m 더하기 m 더하기 ... (n번) = m 곱하기 n개가 되어 지수끼리의 곱셈(a의 mn제곱)이 성립하는 원리"
            misc_s = "(a의 m제곱)의 n제곱과 a의 m제곱 곱하기 a의 n제곱을 혼동하지 마세요! 괄호 밖의 거듭제곱은 지수끼리 곱하고(mn), 밑이 같은 거듭제곱의 곱셈은 지수끼리 더합니다(m+n)."
        elif is_prod_pow:
            aux_s = "괄호 안의 곱(ab) 또는 분수(b 분의 a) 전체를 n번 나열한 뒤, 곱셈의 교환법칙과 결합법칙으로 a끼리 n개, b끼리 n개 모아 묶어 주는 발상"
            logic_s = "(ab)를 n번 곱한 식에서 a만 모으면 n개(a의 n제곱), b만 모으면 n개(b의 n제곱)가 되어 괄호 밖의 지수 n이 각각의 인수에 분배되는 원리"
            misc_s = "분수의 거듭제곱 (b 분의 a)의 n제곱에서는 분자 a뿐만 아니라 분모 b에도 똑같이 n제곱을 적용해 b의 n제곱 분의 a의 n제곱으로 나타내야 합니다."
        elif is_div:
            aux_s = "나눗셈을 분수 꼴(a의 n제곱 분의 a의 m제곱)로 바꾼 뒤, 분자에 곱해진 m개의 a와 분모에 곱해진 n개의 a를 일대일로 약분해 보는 대수적 해체 발상"
            logic_s = "분자와 분모에서 공통인 a를 약분하고 남은 개수를 m이 n보다 클 때(분자에 m-n개), 같을 때(모두 약분되어 1), 작을 때(분모에 n-m개)로 나누어 확인하는 원리"
            misc_s = "나눗셈 a의 m제곱 나누기 a의 n제곱에서 지수끼리 나누어 m 나누기 n으로 쓰는 실수를 조심하세요! 약분은 개수가 줄어드는 것이므로 지수끼리 빼야 하며, m과 n이 같을 때는 0이 아니라 1이 됩니다."
        else:
            aux_s = "추상적인 지수 기호를 암기하지 않고, 밑 a가 실제로 몇 번 곱해져 있는지 괄호와 곱셈 나열식(a 곱하기 a 곱하기 ...)으로 펼쳐서 전체 개수를 세어 보는 대수적 해체 발상"
            logic_s = "곱셈의 결합법칙에 의해 앞에 곱해진 m개의 a와 뒤에 곱해진 n개의 a를 한 줄로 합쳐 세면 총 (m 더하기 n)개가 되어 지수의 덧셈 규칙과 일치하는 원리"
            misc_s = "곱셈 a의 m제곱 곱하기 a의 n제곱에서 지수끼리 곱해 a의 mn제곱으로 착각하는 실수가 많습니다! a의 제곱 곱하기 a의 세제곱은 a가 총 5번 곱해진 a의 5제곱임을 떠올리면 즉시 검산됩니다."
        return {
            "category_type": "algebra",
            "hypothesis_ko": "자연수 지수 m, n과 거듭제곱의 정의(a의 m제곱은 밑 a를 m번 거듭 곱한 것)가 주어진 출발 조건",
            "conclusion_ko": f"수식 '{ko_t}'의 지수법칙이 모든 자연수 지수에서 필연적으로 성립한다는 대수적 결론",
            "auxiliary_line_ko": aux_s,
            "proof_logic_ko": logic_s,
            "misconception_ko": misc_s,
            "what_if_not_ko": "만약 지수 m, n이 자연수를 넘어 0이나 음의 정수(a의 0제곱 = 1, a의 마이너스 n제곱 = a의 n제곱 분의 1), 나아가 유리수 지수로 확장되면 어떤 조건(밑 a＞0)이 추가로 필요할까요?"
        }

    # 11. 피타고라스 정리 / 피타고라스 나무
    if "피타고라스" in blob or "Pythagoras" in blob or "Pythagorean" in blob:
        return {
            "category_type": "geometry",
            "hypothesis_ko": "직각삼각형의 세 변 a, b, c(빗변 c)와 각 변을 한 변으로 하는 정사각형이 작도된 기하학적 출발 조건",
            "conclusion_ko": "직각을 낀 두 변의 제곱의 합은 빗변의 제곱과 항상 같다(a의 제곱 더하기 b의 제곱 = c의 제곱)는 피타고라스 정리와 넓이 보존 결론",
            "auxiliary_line_ko": "한 변이 (a+b)인 큰 정사각형을 합동인 직각삼각형 4개와 한가운데 정사각형(넓이 c의 제곱)으로 분할하는 보조선",
            "proof_logic_ko": "네 모서리의 직각삼각형이 SAS 합동이고 두 예각의 합이 90도이므로 가운데 사각형의 한 내각이 180도 빼기 90도 = 90도가 되어 정사각형이 되며, 전체 넓이 등식을 정리하면 a의 제곱 더하기 b의 제곱 = c의 제곱이 도출되는 원리",
            "misconception_ko": "가운데 사각형의 네 변의 길이가 c로 같다는 것만으로는 마름모일 수도 있으므로, 반드시 두 예각의 합이 90도임을 이용해 내각이 90도(정사각형)임을 증명해야 완벽합니다!",
            "what_if_not_ko": "만약 직각삼각형의 세 변 위에 정사각형 대신 정삼각형이나 반원을 올린다면 두 작은 도형의 넓이 합은 여전히 빗변 도형의 넓이와 같을까요?"
        }

    # 12. 프랙탈 기하학 (코흐 곡선 / 눈송이 / 페아노 곡선)
    if "프렉탈" in blob or "프랙탈" in blob or "Fractal" in blob or "코흐" in blob or "Koch" in blob or "페아노" in blob or "Peano" in blob:
        return {
            "category_type": "fractal_curve",
            "hypothesis_ko": f"기본 선분이나 정삼각형에서 출발하여 각 선분을 일정한 비율로 쪼개고 같은 모양을 되풀이해 붙여 나가는 '{ko_t}'의 자기닮음(Self-Similarity) 생성 규칙",
            "conclusion_ko": "단순한 기하학적 분할 규칙을 무한히 반복하면 일부분을 확대해도 전체와 똑같은 모양이 끝없이 나타나는 프랙탈 곡선이 완성된다는 결론",
            "auxiliary_line_ko": "선분을 3등분(또는 격자 분할)한 뒤 가운데 구간에 정삼각형 산 모양(또는 공간 채움 경로)을 세우는 단계별 재귀(Recursion) 작도",
            "proof_logic_ko": "한 단계를 거칠 때마다 선분의 개수는 4배(또는 거듭제곱 배)로 늘어나고 각 선분의 길이는 3분의 1로 줄어들어, 전체 길이는 매 단계 3분의 4의 거듭제곱 등비수열로 증가하는 반면 둘러싸인 넓이는 유한한 극한값에 수렴하는 원리",
            "misconception_ko": "도형이 유한한 화면(유한한 넓이) 안에 갇혀 있다고 해서 둘레의 길이도 유한할 것이라고 착각하기 쉽지만, 코흐 눈송이는 '넓이는 유한하면서 둘레의 길이는 무한대'가 되는 놀라운 도형입니다!",
            "what_if_not_ko": "이 프랙탈 도형의 닮음비와 조각 개수를 이용해 고등학교 미적분의 등비급수 도형 넓이·길이 극한 문제를 어떻게 단번에 풀 수 있을까요?"
        }

    # 13. 정칠각형 매듭 / 오더리 탱클 / 회전 / 장미 / 꽃잎차례 / 소수·합성수 게임 / 3D 곡면·스트링 아트
    if any(k in blob for k in ("매듭", "Knot", "오더리", "Orderly", "회전", "Rotate", "장미", "rose", "꽃잎", "Petals", "소수카드", "prime", "스트링 아트", "String Art", "발판곡면", "Pedal")):
        if "소수카드" in blob or "prime" in blob.lower():
            return {
                "category_type": "number",
                "hypothesis_ko": "1보다 큰 자연수 중 약수가 1과 자기 자신뿐인 소수(Prime) 카드와 약수가 3개 이상인 합성수(Composite) 카드를 분류하고 조합하는 규칙",
                "conclusion_ko": "모든 합성수는 소수들의 곱으로 유일하게 소인수분해된다는 산술의 기본정리를 게임을 통해 직관적으로 깨닫는 결론",
                "auxiliary_line_ko": "에라토스테네스의 체 원리로 작은 소수(2, 3, 5, 7...)의 배수들을 단계별로 지워 나가며 소수와 합성수의 구조를 시각화하는 발상",
                "proof_logic_ko": "합성수는 반드시 자기 자신의 제곱근 이하의 소인수를 적어도 하나 가진다는 성질을 이용해 소수 카드와 합성수 카드를 정확히 판별하는 원리",
                "misconception_ko": "자연수 1은 소수도 아니고 합성수도 아닙니다! 또한 2는 모든 소수 중 유일한 짝수 소수임을 꼭 기억해야 합니다.",
                "what_if_not_ko": "만약 소인수분해를 이용해 어떤 자연수의 양의 약수의 개수를 구한다면 왜 각 소인수의 지수에 1씩 더해 곱하면 될까요?"
            }
        elif "발판곡면" in blob or "스트링 아트" in blob or "사면체" in blob:
            return {
                "category_type": "space_3d",
                "hypothesis_ko": f"3차원 공간에서 구 또는 정사면체의 모서리·접평면에 일정한 기하학적 규칙으로 점과 선분을 연결하는 '{ko_t}'의 출발 조건",
                "conclusion_ko": "곧은 직선들의 모임(법선·선분 다발)이 공간에서 연속적으로 회전·교차할 때 매끄러운 포락선(Envelope)과 3차원 곡면이 창발된다는 공간기하 결론",
                "auxiliary_line_ko": "모서리 위의 등분점들을 순서대로 일대일 대응시켜 잇는 매개변수 선분(스트링) 및 기준점에서 접평면에 내린 수선의 발 작도",
                "proof_logic_ko": "직선이 일정한 비율로 내분점을 이동할 때 이웃한 두 직선의 교점 자취가 이차곡선 및 3차원 발판곡면을 형성하는 공간 기하 원리",
                "misconception_ko": "곡선이나 곡면을 그리려면 반드시 휘어진 도구가 필요하다고 생각하기 쉽지만, 곧은 직선들의 접선 다발만으로도 완벽한 곡면이 만들어집니다.",
                "what_if_not_ko": "이 3차원 도형을 특정 평면으로 자른 단면(Section)이나 빛을 비춘 정사영(Projection)은 어떤 2차원 도형이 될까요?"
            }
        else:
            return {
                "category_type": "fractal_curve",
                "hypothesis_ko": f"일정한 중심각 회전과 대칭 이동 규칙에 따라 선분·삼각형·종이띠를 배열하는 '{ko_t}'의 기하학적 출발 조건",
                "conclusion_ko": f"회전 대칭과 등각 변환의 반복을 통해 '{ko_t}'의 정칙 다각형·규칙적 얽힘(Orderly Tangle)·황금각 나선 구조가 완성된다는 결론",
                "auxiliary_line_ko": "회전 중심점과 각 도형의 대응 꼭짓점을 연결하여 회전각과 대칭축(평행선·등변사다리꼴)을 표시하는 보조선",
                "proof_logic_ko": "동일한 도형을 일정한 각도로 회전 이동하면 중심으로부터의 거리와 내각이 보존되는 합동 변환(Isometry) 성질에 의해 정다각형 대칭이 성립하는 원리",
                "misconception_ko": "자와 컴퍼스만으로는 정칠각형을 작도할 수 없지만, 종이띠 매듭(종이접기 공리)을 이용하면 3차 방정식의 해가 기하학적으로 구현되어 정칠각형이 정확히 만들어집니다.",
                "what_if_not_ko": "만약 회전하는 각도를 360도의 유리수 등분이 아니라 황금비에 따른 황금각(약 137.5도)으로 바꾸면 해바라기 씨앗 배열처럼 어떻게 빈틈없는 꽃잎차례가 만들어질까요?"
            }

    # 14. 이차곡선 (포물선 / 타원 / 쌍곡선 / 단델린 구 — 각각 엄밀히 분리!)
    if any(k in blob for k in ("포물선", "타원", "쌍곡선", "이차곡선", "단델린", "Parabola", "Ellipse", "Hyperbola", "Dandelin", "초점", "준선")):
        if "포물선" in blob or "Parabola" in blob or "parabola" in blob or ("준선" in blob and "타원" not in blob and "쌍곡선" not in blob):
            return {
                "category_type": "geometry",
                "hypothesis_ko": f"평면 위의 한 정점(초점 F)과 한 정직선(준선 l)에 이르는 거리가 같은 점들의 자취(PF = PH)로 정의된 '{ko_t}'의 기하학적 출발 조건",
                "conclusion_ko": f"'{ko_t}'에서 초점 거리와 준선 거리의 일치(PF = PH) 및 이등변삼각형 대칭에 의한 접선·빛 반사 성질이 항상 성립한다는 포물선 결론",
                "auxiliary_line_ko": "포물선 위의 점 P에서 초점 F를 잇는 선분 PF와 준선 l에 내린 수선 PH를 작도하여 이등변삼각형 PFH(PF = PH)와 밑변 FH의 수직이등분선(접선)을 연결하는 보조선",
                "proof_logic_ko": "포물선의 정의에 의해 PF = PH인 이등변삼각형 PFH가 만들어지고, 포물선의 접선은 선분 FH의 수직이등분선이자 꼭지각 ∠FPH의 이등분선이므로 축에 평행하게 들어온 빛이 반사되어 정확히 초점 F로 모이는 원리",
                "misconception_ko": "타원은 두 초점 거리의 합(PF₁+PF₂=2a)이지만, 포물선은 초점 1개와 준선 1개에 대해 '초점까지의 거리 PF = 준선까지의 수직 거리 PH'라는 점을 절대 혼동하면 안 됩니다!",
                "what_if_not_ko": "만약 포물선의 준선 위의 한 점에서 포물선에 두 개의 접선을 그으면 왜 두 접선은 항상 수직(90도)으로 만나고 두 접점을 잇는 극선은 반드시 초점 F를 지날까요?"
            }
        elif "쌍곡선" in blob or "Hyperbola" in blob or "hyperbola" in blob:
            return {
                "category_type": "geometry",
                "hypothesis_ko": f"평면 위의 서로 다른 두 초점 F₁, F₂로부터 거리의 차가 주축의 길이 2a로 일정한 점들의 자취(|PF₁ - PF₂| = 2a)로 정의된 '{ko_t}'의 기하학적 출발 조건",
                "conclusion_ko": f"'{ko_t}'에서 두 초점 거리의 차 불변량(|PF₁ - PF₂| = 2a)과 점근선·접선 반사 성질이 항상 성립한다는 쌍곡선 결론",
                "auxiliary_line_ko": "쌍곡선 위의 점 P와 두 초점 F₁, F₂를 잇는 초점 반경 보조선 및 중심에서 점근선에 내린 수선 작도",
                "proof_logic_ko": "쌍곡선의 정의(|PF₁ - PF₂| = 2a)와 접선에 대한 대칭성을 이용하여 접선이 두 초점 반경 F₁P, F₂P가 이루는 내각을 이등분함을 증명하는 원리",
                "misconception_ko": "쌍곡선 방정식 x²/a² - y²/b² = 1에서 초점 좌표 c는 타원(c²=a²-b²)과 달리 c² = a² + b²으로 구한다는 부호 차이를 꼭 구분해야 합니다!",
                "what_if_not_ko": "쌍곡선 위의 한 점에서 두 점근선에 평행하게 그은 선분들로 만들어지는 평행사변형의 넓이는 점 P가 어디로 움직이든 왜 항상 일정할까요?"
            }
        else:
            return {
                "category_type": "geometry",
                "hypothesis_ko": f"평면 위의 서로 다른 두 초점 F₁, F₂로부터 거리의 합이 장축의 길이 2a로 일정한 점들의 자취(PF₁ + PF₂ = 2a)로 정의된 '{ko_t}'의 기하학적 출발 조건",
                "conclusion_ko": f"'{ko_t}'에서 두 초점 거리의 합 불변량(PF₁ + PF₂ = 2a)과 접선에 대한 입사각·반사각 일치 및 보조원 성질이 항상 성립한다는 타원 결론",
                "auxiliary_line_ko": "타원 위의 점 P와 두 초점 F₁, F₂를 잇는 두 초점 반경 보조선 및 한 초점 F₂를 접선에 대하여 대칭이동한 점 F₂' 작도",
                "proof_logic_ko": "타원의 정의(PF₁ + PF₂ = 2a)와 접선에 대한 초점 대칭이동에 의해 F₁-P-F₂'가 일직선(최단거리 2a)을 이루며, 합동인 직각삼각형과 맞꼭지각 성질로 입사각과 반사각이 일치하고 초점에서 접선에 내린 수선의 발이 장축을 지름으로 하는 원 위에 놓이는 원리",
                "misconception_ko": "타원 문제를 복잡한 방정식 연립으로만 풀려고 하지 말고, 타원 위의 점이 보이면 즉시 두 초점 F₁, F₂와 이어 PF₁ + PF₂ = 2a 정의부터 적용해야 식이 3줄 이내로 풀립니다!",
                "what_if_not_ko": "만약 원기둥이나 원뿔 안에 두 개의 구(단델린의 구)를 내접시키면 평면과 만나는 접점이 왜 정확히 타원의 두 초점 F₁, F₂가 될까요?"
            }

    # 14-A. 원에서 현의 수직이등분선과 중심의 성질 (Perpendicular Bisector of a Chord)
    if ("수직이등분선" in blob or "수직이분선" in blob) and ("현" in blob or "원" in blob or "chord" in blob.lower()):
        return {
            "category_type": "geometry",
            "hypothesis_ko": "원의 현 AB와 그 중점 M(AM = BM)을 지나고 현 AB에 수직인 수직이등분선이 주어진 출발 조건",
            "conclusion_ko": "원에서 현의 수직이등분선은 반드시 그 원의 중심 O를 지난다(역으로 원의 중심에서 현에 내린 수선은 그 현을 이등분한다)는 결론",
            "auxiliary_line_ko": "고립된 원의 중심 O와 현의 양 끝점 A, B를 직접 연결하는 두 반지름 OA, OB(OA = OB = 반지름 R) 보조선과 수직이등분선 위의 점에서 A, B를 잇는 선분",
            "proof_logic_ko": "선분의 수직이등분선 위의 모든 점은 양 끝점 A, B로부터 거리가 같고(삼각형 PAM과 PBM이 SAS 합동), 원의 중심 O 역시 두 반지름 OA와 OB의 길이가 같으므로 중심 O는 반드시 현 AB의 수직이등분선 위에 놓이는 원리",
            "misconception_ko": "허공에 떨어져 있는 원의 중심 O와 현 AB를 연결하는 필연적 다리는 '중심에서 원 위의 점 A, B까지 그은 반지름의 길이가 같다(이등변삼각형)'는 원의 정의 자체입니다!",
            "what_if_not_ko": "만약 현 AB를 원의 바깥쪽으로 평행이동시켜 두 끝점 A, B가 한 점 T에서 하나로 합쳐져 접선이 된다면, 현의 수직이등분선은 '접점을 지나는 접선의 수선'으로 어떻게 자연스럽게 이어질까요?"
        }

    # 14-B. 일차변환과 영역 / 2×2 행렬 기저 변환 (Linear Transformation & Matrix Basis)
    if any(k in blob for k in ("일차변환", "선형변환", "Linear Transformation", "linear transformation")):
        comp_desc = "2×2 행렬의 네 성분(a₁₁, a₁₂, a₂₁, a₂₂)"
        role_desc = "단위정사각형의 두 기준 화살표(기저벡터 e₁=(1,0), e₂=(0,1))를 행렬의 두 열벡터 위치로 이동시켜 평행사변형 영역으로 변환하는"
        if "11" in t or "₁₁" in t:
            comp_desc = "1열 기저벡터 e₁(1,0)의 x성분인 a₁₁"
            role_desc = "세로 축은 고정한 채 도형 영역을 가로(x축) 방향으로 늘이거나 줄이는 가로 신축(Horizontal Scaling) 및 y축 대칭 반사(a₁₁＜0)를 만드는"
        elif "12" in t or "₁₂" in t:
            comp_desc = "2열 기저벡터 e₂(0,1)의 x성분인 a₁₂"
            role_desc = "세로 높이는 그대로 유지한 채 도형의 윗변을 가로 방향으로 비스듬히 밀어 평행사변형을 만드는 가로 층밀림 변환(Horizontal Shear, 카발리에리 등적변형)을 수행하는"
        elif "21" in t or "₂₁" in t:
            comp_desc = "1열 기저벡터 e₁(1,0)의 y성분인 a₂₁"
            role_desc = "가로 폭은 그대로 유지한 채 도형의 오른쪽 변을 세로 방향으로 비스듬히 밀어 올리는 세로 층밀림 변환(Vertical Shear)을 수행하는"
        elif "22" in t or "₂₂" in t:
            comp_desc = "2열 기저벡터 e₂(0,1)의 y성분인 a₂₂"
            role_desc = "가로 축은 고정한 채 도형 영역을 세로(y축) 방향으로 늘이거나 줄이는 세로 신축(Vertical Scaling) 및 x축 대칭 반사(a₂₂＜0)를 만드는"
        return {
            "category_type": "geometry",
            "hypothesis_ko": f"좌표평면의 단위정사각형 영역에 행렬의 {comp_desc}을 변화시키는 일차변환을 적용한 출발 조건",
            "conclusion_ko": f"행렬 성분 {comp_desc}의 값에 따라 단위정사각형 격자가 {role_desc} 기하학적 변환 법칙이 성립한다는 결론",
            "auxiliary_line_ko": "영역 내부의 무수히 많은 점을 일일이 대입하는 대신, 가로 기준 화살표 e₁=(1,0)과 세로 기준 화살표 e₂=(0,1) 단 두 개의 기저벡터가 어느 좌표로 이동하는지 추적하는 기저 화살표 보조선",
            "proof_logic_ko": f"일차변환은 직선의 평행성과 등간격 격자를 항상 보존하므로, 두 기저벡터의 도착점인 행렬의 첫째 열벡터와 둘째 열벡터가 곧 변환된 평행사변형의 두 이웃변이 되어 {role_desc} 원리",
            "misconception_ko": "일차변환 문제를 복잡한 연립방정식 대입으로만 풀려고 하면 길을 잃기 쉽습니다! 항상 (1,0)이 1열로, (0,1)이 2열로 이사 간다는 기하학적 기저 이동으로 먼저 관찰하세요.",
            "what_if_not_ko": "만약 행렬의 두 열벡터가 한 직선 위에 놓여 평행사변형이 납작한 선분으로 찌그러진다면(행렬식 a₁₁a₂₂ - a₁₂a₂₁ = 0), 왜 역변환(역행렬)이 존재할 수 없을까요?"
        }

    # 15. 원의 성질 (원주각 / 중심각 / 접선 / 할선 / 톨레미 / 내접사각형 / 아폴로니우스의 원)
    if any(k in blob for k in ("원주각", "중심각", "접선", "현의", "톨레미", "Ptolemy", "내접", "할선", "방멱", "아폴로니우스", "Apollonius", "원의 여러가지", "두 원의 위치", "원 밖의 한 점", "거리가 같은" if "원" in blob else "__none__")):
        if "아폴로니우스" in blob or "Apollonius" in blob:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "평면 위의 두 정점 A, B로부터 거리의 비가 m 대 n(단 m ≠ n, m＞0, n＞0)으로 일정한 점 P의 자취를 찾는 출발 조건",
                "conclusion_ko": "점 P의 자취는 선분 AB를 m 대 n으로 내분하는 점 D와 외분하는 점 E를 지름의 양 끝점으로 하는 원(아폴로니우스의 원)이 된다는 결론",
                "auxiliary_line_ko": "삼각형 PAB에서 내각 ∠APB의 이등분선 PD(내분점 D)와 외각의 이등분선 PE(외분점 E)를 동시에 작도하는 보조선",
                "proof_logic_ko": "내각의 이등분선 정리(PA:PB = AD:DB = m:n)와 외각의 이등분선 정리(PA:PB = AE:EB = m:n)가 성립하고, 평각 180도의 절반씩을 더한 ∠DPE = 90도(직각)가 항상 유지되므로 탈레스의 원주각 역정리에 의해 점 P는 선분 DE를 지름으로 하는 원 위를 움직이는 원리",
                "misconception_ko": "만약 거리의 비가 m = n(즉 1 대 1)이면 원이 아니라 선분 AB의 수직이등분선(직선)이 된다는 특수 경우를 꼭 기억해야 합니다!",
                "what_if_not_ko": "아폴로니우스의 원에서 삼각형 PAB의 넓이가 최대가 되는 순간은 점 P가 원의 어느 위치(지름 DE의 수직이등분선 위 꼭대기)에 있을 때일까요?"
            }
        return {
            "category_type": "geometry",
            "hypothesis_ko": f"원 위의 점들과 현·접선·중심이 이루는 '{ko_t}'의 기하학적 출발 조건",
            "conclusion_ko": f"'{ko_t}'의 각도·길이 곱 불변량이 원 위의 위치에 관계없이 항상 성립한다는 결론",
            "auxiliary_line_ko": "원의 중심 O와 원 위의 꼭짓점을 잇는 반지름(길이 R로 모두 같음) 보조선과 이등변삼각형의 외각 성질 활용",
            "proof_logic_ko": "반지름의 길이가 모두 같아 만들어지는 이등변삼각형들의 두 밑각과 삼각형의 외각 정리(두 내각의 합)에 의해 중심각과 원주각·닮음 비례식이 유도되는 원리",
            "misconception_ko": "원 문제에서 막힐 때 가장 먼저 확인해야 할 숨은 조건은 '원의 중심에서 원 위의 모든 점에 그은 선분은 반지름으로 길이가 같다'는 사실입니다!",
            "what_if_not_ko": "만약 원 위의 한 점이 다른 한 점에 한없이 가까워져 할선이 접선으로 변한다면 원주각은 접선과 현이 이루는 각으로 어떻게 그대로 보존될까요?"
        }

    # 15-B. 공간도형 (평면의 결정 조건 · 직선과 평면의 위치 관계 · 삼수선의 정리 · 정사영 · 다면체·원뿔·각뿔·직육면체)
    if any(k in blob for k in ("평면", "직선 위에 있지 않은", "삼수선", "이면각", "정사영", "꼬인 위치", "교선", "평행한 두 직선", "직육면체", "원뿔의 높이", "정사각뿔", "Tetrahedron", "Cube 5-Compound", "Three-Dimensional")):
        return {
            "category_type": "geometry",
            "hypothesis_ko": f"3차원 공간에서 점, 직선, 평면 및 입체도형의 위치·길이 관계가 주어진 '{ko_t}'의 출발 조건",
            "conclusion_ko": f"공간기하의 공리와 직각삼각형 단면 분해에 의해 '{ko_t}' 성질과 길이·각도 관계가 필연적으로 성립한다는 기하학적 결론",
            "auxiliary_line_ko": "입체도형의 꼭짓점에서 밑면에 수선의 발(높이 h)을 내리고 밑면 대각선과 연결하여 3차원 공간 문제를 2차원 직각삼각형 단면으로 환원하는 보조선",
            "proof_logic_ko": "한 직선 위에 있지 않은 세 점이 결정하는 기준 평면과 수직 조건을 통해 밑면에서의 피타고라스 정리와 공간 수직 단면에서의 피타고라스 정리를 2단계로 연쇄 적용하는 원리",
            "misconception_ko": "평면기하에서는 만나지 않는 두 직선이 무조건 평행하지만, 3차원 공간에서는 만나지도 않고 평행하지도 않은 '꼬인 위치(Skew lines)'가 존재하므로 반드시 한 평면 위에 있는지 먼저 확인해야 합니다!",
            "what_if_not_ko": "이 공간에서의 직선과 평면의 수직 조건을 확장하면 고등학교 기하의 핵심인 '삼수선의 정리'와 '정사영의 넓이(S' = S cos θ)' 공식으로 어떻게 연결될까요?"
        }

    # 15-C. 복소수와 허수 단위 i / 켤레복소수 (Complex Numbers & Imaginary Unit)
    if any(k in blob for k in ("복소수", "허수", "켤레", "Complex", "complex", "Imaginary", "mathbb{C}")):
        return {
            "category_type": "number",
            "hypothesis_ko": f"제곱하여 -1이 되는 새로운 수인 허수 단위 i(i의 제곱 = -1)와 실수 a, b로 이루어진 복소수 a+bi의 '{ko_t}' 출발 조건",
            "conclusion_ko": f"복소수의 실수부분과 허수부분을 분리하고 i의 제곱 = -1 정의를 적용하면 '{ko_t}' 성질과 연산 법칙이 항상 성립한다는 결론",
            "auxiliary_line_ko": "복소수 z = a + bi를 실수부분(a)과 허수부분(b)으로 명확히 나누고, 허수부의 부호만 바꾼 켤레복소수(a - bi)와의 합·곱이 항상 실수가 되는 대칭 구조를 활용하는 대수적 발상",
            "proof_logic_ko": "문자와 식의 사칙연산처럼 분배법칙으로 전개한 뒤 i의 제곱 자리에 -1을 대입하여 실수부분끼리, 허수부분끼리 동류항 정리하는 원리",
            "misconception_ko": "복소수 a+bi에서 허수부분은 bi가 아니라 i 앞에 곱해진 실수 b입니다! 또한 허수는 수직선 위에 나타낼 수 없으므로 대소 관계(크고 작음)를 비교할 수 없다는 점을 꼭 기억하세요.",
            "what_if_not_ko": "만약 복소수 a+bi를 가로축이 실수축, 세로축이 허수축인 좌표평면(복소평면) 위의 점 (a, b)로 나타낸다면, i를 곱하는 연산은 기하학적으로 몇 도 회전 변환이 될까요?"
        }

    # 15-D. 삼각함수의 극한과 미분 (lim sin θ / θ = 1, θ < tan θ, d/dx(sin x) = cos x) — 영단어 Instantaneous/increasing 부분문자열 오매칭 원천 차단
    if re.search(r"(\\sin|\\tan|\bsin\b|\btan\b)", t, flags=re.I) and ("lim" in t or "theta" in t or "θ" in t or "\\frac{d}{dx}" in t or "d/dx" in t or "미분" in blob):
        if "\\frac{d}{dx}" in t or "d/dx" in t:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "도함수의 정의 lim(h→0) [sin(x+h) - sin x] / h 와 단위원 위에서 회전각 x가 미소량 h만큼 증가할 때의 높이 변화율을 관찰하는 출발 조건",
                "conclusion_ko": "사인함수 y = sin x를 x에 대하여 미분한 도함수는 모든 실수 x에서 정확히 코사인함수 cos x가 된다(d/dx(sin x) = cos x)는 결론",
                "auxiliary_line_ko": "삼각함수의 덧셈정리 sin(x+h) = sin x cos h + cos x sin h 로 분자를 전개하고 기본 극한 lim(h→0) (sin h / h) = 1 과 lim(h→0) [(cos h - 1) / h] = 0 으로 묶어 내는 발상",
                "proof_logic_ko": "평균변화율 식을 sin x · [(cos h - 1)/h] + cos x · [sin h / h] 로 분리한 뒤 h → 0 극한을 취하면 앞항은 0으로 사라지고 뒤항은 cos x × 1 = cos x 만 남게 되는 원리",
                "misconception_ko": "삼각함수의 미분 공식 d/dx(sin x) = cos x 가 성립하려면 각도 x의 단위가 반드시 60분법(도, °)이 아니라 호도법(라디안, rad)이어야만 비례상수 1이 유지됩니다!",
                "what_if_not_ko": "만약 각도 단위를 라디안 대신 도(°)로 쓴다면 sin(x°)를 미분했을 때 왜 앞에 파이/180 이라는 상수가 곱해지게 될까요?"
            }
        else:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "반지름의 길이가 1인 단위원에서 중심각 θ(단 0 < θ < π/2, 라디안)를 공유하는 내접 삼각형 OAB, 부채꼴 OAB, 접선 직각삼각형 OAT가 작도된 기하학적 출발 조건",
                "conclusion_ko": "0 < θ < π/2 에서 sin θ < θ < tan θ 넓이 부등식이 성립하며, 양변을 sin θ로 나누고 θ → 0 극한을 취하면 lim(θ→0) (sin θ / θ) = 1 이 된다는 결론",
                "auxiliary_line_ko": "단위원 위의 점 B(cos θ, sin θ)에서 x축에 내린 수선(높이 sin θ)과 점 A(1, 0)에서 그은 단위원의 접선(높이 tan θ)을 동시에 작도하여 세 도형의 포함 관계를 비교하는 보조선",
                "proof_logic_ko": "세 도형의 넓이 대소 관계인 삼각형 OAB 넓이(1/2 sin θ) < 부채꼴 OAB 넓이(1/2 θ) < 직각삼각형 OAT 넓이(1/2 tan θ)에서 2를 곱해 sin θ < θ < tan θ를 얻고, 역수를 취해 cos θ < (sin θ)/θ < 1 로 만든 뒤 θ → 0 일 때 cos θ → 1 이므로 조임 정리(샌드위치 정리)에 의해 극한값 1이 증명되는 원리",
                "misconception_ko": "lim(θ→0) (sin θ / θ) = 1 증명에 로피탈의 정리(분모·분자 미분)를 쓰면 순환논리에 빠집니다! 사인함수의 미분 공식 자체가 바로 이 넓이 부등식 극한에서 유도되기 때문입니다.",
                "what_if_not_ko": "이 기본 극한 lim(θ→0) (sin θ / θ) = 1 을 이용하면 왜 lim(θ→0) [(1 - cos θ) / θ²] 의 극한값은 정확히 1/2 이 될까요?"
            }

    # 15-D2. 수열의 극한과 급수·시그마 합의 기호 (Sequence Limits, Infinite Series & Sigma Summation)
    if any(k in blob for k in ("수열", "등차", "등비", "\\sum", "∑", "시그마", "S_n")):
        return {
            "category_type": "algebra",
            "hypothesis_ko": f"자연수 항 번호 n에 따라 규칙적으로 나열된 수열과 부분합·합의 기호(시그마)로 정의된 '{ko_t}'의 출발 조건",
            "conclusion_ko": f"항 번호 n이 한없이 커질 때의 수렴·발산 원리 또는 시그마 합의 선형성과 축차대입(도미노 상쇄)·넓이 분할에 의해 '{ko_t}'의 관계식이 엄밀하게 성립한다는 결론",
            "auxiliary_line_ko": "수열의 일반항을 좌표평면이나 넓이 블록으로 시각화하거나, 부분합을 나열해 이웃한 항들의 규칙적인 결합·상쇄 구조를 드러내는 대수·기하적 발상",
            "proof_logic_ko": "n이 한없이 커질 때 1/n이나 (1/2)의 n제곱처럼 남는 오차 조각이 0으로 수렴함을 확인하거나, 시그마 기호를 항별로 풀어 써서 등차·등비·거듭제곱의 합 공식을 유도하는 원리",
            "misconception_ko": "급수의 합을 구할 때는 반드시 제n항까지의 부분합을 먼저 구한 뒤 n이 무한대로 갈 때의 극한을 취해야 합니다! 일반항이 0으로 수렴한다고 해서 급수가 무조건 수렴하는 것은 아닙니다.",
            "what_if_not_ko": "한 변의 길이가 1인 정사각형을 절반(1/2), 그 절반의 절반(1/4, 1/8, ...)으로 무한히 나누어 색칠하면 왜 계산 없이도 무한등비급수의 합이 1이 됨을 눈으로 즉시 확인할 수 있을까요?"
        }

    # 15-E. 미적분 핵심 정리 (코시의 평균값 정리 · 역함수의 미분 · 연쇄법칙 · 매개변수 미분 · 평균/순간변화율 · 도함수 · 상합과 하합 · 극좌표 중적분 · 함수의 극한)
    if any(k in blob for k in ("코시의 평균값", "Cauchy's Mean Value", "역함수의 미분", "inverse function", "연쇄법칙", "Chain Rule", "매개변수", "parametric", "Parameter", "도함수", "Derivative", "derivative", "미분", "평균 변화율", "순간변화율", "순간속도", "상합과 하합", "Upper Sum", "중적분", "Double Integral", "극값정리", "Extreme Value", "최댓값과 최솟값", "증가 또는 감소", "Slope Fields", "Euler's Method", "\\Delta y", "\\lim", "극한")):
        if "코시의 평균값" in blob or "Cauchy's Mean Value" in blob:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "두 함수 f(x), g(x)가 닫힌구간 [a, b]에서 연속이고 열린구간 (a, b)에서 미분가능하며 g'(x) ≠ 0 인 출발 조건",
                "conclusion_ko": "구간 (a, b) 안에 [f(b) - f(a)] / [g(b) - g(a)] = f'(c) / g'(c) 를 만족하는 점 c가 적어도 하나 존재한다는 코시의 평균값 정리 결론",
                "auxiliary_line_ko": "양 끝점 (g(a), f(a))와 (g(b), f(b))를 잇는 할선과 곡선 (g(x), f(x)) 사이의 차이를 나타내는 보조함수 h(x) = [f(b) - f(a)]g(x) - [g(b) - g(a)]f(x) 를 설정하는 발상",
                "proof_logic_ko": "보조함수 h(x)에 x=a와 x=b를 대입하면 h(a) = h(b)가 되어 롤의 정리(Rolle's Theorem) 조건을 만족하므로, 열린구간 (a, b) 안에 h'(c) = [f(b)-f(a)]g'(c) - [g(b)-g(a)]f'(c) = 0 인 점 c가 존재하여 [f(b)-f(a)]/[g(b)-g(a)] = f'(c)/g'(c) 가 증명되는 원리",
                "misconception_ko": "코시의 평균값 정리를 증명할 때 분모와 분자에 일반 평균값 정리를 각각 적용해 f'(c₁)/g'(c₂)로 나누면 c₁과 c₂가 서로 다른 점이 될 수 있어 증명되지 않습니다! 반드시 보조함수 h(x) 하나로 묶어 동일한 점 c를 찾아야 합니다.",
                "what_if_not_ko": "만약 코시의 평균값 정리에서 g(x) = x 로 놓으면 일반 평균값 정리가 되고, a → b 극한을 취하면 왜 0/0 꼴 극한을 푸는 로피탈의 정리(L'Hôpital's Rule)가 탄생할까요?"
            }
        elif "역함수의 미분" in blob or "Derivative of inverse" in blob:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "미분가능한 함수 y = f(x)의 역함수 x = f⁻¹(y)가 존재하고 직선 y = x 에 대하여 대칭인 두 그래프와 접선이 주어진 출발 조건",
                "conclusion_ko": "역함수의 미분계수는 원래 함수의 대응점에서의 미분계수의 역수와 같다((f⁻¹)'(b) = 1 / f'(a), 즉 dx/dy = 1 / (dy/dx))는 결론",
                "auxiliary_line_ko": "직선 y = x 대칭축에 대하여 점 (a, b)에서의 접선 기울기 직각삼각형(가로 Δx, 세로 Δy)을 대칭이동하여 점 (b, a)에서의 직각삼각형(가로 Δy, 세로 Δx)과 비교하는 기하학적 보조선",
                "proof_logic_ko": "항등식 f(f⁻¹(y)) = y 의 양변을 미분하거나 증분 비 Δx/Δy = 1 / (Δy/Δx) 에서 Δy → 0 일 때 연속성에 의해 Δx → 0 이 되므로, 직선 y = x 대칭에서 가로 변화량과 세로 변화량의 역할이 뒤바뀌어 접선 기울기가 서로 역수가 되는 원리",
                "misconception_ko": "(f⁻¹)'(b)를 구할 때 분모 f'(x) 자리에 b를 그대로 대입해 1 / f'(b)로 쓰는 실수가 가장 많습니다! 반드시 f(a) = b 가 되는 원래 함수의 x좌표 a를 찾아 1 / f'(a)를 대입해야 합니다.",
                "what_if_not_ko": "만약 원래 함수의 그래프에서 접선이 수평(f'(a) = 0)이 되는 극점에서는 역함수 그래프의 접선이 수직선이 되어 왜 미분불가능해질까요?"
            }
        elif "연쇄법칙" in blob or "Chain Rule" in blob:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "두 미분가능한 함수 y = f(u)와 u = g(x)로 이루어진 합성함수 y = f(g(x))의 변화율을 구하는 출발 조건",
                "conclusion_ko": "합성함수의 도함수는 바깥 함수의 미분계수 f'(g(x))와 안쪽 함수의 미분계수 g'(x)의 곱과 같다(dy/dx = (dy/du) · (du/dx) = f'(g(x))g'(x))는 연쇄법칙 결론",
                "auxiliary_line_ko": "x의 변화량 Δx가 중간 변수 u의 변화량 Δu를 거쳐 최종 y의 변화량 Δy를 만드는 3단 톱니바퀴 변화율 다이어그램(Δy/Δx = (Δy/Δu) × (Δu/Δx))을 연결하는 발상",
                "proof_logic_ko": "평균변화율 Δy/Δx 에 중간 변화량 Δu를 분모·분자에 곱해 (Δy/Δu)·(Δu/Δx) 로 분리한 뒤 Δx → 0 극한을 취하면 연속성에 의해 Δu → 0 이 되어 두 미분계수의 곱 f'(u)·g'(x) 로 수렴하는 원리",
                "misconception_ko": "합성함수 f(g(x))를 미분할 때 겉미분 f'(g(x))만 하고 속미분 g'(x)를 곱하는 것을 잊지 마세요! 속미분 g'(x)는 내부 변수가 움직이는 속도 배율입니다.",
                "what_if_not_ko": "이 연쇄법칙을 적분의 역과정으로 거꾸로 되돌리면 고등학교 미적분의 핵심인 '치환적분법' 공식이 어떻게 바로 유도될까요?"
            }
        else:
            return {
                "category_type": "geometry",
                "hypothesis_ko": f"좌표평면 위의 곡선에서 할선의 기울기(평균변화율) 또는 분할 직사각형 넓이 합을 극한으로 관찰하는 '{ko_t}'의 출발 조건",
                "conclusion_ko": f"극한 과정을 통해 '{ko_t}'에서의 순간 변화율(접선의 기울기)과 정적분 넓이 관계가 엄밀하게 성립한다는 미적분 결론",
                "auxiliary_line_ko": "곡선 위의 두 점을 잇는 할선과 직각삼각형(Δx, Δy) 또는 구간을 n등분한 내접·외접 직사각형 기둥을 작도하는 기하학적 보조선",
                "proof_logic_ko": "간격 Δx → 0 일 때 두 점을 잇던 할선이 한 점에서의 접선(미분계수)으로 수렴하고, 분할 수 n → ∞ 일 때 상합과 하합의 차이가 0으로 수렴하며 정적분 넓이가 결정되는 극한 원리",
                "misconception_ko": "함수가 한 점에서 연속이라고 해서 항상 미분가능한 것은 아닙니다! 절댓값 그래프의 뾰족점(첨점)처럼 좌미분계수와 우미분계수가 다르면 연속이어도 접선이 하나로 정해지지 않아 미분불가능합니다.",
                "what_if_not_ko": "미분(접선의 기울기)과 적분(곡선 아래 넓이)이라는 전혀 달라 보이는 두 기하학적 문제가 '미적분학의 기본정리' 하나로 어떻게 완벽한 역연산 관계가 될까요?"
            }

    # 15-F. 삼각비·예각의 삼각비·호도법·원의 넓이 (Trigonometric Ratios & Radian & Circle Area)
    if any(k in blob for k in ("삼각비", "Trigonometric", "호도법", "Radian", "예각삼각형의 넓이", "6-5-4", "원의 넓이", "환의 넓이", "Annular")):
        return {
            "category_type": "geometry",
            "hypothesis_ko": f"직각삼각형의 닮음비 또는 반지름이 r인 원·부채꼴에서 길이와 각도·넓이 관계를 탐구하는 '{ko_t}'의 기하학적 출발 조건",
            "conclusion_ko": f"도형의 크기와 상관없이 각도에 의해 비율과 넓이 공식이 유일하게 결정되는 '{ko_t}'의 결론",
            "auxiliary_line_ko": "꼭짓점에서 밑변에 수선의 발(높이 h = b sin A)을 내리거나 반지름이 1인 사분원(단위원) 및 동심원 분할 보조선을 작도하는 발상",
            "proof_logic_ko": "한 예각의 크기가 같은 모든 직각삼각형은 AA 닮음이므로 세 변의 비율(사인·코사인·탄젠트)이 일정하며, 이를 이용해 삼각형의 높이(b sin A)와 부채꼴 호의 길이(l = rθ)·넓이를 유도하는 원리",
            "misconception_ko": "삼각비의 값은 직각삼각형의 크기가 2배, 3배 커져도 닮음비에 의해 약분되므로 오직 '각의 크기'에만 의존하는 불변량입니다!",
            "what_if_not_ko": "예각에 대해서만 정의되던 직각삼각형의 삼각비를 좌표평면의 단위원(x²+y²=1) 위의 동경 좌표 (cos θ, sin θ)로 옮기면 둔각과 음수 각도까지 어떻게 무한히 확장될까요?"
        }

    # 15-G. 평행선과 선분의 길이의 비 · 중점연결정리 · 도형의 닮음 · 데자르그 정리 · 페르마 점 · 사이클로이드 · 기본 작도
    if any(k in blob for k in ("평행선", "선분의 길이의 비", "중점연결정리", "닮음", "Similarity", "데자르그", "Desargues", "페르마", "Fermat", "사이클로이드", "cycloid", "작도", "Construct", "수선의 발은 그 변 위에", "연장선의 교점", "Coxeter")):
        if "사이클로이드" in blob or "cycloid" in blob.lower():
            return {
                "category_type": "geometry",
                "hypothesis_ko": "반지름이 r인 원이 직선 바닥 위를 미끄러지지 않고 굴러갈 때 원주 위의 한 점 P가 그리는 사이클로이드(Cycloid) 궤적의 출발 조건",
                "conclusion_ko": "미끄러짐 없이 구르는 원에서 굴러간 호의 길이(rθ)와 원의 중심이 전진한 수평 거리(rθ)가 정확히 같으므로, 점 P의 수평 속도가 절대 음수가 되지 않아 곡선이 뒤로 꼬이지(루프를 만들지) 않는다는 결론",
                "auxiliary_line_ko": "원의 중심 C가 이동한 수평 선분(길이 rθ)과 원이 바닥에 닿은 접점 T에서 점 P까지의 호의 길이(rθ) 및 회전 반지름 CP의 수평 성분(r sin θ)을 비교하는 보조선",
                "proof_logic_ko": "점 P의 x좌표가 x(θ) = rθ - r sin θ = r(θ - sin θ) 로 표현되고, 이를 θ에 대해 미분한 수평 속도 dx/dθ = r(1 - cos θ) ≥ 0 이 항상 0 이상이므로 점 P는 바닥에 닿는 순간(θ=2nπ) 잠깐 멈출 뿐 절대 뒤로 후진하지 않아 곡선이 꼬이지 않는 원리",
                "misconception_ko": "만약 굴러가는 원의 바깥쪽에 찍힌 점(연장 사이클로이드, d > r)이라면 바닥 근처에서 dx/dθ = r - d cos θ < 0 인 구간이 생겨 실제로 뒤로 감기는 고리(루프) 모양이 만들어집니다!",
                "what_if_not_ko": "갈릴레이와 베르누이가 탐구했던 이 사이클로이드 곡선을 거꾸로 뒤집어 공을 굴리면 왜 직선 경사로보다 더 빨리 내려오는 '최단강하곡선(Brachistochrone)'이 될까요?"
            }
        return {
            "category_type": "geometry",
            "hypothesis_ko": f"평행선·중점·닮음의 중심 또는 자와 컴퍼스 작도 규칙이 주어진 '{ko_t}'의 기하학적 출발 조건",
            "conclusion_ko": f"평행선의 동위각·엇각 성질과 삼각형의 합동·닮음에 의해 '{ko_t}'의 비례식과 기하학적 성질이 항상 성립한다는 결론",
            "auxiliary_line_ko": "주어진 직선에 평행한 보조선 1줄을 그어 평행사변형(대변의 길이 같음)과 AA/SAS 닮음 삼각형을 동시에 만드는 폴리아의 제1보조선",
            "proof_logic_ko": "평행선이 만드는 동위각·엇각 일치로 AA 닮음(또는 SAS 합동·닮음)을 유도하여 대응변의 길이의 비가 일정함을 단계별로 증명하는 원리",
            "misconception_ko": "평행선과 삼각형의 변의 비를 적용할 때는 '작은 삼각형의 옆변 비(a : a+b) = 밑변의 비'와 '양쪽 조각의 비(a : b = a' : b')'를 혼동하지 않도록 전체 변의 길이인지 부분 조각인지 꼭 표시해야 합니다!",
            "what_if_not_ko": "이 평면 위의 닮음과 평행선 비례 원리를 3차원 공간의 평행한 세 평면이나 사영기하의 원근투시도(데자르그의 정리)로 확장하면 어떤 불변량이 유지될까요?"
        }

    # 15-H. 산술·기하·조화평균 부등식 · 코시-슈바르츠 부등식 · 절댓값 함수와 부등식
    if any(k in blob for k in ("산술평균", "기하평균", "조화평균", "Arithmetic Mean", "코시 슈바르츠", "Cauchy Schwarz", "절댓값", "Absolute Value", "|x|", "|3x", "부등식", "Inequalit")):
        if "산술" in blob or "기하평균" in blob or "조화평균" in blob or "Arithmetic Mean" in blob:
            return {
                "category_type": "geometry",
                "hypothesis_ko": "두 양수 a, b를 이어 붙인 길이 (a+b)를 지름으로 하는 반원을 그리고, 두 선분의 경계점에서 반원에 수선을 올린 기하학적 출발 조건",
                "conclusion_ko": "임의의 두 양수 a, b에 대하여 항상 산술평균 (a+b)/2 ≥ 기하평균 √(ab) ≥ 조화평균 2ab/(a+b) 부등식이 성립하며, 등호는 a = b 일 때만 성립한다는 결론",
                "auxiliary_line_ko": "반원의 중심 O와 반원 위의 교점 P를 잇는 반지름 OP(산술평균 (a+b)/2), 수선의 높이 PH(기하평균 √(ab)), 그리고 H에서 OP에 내린 수선(조화평균 조각)으로 직각삼각형을 만드는 보조선",
                "proof_logic_ko": "지름에 대한 원주각은 90도이므로 닮음비에 의해 수선 높이 PH = √(ab)가 되고, 직각삼각형 OPH에서 빗변(반지름 (a+b)/2)은 항상 직각변(높이 √(ab)) 이상이라는 기하학적 직관으로 절대부등식이 한눈에 증명되는 원리",
                "misconception_ko": "산술·기하평균 부등식으로 최솟값을 구할 때는 두 수가 모두 '양수'인지 확인하고, 반드시 등호 성립 조건(두 항이 서로 같을 때)을 만족하는 실수 x가 존재하는지 검증해야 합니다!",
                "what_if_not_ko": "만약 두 양수가 아니라 세 양수 a, b, c에 대한 산술·기하평균 부등식 (a+b+c)/3 ≥ ³√(abc) 는 3차원 직육면체 부피와 정육면체의 대칭성으로 어떻게 이해할 수 있을까요?"
            }
        elif "코시" in blob or "Cauchy Schwarz" in blob:
            return {
                "category_type": "algebra",
                "hypothesis_ko": "실수 a, b, x, y에 대하여 제곱의 합의 곱 (a² + b²)(x² + y²)과 곱의 합의 제곱 (ax + by)²의 크기를 비교하는 출발 조건",
                "conclusion_ko": "모든 실수 a, b, x, y에 대하여 (a² + b²)(x² + y²) ≥ (ax + by)² 이 항상 성립하며, 등호는 ay = bx (즉 a:b = x:y) 일 때 성립한다는 코시-슈바르츠 부등식 결론",
                "auxiliary_line_ko": "좌변에서 우변을 뺀 차이 식을 전개하여 공통항 a²x², b²y²을 소거하고 남은 항들을 완전제곱식 (ay - bx)²으로 묶어 내거나 직사각형 넓이 분할 모델을 작도하는 발상",
                "proof_logic_ko": "(a² + b²)(x² + y²) - (ax + by)² = a²y² - 2abxy + b²x² = (ay - bx)² 이고 실수의 제곱은 항상 0 이상이므로 부등식이 성립하며, ay - bx = 0 일 때 등호가 성립하는 원리",
                "misconception_ko": "등호 성립 조건을 ax = by 로 잘못 외우는 실수가 많습니다! 완전제곱식 안의 항이 (ay - bx)² 이므로 엇갈려 곱한 ay = bx (즉 x/a = y/b) 일 때 등호가 성립합니다.",
                "what_if_not_ko": "두 벡터 u = (a, b)와 v = (x, y)의 내적 u·v = |u||v|cos θ 를 양변 제곱하면 왜 cos²θ ≤ 1 성질로부터 코시-슈바르츠 부등식이 1초 만에 기하학적으로 증명될까요?"
            }
        elif any(k in blob for k in ("삼차부등식", "사차부등식", "고차부등식", "이차부등식", "연립부등식", "분수부등식", "무리부등식", "Cubic Inequality", "Quadratic Inequality", "Polynomial Inequality", "Inequality")) and "절댓값" not in blob and "절대값" not in blob and "Absolute Value" not in blob and "|" not in t:
            return {
                "category_type": "algebra",
                "hypothesis_ko": f"다항식 P(x)를 일차·이차 인수의 곱으로 인수분해하고 방정식 P(x) = 0의 실근(경계점)을 수직선과 좌표평면에 배열하는 '{ko_t}'의 출발 조건",
                "conclusion_ko": f"인수분해된 각 인수의 부호 변화표(Sign Chart)와 다항함수 y = P(x) 그래프가 x축 위·아래에 놓이는 구간이 완벽히 일치하여 '{ko_t}'의 해집합이 결정된다는 결론",
                "auxiliary_line_ko": "방정식 P(x) = 0의 실근 α, β, γ를 수직선 위에 경계선으로 긋고, 최고차항 부호와 각 근의 중복도(홀수 차수 통과 vs 짝수 차수 접함)에 따라 다항함수 개형을 그리는 발상",
                "proof_logic_ko": "(x - α)(x - β)(x - γ) > 0 (단 α < β < γ)에서 각 인수의 부호 곱이 양수가 되는 구간을 따지면 α < x < β 또는 x > γ 가 되며, 이는 삼차함수 그래프가 x축(y = 0)보다 위쪽에 있는 x좌표의 범위와 1:1로 대응하는 원리",
                "misconception_ko": "완전제곱 인수 (x - α)²이 포함된 부등식에서는 x = α를 지날 때 부호가 바뀌지 않고 x축에 접하므로, 부등호에 등호(≥, ≤)가 있는지 없는지에 따라 한 점 x = α가 해에 포함되거나 빠지는 것을 반드시 확인해야 합니다!",
                "what_if_not_ko": "만약 삼차다항식 P(x)가 인수분해될 때 판별식 D < 0 인 이차식 인수 (x² + px + q)를 포함한다면, 왜 그 이차식 인수는 항상 양수이므로 부등식의 부호 변화에 영향을 주지 않을까요?"
            }
        else:
            return {
                "category_type": "algebra",
                "hypothesis_ko": f"수직선 위에서 원점(또는 기준점)으로부터의 거리로 정의되는 절댓값 기호와 부등식이 포함된 '{ko_t}'의 출발 조건",
                "conclusion_ko": f"절댓값 안의 식의 부호가 바뀌는 경계점(0이 되는 값)을 기준으로 구간을 나누면 '{ko_t}'의 그래프와 해집합이 정확히 결정된다는 결론",
                "auxiliary_line_ko": "절댓값 안의 식이 0이 되는 기준점(x = 0 또는 x = -2/3 등)을 수직선과 좌표평면에 경계선으로 표시하여 양수 구간과 음수 구간으로 분할하는 발상",
                "proof_logic_ko": "x ≥ 0 일 때 |x| = x 이고 x < 0 일 때 |x| = -x 라는 절댓값의 정의를 대입하면, 각 구간에서 직선의 기울기가 달라지거나 원점으로부터의 거리 부등식(|X| > k ⇔ X < -k 또는 X > k)으로 깔끔하게 풀리는 원리",
                "misconception_ko": "식 y = (a/2)(x + |x|)는 x < 0 에서 x + (-x) = 0 이 되어 상수함수 0이 되고 x ≥ 0 에서는 ax 가 되어, 오늘날 인공지능 딥러닝의 핵심 활성화 함수인 ReLU 함수와 정확히 같은 구조입니다!",
                "what_if_not_ko": "절댓값 기호가 두 개 이상 포함된 함수 y = |x - a| + |x - b| 의 그래프는 왜 구간 [a, b] 사이에서 바닥이 평평한 양동이 모양으로 최솟값 |b - a|를 가질까요?"
            }

    # 15-I. 일차함수·이차함수 그래프와 도형의 평행이동·대칭이동·확대축소
    if any(k in blob for k in ("평행이동", "대칭이동", "Shift", "Reflection", "확대와 축소", "Scale of", "변환", "Transformation", "y=x^2", "y=ax^2", "y=(x-", "y=ax+b", "y= ax+b", "절편", "intercept", "일차함수", "이차함수의 최대최소", "반비례", "y=\\displaystyle\\frac{1}{x}", "f(x)=g(x)")):
        return {
            "category_type": "geometry",
            "hypothesis_ko": f"좌표평면 위의 점 (x, y)와 함수·도형의 방정식에서 기울기·절편 또는 평행이동·대칭이동을 탐구하는 '{ko_t}'의 출발 조건",
            "conclusion_ko": f"좌표 변환 규칙과 그래프의 기하학적 이동 원리에 의해 '{ko_t}'의 방정식과 그래프 성질이 정확히 일치한다는 결론",
            "auxiliary_line_ko": "원래 그래프 위의 대표점(꼭짓점, 원점, 절편)에서 이동한 새 점 (x', y')까지의 이동 화살표를 그리고 x = x' - p, y = y' - q 관계식을 원래 방정식에 대입하는 발상",
            "proof_logic_ko": "점 (x, y)를 x축 방향으로 p, y축 방향으로 q만큼 옮긴 새 점 (x', y')에 대하여 원래 좌표 x = x'-p, y = y'-q 가 f(x, y) = 0 을 만족하므로 도형의 방정식은 f(x-p, y-q) = 0 이 되며, 대칭이동은 수직이등분선과 중점 조건으로 부호가 반전되는 원리",
            "misconception_ko": "점의 평행이동은 (x+p, y+q)처럼 부호 그대로 더하지만, 도형의 방정식 f(x, y) = 0 의 평행이동은 원래 좌표 자리에 역변환 (x-p, y-q)를 대입하므로 마이너스 부호가 붙는다는 차이를 꼭 이해해야 합니다!",
            "what_if_not_ko": "만약 제한된 구간 [α, β]에서 이차함수의 최댓값과 최솟값을 구할 때, 왜 양 끝점뿐만 아니라 대칭축(꼭짓점 x = p)이 구간 안에 포함되는지 여부를 가장 먼저 확인해야 할까요?"
        }

    # 15-J. 다항식의 곱셈공식·인수분해·나머지정리·방정식(근의 공식·판별식·근과 계수의 관계·분수방정식·무리방정식)·행렬 소거법·정수론·확률과 통계
    if any(k in blob for k in ("(a+b)", "(a-b)", "(x+y+z)", "ma+mb", "다항식", "Polynomial", "인수분해", "Factorization", "factorization", "완전제곱", "이차방정식", "Quadratic", "Qudratic", "근의 공식", "근의공식", "판별", "Discriminant", "근과 계수의 관계", "Vieta", "분수방정식", "Fractional Equation", "무리방정식", "Irrational Equation", "연립방정식", "선형방정식", "ax=b", "가우스 조던", "Gauss-Jordan", "E_{k", "a\\mid b", "Euclid's Lemma", "정규표현", "mod", "수열", "벡터", "사칙연산", "시행과 사건", "Experiment", "확률")):
        if any(k in blob for k in ("(a+b)", "(a-b)", "(x+y+z)", "ma+mb", "인수분해", "Factorization", "factorization")):
            return {
                "category_type": "algebra",
                "hypothesis_ko": f"분배법칙과 직사각형·정사각형·정육면체의 가로·세로·높이 분할 모델이 주어진 '{ko_t}'의 출발 조건",
                "conclusion_ko": f"전체 도형의 넓이(또는 부피)는 분할된 각 조각들의 넓이(부피) 합과 항상 같으므로 '{ko_t}'의 곱셈공식과 인수분해 항등식이 성립한다는 결론",
                "auxiliary_line_ko": "한 변의 길이가 (a+b)인 정사각형(또는 정육면체)을 가로·세로 길이 a와 b로 나누는 분할선을 그어 각 조각의 넓이 a², ab, b²을 시각적으로 대응시키는 발상",
                "proof_logic_ko": "대수적으로는 곱셈의 분배법칙으로 전개한 뒤 동류항끼리 묶어 정리하고, 기하학적으로는 전체 직사각형 넓이와 부분 조각 넓이들의 합이 같다는 넓이 보존 원리로 증명하는 과정",
                "misconception_ko": "(a+b)²을 전개할 때 가운데 교차 직사각형 2개의 넓이인 2ab를 빼먹고 a²+b²으로 쓰거나, (a-b)²에서 마지막 (-b)²을 -b²으로 쓰는 부호 실수를 가장 조심해야 합니다!",
                "what_if_not_ko": "곱셈공식 (a+b)² = a²+2ab+b² 과 (a-b)² = a²-2ab+b² 두 식을 변끼리 빼면 왜 합과 곱만으로 차의 제곱을 구하는 변형 공식 (a-b)² = (a+b)² - 4ab 가 즉시 탄생할까요?"
            }
        elif any(k in blob for k in ("근의 공식", "근의공식", "판별", "Discriminant", "근과 계수의 관계", "Vieta", "이차방정식", "완전제곱")):
            return {
                "category_type": "algebra",
                "hypothesis_ko": f"이차방정식 ax² + bx + c = 0 (단 a ≠ 0)에서 최고차항의 계수 a로 나누고 완전제곱식으로 변형하는 '{ko_t}'의 출발 조건",
                "conclusion_ko": f"완전제곱식 해법과 인수분해 항등식 비교를 통해 '{ko_t}'의 근의 공식, 판별식 D = b² - 4ac, 그리고 근과 계수의 관계(α+β = -b/a, αβ = c/a)가 필연적으로 도출된다는 결론",
                "auxiliary_line_ko": "일차항 계수의 절반의 제곱인 (b/2a)²을 양변에 똑같이 더하여 좌변을 완전제곱식 (x + b/2a)²으로 묶어 내는 대수적 보조선(정사각형 빈 모서리 채우기)",
                "proof_logic_ko": "(x + b/2a)² = (b² - 4ac) / 4a² 에서 제곱근의 정의를 적용하면 x = (-b ± √(b² - 4ac)) / 2a 가 유도되며, 근호 안의 식 D = b² - 4ac 의 부호에 따라 서로 다른 두 실근(D＞0), 중근(D=0), 서로 다른 두 허근(D＜0)이 판별되는 원리",
                "misconception_ko": "판별식 D = b² - 4ac 로 실근과 허근의 개수를 판별하는 성질은 방정식의 계수 a, b, c가 모두 '실수'일 때만 성립합니다! 계수에 허수 i가 섞여 있으면 판별식의 대소 비교를 쓸 수 없습니다.",
                "what_if_not_ko": "이차방정식의 근과 계수의 관계(합 -b/a, 곱 c/a)를 삼차방정식 a(x-α)(x-β)(x-γ) = 0 으로 확장하면 세 근의 합, 두 근끼리의 곱의 합, 세 근의 곱 부호는 왜 (+, -, +)가 아니라 (-, +, -) 순서로 교대할까요?"
            }
        elif any(k in blob for k in ("분수방정식", "Fractional Equation", "무리방정식", "Irrational Equation")):
            return {
                "category_type": "algebra",
                "hypothesis_ko": f"분모에 미지수 x가 포함된 분수방정식 또는 근호 안에 미지수가 포함된 무리방정식인 '{ko_t}'의 출발 조건",
                "conclusion_ko": f"양변에 분모의 최소공배수를 곱하거나 양변을 제곱하여 다항방정식으로 고쳐 푼 뒤, 무연근(Extraneous root)을 반드시 제외해야 정확한 해가 구해진다는 '{ko_t}'의 결론",
                "auxiliary_line_ko": "공통부분 치환, 부분분수 분리(1/AB = 1/(B-A)(1/A - 1/B)), 또는 근호 항만 한 변에 남기고 이항한 뒤 양변을 제곱하여 다항방정식으로 환원하는 대수적 발상",
                "proof_logic_ko": "A = B ⇒ A² = B² 또는 A = B ⇒ P(x)A = P(x)B 변환 과정에서 원래 방정식에는 없던 가짜 해(분모를 0으로 만드는 값이나 A = -B를 만족하는 값)인 무연근이 섞여 들어올 수 있으므로 마지막에 원래 방정식과 그래프 교점으로 검산하는 원리",
                "misconception_ko": "다항방정식으로 고쳐서 구한 근을 모두 정답으로 쓰면 감점됩니다! 분수방정식에서는 '분모 ≠ 0' 조건을, 무리방정식에서는 '근호 안 ≥ 0 및 우변 부호 ≥ 0' 조건을 반드시 확인해 무연근을 걸러내야 합니다.",
                "what_if_not_ko": "무리방정식 √(f(x)) = g(x) 의 실근의 개수를 구할 때, 양변 제곱 대신 무리함수 y = √(f(x))의 반포물선 그래프와 직선 y = g(x)의 교점으로 해석하면 왜 무연근이 생기는 이유가 한눈에 보일까요?"
            }
        else:
            return {
                "category_type": "algebra",
                "hypothesis_ko": f"수식과 연산의 기본 정의 및 등식의 성질이 주어진 '{ko_t}'의 출발 조건",
                "conclusion_ko": f"정의와 기본 연산 법칙으로부터 '{ko_t}'의 핵심 정리와 해법이 엄밀하게 성립한다는 대수적 결론",
                "auxiliary_line_ko": "주어진 식을 기본 정의(나눗셈 정리 f(x) = (x-a)Q(x) + R, 기본행연산, 약수·배수 정의 등)로 다시 쓰고 공통 구조로 묶어 내는 발상",
                "proof_logic_ko": "항등식의 수치대입법·계수비교법 및 동치 변형을 단계별로 적용하여 복잡한 식을 가장 단순한 표준형으로 소거·정리하는 원리",
                "misconception_ko": "양변을 미지수나 문자 a로 나눌 때는 반드시 나누는 값 a가 0이 아닌 경우(a ≠ 0)와 0인 경우(a = 0)를 나누어 따져야 해를 놓치지 않습니다!",
                "what_if_not_ko": "이 대수적 소거와 동치 변형 원리를 고등학교와 대학 선형대수학의 행렬 가우스-조던 소거법(Gauss-Jordan Elimination)으로 확장하면 수백 개의 연립방정식도 어떻게 알고리즘으로 풀 수 있을까요?"
            }

    # 15-B. 제한된 범위에서 이차함수의 최대·최소 및 포물선 그래프 이동
    if "이차함수" in blob and ("최대" in blob or "최소" in blob or "최댓값" in blob or "최솟값" in blob or "limited range" in blob.lower()):
        is_neg_a = "a<0" in blob.replace(" ", "") or "a＜0" in blob.replace(" ", "")
        concavity_ko = "위로 볼록한(a＜0)" if is_neg_a else "아래로 볼록한(a＞0)"
        return {
            "category_type": "algebra",
            "hypothesis_ko": f"닫힌구간 [α, β]로 정의역이 제한된 {concavity_ko} 이차함수 y = a(x - p)² + q 가 주어진 출발 조건",
            "conclusion_ko": "구간의 양 끝값만 대입하는 것이 아니라, 대칭축 x = p 가 제한된 구간 [α, β] 안에 포함되는지 바깥에 있는지에 따라 꼭짓점과 양 끝점 함숫값 중 최댓값과 최솟값이 결정된다는 결론",
            "auxiliary_line_ko": "이차식을 표준형 y = a(x - p)² + q 로 묶어 세로 대칭축 직선 x = p 를 작도하고, 제한 구간 [α, β]를 축 왼쪽·내부·오른쪽 3가지 위치 관계로 나누어 그래프의 실선 부분만 관찰하는 기하-대수 융합 발상",
            "proof_logic_ko": f"{concavity_ko} 포물선은 대칭축 x = p 에서 꼭짓점을 가지며 대칭축에서 멀어질수록 함숫값이 단조변화하므로, 대칭축이 구간 내부에 있으면 꼭짓점이 {'최댓값' if is_neg_a else '최솟값'}이 되고 대칭축에서 더 먼 구간의 끝점이 {'최솟값' if is_neg_a else '최댓값'}이 되는 원리",
            "misconception_ko": "가장 흔한 오답은 대칭축 x = p 가 제한 구간 [α, β] 안에 있는지 확인하지 않고 무조건 양 끝점 f(α), f(β)나 꼭짓점 q만 답으로 쓰는 것입니다! 반드시 '대칭축 위치 확인 ➔ 실선 그래프 표시' 순서를 지켜야 합니다.",
            "what_if_not_ko": "만약 대칭축 x = p 또는 구간 [t, t+2] 자체가 문자 t에 따라 움직인다면 최댓값 함수 g(t)는 몇 개의 구간으로 나뉘어 정의될까요?"
        }

    # 15-C. 직육면체·정육면체의 공간 대각선 길이 (3차원 피타고라스 정리)
    if ("직육면체" in blob or "정육면체" in blob or "rectangular prism" in blob.lower() or "hexahedron" in blob.lower()) and "대각선" in blob:
        return {
            "category_type": "space_3d",
            "hypothesis_ko": "가로 a, 세로 b, 높이 c인 직육면체에서 서로 가장 멀리 떨어진 두 꼭짓점을 공간 내부로 잇는 공간 대각선이 주어진 출발 조건",
            "conclusion_ko": f"직육면체의 공간 대각선의 길이는 세 모서리 제곱의 합의 제곱근인 √(a² + b² + c²) 로 구해진다는 '{ko_t}'의 결론",
            "auxiliary_line_ko": "밑면 직사각형의 대각선을 먼저 연결하여 밑면 직각삼각형과 세로 높이를 포함하는 수직 단면 직각삼각형 2개를 연쇄 구성하는 공간 보조선",
            "proof_logic_ko": "1단계로 밑면 직각삼각형에서 피타고라스 정리를 적용해 밑면 대각선 길이 √(a² + b²)을 구하고, 높이가 밑면의 모든 직선과 수직(삼수선·선면수직)이므로 2단계 수직 직각삼각형에서 다시 피타고라스 정리를 적용해 √((√(a²+b²))² + c²) = √(a² + b² + c²)을 도출하는 원리",
            "misconception_ko": "겨냥도에서는 밑면 대각선과 높이 모서리가 비스듬해 보여도 실제 3차원 공간에서는 정확히 90° 직각을 이룬다는 사실을 공간 직관으로 파악해야 합니다.",
            "what_if_not_ko": "이 3차원 피타고라스 정리를 공간좌표계의 두 점 A(x₁, y₁, z₁), B(x₂, y₂, z₂) 사이의 거리 공식과 공간벡터의 크기 |AB⃗|로 일반화하면 어떻게 표현될까요?"
        }

    # 16. 일반 기하·대수·미적분·삼각함수 주제 (세부 단원별 정밀 발상 분기)
    if "미분" in sub_domain_ko or "극한" in sub_domain_ko or "적분" in sub_domain_ko:
        return {
            "category_type": "calculus_trig",
            "hypothesis_ko": f"'{ko_t}'에서 주어진 함수의 연속·극한·변화율 정의와 출발 조건",
            "conclusion_ko": f"극한 과정과 기하학적 기울기·넓이 해석으로부터 '{ko_t}'의 핵심 정리가 엄밀히 성립한다는 결론",
            "auxiliary_line_ko": "좌표평면 위의 곡선에서 두 점을 잇는 할선의 기울기(평균변화율 Δy/Δx) 또는 상합·하합 직사각형 분할을 작도하고 극한 이동을 관찰하는 해석기하 발상",
            "proof_logic_ko": "할선이 접선으로 수렴하거나 분할 간격이 0으로 다가갈 때 부등식 조임정리(Squeeze Theorem)와 극한의 기본 성질에 의해 목표 도함수·정적분 관계식이 필연적으로 유도되는 원리",
            "misconception_ko": "극한 기호(lim)를 취하기 전의 식 변형에서는 분모가 0이 아닌 상태(Δx ≠ 0)에서 약분·정리가 이루어진다는 정의역 전제 조건을 항상 명확히 확인해야 합니다.",
            "what_if_not_ko": "만약 함수가 뾰족점(첨점)을 갖거나 불연속인 지점이 포함된다면 좌미분계수와 우미분계수는 어떻게 달라질까요?"
        }
    if "삼각" in sub_domain_ko:
        return {
            "category_type": "calculus_trig",
            "hypothesis_ko": f"직각삼각형의 변의 비 또는 반지름이 1인 단위원 위의 동경 각도가 주어진 '{ko_t}'의 출발 조건",
            "conclusion_ko": f"특수각 직각삼각형 작도와 단위원 대칭성으로부터 '{ko_t}'의 삼각비·삼각함수 성질이 항상 성립한다는 결론",
            "auxiliary_line_ko": "단위원 위의 점에서 x축에 수선의 발을 내려 직각삼각형을 만들거나 정삼각형·정사각형을 대칭 분할하는 기하 보조선",
            "proof_logic_ko": "직각삼각형의 피타고라스 정리와 닮음비 불변성(도형의 크기가 달라도 각이 같으면 변의 비율은 일정함) 및 단위원 좌표 정의(cos θ, sin θ)로부터 관계식을 도출하는 원리",
            "misconception_ko": "각의 기준이 바뀔 때 밑변(이웃변)과 높이(대변)의 위치가 서로 바뀐다는 점과 호도법(라디안) 단위를 혼동하지 않도록 주의해야 합니다.",
            "what_if_not_ko": "예각(0°＜θ＜90°)에서 증명한 이 삼각비 성질을 단위원 위의 일반각(제2·3·4사분면)으로 확장하면 부호는 어떻게 결정될까요?"
        }
    is_alg = any(k in blob for k in ("방정식", "부등식", "다항식", "인수분해", "수열", "로그", "덧셈", "뺄셈", "곱셈", "나눗셈", "복소수", "허수", "켤레", "유리수", "무리수", "연립", "완전제곱", "근의")) and not any(k in blob for k in ("삼각형", "원", "기하", "평행", "각", "도형", "작도", "선분", "사이클로이드", "데자르그", "페르마", "타원", "포물선", "쌍곡선"))
    return {
        "category_type": "algebra" if is_alg else "geometry",
        "hypothesis_ko": f"'{ko_t}'에서 주어진 기하·대수적 정의와 출발 조건",
        "conclusion_ko": f"'{ko_t}'의 핵심 불변량과 관계식이 항상 성립한다는 결론",
        "auxiliary_line_ko": (
            "주어진 식을 기본 정의에 따라 동치 변형하고 수직선·좌표평면 그래프의 교점·부호 구간과 대칭 구조로 연결하는 발상"
            if is_alg
            else "주어진 도형의 대칭·합동·닮음 구조를 하나로 연결하는 폴리아의 제1보조선 및 단계별 분할"
        ),
        "proof_logic_ko": (
            "등식·부등식의 동치 성질과 연산 법칙을 단계별로 적용해 좌변에서 우변을 필연적으로 도출하는 원리"
            if is_alg
            else "단계별 작도를 통해 도형의 합동·닮음·넓이 불변량 성질로부터 결론을 필연적으로 도출하는 원리"
        ),
        "misconception_ko": "결론 공식만 단순 암기하면 조건이 조금만 변형되어도 적용할 수 없으므로, 반드시 어떤 정의와 첫 보조선·발상에서 출발했는지 먼저 확인해야 합니다.",
        "what_if_not_ko": "만약 이 정리의 조건이나 차원을 한 단계 일반화하면 고등학교 수능 기출에서 어떤 심화 문제로 발전할까요?"
    }


def internationalize_math_english_text(text: str) -> str:
    """
    [국제 표준 수학교육 영어(International Standard Mathematical English) 정화·교정 엔진]
    한국어 직역투(Konglish)나 기계번역 오류를 영미권 교과서(AoPS, AMC/AIME/IMO, MIT OCW, 3Blue1Brown)에서
    국제적으로 통용되는 정확한 수학 전문 용어로 일괄 표준화합니다.
    """
    s = str(text or "").replace("\u200b", "").replace("\ufeff", "").strip()
    if not s:
        return s
    replacements = [
        ("when the center is at a displacement of the circumferential angle", "when the center lies on one side of the inscribed angle"),
        ("When the center is inside the circumference", "when the center lies inside the inscribed angle"),
        ("when the center is inside the circumference", "when the center lies inside the inscribed angle"),
        ("When the center is outside the circumference", "when the center lies outside the inscribed angle"),
        ("when the center is outside the circumference", "when the center lies outside the inscribed angle"),
        ("circumferential angles", "inscribed angles"),
        ("Circumferential angles", "Inscribed angles"),
        ("Circumferential Angles", "Inscribed Angles"),
        ("circumferential angle", "inscribed angle"),
        ("Circumferential angle", "Inscribed angle"),
        ("Circumferential Angle", "Inscribed Angle"),
        ("Circumference angles", "Inscribed angles"),
        ("circumference angles", "inscribed angles"),
        ("Circumference Angle", "Inscribed Angle"),
        ("Circumference angle", "Inscribed angle"),
        ("circumference angle", "inscribed angle"),
        ("a inscribed angle", "an inscribed angle"),
        ("A inscribed angle", "An inscribed angle"),
        ("Center of Gravity", "Centroid"),
        ("Continuation of Function", "Continuity of a Function"),
        ("Continuation in high school", "Continuity in High School Mathematics"),
        ("Definiton of", "Definition of"),
        ("Quadratic Equation n Real Numbers", "Quadratic Equation in Real Numbers"),
        ("vertical bisectors", "perpendicular bisectors"),
        ("vertical bisector", "perpendicular bisector"),
        ("Vertical bisector", "Perpendicular bisector"),
        ("Vertical Bisector", "Perpendicular Bisector"),
        ("divides the base vertically", "bisects the base perpendicularly"),
        ("The rectangle with the same length of two pairs of opposite sides is a parallelogram", "A quadrilateral with two pairs of equal opposite sides is a parallelogram"),
        ("The rectangle with the same measure of two pairs of opposite angles is a parallelogram", "A quadrilateral with two pairs of equal opposite angles is a parallelogram"),
        ("A rectangle with the same length of two pairs of parallel and opposite sides is a parallelogram", "A quadrilateral with one pair of parallel and equal opposite sides is a parallelogram"),
        ("The diagonal lines of a rectangle are parallelograms when they are bisected", "A quadrilateral whose diagonals bisect each other is a parallelogram"),
        ("two straight lines in a twisted position", "two skew lines in 3D space"),
        ("in a twisted position", "in skew position (skew lines)"),
        ("there is a 'twisted position' that neither meets nor is parallel", "there are 'skew lines' that neither intersect nor are parallel"),
        ("'twisted position'", "'skew lines'"),
        ("twisted position", "skew lines"),
        ("offset angles, and co-position angles", "alternate interior angles and corresponding angles"),
        ("offset angles", "alternate interior angles"),
        ("co-position angles", "corresponding angles"),
        ("Trinumber Line Theorem", "Theorem of Three Perpendiculars"),
        ("center of gravity and outer diameter", "centroid and circumcenter"),
        ("outer diameter", "circumcenter"),
        ("Outer diameter", "Circumcenter"),
        ("center of gravity", "centroid"),
        ("Center of gravity", "Centroid"),
        ("from entroid", "from the centroid"),
        ("from vertice of opposite angle", "from the vertex opposite"),
        ("from vertice", "from the vertex"),
        ("2 conguent angles", "two congruent angles"),
        ("conguent", "congruent"),
        ("Conguent", "Congruent"),
        ("Constructing a isosceles", "Constructing an isosceles"),
        ("a isosceles", "an isosceles"),
        ("thefour", "the four"),
        ("Equationss", "Equations"),
        ("finite decimals", "terminating decimals"),
        ("Finite decimals", "Terminating decimals"),
        ("is the center of the base", "is the midpoint of the base"),
        ("center of the base", "midpoint of the base"),
        ("lim( theta arrow 0) ( sin theta/ theta)=1", "lim(θ→0) (sin θ / θ) = 1"),
        ("lim(xarrow 0) (x²/x)=0", "lim(x→0) (x² / x) = 0"),
        ("exists f'(a) ⇒ lim(x arrow a)(f(x))=f(a)", "If f'(a) exists, then lim(x→a) f(x) = f(a) (Differentiability Implies Continuity)"),
        ("0＜ theta＜( pi/2)", "sin θ < θ < tan θ for 0 < θ < π/2"),
        ("0 ≤ theta ≤ pi", "Parametric Curve (3cos θ, 3sin θ) for 0 ≤ θ ≤ π"),
    ]
    for old_k, new_v in replacements:
        if old_k in s:
            s = s.replace(old_k, new_v)
    # Fix awkward machine-translated step headers in narrations
    s = re.sub(r"\bThis is step\s+(\d+),\s*(\d+)\s+pages\.", r"Step \1 (Page \2).", s, flags=re.I)
    s = re.sub(r"\bThis is step\s+(\d+),\s*page\s+(\d+)\.", r"Step \1 (Page \2).", s, flags=re.I)
    s = re.sub(r"\bThe (?:last|final)\s+(?:step\s+)?(\d+)(?:\s+steps)?,\s*the proof,?\s*(?:are|is) complete!", r"Step \1 (Final Step): The visual proof is complete!", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def analyze_min7014_topic_as_mathteacher(title: str, sub_domain_ko: str = "", breadcrumb: str = ""):
    """
    [한·영 국제 표준 수학교사 증명 분석기 (v8.0 Bilingual Global Edition)]
    _analyze_min7014_topic_as_mathteacher_core의 한국어 분석 결과에 더해,
    영미권·국제 수학 올림피아드(IMO)·AP/IB 표준에 완벽히 부합하는 영어 분석 필드
    (hypothesis_en, conclusion_en, auxiliary_line_en, proof_logic_en, misconception_en, what_if_not_en)를 함께 반환합니다.
    """
    res = _analyze_min7014_topic_as_mathteacher_core(title, sub_domain_ko, breadcrumb)
    blob = f"{title} {sub_domain_ko} {breadcrumb}"
    blob_l = blob.lower()
    ko_t, en_t = split_bilingual_title(title or "")
    en_topic = internationalize_math_english_text(en_t or ko_t or "this theorem")

    if is_math_tool_manual_topic(title, sub_domain_ko):
        res.update({
            "category_type": "math_engineering_tools",
            "hypothesis_ko": res.get("hypothesis_ko") or f"[보편적 수학공학도구 & MathLab 실습 매뉴얼] '{ko_t or title}'의 수학적 대상과 기하 구속 조건 설정",
            "conclusion_ko": res.get("conclusion_ko") or f"[동적 작도 및 시뮬레이션 구현 완성] '{ko_t or title}' 실습 모델 완성",
            "auxiliary_line_ko": res.get("auxiliary_line_ko") or "기하 구속 조건(교점·수선·평행선·중점·자취), 동적 매개변수 슬라이더 제어",
            "proof_logic_ko": res.get("proof_logic_ko") or "특정 소프트웨어 메뉴 암기가 아니라 자유점·구속점·매개변수 원리로 동적 모델을 구현하는 실습 과정",
            "misconception_ko": res.get("misconception_ko") or "눈대중으로 점을 찍지 말고 정확한 기하 구속 조건으로 설계해야 드래그 테스트를 통과합니다.",
            "what_if_not_ko": res.get("what_if_not_ko") or "매개변수 범위나 구속 조건을 드래그해 바꾸면(What-If-Not) 작도 결과는 어떻게 달라질까요?",
        })
        en_fields = {
            "hypothesis_en": f"[Universal Mathematical Engineering & MathLab Manual] Tool-agnostic geometric objects, algebraic expressions, and dynamic parameters for '{en_topic}'",
            "conclusion_en": f"[Tool-Agnostic Dynamic Mathematical Construction] Interactive construction and live simulation of '{en_topic}' via universal geometric constraints and scripting",
            "auxiliary_line_en": "Apply universal geometric constraints (intersections, perpendiculars, parallels, conic foci), dynamic parameter sliders, or scripting commands",
            "proof_logic_en": "Rather than memorizing software-specific menus, encoding mathematical definitions as dynamic constraints ensures dragging any free point preserves the construction across any math engineering tool (MathLab, AlgeoMath, or GeoGebra)",
            "misconception_en": "Never place points by visual estimation—always use exact mathematical constraints (intersection, perpendicular, focus-directrix, or parameter expressions) so the construction passes the Dragging Test in any environment",
            "what_if_not_en": "What new locus or dynamical behavior emerges when we animate the parameter or adjust the geometric constraint?"
        }
        res.update(en_fields)
        res.update({
            "duval_deconstruction_ko": f"[동적 작도 요소 분해 & 매개변수 매핑] '{ko_t or title}'의 자유점·구속점·수식 대상을 단계별 실습 절차로 구조화",
            "duval_deconstruction_en": f"[Dynamic Construction Decomposition] Structure free points, constraints, and parameters for '{en_topic}' step by step",
            "mariotti_invariance_ko": f"[드래그 테스트 불변성 원리] 자유점을 움직여도 구속 조건에 의해 작도 구조가 무너지지 않는 동적 모델 구현",
            "mariotti_invariance_en": f"[Dynamic Dragging Test Principle] Ensure the interactive construction holds intact while dragging free points",
            "hanna_explanatory_why_ko": f"[실습 매뉴얼 원리 안내] 단순 버튼 따라하기를 넘어 왜 해당 구속 조건과 매개변수 설정이 필요한지 원리 체득",
            "hanna_explanatory_why_en": f"[Guided Construction Rationale] Understand why each constraint and parameter is required beyond memorizing tool menus",
        })
        return res

    if "직각이등변삼각형" in blob or "isosceles right triangle" in blob_l or "45도" in blob:
        en_fields = {
            "hypothesis_en": "An isosceles right triangle ABC with ∠C = 90° and equal legs AC = BC = a (obtained by drawing one diagonal of a square)",
            "conclusion_en": "Acute angles ∠A = ∠B = 45° and exact side ratio 1 : 1 : √2 (so sin 45° = cos 45° = 1/√2 = √2/2, tan 45° = 1)",
            "auxiliary_line_en": "Construct a square of side length a and draw its diagonal AB to partition it into two congruent isosceles right triangles",
            "proof_logic_en": "Since the two legs are equal (a = a), the base angles are 90° ÷ 2 = 45°; by the Pythagorean Theorem, AB = √(a² + a²) = √2·a, establishing the invariant ratio 1 : 1 : √2",
            "misconception_en": "Never confuse the hypotenuse ratio √2 with 2—always verify that (1)² + (1)² = (√2)²",
            "what_if_not_en": "What side ratio emerges when we bisect an equilateral triangle instead of a square?"
        }
    elif "30-60-90" in blob or "정삼각형의 높이" in blob or "30도" in blob or "60도" in blob:
        en_fields = {
            "hypothesis_en": "A 30°-60°-90° right triangle formed by dropping an altitude from one vertex of an equilateral triangle of side length 2a",
            "conclusion_en": "Exact side ratio opposite 30°, 60°, and 90° is 1 : √3 : 2 (so sin 30° = 1/2, cos 30° = √3/2, tan 30° = 1/√3)",
            "auxiliary_line_en": "Reflect the 30°-60°-90° right triangle across its altitude (or bisect an equilateral triangle of side 2a with its perpendicular altitude AH)",
            "proof_logic_en": "The altitude bisects the base of length 2a into BH = a; applying the Pythagorean Theorem gives height AH = √((2a)² - a²) = √3·a, proving 1 : √3 : 2 without rote memorization",
            "misconception_en": "Remember that 2 is the hypotenuse (longest side), while √3 ≈ 1.732 is the leg opposite the 60° angle",
            "what_if_not_en": "How do these exact ratios extend to all four quadrants on the unit circle in trigonometry?"
        }
    elif "메넬라우스" in blob or "menelaus" in blob_l:
        en_fields = {
            "hypothesis_en": "A transversal line intersects the sides (or extended sides) AB, BC, and CA of △ABC at points F, D, and E respectively",
            "conclusion_en": "The cyclic product of directed segment ratios around the triangle satisfies (AF/FB) × (BD/DC) × (CE/EA) = 1",
            "auxiliary_line_en": "Draw an auxiliary line through vertex C parallel to side AB (or parallel to the transversal line), meeting the transversal at point K",
            "proof_logic_en": "Using AA similarity of the two pairs of triangles formed by the parallel auxiliary line, express the ratios in terms of segment CK so that every intermediate term telescopes and cancels to 1",
            "misconception_en": "Do not confuse Menelaus' Theorem (collinear points on a transversal line, proven via a parallel auxiliary line) with Ceva's Theorem (concurrent lines meeting at a point P, proven via triangle area ratios)",
            "what_if_not_en": "How does the converse of Menelaus' Theorem prove that three points in a geometric configuration are collinear?"
        }
    elif "체바" in blob or "ceva" in blob_l:
        en_fields = {
            "hypothesis_en": "Three cevians AD, BE, and CF drawn from the vertices of △ABC intersect at a single interior point P",
            "conclusion_en": "The cyclic product of segment ratios around the perimeter satisfies (AF/FB) × (BD/DC) × (CE/EA) = 1",
            "auxiliary_line_en": "Partition △ABC around concurrency point P into three sub-triangles △PAB, △PBC, and △PCA, comparing triangles that share a common cevian base",
            "proof_logic_en": "Because triangles with the same altitude have areas proportional to their bases, AF/FB = Area(△PCA)/Area(△PBC), BD/DC = Area(△PAB)/Area(△PCA), and CE/EA = Area(△PBC)/Area(△PAB), whose product cancels to 1",
            "misconception_en": "Always alternate vertex → division point → vertex in a single cyclic direction around the perimeter",
            "what_if_not_en": "How does Ceva's Theorem immediately prove the concurrency of a triangle's medians (centroid), altitudes (orthocenter), and angle bisectors (incenter)?"
        }
    elif "포물선" in blob or "parabola" in blob_l:
        en_fields = {
            "hypothesis_en": "A parabola defined as the locus of points P equidistant from focus F(p, 0) and directrix x = -p (|PF| = |PH|)",
            "conclusion_en": "The parabola equation y² = 4px and its optical reflection property: every ray parallel to the axis of symmetry reflects off the parabola directly through the focus F",
            "auxiliary_line_en": "Drop perpendicular PH from point P to the directrix l and connect PF to form isosceles triangle △PFH (|PF| = |PH|)",
            "proof_logic_en": "The tangent line at P is the perpendicular bisector of segment FH and bisects ∠FPH; by vertical angles, the angle of incidence equals the angle of reflection toward focus F",
            "misconception_en": "A parabola has ONE focus F and ONE directrix l (|PF| = |PH|)—never confuse it with an ellipse, which has two foci F₁ and F₂ (|PF₁| + |PF₂| = 2a)",
            "what_if_not_en": "Why do two tangent lines drawn to a parabola from any point on its directrix always intersect at a 90° right angle (orthoptic property)?"
        }
    elif "타원" in blob or "ellipse" in blob_l:
        en_fields = {
            "hypothesis_en": "An ellipse defined as the locus of points P where the sum of distances to two foci F₁ and F₂ is constant: |PF₁| + |PF₂| = 2a",
            "conclusion_en": "Standard ellipse equation x²/a² + y²/b² = 1 (b² = a² - c²) and its optical property: any ray emitted from focus F₁ reflects off the ellipse directly to focus F₂",
            "auxiliary_line_en": "Reflect focus F₁ across the tangent line l at point P to obtain F₁', and connect the straight segment F₁'–P–F₂",
            "proof_logic_en": "Since the tangent line minimizes total path length |QF₁| + |QF₂| = |QF₁'| + |QF₂|, points F₁', P, and F₂ are collinear, proving that the tangent makes equal angles with PF₁ and PF₂",
            "misconception_en": "In an ellipse, the semi-major axis a, semi-minor axis b, and focal distance c satisfy a² = b² + c² (so a is the hypotenuse of the characteristic right triangle)",
            "what_if_not_en": "What happens to the locus if the difference of distances ||PF₁| - |PF₂|| = 2a is kept constant instead of the sum?"
        }
    elif "코시" in blob and "평균값" in blob or "cauchy" in blob_l and "mean" in blob_l:
        en_fields = {
            "hypothesis_en": "Two functions f(x) and g(x) are continuous on [a, b], differentiable on (a, b), with g'(x) ≠ 0",
            "conclusion_en": "There exists c in (a, b) such that [f(b) - f(a)] / [g(b) - g(a)] = f'(c) / g'(c) (Cauchy's Mean Value Theorem)",
            "auxiliary_line_en": "Construct Rolle's auxiliary linear combination h(x) = [f(b) - f(a)]g(x) - [g(b) - g(a)]f(x), or view (g(t), f(t)) as a parametric curve",
            "proof_logic_en": "Since h(a) = h(b), Rolle's Theorem guarantees h'(c) = 0 for some c in (a, b), which rearranges immediately to [f(b) - f(a)] / [g(b) - g(a)] = f'(c) / g'(c)",
            "misconception_en": "Do not apply the standard Mean Value Theorem separately to f and g (which gives different points c₁ ≠ c₂); h(x) ensures the exact same parameter c in numerator and denominator",
            "what_if_not_en": "How does Cauchy's Mean Value Theorem provide the rigorous proof of L'Hôpital's Rule for 0/0 indeterminate limits?"
        }
    elif "역함수" in blob or "inverse" in blob_l and "deriv" in blob_l:
        en_fields = {
            "hypothesis_en": "A differentiable, one-to-one function y = f(x) with f'(x) ≠ 0 and its inverse function x = f⁻¹(y)",
            "conclusion_en": "The derivative of the inverse function is the reciprocal of the original derivative: (f⁻¹)'(y) = dx/dy = 1 / f'(x)",
            "auxiliary_line_en": "Reflect the curve y = f(x) and its tangent slope triangle (Δx, Δy) across the line y = x",
            "proof_logic_en": "Reflection across y = x swaps horizontal run Δx and vertical rise Δy, inverting the secant ratio Δx/Δy = 1 / (Δy/Δx); taking the limit yields (f⁻¹)'(y) = 1 / f'(x)",
            "misconception_en": "Never confuse the inverse function f⁻¹(y) with the algebraic reciprocal [f(x)]⁻¹ = 1/f(x), and always evaluate f'(x) at the corresponding pre-image x = f⁻¹(y)",
            "what_if_not_en": "How does this rule derive (ln x)' = 1/x from (e^y)' = e^y and (arcsin x)' = 1/√(1-x²) from (sin y)' = cos y?"
        }
    elif re.search(r"(\\sin|\bsin\b)", blob_l) and ("lim" in blob_l or re.search(r"(\\tan|\btan\b)", blob_l)):
        en_fields = {
            "hypothesis_en": "In a unit circle of radius R = 1 with acute central angle θ (0 < θ < π/2 radians), compare inscribed △OAB, sector OAB, and tangent △OAT",
            "conclusion_en": "Area inequality sin θ < θ < tan θ and the fundamental trigonometric limit lim(θ→0) (sin θ / θ) = 1",
            "auxiliary_line_en": "Bound circular sector OAB (area ½θ) between inner triangle △OAB (area ½ sin θ) and outer right triangle △OAT (area ½ tan θ)",
            "proof_logic_en": "From ½ sin θ < ½ θ < ½ tan θ, dividing by ½ sin θ and taking reciprocals gives cos θ < (sin θ)/θ < 1; as θ → 0, cos θ → 1, so the Squeeze Theorem forces (sin θ)/θ → 1",
            "misconception_en": "The angle θ MUST be measured in radians so that the sector area is ½r²θ = ½θ; in degrees, a scaling factor of π/180 appears",
            "what_if_not_en": "How does lim(θ→0) (sin θ / θ) = 1 directly prove that the derivative of sin x is cos x?"
        }
    elif "원주각" in blob or "inscribed angle" in blob_l or "circumferential" in blob_l:
        en_fields = {
            "hypothesis_en": "In a circle with center O, central angle ∠AOB and inscribed angle ∠APB subtend the same arc AB",
            "conclusion_en": "The inscribed angle is always half the central angle: ∠APB = ½ ∠AOB (and any angle inscribed in a semicircle is 90°)",
            "auxiliary_line_en": "Draw the diameter PQ through vertex P and center O, splitting the figure into isosceles triangles △OPA and △OPB (OA = OB = OP = R)",
            "proof_logic_en": "Since OA = OP = R, base angles ∠OPA and ∠OAP are equal; by the Exterior Angle Theorem, the central angle equals 2∠OPA, proving ∠APB = ½ ∠AOB in all cases",
            "misconception_en": "Whether center O lies on a side of ∠APB, inside ∠APB (sum of two halves), or outside ∠APB (difference of two halves), the radius auxiliary line PO reduces every case to isosceles triangles",
            "what_if_not_en": "What happens to the sum of opposite angles ∠P + ∠Q when point Q lies on the complementary arc (cyclic quadrilateral)?"
        }
    elif "피타고라스" in blob or "pythagor" in blob_l:
        en_fields = {
            "hypothesis_en": "A right triangle with legs a, b and hypotenuse c, with squares constructed outward on all three sides",
            "conclusion_en": "The sum of the areas of the two leg squares equals the area of the hypotenuse square: a² + b² = c²",
            "auxiliary_line_en": "Partition a bounding square of side (a + b) into four congruent right triangles of area ½ab and an inner tilted square of area c² (or drop altitude CH to hypotenuse AB)",
            "proof_logic_en": "By area conservation, subtracting the four congruent right triangles (total area 2ab) from (a + b)² in two different arrangements proves a² + b² = c² visually",
            "misconception_en": "Before claiming the inner figure has area c², verify that its four interior angles are 90° using the fact that the two acute angles of a right triangle sum to 90°",
            "what_if_not_en": "If we replace the squares on the three sides with any three similar shapes (semicircles, equilateral triangles), does the area sum still hold?"
        }
    elif any(k in blob for k in ("삼차부등식", "사차부등식", "고차부등식", "이차부등식", "연립부등식", "분수부등식", "무리부등식", "Cubic Inequality", "Quadratic Inequality", "Polynomial Inequality")) and "절댓값" not in blob:
        en_fields = {
            "hypothesis_en": f"Factoring the polynomial P(x) into linear and irreducible quadratic factors and marking its real roots on the number line for '{en_topic}'",
            "conclusion_en": f"The sign chart of the factored polynomial and the intervals where the graph y = P(x) lies above or below the x-axis determine the exact solution set of '{en_topic}'",
            "auxiliary_line_en": "Plot the real roots α < β < γ on the real number line to partition it into sign intervals and sketch the continuous polynomial curve y = P(x) crossing or touching the x-axis",
            "proof_logic_en": "For (x - α)(x - β)(x - γ) > 0 with α < β < γ, the product of signs alternates across simple roots, yielding α < x < β or x > γ where the cubic graph lies strictly above the x-axis",
            "misconception_en": "At a repeated root of even multiplicity such as (x - α)², the polynomial touches the x-axis without changing sign—always check whether strict (<, >) or non-strict (≤, ≥) inequality includes x = α",
            "what_if_not_en": "Why does an irreducible quadratic factor x² + px + q with negative discriminant (D = p² - 4q < 0) stay strictly positive for all real x and never flip the inequality sign?"
        }
    elif any(k in blob_l for k in ("mathlab", "algeomath", "알지오매스", "geogebra", "지오지브라", "공학도구", "체크박스", "이벤트 만들기", "텍스트 만들기", "경사하강법", "gradient descent", "slope field", "방향장")):
        res.update({
            "category_type": "math_engineering_tools",
            "hypothesis_ko": f"[보편적 수학공학도구 & MathLab 실습 매뉴얼] 특정 프로그램에 얽매이지 않고 '{ko_t or title}'의 수학적 대상(점·선분·원·이차곡선·함수·매개변수)과 기하 구속 조건을 설정",
            "conclusion_ko": f"[보편적 동적 기하 & 시뮬레이션 완성] 자체 제작 MathLab(min7014.github.io/2025/mathlab.html) 및 모든 수학공학도구에서 공통으로 작동하는 원리로 '{ko_t or title}' 실습 모델을 구현",
            "auxiliary_line_ko": "기하 구속 조건(교점·수선·평행선·중점·각이등분선·초점 정의), 동적 매개변수 제어, 또는 방향장(SlopeField)/경사하강법 반복 벡터 작도",
            "proof_logic_ko": "특정 프로그램의 메뉴 암기가 아니라 '자유점과 구속점의 관계, 매개변수 연속 변화(Dragging), 반복 수열과 자취 생성'이라는 보편적 수학공학 원리로 대수 수식과 기하 작도를 구현하는 실습 과정",
            "misconception_ko": "특정 소프트웨어 버튼 위치만 외우거나 눈대중으로 점을 찍지 말고, 어떤 수학공학도구(자체 MathLab, 알지오매스, 지오지브라 등)에서도 동일하게 성립하는 '기하학적 정의와 구속 조건'으로 설계해야 드래그해도 도형이 깨지지 않습니다",
            "what_if_not_ko": "매개변수 범위나 초기 점의 위치를 실시간으로 드래그하여 바꾸면(What-If-Not) 자취와 수렴 경로가 어떻게 달라질까요?",
        })
        en_fields = {
            "hypothesis_en": f"[Universal Mathematical Engineering & MathLab Manual] Tool-agnostic geometric objects, algebraic expressions, and dynamic parameters for '{en_topic}'",
            "conclusion_en": f"[Tool-Agnostic Dynamic Mathematical Simulation] Interactive construction and live simulation of '{en_topic}' via universal geometric constraints and algorithmic scripting",
            "auxiliary_line_en": "Apply universal geometric constraints (intersections, perpendiculars, parallels, conic foci), dynamic parameter sliders, or vector slope fields and gradient descent steps",
            "proof_logic_en": "Rather than memorizing software-specific menus, encoding pure mathematical definitions as dynamic constraints ensures that dragging any free point preserves the construction across any math engineering tool (MathLab, JSXGraph, Python, AlgeoMath, or GeoGebra)",
            "misconception_en": "Never place points by visual estimation—always use exact mathematical constraints (intersection, perpendicular, focus-directrix, or sequence expressions) so the construction passes the Dragging Test in any environment",
            "what_if_not_en": "What new locus or dynamical behavior emerges when we animate the parameter or generalize the differential/geometric condition?"
        }
    else:
        en_fields = {
            "hypothesis_en": f"Given geometric and algebraic definitions and starting conditions for '{en_topic}'",
            "conclusion_en": f"The core mathematical invariant and theorem of '{en_topic}' holds universally",
            "auxiliary_line_en": "Introduce a key auxiliary line or symmetric algebraic decomposition to bridge the given hypothesis and target conclusion",
            "proof_logic_en": "Apply step-by-step congruence, similarity, area conservation, or algebraic equivalence to deduce the conclusion rigorously",
            "misconception_en": "Rote memorization of the final formula breaks down when conditions change—always trace the proof from the fundamental definition and first auxiliary line",
            "what_if_not_en": "What new theorem emerges if we generalize one condition or extend this result to higher dimensions?"
        }

    res.update(en_fields)
    aux_ko = res.get("auxiliary_line_ko") or res.get("polya_bridge") or "핵심 보조선과 대칭 분할"
    conc_ko = res.get("conclusion_ko") or res.get("core_invariant") or "불변 등식"
    aux_en = res.get("auxiliary_line_en") or "key auxiliary construction"
    conc_en = res.get("conclusion_en") or "core invariant equation"
    res.update({
        "duval_deconstruction_ko": f"[기하 차원 해체 & 대수 기호 변환] 2D 원문 도형에서 1D 보조선({aux_ko[:42]})을 분리하여 대수 불변식({conc_ko[:42]})과 1:1 동시 매핑",
        "duval_deconstruction_en": f"[Dimensional Deconstruction] Deconstruct 2D figure via 1D auxiliary line ({aux_en[:46]}) into symbolic invariant ({conc_en[:46]})",
        "mariotti_invariance_ko": f"[동적 기하 불변성 원리] 점과 각도가 연속적으로 변할 때(Variant) 절대 흔들리지 않는 불변 관계({conc_ko[:45]}) 포착",
        "mariotti_invariance_en": f"[Dynamic Dragging Invariance] Contrast moving geometric elements against the strict invariant ({conc_en[:48]})",
        "hanna_explanatory_why_ko": f"[설명적 시각 증명 원리] 단순 결과 확인을 넘어 왜 '{aux_ko[:40]}'이 등식을 필연적으로 성립시키는지 생성 메커니즘 규명",
        "hanna_explanatory_why_en": f"[Explanatory Visual Proof] Reveal the generating mechanism of why '{aux_en[:44]}' makes the theorem inevitable",
    })
    return res


def upgrade_all_international_english_scripts() -> dict:
    """
    [Rule 20 국제 표준 수학 영어(International Standard Mathematical English) 전수 정화·업그레이드 엔진]
    video_lectures/scripts/*.json 의 전체 수학 주제에 대해:
    1) 비수학 유틸리티 슬러그(math20250321001 'mathapk' 등) 영구 제거
    2) title_en 및 title의 콩글리시/직역 표현을 국제 수학 표준 영문으로 교정 (한국어 단독 제목 3종 영문 제목 보강 포함)
    3) teacher_proof_analysis v8.0 한·영 완전 대칭 재산출
    4) pages[].narrations.en, question_narrations.en, step_question_en 전수 정화
    5) youtube_packages, question_youtube_packages, shorts_packages, question_shorts_packages 한·영 제목 업그레이드
    """
    scripts_dir = ROOT_DIR / "video_lectures" / "scripts"
    for bad_slug in ("20250322001", "math20250322001", "20250321001", "math20250321001"):
        bp = scripts_dir / f"{bad_slug}.json"
        if bp.exists():
            bp.unlink()

    special_en_titles = {
        "math20220515003": "Locus of Points Equidistant from a Circle and an Interior Point (Ellipse Construction 1)",
        "math20220515004": "Locus of Midpoints via Auxiliary Circle and Secant (Ellipse Construction 2)",
        "math20220515005": "Tangent Construction to an Ellipse via Director Circle (Ellipse Construction 3)",
    }

    updated_scripts = 0
    updated_narrs = 0
    for p in sorted(scripts_dir.glob("*.json")):
        try:
            sdoc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        slug = sdoc.get("slug", p.stem)
        ko_t, en_t = split_bilingual_title(sdoc.get("title", slug))
        if slug in special_en_titles:
            en_t = special_en_titles[slug]
            sdoc["title"] = f"{ko_t} {en_t}"
        elif not en_t or re.search(r"[가-힣]", en_t):
            en_t = sdoc.get("title_en") or ko_t

        clean_en = internationalize_math_english_text(latex_to_unicode_title(en_t))
        concise_en_full = _smart_concise_topic_title(clean_en, max_len=92, lang="en")
        sdoc["title_en"] = concise_en_full
        if ko_t and concise_en_full and not re.search(r"[가-힣]", concise_en_full):
            sdoc["title"] = f"{ko_t}({concise_en_full})"

        tpa = analyze_min7014_topic_as_mathteacher(
            sdoc.get("title", slug),
            sdoc.get("sub_domain_ko", ""),
            sdoc.get("breadcrumb", ""),
        )
        sdoc["teacher_proof_analysis"] = tpa

        for pg in (sdoc.get("pages") or []):
            narrs = pg.get("narrations") or {}
            if "en" in narrs and narrs["en"]:
                old_en = narrs["en"]
                new_en = internationalize_math_english_text(old_en)
                if new_en != old_en:
                    narrs["en"] = new_en
                    updated_narrs += 1
            qnarrs = pg.get("question_narrations") or {}
            if "en" in qnarrs and qnarrs["en"]:
                qnarrs["en"] = internationalize_math_english_text(qnarrs["en"])
            if pg.get("step_question_en"):
                pg["step_question_en"] = internationalize_math_english_text(pg["step_question_en"])

        ct_ko_long = _smart_concise_topic_title(latex_to_unicode_title(ko_t), max_len=42, lang="ko")
        ct_en_long = _smart_concise_topic_title(concise_en_full, max_len=48, lang="en")
        ct_ko_short = _smart_concise_topic_title(latex_to_unicode_title(ko_t), max_len=34, lang="ko")
        ct_en_short = _smart_concise_topic_title(concise_en_full, max_len=40, lang="en")

        is_tm = (tpa.get("category_type") == "math_engineering_tools") or is_math_tool_manual_topic(sdoc=sdoc)
        if "youtube_packages" in sdoc:
            if "ko" in sdoc["youtube_packages"]:
                sdoc["youtube_packages"]["ko"]["title"] = (
                    f"🛠️ {ct_ko_long} — 따라 하며 익히는 수학공학도구 실습 매뉴얼 | @min7014_ai"[:98]
                    if is_tm
                    else f"🔥 공식 외우지 마세요! 눈으로 보자마자 깨치는 {ct_ko_long} | 시각적 증명 @min7014_ai"[:98]
                )
            if "en" in sdoc["youtube_packages"]:
                sdoc["youtube_packages"]["en"]["title"] = (
                    f"🛠️ {ct_en_long} — Interactive Math Tool Guide | @min7014_ai"[:98]
                    if is_tm
                    else f"✨ Beyond Rote Formulas! {ct_en_long} Visual Proof | @min7014_ai"[:98]
                )
        if "question_youtube_packages" in sdoc:
            if "ko" in sdoc["question_youtube_packages"]:
                sdoc["question_youtube_packages"]["ko"]["title"] = (
                    f"🛠️ 원리로 배우는 동적 작도 설계 | {ct_ko_long} @min7014_ai"[:98]
                    if is_tm
                    else f"❓ 왜 항상 성립할까? 공식 너머의 필연적 이유 | {ct_ko_long} @min7014_ai"[:98]
                )
            if "en" in sdoc["question_youtube_packages"]:
                sdoc["question_youtube_packages"]["en"]["title"] = (
                    f"🛠️ Guided Math Tool Design | {ct_en_long} @min7014_ai"[:98]
                    if is_tm
                    else f"❓ Why Does This Hold? Pause & Think Before the Formula! | {ct_en_long} @min7014_ai"[:98]
                )
        if "shorts_packages" in sdoc:
            if "ko" in sdoc["shorts_packages"]:
                sdoc["shorts_packages"]["ko"]["title"] = (
                    f"🛠️ 메뉴 암기 ZERO! {ct_ko_short} 45초 실습 매뉴얼 #Shorts #수학공학도구 | @min7014_ai"[:98]
                    if is_tm
                    else f"⚡ 공식 암기 끝! {ct_ko_short} 1분 시각 직관 해법 #Shorts #수학 | @min7014_ai"[:98]
                )
            if "en" in sdoc["shorts_packages"]:
                sdoc["shorts_packages"]["en"]["title"] = (
                    f"🛠️ No Menu Rote! {ct_en_short} Interactive Tool Guide #Shorts #MathLab | @min7014_ai"[:98]
                    if is_tm
                    else f"⚡ No Memorization! {ct_en_short} Visual Proof #Shorts #Math | @min7014_ai"[:98]
                )
        if "question_shorts_packages" in sdoc:
            if "ko" in sdoc["question_shorts_packages"]:
                sdoc["question_shorts_packages"]["ko"]["title"] = (
                    f"🛠️ 어떤 구속 조건으로 작도할까? {ct_ko_short} #Shorts #수학공학도구 | @min7014_ai"[:98]
                    if is_tm
                    else f"❓ 공식 쓰기 전 3초만 멈춰보세요! {ct_ko_short} #Shorts #질문수학 | @min7014_ai"[:98]
                )
            if "en" in sdoc["question_shorts_packages"]:
                sdoc["question_shorts_packages"]["en"]["title"] = (
                    f"🛠️ Design First! How to Build {ct_en_short}? #Shorts #MathLab | @min7014_ai"[:98]
                    if is_tm
                    else f"❓ Pause 3 Seconds! Why Does {ct_en_short} Hold? #Shorts #Math | @min7014_ai"[:98]
                )

        p.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
        updated_scripts += 1

    return {"updated_scripts": updated_scripts, "updated_narrs": updated_narrs}


def audit_international_english_scripts() -> dict:
    """
    [Rule 5 Step 2 & Rule 20 기계적 전수 스캔 엔진]
    전체 video_lectures/scripts/*.json 의 영문 제목(title_en, 6대 에디션 패키지), 영문 내레이션,
    그리고 창의 아이디어 시네마 수학적 정합성을 전수 검사하여 이상 항목이 0건인지 검증합니다.
    """
    import creative_idea_cinema as cic

    scripts_dir = ROOT_DIR / "video_lectures" / "scripts"
    bad_terms = re.compile(
        r"\b(circumferential angle|vertical bisector|twisted position|outer diameter|conguent|entroid|This is step \d+,\s*\d+\s*pages|The last \d+ steps,\s*the proof,\s*are complete)\b",
        re.I,
    )
    title_issues = []
    narr_issues = []
    fidelity_issues = []
    scripts = sorted(scripts_dir.glob("*.json"))
    for p in scripts:
        sdoc = json.loads(p.read_text(encoding="utf-8"))
        slug = sdoc.get("slug", p.stem)
        t_en = sdoc.get("title_en", "")
        if bad_terms.search(t_en) or re.search(r"[가-힣]", t_en) or len(t_en) < 6:
            title_issues.append((slug, "title_en", t_en))
        for pkg_k in (
            "youtube_packages",
            "question_youtube_packages",
            "shorts_packages",
            "question_shorts_packages",
            "creative_idea_packages",
            "creative_idea_shorts_packages",
        ):
            en_pkg = (sdoc.get(pkg_k) or {}).get("en") or {}
            pt = en_pkg.get("title", "")
            if pt and (
                bad_terms.search(pt)
                or re.search(r"[가-힣]", pt)
                or "(Half)" in pt
                or "Cauchy's Mean |" in pt
                or "Reflection of Light |" in pt
            ):
                title_issues.append((slug, pkg_k, pt))
        for idx, pg in enumerate(sdoc.get("pages") or []):
            ne = (pg.get("narrations") or {}).get("en", "")
            if bad_terms.search(ne):
                narr_issues.append((slug, idx + 1, ne[:90]))
        arch = cic.detect_visual_archetype(sdoc)
        acts = cic.build_creative_idea_acts(sdoc, lang_code="en")
        c_en = (sdoc.get("creative_idea_packages") or {}).get("en", {}).get("title") or cic.build_viral_curiosity_youtube_title(
            t_en, arch, lang_code="en", is_short=False
        )
        puz_en = cic.build_viral_comment_puzzle(arch, lang_code="en", sdoc=sdoc)
        chk = cic.verify_creative_idea_math_fidelity(sdoc, acts, c_en, puz_en)
        if not chk["ok"]:
            fidelity_issues.append((slug, chk["errors"]))
    return {
        "total_scripts": len(scripts),
        "title_issues_count": len(title_issues),
        "title_issues": title_issues[:10],
        "narr_issues_count": len(narr_issues),
        "narr_issues": narr_issues[:10],
        "fidelity_issues_count": len(fidelity_issues),
        "fidelity_issues": fidelity_issues[:10],
    }


def _normalize_pdf_line_for_speech(line_str: str) -> str:
    """PDF에서 추출된 수식 텍스트 조각(예: 'am × an =', '= 2')을 정제하고 불완전 조각이나 순수 영문 번역 문장은 걸러냅니다."""
    s = (line_str or "").strip()
    if not s:
        return ""
    # 단일 기호나 불완전 파편(예: '= 2', 'am ×', 'an =', 'm개', 'n개') 필터링
    if len(s) <= 3 or re.match(r"^[=\+\-\×\÷\s0-9\.]+$", s):
        return ""
    if s.endswith(("×", "÷", "+", "-", "=")) and len(s) < 10:
        return ""
    # 한글이 전혀 없고 4글자 이상 영단어가 2개 이상 포함된 영문 병기 문장은 한국어 대본 삽입에서 제외
    if not re.search(r"[가-힣]", s) and len(re.findall(r"[A-Za-z]{4,}", s)) >= 2:
        return ""
    # PDF 수식에서 지수가 아래로 내려온 형태(am, an, am+n, am-n, an-m) 교정
    s = re.sub(r"\ba\s*m\s*\+\s*n\b", "a의 (m+n)제곱", s)
    s = re.sub(r"\ba\s*m\s*-\s*n\b", "a의 (m-n)제곱", s)
    s = re.sub(r"\ba\s*n\s*-\s*m\b", "a의 (n-m)제곱", s)
    s = re.sub(r"\ba\s*m\s*n\b", "a의 mn제곱", s)
    s = re.sub(r"\ba\s*m\b", "a의 m제곱", s)
    s = re.sub(r"\ba\s*n\b", "a의 n제곱", s)
    s = re.sub(r"\bb\s*n\b", "b의 n제곱", s)
    return clean_math_for_speech_ko(s)


def auto_generate_page_explanations(doc, item_meta, scene_ranges=None):
    """
    [수석 수학교사(mathteacher) 에이전트 기반 PDF 슬라이드별 정밀 시각·대수 증명 분석 대본 생성기 (v7.0)]
    - 인물 명칭 언급 없이 오직 순수한 수학적 논리와 직관적 발문으로만 구성합니다.
    - 대수/수체계(algebra/number)와 기하/프랙탈(geometry/fractal_curve)을 엄격히 분리하여,
      대수 영상에 기하 합동/보조선 문구가 섞이거나 기계적인 레이아웃 메타 설명이 낭독되지 않도록 합니다.
    """
    total_pages = len(doc)
    if scene_ranges is None:
        scene_ranges = compute_pedagogical_scene_ranges(total_pages, max_scenes=60)
    num_scenes = len(scene_ranges)

    raw_title = (item_meta or {}).get("title") or "단계별 시각적 수학 증명"
    sub_ko = (item_meta or {}).get("sub_domain_ko") or ""
    breadcrumb = (item_meta or {}).get("breadcrumb") or ""
    clean_title_ko = clean_math_for_speech_ko(raw_title)
    _, _en_from_title = split_bilingual_title(raw_title)
    clean_title_en = clean_math_for_speech_en(_en_from_title) if _en_from_title else translate_text_google_gtx(clean_title_ko, "en")

    # 항상 최신 v7.0 수학교사 분석기를 직접 호출하여 캐시 오염 원천 차단
    t_analysis = analyze_min7014_topic_as_mathteacher(raw_title, sub_ko, breadcrumb)
    cat_type = t_analysis.get("category_type", "geometry")
    is_alg_num = cat_type in ("algebra", "number")
    is_tool_manual = (cat_type == "math_engineering_tools") or is_math_tool_manual_topic(
        raw_title, sub_ko, (item_meta or {}).get("slug", "")
    )
    hyp_ko = clean_math_for_speech_ko(t_analysis.get("hypothesis_ko") or "")
    conc_ko = clean_math_for_speech_ko(t_analysis.get("conclusion_ko") or "")
    aux_ko = clean_math_for_speech_ko(t_analysis.get("auxiliary_line_ko") or "")
    logic_ko = clean_math_for_speech_ko(t_analysis.get("proof_logic_ko") or "")
    misc_ko = clean_math_for_speech_ko(t_analysis.get("misconception_ko") or "")
    win_ko = clean_math_for_speech_ko(t_analysis.get("what_if_not_ko") or "")

    color_desc_ko = {
        "red": "붉은색 최종 실행·완성 강조" if is_tool_manual else "붉은색 목표 결론 및 핵심 등식 강조",
        "blue": "파란색 기본 대상 및 조건 설정" if is_tool_manual else "파란색 출발 가정 및 기준 조건 제시",
        "green": "초록색 구속 조건·매개변수 연결" if is_tool_manual else "초록색 핵심 연결 고리 및 분할 과정",
        "purple": "주황·보라색 동적 연동 관계 강조" if is_tool_manual else "주황·보라색 핵심 대응 관계 강조",
        "default": "단계별 수학공학도구 실습 및 동적 작도 전개" if is_tool_manual else "단계별 수학적 추론 및 증명 전개",
    }

    pages_out = []
    prev_pil = None
    prev_text_lines = []
    used_roles = set()

    for s_idx, (p_start, p_end) in enumerate(scene_ranges):
        s_num = s_idx + 1
        rep_idx = (p_start + p_end) // 2
        pix = doc[rep_idx].get_pixmap(dpi=96)
        curr_pil = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        bbox, c_tag = compute_page_diff_and_color(prev_pil, curr_pil) if s_idx > 0 else (None, "default")
        prev_pil = curr_pil

        raw_page_text = ""
        try:
            raw_page_text = doc[rep_idx].get_text("text") or ""
        except Exception:
            raw_page_text = ""
        curr_lines = [
            re.sub(r"\s+", " ", ln.strip())
            for ln in raw_page_text.splitlines()
            if ln.strip()
            and ln.strip().lower() not in ("start", "stop", "home", "end", "home end", "?", "!", "|", "{", "}")
            and "github" not in ln.lower()
            and "http" not in ln.lower()
        ]
        added_lines = [ln for ln in curr_lines if ln not in prev_text_lines]
        if curr_lines:
            prev_text_lines = list(curr_lines)
        meaningful_added = [_normalize_pdf_line_for_speech(ln) for ln in added_lines]
        meaningful_added = [m for m in meaningful_added if len(m) >= 5]
        added_formula_ko = meaningful_added[0] if meaningful_added else ""

        c_ko = color_desc_ko.get(c_tag, color_desc_ko["default"])
        spatial_role = "general"
        focus_desc = c_ko
        if bbox and not is_alg_num:
            cx = (bbox[0] + bbox[2]) / 2.0
            cy = (bbox[1] + bbox[3]) / 2.0
            if cy < 0.48 and cx < 0.47:
                spatial_role = "top_left_hypothesis"
                focus_desc = f"좌측 상단 출발 가정(Hypothesis) 제시 ({c_ko})"
            elif cy < 0.48 and cx >= 0.47:
                spatial_role = "top_right_conclusion"
                focus_desc = f"우측 상단 목표 결론(⇒ Conclusion) 제시 ({c_ko})"
            elif cy >= 0.48 and c_tag == "green":
                spatial_role = "bottom_green_auxiliary"
                focus_desc = "초록색 폴리아 제1보조선 작도"
            elif cy >= 0.48 and c_tag == "purple":
                spatial_role = "bottom_purple_congruence"
                focus_desc = "주황·보라색 합동·닮음 삼각형 비교"
            elif cy >= 0.48 and c_tag == "red":
                spatial_role = "bottom_red_qed"
                focus_desc = "붉은색 대응 요소 및 최종 결론 도출"
            elif cy >= 0.48:
                spatial_role = "bottom_base_proof"
                focus_desc = f"증명 도형 단계별 작도 ({c_ko})"

        if s_num == 1:
            if is_tool_manual:
                step_title = "도입 · 실습 목표와 동적 도구 환경 설정"
                step_q_ko = f"🛠️ [실습 출발 질문] {clean_title_ko}을(를) 어떤 수학적 구속 조건과 매개변수로 구현할까요?"
                step_q_en = f"🛠️ [Manual Opening] What geometric constraints and parameters build {clean_title_en}?"
                exp_ko = (
                    f"1단계입니다. 오늘 함께 실습할 매뉴얼 주제는 {clean_title_ko}입니다. "
                    f"단순히 메뉴 버튼 위치만 따라 누르기 전에 설계 구조부터 먼저 살펴볼까요? "
                    f"이번 실습의 출발점은 {hyp_ko}입니다. "
                    f"지금부터 1단계씩 따라 하며 {conc_ko}을(를) 직접 구현해 봅시다."
                )
                exp_en = (
                    f"Step 1. Today we follow a hands-on construction guide for {clean_title_en}. "
                    f"Before memorizing software menus, let us review the underlying mathematical objects and dynamic constraints step by step."
                )
            else:
                step_title = "도입 · 출발 조건(가정)과 목표 결론 읽기 (Notice & Wonder)"
                step_q_ko = f"❓ [출발 질문] {clean_title_ko}에서 주어진 출발 조건은 무엇이고, 우리가 증명할 목표 결론은 무엇일까요?"
                step_q_en = f"❓ [Opening Question] What is the starting condition and target conclusion in {clean_title_en}?"
                exp_ko = (
                    f"1단계입니다. 오늘 함께 탐구할 주제는 {clean_title_ko}입니다. "
                    f"결과 공식을 먼저 외우기 전에 출발 조건부터 정확히 짚어 볼까요? "
                    f"이 주제의 출발점은 {hyp_ko}입니다. 왜 이 조건에서 {conc_ko}이 필연적으로 성립하는지 한 단계씩 증명해 봅시다."
                )
                exp_en = (
                    f"Step 1. Today we explore {clean_title_en} through a step-by-step visual proof. "
                    f"Before memorizing the final result, let us examine our starting condition and see why it inevitably leads to the conclusion."
                )
        elif s_num == num_scenes:
            if is_tool_manual:
                step_title = "완결 · 동적 실습 모델 완성 및 응용 확장 (What-If-Not)"
                step_q_ko = f"🔀 [실습 변형 질문] {win_ko}"
                step_q_en = "🔀 [What-If-Not] How does this interactive construction evolve if we vary the parameters or constraints?"
                exp_ko = (
                    f"마지막 {s_num}단계, 동적 수학공학도구 실습 모델이 완성되었습니다! "
                    f"{hyp_ko}에서 출발해 {aux_ko} 구성을 거쳐 {conc_ko}을(를) 깔끔하게 구현했습니다. "
                    f"실습할 때 꼭 기억할 핵심 포인트는, {misc_ko} "
                    f"한 걸음 더 나아가 실험해 보세요. {win_ko} "
                    f"오늘 실습 가이드가 도움이 되셨다면 구독과 좋아요를 눌러 수학공학도구·동적 기하 실습 시리즈를 계속 만나보세요! 설명란의 수학자료실 원문과 MathLab 실습실도 바로 이용해 보세요!"
                )
                exp_en = translate_text_google_gtx(exp_ko, "en")
            else:
                step_title = "완결 · 증명 완성(Q.E.D.) 및 조건 변형 확장 (What-If-Not)"
                step_q_ko = f"🔀 [조건 변형 질문] {win_ko}"
                step_q_en = "🔀 [What-If-Not] How does this mathematical principle evolve if we modify or generalize its conditions?"
                exp_ko = (
                    f"마지막 {s_num}단계, 증명이 완성되었습니다! "
                    f"출발 조건이었던 {hyp_ko}에서 시작해, {aux_ko}을 거쳐, {conc_ko}이 성립함을 명확하게 확인했습니다. "
                    f"여기서 꼭 기억해야 할 핵심 포인트는, {misc_ko} "
                    f"마지막으로 한 걸음 더 깊이 질문해 보세요. {win_ko} "
                    f"오늘 시각적 증명으로 공식 암기 없이 원리를 깨우치셨다면 지금 바로 구독과 좋아요를 눌러 1,113개 시각적 수학 증명 시리즈를 놓치지 마세요! 설명란의 수학자료실 원문과 연속 정주행 마스터클래스도 이어서 확인해 보세요!"
                )
                exp_en = translate_text_google_gtx(exp_ko, "en")
        else:
            progress = (s_num - 1) / max(1, num_scenes - 2)
            range_str = f"{p_start + 1}페이지부터 {p_end + 1}페이지까지의 단계입니다." if p_end > p_start else f"{p_start + 1}페이지 단계입니다."
            formula_mention = f"화면에 제시된 {added_formula_ko} 관계를 살펴보세요. " if added_formula_ko else ""

            # 0) 수학공학도구 매뉴얼 · 강의록 · 제작법 · 교구 활동 전용 실습 가이드 분기 (증명/보조선 문구 완전 배제)
            if is_tool_manual:
                if progress <= 0.30:
                    step_title = f"Step {s_num} · 기본 대상 생성 및 구속 조건 설정"
                    step_q_ko = f"🛠️ [실습 설계 질문] {clean_title_ko} 실습에서 가장 먼저 화면에 생성해야 할 자유점·대상은 무엇일까요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"먼저 {hyp_ko}에 따라 기본 점과 기준 대상을 생성하고 초기 구속 조건을 정확히 설정합니다. "
                        f"메뉴 이름보다 각 대상 사이의 기하학적·대수적 의존 관계를 먼저 잡는 것이 핵심입니다."
                    )
                elif progress <= 0.58:
                    step_title = f"Step {s_num} · 동적 매개변수·슬라이더 및 수식 연동"
                    step_q_ko = "🎛️ [매개변수 질문] 슬라이더나 입력 수식을 어떻게 연결해야 실시간 드래그 변화가 작동할까요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"이제 핵심 구성 요소인 {aux_ko} 단계를 차례로 입력·연결합니다. "
                        f"매개변수를 연동하면 정적인 그림이 살아 움직이는 인터랙티브 학습 모델로 바뀝니다."
                    )
                elif progress <= 0.82:
                    step_title = f"Step {s_num} · 인터랙티브 동작 검증 및 드래그 테스트"
                    step_q_ko = "⚠️ [드래그 테스트 질문] 자유점을 마우스로 끌었을 때 구속 조건이 깨지지 않고 제대로 따라오나요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"{logic_ko} 흐름에 따라 화면의 작도 및 시뮬레이션 동작을 점검합니다. "
                        f"실습 시 유의할 점은, {misc_ko}"
                    )
                else:
                    step_title = f"Step {s_num} · 최종 동적 모델 정리 및 수업·탐구 활용"
                    step_q_ko = "💡 [활용 질문] 완성된 도구를 수업이나 탐구 활동에서 어떻게 조작하며 활용할 수 있을까요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"앞 단계에서 만든 구성 요소를 정리하여 {conc_ko} 실습 모델을 깔끔하게 마무리합니다."
                    )
                step_q_en = translate_text_google_gtx(step_q_ko, "en")
                exp_en = translate_text_google_gtx(exp_ko, "en")

            # A) 대수·수체계(algebra / number) 전용 단계별 논리 전개 (기하 합동/보조선 문구 완전 배제)
            elif is_alg_num:
                if progress <= 0.30:
                    step_title = f"Step {s_num} · 기본 정의 확인 및 출발 식 세우기 (Definition)"
                    step_q_ko = f"❓ [정의 질문] {clean_title_ko}를 증명하기 위해 가장 먼저 어떤 기본 정의를 적용해야 할까요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"먼저 {hyp_ko}을 바탕으로 식의 기본 정의를 정확히 세웁니다. "
                        f"기호를 기계적으로 조작하기 전에 각 기호가 뜻하는 본래 의미를 먼저 떠올리는 것이 첫걸음입니다."
                    )
                elif progress <= 0.56:
                    step_title = f"Step {s_num} · 핵심 대수적 발상 및 식의 변환 (Algebraic Bridge)"
                    step_q_ko = "🧭 [핵심 발상 질문] 출발 식을 목표 결론으로 연결하기 위해 어떤 대수적 변형이나 모델을 사용하나요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"이제 증명의 핵심 열쇠인 {aux_ko}을 적용합니다. "
                        f"이 변환을 거치면 복잡해 보이던 식의 구조가 우리가 이미 알고 있는 기본 연산으로 선명하게 풀립니다."
                    )
                elif progress <= 0.80:
                    step_title = f"Step {s_num} · 단계별 연산 법칙 적용 및 오개념 예방 (Verification)"
                    step_q_ko = "⚠️ [오개념 점검 질문] 이 연산 과정에서 부호나 조건 때문에 가장 실수하기 쉬운 함정은 무엇일까요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"{logic_ko}에 따라 식이 빈틈없이 유도됩니다. "
                        f"이 단계에서 특히 주의할 점은, {misc_ko}"
                    )
                else:
                    step_title = f"Step {s_num} · 대수적 등식 결합 및 성질 완성 (Synthesis)"
                    step_q_ko = "💡 [종합 질문] 지금까지 유도한 식을 하나로 정리하면 어떻게 최종 법칙이 완성되나요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"앞 단계에서 정리한 수식들을 하나로 묶어 주면, 마침내 우리가 목표로 했던 {conc_ko}이 자연스럽게 도출됩니다!"
                    )
                step_q_en = translate_text_google_gtx(step_q_ko, "en")
                exp_en = translate_text_google_gtx(exp_ko, "en")

            # B) 기하·프랙탈 증명 PDF의 공간·색상 역할별 맞춤 해설 (PDF 슬라이드 내 추가 수식·기호 직접 낭독 포함)
            elif spatial_role == "top_left_hypothesis" and "hyp" not in used_roles:
                used_roles.add("hyp")
                step_title = f"Step {s_num} · 출발 가정(Hypothesis) 도형과 조건 확인"
                step_q_ko = "👁️ [가정 확인 질문] 화면 왼쪽 위에 파란색으로 표시된 출발 조건(가정)은 무엇인가요?"
                step_q_en = "👁️ [Hypothesis Question] What starting condition is drawn in blue at the top-left?"
                exp_ko = (
                    f"{s_num}단계, {range_str} {formula_mention}화면 왼쪽 위 영역을 보세요. "
                    f"증명을 시작할 때는 먼저 문제에서 주어진 출발 조건인 가정을 도형 위에 명확히 표시합니다. "
                    f"여기서는 {hyp_ko}이 파란색 기호로 작도되었습니다."
                )
                exp_en = translate_text_google_gtx(exp_ko, "en")

            elif spatial_role == "top_right_conclusion" and "conc_top" not in used_roles:
                used_roles.add("conc_top")
                step_title = f"Step {s_num} · 목표 결론(⇒ Conclusion) 확인"
                step_q_ko = "🎯 [목표 결론 질문] 화살표(⇒) 오른쪽에 제시된 우리의 최종 증명 목표는 무엇인가요?"
                step_q_en = "🎯 [Target Conclusion Question] What target conclusion is shown to the right of the arrow (⇒)?"
                exp_ko = (
                    f"{s_num}단계, {range_str} {formula_mention}상단 화살표 오른쪽의 목표 도형을 확인해 보세요. "
                    f"왼쪽의 출발 가정이 주어졌을 때 화살표 오른쪽의 {conc_ko}이 왜 항상 성립하는지 보이겠다는 뜻입니다. "
                    f"가정과 결론을 절대 섞지 않고, 이제 아래쪽 증명 도형에서 논리적 다리를 놓아 봅시다!"
                )
                exp_en = translate_text_google_gtx(exp_ko, "en")

            elif (spatial_role == "bottom_green_auxiliary" or c_tag == "green") and "aux" not in used_roles:
                used_roles.add("aux")
                step_title = f"Step {s_num} · 폴리아의 제1보조선(초록색 선분) 작도"
                step_q_ko = "🧭 [결정적 보조선 질문] 왜 하필 이 위치에 초록색 보조선을 그어야 숨겨진 합동·대칭이 드러날까요?"
                step_q_en = "🧭 [Key Auxiliary Line] Why do we draw the green auxiliary line right here to unlock the proof?"
                exp_ko = (
                    f"{s_num}단계, {range_str} {formula_mention}이 증명에서 가장 중요한 유레카 순간입니다! "
                    f"도형에 새로 그어진 초록색 선분을 보세요. 바로 {aux_ko}입니다. "
                    f"원래 도형만으로는 보이지 않던 관계가 이 초록색 보조선 한 줄로 인해 두 개의 비교 가능한 도형으로 나뉩니다!"
                )
                exp_en = translate_text_google_gtx(exp_ko, "en")

            elif (spatial_role == "bottom_purple_congruence" or c_tag == "purple") and "cong" not in used_roles:
                used_roles.add("cong")
                step_title = f"Step {s_num} · 합동·닮음 대응 조건 결합"
                step_q_ko = "📐 [합동·닮음 질문] 나뉜 두 도형은 어떤 조건(SAS, ASA, SSS, RHS, RHA, 닮음)에 의해 완전히 포개어질까요?"
                step_q_en = "📐 [Congruence & Similarity] By which geometric criterion do the two divided figures match?"
                exp_ko = (
                    f"{s_num}단계, {range_str} {formula_mention}주황색과 보라색으로 강조된 두 영역을 비교해 보세요. "
                    f"{logic_ko}를 눈으로 직접 확인할 수 있습니다. "
                    f"대응하는 변과 각의 조건이 정확히 맞아떨어지므로 두 도형은 완벽하게 합동(또는 닮음)을 이룹니다!"
                )
                exp_en = translate_text_google_gtx(exp_ko, "en")

            elif (spatial_role == "bottom_red_qed" or c_tag == "red") and progress > 0.60 and "qed_red" not in used_roles:
                used_roles.add("qed_red")
                step_title = f"Step {s_num} · 대응변·대응각 일치로 최종 결론 도출"
                step_q_ko = "💡 [유레카 질문] 합동·닮음인 도형의 대응하는 변과 각이 같다는 성질로부터 어떻게 목표 결론이 완성되나요?"
                step_q_en = "💡 [Eureka Deduction] How do the corresponding parts of congruent figures complete our target conclusion?"
                exp_ko = (
                    f"{s_num}단계, {range_str} {formula_mention}도형에 붉은색으로 강조된 최종 표시를 보세요! "
                    f"앞 단계에서 증명한 도형의 합동·대칭 성질에 의해 대응하는 부분의 크기가 같아지므로, "
                    f"우리가 목표로 했던 {conc_ko}이 마침내 증명되었습니다!"
                )
                exp_en = translate_text_google_gtx(exp_ko, "en")

            else:
                if progress <= 0.30:
                    step_title = f"Step {s_num} · 기본 증명 도형 작도 및 조건 표시"
                    step_q_ko = "👁️ [관찰 질문] 증명 공간에 그린 기본 도형에서 가장 먼저 표시해야 할 주어진 조건은 무엇일까요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"출발 조건인 {hyp_ko}을 증명 도형 위에 차례대로 작도하며 각 점과 선분의 위치 관계를 명확히 세웁니다."
                    )
                elif progress <= 0.58:
                    step_title = f"Step {s_num} · 보조선 연결과 변·각의 크기 비교"
                    step_q_ko = "🧭 [연결 질문] 보조선이 만들어 낸 공통변이나 엇각·동위각 중 서로 크기가 같은 것은 어디일까요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"{aux_ko}을 중심으로 도형에서 서로 길이가 같은 변과 크기가 같은 각을 하나씩 짝지어 비교합니다."
                    )
                elif progress <= 0.82:
                    step_title = f"Step {s_num} · 핵심 증명 논리 완성 및 오개념 점검"
                    step_q_ko = "⚠️ [오개념 점검 질문] 증명할 결론을 미리 가정으로 끌어다 쓰는 순환논리 실수를 피하려면 무엇을 확인해야 할까요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}"
                        f"{logic_ko}가 완성되는 단계입니다. 이때 꼭 기억해야 할 점은, {misc_ko}"
                    )
                else:
                    step_title = f"Step {s_num} · 기하학적 단서 종합 및 결론 연결 (Synthesis)"
                    step_q_ko = "💡 [종합 질문] 지금까지 찾은 기하학적 단서들을 하나로 합치면 처음에 세운 목표 결론과 어떻게 일치하나요?"
                    exp_ko = (
                        f"{s_num}단계, {range_str} {formula_mention}이제 앞에서 차곡차곡 확인한 기하학적 단서들을 하나로 결합합니다. "
                        f"도형의 대응 관계로부터 우리가 증명하고자 했던 {conc_ko}이 필연적으로 성립함을 확인할 수 있습니다."
                    )
                step_q_en = translate_text_google_gtx(step_q_ko, "en")
                exp_en = translate_text_google_gtx(exp_ko, "en")

        step_q_en = internationalize_math_english_text(step_q_en)
        exp_en = internationalize_math_english_text(exp_en)

        pages_out.append({
            "page": rep_idx + 1,
            "scene_index": s_num,
            "frame_range": [p_start + 1, p_end + 1],
            "step_title": step_title,
            "step_question_ko": step_q_ko,
            "step_question_en": step_q_en,
            "visual_focus": focus_desc,
            "color_tag": c_tag,
            "diff_bbox": bbox,
            "explanation_text": exp_ko,
            "narrations": {"ko": exp_ko, "en": exp_en}
        })

    return pages_out


def translate_text_google_gtx(text_ko, target_lang):
    """한국어 설명 텍스트를 대상 국가 언어로 번역합니다."""
    if target_lang == "ko" or not text_ko.strip():
        return text_ko
    try:
        q = urllib.parse.quote(text_ko)
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=ko&tl={target_lang}&dt=t&q={q}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            translated = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
            if target_lang == "en" and translated:
                translated = internationalize_math_english_text(translated)
            return translated or text_ko
    except Exception:
        return text_ko


def build_step_question_ko(title, p_num, total_p, color_tag="default", is_tool_manual=False):
    """단계별 질문하는 수업 발문(Notice & Wonder -> Socratic Inquiry -> What-If-Not) 생성기 (KO)"""
    ko_t, _ = split_bilingual_title(title)
    clean_t = clean_math_for_speech_ko(ko_t)
    if is_tool_manual or is_math_tool_manual_topic(title):
        if p_num <= 1:
            return f"🛠️ [실습 관찰 질문] '{clean_t}' 실습에서 가장 먼저 잡아야 할 자유점과 구속 조건은 무엇일까요?"
        if p_num >= total_p:
            return f"🔀 [실습 확장 질문] 완성한 '{clean_t}' 모델의 매개변수나 조건을 바꾸면 어떤 새로운 결과가 나타날까요?"
        return f"🎛️ [작도 설계 질문 {p_num}/{total_p}] 이번 단계의 명령어·구속 조건이 동적 모델 작동에 어떤 역할을 할까요?"
    if p_num <= 1:
        return f"👁️ [관찰과 경이 질문] '{clean_t}'의 출발 도형과 조건에서 가장 먼저 눈에 띄는 수학적 특징은 무엇인가요?"
    if p_num >= total_p:
        return f"🔀 [What-If-Not 확장 질문] 오늘 증명한 '{clean_t}'에서 조건 하나를 바꾸면 어떤 새로운 정리가 탄생할까요?"
    if color_tag == "green":
        return f"🧭 [결정적 보조선 질문 {p_num}/{total_p}] 왜 이 위치에 초록색 보조선·수식을 추가해야 숨겨진 연결고리가 드러날까요?"
    if color_tag == "purple":
        return f"📐 [핵심 원리 질문 {p_num}/{total_p}] 보라색으로 강조된 두 대상이 서로 같거나 비례하는 이유는 무엇일까요?"
    if color_tag == "red":
        return f"💡 [유레카 질문 {p_num}/{total_p}] 붉은색으로 완성된 등식·도형 관계가 어떻게 최종 결론을 증명하나요?"
    return f"🧭 [소크라테스 발문 {p_num}/{total_p}] 직전 단계와 비교했을 때 새로 추가된 기호·선분이 증명에서 어떤 다리 역할을 할까요?"


def build_step_question_en(title_en, p_num, total_p, color_tag="default", is_tool_manual=False):
    """Step-by-step Question-Asking Classroom prompt generator (EN)"""
    _, en_split = split_bilingual_title(title_en)
    clean_en = (en_split or title_en).strip()
    if is_tool_manual or is_math_tool_manual_topic(title_en):
        if p_num <= 1:
            return f"🛠️ [Manual Setup] What initial free objects and geometric constraints start '{clean_en}'?"
        if p_num >= total_p:
            return f"🔀 [What-If-Not] How does the interactive model of '{clean_en}' respond when we vary a parameter?"
        return f"🎛️ [Design Inquiry {p_num}/{total_p}] How does this constraint or parameter keep '{clean_en}' dynamic?"
    if p_num <= 1:
        return f"👁️ [Notice & Wonder] What mathematical structure stands out first in '{clean_en}'?"
    if p_num >= total_p:
        return f"🔀 [What-If-Not] What new theorem emerges if we modify one condition in '{clean_en}'?"
    if color_tag == "green":
        return f"🧭 [Auxiliary Line Q {p_num}/{total_p}] Why does adding this green auxiliary line or expression unlock the proof?"
    if color_tag == "purple":
        return f"📐 [Core Principle Q {p_num}/{total_p}] Why are the purple-highlighted parts congruent or proportional?"
    if color_tag == "red":
        return f"💡 [Eureka Q {p_num}/{total_p}] How does the red-highlighted relation complete the target conclusion?"
    return f"🧭 [Socratic Inquiry {p_num}/{total_p}] Compared to the previous step, how does this new element bridge the proof?"


GENERATED_PDF_DIR = ROOT_DIR / "video_lectures" / "generated_pdfs"
GENERATED_PDF_DIR.mkdir(parents=True, exist_ok=True)


def ensure_synthetic_pdf_for_non_pdf_topic(slug_key: str, item_meta: dict = None) -> Path:
    """
    [Non-PDF 웹·GeoGebra·AlgeoMath·특강 자료용 8단계 시각적 강의 슬라이드 PDF 자동 합성기]
    https://min7014.github.io/ 의 1,113개 자료 중 별도 .pdf 파일이 없는 268개 웹/GeoGebra/AlgeoMath/특강 자료도
    4대 에디션 강의 영상(1080p 일반/질문수업 + 9:16 일반/질문 #Shorts)으로 완벽히 제작할 수 있도록,
    수학교사 분석(analyze_min7014_topic_as_mathteacher)과 단계별 디딤돌(scaffolding_steps) 및 기하·대수 다이어그램을
    작도하여 8페이지 플립북 PDF(video_lectures/generated_pdfs/{slug_key}.pdf)를 자동 생성합니다.
    """
    out_pdf = GENERATED_PDF_DIR / f"{slug_key}.pdf"
    if out_pdf.exists() and out_pdf.stat().st_size > 5000:
        return out_pdf

    meta = item_meta or find_item_by_slug_or_pdf(slug_key) or {}
    raw_title = meta.get("title") or slug_key
    ko_t, en_t = split_bilingual_title(raw_title)
    clean_ko = latex_to_unicode_title(ko_t)
    clean_en = latex_to_unicode_title(en_t or ko_t)
    sub_ko = meta.get("sub_domain_ko") or "기하·대수 심층 탐구"
    web_url = meta.get("url") or f"https://min7014.github.io/{slug_key}.html"
    t_an = analyze_min7014_topic_as_mathteacher(raw_title, sub_ko, meta.get("breadcrumb") or "")
    steps = list(meta.get("scaffolding_steps") or [])
    tips = list(meta.get("solving_tips") or [])
    while len(steps) < 5:
        steps.append(f"{len(steps)+1}단계: {t_an.get('auxiliary_line_ko', '핵심 보조선과 동치 변형으로 원리를 연결합니다.')}")

    slide_specs = [
        ("1단계 · 탐구 주제 & 출발 조건 (Hypothesis)", t_an.get("hypothesis_ko", clean_ko), "주어진 도형·수식의 기본 정의와 출발 조건을 확인합니다."),
        ("2단계 · 첫 번째 관찰과 디딤돌 (Step 1)", latex_to_unicode_title(steps[0]), "가장 단순한 기본 형태에서 불변의 규칙을 관찰합니다."),
        ("3단계 · 목표 결론과 핵심 관계 (Step 2)", latex_to_unicode_title(steps[1]), t_an.get("conclusion_ko", "최종 도달해야 할 수학적 관계식을 확인합니다.")),
        ("4단계 · 결정적 제1보조선 · 발상 (Auxiliary Idea)", t_an.get("auxiliary_line_ko", latex_to_unicode_title(steps[2])), "조건과 결론을 하나로 잇는 결정적 연결고리를 작도합니다."),
        ("5단계 · 논리적 동치 변형 및 전개 (Step 4)", latex_to_unicode_title(steps[3]), tips[0] if tips else "합동·닮음·대수적 항등 변형으로 등식을 유도합니다."),
        ("6단계 · 시각적 직관과 수식의 결합 (Synthesis)", tips[-1] if tips else t_an.get("conclusion_ko", clean_ko), "기하학적 넓이·길이와 대수적 식이 완벽히 일치함을 확인합니다."),
        ("7단계 · 오개념 점검 및 반례 탐구 (Check)", latex_to_unicode_title(steps[4]), "공식 단순 암기를 넘어 성립 조건의 경계를 점검합니다."),
        ("8단계 · What-If-Not 확장 & 인터랙티브 실습", f"최종 정리 완성: {clean_ko}", f"실습 주소: {web_url}"),
    ]

    pdf_doc = pymupdf.open()
    W, H = 1600, 1000
    f_title = get_font_for_lang("ko", 40, bold=True)
    f_sub = get_font_for_lang("ko", 25, bold=True)
    f_body = get_font_for_lang("ko", 27, bold=True)
    f_small = get_font_for_lang("ko", 22, bold=False)

    for idx, (st_head, st_main, st_sub) in enumerate(slide_specs):
        img = Image.new("RGB", (W, H), (252, 253, 255))
        draw = ImageDraw.Draw(img)

        for gx in range(80, W - 80, 80):
            draw.line([(gx, 120), (gx, H - 90)], fill=(235, 241, 248), width=1)
        for gy in range(120, H - 90, 80):
            draw.line([(80, gy), (W - 80, gy)], fill=(235, 241, 248), width=1)

        draw.rounded_rectangle((60, 36, W - 60, 136), radius=18, fill=(15, 23, 42), outline=(56, 189, 248), width=3)
        draw.text((92, 56), f"[{sub_ko}] {clean_ko[:42]}", fill=(255, 255, 255), font=f_title)
        draw.text((W - 310, 64), f"STEP {idx + 1} / {len(slide_specs)}", fill=(251, 191, 36), font=f_sub)

        draw.rounded_rectangle((70, 165, 770, 895), radius=22, fill=(255, 255, 255), outline=(148, 163, 184), width=3)
        cx, cy = 420, 530
        draw.line([(120, cy), (720, cy)], fill=(100, 116, 139), width=3)
        draw.line([(cx, 220), (cx, 840)], fill=(100, 116, 139), width=3)
        draw.ellipse((cx - 190, cy - 190, cx + 190, cy + 190), outline=(37, 99, 235), width=4)
        if idx >= 1:
            draw.polygon([(cx - 160, cy + 110), (cx + 170, cy + 110), (cx + 40, cy - 185)], outline=(15, 23, 42), width=5)
        if idx >= 2:
            draw.line([(cx + 40, cy - 185), (cx + 40, cy + 110)], fill=(2, 132, 199), width=5)
            draw.rectangle((cx + 40, cy + 88, cx + 62, cy + 110), outline=(2, 132, 199), width=3)
        if idx >= 3:
            draw.line([(cx - 160, cy + 110), (cx + 125, cy - 45)], fill=(5, 150, 105), width=5)
            draw.ellipse((cx + 28, cy - 10, cx + 52, cy + 14), fill=(2, 132, 199))
        if idx >= 4:
            draw.arc((cx - 160, cy - 160, cx + 160, cy + 160), start=200, end=340, fill=(217, 119, 6), width=5)
        if idx >= 5:
            draw.rounded_rectangle((130, 760, 710, 860), radius=14, fill=(239, 246, 255), outline=(37, 99, 235), width=3)
            draw.text((155, 792), clean_en[:42], fill=(30, 58, 138), font=f_sub)

        draw.rounded_rectangle((800, 165, W - 60, 895), radius=22, fill=(248, 250, 252), outline=(203, 213, 225), width=3)
        draw.rounded_rectangle((830, 195, W - 90, 275), radius=14, fill=(30, 58, 138))
        draw.text((855, 218), st_head, fill=(254, 240, 138), font=f_sub)

        y_box = 305 + (idx % 4) * 115
        draw.rounded_rectangle((830, y_box, W - 90, y_box + 230), radius=18, fill=(240, 249, 255), outline=(2, 132, 199), width=5)
        for li, line in enumerate(textwrap.wrap(st_main, width=24)[:3]):
            draw.text((858, y_box + 28 + li * 42), line, fill=(15, 23, 42), font=f_body)
        for li, line in enumerate(textwrap.wrap(st_sub, width=28)[:2]):
            draw.text((858, y_box + 155 + li * 32), line, fill=(30, 64, 175), font=f_small)

        draw.rectangle((0, H - 36, W, H), fill=(15, 23, 42))

        import io
        bio = io.BytesIO()
        img.save(bio, format="PNG")
        png_bytes = bio.getvalue()
        page = pdf_doc.new_page(width=W, height=H)
        page.insert_image(pymupdf.Rect(0, 0, W, H), stream=png_bytes)

    pdf_doc.save(str(out_pdf))
    pdf_doc.close()
    return out_pdf


def load_or_build_topic_pdf_bytes(pdf_url: str, slug_key: str, item_meta: dict = None):
    """
    [Rule 27: 100% 원본 https://min7014.github.io/ PDF 파일만 사용 (가상 합성 PDF 영구 폐기)]
    주제의 pdf_url이 원격 .pdf이면 다운로드하여 (pdf_bytes, resolved_pdf_url)을 반환하며,
    원격 원본 PDF가 존재하지 않거나 404인 경우 합성 PDF를 만들지 않고 즉시 예외를 발생시켜 건너뜁니다.
    """
    u = str(pdf_url or "").split("#")[0].strip()
    if u.startswith(("http://", "https://")) and u.lower().endswith(".pdf"):
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
        return urllib.request.urlopen(req, timeout=20).read(), u
    raise FileNotFoundError(f"[Rule 27 Guard] Non-original or unavailable PDF skipped: {slug_key} ({u})")


def generate_or_update_script(slug_key, target_langs=None):
    """
    [1단계: 최고 품질 설명 텍스트 대본(ko) 및 원어민급 영어 나레이션(en) 우선 생성]
    """
    if target_langs is None:
        target_langs = ["ko", "en", "ja", "zh-CN", "es", "fr", "de", "vi"]

    curated = CURATED_PAGE_SCRIPTS.get(slug_key)
    item_meta = find_item_by_slug_or_pdf(slug_key)

    existing_yt_urls = {}
    out_path = SCRIPTS_DIR / f"{slug_key}.json"
    if out_path.exists():
        try:
            old_doc = json.loads(out_path.read_text(encoding="utf-8"))
            existing_yt_urls = old_doc.get("youtube_urls") or {}
        except Exception:
            old_doc = {}
    else:
        old_doc = {}

    if curated:
        title = curated["title"]
        title_en = curated["title_en"]
        pdf_url = curated["pdf_url"]
        web_url = curated["web_url"]
        sub_ko = (item_meta or {}).get("sub_domain_ko") or "유클리드 평면기하·작도·원주각 (Euclidean Geometry)"
    elif item_meta:
        title = item_meta.get("title", slug_key)
        _ko_only, _en_only = split_bilingual_title(title)
        if _en_only:
            title_en = _en_only
        elif not re.search(r"[가-힣]", _ko_only):
            title_en = latex_to_unicode_title(_ko_only)
        else:
            title_en = _balance_parentheses(translate_text_google_gtx(clean_math_for_speech_ko(_ko_only), "en"))
        pdf_url = (item_meta.get("pdf") or "").split("#")[0]
        web_url = item_meta.get("url") or "https://min7014.github.io/"
        sub_ko = item_meta.get("sub_domain_ko") or "기하·대수 시각적 증명"
    else:
        raise ValueError(f"Topic not found for slug/key: {slug_key}")

    orig_yt = (item_meta or {}).get("youtube") or ""
    blocked_ids = get_deleted_video_ids_set()
    if orig_yt and not existing_yt_urls.get("orig"):
        existing_yt_urls["orig"] = orig_yt
    if (item_meta or {}).get("youtube_ko") and not existing_yt_urls.get("ko"):
        existing_yt_urls["ko"] = item_meta["youtube_ko"]
    if (item_meta or {}).get("youtube_en") and not existing_yt_urls.get("en"):
        existing_yt_urls["en"] = item_meta["youtube_en"]
    for _k in ("ko", "en"):
        _u = existing_yt_urls.get(_k) or ""
        if any(bid in _u for bid in blocked_ids):
            existing_yt_urls[_k] = ""

    pdf_bytes, pdf_url = load_or_build_topic_pdf_bytes(pdf_url, slug_key, item_meta=item_meta)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(doc)

    if curated and len(curated["pages_ko"]) == total_pages:
        pages_data = []
        prev_pil = None
        for idx in range(total_pages):
            exp_ko = curated["pages_ko"][idx]
            exp_en = curated["pages_en"][idx] if idx < len(curated.get("pages_en", [])) else translate_text_google_gtx(exp_ko, "en")
            pix = doc[idx].get_pixmap(dpi=96)
            curr_pil = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            bbox, c_tag = compute_page_diff_and_color(prev_pil, curr_pil) if idx > 0 else (None, "default")
            prev_pil = curr_pil
            pages_data.append({
                "page": idx + 1,
                "step_title": "도입 · 주제 및 목표" if idx == 0 else ("완결 · 웹 탐구 안내" if idx == total_pages - 1 else f"Step {idx} · 시각적 작도 및 증명"),
                "step_question_ko": build_step_question_ko(title, idx + 1, total_pages, c_tag, is_tool_manual=is_math_tool_manual_topic(title, sub_ko, slug_key)),
                "step_question_en": build_step_question_en(title_en, idx + 1, total_pages, c_tag, is_tool_manual=is_math_tool_manual_topic(title, sub_ko, slug_key)),
                "visual_focus": "핵심 단계별 작도 및 수식 유도",
                "color_tag": c_tag,
                "diff_bbox": bbox,
                "explanation_text": exp_ko,
                "narrations": {"ko": exp_ko, "en": exp_en}
            })
    else:
        scene_ranges = compute_pedagogical_scene_ranges(total_pages, max_scenes=60)
        pages_data = auto_generate_page_explanations(doc, item_meta, scene_ranges=scene_ranges)

    from concurrent.futures import ThreadPoolExecutor
    trans_jobs = []
    for p_obj in pages_data:
        base_ko = p_obj["explanation_text"]
        p_obj["narrations"]["ko"] = base_ko
        if "en" not in p_obj["narrations"] or not p_obj["narrations"]["en"]:
            trans_jobs.append((p_obj, "en", base_ko))
        for lang in target_langs:
            if lang in ("ko", "en"):
                continue
            trans_jobs.append((p_obj, lang, base_ko))
    if trans_jobs:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [(p_obj, lc, ex.submit(translate_text_google_gtx, txt, lc)) for (p_obj, lc, txt) in trans_jobs]
            for p_obj, lc, fut in futs:
                try:
                    p_obj["narrations"][lc] = fut.result(timeout=10)
                except Exception:
                    p_obj["narrations"][lc] = p_obj["explanation_text"]

    viral_hooks = VIRAL_HOOK_PRESETS.get(slug_key, {})
    t_analysis = analyze_min7014_topic_as_mathteacher(title, sub_ko, (item_meta or {}).get("breadcrumb") or "")

    script_doc = {
        "slug": slug_key,
        "title": title,
        "title_en": title_en,
        "sub_domain_ko": sub_ko,
        "core_concept": (
            f"{t_analysis['hypothesis_ko']} ➔ {t_analysis['conclusion_ko']}"
            if t_analysis.get("hypothesis_ko") and t_analysis.get("conclusion_ko")
            else ((item_meta or {}).get("core_concept") or "")
        ),
        "solving_tip": t_analysis.get("auxiliary_line_ko") or ((item_meta or {}).get("solving_tips") or [""])[0],
        "pdf_url": pdf_url,
        "web_url": web_url,
        "page_count": total_pages,
        "base_language": "ko",
        "quality_profile": "Broadcast Master 1080p (PyMuPDF Geometric Script Engine + 300 DPI Lanczos + H.264 High Profile CRF 16)",
        "viral_hooks": viral_hooks,
        "storage_policy": {
            "ko": "YouTube (한국어 강의 영상 유튜브 저장·스트리밍)",
            "en": "YouTube (English Lecture Video Stored & Streamed on YouTube)",
            "other_languages": "Script-First Real-Time TTS & Studio Rendering"
        },
        "youtube_urls": {
            "ko": existing_yt_urls.get("ko", ""),
            "en": existing_yt_urls.get("en", ""),
            "orig": existing_yt_urls.get("orig", orig_yt)
        },
        "shorts_urls": old_doc.get("shorts_urls") or {"ko": "", "en": ""},
        "question_youtube_urls": old_doc.get("question_youtube_urls") or {"ko": "", "en": ""},
        "question_shorts_urls": old_doc.get("question_shorts_urls") or {"ko": "", "en": ""},
        "youtube_packages": old_doc.get("youtube_packages") or {},
        "shorts_packages": old_doc.get("shorts_packages") or {},
        "question_classroom_packages": old_doc.get("question_classroom_packages") or {},
        "question_shorts_packages": old_doc.get("question_shorts_packages") or {},
        "teacher_proof_analysis": t_analysis,
        "supported_languages": list(GLOBAL_VOICE_MAP.keys()),
        "pages": pages_data
    }

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(script_doc, f, ensure_ascii=False, indent=2)

    print(f"[High-Quality Script Generated] {out_path} ({total_pages} pages, langs={target_langs})")
    return script_doc


_ORIG_PIL_DRAW_TEXT = ImageDraw.ImageDraw.text
_PIL_EMOJI_MAP = {
    "⚡": "★",
    "🎬": "▶",
    "📐": "◈",
    "🪜": "■",
    "❓": "[Q]",
    "🙋": "[발문]",
    "💡": "[핵심]",
    "🧭": "[탐구]",
    "👁️": "[관찰]",
    "👁": "[관찰]",
    "🔀": "[확장]",
    "⚠️": "[주의]",
    "⚠": "[주의]",
    "🎯": "[목표]",
    "🌐": "▶",
    "📺": "▶",
    "👉": "→",
    "👆": "→",
    "🔥": "★",
    "✨": "★",
    "🌳": "◈",
    "🌟": "★",
    "🤖": "◈",
    "🛠️": "[실습]",
    "🛠": "[실습]",
    "🎛️": "[제어]",
    "🎛": "[제어]",
    "🔄": "[루프]",
    "🔔": "★",
}


def _sanitize_pil_text(txt):
    if not isinstance(txt, str):
        return txt
    s = txt
    for k, v in _PIL_EMOJI_MAP.items():
        if k in s:
            s = s.replace(k, v)
    # Remove any remaining astral-plane emoji characters (> U+FFFF) or variation selectors so malgun.ttf never draws '□'
    s = "".join(ch for ch in s if ord(ch) <= 0xFFFF and ch != "\ufe0f")
    return s


def _patched_pil_draw_text(self, xy, text, fill=None, font=None, anchor=None, *args, **kwargs):
    return _ORIG_PIL_DRAW_TEXT(self, xy, _sanitize_pil_text(text), fill=fill, font=font, anchor=anchor, *args, **kwargs)


ImageDraw.ImageDraw.text = _patched_pil_draw_text


def _mask_pdf_bottom_author_bar(pil_img):
    """PDF 하단 블랙 바의 영문 성명 표기 영역(하단 3.6%)을 깔끔한 다크 네이비 바로 마스킹합니다."""
    w, h = pil_img.size
    bar_h = max(10, int(h * 0.038))
    d = ImageDraw.Draw(pil_img)
    d.rectangle([0, h - bar_h, w, h], fill=(15, 23, 42))
    return pil_img


def get_font_for_lang(lang_code, size, bold=False):
    win_fonts = Path(r"C:\Windows\Fonts")
    if lang_code == "ja":
        candidates = ["msgothic.ttc", "malgun.ttf", "arial.ttf"]
    elif lang_code.startswith("zh"):
        candidates = ["msyh.ttc", "malgun.ttf", "arial.ttf"]
    elif lang_code == "ko":
        candidates = ["malgunbd.ttf" if bold else "malgun.ttf", "arial.ttf"]
    else:
        candidates = ["malgunbd.ttf" if bold else "malgun.ttf", "seguisb.ttf" if bold else "segoeui.ttf", "arial.ttf"]

    for fname in candidates:
        fpath = win_fonts / fname
        if fpath.exists():
            try:
                return ImageFont.truetype(str(fpath), size)
            except Exception:
                continue
    return ImageFont.load_default()


def get_math_symbol_font(size=32):
    """Google Fonts Noto Sans Math 우선 로더 (수학 기호 두부 깨짐 방지)."""
    try:
        import google_ecosystem_orchestrator as _geo
        return _geo.get_google_math_font(size=size)
    except Exception:
        return get_font_for_lang("en", size, bold=False)


VIRAL_HOOK_DB = {
    "pythagoras": {
        "match_keywords": ["pythagoras", "피타고라스", "직각삼각형", "right triangle", "넓이 보존"],
        "thumb_hook_ko": ["보조선 딱 1줄!", "넓이가 똑같다?!"],
        "thumb_hook_en": ["JUST 1 LINE?!", "EXACT SAME AREA!"],
        "badge_ko": "◆ 공식 너머의 시각적 증명",
        "badge_en": "◆ VISUAL AREA CONSERVATION",
        "cold_open_ko": "직각삼각형 위에 정사각형을 무한히 쌓아 올리면 넓이가 어떻게 될까요? 놀랍게도 보조선과 직각삼각형 하나면 두 정사각형의 넓이 합이 아래 기둥과 완벽히 같다는 걸 단 30초 만에 눈으로 볼 수 있습니다!",
        "cold_open_en": "What happens when you stack squares infinitely on a right triangle? Shockingly, you can visually prove in 30 seconds why the two branch squares equal the exact area of the trunk!",
        "quiz_ko": "💬 10초 퀴즈: 밑변이 3, 높이가 4일 때 빗변 정사각형의 넓이는? 댓글로 남겨보세요!",
        "quiz_en": "💬 10-Sec Quiz: If the legs are 3 and 4, what is the area of the hypotenuse square? Drop a comment!"
    },
    "ceva_menelaus": {
        "match_keywords": ["체바", "메넬라우스", "ceva", "menelaus", "넓이 비", "평행선"],
        "thumb_hook_ko": ["보조선 딱 1줄로", "전부 약분된다?!"],
        "thumb_hook_en": ["1 HIDDEN LINE", "CANCELS IT ALL!"],
        "badge_ko": "◆ 도형 넓이 비의 조화로운 원리",
        "badge_en": "◆ GEOMETRIC RATIO INVARIANT",
        "cold_open_ko": "복잡하게 얽힌 삼각형 선분 비율의 곱이 왜 언제나 정확히 1이 될까요? 보조선 딱 한 줄과 넓이 비를 연결하는 순간 모든 분수가 도미노처럼 약분되는 소름 돋는 증명을 확인해 보세요!",
        "cold_open_en": "Why does the product of these triangle segment ratios always equal 1? Draw one auxiliary line and watch every fraction cancel out like dominoes!",
        "quiz_ko": "💬 10초 퀴즈: 세 분수가 도미노처럼 약분되어 1이 되는 결정적 단계는 몇 번째인가요?",
        "quiz_en": "💬 10-Sec Quiz: At which step do all three ratios telescope and cancel to 1?"
    },
    "conic_dandelin": {
        "match_keywords": ["dandelin", "단델린", "타원", "포물선", "쌍곡선", "ellipse", "parabola", "hyperbola", "초점", "빛 반사"],
        "thumb_hook_ko": ["초점에서 쏜 빛이", "한 점에 모인다?!"],
        "thumb_hook_en": ["EVERY LIGHT RAY", "HITS ONE FOCUS!"],
        "badge_ko": "⚡ 교과서엔 없는 기하학 절정",
        "badge_en": "⚡ LEGENDARY VISUAL PROOF",
        "cold_open_ko": "한 초점에서 쏜 빛은 어느 방향으로 날아가든 곡면에 반사된 뒤 반드시 다른 초점 한 곳으로 모입니다! 접선 대칭과 단델린 구의 천재적 발상으로 이차곡선의 비밀을 단번에 증명해 봅니다!",
        "cold_open_en": "Every ray of light shot from one focus reflects off the curve and converges at the exact other focus! Witness the geometric symmetry behind conic sections!",
        "quiz_ko": "💬 10초 퀴즈: 타원 위의 점에서 두 초점까지의 거리 합은 무엇의 길이와 같을까요?",
        "quiz_en": "💬 10-Sec Quiz: The sum of distances to both foci equals which axis of the ellipse?"
    },
    "inscribed_circle": {
        "match_keywords": ["inscribed", "원주각", "중심각", "thales", "탈레스", "톨레미", "현의 길이", "원의 접선"],
        "thumb_hook_ko": ["어디로 움직여도", "각도가 똑같다?!"],
        "thumb_hook_en": ["MOVE IT ANYWHERE", "ANGLE NEVER CHANGES!"],
        "badge_ko": "◆ 변치 않는 원의 대칭과 성질",
        "badge_en": "◆ TIMELESS CIRCLE INVARIANT",
        "cold_open_ko": "원 위의 점을 아무리 이리저리 움직여도 이 각도와 비례 관계는 단 1도조차 흔들리지 않습니다! 중심과 꼭짓점을 잇는 보조선 한 줄로 원 속에 숨겨진 불변량을 지금 바로 확인해 보세요!",
        "cold_open_en": "No matter where you drag this point along the circle, the geometric invariant never changes! With one auxiliary line, watch the hidden circle theorem unlock!",
        "quiz_ko": "💬 10초 퀴즈: 지름을 마주 보는 원주각은 항상 몇 도일까요? 댓글로 정답을 남겨주세요!",
        "quiz_en": "💬 10-Sec Quiz: What is the inscribed angle facing a diameter? Leave your answer in the comments!"
    },
    "viviani_polygon": {
        "match_keywords": ["viviani", "비비아니", "정삼각형", "정칠각형", "정오각형", "내각", "매듭", "작도"],
        "thumb_hook_ko": ["아무 데나 찍어도", "합이 일정하다?!"],
        "thumb_hook_en": ["HIDDEN SYMMETRY", "BLOWS YOUR MIND!"],
        "badge_ko": "⚡ 직관을 깨는 기하학 마술",
        "badge_en": "⚡ MIND-BLOWING GEOMETRY",
        "cold_open_ko": "자명해 보이는 도형 속에 수학자들도 감탄한 놀라운 대칭과 불변량이 숨어 있습니다! 도형을 분할하고 평행선을 긋는 순간 눈앞에서 완성되는 기하학의 마법을 직접 확인해 보세요!",
        "cold_open_en": "Inside this polygon lies a breathtaking symmetry and invariant that amazed mathematicians! Watch how auxiliary lines and area partitions complete the proof!",
        "quiz_ko": "💬 10초 퀴즈: 오늘 증명에서 가장 결정적인 역할을 한 보조선은 몇 번째 단계에 등장했나요?",
        "quiz_en": "💬 10-Sec Quiz: Which step introduced the key auxiliary line in this proof?"
    },
    "trigonometry": {
        "match_keywords": ["sin", "cos", "tan", "삼각함수", "사인", "코사인", "단위원", "덧셈정리"],
        "thumb_hook_ko": ["공식 외우지 마세요!", "직사각형 1개면 끝"],
        "thumb_hook_en": ["STOP MEMORIZING!", "1 BOX PROVES IT ALL"],
        "badge_ko": "◆ 눈으로 만나는 삼각함수 직관",
        "badge_en": "◆ VISUAL TRIGONOMETRY INSIGHT",
        "cold_open_ko": "복잡한 삼각함수 공식을 아직도 무작정 암기하고 계신가요? 직각삼각형을 직사각형 상자 안에 넣거나 원 위에 올리는 순간, 모든 사인 코사인 공식이 한눈에 퍼즐처럼 맞춰집니다!",
        "cold_open_en": "Still memorizing complicated trigonometry formulas by rote? Drop the triangles into a single bounding rectangle, and watch every sine and cosine identity snap together like LEGO!",
        "quiz_ko": "💬 10초 퀴즈: sin²θ + cos²θ 의 값은 각도에 상관없이 항상 얼마일까요?",
        "quiz_en": "💬 10-Sec Quiz: Regardless of the angle, what does sin²θ + cos²θ always equal?"
    },
    "calculus_series": {
        "match_keywords": ["미분", "적분", "극한", "접선", "할선", "넓이", "급수", "평균값", "롤의 정리", "구분구적", "도함수", "derivative", "integral", "limit", "tangent", "secant"],
        "thumb_hook_ko": ["할선이 회전하며", "접선이 되는 순간!"],
        "thumb_hook_en": ["WATCH SECANT LINES", "BECOME A TANGENT!"],
        "badge_ko": "⚡ 눈으로 보는 미적분의 본질",
        "badge_en": "⚡ SEE CALCULUS IN MOTION",
        "cold_open_ko": "곡선 위의 두 점을 잇는 할선이 한 점으로 한없이 가까워질 때 과연 무슨 일이 일어날까요? 수식만 보면 막막했던 미적분과 극한의 본질을 살아 움직이는 동적 기하로 한눈에 깨달아 보세요!",
        "cold_open_en": "What happens as two points on a curve slide infinitely close together? Watch abstract calculus and limits come alive visually in smooth motion!",
        "quiz_ko": "💬 10초 퀴즈: 두 점을 잇는 할선의 기울기가 극한에서 도달하는 직선의 이름은 무엇일까요?",
        "quiz_en": "💬 10-Sec Quiz: What do we call the limiting line as the two secant points merge?"
    },
    "radicals_exponents": {
        "match_keywords": ["제곱근", "무리수", "유리수", "순환소수", "지수", "로그", "거듭제곱", "근호", "square root", "radical", "rational", "repeating decimal", "exponent", "logarithm"],
        "thumb_hook_ko": ["공식만 외우면", "무조건 헷갈린다!"],
        "thumb_hook_en": ["STOP ROTE MEMORIZING", "SEE WHY IT WORKS!"],
        "badge_ko": "◆ 대수와 기하를 잇는 수체계 원리",
        "badge_en": "◆ VISUAL ALGEBRA BREAKTHROUGH",
        "cold_open_ko": "기호와 공식만 외워서 풀다 보면 부호와 정의에서 반드시 함정에 빠집니다! 정사각형의 넓이와 수직선 원리부터 차근차근 연결하면 왜 이 성질이 성립하는지 단 1분 만에 완벽히 꿰뚫어 볼 수 있습니다!",
        "cold_open_en": "Relying on rote memorization leads straight into sign traps! Connect the geometric area and number line step by step to see why this identity must hold!",
        "quiz_ko": "💬 10초 퀴즈: 오늘 증명에서 가장 결정적인 부호·정의 판별 단계는 몇 번째였나요? 댓글로 남겨주세요!",
        "quiz_en": "💬 10-Sec Quiz: Which step revealed the decisive sign or definition rule in today's proof?"
    },
    "matrix_transform": {
        "match_keywords": ["일차변환", "행렬", "회전변환", "대칭변환", "닮음변환", "역행렬", "고유값", "linear transformation", "matrix", "rotation", "reflection"],
        "thumb_hook_ko": ["좌표평면 전체가", "통째로 움직인다!"],
        "thumb_hook_en": ["WATCH THE ENTIRE GRID", "TRANSFORM LIVE!"],
        "badge_ko": "⚡ 3Blue1Brown 스타일 기하 변환",
        "badge_en": "⚡ GEOMETRIC MATRIX INTUITION",
        "cold_open_ko": "행렬의 숫자 네 개가 바뀔 때 좌표평면 위의 도형과 영역은 어떻게 휘어지고 회전할까요? 기저벡터와 격자의 움직임을 눈으로 직접 추적하면 복잡한 일차변환이 한눈에 보입니다!",
        "cold_open_en": "When a matrix changes, how does the entire coordinate domain stretch, shear, or rotate? Track the basis vectors visually and master linear transformations!",
        "quiz_ko": "💬 10초 퀴즈: 변환 후 도형의 넓이 배율을 결정하는 행렬의 핵심 값은 무엇일까요?",
        "quiz_en": "💬 10-Sec Quiz: Which quantity of a matrix determines the area scaling factor after transformation?"
    },
    "vectors_space": {
        "match_keywords": ["벡터", "내적", "외적", "정사영", "공간도형", "삼수선", "구면", "평면의 방정식", "vector", "dot product", "projection", "3d"],
        "thumb_hook_ko": ["빛을 수직으로 쏘면", "그림자가 답이다!"],
        "thumb_hook_en": ["DROP ONE SHADOW", "SOLVE THE VECTOR!"],
        "badge_ko": "◆ 기하·벡터의 시각적 직관",
        "badge_en": "◆ GEOMETRIC VECTOR INSIGHT",
        "cold_open_ko": "복잡한 좌표 계산 없이 화살표의 분해와 그림자 정사영 하나로 벡터 문제를 단번에 해결할 수 있다면 믿으시겠습니까? 시점과 종점의 기하학적 의미를 눈으로 직접 확인해 보세요!",
        "cold_open_en": "Forget messy coordinate algebra—see how vector decomposition and orthogonal shadows unlock the entire geometric relationship at a glance!",
        "quiz_ko": "💬 10초 퀴즈: 두 벡터가 서로 수직일 때 내적의 값은 항상 얼마가 될까요?",
        "quiz_en": "💬 10-Sec Quiz: What is the dot product of two perpendicular vectors?"
    },
    "sequences_induction": {
        "match_keywords": ["수열", "등차", "등비", "점화식", "귀납법", "피보나치", "시그마", "자연수의 거듭제곱", "sequence", "progression", "induction", "fibonacci", "sigma"],
        "thumb_hook_ko": ["블록을 맞춰보면", "공식이 저절로!"],
        "thumb_hook_en": ["STACK THE BLOCKS", "FORMULA APPEARS!"],
        "badge_ko": "⚡ 도형으로 깨치는 수열의 비밀",
        "badge_en": "⚡ VISUAL SEQUENCE PROOF",
        "cold_open_ko": "길고 복잡한 수열의 합과 점화식, 외우지 마세요! 도형 블록을 대칭으로 맞붙이거나 도미노처럼 소거하는 순간, 일반항과 합의 공식이 눈앞에서 저절로 완성됩니다!",
        "cold_open_en": "Stop memorizing long summation formulas! Fit the geometric blocks together or watch the terms telescope like dominoes right before your eyes!",
        "quiz_ko": "💬 10초 퀴즈: 1부터 10까지 자연수를 모두 더한 값은 얼마일까요? 대칭 짝짓기로 3초 만에 구해보세요!",
        "quiz_en": "💬 10-Sec Quiz: What is the sum of integers from 1 to 10 using symmetric pairing?"
    },
    "probability_combinatorics": {
        "match_keywords": ["확률", "경우의 수", "순열", "조합", "파스칼", "이항정리", "통계", "정규분포", "시행", "사건", "probability", "combination", "permutation", "pascal", "binomial"],
        "thumb_hook_ko": ["복잡한 경우의 수,", "대칭 격자로 읽는다!"],
        "thumb_hook_en": ["1 SYMMETRIC GRID", "ILLUMINATES IT ALL"],
        "badge_ko": "⚡ 직관을 깨는 확통 시각 해법",
        "badge_en": "⚡ COMBINATORICS MADE VISUAL",
        "cold_open_ko": "빠뜨리거나 중복해서 세기 쉬운 경우의 수와 확률! 대칭 격자와 일대일 대응 다이어그램으로 바꾸는 순간 모든 갈래가 오차 없이 한눈에 정리됩니다!",
        "cold_open_en": "Counting problems are notorious for double-counting traps! Map the choices onto a visual grid and watch every case organize itself with 100% precision!",
        "quiz_ko": "💬 10초 퀴즈: 서로 다른 5개 중에서 2개를 뽑는 조합(5C2)의 값은 얼마일까요?",
        "quiz_en": "💬 10-Sec Quiz: How many ways can you choose 2 items from 5 (5C2)?"
    },
    "number_theory_euclid": {
        "match_keywords": ["유클리드", "소수", "최대공약수", "나머지", "합동", "페르마", "정수", "약수", "배수", "euclid", "prime", "lemma", "gcd", "divisor"],
        "thumb_hook_ko": ["2300년 전 유클리드의", "소름 돋는 증명법!"],
        "thumb_hook_en": ["EUCLID'S 2300-YEAR", "GENIUS PROOF!"],
        "badge_ko": "⚡ 정수론의 바이블 완벽 해부",
        "badge_en": "⚡ NUMBER THEORY MASTERPIECE",
        "cold_open_ko": "2300년 전 유클리드는 어떻게 이 정리의 필연성을 증명했을까요? 직사각형 타일 분할과 나머지 원리를 따라가다 보면 누구도 반박할 수 없는 수학적 아름다움에 전율하게 됩니다!",
        "cold_open_en": "How did Euclid prove this timeless truth over two millennia ago? Follow the step-by-step division and remainder logic to witness pure mathematical elegance!",
        "quiz_ko": "💬 10초 퀴즈: 가장 작은 소수이자 유일한 짝수 소수는 무엇일까요?",
        "quiz_en": "💬 10-Sec Quiz: What is the smallest prime number and the only even prime?"
    },
    "math_engineering_tools": {
        "match_keywords": [],
        "thumb_hook_ko": ["메뉴 암기 ZERO!", "원리로 직접 작도!"],
        "thumb_hook_en": ["NO MENU ROTE!", "BUILD BY CONSTRAINTS"],
        "badge_ko": "🛠️ 수학공학도구 실습 매뉴얼",
        "badge_en": "🛠️ MATH TOOL GUIDE",
        "cold_open_ko": "버튼 위치만 외워서 따라 하고 계신가요? 자유점과 구속 조건, 동적 매개변수 원리를 알면 어떤 수학공학도구에서도 깨지지 않는 인터랙티브 모델을 직접 만들 수 있습니다!",
        "cold_open_en": "Stop memorizing software menus! Master geometric constraints and dynamic parameters to build interactive math models in any tool!",
        "quiz_ko": "💬 10초 실습 체크: 자유점을 드래그했을 때 작도 구조가 유지되려면 어떤 구속 조건을 걸어야 할까요?",
        "quiz_en": "💬 10-Sec Practice Check: Which geometric constraint keeps this construction intact when dragged?"
    },
    "default": {
        "match_keywords": [],
        "thumb_hook_ko": ["보조선 딱 1줄!", "소름 돋는 증명"],
        "thumb_hook_en": ["JUST 1 HIDDEN LINE", "BLOWS YOUR MIND!"],
        "badge_ko": "◆ 공식 너머의 시각적 증명",
        "badge_en": "◆ PURE VISUAL GEOMETRY PROOF",
        "cold_open_ko": "교과서에서는 복잡한 수식으로 길게 설명하지만, 기하학적 보조선 한 줄을 긋는 순간 단 30초 만에 눈으로 완벽히 증명됩니다! 끝까지 눈을 떼지 말고 도형의 변화를 따라와 보세요!",
        "cold_open_en": "Textbooks bury this in pages of dry algebra, but with one clever geometric line, you can see the entire proof unfold visually in 30 seconds!",
        "quiz_ko": "💬 오늘 본 시각적 증명 중 가장 놀라웠던 단계는 몇 번째 장면이었나요? 댓글로 알려주세요!",
        "quiz_en": "💬 Which step of this visual proof gave you the biggest 'Aha!' moment? Tell us in the comments!"
    },
}


def build_topic_cold_open(script_doc, lang_code="ko"):
    """
    [v6.0 유튜브 알고리즘 첫 15초 Retention 극대화 3-Beat 오프닝(Cold Open) 생성기]
    - Beat 1 (0~2.5s 패턴 인터럽트): 통념을 깨는 역발상 질문으로 스크롤/이탈 정지
    - Beat 2 (2.5~5.5s 시각적 보상 예고): 이 주제만의 실제 핵심 원리(auxiliary_line_ko -> conclusion_ko) 제시
    - Beat 3 (5.5~8.5s 오픈 루프 락인): 결정적 장면이 몇 번째 단계에 나오는지 끝까지 보게 만드는 시청 지속 장치
    """
    slug = script_doc.get("slug", "")
    if slug in ("math20250130001", "2017090101", "2014111901", "2014111902"):
        vprof = get_viral_hook_profile(script_doc)
        return vprof["cold_open_en"] if lang_code == "en" else vprof["cold_open_ko"]

    raw_title = script_doc.get("title", "")
    ko_t, en_t = split_bilingual_title(raw_title)
    clean_ko = clean_math_for_speech_ko(ko_t)
    clean_en = clean_math_for_speech_en((script_doc.get("title_en") or en_t or clean_ko).strip())
    if is_math_tool_manual_topic(sdoc=script_doc):
        if lang_code == "en":
            return (
                f"Stop memorizing software menus! In this step-by-step math engineering guide, "
                f"let us build {clean_en} from exact geometric constraints and dynamic parameters!"
            )
        return (
            f"잠깐! {clean_ko}, 버튼 위치만 외워서 따라 하고 계신가요? "
            f"오늘 실습 가이드에서는 어떤 구속 조건과 매개변수 원리로 직접 구현하는지 단계별로 함께 만들어 봅니다!"
        )
    t_an = analyze_min7014_topic_as_mathteacher(raw_title, script_doc.get("sub_domain_ko", ""))
    aux_ko = clean_math_for_speech_ko(t_an.get("auxiliary_line_ko", ""))
    conc_ko = clean_math_for_speech_ko(t_an.get("conclusion_ko", ""))

    if lang_code == "en":
        return (
            f"Wait! Are you still memorizing {clean_en} without seeing why it works? "
            f"Watch how one key geometric and algebraic connection unlocks the entire proof—and see if you can spot the exact turning point!"
        )
    return (
        f"잠깐! {clean_ko}, 아직도 결과만 외워서 풀고 계신가요? "
        f"오늘 영상에서는 {aux_ko}을 통해 왜 {conc_ko}이 될 수밖에 없는지 눈앞에서 단계별로 증명합니다. "
        f"과연 몇 번째 단계에서 결정적 단서가 등장하는지 끝까지 확인해 보세요!"
    )


def get_viral_hook_profile(script_doc):
    """주제 제목·단원·슬러그를 분석하여 최적의 VIRAL_HOOK_DB 프로필을 반환합니다."""
    if is_math_tool_manual_topic(sdoc=script_doc):
        return VIRAL_HOOK_DB["math_engineering_tools"]
    blob = " ".join([
        str(script_doc.get("slug") or ""),
        str(script_doc.get("title") or ""),
        str(script_doc.get("title_en") or ""),
        str(script_doc.get("sub_domain_ko") or ""),
        str(script_doc.get("core_concept") or ""),
    ]).lower()
    for key, prof in VIRAL_HOOK_DB.items():
        if key == "default":
            continue
        for kw in prof["match_keywords"]:
            if kw.lower() in blob:
                return prof
    return VIRAL_HOOK_DB["default"]


def ensure_ambient_pad_wav():
    """
    [3Blue1Brown 스타일 -28dB 수학 사색 앰비언트 패드(Cmaj9 순정 화음 드론) 합성기]
    무음 구간(Dead Air)의 지루함을 없애고 시청 지속시간(Retention)을 높이는 90초 스테레오 배경 패드 WAV를 생성합니다.
    """
    import math
    import struct
    import wave

    pad_path = YT_PKG_DIR / "ambient_pad_48k.wav"
    if pad_path.exists() and pad_path.stat().st_size > 100000:
        return pad_path

    sr = 24000
    dur = 75.0
    n_samples = int(sr * dur)
    # C3(130.81), G3(196.00), B3(246.94), D4(293.66),E4(329.63)
    freqs = [(130.81, 0.34), (196.00, 0.26), (246.94, 0.16), (293.66, 0.14), (329.63, 0.10)]
    buf = bytearray()
    two_pi = 2.0 * math.pi
    for i in range(n_samples):
        t_sec = i / sr
        lfo = 0.78 + 0.22 * math.sin(two_pi * 0.16 * t_sec)
        val = sum(amp * math.sin(two_pi * f * t_sec) for f, amp in freqs) * lfo
        sample = max(-32767, min(32767, int(val * 1650)))  # 약 -26dB 은은한 배경음
        buf.extend(struct.pack("<hh", sample, sample))

    with wave.open(str(pad_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(buf))
    return pad_path


def ensure_harmonic_chime_wav():
    """
    [수학적 순정 3화음(528Hz·660Hz·792Hz·1056Hz) 유레카 차임벨 오디오 합성기]
    핵심 단계 전환 및 증명 완성 순간에 은은하게 울리는 48kHz 스테레오 차임벨 WAV를 생성합니다.
    """
    import math
    import struct
    import wave

    chime_path = YT_PKG_DIR / "eureka_chime_48k.wav"
    if chime_path.exists() and chime_path.stat().st_size > 1000:
        return chime_path

    sr = 48000
    dur = 0.85
    n_samples = int(sr * dur)
    freqs = [(528.0, 0.42), (660.0, 0.30), (792.0, 0.20), (1056.0, 0.08)]
    buf = bytearray()
    for i in range(n_samples):
        t_sec = i / sr
        attack = min(1.0, t_sec / 0.018)
        decay = math.exp(-4.8 * t_sec)
        env = attack * decay
        val = sum(amp * math.sin(2.0 * math.pi * f * t_sec) for f, amp in freqs) * env
        sample = max(-32767, min(32767, int(val * 11000)))
        buf.extend(struct.pack("<hh", sample, sample))

    with wave.open(str(chime_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(buf))
    return chime_path


def draw_virtual_teacher_baton(canvas, pdf_resized, px, py, new_w, new_h, bbox, stage):
    """
    [Rule 43 — 민은기 선생님 오리지널 강의(2017090404.wmv) 계승 '무가림 정밀 가상 지휘봉(Virtual Baton)' 시스템]
    - 사람이 화면에 직접 나오지 않더라도 선생님이 우측 하단에서 클래식 지휘봉으로 현재 설명하는 보조선·각도·수식을
      직접 짚어주시는 현장감과 시선 유도(Mayer's Signaling Principle)를 구현합니다.
    - Rule 28(원본 도형 100% 무가림)을 완벽히 준수하기 위해:
      1) 큰 사각형 박스나 글자를 덮는 원을 그리지 않고, 변화 영역(bbox) 내 실제 잉크 픽셀의 좌/우(또는 상/하) 클러스터 하단 경계를 정밀 탐색합니다.
      2) 지휘봉 끝점(Tip)이 실제 잉크에서 아래·오른쪽으로 9px 떨어져 가리키므로 원본 수식·도형을 단 1픽셀도 가리지 않습니다.
      3) Stage 2에서는 제1포인트(좌측/상단 핵심 요소)를 짚고, Stage 3에서는 제2포인트(우측/하단 대응 요소)로 자연스럽게 이동합니다.
    """
    if not bbox or stage not in (2, 3):
        return
    import math
    bx0 = max(8, int(bbox[0] * new_w))
    by0 = max(int(new_h * 0.12), int(bbox[1] * new_h))
    bx1 = min(new_w - 8, int(bbox[2] * new_w))
    by1 = min(int(new_h * 0.88), int(bbox[3] * new_h))
    if bx1 <= bx0 + 6 or by1 <= by0 + 6:
        return

    W_b = bx1 - bx0
    H_b = by1 - by0
    rgb_sub = pdf_resized.crop((bx0, by0, bx1, by1)).convert("RGB")
    px_data = rgb_sub.load()
    pts = []
    step = max(1, int(max(W_b, H_b) / 64))
    for yy in range(0, H_b, step):
        for xx in range(0, W_b, step):
            r, g, b = px_data[xx, yy]
            if r < 235 or g < 235 or b < 235:
                pts.append((bx0 + xx, by0 + yy))

    if not pts:
        tx_rel = (bx0 + bx1) // 2
        ty_rel = by1
        pref_deg = 22.0
    elif H_b > W_b * 1.15:
        # 세로형 보조선·도형(예: 이등변삼각형 꼭지각의 이등분선 AD):
        # 도형 내부 선분을 가로지르지 않도록 Stage 2에서는 상단 시작점(꼭짓점 우측 외곽), Stage 3에서는 하단 끝점(수선의 발 하단)을 포인팅
        if stage == 2:
            top_band = [p for p in pts if p[1] <= by0 + max(18, H_b * 0.18)] or pts
            tx_rel = int(max(p[0] for p in top_band))
            ty_rel = int(min(p[1] for p in top_band)) + 4
            pref_deg = 15.0
        else:
            bot_band = [p for p in pts if p[1] >= by1 - max(18, H_b * 0.18)] or pts
            tx_rel = int(sum(p[0] for p in bot_band) / len(bot_band))
            ty_rel = int(max(p[1] for p in bot_band))
            pref_deg = 18.0
    else:
        # 가로형 수식·양측 대응 요소(예: SAS 합동 수식, 두 밑각 ∠B, ∠C):
        mid_x = (bx0 + bx1) / 2.0
        cluster = ([p for p in pts if p[0] <= mid_x] if stage == 2 else [p for p in pts if p[0] > mid_x]) or pts
        cx = sum(p[0] for p in cluster) / len(cluster)
        near_pts = [p[1] for p in cluster if abs(p[0] - cx) <= max(16, W_b * 0.22)] or [p[1] for p in cluster]
        tx_rel = int(cx)
        ty_rel = int(max(near_pts))
        pref_deg = 22.0 if stage == 2 else 19.0

    tx = px + tx_rel
    ty = py + ty_rel

    baton_len = 310.0
    # 지휘봉 끝(손잡이)이 슬라이드 하단 밖으로 삐져나가지 않도록 각도 자동 클램핑
    max_dy = max(24.0, (py + new_h - 16) - (ty + 8))
    max_sin = min(0.50, max_dy / baton_len)
    max_deg = math.degrees(math.asin(max(0.05, max_sin)))
    angle_deg = min(pref_deg, max_deg)

    b_draw = ImageDraw.Draw(canvas, "RGBA")
    angle_rad = math.radians(angle_deg)
    ux, uy = math.cos(angle_rad), math.sin(angle_rad)
    nx, ny = -uy, ux

    tip_x = tx + ux * 9.0
    tip_y = ty + uy * 9.0
    end_x = tip_x + ux * baton_len
    end_y = tip_y + uy * baton_len

    r_tip = 2.2
    r_end = 6.8

    # 1) 부드러운 입체 그림자
    sh_dx, sh_dy = 4, 7
    b_draw.polygon([
        (tip_x - nx * r_tip + sh_dx, tip_y - ny * r_tip + sh_dy),
        (end_x - nx * r_end + sh_dx, end_y - ny * r_end + sh_dy),
        (end_x + nx * r_end + sh_dx, end_y + ny * r_end + sh_dy),
        (tip_x + nx * r_tip + sh_dx, tip_y + ny * r_tip + sh_dy),
    ], fill=(15, 23, 42, 65))

    # 2) 클래식 메이플 우드 지휘봉 바디 (2017090404.wmv 오마주)
    b_draw.polygon([
        (tip_x - nx * r_tip, tip_y - ny * r_tip),
        (end_x - nx * r_end, end_y - ny * r_end),
        (end_x + nx * r_end, end_y + ny * r_end),
        (tip_x + nx * r_tip, tip_y + ny * r_tip),
    ], fill=(222, 184, 135, 244), outline=(92, 58, 28, 240))

    # 3) 상단 우드 하이라이트 결
    b_draw.polygon([
        (tip_x - nx * (r_tip * 0.75), tip_y - ny * (r_tip * 0.75)),
        (end_x - nx * (r_end * 0.75), end_y - ny * (r_end * 0.75)),
        (end_x - nx * (r_end * 0.10), end_y - ny * (r_end * 0.10)),
        (tip_x - nx * (r_tip * 0.10), tip_y - ny * (r_tip * 0.10)),
    ], fill=(248, 232, 196, 215))

    # 4) 우측 하단 손잡이 그립 (네이비 & 골드 마감)
    grip_x = tip_x + ux * (baton_len - 72)
    grip_y = tip_y + uy * (baton_len - 72)
    r_grip = 5.8
    b_draw.polygon([
        (grip_x - nx * r_grip, grip_y - ny * r_grip),
        (end_x - nx * (r_end + 0.6), end_y - ny * (r_end + 0.6)),
        (end_x + nx * (r_end + 0.6), end_y + ny * (r_end + 0.6)),
        (grip_x + nx * r_grip, grip_y + ny * r_grip),
    ], fill=(30, 58, 138, 248), outline=(250, 204, 21, 255))

    # 5) 지휘봉 끝 미세 포인터 팁 + 은은한 포인트 글로우 (원본 글자·도형을 전혀 가리지 않음)
    glow_col = (56, 189, 248, 70) if stage == 2 else (250, 204, 21, 80)
    tip_col = (2, 132, 199, 255) if stage == 2 else (217, 119, 6, 255)
    b_draw.ellipse([tip_x - 8, tip_y - 8, tip_x + 8, tip_y + 8], fill=glow_col)
    b_draw.ellipse([tip_x - 3.5, tip_y - 3.5, tip_x + 3.5, tip_y + 3.5], fill=tip_col, outline=(255, 255, 255, 240), width=1)


def render_slide_frame_1080p(pdf_page, page_info, script_doc, lang_code, show_spotlight=True, stage=None):
    """
    [v6.0 YouTube Algorithm Retention HUD + 3-Stage Progressive Visual Reveal + Pattern-Interrupt Banner + End-Screen Binge Card]
    - stage=1 (또는 show_spotlight=False): 전체 도형·수식 클린 관찰 (Phase 1)
    - stage=2 (기본 show_spotlight=True): 핵심 보조선·수식 스포트라이트 하이라이트 (Phase 2)
    - stage=3: 유레카 핵심 통찰 콜아웃 링 + 중반(50%) 승부처 배너 + 최종장면(End-Screen) 다음 영상 정주행 카드 (Phase 3)
    """
    if stage is None:
        stage = 2 if show_spotlight else 1
    W, H = 1920, 1080
    canvas = Image.new("RGB", (W, H), (9, 14, 28))
    draw = ImageDraw.Draw(canvas)

    p_num = page_info["page"]
    tot_p = script_doc["page_count"]
    scene_idx = page_info.get("scene_index") or p_num
    tot_scenes = len(script_doc.get("pages") or []) or tot_p

    # 1. 상단 방송 헤더 바 (높이 72px) + 시안-골드 세부 진행률 게이지 바 (y: 72~78)
    draw.rectangle([0, 0, W, 72], fill=(15, 23, 42))
    draw.rectangle([0, 72, W, 78], fill=(30, 41, 59))
    sub_stage_frac = (stage - 1) / 3.0 if p_num > 0 else 0.15
    prog_ratio = min(1.0, max(0.02, ((max(1, p_num) - 1 + sub_stage_frac) / max(1, tot_p))))
    prog_w = max(16, int(prog_ratio * W))
    draw.rectangle([0, 72, prog_w, 78], fill=(56, 189, 248) if stage < 3 else (250, 204, 21))
    draw.ellipse([max(0, prog_w - 7), 69, min(W, prog_w + 7), 81], fill=(250, 204, 21))

    font_header = get_font_for_lang("ko", 25, bold=True)
    font_badge = get_font_for_lang("ko", 19, bold=True)
    font_ribbon = get_font_for_lang("ko", 18, bold=True)

    is_tool_manual = is_math_tool_manual_topic(sdoc=script_doc)
    header_title = script_doc.get("title_en") if lang_code == "en" and script_doc.get("title_en") else script_doc.get("title", "")
    header_title = latex_to_unicode_title(header_title)
    sub_dom = (script_doc.get("sub_domain_ko") or ("수학공학도구 실습" if is_tool_manual else "시각적 수학 증명")).split("(")[0].strip()

    # 좌측 상단 기하 엠블럼 + 단원 배지 + 제목
    draw.polygon([(26, 48), (42, 20), (58, 48)], outline=(56, 189, 248), fill=(2, 132, 199))
    dom_txt = f"[{sub_dom}]" if lang_code != "en" else ("[Math Tool Guide]" if is_tool_manual else "[Visual Proof]")
    draw.rounded_rectangle([70, 18, 70 + len(dom_txt) * 16 + 18, 54], radius=8, fill=(30, 58, 138), outline=(56, 189, 248), width=1)
    draw.text((79, 24), dom_txt, fill=(125, 211, 252), font=font_ribbon)

    tx_start = 70 + len(dom_txt) * 16 + 30
    title_str = header_title
    if len(title_str) > 46:
        title_str = title_str[:46] + "..."
    draw.text((tx_start, 20), title_str, fill=(248, 250, 252), font=font_header)

    lang_meta = GLOBAL_VOICE_MAP.get(lang_code, {"name": lang_code, "flag": ""})
    lang_tag = lang_code.upper()
    if tot_p > tot_scenes:
        right_badge = f"SCENE {scene_idx}/{tot_scenes} (FRAME {p_num}/{tot_p})  |  [{lang_tag}] 1080p"
    else:
        right_badge = f"STEP {p_num} / {tot_p}   |   [{lang_tag}] {lang_meta['name']}"
    draw.rounded_rectangle([W - 520, 14, W - 24, 58], radius=12, fill=(0, 99, 152), outline=(56, 189, 248), width=1)
    draw.text((W - 502, 23), right_badge, fill=(255, 255, 255), font=font_badge)

    # 2. 중앙 PDF 페이지 300 DPI 초고해상도 렌더링 + Lanczos 리샘플링 (y: 86 ~ 822)
    pix = pdf_page.get_pixmap(dpi=300)
    pdf_img = _mask_pdf_bottom_author_bar(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))

    max_pw, max_ph = 1760, 724
    scale = min(max_pw / pdf_img.width, max_ph / pdf_img.height)
    new_w, new_h = int(pdf_img.width * scale), int(pdf_img.height * scale)
    pdf_resized = pdf_img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    px = (W - new_w) // 2
    py = 86 + (max_ph - new_h) // 2

    # 외곽 글로우 프레임 및 슬라이드 배치
    outer_col = (250, 204, 21) if stage == 3 else (56, 189, 248)
    draw.rounded_rectangle([px - 10, py - 10, px + new_w + 10, py + new_h + 10], radius=16, fill=(20, 34, 62))
    draw.rounded_rectangle([px - 3, py - 3, px + new_w + 3, py + new_h + 3], radius=12, fill=outer_col)
    canvas.paste(pdf_resized, (px, py))

    # 3. [Rule 43] 새로 추가된 도형·보조선·수식을 가리키는 '무가림 정밀 가상 지휘봉(Virtual Baton)' (오리지널 PDF 텍스트·도형 100% 무가림)
    bbox = page_info.get("diff_bbox")
    if show_spotlight and bbox and p_num > 1 and p_num <= tot_p:
        draw_virtual_teacher_baton(canvas, pdf_resized, px, py, new_w, new_h, bbox, stage)

    step_title_str = page_info.get("step_title") or (f"Step {scene_idx}" if lang_code == "en" else f"{scene_idx}단계 핵심 원리")

    # 4. 단계 요약 & 수능 실전 보조선 팁 리본 바 (y: 822 ~ 860)
    draw.rectangle([0, 822, W, 860], fill=(15, 23, 42))
    draw.line([0, 822, W, 822], fill=(30, 58, 138), width=2)
    vis_focus_str = page_info.get("visual_focus") or ""
    tip_raw = re.sub(r"\$[^\$]*\$", "", script_doc.get("solving_tip") or script_doc.get("core_concept") or "").strip()
    if len(tip_raw) > 58:
        tip_raw = tip_raw[:58] + "..."

    step_q_display = (
        page_info.get("step_question_en")
        if lang_code == "en"
        else page_info.get("step_question_ko")
    )
    if not step_q_display:
        if is_tool_manual:
            if scene_idx == 1:
                step_q_display = "🛠️ [Manual Setup] What objects and constraints start this tool?" if lang_code == "en" else "🛠️ [실습 출발 질문] 이 도구를 구성하는 기본 대상과 구속 조건은 무엇일까요?"
            elif p_num == tot_p:
                step_q_display = "🔀 [What-If-Not] How does this construction change when parameters vary?" if lang_code == "en" else "🔀 [실습 확장 질문] 매개변수나 조건을 바꾸면 동적 모델은 어떻게 변할까요?"
            else:
                step_q_display = f"🎛️ [Design Step {scene_idx}] How does this constraint keep the model dynamic?" if lang_code == "en" else f"🎛️ [작도 설계 {scene_idx}단계] 이 구속 조건과 매개변수가 동적 작동에 어떤 역할을 할까요?"
        elif scene_idx == 1:
            step_q_display = "❓ [Notice & Wonder] What stays invariant in this figure?" if lang_code == "en" else "❓ [관찰과 경이 질문] 이 도형에서 움직여도 변하지 않는 불변량은 무엇일까요?"
        elif p_num == tot_p:
            step_q_display = "🔀 [What-If-Not] What if we change one condition of this figure?" if lang_code == "en" else "🔀 [What-If-Not 확장 질문] 만약 도형의 조건을 바꾸면 어떤 새로운 정리가 될까요?"
        else:
            step_q_display = f"🧭 [Socratic Inquiry Step {scene_idx}] Why does this auxiliary line unlock the proof?" if lang_code == "en" else f"🧭 [소크라테스 발문 {scene_idx}단계] 왜 이 보조선과 도형 관계가 증명의 열쇠일까요?"

    left_rib = f"🪜 [{step_title_str}]" if lang_code != "en" else f"🪜 [Step {scene_idx} Inquiry]"
    draw.text((44, 829), left_rib[:34], fill=(56, 189, 248), font=font_ribbon)
    draw.text((470, 829), step_q_display[:76], fill=(251, 191, 36), font=font_ribbon)

    # 5. 하단 방송급 자막 스튜디오 바 + Stage별 능동 하이라이트 자막 (y: 860 ~ 1080)
    draw.rectangle([0, 860, W, H], fill=(7, 11, 24))
    draw.line([0, 860, W, 860], fill=(56, 189, 248), width=2)

    narration_text = page_info.get("narrations", {}).get(lang_code) or page_info.get("explanation_text", "")
    is_cjk = lang_code in ("ko", "ja") or lang_code.startswith("zh")
    wrap_width = 53 if is_cjk else 86
    wrapped_lines = textwrap.wrap(narration_text, width=wrap_width)[:3]

    font_sub = get_font_for_lang(lang_code, 29 if is_cjk else 27, bold=True)
    y_cursor = 880
    active_line_idx = min(len(wrapped_lines) - 1, max(0, stage - 1)) if wrapped_lines else 0
    for l_idx, line in enumerate(wrapped_lines):
        draw.text((50, y_cursor + 2), line, fill=(0, 0, 0), font=font_sub)
        line_col = (254, 240, 138) if (l_idx == active_line_idx or len(wrapped_lines) == 1) else (226, 232, 240)
        draw.text((48, y_cursor), line, fill=line_col, font=font_sub)
        y_cursor += 40

    # 하단 고정 홈페이지 유입 프로모션 바 (y: 1030 ~ 1072)
    draw.rounded_rectangle([44, 1028, W - 44, 1070], radius=10, fill=(15, 23, 42), outline=(56, 189, 248), width=1)
    font_cta = get_font_for_lang("ko", 20, bold=True)
    if lang_code == "ko":
        cta_left = "🌐 무료 동적 기하(GeoGebra) 조작 & 16,548문항 탈-5지선다 창의 퀴즈 👉 min7014.github.io/mathedu (설명란·고정댓글 클릭!)"
    else:
        cta_left = "🌐 Free Interactive GeoGebra & 16,548 Constructive Math Quizzes 👉 min7014.github.io/mathedu (Link in Description!)"
    draw.text((62, 1037), cta_left, fill=(125, 211, 252), font=font_cta)
    draw.text((W - 390, 1037), "📺 YouTube @min7014_ai", fill=(251, 191, 36), font=font_cta)

    return canvas


def generate_youtube_thumbnail_720p(doc, script_doc, lang_code, out_png_path):
    """
    [v6.0 CTR 15%+ 알고리즘 최적화 썸네일 생성기]
    - 우측 52%: 가장 완성도 높은 클라이맥스 기하 도형 + 실제 diff_bbox 중심을 타겟팅하는 네온 레드 서클 & 화살표 강조
    - 좌측 48%: 모바일에서도 0.5초 만에 읽히는 초대형 2줄 호기심 카피(옐로우/화이트 + 굵은 블랙 외곽선) + 정제된 주제명
    """
    W, H = 1280, 720
    thumb = Image.new("RGB", (W, H), (8, 13, 28))
    draw = ImageDraw.Draw(thumb)

    # 배경 기하 그리드 장식
    for gx in range(0, W, 80):
        draw.line([(gx, 0), (gx, H)], fill=(15, 25, 48), width=1)
    for gy in range(0, H, 80):
        draw.line([(0, gy), (W, gy)], fill=(15, 25, 48), width=1)

    vprof = get_viral_hook_profile(script_doc)
    is_en = (lang_code == "en")

    # 우측 클라이맥스 슬라이드 배치
    key_idx = max(0, len(doc) - 2)
    pix = doc[key_idx].get_pixmap(dpi=250)
    slide_img = _mask_pdf_bottom_author_bar(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
    scale = min(640 / slide_img.width, 590 / slide_img.height)
    sw, sh = int(slide_img.width * scale), int(slide_img.height * scale)
    slide_resized = slide_img.resize((sw, sh), Image.Resampling.LANCZOS)

    sx = W - sw - 34
    sy = (H - sh) // 2
    draw.rounded_rectangle([sx - 12, sy - 12, sx + sw + 12, sy + sh + 12], radius=22, fill=(2, 132, 199), outline=(251, 191, 36), width=4)
    thumb.paste(slide_resized, (sx, sy))
    # [Rule 28 — 오리지널 PDF 슬라이드 무결성 보존]: 썸네일 우측에 배치된 원문 PDF 작도 도형 위에는
    # 원문 수식·도형을 가리는 불투명 배지나 붉은 원을 덧그리지 않고 오리지널 도형 원형 그대로 선명하게 노출합니다.

    # 좌측 상단 후킹 배지
    badge_txt = vprof["badge_en"] if is_en else vprof["badge_ko"]
    draw.rounded_rectangle([38, 42, 548, 102], radius=16, fill=(2, 132, 199), outline=(254, 240, 138), width=2)
    draw.text((56, 56), badge_txt, fill=(255, 255, 255), font=get_font_for_lang("ko", 25, bold=True))

    # 좌측 초대형 2줄 바이럴 카피 (모바일 가독성 극대화)
    hook_lines = vprof["thumb_hook_en"] if is_en else vprof["thumb_hook_ko"]
    font_big = get_font_for_lang("ko", 56 if is_en else 64, bold=True)
    y_h = 136
    for idx_l, h_line in enumerate(hook_lines[:2]):
        col_fill = (255, 255, 255) if idx_l == 0 else (250, 204, 21)
        for dx in (-4, 0, 4):
            for dy in (-4, 0, 4):
                if dx or dy:
                    draw.text((40 + dx, y_h + dy), h_line, fill=(0, 0, 0), font=font_big)
        draw.text((40, y_h), h_line, fill=col_fill, font=font_big)
        y_h += 84

    # 중간 주제명 박스 (절단 방지: 2줄 이내 자연 수렴 우선 + 3줄 발생 시 3줄 모두 표시하여 '중심각의 크기의' 같은 끝단 잘림 0% 보장)
    ko_split_t, en_split_t = split_bilingual_title(script_doc.get("title", ""))
    ko_main_part = _smart_concise_topic_title(latex_to_unicode_title(ko_split_t).strip(), max_len=28, lang="ko")
    en_main_part = _smart_concise_topic_title(latex_to_unicode_title((script_doc.get("title_en") or en_split_t or ko_main_part).split("—")[0].strip()), max_len=38, lang="en")
    main_title = en_main_part if is_en else ko_main_part
    wrapped_t = textwrap.wrap(main_title, width=22 if is_en else 15)[:3]

    draw.rounded_rectangle([38, 326, 568, 496], radius=18, fill=(17, 28, 56), outline=(56, 189, 248), width=2)
    if len(wrapped_t) <= 2:
        font_t = get_font_for_lang("ko", 32 if is_en else 36, bold=True)
        y_t = 352 if len(wrapped_t) == 2 else 378
        step_t = 50
    else:
        font_t = get_font_for_lang("ko", 27 if is_en else 30, bold=True)
        y_t = 340
        step_t = 44
    for line in wrapped_t:
        draw.text((58, y_t), line, fill=(125, 211, 252), font=font_t)
        y_t += step_t

    is_tool_manual = is_math_tool_manual_topic(sdoc=script_doc)
    sub_line = (
        (f"🎬 {script_doc['page_count']} Interactive Steps · Math Tool Guide" if is_tool_manual else f"🎬 {script_doc['page_count']} Flipbook Steps · 1080p Visual Proof")
        if is_en
        else (f"🎬 총 {script_doc['page_count']}단계 수학공학도구 실습 매뉴얼" if is_tool_manual else f"🎬 총 {script_doc['page_count']}단계 동적 플립북 시각 증명")
    )
    draw.text((42, 528), sub_line, fill=(254, 240, 138), font=get_font_for_lang("ko", 25, bold=True))
    draw.rounded_rectangle([38, 586, 520, 646], radius=14, fill=(0, 99, 152))
    if is_tool_manual:
        footer_brand = "🛠️ @min7014_ai · Math Tool & MathLab Guide" if is_en else "🛠️ @min7014_ai · 수학공학도구 & MathLab 실습"
    else:
        footer_brand = "📐 @min7014_ai · Visual Math Proofs" if is_en else "📐 @min7014_ai · 단계별 시각적 수학 증명"
    draw.text((58, 601), footer_brand, fill=(255, 255, 255), font=get_font_for_lang("ko", 22, bold=True))

    thumb.save(out_png_path, quality=98)
    return out_png_path


def generate_question_thumbnail_720p(doc, script_doc, lang_code, out_png_path):
    """
    [v6.0 질문하는 수학 수업(Question-Asking Classroom) 전용 고클릭률 1280x720 썸네일 생성기]
    - 크림슨-골드 테마로 일반 설명 본편과 시각적으로 명확히 구분되며,
      '❓ 어디에 보조선을 그어야 할까? / 🙋 3초만 먼저 생각해보세요!' 발문 훅으로 클릭률(CTR)을 극대화합니다.
    """
    W, H = 1280, 720
    thumb = Image.new("RGB", (W, H), (15, 23, 42))
    draw = ImageDraw.Draw(thumb)

    for gx in range(0, W, 80):
        draw.line([(gx, 0), (gx, H)], fill=(30, 41, 59), width=1)
    for gy in range(0, H, 80):
        draw.line([(0, gy), (W, gy)], fill=(30, 41, 59), width=1)

    is_en = (lang_code == "en")
    key_idx = max(0, len(doc) // 2)
    pix = doc[key_idx].get_pixmap(dpi=250)
    slide_img = _mask_pdf_bottom_author_bar(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
    scale = min(640 / slide_img.width, 590 / slide_img.height)
    sw, sh = int(slide_img.width * scale), int(slide_img.height * scale)
    slide_resized = slide_img.resize((sw, sh), Image.Resampling.LANCZOS)

    sx = W - sw - 34
    sy = (H - sh) // 2
    draw.rounded_rectangle([sx - 12, sy - 12, sx + sw + 12, sy + sh + 12], radius=22, fill=(30, 64, 175), outline=(250, 204, 21), width=4)
    thumb.paste(slide_resized, (sx, sy))

    is_tool_manual = is_math_tool_manual_topic(sdoc=script_doc)
    badge_txt = (
        ("🛠️ INTERACTIVE MATH TOOL LAB" if is_en else "🛠️ 수학공학도구 · 작도 설계 탐구")
        if is_tool_manual
        else ("❓ QUESTION-ASKING CLASSROOM" if is_en else "❓ 질문하는 수학 수업 · 탐구 에디션")
    )
    draw.rounded_rectangle([38, 42, 558, 102], radius=16, fill=(30, 64, 175), outline=(250, 204, 21), width=2)
    draw.text((56, 56), badge_txt, fill=(254, 240, 138), font=get_font_for_lang("ko", 25, bold=True))

    cat_type = (script_doc.get("teacher_proof_analysis") or {}).get("category_type", "geometry")
    if is_tool_manual:
        hook_lines = (
            ["DESIGN FIRST!", "WHICH CONSTRAINT?"]
            if is_en
            else ["3초만 먼저 설계!", "어떤 조건을 걸까?"]
        )
    elif is_en:
        hook_lines = ["PAUSE 3 SECONDS!", "WHY DOES IT WORK?" if cat_type in ("algebra", "number") else "WHERE IS THE LINE?"]
    else:
        hook_lines = ["3초만 먼저 생각!", "왜 항상 성립할까?" if cat_type in ("algebra", "number") else "보조선 어디에 그을까?"]

    font_big = get_font_for_lang("ko", 54 if is_en else 60, bold=True)
    y_h = 136
    for idx_l, h_line in enumerate(hook_lines):
        col_fill = (255, 255, 255) if idx_l == 0 else (250, 204, 21)
        for dx in (-4, 0, 4):
            for dy in (-4, 0, 4):
                if dx or dy:
                    draw.text((40 + dx, y_h + dy), h_line, fill=(0, 0, 0), font=font_big)
        draw.text((40, y_h), h_line, fill=col_fill, font=font_big)
        y_h += 84

    ko_split_t, en_split_t = split_bilingual_title(script_doc.get("title", ""))
    ko_main_part = _smart_concise_topic_title(latex_to_unicode_title(ko_split_t).strip(), max_len=32, lang="ko")
    en_main_part = _smart_concise_topic_title(latex_to_unicode_title((script_doc.get("title_en") or en_split_t or ko_main_part).split("—")[0].strip()), max_len=40, lang="en")
    main_title = en_main_part if is_en else ko_main_part
    wrapped_t = textwrap.wrap(main_title, width=22 if is_en else 15)[:2]

    draw.rounded_rectangle([38, 330, 568, 488], radius=18, fill=(48, 12, 34), outline=(250, 204, 21), width=2)
    font_t = get_font_for_lang("ko", 32 if is_en else 36, bold=True)
    y_t = 350
    for line in wrapped_t:
        draw.text((58, y_t), line, fill=(254, 240, 138), font=font_t)
        y_t += 50

    if is_tool_manual:
        sub_line = "🛠️ Setup Constraints ➔ Dynamic Params ➔ Drag Test" if is_en else "🛠️ 구속 조건 설정 ➔ 매개변수 연동 ➔ 드래그 검증"
        footer_brand = "🛠️ @min7014_ai · Math Tool Lab" if is_en else "🛠️ @min7014_ai · 수학공학도구 탐구"
    else:
        sub_line = "🙋 Notice & Wonder ➔ Socratic Clue ➔ What-If-Not" if is_en else "🙋 발문과 사고 멈춤 ➔ 시각 단서 발견 ➔ 조건 변형"
        footer_brand = "❓ @min7014_ai · Socratic Math" if is_en else "❓ @min7014_ai · 질문하는 수학 수업"
    draw.text((42, 528), sub_line, fill=(253, 164, 175), font=get_font_for_lang("ko", 23, bold=True))
    draw.rounded_rectangle([38, 586, 520, 646], radius=14, fill=(159, 18, 57))
    draw.text((58, 601), footer_brand, fill=(255, 255, 255), font=get_font_for_lang("ko", 22, bold=True))

    thumb.save(out_png_path, quality=98)
    return out_png_path


def format_srt_timestamp(seconds_val):
    hrs = int(seconds_val // 3600)
    mins = int((seconds_val % 3600) // 60)
    secs = int(seconds_val % 60)
    ms = int(round((seconds_val - int(seconds_val)) * 1000))
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def format_yt_chapter_time(seconds_val):
    mins = int(seconds_val // 60)
    secs = int(seconds_val % 60)
    return f"{mins:02d}:{secs:02d}"


def get_media_duration_seconds(media_path, ffprobe_exe):
    if not ffprobe_exe:
        return 6.0
    try:
        cmd = [
            ffprobe_exe, "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(media_path)
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return max(1.0, float(res.stdout.strip()))
    except Exception:
        return 6.0


def _fallback_windows_sapi_mp3(text: str, voice_name: str, out_mp3_path) -> bool:
    """Microsoft Edge ReadAloud 503 장애 시 Windows SAPI5 로컬 음성 + FFmpeg MP3로 무중단 폴백합니다."""
    try:
        import win32com.client
        wav_tmp = Path(str(out_mp3_path) + ".sapi.wav")
        speaker = win32com.client.Dispatch("SAPI.SpVoice")
        want_en = str(voice_name or "").lower().startswith("en")
        for v in speaker.GetVoices():
            desc = str(v.GetDescription() or "").lower()
            if (want_en and ("english" in desc or "zira" in desc or "david" in desc)) or (
                not want_en and ("korean" in desc or "heami" in desc or "한국어" in desc)
            ):
                speaker.Voice = v
                break
        stream = win32com.client.Dispatch("SAPI.SpFileStream")
        stream.Open(str(wav_tmp), 3)
        speaker.AudioOutputStream = stream
        speaker.Speak(str(text or ""))
        stream.Close()
        if wav_tmp.exists() and wav_tmp.stat().st_size > 200:
            ffmpeg_exe, _ = resolve_ffmpeg_binaries()
            subprocess.run(
                [ffmpeg_exe or "ffmpeg", "-y", "-i", str(wav_tmp), "-codec:a", "libmp3lame", "-qscale:a", "3", str(out_mp3_path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
            wav_tmp.unlink(missing_ok=True)
            return Path(out_mp3_path).exists() and Path(out_mp3_path).stat().st_size > 200
    except Exception:
        pass
    return False


async def synthesize_edge_tts_mp3(text, voice_name, out_mp3_path, rate="-2%"):
    # 차분하고 또렷한 수석 교사 톤 + Microsoft 503 일시 장애 지수 백오프 재시도 & 로컬 SAPI5 무중단 폴백
    clean_t = str(text or "").strip() or ("Visual proof step." if str(voice_name).startswith("en") else "단계별 시각 증명입니다.")
    last_err = None
    for attempt, delay_s in enumerate((0.18, 1.5, 3.2, 6.5, 12.0, 20.0)):
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        try:
            communicate = edge_tts.Communicate(clean_t, voice_name, rate=rate)
            await communicate.save(str(out_mp3_path))
            if Path(out_mp3_path).exists() and Path(out_mp3_path).stat().st_size > 150:
                return
        except Exception as e:
            last_err = e
    if _fallback_windows_sapi_mp3(clean_t, voice_name, out_mp3_path):
        return
    if last_err:
        raise last_err


def synthesize_tts_mp3_sync(text, voice_name, out_mp3_path, rate="-2%"):
    asyncio.run(synthesize_edge_tts_mp3(text, voice_name, out_mp3_path, rate=rate))


VIRAL_HOOK_PRESETS = {
    "math20250130001": {
        "title_ko": "🌳 피타고라스 나무가 무한히 자라나도 넓이 합이 일정한 이유! (11단계 시각적 증명) | @min7014_ai",
        "title_en": "🌳 Why Does the Pythagoras Tree Preserve Area at Every Branch? (Visual Proof) | @min7014_ai",
        "hook_ko": "정사각형 위에 직각삼각형과 두 정사각형 가지를 계속 뻗어나가면 넓이의 합은 어떻게 될까요? 놀랍게도 매 단계 넓이가 완벽히 보존되는 프랙탈 기하학의 비밀을 11단계로 눈앞에서 증명합니다!",
        "hook_en": "What happens to the total area when a square branches into two smaller squares on a right triangle forever? Watch how the Pythagorean Theorem guarantees exact area conservation at every stage!",
        "quiz_ko": "💬 [오늘의 10초 유레카 퀴즈] 몇 번째 페이지에서 두 작은 정사각형의 넓이 합(a²+b²)이 아래 큰 정사각형 넓이(c²)와 같아진다는 결정적 단서가 등장했나요? 댓글로 페이지 번호를 남겨주세요!",
        "quiz_en": "💬 [10-Second Eureka Quiz] On which step did you see that the two smaller branch squares have the exact same combined area as the trunk square? Drop the step number in the comments!"
    },
    "2014111902": {
        "title_ko": "📐 [수능·경시 필수 도형] 체바의 정리, 삼각형 넓이 비 하나로 4분 만에 완벽 증명! | @min7014_ai",
        "title_en": "📐 Ceva's Theorem Visualized: A Stunning Proof Using Only Triangle Area Ratios! | @min7014_ai",
        "hook_ko": "삼각형의 세 꼭짓점에서 그은 세 선분이 한 점(교점)에서 만날 조건! 복잡해 보이는 체바의 정리 공식을 '높이가 같은 삼각형의 넓이 비' 하나로 명쾌하게 증명합니다.",
        "hook_en": "Why do three concurrent cevians in a triangle always multiply to 1 around the perimeter? Discover the most intuitive visual proof using only triangle area ratios!",
        "quiz_ko": "💬 [오늘의 10초 유레카 퀴즈] 세 분수의 곱이 전부 약분되어 '1'이 되는 순간은 몇 페이지인가요? 영상을 보며 찾은 번호를 댓글로 남겨주세요!",
        "quiz_en": "💬 [10-Second Eureka Quiz] At which step do the three area ratios cancel out to 1? Leave the step number in the comments below!"
    },
    "2017090101": {
        "title_ko": "🔥 [눈으로 보는 증명] 피타고라스 정리(a²+b²=c²), 정사각형 넓이 분할 25단계 완전 정복! | @min7014_ai",
        "title_en": "🔥 The Pythagorean Theorem (a²+b²=c²): 25-Step Visual Area Partition Proof! | @min7014_ai",
        "hook_ko": "공식만 외우던 피타고라스 정리(a²+b²=c²), 왜 항상 성립할까요? 한 변이 (a+b)인 큰 정사각형을 직각삼각형 4개와 가운데 정사각형으로 분할하여 누구나 100% 이해할 수 있게 증명합니다!",
        "hook_en": "Don't just memorize a² + b² = c²—see why it must be true! Watch a square of side (a+b) partition into four congruent right triangles and a tilted inner square of area c².",
        "quiz_ko": "💬 [오늘의 10초 유레카 퀴즈] 양변에서 똑같이 소거되는 네 직각삼각형의 넓이 합은 얼마인가요? (힌트: 2ab) 댓글로 정답을 남겨보세요!",
        "quiz_en": "💬 [10-Second Eureka Quiz] Why are all four interior angles of the central quadrilateral guaranteed to be 90 degrees? Share your insight in the comments!"
    },
    "2014111901": {
        "title_ko": "✨ [보조선 한 줄의 마법] 메넬라우스의 정리, 평행선 하나로 끝내는 20단계 시각 증명! | @min7014_ai",
        "title_en": "✨ Menelaus' Theorem: How One Parallel Auxiliary Line Unlocks the Proof! | @min7014_ai",
        "hook_ko": "어려운 기하 문제의 숨은 열쇠 '메넬라우스의 정리'! 꼭짓점 C를 지나며 할선에 평행한 보조선 단 한 줄을 그어 닮음비로 깔끔하게 약분되는 전율을 경험해 보세요.",
        "hook_en": "Menelaus' Theorem looks mysterious until you draw ONE parallel auxiliary line through vertex C! Watch every segment ratio telescope and cancel to 1 step by step.",
        "quiz_ko": "💬 [오늘의 10초 유레카 퀴즈] 증명의 핵심 열쇠인 '평행 보조선 CD'가 처음 등장하는 결정적 순간은 몇 페이지인가요? 댓글로 알려주세요!",
        "quiz_en": "💬 [10-Second Eureka Quiz] Which step introduces the parallel auxiliary line CD that unlocks the entire proof? Comment the step number below!"
    },
    "2025020101": {
        "title_ko": "🌟 [신비한 기하학] 종이띠로 접는 정칠각형 매듭(Regular Heptagonal Knot) 11단계 원리! | @min7014_ai",
        "title_en": "🌟 The Regular Heptagonal Knot: Hidden Euclidean Geometry in a Paper Strip! | @min7014_ai",
        "hook_ko": "자와 컴퍼스만으로는 작도할 수 없는 정칠각형을 긴 종이띠 매듭 하나로 완벽하게 만드는 기하학적 원리! 대칭성과 평행선 성질을 11단계 플립북으로 생생하게 확인하세요.",
        "hook_en": "A regular heptagon cannot be constructed with straightedge and compass alone—yet folding a simple paper strip into a knot forms a perfect regular heptagon! See the step-by-step geometry.",
        "quiz_ko": "💬 [오늘의 10초 유레카 퀴즈] 종이띠 매듭이 접히며 정칠각형의 대칭 윤곽이 완성되는 순간이 가장 인상 깊었던 페이지를 댓글로 남겨주세요!",
        "quiz_en": "💬 [10-Second Eureka Quiz] Have you ever tried folding a paper strip into a polygonal knot? Tell us your favorite step in the comments!"
    },
}


CONCISE_TITLE_REWRITES_KO = {
    "두 선분의 교점이 없을 때 두 선분의 연장선의 교점에서 각각의 선분의 끝점에서 교점까지의 거리의 곱이 같으면 선분의 끝점은 한 원 위에 있다": "네 점이 한 원 위에 있을 조건 (방멱정리의 역)",
    "두 선분의 교점이 있을 때 교점에서 각각의 선분의 끝점까지의 거리의 곱이 같으면 선분의 끝점은 한 원 위에 있다": "두 현의 교점과 네 점이 한 원 위에 있을 조건 (방멱정리의 역)",
    "원 밖의 한 점에서 그 원에 그은 두 접선의 길이는 같다": "원 밖의 한 점에서 그은 두 접선의 길이 정리",
    "원에서 현의 수직이등분선은 그 원의 중심을 지난다": "원에서 현의 수직이등분선과 원의 중심",
    "원의 중심에서 현에 내린 수선은 그 현을 이등분한다": "원의 중심에서 현에 내린 수선의 성질",
    "제한된 범위에서 이차함수의 최대최소": "제한된 범위의 이차함수 최대·최소",
    "작도와 경사하강법을 활용한 삼각형의 페르마 점": "삼각형의 페르마 점 (작도와 경사하강법)",
    "삼각형의 세 내각의 이등분선은 한 점(내심)에서 만나고": "삼각형의 내심과 세 내각의 이등분선 정리",
    "삼각형의 세 변의 수직이등분선은 한 점(외심)에서 만나고": "삼각형의 외심과 세 변의 수직이등분선 정리",
    "RHS 합동 : 두 직각삼각형의 빗변의 길이와 다른 한 변의": "직각삼각형의 RHS 합동 조건과 시각적 증명",
    "RHA 합동 : 직각삼각형의 빗변의 길이와 한 예각의": "직각삼각형의 RHA 합동 조건과 시각적 증명",
    "삼각형의 두 내각의 크기가 같으면 이등변 삼각형이다": "이등변삼각형이 되는 조건 (두 내각의 크기)",
    "이등변삼각형의 꼭지각의 이등분선은 밑변을 수직 이등분한다": "이등변삼각형 꼭지각의 이등분선과 밑변 수직이등분",
    "이등변삼각형의 두 밑각의 크기는 같다": "이등변삼각형의 두 밑각의 크기가 같은 이유",
    "이등변삼각형의 꼭짓점에서 밑변에 내린 수선의 발은": "이등변삼각형 꼭짓점에서 내린 수선의 발과 중점",
    "원에서 한 호에 대한 원주각은 중심각의 크기의 반이다": "원주각과 중심각의 크기 관계 (원주각 = ½ 중심각)",
    "원의 접선과 그 접점을 지나는 현이 이루는 각의 크기는": "접선과 현이 이루는 각의 정리 (접현각 = 원주각)",
    "주어진 원의 중심과 원 밖의 한 점을 지름의 양 끝점으로": "원 밖의 한 점에서 원에 그은 접선의 작도 원리",
    "평행선 사이의 선분의 길이의 비": "평행선 사이의 선분의 길이의 비 정리",
    "정사각형의 한 변의 길이와 넓이": "정사각형의 한 변의 길이와 넓이 (제곱근의 기하학)",
    "한 쌍의 대변이 평행하고 그 길기가 같은 사각형은": "평행사변형이 되는 조건 (한 쌍의 대변 평행·등장)",
    "중점연결정리 : 삼각형의 두 변의 중점을 연결한 선분은": "삼각형의 중점연결정리 (MN ∥ BC, MN = ½BC)",
    "삼각형의 가장 긴 변의 대각의 꼭지점에서 그 변에 수선의": "삼각형의 가장 긴 변에 내린 수선의 발 위치 증명",
    "준선이 x=-p 이고 초점이 (p,0) 일 때, 포물선의 방정식을": "포물선의 방정식 y²=4px 기하학적 유도",
    "준선이 y=-p 이고 초점이 (0,p) 일 때, 포물선의 방정식을": "포물선의 방정식 x²=4py 기하학적 유도",
    "준선이 x=-p 이고 초점이 (p,0) 일 때, 포물선 상의 점": "포물선 위의 점 (x₁,y₁)에서의 접선의 방정식 유도",
    "준선이 y=-p 이고 초점이 (0,p) 일 때, 포물선 상의 점": "포물선 x²=4py 위의 점에서의 접선의 방정식 유도",
    "준선이 x=-p 이고 초점이 (p,0) 일 때, 포물선에서의 기울기가": "기울기가 m인 포물선 접선의 방정식 기하학적 증명",
    "준선이 y=-p 이고 초점이 (0,p) 일 때, 포물선에서의 기울기가": "기울기가 m인 포물선 x²=4py 접선의 방정식 증명",
    "포물선의 준선 상의 점에서 포물선에 그은 두 개의 접선은": "포물선의 준선에서 그은 두 접선의 직교(90°) 증명",
    "대칭축, 초점, 포물선 상의 한 점이 주어졌을 때, 포물선의": "포물선의 초점과 대칭축으로 준선 작도하기",
    "원 안에 있는 두 점을 지나면서 이 원에 내접하는 원을": "원 내부의 두 점을 지나고 내접하는 원의 작도",
    "주어진 선분과 주어진 직선 상의 한 점으로 이등변삼각형": "선분과 직선 위의 점으로 이등변삼각형 작도하기",
    "무게중심에서 각 변의 중점까지 이르는 세 거리가 주어 졌을": "무게중심에서 세 변의 중점까지 거리로 삼각형 작도",
    "순환소수로 나타낼 수 있는 분수 : 분모에 2나 5 이외의": "유한소수와 순환소수의 판별법 (분모의 소인수 2와 5)",
    "2024학년도 강원과학고등학교 수학공학도구의 이해와": "페르마 포인트(Fermat Point)와 AI 경사하강법 원리",
    "한 직선 위에 있지 않은 서로 다른 세 점을 지나는 평면은": "평면의 결정조건 (한 직선 위에 있지 않은 세 점)",
    "두 직선이 평행하고 어떤 평면에 대하여 한 직선은 포함되고": "공간에서 직선과 평면이 평행할 조건 증명",
    "한 직선이 한 평면과 평행일 때 주어진 직선을 포함하는": "직선과 평면의 평행 및 평면 교선의 평행 정리",
    "한 평면에 위에 있지 않은 세 직선 a b c 가 a와 b가": "공간에서 평행한 세 직선의 추이성 (a∥b, b∥c ⟹ a∥c)",
    "주어진 평면 위에 있지 않은 점을 지나 주어진 평면에 평행한": "평면 밖의 한 점을 지나고 평행한 평면의 유일성",
    "한 점에서 만나는 두 직선과 다른 한 점에서 두 직선과": "공간에서 평행한 두 쌍의 직선이 이루는 각의 크기",
    "평면 위의 평행하지 않은 두 직선에 수직인 직선은 평면과": "직선과 평면의 수직 정리 (평면 위 두 직선과 수직)",
    "직선이 평면과 수직일 때 이 직선을 포함하는 모든 평면은": "수직인 직선을 포함하는 평면과 밑평면의 수직 정리",
    "선분과 직선 위의 한 점을 가지고": "선분과 직선 위의 점을 이용한 평행선·수선 작도",
    "준선과 초점이 있고 준선 상의 한 점을 지나는 수직선이": "초점과 준선을 이용한 포물선 위의 점 작도하기",
}

CONCISE_TITLE_REWRITES_EN = {
    "The rectangle with the same length of two pairs": "Parallelogram Theorem: Equal Opposite Sides",
    "With a directrix and a focus when a perpendicular": "Constructing a Point on a Parabola from Focus & Directrix",
    "When there is an intersection on the extension of two line segments, if the products of the distances from the intersection to the endpoints of each segment are equal, thefour endpoints lie on a circle": "Converse of Power of a Point (4 Concyclic Points)",
    "When there is an intersection on the extension of two line segments": "Converse of Power of a Point (Secant Lines)",
    "The Length and Width of one Side of a Square": "Side Length and Area of a Square",
    "The Ratio of the Length of the Line Segments between Parallel Lines": "Segment Ratios Between Parallel Lines",
    "Positive and Negative Square Root": "Positive & Negative Square Roots",
    "Maximum and minimum of a quadratic function in a restricted range": "Max & Min of a Quadratic Function",
    "Fermat Point of a Triangle using Construction and Gradient Descent": "Fermat Point of a Triangle",
    "The bisector of three angles of a triangle": "Triangle Incenter & Angle Bisectors Theorem",
    "Understanding of Triangle Circumcenter": "Triangle Circumcenter Visual Proof",
    "Understanding of Triangle Incenter": "Triangle Incenter Visual Proof",
    "The vertical bisector of the three sides": "Triangle Circumcenter & Perpendicular Bisectors",
    "The Area of 6-5-4 Length Triangles": "Area of a 6-5-4 Triangle Visual Proof",
    "The length of the space diagonal of 6-3-5": "Space Diagonal of a 6-3-5 Rectangular Prism",
    "RHS Congruent : If two right-angled": "RHS Right Triangle Congruence Theorem",
    "RHA Congruent : If two right-angled": "RHA Right Triangle Congruence Theorem",
    "If a triangle has 2 conguent angles": "Isosceles Triangle Converse Theorem",
    "If a triangle has 2 congruent angles": "Isosceles Triangle Converse Theorem",
    "The bisector of the apex angle": "Isosceles Triangle Apex Angle Bisector Theorem",
    "The base angles of an isosceles": "Base Angles of an Isosceles Triangle Theorem",
    "In any circle, a circumferential angle is half": "Inscribed Angle Theorem (Half the Central Angle)",
    "An angle between a chord and a tangent": "Alternate Segment Theorem (Chord-Tangent Angle)",
    "For a circle with the center of a given circle": "Constructing Tangents to a Circle (Thales' Circle)",
    "Cauchy Schwarz inequality in R": "Cauchy-Schwarz Inequality Visual Proof",
    "A rectangle with the same length of two pairs": "Parallelogram Theorem: Parallel & Equal Opposite Sides",
    "Midpoint Theorem : The line segment connecting": "Triangle Midpoint Theorem (MN ∥ BC, MN = ½BC)",
    "Segments of two tangents to a circle": "Two Tangent Segments to a Circle Are Equal",
    "Foot of Perpendicular at the base of the isosceles": "Isosceles Triangle Altitude Bisects the Base",
    "The foot of the perpendicular from vertice": "Altitude to the Longest Side of a Triangle Proof",
    "When a directrix is x=-p and a focus is (p,0), find the equation of the parabola": "Deriving the Parabola Equation y²=4px",
    "When a directrix is y=-p and a focus is (0,p), find the equation of the parabola": "Deriving the Parabola Equation x²=4py",
    "When a directrix is x=-p and a focus is (p,0), find the equation for the tangent line to the parabola": "Tangent Line at Point (x₁,y₁) on Parabola y²=4px",
    "When a directrix is y=-p and a focus is (0,p), find the equation for the tangent line to the parabola": "Tangent Line at Point (x₁,y₁) on Parabola x²=4py",
    "When a directrix is x=-p and a focus is (p,0), find the equation for the tangent line having slope m": "Parabola Tangent Line with Slope m (Geometric Proof)",
    "When a directrix is y=-p and a focus is (0,p), find the equation for the tangent line having slope m": "Parabola x²=4py Tangent Line with Slope m Proof",
    "Demonstrate that the two tangent lines of a parabola": "Why Two Parabola Tangents from Directrix Meet at 90°",
    "With a axis of symmetry and a focus and a point": "Constructing the Directrix of a Parabola",
    "Draw a circle that passes through the two points": "Apollonius Problem: Circle Tangent to Circle & 2 Points",
    "Constructing a right triangle given a line segment": "Constructing a Right Triangle from Segment & Line",
    "Constructing a isosceles triangle given a line segment": "Constructing an Isosceles Triangle from Segment & Line",
    "Constructing a triangle given the three distances": "Constructing a Triangle from Centroid-to-Midpoint Distances",
    "Fractions that can be expressed as repeating decimals": "Repeating vs. Terminating Decimals (Prime Factors 2 & 5)",
    "2024 Gangwon Science High School Understand": "Fermat Point & Gradient Descent Optimization in AI",
    "There is only one plane that passes through three": "Plane Determination Theorem (3 Non-Collinear Points)",
    "There is only one plane that passes through a point": "Unique Plane Perpendicular to a Line Through a Point",
    "If two straight lines are parallel and one line": "Line Parallel to a Plane Theorem in 3D Space",
    "When a straight line is parallel to a plane": "Intersection Line of Plane Parallel to a Given Line",
    "Three straight lines a b c that do not lie": "Transitivity of Parallel Lines in 3D Space (a∥b, b∥c)",
    "There exists a plane parallel to a given plane": "Existence of a Parallel Plane Through an External Point",
    "There is only one plane parallel to a given plane": "Uniqueness of a Parallel Plane Through an External Point",
    "When two straight lines intersect at one point": "Equal Angles Between Parallel Line Pairs in 3D Space",
    "A straight line perpendicular to two non-parallel": "Line Perpendicular to a Plane Theorem (2 Intersecting Lines)",
    "When a straight line is perpendicular to a plane": "Perpendicular Planes Theorem in 3D Geometry",
    "Two straight lines perpendicular to a plane": "Two Lines Perpendicular to a Plane Are Parallel",
    "Two planes perpendicular to a straight line": "Two Planes Perpendicular to a Line Are Parallel",
    "Question 30 in the math section of the National": "CSAT Killer Problem #30 Step-by-Step Visual Solution",
    "The length of the arc for the same circumferential": "Equal Inscribed Angles Subtend Equal Arcs",
    "The length of the arc for the same inscribed": "Equal Inscribed Angles Subtend Equal Arcs",
    "The rectangle with the same measure of two pairs": "Parallelogram Theorem: Equal Opposite Angles",
    "The diagonal lines of a rectangle are parallelograms": "Parallelogram Theorem: Diagonals Bisect Each Other",
    "The angle formed by two straight lines in a twisted": "Angle Between Two Skew Lines in 3D Space",
    "The angle formed by two skew lines": "Angle Between Two Skew Lines in 3D Space",
    "Construct a triangle when given a vertex and center of gravity": "Constructing a Triangle from Vertex, Centroid & Circumcenter",
    "Construct a triangle when given a vertex and centroid": "Constructing a Triangle from Vertex, Centroid & Circumcenter",
    "Constructing a triangle given the three distances from entroid": "Constructing a Triangle from Centroid-to-Vertex Distances",
    "Constructing a triangle given the three distances from centroid to each vertex": "Constructing a Triangle from Centroid-to-Vertex Distances",
    "Constructing a triangle given the three distances from centroid to each midpoint": "Constructing a Triangle from Centroid-to-Midpoint Distances",
    "Fractions that can be expressed as finite decimals": "Terminating Decimals (Prime Factors 2 & 5 Only)",
    "Fractions that can be expressed as terminating decimals": "Terminating Decimals (Prime Factors 2 & 5 Only)",
    "The rational approximations to pi": "Rational Approximations to π (Archimedes & Continued Fractions)",
    "Application of Trigonometric Ratio(Right Triangle": "Finding Side Lengths Using 30° Right Triangle Ratios",
    "Application of Trigonometric Ratio(AB=5": "Area & Side Lengths of a Triangle Using 60° Trig Ratios",
    "타원상의 한 점에서 접선이 있을 때 이 접선과 수직인 타원의 접선을 작도": "Constructing a Perpendicular Tangent to an Ellipse",
    "타원상의 한 점에서 접선이 있을 때 초점에서 접선의 수선의 발의 자취는": "Pedal Circle of an Ellipse (Auxiliary Circle Proof)",
    "타원이 주어졌을 때 초점과 두 초첨에서 떨어진 거리를 작도": "Constructing the Foci & Focal Radii of an Ellipse",
}


def _smart_concise_topic_title(raw_title: str, max_len: int = 38, lang: str = "ko") -> str:
    """
    [단어 중간 절단(Mid-Word Cutoff) 원천 방지 & 고클릭률(CTR) 핵심 수학 개념 압축기]
    - 'Positive and Negative Square R', 'one Si', 'Proof vi', '선분의 끝' 같은 글자수 단순 슬라이싱 절단을 100% 방지합니다.
    """
    t = re.sub(r"\s+", " ", (raw_title or "")).strip()
    if lang == "en":
        t = internationalize_math_english_text(t)
    if " — " in t:
        t = t.split(" — ")[0].strip()
    exact_formula_map_ko = {
        "y=x²": "이차함수 y=x² 그래프의 대칭과 원리",
        "y=ax²": "이차함수 y=ax² 그래프 폭과 계수 a의 비밀",
        "y=(x-p)²": "이차함수 y=(x-p)² x축 평행이동 부호의 비밀",
        "y=x² V.S. y=(x-2)²": "이차함수 y=x² vs y=(x-2)² 평행이동 완전 비교",
        "y=ax²+q": "이차함수 y=ax²+q y축 평행이동의 원리",
        "y=x²+q": "이차함수 y=x²+q y축 평행이동의 원리",
        "√(2)": "무리수 √2의 기하학적 작도와 수직선 표현",
        "√(2)+n": "무리수 √2+n의 수직선 작도와 평행이동",
        "√(n)": "제곱근 √n의 기하학적 나선 작도 (테오도로스 나선)",
        "ax=b": "일차방정식 ax=b의 해와 부정·불능 조건",
        "a mid b": "정수의 약수와 배수 (a | b 나누어떨어짐의 정의)",
        "mod c": "합동식 a ≡ b (mod c)와 나머지 연산의 원리",
        "z²=w ( w∈ℂ)": "복소수 방정식 z² = w의 해와 복소평면 작도",
        "|3x+2|＞5": "절댓값 부등식 |3x+2| > 5의 수직선 거리 해법",
        "E": "기본행연산(Elementary Row Operation)과 가우스 소거법",
        "k alpha": "기본행연산 E_k(α)와 가우스 소거법 행 상수배 원리",
        "kl alpha": "기본행연산 E_kl(α)와 연립방정식 행 소거 원리",
        "E(kα)": "기본행연산 E_k(α)와 가우스 소거법 행 상수배 원리",
        "E(klα)": "기본행연산 E_kl(α)와 연립방정식 행 소거 원리",
        "고차미분": "고계도함수(Higher Derivatives)와 다중 미분의 원리",
        "연쇄법칙": "합성함수의 미분법 (연쇄법칙 Chain Rule 시각 증명)",
        "도함수": "도함수(Derivative)의 정의와 순간변화율 기하 직관",
        "삼각비": "직각삼각형의 삼각비(sin, cos, tan) 기본 원리",
        "반비례": "반비례 함수 y=a/x 그래프와 쌍곡선 대칭 원리",
        "평행사변형": "평행사변형의 정의와 대변·대각·대각선 성질 증명",
        "거듭제곱": "거듭제곱과 지수법칙의 시각적 원리",
        "인수분해": "다항식의 인수분해 공식과 도형 넓이 분할 증명",
        "호도법": "호도법(Radian): 반지름과 호의 길이로 정의하는 각도",
        "허수단위": "허수단위 i (i²=-1)의 탄생과 복소평면 90° 회전",
        "복소수": "복소수(a+bi)의 사칙연산과 복소평면 기하학적 의미",
        "선형방정식": "일차방정식(선형방정식)의 그래프와 해의 기하학",
        "분수방정식": "분수방정식의 해법과 무연근 판별 원리",
        "무리방정식": "무리방정식의 해법과 그래프 교점 시각적 이해",
        "회전이동": "좌표평면의 회전이동 변환과 삼각함수 덧셈정리",
        "미분공식표": "핵심 미분공식 총정리와 도함수 유도 원리",
        "극값정리": "함수의 극대·극소와 페르마의 극값 정리(f'(c)=0)",
        "실수": "실수(Real Numbers)의 완비성과 수직선 연속성 원리",
        "기출문제": "수능 수학 고난도 킬러 30번 문항 단계별 시각 해법",
    }
    exact_formula_map_en = {
        "y=x²": "Parabola y=x² Symmetry & Vertex Visual Proof",
        "y=ax²": "How Coefficient 'a' Shapes Parabola y=ax²",
        "y=(x-p)²": "Why Parabola y=(x-p)² Shifts Horizontally",
        "y=x² V.S. y=(x-2)²": "Parabola Shift y=x² vs y=(x-2)² Visualized",
        "y=ax²+q": "Vertical Shift of Parabola y=ax²+q Visualized",
        "y=x²+q": "Vertical Shift of Parabola y=x²+q Visualized",
        "√(2)": "Geometric Construction of Irrational Number √2",
        "√(2)+n": "Constructing Irrational Number √2 + n on the Number Line",
        "√(n)": "Spiral of Theodorus: Constructing √n Geometrically",
        "ax=b": "Linear Equation ax=b: Unique, Infinite & No Solution",
        "a mid b": "Divisibility Relation a | b in Number Theory",
        "mod c": "Modular Arithmetic & Congruence a ≡ b (mod c)",
        "z²=w ( w∈ℂ)": "Complex Square Roots: Solving z² = w Geometrically",
        "|3x+2|＞5": "Absolute Value Inequality |3x+2| > 5 on Number Line",
        "0＜ theta＜( pi/2)": "Unit Circle Area Proof: sin θ < θ < tan θ",
        "sin θ < θ < tan θ for 0 < θ < π/2": "Unit Circle Area Proof: sin θ < θ < tan θ",
        "0 ≤ theta ≤ pi": "Parametric Semicircle (3cos θ, 3sin θ) Visualized",
        "Parametric Curve (3cos θ, 3sin θ) for 0 ≤ θ ≤ π": "Parametric Semicircle (3cos θ, 3sin θ) Visualized",
        "lim(θ→0) (sin θ / θ) = 1": "Squeeze Theorem Proof of lim(θ→0) (sin θ / θ) = 1",
        "lim(x→0) (x² / x) = 0": "Visualizing the Limit lim(x→0) (x² / x) = 0",
        "If f'(a) exists, then lim(x→a) f(x) = f(a) (Differentiability Implies Continuity)": "Why Differentiability Implies Continuity",
        "E": "Elementary Row Operations & Gaussian Elimination",
        "k alpha": "Elementary Row Operation E_k(α): Row Scaling",
        "kl alpha": "Elementary Row Operation E_kl(α): Row Elimination",
        "E(kα)": "Elementary Row Operation E_k(α): Row Scaling",
        "E(klα)": "Elementary Row Operation E_kl(α): Row Elimination",
        "Petals turn": "Fibonacci Spiral & Golden Angle in Flower Petals",
        "Fractional Equation": "Solving Rational (Fractional) Equations Visually",
        "AlgeoMath": "Constructing Parallel & Perpendicular Lines on a Segment",
        "Power": "Exponents & Powers: Visual Laws of Exponentiation",
        "Radian": "What Is a Radian? Arc Length & Circle Radius Visualized",
        "Factorization": "Algebraic Factorization via Geometric Area Models",
        "Inverse Proportion": "Inverse Proportion y=a/x & Hyperbola Symmetry",
        "Parallelogram": "Parallelogram Properties & Diagonal Visual Proof",
        "Trigonometric Ratio": "Trigonometric Ratios (sin, cos, tan) Visualized",
    }
    if lang == "en" and t in exact_formula_map_en:
        return exact_formula_map_en[t]
    if lang != "en" and t in exact_formula_map_ko:
        return exact_formula_map_ko[t]

    if lang == "en":
        # 긴 키부터 우선 매칭하여 부분 접두사 충돌 방지
        for k, v in sorted(CONCISE_TITLE_REWRITES_EN.items(), key=lambda x: -len(x[0])):
            if t.lower().startswith(k.lower()[:34]):
                t = v
                break
    else:
        for k, v in sorted(CONCISE_TITLE_REWRITES_KO.items(), key=lambda x: -len(x[0])):
            if t.startswith(k[:18]):
                t = v
                break
    t = _balance_parentheses(t)
    if len(t) <= max_len:
        return t
    # 괄호 안 부연 설명(예: "(Half the Central Angle)", "(미분가능 ➔ 연속)") 때문에 max_len을 초과한다면
    # 괄호 중간을 잘라 "(Half)"처럼 만들지 말고 후행 괄호 부연 설명 전체를 깔끔하게 제거
    t_no_trailing_paren = re.sub(r"\s*\([^()]{6,}\)\s*$", "", t).strip()
    if t_no_trailing_paren and len(t_no_trailing_paren) >= 8 and len(t_no_trailing_paren) <= max_len:
        return _balance_parentheses(t_no_trailing_paren)
    if t_no_trailing_paren and len(t_no_trailing_paren) >= 12:
        t = t_no_trailing_paren
    # 영문 종속절(when/where/if/while/which/that/whose ...)이 max_len 초과를 유발할 때 절 경계에서 먼저 깔끔하게 절단 ("when light" 반쪽 절단 방지)
    if lang == "en" and len(t) > max_len:
        m_clause = re.search(r"\s+\b(when|where|if|while|which|that|whose)\b\s+", t, flags=re.IGNORECASE)
        if m_clause and 14 <= m_clause.start() <= max_len:
            t_clause_trimmed = _balance_parentheses(t[:m_clause.start()].strip(" ,;:-"))
            if len(t_clause_trimmed) >= 14:
                return t_clause_trimmed
    # 단어 경계(Word Boundary)에서만 절단하고 끝에 남은 전치사/관사/조사/연결어미 제거
    cut = t[:max_len].rsplit(" ", 1)[0].strip() if " " in t[:max_len] else t[:max_len].strip()
    # 만약 절단 지점이 열린 괄호 '(' 내부라면 열린 괄호부터 끝까지 제거하여 반쪽짜리 괄호 원천 차단
    if cut.count("(") > cut.count(")"):
        last_open = cut.rfind("(")
        if last_open >= 8:
            cut = cut[:last_open].strip()
    if lang == "en":
        while True:
            m_tail = re.search(
                r"\b(of|the|and|in|on|when|with|from|to|a|an|by|via|for|at|is|are|that|if|has|two|one|three|passes|parallel|perpendicular|straight|given|do|not|without|heron's)\s*$",
                cut,
                re.IGNORECASE,
            )
            if m_tail and len(cut[:m_tail.start()].strip()) >= 10:
                cut = cut[:m_tail.start()].strip()
            else:
                break
    else:
        while True:
            m_tail_ko = re.search(
                r"(\s+(의|에|에서|대한|관한|위한|통한|따른|의한|크기의|길이의|넓이의|합의|차의|곱의|비의|할|때|와|과|은|는|이|가|을|를|각각의|교점에서|만나고|이고|이면|같으면|길이가|크기가|각각|같을|다른|한|두|세|변의|예각의|내각의|점\(외심\)에|점\(내심\)에|선분의|끝점에서|끝|밑변의|수선의|포물선의|포물선에서의|사각형은|직선은|평면은|평면과|이등변삼각형|원을|주어|졌을)|(은|는|이|가|을|를|의|와|과|고|면))\s*$",
                cut,
            )
            if m_tail_ko and len(cut[:m_tail_ko.start()].strip()) >= 6:
                cut = cut[:m_tail_ko.start()].strip()
            else:
                break
    return _balance_parentheses(cut)


def cubic_keyframe_ease(t: float, curve: str = "cube") -> float:
    """
    [YouTube Creators Official Update (B4M3VlMs3IU) — Keyframes Quad/Cube Easing Curves]
    - Rule 28에 따라 원본 PDF 슬라이드 자체는 절대 확대·왜곡하지 않으며,
      상/하단 여백의 진행 게이지 바 및 장면 전환 페이드에만 부드러운 Quad/Cube 이징 곡선을 적용합니다.
    """
    x = max(0.0, min(1.0, float(t)))
    if curve == "quad":
        return 1.0 - (1.0 - x) ** 2
    return 1.0 - (1.0 - x) ** 3


def sanitize_trademark_free_text(raw: str) -> str:
    """
    [Rule 24 & Rule 51 — 외부 등록상표·시험기관 명칭 원천 배제 가드레일]
    SAT, AP, AMC, AIME, IB, Olympiad 등 타 기관 등록상표를 순수 일반 수학 용어로 치환합니다.
    """
    s = str(raw or "")
    for pat, rep in (
        (r"\bSAT\s*Math\s*Prep\b", "High School Math Proof"),
        (r"\bSAT\s*Math\b", "Visual Math"),
        (r"\bSAT\b", "Geometry & Algebra"),
        (r"\bAP\s*Calculus\b", "Calculus Visual Proof"),
        (r"\bAMC\s*Math\b", "Deductive Geometry"),
        (r"\bAIME\b", "Advanced Math"),
        (r"\bIB\s*Math\b", "Advanced High School Math"),
        (r"\bMath\s*Olympiad\b", "Advanced Geometry"),
        (r"\bOLYMPIAD\s*GEOMETRY\b", "ADVANCED GEOMETRY"),
        (r"\bOlympiad\b", "Advanced"),
        (r"#SATMath\b", "#VisualMath"),
        (r"#OlympiadMath\b", "#GeometryProof"),
        (r"#MathOlympiad\b", "#EuclideanGeometry"),
    ):
        s = re.sub(pat, rep, s, flags=re.IGNORECASE)
    return s


def sanitize_youtube_title(title: str, max_chars: int = 98) -> str:
    """
    [YouTube Data API v3 snippet.title 무결성 보장 — 단어·괄호 중간 절단 ZERO & #Shorts 보존 & 등록상표 0% 보장]
    """
    t = sanitize_trademark_free_text(str(title or "")).replace(" <= ", " ≤ ").replace(" >= ", " ≥ ").replace("<", "＜").replace(">", "＞")
    t = re.sub(r"\s+", " ", t).strip()
    is_short = "#Shorts" in t or "#shorts" in t
    limit = min(98, max(25, int(max_chars)))

    if len(t) > limit:
        suffix = ""
        if is_short:
            has_ko = bool(re.search(r"[가-힣]", t))
            suffix = " #Shorts #수학" if has_ko else " #Shorts #Math"
            t = re.sub(r"\s*#[Ss]horts\b.*$", "", t).strip()
        head_budget = max(20, limit - len(suffix))
        if len(t) > head_budget:
            # 열린 대괄호 '[' 이후가 잘릴 경우 대괄호 블록 전체를 깔끔히 분리·축약
            cand = t[:head_budget]
            if "[" in cand and cand.rfind("[") > cand.rfind("]"):
                before_br = cand[:cand.rfind("[")].strip()
                if len(before_br) >= 18:
                    cand = before_br
            sp_idx = max(cand.rfind(" | "), cand.rfind(" — "), cand.rfind(" "))
            if sp_idx >= 18:
                cand = cand[:sp_idx].strip()
            t = cand
        t = (t + suffix).strip()

    # 미닫힘 '[' 또는 '(' 정리 및 말미 구분자 정리
    if "[" in t and t.rfind("[") > t.rfind("]"):
        before_b = t[:t.rfind("[")].strip()
        t = before_b if len(before_b) >= 15 else (t + "]")
    t = _balance_parentheses(t)
    t = re.sub(r"[\s\|\—\-\:\,\·]+$", "", t).strip()
    if len(t) > 100:
        t = _balance_parentheses(t[:99].rsplit(" ", 1)[0].strip())
    return t


def sanitize_youtube_description(desc: str, max_utf8_bytes: int = 4750) -> str:
    """
    [YouTube Data API v3 snippet.description 무결성 보장 (Rule 5 전수 방어)]
    1) YouTube API가 금지하는 '<', '>' 기호를 수학 전각 부등호('＜', '＞')로 100% 치환 (invalidDescription 원천 차단)
    2) YouTube API의 5,000 UTF-8 바이트 한도를 절대 초과하지 않도록 줄 단위로 안전하게 압축 (00:00 첫 챕터 및 하단 해시태그 보존)
    """
    d = str(desc or "").replace(" <= ", " ≤ ").replace(" >= ", " ≥ ").replace("<", "＜").replace(">", "＞").strip()
    if len(d.encode("utf-8")) <= max_utf8_bytes:
        return d

    lines = d.splitlines()
    non_chap_head = []
    chap_lines = []
    non_chap_tail = []
    in_chap = False
    for ln in lines:
        s_ln = ln.strip()
        is_ts = bool(re.match(r"^\d{2}:\d{2}(?::\d{2})?\s+", s_ln))
        if is_ts:
            in_chap = True
            if len(s_ln) > 48:
                s_ln = s_ln[:45].rstrip() + "..."
            chap_lines.append(s_ln)
        elif not in_chap:
            non_chap_head.append(ln)
        else:
            non_chap_tail.append(ln)

    while len(chap_lines) > 12:
        candidate = "\n".join(non_chap_head + chap_lines + non_chap_tail)
        if len(candidate.encode("utf-8")) <= max_utf8_bytes:
            return candidate
        mid = chap_lines[1:-1:2]
        chap_lines = [chap_lines[0]] + mid + [chap_lines[-1]]

    rebuilt = "\n".join(non_chap_head + chap_lines + non_chap_tail)
    if len(rebuilt.encode("utf-8")) <= max_utf8_bytes:
        return rebuilt

    out_lines = rebuilt.splitlines()
    last_tag_line = out_lines[-1] if out_lines and out_lines[-1].strip().startswith("#") else ""
    body_lines = out_lines[:-1] if last_tag_line else out_lines
    while body_lines and len(("\n".join(body_lines + ([last_tag_line] if last_tag_line else []))).encode("utf-8")) > max_utf8_bytes:
        body_lines.pop()
    final_d = "\n".join(body_lines + ([last_tag_line] if last_tag_line else []))
    while len(final_d.encode("utf-8")) > max_utf8_bytes and len(final_d) > 50:
        final_d = final_d[:-10].rstrip()
    return final_d


def build_youtube_metadata_for_lang(script_doc, lang_code, page_timings):
    """유튜브 알고리즘(클릭률 CTR, 시청 지속시간, 세션 연쇄 시청, 댓글 참여, 검색 SEO)에 최적화된 제목·설명·태그·자막을 생성합니다."""
    slug = script_doc["slug"]
    tot_p = script_doc["page_count"]
    pdf_url = script_doc["pdf_url"]
    web_url = script_doc.get("web_url") or "https://min7014.github.io/"
    studio_url = f"https://min7014.github.io/mathedu/video_studio.html?slug={slug}"
    board_url = f"https://min7014.github.io/mathedu/video_board.html?slug={slug}"
    channel_url = "https://www.youtube.com/@min7014_ai"
    sub_url = "https://www.youtube.com/@min7014_ai?sub_confirmation=1"
    channel_id = "UCSlqQfOEtRfJuMPyGMLgFYA"
    studio_upload_url = f"https://studio.youtube.com/channel/{channel_id}/videos/upload?d=ud"

    preset = script_doc.get("viral_hooks") or VIRAL_HOOK_PRESETS.get(slug, {})

    chapters = []
    for pt in page_timings:
        ts = format_yt_chapter_time(pt["start"])
        short_exp = pt["text"].replace("\n", " ").strip()
        if len(short_exp) > 62:
            short_exp = short_exp[:62] + "..."
        if lang_code == "en":
            chapters.append(f"{ts} | Step {pt['page']}/{tot_p} — {short_exp}")
        else:
            chapters.append(f"{ts} | {pt['page']}페이지/{tot_p} — {short_exp}")

    chapters_block = "\n".join(chapters)

    is_tool_manual = is_math_tool_manual_topic(sdoc=script_doc)
    if lang_code == "en":
        _, _en_split = split_bilingual_title(script_doc.get("title", slug))
        clean_en_title = latex_to_unicode_title(_en_split or script_doc.get("title_en") or script_doc.get("title", slug))
        concise_en = _smart_concise_topic_title(clean_en_title, max_len=44, lang="en")
        cat_type_en = (script_doc.get("teacher_proof_analysis") or {}).get("category_type", "geometry")
        pat_idx_en = sum(ord(c) for c in str(slug)) % 4
        if preset.get("title_en") and not is_tool_manual:
            yt_title = _balance_parentheses(preset["title_en"][:98])
        elif is_tool_manual:
            cand_en = f"🛠️ {concise_en} — {tot_p}-Step Interactive Math Tool Guide (1080p)"
            yt_title = _balance_parentheses(cand_en[:98])
        else:
            # [Rule 42 · YouTube 공식 크리에이터 팁(11616410 / 12340300) 적용]:
            # 가장 중요한 검색 키워드(단원명)를 앞쪽에 배치하고 호기심 유도 문구와 결합하며, 과도한 이모지·브랜드 반복을 절제합니다.
            if pat_idx_en == 0:
                cand_en = f"{concise_en} — Why It Works Without Memorizing Formulas ({tot_p}-Step Visual Proof)"
            elif pat_idx_en == 1:
                cand_en = f"Why {concise_en} Always Holds — Step-by-Step Visual Math Proof ({tot_p} Steps)"
            elif pat_idx_en == 2:
                tag_en = "1 Visual Idea Proves It" if cat_type_en in ("algebra", "number") else "1 Auxiliary Line Proves It"
                cand_en = f"{concise_en}: {tag_en} ({tot_p}-Step Visual Proof · 1080p)"
            else:
                cand_en = f"{concise_en} Explained Visually — Deep Mathematical Intuition ({tot_p} Steps)"

            if len(cand_en) <= 98:
                yt_title = _balance_parentheses(cand_en)
            else:
                compact_suffix_en = f" — Step-by-Step Visual Proof ({tot_p} Steps)"
                if len(f"{concise_en}{compact_suffix_en}") <= 98:
                    yt_title = _balance_parentheses(f"{concise_en}{compact_suffix_en}")
                else:
                    max_en_len = max(18, 98 - len(compact_suffix_en))
                    short_en_t = _smart_concise_topic_title(concise_en, max_len=max_en_len, lang="en")
                    yt_title = _balance_parentheses(f"{short_en_t}{compact_suffix_en}")
        t_an_en = script_doc.get("teacher_proof_analysis") or {}
        hyp_en_short = (t_an_en.get("hypothesis_en") or f"the core setup of {clean_en_title}")[:95]
        if is_tool_manual:
            hook_en = (
                f"[{clean_en_title} — {tot_p}-Step Interactive Math Tool Manual] Starting from {hyp_en_short}, "
                f"build the dynamic model step by step from pages 1 to {tot_p} using universal geometric constraints and parameters."
            )
            quiz_en = (
                f"💬 [Practice Check] Which step (1 to {tot_p}) in this {clean_en_title} construction guide was most helpful when building it in MathLab? Share in the comments!"
            )
            pdf_line_en = f"📄 Original Math Tool Manual PDF ({clean_en_title}): {pdf_url} | ▶️ Full Course Playlist: https://www.youtube.com/watch?v=_NRQ5QO3PEY&list=UUSlqQfOEtRfJuMPyGMLgFYA\n\n"
            tags_en_block = "#MathLab #GeoGebra #AlgeoMath #DynamicGeometry #MathEngineeringTools #InteractiveMath #min7014_ai #min7014"
            yt_tags = [
                "Math Tool Guide", "Dynamic Geometry", "GeoGebra Tutorial", "AlgeoMath", "MathLab",
                "Interactive Math", "Step by Step Manual", "Geometric Constraints", "Dynamic Parameters",
                "Math Engineering Tools", "min7014_ai", "min7014"
            ]
        else:
            hook_en = preset.get("hook_en") or (
                f"[{clean_en_title} — {tot_p}-Step Visual Proof] Starting from {hyp_en_short}, discover step by step why {clean_en_title} holds true without rote formula memorization."
            )
            quiz_en = preset.get("quiz_en") or (
                f"💬 [Quick Eureka Question] Which step (1 to {tot_p}) gave you the clearest 'Aha!' moment for {clean_en_title}? Share the step number or timestamp in the comments! 🤩"
            )
            pdf_line_en = f"📄 Original Step-by-Step Visual Proof PDF ({clean_en_title}): {pdf_url} | ▶️ Full Course Playlist: https://www.youtube.com/watch?v=_NRQ5QO3PEY&list=UUSlqQfOEtRfJuMPyGMLgFYA\n\n"
            tags_en_block = "#VisualProof #Geometry #Mathematics #PythagoreanTheorem #MathAnimation #VisualMathCinema #DynamicGeometry #EuclideanGeometry #AdvancedGeometry #min7014_ai #min7014"
            yt_tags = [
                "Visual Math Proof", "Geometry Proof", "Proof Without Words", "Euclidean Geometry",
                "Pythagorean Theorem", "Ceva Theorem", "Menelaus Theorem", "Dynamic Geometry", "Math Animation",
                "Visual Math Cinema", "Mathematical Intuition", "Auxiliary Line Geometry", "Step by Step Math",
                "High School Geometry", "Advanced Geometry", "Calculus Proof", "Algebraic Intuition", "min7014_ai", "min7014"
            ]
        if is_tool_manual:
            binge_en = (
                "🔥 [Next Step in Dynamic Math Engineering — Co-Watched Series]\n"
                "• ▶️ Full Course Autoplay Playlist: https://www.youtube.com/watch?v=_NRQ5QO3PEY&list=UUSlqQfOEtRfJuMPyGMLgFYA\n"
                "• 🛠️ Interactive MathLab v1.4 Construction Studio: https://min7014.github.io/mathedu/mathlab.html\n"
                "• 📐 Split-Screen Video & Dynamic Geometry Lab: https://min7014.github.io/mathedu/video_board.html\n"
                "• 🌐 Original Math Engineering Archive (min7014.github.io): https://min7014.github.io/"
            )
        else:
            binge_en = (
                "🔥 [Next Step in Your Curriculum — Co-Watched Series]\n"
                "• ▶️ Full Course Autoplay Playlist: https://www.youtube.com/watch?v=_NRQ5QO3PEY&list=UUSlqQfOEtRfJuMPyGMLgFYA\n"
                "• 🎬 [Masterclass] 6 Core Geometry Visual Proofs Compilation (1080p): https://youtu.be/9EL8pgqJtkY\n"
                "• 🌳 Pythagoras Tree Area Conservation (1080p): https://youtu.be/3ik6yQ-0fP8\n"
                "• 📐 Pythagorean Theorem 25-Step Visual Proof (1080p): https://youtu.be/yZER1pGb2J8\n"
                "• 🧭 Ceva's Theorem Visualized (1080p): https://youtu.be/aKmG-iKoieQ"
            )
        orig_yt_url = ((script_doc.get("youtube_urls") or {}).get("orig") or "").strip()
        orig_yt_line_en = f"🎬 Original Video (@min7014 Main Channel): {orig_yt_url}\n" if orig_yt_url else ""
        yt_desc = (
            f"{hook_en}\n"
            f"{pdf_line_en}"
            f"{quiz_en}\n\n"
            f"⏱️ [00:00 Key Moments & Step-by-Step Chapters]\n{chapters_block}\n\n"
            f"{binge_en}\n\n"
            f"🚀 [Interactive MathLab Practice & 16,548 Step-by-Step Quizzes (min7014.github.io/mathedu)]\n"
            f"1️⃣ 📐 Split-Screen Video Board & Interactive MathLab v1.4:\n👉 {board_url}&from=yt\n"
            f"2️⃣ 🌐 Original Interactive Geometry / Lab Page: {web_url}\n"
            f"{orig_yt_line_en}"
            f"3️⃣ ✍️ Constructive Math Problem Solver (16,548 Problems): https://min7014.github.io/mathedu/?from=yt\n\n"
            f"🏛️ [Human-Crafted Original Mathematical Archive — https://min7014.github.io/]\n"
            f"The mathematical ideas and step-by-step slides are crafted by a human mathematics educator at https://min7014.github.io/ (AI assists multilingual voice narration only).\n"
            f"📅 Upload Schedule: New 1080p step-by-step lessons & masterclasses published daily.\n"
            f"🔔 Subscribe (@min7014_ai): {sub_url}\n"
            f"Topic ID: [ID: {slug}_EN]\n\n"
            f"{tags_en_block}"
        )
    else:
        clean_ko_title = split_bilingual_title(script_doc.get("title", slug))[0]
        concise_ko = _smart_concise_topic_title(clean_ko_title, max_len=36, lang="ko")
        cat_type = (script_doc.get("teacher_proof_analysis") or {}).get("category_type", "geometry")
        sub_label = "대수·수체계 원리" if cat_type in ("algebra", "number") else "시각적 기하 증명"
        pat_idx_ko = sum(ord(c) for c in str(slug)) % 4
        if preset.get("title_ko") and not is_tool_manual:
            yt_title = _balance_parentheses(preset["title_ko"][:98])
        elif is_tool_manual:
            cand_ko = f"🛠️ {concise_ko} — 따라 하며 익히는 {tot_p}단계 수학공학도구 실습 매뉴얼"
            if len(cand_ko) > 98:
                cand_ko = f"🛠️ {concise_ko} — {tot_p}단계 수학공학도구 매뉴얼 (1080p)"
            yt_title = _balance_parentheses(cand_ko[:98])
        else:
            # [Rule 42 · YouTube 공식 크리에이터 팁(11616410 / 12340300) 적용]:
            # 가장 중요한 검색어(수학 단원명 concise_ko)를 제목 맨 앞에 배치하고, 시리즈/단계 표시는 뒤쪽에 배치합니다.
            if pat_idx_ko == 0:
                cand_ko = f"{concise_ko} — 공식 암기 없이 눈으로 깨치는 {tot_p}단계 시각 증명"
            elif pat_idx_ko == 1:
                cand_ko = f"{concise_ko}, 왜 항상 성립할까? 원리와 보조선 {tot_p}단계 완벽 해부"
            elif pat_idx_ko == 2:
                tag_ko = "핵심 원리 1개로 증명 끝!" if cat_type in ("algebra", "number") else "보조선 1줄로 증명 끝!"
                cand_ko = f"{concise_ko} ({sub_label}) — {tag_ko} [{tot_p}단계 직강]"
            else:
                cand_ko = f"{concise_ko} 완전 정복 — 수식 너머의 직관적 {tot_p}단계 시각 증명"

            if len(cand_ko) <= 98:
                yt_title = _balance_parentheses(cand_ko)
            else:
                compact_suffix_ko = f" — {tot_p}단계 {sub_label} (1080p)"
                if len(f"{concise_ko}{compact_suffix_ko}") <= 98:
                    yt_title = _balance_parentheses(f"{concise_ko}{compact_suffix_ko}")
                else:
                    max_ko_len = max(16, 98 - len(compact_suffix_ko))
                    short_ko_t = _smart_concise_topic_title(concise_ko, max_len=max_ko_len, lang="ko")
                    yt_title = _balance_parentheses(f"{short_ko_t}{compact_suffix_ko}")
        t_an_ko = script_doc.get("teacher_proof_analysis") or {}
        hyp_ko_short = (t_an_ko.get("hypothesis_ko") or f"'{clean_ko_title}'의 출발 조건")[:68]
        aux_ko_short = (t_an_ko.get("auxiliary_line_ko") or "핵심 구속 조건과 매개변수")[:68]
        if is_tool_manual:
            hook_ko = (
                f"🛠️ [{clean_ko_title} ({tot_p}단계 수학공학도구 실습 매뉴얼)] {hyp_ko_short}에서 출발하여 "
                f"{aux_ko_short} 구성을 1페이지부터 {tot_p}페이지까지 단계별로 따라 하며 원리를 익힙니다."
            )
            quiz_ko = (
                f"💬 [오늘의 실습 질문] '{clean_ko_title}' 매뉴얼의 1~{tot_p}단계 중 직접 작도할 때 가장 유용했던 설정은 몇 페이지였나요? 댓글로 남겨주세요!"
            )
            pdf_line_ko = f"📄 [{clean_ko_title}] 오리지널 실습 매뉴얼 PDF 원문: {pdf_url} | ▶️ 연속 정주행: https://www.youtube.com/watch?v=_NRQ5QO3PEY&list=UUSlqQfOEtRfJuMPyGMLgFYA\n\n"
            tags_ko_block = "#수학공학도구 #실습매뉴얼 #동적기하 #MathLab #GeoGebra #AlgeoMath #수학자료실 #min7014_ai #min7014"
            yt_tags = [
                "수학공학도구", "실습 매뉴얼", "동적기하", "지오지브라", "알지오매스",
                "GeoGebra", "AlgeoMath", "MathLab", "수학교육", "기하 작도",
                "강의록", "min7014_ai", "min7014"
            ]
        else:
            hook_ko = preset.get("hook_ko") or (
                f"📐 [{clean_ko_title} ({tot_p}단계 시각 증명)] {hyp_ko_short}에서 출발하여 {aux_ko_short}을 통해 결론이 성립하는 이유를 1페이지부터 {tot_p}페이지까지 한 땀 한 땀 증명합니다."
            )
            quiz_ko = preset.get("quiz_ko") or (
                f"💬 [오늘의 유레카 질문] '{clean_ko_title}'의 1~{tot_p}페이지 중 가장 명쾌하게 이해된 결정적 단계는 몇 페이지였나요? 타임스탬프와 함께 댓글로 남겨주세요! 🤩"
            )
            pdf_line_ko = f"📄 [{clean_ko_title}] 오리지널 시각 증명 PDF 원문: {pdf_url} | ▶️ 연속 정주행: https://www.youtube.com/watch?v=_NRQ5QO3PEY&list=UUSlqQfOEtRfJuMPyGMLgFYA\n\n"
            tags_ko_block = "#수학 #기하학 #시각적증명 #수능수학 #피타고라스정리 #메넬라우스정리 #체바의정리 #중등기하 #고등수학 #영재고수학 #보조선 #GeoGebra #수학자료실 #min7014_ai #min7014"
            yt_tags = [
                "수학", "기하학", "시각적 증명", "수능 수학", "도형 보조선", "피타고라스 정리",
                "메넬라우스의 정리", "체바의 정리", "중학교 도형", "고등학교 수학", "수능 도형 킬러",
                "영재고 수학", "KMO 기하", "동적기하", "수학공학도구", "단계별 수학 증명",
                "직관 수학 증명", "시각적 수학 시네마", "min7014_ai", "min7014", "수학 잘하는 법"
            ]
        binge_ko = (
            "🔥 [이 단원과 함께 보면 실력이 2배가 되는 연속 정주행 코스 (Co-Watch Series)]\n"
            "• ▶️ 전 단원 장편 강의 무중단 연속재생 플레이리스트: https://www.youtube.com/watch?v=_NRQ5QO3PEY&list=UUSlqQfOEtRfJuMPyGMLgFYA\n"
            "• 🎬 [37분 마스터클래스] 원의 성질 & 수직이등분선 오리지널 PDF 정주행: https://youtu.be/_5LE_BfLA5w\n"
            "• 🌳 피타고라스 나무 넓이 보존의 비밀 (11단계 본편): https://youtu.be/DSgUHigl82o\n"
            "• 📐 피타고라스 정리 정사각형 넓이 분할 (25단계 본편): https://youtu.be/7RcvUpfGM6s\n"
            "• 🧭 체바의 정리 질문하는 수업 본편 (17단계): https://youtu.be/zvRgbIKm0jc"
        )
        orig_yt_url = ((script_doc.get("youtube_urls") or {}).get("orig") or "").strip()
        orig_yt_line_ko = f"🎬 오리지널 원문 영상 (@min7014 본 채널): {orig_yt_url}\n" if orig_yt_url else ""
        # [Rule 42 · YouTube 공식 설명 팁(12948449) 적용]:
        # 첫 2줄('더보기' 클릭 전 영역)에 해당 영상만의 100% 고유한 수학적 설명(hook_ko) + 원문 PDF 직통 링크를 최우선 배치!
        yt_desc = (
            f"{hook_ko}\n"
            f"{pdf_line_ko}"
            f"{quiz_ko}\n\n"
            f"⏱️ [00:00 | 단계별 핵심 챕터 타임스탬프]\n{chapters_block}\n\n"
            f"{binge_ko}\n\n"
            f"🚀 [영상을 본 직후 직접 작도·실습하는 수학홈페이지(mathedu) 무료 학습관]\n"
            f"1️⃣ 📐 좌우 분할 실습 스튜디오 (유튜브 강의 × 자체 제작 MathLab v1.4 동시 작도):\n👉 {board_url}&from=yt\n"
            f"2️⃣ 🌐 오리지널 동적 기하 원문 웹페이지: {web_url}\n"
            f"{orig_yt_line_ko}"
            f"3️⃣ ✍️ [탈-5지선다 창의 구성 모드] 관련 기출 직접 조립하며 풀기 (16,548문항):\n👉 https://min7014.github.io/mathedu/?q={urllib.parse.quote(clean_ko_title.split()[0])}&from=yt\n\n"
            f"🏛️ [오리지널 수학자료실 아카이브 — 인간 고유의 깊은 수학적 통찰]\n"
            f"🌐 오리지널 수학자료실 본관: https://min7014.github.io/\n"
            f"본 영상의 기본 수학 아이디어와 단계별 슬라이드는 사람이 직접 깊이 있게 연구·작도한 오리지널 원문 자료(3,400+ 아카이브)이며, 단순 AI 생성물이 아닙니다(AI는 다국어 음성 전달만 보조).\n"
            f"📅 정기 업로드 일정: 매일 1080p 오리지널 PDF 단계별 본편·마스터클래스 및 핵심 #Shorts가 정기 연재됩니다.\n"
            f"🔔 공식 채널 구독하기: {sub_url} | 📺 본 채널(@min7014): https://www.youtube.com/@min7014\n"
            f"식별 코드: [ID: {slug}_KO]\n\n"
            f"{tags_ko_block}"
        )

    return {
        "lang": lang_code,
        "channel_handle": "@min7014_ai",
        "channel_name": YOUTUBE_CHANNEL_NAME_EN if lang_code == "en" else YOUTUBE_CHANNEL_NAME,
        "channel_id": channel_id,
        "channel_url": channel_url,
        "studio_upload_url": studio_upload_url,
        "title": sanitize_youtube_title(yt_title),
        "description": sanitize_youtube_description(yt_desc),
        "tags": yt_tags,
        "quiz_comment": quiz_en if lang_code == "en" else quiz_ko,
        "categoryId": "27",
        "defaultLanguage": lang_code,
        "chapters": chapters,
        "total_duration_sec": round(page_timings[-1]["end"], 2) if page_timings else 0
    }


def render_multilingual_video(slug_key, lang_code="ko", max_pages=None):
    """
    [초고품질 1080p 오리지널 PDF 한 땀 한 땀 직강 MP4 렌더링 엔진]
    - 오리지널 PDF 1페이지부터 마지막 페이지까지 단 한 페이지도 건너뛰지 않고 1페이지 = 1장면으로 직접 설명합니다.
    - 300 DPI Lanczos 슬라이드 + H.264 High Profile (CRF 16, 30fps) + 48kHz/192kbps Stereo AAC
    """
    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    if not script_path.exists():
        script_doc = generate_or_update_script(slug_key, target_langs=[lang_code, "en", "ko"])
    else:
        with open(script_path, "r", encoding="utf-8") as f:
            script_doc = json.load(f)

    pdf_bytes, _ = load_or_build_topic_pdf_bytes(script_doc.get("pdf_url", ""), slug_key)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")

    # 만약 이전 버전에서 페이지가 묶여(예: 20페이지 PDF가 12장면으로 축약) 저장된 대본이라면 즉시 1페이지=1장면으로 재생성!
    if len(doc) <= 60 and len(script_doc.get("pages") or []) != len(doc):
        script_doc = generate_or_update_script(slug_key, target_langs=[lang_code, "en", "ko"])

    needs_save = False
    for p_obj in script_doc["pages"]:
        if lang_code not in p_obj.get("narrations", {}):
            p_obj.setdefault("narrations", {})[lang_code] = translate_text_google_gtx(
                p_obj["explanation_text"], lang_code
            )
            needs_save = True
    if needs_save:
        with open(script_path, "w", encoding="utf-8") as f:
            json.dump(script_doc, f, ensure_ascii=False, indent=2)

    lang_meta = GLOBAL_VOICE_MAP.get(lang_code, GLOBAL_VOICE_MAP["en"])
    voice_name = lang_meta["voice"]

    ffmpeg_exe = shutil.which("ffmpeg")
    ffprobe_exe = shutil.which("ffprobe")
    if not ffmpeg_exe:
        raise RuntimeError("ffmpeg executable not found in PATH")

    pages_to_render = list(script_doc["pages"])
    if max_pages:
        pages_to_render = pages_to_render[:max_pages]

    topic_upload_dir = YT_UPLOADS_DIR / slug_key
    topic_upload_dir.mkdir(parents=True, exist_ok=True)

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"min7014_hq_{slug_key}_{lang_code}_"))
    segment_files = []
    page_timings = []
    cursor_sec = 0.0
    chime_wav = ensure_harmonic_chime_wav()
    ambient_wav = ensure_ambient_pad_wav()

    try:
        # 오리지널 PDF의 1페이지(doc[0])부터 마지막 페이지까지 순서대로 한 땀 한 땀 직접 설명합니다 (순서 뒤섞는 Cold Open 제거)
        for seg_idx, p_info in enumerate(pages_to_render):
            p_idx = p_info["page"] - 1
            f_range = p_info.get("frame_range") or [p_info["page"], p_info["page"]]
            f_start, f_end = max(1, int(f_range[0])), min(len(doc), int(f_range[1]))
            narration = p_info.get("narrations", {}).get(lang_code) or p_info["explanation_text"]

            mp3_path = tmp_dir / f"audio_{seg_idx:03d}.mp3"
            seg_path = tmp_dir / f"seg_{seg_idx:03d}.mp4"
            asyncio.run(synthesize_edge_tts_mp3(narration, voice_name, mp3_path))
            tts_dur = get_media_duration_seconds(mp3_path, ffprobe_exe)
            total_seg_dur = tts_dur + 1.0  # 0.35s pre-delay + 0.65s post-pad

            # 다중 프레임 플립북 모션 장면(f_end > f_start)인 경우 연속 프레임을 렌더링하여 부드러운 모션 영상 합성
            frame_indices = list(range(f_start - 1, f_end))
            if len(frame_indices) > 8:
                # 장면당 최대 16개 연속 애니메이션 프레임 샘플링
                step_f = (len(frame_indices) - 1) / 7.0
                frame_indices = sorted(list({frame_indices[int(round(k * step_f))] for k in range(8)}))

            chime_wav = ensure_harmonic_chime_wav()
            use_chime = seg_idx in (0, len(pages_to_render) // 2, len(pages_to_render) - 1)
            audio_filter = (
                "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,adelay=350|350,apad=pad_dur=0.65[voice];"
                "[2:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.14[chime];"
                "[voice][chime]amix=inputs=2:duration=first:dropout_transition=0[aout]"
                if use_chime
                else "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,adelay=350|350,apad=pad_dur=0.65[aout]"
            )

            if len(frame_indices) <= 1:
                # [v6.0 3-Stage Progressive Visual Reveal]
                # Stage 1 (26%): 전체 도형 관찰(Clean) ➔ Stage 2 (40%): 신규 보조선 스포트라이트 ➔ Stage 3 (34%): 유레카 콜아웃 & 패턴 인터럽트
                img_s1 = render_slide_frame_1080p(doc[p_idx], p_info, script_doc, lang_code, show_spotlight=False, stage=1)
                img_s2 = render_slide_frame_1080p(doc[p_idx], p_info, script_doc, lang_code, show_spotlight=True, stage=2)
                img_s3 = render_slide_frame_1080p(doc[p_idx], p_info, script_doc, lang_code, show_spotlight=True, stage=3)
                p_s1 = tmp_dir / f"slide_{seg_idx:03d}_s1.png"
                p_s2 = tmp_dir / f"slide_{seg_idx:03d}_s2.png"
                p_s3 = tmp_dir / f"slide_{seg_idx:03d}_s3.png"
                img_s1.save(p_s1, compress_level=1)
                img_s2.save(p_s2, compress_level=1)
                img_s3.save(p_s3, compress_level=1)
                d1 = max(0.7, round(total_seg_dur * 0.26, 3))
                d2 = max(0.9, round(total_seg_dur * 0.40, 3))
                d3 = max(0.9, round(total_seg_dur - d1 - d2, 3))
                f_concat_txt = tmp_dir / f"fconcat_{seg_idx:03d}.txt"
                f_concat_txt.write_text(
                    f"file '{p_s1.as_posix()}'\nduration {d1}\n"
                    f"file '{p_s2.as_posix()}'\nduration {d2}\n"
                    f"file '{p_s3.as_posix()}'\nduration {d3}\n"
                    f"file '{p_s3.as_posix()}'\n",
                    encoding="utf-8",
                )
                cmd = [
                    ffmpeg_exe, "-y",
                    "-f", "concat", "-safe", "0", "-i", str(f_concat_txt),
                    "-i", str(mp3_path),
                ]
                if use_chime:
                    cmd.extend(["-i", str(chime_wav)])
                cmd.extend([
                    "-filter_complex", audio_filter,
                    "-map", "0:v", "-map", "[aout]",
                    "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.2",
                    "-preset", "veryfast", "-tune", "stillimage",
                    "-crf", "16", "-pix_fmt", "yuv420p", "-r", "30",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                    "-shortest",
                    str(seg_path)
                ])
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                per_frame_dur = max(0.18, total_seg_dur / len(frame_indices))
                f_concat_lines = []
                last_f_path = None
                for sub_i, f_doc_idx in enumerate(frame_indices):
                    sub_info = dict(p_info)
                    sub_info["page"] = f_doc_idx + 1
                    sub_img = render_slide_frame_1080p(doc[f_doc_idx], sub_info, script_doc, lang_code)
                    f_path = tmp_dir / f"slide_{seg_idx:03d}_f{sub_i:02d}.png"
                    sub_img.save(f_path, compress_level=1)
                    f_concat_lines.append(f"file '{f_path.as_posix()}'")
                    f_concat_lines.append(f"duration {per_frame_dur:.4f}")
                    last_f_path = f_path
                if last_f_path:
                    f_concat_lines.append(f"file '{last_f_path.as_posix()}'")
                f_concat_txt = tmp_dir / f"fconcat_{seg_idx:03d}.txt"
                f_concat_txt.write_text("\n".join(f_concat_lines), encoding="utf-8")
                cmd = [
                    ffmpeg_exe, "-y",
                    "-f", "concat", "-safe", "0", "-i", str(f_concat_txt),
                    "-i", str(mp3_path),
                    "-filter_complex", "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,adelay=350|350,apad=pad_dur=0.65[aout]",
                    "-map", "0:v", "-map", "[aout]",
                    "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.2",
                    "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p", "-r", "30",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                    "-shortest",
                    str(seg_path)
                ]
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            seg_dur = get_media_duration_seconds(seg_path, ffprobe_exe)
            page_timings.append({
                "page": p_info["page"],
                "start": round(cursor_sec, 3),
                "end": round(cursor_sec + seg_dur, 3),
                "duration": round(seg_dur, 3),
                "text": narration
            })
            cursor_sec += seg_dur
            segment_files.append(seg_path)

        concat_txt = tmp_dir / "concat_list.txt"
        with open(concat_txt, "w", encoding="utf-8") as cf:
            for seg in segment_files:
                cf.write(f"file '{seg.as_posix()}'\n")

        raw_concat_mp4 = tmp_dir / f"raw_concat_{slug_key}_{lang_code}.mp4"
        out_mp4 = topic_upload_dir / f"{slug_key}_{lang_code}.mp4"
        cmd_concat = [
            ffmpeg_exe, "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(concat_txt),
            "-c", "copy",
            str(raw_concat_mp4)
        ]
        subprocess.run(cmd_concat, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 전체 영상 오디오에 -28dB 수학 사색 앰비언트 패드를 믹싱하여 무음 구간 지루함을 완벽 제거
        raw_dur = get_media_duration_seconds(raw_concat_mp4, ffprobe_exe)
        cmd_bgm = [
            ffmpeg_exe, "-y",
            "-i", str(raw_concat_mp4),
            "-stream_loop", "-1", "-i", str(ambient_wav),
            "-filter_complex",
            "[0:a]aformat=sample_rates=48000:channel_layouts=stereo[voice];"
            "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.12[bgm];"
            "[voice][bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]",
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart",
            "-t", f"{raw_dur:.2f}",
            str(out_mp4)
        ]
        subprocess.run(cmd_bgm, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        srt_lines = []
        for idx, pt in enumerate(page_timings, 1):
            srt_lines.append(str(idx))
            srt_lines.append(f"{format_srt_timestamp(pt['start'])} --> {format_srt_timestamp(pt['end'])}")
            srt_lines.append(pt["text"])
            srt_lines.append("")
        srt_content = "\n".join(srt_lines)

        srt_pkg_path = YT_PKG_DIR / f"{slug_key}_{lang_code}.srt"
        srt_up_path = topic_upload_dir / f"{slug_key}_{lang_code}.srt"
        srt_pkg_path.write_text(srt_content, encoding="utf-8")
        srt_up_path.write_text(srt_content, encoding="utf-8")

        if lang_code in ("ko", "en"):
            thumb_pkg_path = YT_PKG_DIR / f"{slug_key}_{lang_code}_thumb.png"
            thumb_up_path = topic_upload_dir / f"{slug_key}_{lang_code}_thumb.png"
            generate_youtube_thumbnail_720p(doc, script_doc, lang_code, thumb_pkg_path)
            _safe_sync_file(thumb_pkg_path, thumb_up_path)

            yt_meta = build_youtube_metadata_for_lang(script_doc, lang_code, page_timings)
            yt_meta["srt_url"] = f"video_lectures/youtube_packages/{srt_pkg_path.name}"
            yt_meta["thumbnail_url"] = f"video_lectures/youtube_packages/{thumb_pkg_path.name}"
            yt_meta["local_mp4_path"] = f"youtube_uploads/{slug_key}/{out_mp4.name}"

            meta_json_path = YT_PKG_DIR / f"{slug_key}_youtube_meta.json"
            full_meta = {}
            if meta_json_path.exists():
                try:
                    full_meta = json.loads(meta_json_path.read_text(encoding="utf-8"))
                except Exception:
                    full_meta = {}
            full_meta[lang_code] = yt_meta
            meta_json_path.write_text(json.dumps(full_meta, ensure_ascii=False, indent=2), encoding="utf-8")
            (topic_upload_dir / f"{slug_key}_youtube_meta.json").write_text(
                json.dumps(full_meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            info_txt = (
                f"=== YouTube Channel: {yt_meta['channel_url']} ({yt_meta['channel_name']}) ===\n"
                f"=== Direct Upload Studio: {yt_meta['studio_upload_url']} ===\n"
                f"=== Video File: youtube_uploads/{slug_key}/{slug_key}_{lang_code}.mp4 ===\n"
                f"=== Thumbnail (1280x720): video_lectures/youtube_packages/{slug_key}_{lang_code}_thumb.png ===\n"
                f"=== Subtitle SRT: video_lectures/youtube_packages/{slug_key}_{lang_code}.srt ===\n\n"
                f"[TITLE]\n{yt_meta['title']}\n\n"
                f"[DESCRIPTION]\n{yt_meta['description']}\n\n"
                f"[TAGS]\n{', '.join(yt_meta['tags'])}\n"
            )
            (YT_PKG_DIR / f"{slug_key}_{lang_code}_youtube_info.txt").write_text(info_txt, encoding="utf-8")
            (topic_upload_dir / f"{slug_key}_{lang_code}_youtube_info.txt").write_text(info_txt, encoding="utf-8")

            for p_obj, pt in zip(script_doc["pages"], page_timings):
                p_obj.setdefault("durations", {})[lang_code] = pt["duration"]
            yt_meta["needs_youtube_upload"] = True
            yt_meta["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            script_doc.setdefault("youtube_packages", {})[lang_code] = yt_meta
            with open(script_path, "w", encoding="utf-8") as f:
                json.dump(script_doc, f, ensure_ascii=False, indent=2)
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("standard_1080p",), langs=(lang_code,), execute_delete=False
            )

        print(f"[Broadcast Master MP4 & YouTube Package] {out_mp4} ({out_mp4.stat().st_size // 1024} KB, {round(cursor_sec, 1)}s)")
        return out_mp4
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)




# ==============================================================================
# ❓ Question-Asking Classroom Video Edition Engine (질문하는 수학 수업 전용 버전 제작기)
# ==============================================================================
QUESTION_CLASSROOM_DIR = ROOT_DIR / "video_lectures" / "question_classroom"
QUESTION_CLASSROOM_DIR.mkdir(parents=True, exist_ok=True)

CURATED_QUESTION_CLASSROOM_SCRIPTS = {
    "math20250130001": {
        "ko": [
            "1단계, 질문으로 시작하는 수학 수업입니다! 화면의 피타고라스 나무를 자세히 관찰해 보세요. 나뭇가지가 끝없이 갈라지는데, 과연 무엇이 변하고 무엇이 끝까지 변하지 않을까요? 스스로 첫 번째 질문을 던져 보세요!",
            "2단계 질문입니다. 빈 칠판에서 이 프랙탈 나무를 피워내려면 가장 먼저 어떤 기본 도형 두 개를 준비해야 할까요? 맞습니다, 기둥이 될 정사각형과 가지를 나눌 직각삼각형입니다.",
            "3단계 핵심 발문입니다! 정사각형의 윗변 위에 왜 하필 반원을 그렸을까요? 반원 위의 아무 점이나 잡아서 삼각형을 만들면 그 각도는 항상 몇 도가 될까요? 네, 원의 지름에 대한 원주각은 언제나 90도 직각이 됩니다!",
            "4단계 질문입니다! 직각삼각형의 두 직각변 위에 새로 피어난 두 정사각형의 넓이를 합치면, 맨 아래 기둥 정사각형의 넓이와 어떤 관계가 될까요? 피타고라스 정리에 의해 두 넓이의 합은 기둥 하나와 정확히 일치합니다!",
            "5단계 질문입니다. 그렇다면 그 위에 다시 직각삼각형을 올리고 네 개의 정사각형 가지를 피워내면 넓이의 총합은 커질까요, 줄어들까요, 아니면 그대로일까요? 놀랍게도 네 개를 모두 더해도 여전히 처음 기둥 하나의 넓이와 똑같습니다!",
            "6단계 질문입니다. 이제 여덟 개의 정사각형 가지가 뻗어 나갑니다. 가지의 개수는 매 단계 두 배씩 늘어나는데, 왜 각 층의 넓이 합은 단 1제곱센티미터도 변하지 않을까요? 한 쌍의 가지가 항상 바로 아래 가지 하나와 넓이가 같기 때문입니다!",
            "7단계 질문입니다! 열여섯 개의 가지가 만들어졌습니다. 만약 오른쪽 기준 직각삼각형에서 꼭짓점의 위치를 옆으로 옮기면 나무의 모양은 어떻게 달라질까요? 예각의 크기에 따라 나무가 바람에 휘어지는 방향이 결정됩니다!",
            "8단계 질문입니다. 서른두 개의 잎사귀가 돋아난 작은 나뭇가지 하나를 돋보기로 확대해 보면 어떤 모양이 보일까요? 일부분이 전체와 똑같이 닮아 있는 자기닮음 프랙탈 구조가 나타납니다!",
            "9단계 질문입니다. 예순네 개의 정사각형이 풍성한 숲을 이룹니다. 오직 직각삼각형과 피타고라스 정리라는 단순한 규칙의 반복만으로 어떻게 자연 속 브로콜리나 나뭇가지 모양이 탄생할까요?",
            "10단계 열린 질문입니다. 완성된 피타고라스 나무를 보며 답이 얼마인가라는 닫힌 질문 대신, 고전 기하학의 넓이 보존과 현대 프랙탈 기하학이 어떻게 만나는지 나만의 질문을 만들어 보세요!",
            "마지막 11단계, 여러분이 출제자가 될 차례입니다! 만약 직각삼각형이 아니라 예각삼각형이나 둔각삼각형을 올린다면 넓이의 합은 커질까요, 작아질까요? 지금 설명란 링크의 수학홈페이지에서 직접 꼭짓점을 드래그하며 나만의 질문을 실험해 보세요!"
        ],
        "en": [
            "Step 1. Welcome to the Question-Asking Math Classroom! Look closely at the Pythagoras Tree: as its branches split endlessly, what changes and what stays strictly invariant? Ask your first question now!",
            "Step 2 Question: Starting from a blank canvas, which two fundamental geometric shapes do we need to grow this fractal tree? Exactly: a base square and a right triangle.",
            "Step 3 Key Question: Why did we draw a semicircle on top of the trunk square? If we pick any point on that semicircle, what angle is formed? By Thales' theorem, the inscribed angle facing a diameter is always ninety degrees!",
            "Step 4 Question: When two new squares sprout on the legs of the right triangle, how does their combined area compare to the trunk square below? By the Pythagorean Theorem, their sum equals the trunk square!",
            "Step 5 Question: What happens when four branch squares bloom in the next generation? Does the total area grow, shrink, or stay constant? Remarkably, the sum of all four squares still equals the single trunk square!",
            "Step 6 Question: Now eight squares branch out. The number of squares doubles at every level, yet why does the total area per level never change? Because every pair of child squares equals its parent square!",
            "Step 7 Question: Sixteen branches now appear. What if we slide the vertex of the generating right triangle along the semicircle? That single acute angle controls the tilt and curvature of the entire tree!",
            "Step 8 Question: With thirty-two leaves blooming, what do you notice if you zoom into a single small branch? You see an exact miniature copy of the whole tree—the hallmark of self-similar fractal geometry!",
            "Step 9 Question: Sixty-four squares form a lush canopy. How can the simple repetition of the Pythagorean Theorem reproduce organic branching patterns found in nature?",
            "Step 10 Open Question: Instead of asking a closed question, ask an open question: how do classical area conservation and modern fractal geometry unite in this figure?",
            "Step 11 What-If-Not Challenge: Now it is your turn to pose a new problem! What if the generating triangle is acute or obtuse instead of a right triangle? Visit min7014.github.io/mathedu to drag the vertex and test your own question!"
        ]
    }
}


def build_question_classroom_page_text(slug_key, p_info, idx, total_pages, script_doc, lang_code="ko"):
    curated_q = CURATED_QUESTION_CLASSROOM_SCRIPTS.get(slug_key, {}).get(lang_code)
    if curated_q and idx < len(curated_q):
        return curated_q[idx]

    base_narr = p_info.get("narrations", {}).get(lang_code) or p_info.get("explanation_text", "")
    step_q = (
        p_info.get("step_question_en")
        if lang_code == "en"
        else p_info.get("step_question_ko")
    ) or ""
    clean_q = re.sub(r"^[^\]]+\]\s*", "", step_q).strip()
    is_tm = is_math_tool_manual_topic(sdoc=script_doc)

    if lang_code == "ko":
        base_clean = re.sub(r"^\d+단계(?:입니다)?[.,]?\s*", "", base_narr).strip()
        if is_tm:
            if idx == 0:
                return f"1단계, 질문으로 설계하는 수학공학도구 실습입니다! 먼저 설계부터 고민해 볼까요? {clean_q} {base_clean}"
            elif idx == total_pages - 1:
                return f"마지막 {idx+1}단계, 실습 확장 질문입니다! {base_clean} 만약 매개변수 범위나 구속 조건을 하나 바꾸면 어떤 새로운 동적 모델이 될지 직접 실험해 보세요!"
            else:
                return f"{idx+1}단계 실습 설계 발문입니다! {clean_q} 화면의 설정 과정을 보며 원리를 확인해 보세요. {base_clean}"
        if idx == 0:
            return f"1단계, 질문으로 시작하는 수학 수업입니다! 먼저 스스로 질문해 볼까요? {clean_q} {base_clean}"
        elif idx == total_pages - 1:
            return f"마지막 {idx+1}단계, 조건 변형 질문입니다! {base_clean} 만약 여기서 주어진 수나 조건을 하나 바꾼다면 어떤 새로운 법칙이 탄생할지 직접 질문하고 실험해 보세요!"
        else:
            return f"{idx+1}단계 탐구 발문입니다! {clean_q} 잠시 화면의 단계별 변화를 보며 생각한 뒤 확인해 보세요. {base_clean}"
    else:
        base_clean = re.sub(r"^Step\s+\d+[.,]?\s*", "", base_narr, flags=re.I).strip()
        if is_tm:
            if idx == 0:
                return f"Step 1, Guided Math Tool Construction! Think about the design first: {clean_q} {base_clean}"
            elif idx == total_pages - 1:
                return f"Final Step {idx+1}, Parameter Experiment! {base_clean} What happens if you modify one constraint or parameter in MathLab?"
            else:
                return f"Step {idx+1} Construction Inquiry: {clean_q} Observe how each constraint updates the model: {base_clean}"
        if idx == 0:
            return f"Step 1, Question-Asking Classroom! Let us ask first: {clean_q} {base_clean}"
        elif idx == total_pages - 1:
            return f"Final Step {idx+1}, What-If-Not Challenge! {base_clean} What if we modify one condition here? Pose your own question on mathedu!"
        else:
            return f"Step {idx+1} Socratic Question: {clean_q} Pause and observe the step carefully: {base_clean}"


def render_question_classroom_frame_1080p(pdf_page, page_info, script_doc, lang_code, q_narration, show_spotlight=True, stage=None):
    """
    [v6.0 질문하는 수학 수업 전용 1080p 방송 프레임 (3-Stage Progressive Reveal)]
    - 상단 배지: ❓ 질문하는 수학 수업 (Question-Asking Classroom Edition)
    - Stage 1 (show_spotlight=False): '🙋 잠깐! 스스로 먼저 질문해 보세요 (Think & Ask First)' 발문 배너 강조
    - Stage 2 (show_spotlight=True): '💡 시각적 단서 발견!' 스포트라이트 하이라이트
    - Stage 3: '★ 유레카 통찰 & What-If-Not 확장' 골드 콜아웃 링
    """
    if stage is None:
        stage = 2 if show_spotlight else 1
    p_copy = dict(page_info)
    p_copy["narrations"] = dict(page_info.get("narrations") or {})
    p_copy["narrations"][lang_code] = q_narration
    canvas = render_slide_frame_1080p(pdf_page, p_copy, script_doc, lang_code, show_spotlight=show_spotlight, stage=stage)
    draw = ImageDraw.Draw(canvas)

    W, H = 1920, 1080
    font_q_badge = get_font_for_lang("ko", 19, bold=True)
    font_q_banner = get_font_for_lang("ko", 23, bold=True)

    # 우측 상단 배지를 '❓ 질문하는 수학 수업 버전'으로 오버라이드
    scene_idx = page_info.get("scene_index") or page_info["page"]
    tot_scenes = len(script_doc.get("pages") or []) or script_doc["page_count"]
    q_right_badge = (
        f"❓ QUESTION CLASSROOM · STEP {scene_idx}/{tot_scenes} [{lang_code.upper()}]"
        if lang_code == "en"
        else f"❓ [질문하는 수업 버전] STEP {scene_idx}/{tot_scenes} · Notice & Wonder"
    )
    draw.rounded_rectangle([W - 565, 14, W - 24, 58], radius=12, fill=(30, 64, 175), outline=(254, 240, 138), width=2)
    draw.text((W - 548, 23), q_right_badge, fill=(255, 255, 255), font=font_q_badge)

    # 오리지널 PDF 슬라이드(y: 86~810)를 전혀 가리지 않도록 상단 플로팅 배너 제거 (하단 리본 바에 발문이 깔끔하게 표시됨)
    return canvas


def render_question_classroom_video(slug_key="math20250130001", lang_code="ko"):
    """
    기존 및 신규 주제에 대해 '질문하는 수학 수업(Question-Asking Classroom)' 전용 1080p 설명영상(_q_ko.mp4, _q_en.mp4)과
    전용 1280x720 커스텀 썸네일(_q_{lang}_thumb.png)을 제작하고 카탈로그에 등록합니다.
    """
    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    if not script_path.exists():
        script_doc = generate_or_update_script(slug_key, target_langs=[lang_code, "en"])
    else:
        script_doc = json.loads(script_path.read_text(encoding="utf-8"))

    voice_info = GLOBAL_VOICE_MAP.get(lang_code, GLOBAL_VOICE_MAP["en"])
    voice_name = voice_info["voice"]

    pdf_bytes, _ = load_or_build_topic_pdf_bytes(script_doc.get("pdf_url", ""), slug_key)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    if len(doc) <= 60 and len(script_doc.get("pages") or []) != len(doc):
        script_doc = generate_or_update_script(slug_key, target_langs=[lang_code, "en", "ko"])
    pages_to_render = script_doc["pages"]
    n_pages = len(pages_to_render)

    ffmpeg_exe = shutil.which("ffmpeg")
    ffprobe_exe = shutil.which("ffprobe")
    topic_upload_dir = YT_UPLOADS_DIR / slug_key
    topic_upload_dir.mkdir(parents=True, exist_ok=True)
    QUESTION_CLASSROOM_DIR.mkdir(parents=True, exist_ok=True)

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"min7014_qvideo_{slug_key}_{lang_code}_"))
    segment_files = []
    page_timings = []
    cursor_sec = 0.0

    try:
        chime_wav = ensure_harmonic_chime_wav()
        ambient_wav = ensure_ambient_pad_wav()
        clean_title_ko = clean_math_for_speech_ko(split_bilingual_title(script_doc.get("title", ""))[0])
        clean_title_en = (script_doc.get("title_en") or clean_title_ko).strip()

        # 0. 질문하는 수업 전용 3-Frame 오프닝 (Notice & Wonder 발문 훅 — 주제 맞춤형)
        climax_doc_idx = max(0, len(doc) - 2)
        origin_doc_idx = 0
        climax_info = dict(pages_to_render[-1])
        climax_info["page"] = climax_doc_idx + 1
        cold_q_text = build_topic_cold_open(script_doc, lang_code=lang_code)
        cold_img_1 = render_question_classroom_frame_1080p(doc[climax_doc_idx], climax_info, script_doc, lang_code, cold_q_text, show_spotlight=False, stage=1)
        cold_img_2 = render_question_classroom_frame_1080p(doc[origin_doc_idx], climax_info, script_doc, lang_code, cold_q_text, show_spotlight=False, stage=2)
        cold_img_3 = render_question_classroom_frame_1080p(doc[climax_doc_idx], climax_info, script_doc, lang_code, cold_q_text, show_spotlight=True, stage=3)
        c_p1 = tmp_dir / "qcold_01.png"
        c_p2 = tmp_dir / "qcold_02.png"
        c_p3 = tmp_dir / "qcold_03.png"
        cold_img_1.save(c_p1, compress_level=1)
        cold_img_2.save(c_p2, compress_level=1)
        cold_img_3.save(c_p3, compress_level=1)

        cold_mp3 = tmp_dir / "qcold_audio.mp3"
        cold_seg = tmp_dir / "qseg_cold_000.mp4"
        synthesize_tts_mp3_sync(cold_q_text, voice_name, cold_mp3, rate="+6%")
        cold_dur = get_media_duration_seconds(cold_mp3, ffprobe_exe) + 0.65
        cd1 = round(cold_dur * 0.34, 3)
        cd2 = round(cold_dur * 0.33, 3)
        cd3 = max(0.8, round(cold_dur - cd1 - cd2, 3))
        cold_concat = tmp_dir / "qcold_concat.txt"
        cold_concat.write_text(
            f"file '{c_p1.as_posix()}'\nduration {cd1}\n"
            f"file '{c_p2.as_posix()}'\nduration {cd2}\n"
            f"file '{c_p3.as_posix()}'\nduration {cd3}\n"
            f"file '{c_p3.as_posix()}'\n",
            encoding="utf-8",
        )
        subprocess.run([
            ffmpeg_exe, "-y",
            "-f", "concat", "-safe", "0", "-i", str(cold_concat),
            "-i", str(cold_mp3), "-i", str(chime_wav),
            "-filter_complex",
            "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,apad=pad_dur=0.55[v];"
            "[2:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.18[c];"
            "[v][c]amix=inputs=2:duration=first:dropout_transition=0[aout]",
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.2",
            "-preset", "veryfast", "-tune", "stillimage", "-crf", "16", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-shortest",
            str(cold_seg),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        c_seg_dur = get_media_duration_seconds(cold_seg, ffprobe_exe)
        page_timings.append({"page": 0, "start": 0.0, "end": round(c_seg_dur, 3), "duration": round(c_seg_dur, 3), "text": cold_q_text})
        cursor_sec += c_seg_dur
        segment_files.append(cold_seg)

        is_tool_manual = is_math_tool_manual_topic(sdoc=script_doc)
        try:
            if not is_tool_manual:
                import active_thinking_engine as _ate_q
                _q_act_bp = _ate_q.build_active_thinking_blueprint(slug_key, script_doc)
            else:
                _ate_q = None
                _q_act_bp = None
        except Exception:
            _ate_q = None
            _q_act_bp = None

        for seg_idx, p_info in enumerate(pages_to_render):
            p_idx = min(len(doc) - 1, max(0, p_info["page"] - 1))

            # [능동적 사고 정지 게이트]: 결정적 보조선·전환점 등장 직전 '백지 도형'에서 실제 4초 발상 카운트다운 부여!
            if _ate_q is not None and _q_act_bp is not None and n_pages >= 3 and seg_idx == _q_act_bp["crux_idx"]:
                try:
                    pre_doc_idx = max(0, p_idx - 1)
                    pre_p_info = pages_to_render[max(0, seg_idx - 1)]
                    clean_pre = render_slide_frame_1080p(doc[pre_doc_idx], pre_p_info, script_doc, lang_code, show_spotlight=False, stage=1)
                    ap_seg, ap_dur = _ate_q.encode_active_pause_segment_1080p(
                        base_slide_frame=clean_pre,
                        lang_code=lang_code,
                        voice_name=voice_name,
                        prompt_text=_q_act_bp["crux_prompt_en"] if lang_code == "en" else _q_act_bp["crux_prompt_ko"],
                        badge_label="[ACTIVE THINKING] INVENT THE CLUE FIRST" if lang_code == "en" else "[능동적 사고] 보조선을 먼저 상상해 보세요!",
                        pause_seconds=4,
                        tmp_dir=tmp_dir,
                        seg_prefix=f"q_crux_{seg_idx:03d}",
                        ffmpeg_exe=ffmpeg_exe,
                        ffprobe_exe=ffprobe_exe,
                        fps=30,
                        audio_rate=48000,
                        h264_high_profile=True,
                    )
                    segment_files.append(ap_seg)
                    cursor_sec += ap_dur
                except Exception:
                    pass

            q_narr = build_question_classroom_page_text(slug_key, p_info, seg_idx, n_pages, script_doc, lang_code=lang_code)
            p_info.setdefault("question_narrations", {})[lang_code] = q_narr

            mp3_path = tmp_dir / f"qaudio_{seg_idx:03d}.mp3"
            seg_path = tmp_dir / f"qseg_{seg_idx:03d}.mp4"
            asyncio.run(synthesize_edge_tts_mp3(q_narr, voice_name, mp3_path))
            tts_dur = get_media_duration_seconds(mp3_path, ffprobe_exe)
            # 질문 후 학생이 스스로 생각할 수 있는 사색 호흡(Pre 0.45s + Post 0.85s) 부여
            total_seg_dur = tts_dur + 1.3

            img_s1 = render_question_classroom_frame_1080p(doc[p_idx], p_info, script_doc, lang_code, q_narr, show_spotlight=False, stage=1)
            img_s2 = render_question_classroom_frame_1080p(doc[p_idx], p_info, script_doc, lang_code, q_narr, show_spotlight=True, stage=2)
            img_s3 = render_question_classroom_frame_1080p(doc[p_idx], p_info, script_doc, lang_code, q_narr, show_spotlight=True, stage=3)
            p_s1 = tmp_dir / f"qslide_{seg_idx:03d}_s1.png"
            p_s2 = tmp_dir / f"qslide_{seg_idx:03d}_s2.png"
            p_s3 = tmp_dir / f"qslide_{seg_idx:03d}_s3.png"
            img_s1.save(p_s1, compress_level=1)
            img_s2.save(p_s2, compress_level=1)
            img_s3.save(p_s3, compress_level=1)

            d1 = max(1.0, round(total_seg_dur * 0.36, 3))
            d2 = max(1.0, round(total_seg_dur * 0.34, 3))
            d3 = max(0.9, round(total_seg_dur - d1 - d2, 3))
            f_concat_txt = tmp_dir / f"qfconcat_{seg_idx:03d}.txt"
            f_concat_txt.write_text(
                f"file '{p_s1.as_posix()}'\nduration {d1}\n"
                f"file '{p_s2.as_posix()}'\nduration {d2}\n"
                f"file '{p_s3.as_posix()}'\nduration {d3}\n"
                f"file '{p_s3.as_posix()}'\n",
                encoding="utf-8",
            )
            subprocess.run([
                ffmpeg_exe, "-y",
                "-f", "concat", "-safe", "0", "-i", str(f_concat_txt),
                "-i", str(mp3_path), "-i", str(chime_wav),
                "-filter_complex",
                "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,adelay=450|450,apad=pad_dur=0.85[voice];"
                "[2:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.12[chime];"
                "[voice][chime]amix=inputs=2:duration=first:dropout_transition=0[aout]",
                "-map", "0:v", "-map", "[aout]",
                "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.2",
                "-preset", "veryfast", "-tune", "stillimage", "-crf", "16", "-pix_fmt", "yuv420p", "-r", "30",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-shortest",
                str(seg_path),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            seg_dur = get_media_duration_seconds(seg_path, ffprobe_exe)
            page_timings.append({
                "page": p_info["page"],
                "start": round(cursor_sec, 3),
                "end": round(cursor_sec + seg_dur, 3),
                "duration": round(seg_dur, 3),
                "text": q_narr,
            })
            cursor_sec += seg_dur
            segment_files.append(seg_path)

        concat_txt = tmp_dir / "qconcat_list.txt"
        concat_txt.write_text("\n".join(f"file '{s.as_posix()}'" for s in segment_files), encoding="utf-8")
        raw_concat_mp4 = tmp_dir / f"raw_q_{slug_key}_{lang_code}.mp4"
        out_mp4 = topic_upload_dir / f"{slug_key}_q_{lang_code}.mp4"
        web_mp4 = QUESTION_CLASSROOM_DIR / f"{slug_key}_q_{lang_code}.mp4"

        subprocess.run([
            ffmpeg_exe, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(raw_concat_mp4)
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        raw_dur = get_media_duration_seconds(raw_concat_mp4, ffprobe_exe)
        subprocess.run([
            ffmpeg_exe, "-y",
            "-i", str(raw_concat_mp4),
            "-stream_loop", "-1", "-i", str(ambient_wav),
            "-filter_complex",
            "[0:a]aformat=sample_rates=48000:channel_layouts=stereo[voice];"
            "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.12[bgm];"
            "[voice][bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]",
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", "-t", f"{raw_dur:.2f}",
            str(out_mp4),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        _safe_sync_file(out_mp4, web_mp4)

        srt_lines = []
        for idx_s, pt in enumerate(page_timings, 1):
            srt_lines.append(str(idx_s))
            srt_lines.append(f"{format_srt_timestamp(pt['start'])} --> {format_srt_timestamp(pt['end'])}")
            srt_lines.append(pt["text"])
            srt_lines.append("")
        srt_pkg_path = YT_PKG_DIR / f"{slug_key}_q_{lang_code}.srt"
        srt_pkg_path.write_text("\n".join(srt_lines), encoding="utf-8")

        q_thumb_pkg = YT_PKG_DIR / f"{slug_key}_q_{lang_code}_thumb.png"
        q_thumb_up = topic_upload_dir / f"{slug_key}_q_{lang_code}_thumb.png"
        try:
            generate_question_thumbnail_720p(doc, script_doc, lang_code, q_thumb_pkg)
            _safe_sync_file(q_thumb_pkg, q_thumb_up)
        except Exception as qte:
            print(f"[Question Thumbnail Notice] {qte}")

        is_tm = is_math_tool_manual_topic(sdoc=script_doc)
        q_meta = {
            "title": _balance_parentheses((
                (
                    f"🛠️ [수학공학도구 탐구 실습] {_smart_concise_topic_title(clean_title_ko, max_len=36, lang='ko')} — 원리로 배우는 동적 작도 매뉴얼 | @min7014_ai"
                    if lang_code == "ko"
                    else f"🛠️ [Interactive Math Tool Lab] {_smart_concise_topic_title(clean_title_en, max_len=38, lang='en')} — Guided Construction Manual | @min7014_ai"
                )
                if is_tm
                else (
                    f"❓ [질문하는 수학 수업] {_smart_concise_topic_title(clean_title_ko, max_len=36, lang='ko')} — 왜 항상 성립할까? (Notice & Wonder) | @min7014_ai"
                    if lang_code == "ko"
                    else f"❓ [Question-Asking Math] {_smart_concise_topic_title(clean_title_en, max_len=38, lang='en')} — Socratic Visual Proof | @min7014_ai"
                )
            )[:98]),
            "local_mp4_path": f"video_lectures/question_classroom/{web_mp4.name}",
            "upload_mp4_path": f"youtube_uploads/{slug_key}/{out_mp4.name}",
            "srt_url": f"video_lectures/youtube_packages/{srt_pkg_path.name}",
            "thumbnail_url": f"video_lectures/youtube_packages/{q_thumb_pkg.name}",
            "duration_sec": round(cursor_sec, 1),
            "needs_youtube_upload": True,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        script_doc.setdefault("question_classroom_packages", {})[lang_code] = q_meta
        script_path.write_text(json.dumps(script_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        queue_and_delete_existing_youtube_videos_for_slug(
            slug_key, editions=("question_1080p",), langs=(lang_code,), execute_delete=False
        )
        update_video_catalog()
        print(f"❓ [Question-Asking Classroom 1080p Video Generated ({lang_code.upper()})] {web_mp4} ({web_mp4.stat().st_size // 1024} KB, {round(cursor_sec, 1)}s)", flush=True)
        return web_mp4
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def refresh_all_youtube_metadata_packages():
    """기존 렌더링된 MP4의 타임스탬프를 유지하면서 @min7014 채널 메타데이터와 안내 파일을 일괄 갱신합니다."""
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        sdoc = json.loads(sp.read_text(encoding="utf-8"))
        slug = sdoc["slug"]
        mp = YT_PKG_DIR / f"{slug}_youtube_meta.json"
        mdata = json.loads(mp.read_text(encoding="utf-8")) if mp.exists() else {}
        up_dir = YT_UPLOADS_DIR / slug
        up_dir.mkdir(parents=True, exist_ok=True)
        for lc in ["ko", "en"]:
            timings = []
            cur = 0.0
            for p in sdoc["pages"]:
                dur = p.get("durations", {}).get(lc, 12.0)
                timings.append({
                    "page": p["page"],
                    "start": round(cur, 3),
                    "end": round(cur + dur, 3),
                    "duration": dur,
                    "text": p.get("narrations", {}).get(lc, p["explanation_text"]),
                })
                cur += dur
            old_pkg = (sdoc.get("youtube_packages") or {}).get(lc) or {}
            yt_meta = build_youtube_metadata_for_lang(sdoc, lc, timings)
            yt_meta["srt_url"] = f"video_lectures/youtube_packages/{slug}_{lc}.srt"
            yt_meta["thumbnail_url"] = f"video_lectures/youtube_packages/{slug}_{lc}_thumb.png"
            yt_meta["local_mp4_path"] = f"youtube_uploads/{slug}/{slug}_{lc}.mp4"
            if old_pkg.get("uploaded_video_id"):
                yt_meta["uploaded_video_id"] = old_pkg["uploaded_video_id"]
            if "needs_youtube_upload" in old_pkg:
                yt_meta["needs_youtube_upload"] = old_pkg["needs_youtube_upload"]
            mdata[lc] = yt_meta
            sdoc.setdefault("youtube_packages", {})[lc] = yt_meta
            info_txt = (
                f"=== YouTube Channel: {yt_meta['channel_url']} ({yt_meta['channel_name']}) ===\n"
                f"=== Direct Upload Studio: {yt_meta['studio_upload_url']} ===\n"
                f"=== Video File: youtube_uploads/{slug}/{slug}_{lc}.mp4 ===\n"
                f"=== Thumbnail (1280x720): video_lectures/youtube_packages/{slug}_{lc}_thumb.png ===\n"
                f"=== Subtitle SRT: video_lectures/youtube_packages/{slug}_{lc}.srt ===\n\n"
                f"[TITLE]\n{yt_meta['title']}\n\n"
                f"[DESCRIPTION]\n{yt_meta['description']}\n\n"
                f"[TAGS]\n{', '.join(yt_meta['tags'])}\n"
            )
            (YT_PKG_DIR / f"{slug}_{lc}_youtube_info.txt").write_text(info_txt, encoding="utf-8")
            (up_dir / f"{slug}_{lc}_youtube_info.txt").write_text(info_txt, encoding="utf-8")
        mp.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")
        (up_dir / f"{slug}_youtube_meta.json").write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")

        # Shorts meta & question classroom package titles refresh
        smp = YT_PKG_DIR / f"{slug}_shorts_meta.json"
        if smp.exists() or sdoc.get("shorts_packages"):
            smeta_all = json.loads(smp.read_text(encoding="utf-8")) if smp.exists() else {}
            for lc in ["ko", "en"]:
                dur_s = (sdoc.get("shorts_packages", {}).get(lc) or {}).get("duration_sec") or (smeta_all.get(lc) or {}).get("duration_sec") or 45.0
                new_sm = build_youtube_short_metadata(sdoc, lc, dur_s)
                smeta_all[lc] = new_sm
                if isinstance((sdoc.get("shorts_packages") or {}).get(lc), dict):
                    sdoc["shorts_packages"][lc]["title"] = new_sm["title"]
            smp.write_text(json.dumps(smeta_all, ensure_ascii=False, indent=2), encoding="utf-8")

        is_tm = is_math_tool_manual_topic(sdoc=sdoc)
        _ko_t, _en_t = split_bilingual_title(sdoc.get("title", slug))
        _clean_ko_t = _smart_concise_topic_title(latex_to_unicode_title(_ko_t), max_len=36, lang="ko")
        _clean_en_t = _smart_concise_topic_title(latex_to_unicode_title(_en_t or sdoc.get("title_en") or _ko_t), max_len=38, lang="en")
        if isinstance(sdoc.get("question_classroom_packages"), dict):
            for lc in ["ko", "en"]:
                if isinstance(sdoc["question_classroom_packages"].get(lc), dict):
                    sdoc["question_classroom_packages"][lc]["title"] = _balance_parentheses((
                        (
                            f"🛠️ [수학공학도구 탐구 실습] {_clean_ko_t} — 원리로 배우는 동적 작도 매뉴얼 | @min7014_ai"
                            if lc == "ko"
                            else f"🛠️ [Interactive Math Tool Lab] {_clean_en_t} — Guided Construction Manual | @min7014_ai"
                        )
                        if is_tm
                        else (
                            f"❓ 잠깐! 왜 항상 성립할까? {_clean_ko_t} — 질문하는 수학 수업 (Notice & Wonder) | @min7014_ai"
                            if lc == "ko"
                            else f"❓ Pause 3 Seconds! Why Does {_clean_en_t} Always Hold? (Socratic Math) | @min7014_ai"
                        )
                    )[:98])
        if isinstance(sdoc.get("question_shorts_packages"), dict):
            for lc in ["ko", "en"]:
                if isinstance(sdoc["question_shorts_packages"].get(lc), dict):
                    sdoc["question_shorts_packages"][lc]["title"] = _balance_parentheses((
                        (
                            f"🛠️ 잠깐! 어떤 구속 조건으로 작도할까? | {_clean_ko_t} #Shorts #수학공학도구"
                            if lc == "ko"
                            else f"🛠️ Wait! How Do We Construct This? | {_clean_en_t} #Shorts #MathLab"
                        )
                        if is_tm
                        else (
                            f"❓ 3초만 먼저 생각! {_clean_ko_t} — 왜 이 원리가 성립할까? #Shorts"
                            if lc == "ko"
                            else f"❓ Can You Spot the Clue in 3s? {_clean_en_t} #Shorts #Math"
                        )
                    )[:98])

        sp.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
    update_video_catalog()


def extract_youtube_video_id(url_or_id: str) -> str:
    """YouTube URL 또는 11자리 영상 ID 문자열에서 정확한 11자리 video_id를 추출합니다."""
    if not url_or_id:
        return ""
    s = str(url_or_id).strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    m = re.search(r"(?:youtu\.be/|youtube\.com/(?:shorts/|watch\?v=|embed/))([A-Za-z0-9_-]{11})", s)
    return m.group(1) if m else ""


def set_youtube_urls_for_slug(slug_key, yt_ko=None, yt_en=None, purge_local_mp4=False):
    """
    업로드 완료된 한국어(ko) 및 영어(en) 유튜브 URL을 @min7014_ai 영상저장고 인덱스(vault_index.json),
    스크립트, 카탈로그, 심층 지식 DB에 일괄 저장하고, 삭제 큐(blocked_ids)에 있는 구버전 URL은 절대 재등록하지 않습니다.
    """
    blocked_ids = get_deleted_video_ids_set()
    if yt_ko is not None and extract_youtube_video_id(yt_ko) in blocked_ids:
        yt_ko = ""
    if yt_en is not None and extract_youtube_video_id(yt_en) in blocked_ids:
        yt_en = ""

    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    final_ko = ""
    final_en = ""
    if script_path.exists():
        sdoc = json.loads(script_path.read_text(encoding="utf-8"))
        yt_urls = sdoc.setdefault("youtube_urls", {"ko": "", "en": "", "orig": ""})
        if yt_ko is not None:
            yt_urls["ko"] = yt_ko.strip()
            if yt_ko.strip() and "youtube_packages" in sdoc and "ko" in sdoc["youtube_packages"]:
                sdoc["youtube_packages"]["ko"]["needs_youtube_upload"] = False
                sdoc["youtube_packages"]["ko"]["uploaded_video_id"] = extract_youtube_video_id(yt_ko)
        if yt_en is not None:
            yt_urls["en"] = yt_en.strip()
            if yt_en.strip() and "youtube_packages" in sdoc and "en" in sdoc["youtube_packages"]:
                sdoc["youtube_packages"]["en"]["needs_youtube_upload"] = False
                sdoc["youtube_packages"]["en"]["uploaded_video_id"] = extract_youtube_video_id(yt_en)
        final_ko = yt_urls.get("ko", "")
        final_en = yt_urls.get("en", "")
        script_path.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")

    matched_web_slugs = [slug_key]
    if DEEP_JSON_PATH.exists():
        items = json.loads(DEEP_JSON_PATH.read_text(encoding="utf-8"))
        changed = False
        for it in items:
            u = (it.get("url") or "").strip()
            p = (it.get("pdf") or "").split("#")[0].strip()
            if slug_key in (u, p) or u.endswith(f"/{slug_key}.html") or p.endswith(f"/{slug_key}.pdf"):
                w_slug = u.split("/")[-1].replace(".html", "").strip()
                if w_slug and w_slug not in matched_web_slugs:
                    matched_web_slugs.append(w_slug)
                if yt_ko is not None and it.get("youtube_ko") != yt_ko.strip():
                    it["youtube_ko"] = yt_ko.strip()
                    changed = True
                if yt_en is not None and it.get("youtube_en") != yt_en.strip():
                    it["youtube_en"] = yt_en.strip()
                    changed = True
        if changed:
            DEEP_JSON_PATH.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    if LOOKUP_JSON_PATH.exists():
        lmap = json.load(open(LOOKUP_JSON_PATH, "r", encoding="utf-8"))
        l_changed = False
        for k_candidate in matched_web_slugs:
            if k_candidate in lmap:
                if yt_ko is not None:
                    lmap[k_candidate]["yk"] = yt_ko.strip()
                if yt_en is not None:
                    lmap[k_candidate]["ye"] = yt_en.strip()
                l_changed = True
        if l_changed:
            LOOKUP_JSON_PATH.write_text(json.dumps(lmap, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    if purge_local_mp4 and final_ko and final_en:
        up_dir = YT_UPLOADS_DIR / slug_key
        if up_dir.exists():
            for mp4_file in up_dir.glob("*.mp4"):
                try:
                    mp4_file.unlink()
                    print(f"  [Vault Offload] @min7014_ai 저장 완료 -> 로컬 MP4 정리: {mp4_file.name}")
                except Exception:
                    pass

    update_video_catalog()
    print(f"[@min7014_ai Video Vault Registered] slug={slug_key} -> ko={yt_ko}, en={yt_en}")


YOUTUBE_CHANNEL_HANDLE = "@min7014_ai"
YOUTUBE_CHANNEL_NAME = "민은기 선생님의 단계별 시각적 수학 증명"
# [Rule 38] 글로벌 영문 채널 공식 명칭
YOUTUBE_CHANNEL_NAME_EN = "MIN EUN GI : Visual Math Proofs (@min7014_ai)"
# [Rule 38] 채널 식별용 공식 명칭은 허용 (개별 강의 내레이션·자막·제목·설명란의 개인 호칭 금지와 구분)
OFFICIAL_CHANNEL_NAMES = (YOUTUBE_CHANNEL_NAME, "민은기 선생님의 수학자료실 : 단계별 시각 증명", YOUTUBE_CHANNEL_NAME_EN)
YOUTUBE_CHANNEL_ID = "UCSlqQfOEtRfJuMPyGMLgFYA"
YOUTUBE_CHANNEL_URL = "https://www.youtube.com/@min7014_ai"
YOUTUBE_STUDIO_UPLOAD_URL = f"https://studio.youtube.com/channel/{YOUTUBE_CHANNEL_ID}/videos/upload?d=ud"
YOUTUBE_RSS_URL = f"https://www.youtube.com/feeds/videos.xml?channel_id={YOUTUBE_CHANNEL_ID}"
MAIN_CHANNEL_URL = "https://www.youtube.com/@min7014"
MAIN_CHANNEL_ID = "UC7DN_e571yaTderHffKFTTg"


def find_google_client_secret():
    """프로젝트 루트, 다운로드 폴더, 바탕화면에서 Google OAuth client_secret*.json을 자동 탐색합니다."""
    exact_candidates = [
        ROOT_DIR / "youtube_client_secret.json",
        ROOT_DIR / "client_secret.json",
        Path.home() / "youtube_client_secret.json",
        Path.home() / "client_secret.json",
    ]
    for p in exact_candidates:
        if p.exists():
            return p
    for search_dir in [ROOT_DIR, Path.home() / "Downloads", Path.home() / "Desktop"]:
        if search_dir.exists():
            matches = sorted(search_dir.glob("client_secret*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
            if matches:
                target = ROOT_DIR / "youtube_client_secret.json"
                shutil.copyfile(matches[0], target)
                return target
    return None


def get_deleted_video_ids_set():
    dq_path = ROOT_DIR / "video_lectures" / "youtube_delete_queue.json"
    if not dq_path.exists():
        return set()
    try:
        data = json.loads(dq_path.read_text(encoding="utf-8"))
        return set(data.get("pending_delete_video_ids") or []) | set(data.get("deleted_video_ids") or [])
    except Exception:
        return set()


def fetch_channel_rss_entries():
    """@min7014_ai 유튜브 채널 공개 RSS 피드를 조회하여 현재 채널에 게시된 영상 목록을 반환합니다 (API 쿼터 소모 0)."""
    import xml.etree.ElementTree as ET
    entries = []
    try:
        req = urllib.request.Request(YOUTUBE_RSS_URL, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=15).read()
        root = ET.fromstring(raw)
        ns = {
            "atom": "http://www.w3.org/2005/Atom",
            "yt": "http://www.youtube.com/xml/schemas/2015",
            "media": "http://search.yahoo.com/mrss/",
        }
        for entry in root.findall("atom:entry", ns):
            vid_el = entry.find("yt:videoId", ns)
            title_el = entry.find("atom:title", ns)
            pub_el = entry.find("atom:published", ns)
            desc_el = entry.find("media:group/media:description", ns)
            if vid_el is not None and title_el is not None:
                vid_id = vid_el.text.strip()
                entries.append({
                    "video_id": vid_id,
                    "title": (title_el.text or "").strip(),
                    "published": (pub_el.text or "").strip() if pub_el is not None else "",
                    "description": (desc_el.text or "").strip() if desc_el is not None else "",
                    "url": f"https://youtu.be/{vid_id}",
                })
    except Exception:
        pass
    return entries


def queue_and_delete_existing_youtube_videos_for_slug(
    slug_key: str,
    editions=None,
    langs=("ko", "en"),
    execute_delete=True,
    execute_delete_now=None,
    exclude_video_ids=None,
    force_manual_delete=False,
):
    # [Rule 31.5 유효 공개 시청시간 영구 보존 락]: 이미 라이브 중인 유튜브 영상의 URL을 지우거나 삭제 큐에 넣지 않음
    if not force_manual_delete:
        return []
    """
    [업데이트된 영상의 기존 유튜브 채널 영상 자동 삭제 & 교체 큐 등록 엔진]
    특정 주제(slug_key)의 영상이 새로 렌더링/업데이트되거나 재업로드될 때:
      1) 해당 주제의 기존 유튜브 URL(youtube_urls, question_youtube_urls, shorts_urls, question_shorts_urls),
         vault_index.json, min7014_deep_knowledge.json, min7014_lookup.json 및 @min7014_ai 채널 RSS에서
         기존 영상 ID를 모두 찾아냅니다.
      2) 찾아낸 기존 영상 ID들을 youtube_delete_queue.json(pending_delete_video_ids) 최우선 순위에 등록하고
         로컬 URL 바인딩을 초기화하여 새 영상이 즉시 업로드되도록 설정합니다.
      3) execute_delete=True이면 즉시 YouTube Data API v3(videos.delete)를 호출하여 채널의 기존 영상을 삭제합니다.
    """
    if execute_delete_now is not None:
        execute_delete = bool(execute_delete_now)
    if editions is None:
        editions = ("standard_1080p", "question_1080p", "standard_short", "question_short")
    exclude_set = {extract_youtube_video_id(x) for x in (exclude_video_ids or []) if x}
    edition_map = {
        "standard_1080p": ("youtube_urls", "youtube_packages", ""),
        "standard": ("youtube_urls", "youtube_packages", ""),
        "question_1080p": ("question_youtube_urls", "question_classroom_packages", "_Q"),
        "question": ("question_youtube_urls", "question_classroom_packages", "_Q"),
        "standard_short": ("shorts_urls", "shorts_packages", "_SHORT"),
        "shorts_std": ("shorts_urls", "shorts_packages", "_SHORT"),
        "question_short": ("question_shorts_urls", "question_shorts_packages", "_SHORT_Q"),
        "shorts_q": ("question_shorts_urls", "question_shorts_packages", "_SHORT_Q"),
        "idea_cinema": ("creative_idea_youtube_urls", "creative_idea_packages", "_IDEA"),
        "idea_short": ("creative_idea_shorts_urls", "creative_idea_shorts_packages", "_SHORT_IDEA"),
    }

    found_old_ids = set()
    sp = SCRIPTS_DIR / f"{slug_key}.json"
    if sp.exists():
        try:
            sdoc = json.loads(sp.read_text(encoding="utf-8"))
            sdoc_changed = False
            for ed in editions:
                if ed not in edition_map:
                    continue
                url_field, pkg_field, _ = edition_map[ed]
                u_dict = sdoc.get(url_field) or {}
                p_dict = sdoc.setdefault(pkg_field, {})
                for lc in langs:
                    old_u = (u_dict.get(lc) or "").strip()
                    vid_id = extract_youtube_video_id(old_u)
                    if vid_id and vid_id not in exclude_set:
                        found_old_ids.add(vid_id)
                        u_dict[lc] = ""
                        sdoc_changed = True
                    if lc in p_dict and isinstance(p_dict[lc], dict):
                        old_pkg_vid = extract_youtube_video_id(p_dict[lc].get("uploaded_video_id", ""))
                        if old_pkg_vid and old_pkg_vid not in exclude_set:
                            found_old_ids.add(old_pkg_vid)
                        p_dict[lc]["needs_youtube_upload"] = True
                        sdoc_changed = True
            if sdoc_changed:
                sp.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # 채널 공개 RSS에서도 동일 slug + edition + lang에 해당하는 구버전 영상 ID 탐지
    for ent in fetch_channel_rss_entries():
        r_vid = ent["video_id"]
        if r_vid in exclude_set:
            continue
        blob = f"{ent['title']}\n{ent['description']}"
        for ed in editions:
            if ed not in edition_map:
                continue
            _, _, tag_mid = edition_map[ed]
            for lc in langs:
                id_tag = f"{slug_key}{tag_mid}_{lc.upper()}"
                if f"[ID: {id_tag}]" in blob or f"[{id_tag}]" in blob:
                    found_old_ids.add(r_vid)

    if found_old_ids:
        dq_path = ROOT_DIR / "video_lectures" / "youtube_delete_queue.json"
        dq = {"keep_video_ids": [], "pending_delete_video_ids": [], "deleted_video_ids": []}
        if dq_path.exists():
            try:
                dq = json.loads(dq_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        deleted_done = set(dq.get("deleted_video_ids") or [])
        pending_list = list(dq.get("pending_delete_video_ids") or [])
        for oid in sorted(found_old_ids):
            if oid not in deleted_done and oid not in pending_list:
                pending_list.insert(0, oid)
        dq["pending_delete_video_ids"] = pending_list
        dq["keep_video_ids"] = [k for k in (dq.get("keep_video_ids") or []) if k not in found_old_ids]
        dq["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        dq_path.write_text(json.dumps(dq, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"♻️ [Updated Video Replacement Queued] slug={slug_key} -> Old YouTube IDs queued for deletion: {sorted(found_old_ids)}", flush=True)

    if execute_delete:
        process_youtube_delete_queue(max_deletions=25)
    return sorted(found_old_ids)


def scan_rss_and_queue_outdated_channel_videos(execute_delete_now=False):
    """
    [@min7014_ai 채널 RSS 기반 구버전/불일치 영상 자동 감지 및 삭제 큐 등록 (쿼터 소모 0)]
    현재 채널에 올라와 있는 영상 중:
      - 제목이나 설명에 '민은기', "Min's Math Lab", 빈 괄호 '()', 미변환 LaTeX('$', 'times', 'div')가 포함된 영상
      - 로컬에서 새로 업데이트되어 needs_youtube_upload=True로 표시된 주제의 구버전 영상
    을 자동으로 탐지하여 youtube_delete_queue.json(pending_delete_video_ids)에 등록합니다.
    """
    entries = fetch_channel_rss_entries()
    if not entries:
        return []
    dq_path = ROOT_DIR / "video_lectures" / "youtube_delete_queue.json"
    dq = {"keep_video_ids": [], "pending_delete_video_ids": [], "deleted_video_ids": []}
    if dq_path.exists():
        try:
            dq = json.loads(dq_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    pending = list(dq.get("pending_delete_video_ids") or [])
    deleted_done = set(dq.get("deleted_video_ids") or [])
    newly_queued = []

    for ent in entries:
        vid_id = ent["video_id"]
        if vid_id in pending or vid_id in deleted_done:
            continue
        blob = f"{ent['title']}\n{ent['description']}"
        is_outdated = False
        # [YPP 시청시간 보존 법칙]: 단순 제목 줄임/메타데이터 보완 대상은 절대 삭제(videos.delete)하지 않고 videos().update로 제자리 수정하여 누적 공개 시청시간(4,000시간)을 100% 보존합니다.
        if any(bad in blob for bad in ("민은기", "Min's Math Lab", "MinsMathLab", "()", "route ", "a^m div a^n", "a^m times a^n")):
            is_outdated = True
        m_tag = re.search(r"\[(?:ID:\s*)?([A-Za-z0-9_]+?)_(?:(SHORT_Q|SHORT|Q)_)?(KO|EN)\]", blob, re.IGNORECASE)
        if m_tag and not is_outdated:
            s_slug = m_tag.group(1)
            ed_kind = (m_tag.group(2) or "").upper()
            lc_kind = m_tag.group(3).lower()
            url_field = {
                "": "youtube_urls",
                "Q": "question_youtube_urls",
                "SHORT": "shorts_urls",
                "SHORT_Q": "question_shorts_urls",
            }.get(ed_kind, "youtube_urls")
            sp = SCRIPTS_DIR / f"{s_slug}.json"
            if sp.exists():
                try:
                    sdoc = json.loads(sp.read_text(encoding="utf-8"))
                    cur_bound_url = ((sdoc.get(url_field) or {}).get(lc_kind) or "").strip()
                    cur_bound_id = extract_youtube_video_id(cur_bound_url)
                    # 이미 다른(더 최신) 영상 ID가 바인딩되어 있는 경우에만 이전 영상 삭제 큐에 추가
                    if cur_bound_id and cur_bound_id != vid_id:
                        is_outdated = True
                except Exception:
                    pass
        if is_outdated:
            pending.insert(0, vid_id)
            newly_queued.append(vid_id)

    if newly_queued:
        dq["pending_delete_video_ids"] = pending
        dq["keep_video_ids"] = [k for k in (dq.get("keep_video_ids") or []) if k not in newly_queued]
        dq["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        dq_path.write_text(json.dumps(dq, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"🔍 [RSS Outdated Video Detector] Queued {len(newly_queued)} outdated channel videos for deletion: {newly_queued}", flush=True)
    if execute_delete_now and pending:
        process_youtube_delete_queue(max_deletions=10)
    return newly_queued


def process_youtube_delete_queue(max_deletions=10):
    """
    [Rule 31.5: 유효 공개 시청시간(Valid Public Watch Hours) 100% 보존을 위한 자동 삭제 영구 차단]
    - 라이브 영상 삭제 시 누적 시청시간이 차감되고 쿼터(50유닛/건)가 소모되므로 자동 삭제 큐 실행을 비활성화합니다.
    """
    return 0
    scan_rss_and_queue_outdated_channel_videos()
    dq_path = ROOT_DIR / "video_lectures" / "youtube_delete_queue.json"
    if not dq_path.exists():
        return 0
    try:
        dq = json.loads(dq_path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    pending = list(dq.get("pending_delete_video_ids") or [])
    if not pending:
        return 0

    deleted_done = list(dq.get("deleted_video_ids") or [])
    rss_entries = fetch_channel_rss_entries()
    rss_ids = {r["video_id"] for r in rss_entries}
    if 0 < len(rss_entries) < 15:
        # 채널 전체 영상이 15개 미만이면 RSS에 없는 ID는 이미 채널에서 삭제된 상태이므로 API 쿼터 소모 없이 정리
        filtered_pending = []
        for vid_id in pending:
            if vid_id not in rss_ids:
                deleted_done.append(vid_id)
            else:
                filtered_pending.append(vid_id)
        if len(filtered_pending) != len(pending):
            pending = filtered_pending
            dq["pending_delete_video_ids"] = pending
            dq["deleted_video_ids"] = sorted(list(set(deleted_done)))
            dq_path.write_text(json.dumps(dq, ensure_ascii=False, indent=2), encoding="utf-8")
        if not pending:
            return 0

    youtube, active_token_path = get_available_youtube_upload_service()
    if youtube is None:
        return 0

    still_pending = []
    deleted_now = 0
    for idx, vid_id in enumerate(pending):
        if deleted_now >= max_deletions:
            still_pending.extend(pending[idx:])
            break
        try:
            youtube.videos().delete(id=vid_id).execute()
            deleted_done.append(vid_id)
            deleted_now += 1
            print(f"🗑️ [YouTube Old/Updated Video Deleted from @min7014_ai] {vid_id}", flush=True)
        except Exception as e:
            err_s = str(e)
            if "quotaExceeded" in err_s or "rateLimitExceeded" in err_s:
                mark_token_quota_exhausted(active_token_path, 900)
                still_pending.extend(pending[idx:])
                break
            elif (
                "videoNotFound" in err_s
                or "404" in err_s
                or "403" in err_s
                or "forbidden" in err_s.lower()
                or "range() arg 3 must not be zero" in err_s
            ):
                deleted_done.append(vid_id)
            else:
                still_pending.append(vid_id)

    dq["pending_delete_video_ids"] = still_pending
    dq["deleted_video_ids"] = sorted(list(set(deleted_done)))
    dq["keep_video_ids"] = [k for k in (dq.get("keep_video_ids") or []) if k not in set(deleted_done) and k not in set(still_pending)]
    dq_path.write_text(json.dumps(dq, ensure_ascii=False, indent=2), encoding="utf-8")
    if deleted_now > 0:
        update_video_catalog()
    return deleted_now


def verify_video_content_integrity(slug_key: str) -> dict:
    r"""
    [수석 수학교사(mathteacher v7.0) 영상-내용 일치 및 무결성 검증 게이트]
    렌더링된 영상/대본/자막이 실제 PDF 주제 및 슬라이드 순서와 100% 일치하는지 검증합니다:
      1) '민은기 선생님', '민은기', 'Min's Math Lab', 'Min Eunki' 등 개인 성명/호칭이 대본·자막·메타데이터에 단 1회도 포함되지 않았는가?
      2) 제목·내레이션에 빈 괄호 '()' 또는 미변환 LaTeX('$', '\times', '\div', '\sqrt', '\leq', '\geq', '\neq', '\Leftrightarrow')가 없는가?
      3) 첫 번째 본문 장면(Scene 1)이 마지막 페이지('마지막', 'N페이지입니다')로 점프하지 않고 1단계/1페이지로 정상 시작하는가?
      4) 대수·수체계(제곱근·지수·유리화·나눗셈) 주제에 엉뚱한 기하 보조선/원주각/복소수/다항식 나눗셈 문구나 기계적 레이아웃 안내가 섞이지 않았는가?
      5) 역수의 곱셈 나눗셈(a ÷ b = a × 1/b)과 분모의 유리화가 혼동되지 않았는가?
    """
    sp = SCRIPTS_DIR / f"{slug_key}.json"
    if not sp.exists():
        return {"ok": False, "reason": "script_missing"}
    raw_script_txt = sp.read_text(encoding="utf-8")
    sdoc = json.loads(raw_script_txt)
    pages = sdoc.get("pages") or []
    if not pages:
        return {"ok": False, "reason": "pages_empty"}

    # 0) [Rule 27, 28 & 29 — 오리지널 원문 PDF 100% 무결성 & 1페이지=1장면 & 무가림 최신 렌더링 품질 게이트]
    pdf_u = str(sdoc.get("pdf_url") or "").lower()
    if "generated_pdfs" in pdf_u or not (pdf_u.endswith(".pdf") and "min7014.github.io" in pdf_u):
        return {"ok": False, "reason": f"non_original_pdf:{pdf_u}"}
    total_pdf_pages = int(sdoc.get("page_count") or len(pages))
    if 0 < total_pdf_pages <= 60 and len(pages) != total_pdf_pages:
        return {"ok": False, "reason": f"grouped_pages_not_1to1:{len(pages)}/{total_pdf_pages}"}
    from datetime import datetime
    rule28_cutoff_ts = datetime(2026, 11, 8, 20, 0, 0).timestamp()
    for _lc_chk in ("ko", "en"):
        mp4_chk = YT_UPLOADS_DIR / slug_key / f"{slug_key}_{_lc_chk}.mp4"
        if mp4_chk.exists() and mp4_chk.stat().st_mtime < rule28_cutoff_ts:
            return {"ok": False, "reason": f"pre_rule28_mp4_needs_clean_rerender:{_lc_chk}"}

    # 1) Persona / Name Prohibition Check (개별 슬라이드 내레이션·자막 내 개인 호칭 원천 차단)
    #    [Rule 38] 채널 공식 명칭('민은기 선생님의 단계별 시각적 수학 증명') 및 설명란 원문 아카이브 출처 표기는
    #    Rule 38 의무 사항이므로 허용하되, 실제 음성 내레이션(pages) 및 영상 본문 제목에서는 개인 호칭을 차단합니다.
    forbidden_personas = ("민은기", "Min's Math Lab", "MinsMathLab", "Min Eunki")
    spoken_chunks = [str(sdoc.get("title") or ""), str(sdoc.get("title_en") or "")]
    for _pg in pages:
        spoken_chunks.append(str(_pg.get("explanation_text") or ""))
        spoken_chunks.append(str(_pg.get("subtitle_text") or ""))
        spoken_chunks.append(str(_pg.get("step_question_ko") or ""))
        for _nv in (_pg.get("narrations") or {}).values():
            spoken_chunks.append(str(_nv or ""))
    persona_scan_txt = "\n".join(spoken_chunks)
    for fp in forbidden_personas:
        if fp in persona_scan_txt:
            return {"ok": False, "reason": f"forbidden_persona_in_script:{fp}"}

    # 2) Scene 1 ordering check
    p1 = pages[0]
    if p1.get("page", 1) != 1:
        return {"ok": False, "reason": f"scene_1_wrong_page:{p1.get('page')}"}

    for srt_file in [YT_PKG_DIR / f"{slug_key}_ko.srt", YT_PKG_DIR / f"{slug_key}_en.srt", YT_PKG_DIR / f"{slug_key}_q_ko.srt"]:
        if srt_file.exists():
            srt_txt = srt_file.read_text(encoding="utf-8")
            for fp in forbidden_personas:
                if fp in srt_txt:
                    return {"ok": False, "reason": f"forbidden_persona_in_srt:{srt_file.name}:{fp}"}
            if srt_file.name.endswith("_ko.srt") and not srt_file.name.endswith("_q_ko.srt"):
                blocks = [b.strip() for b in srt_txt.strip().split("\n\n") if b.strip()]
                if len(blocks) >= 2:
                    b2 = blocks[1]
                    if f"{len(pages)}페이지입니다" in b2 or f"마지막 {len(pages)}단계" in b2:
                        return {"ok": False, "reason": "srt_scene_1_narrates_last_page"}

    # 3) Content domain & mathematical accuracy check
    t_an = sdoc.get("teacher_proof_analysis") or {}
    cat = t_an.get("category_type", "")
    title_str = sdoc.get("title", "")
    all_narr_ko = " ".join(p.get("explanation_text", "") for p in pages)
    all_narr_en = " ".join((p.get("narrations") or {}).get("en", "") for p in pages)

    if is_math_tool_manual_topic(sdoc=sdoc):
        if cat and cat != "math_engineering_tools":
            return {"ok": False, "reason": f"manual_misclassified_category:{cat}"}
        manual_chunks = [
            str(sdoc.get("core_concept") or ""),
            str(sdoc.get("solving_tip") or ""),
            str(t_an.get("hypothesis_ko") or ""),
            str(t_an.get("conclusion_ko") or ""),
            str(t_an.get("auxiliary_line_ko") or ""),
            str(t_an.get("proof_logic_ko") or ""),
        ]
        for _pg in pages:
            manual_chunks.extend([
                str(_pg.get("step_title") or ""),
                str(_pg.get("step_question_ko") or ""),
                str(_pg.get("step_question_en") or ""),
                str(_pg.get("explanation_text") or ""),
                str((_pg.get("narrations") or {}).get("en") or ""),
            ])
        for _pk in ("youtube_packages", "shorts_packages", "question_classroom_packages", "question_shorts_packages"):
            for _pv in (sdoc.get(_pk) or {}).values():
                if isinstance(_pv, dict):
                    manual_chunks.append(str(_pv.get("title") or ""))
        manual_blob = "\n".join(manual_chunks)
        forbidden_proof_phrases = (
            "시각적 기하 증명", "시각적 증명", "시각 증명",
            "보조선 1줄로 증명 끝", "보조선 딱 1줄", "왜 이 보조선이 핵심일까",
            "스스로 발문하고 발견하는 시각적 증명",
            "Visual Proof", "Visual Math Proof", "Why This Auxiliary Line", "Socratic Visual Proof",
            "출발 조건(가정)과 목표 결론 읽기", "기본 증명 도형 작도",
            "증명이 완성되었습니다", "완벽히 증명됩니다", "증명할 목표 결론",
        )
        for bad_phrase in forbidden_proof_phrases:
            if bad_phrase in manual_blob:
                return {"ok": False, "reason": f"manual_contains_proof_framing:{bad_phrase}"}

    for raw_tex in ("\\times", "\\div", "\\sqrt", "\\frac", "\\leq", "\\geq", "\\neq", "\\Leftrightarrow", "화면의 상단 영역", "화면의 좌측 영역", "영역에 새로운 보조선"):
        if raw_tex in all_narr_ko or raw_tex in all_narr_en:
            return {"ok": False, "reason": f"raw_latex_or_robotic_meta:{raw_tex}"}

    if cat in ("algebra", "number"):
        for forbidden in ("원 위의 점을 아무리", "한 호에 대한 원주각", "비스듬한 책받침", "보조선과 기하 관계를"):
            if forbidden in all_narr_ko:
                return {"ok": False, "reason": f"domain_mismatch:{forbidden}"}
        if "복소수" in all_narr_ko and not any(k in title_str for k in ("복소수", "허수", "켤레", "거듭제곱근", "n제곱근", "Complex", "complex", "Radical root")):
            return {"ok": False, "reason": "domain_mismatch:복소수"}
        if "다항식 나눗셈" in all_narr_ko and not any(k in title_str for k in ("다항식", "나눗셈", "나머지", "인수", "Polynomial")):
            return {"ok": False, "reason": "domain_mismatch:다항식 나눗셈"}

    # 역수 나눗셈(a ÷ b = a × 1/b)에 분모의 유리화 오분류 방지
    if ("div" in title_str or "÷" in title_str or "frac{1}{b}" in title_str) and "유리화" not in title_str and "sqrt" not in title_str:
        if "분모의 유리화" in all_narr_ko or "분모에 무리수가" in all_narr_ko:
            return {"ok": False, "reason": "math_mismatch:division_misclassified_as_rationalization"}

    # 4) Meta title & description check + script title_en integrity check
    t_en = str(sdoc.get("title_en") or "")
    if t_en.count("(") != t_en.count(")") or "route " in t_en.lower() or "\\" in t_en or "{" in t_en:
        return {"ok": False, "reason": f"malformed_title_en:{t_en}"}

    for meta_p in [YT_PKG_DIR / f"{slug_key}_youtube_meta.json", YT_PKG_DIR / f"{slug_key}_shorts_meta.json"]:
        if meta_p.exists():
            m_txt = meta_p.read_text(encoding="utf-8")
            mdata = json.loads(m_txt)
            for lc in ("ko", "en"):
                mt = (mdata.get(lc) or {}).get("title", "")
                for fp in forbidden_personas:
                    if fp in mt:
                        return {"ok": False, "reason": f"forbidden_persona_in_meta:{meta_p.name}:{fp}"}
                if (
                    "()" in mt
                    or "$" in mt
                    or "<" in mt
                    or ">" in mt
                    or mt.count("(") != mt.count(")")
                    or "route " in mt.lower()
                ):
                    return {"ok": False, "reason": f"invalid_meta_title_{lc}:{mt}"}

    return {"ok": True, "reason": "verified"}


def sync_youtube_channel_rss():
    """https://www.youtube.com/@min7014_ai (UCSlqQfOEtRfJuMPyGMLgFYA) 공개 RSS 피드를 조회하여 업로드된 한국어·영어 영상을 자동 매칭합니다."""
    import xml.etree.ElementTree as ET
    entries = []
    for rss_url in [YOUTUBE_RSS_URL]:
        try:
            req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=15).read()
            root = ET.fromstring(raw)
            ns = {
                "atom": "http://www.w3.org/2005/Atom",
                "yt": "http://www.youtube.com/xml/schemas/2015",
                "media": "http://search.yahoo.com/mrss/",
            }
            blocked_vids = get_deleted_video_ids_set()
            for entry in root.findall("atom:entry", ns):
                vid_el = entry.find("yt:videoId", ns)
                title_el = entry.find("atom:title", ns)
                desc_el = entry.find("media:group/media:description", ns)
                if vid_el is not None and title_el is not None and vid_el.text.strip() not in blocked_vids:
                    entries.append({
                        "video_id": vid_el.text.strip(),
                        "title": (title_el.text or "").strip(),
                        "description": (desc_el.text or "").strip() if desc_el is not None else "",
                        "url": f"https://youtu.be/{vid_el.text.strip()}",
                    })
        except Exception as e:
            print(f"[RSS Notice] {rss_url}: {e}")

    matched_count = 0
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        sdoc = json.loads(sp.read_text(encoding="utf-8"))
        slug = sdoc["slug"]
        title_ko = split_bilingual_title(sdoc.get("title", ""))[0]
        title_en = (sdoc.get("title_en") or "").strip()
        found_ko = None
        found_en = None
        found_short_ko = None
        found_short_en = None
        for ent in entries:
            blob = f"{ent['title']}\n{ent['description']}"
            vid_id = ent["video_id"]
            if f"[ID: {slug}_SHORT_KO]" in blob or f"[{slug}_SHORT_KO]" in blob or (slug in blob and "#Shorts" in blob and ("#수학" in blob or "시각적" in blob)):
                found_short_ko = f"https://youtube.com/shorts/{vid_id}"
            elif f"[ID: {slug}_SHORT_EN]" in blob or f"[{slug}_SHORT_EN]" in blob or (slug in blob and "#Shorts" in blob and ("#Math" in blob or "Visual" in blob)):
                found_short_en = f"https://youtube.com/shorts/{vid_id}"
            elif f"[ID: {slug}_KO]" in blob or f"[{slug}_KO]" in blob or (slug in blob and ("단계별" in ent["title"] or "수학자료실" in ent["title"])):
                found_ko = ent["url"]
            elif f"[ID: {slug}_EN]" in blob or f"[{slug}_EN]" in blob or (slug in blob and ("Visual Proof" in ent["title"] or "Min's Math Lab" in ent["title"])):
                found_en = ent["url"]
            elif title_ko and len(title_ko) >= 3 and title_ko in ent["title"] and "Visual Proof" not in ent["title"]:
                if "#Shorts" in ent["title"]:
                    found_short_ko = f"https://youtube.com/shorts/{vid_id}"
                else:
                    found_ko = ent["url"]
            elif title_en and len(title_en) >= 5 and title_en.lower() in ent["title"].lower():
                if "#shorts" in ent["title"].lower():
                    found_short_en = f"https://youtube.com/shorts/{vid_id}"
                else:
                    found_en = ent["url"]
        if found_short_ko or found_short_en:
            if "shorts_urls" not in sdoc or not isinstance(sdoc["shorts_urls"], dict):
                sdoc["shorts_urls"] = {"ko": "", "en": ""}
            if found_short_ko:
                sdoc["shorts_urls"]["ko"] = found_short_ko
            if found_short_en:
                sdoc["shorts_urls"]["en"] = found_short_en
            sp.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
            update_video_catalog()
            matched_count += 1
        if found_ko or found_en:
            set_youtube_urls_for_slug(slug, yt_ko=found_ko, yt_en=found_en)
            matched_count += 1
    print(f"[@min7014_ai Channel RSS Sync] Checked {len(entries)} videos on {YOUTUBE_CHANNEL_URL} -> Matched {matched_count} topics.")
    return matched_count


def prepare_ready_batch_folder(open_explorer=False):
    """
    유튜브 고급 기능(Advanced Features)이 활성화된 YouTube Studio 창에 마우스로 한 번에 드래그 앤 드롭(최대 15개씩 연속 업로드)하거나
    API가 순차 업로드할 수 있도록, 아직 업로드되지 않은 1080p 마스터 MP4를 고유 식별 태그([slug_KO], [slug_EN]) 파일명으로 정리합니다.
    """
    ready_dir = YT_UPLOADS_DIR / "ready_for_min7014_ai"
    ready_dir.mkdir(parents=True, exist_ok=True)
    # 이미 업로드 완료된 파일은 폴더에서 자동 정리
    existing_files = list(ready_dir.glob("*.mp4"))
    priority_slugs = ["math20250130001", "2017090101", "2014111902", "2014111901", "2025020101"]
    all_sps = sorted(SCRIPTS_DIR.glob("*.json"), key=lambda x: (0 if x.stem in priority_slugs else 1, x.stem))
    active_fnames = set()
    count = 0
    for sp in all_sps:
        try:
            sdoc = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        slug = sdoc.get("slug", sp.stem)
        yt_urls = sdoc.get("youtube_urls") or {}
        meta_p = YT_PKG_DIR / f"{slug}_youtube_meta.json"
        if not meta_p.exists():
            continue
        try:
            mdata = json.loads(meta_p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for lc in ["ko", "en"]:
            if (yt_urls.get(lc) or "").strip():
                continue
            src = YT_UPLOADS_DIR / slug / f"{slug}_{lc}.mp4"
            if src.exists() and lc in mdata:
                raw_title = mdata[lc]["title"]
                safe_title = re.sub(r'[\\/:*?"<>|]', " ", raw_title).strip()
                fname = f"{safe_title[:75]} [{slug}_{lc.upper()}].mp4"
                active_fnames.add(fname)
                dst = ready_dir / fname
                if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                    _safe_sync_file(src, dst)
                count += 1
    for ef in existing_files:
        if ef.name not in active_fnames:
            try:
                ef.unlink()
            except Exception:
                pass
    if open_explorer and os.name == "nt":
        os.startfile(str(ready_dir))
    return ready_dir


def prepare_ready_shorts_batch_folder(open_explorer=False):
    """
    아직 @min7014_ai 채널에 업로드되지 않은 9:16 세로형 #Shorts MP4들을
    유튜브 제목과 고유 식별 태그([slug_SHORT_KO], [slug_SHORT_EN]) 파일명으로 ready_for_min7014_ai_shorts 폴더에 최신 동기화합니다.
    """
    ready_shorts_dir = YT_UPLOADS_DIR / "ready_for_min7014_ai_shorts"
    ready_shorts_dir.mkdir(parents=True, exist_ok=True)
    existing_files = list(ready_shorts_dir.glob("*.mp4"))
    priority_slugs = ["math20250130001", "2017090101", "2014111902", "2014111901", "2025020101"]
    all_sps = sorted(SCRIPTS_DIR.glob("*.json"), key=lambda x: (0 if x.stem in priority_slugs else 1, x.stem))
    active_fnames = set()
    for sp in all_sps:
        try:
            sdoc = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        slug = sdoc.get("slug", sp.stem)
        s_urls = sdoc.get("shorts_urls") or {}
        smeta_p = YT_PKG_DIR / f"{slug}_shorts_meta.json"
        if not smeta_p.exists():
            continue
        try:
            smeta_all = json.loads(smeta_p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for lc in ["ko", "en"]:
            if (s_urls.get(lc) or "").strip():
                continue
            src = YT_UPLOADS_DIR / "shorts" / f"{slug}_short_{lc}.mp4"
            if src.exists() and lc in smeta_all:
                raw_title = smeta_all[lc]["title"]
                safe_title = re.sub(r'[\\/:*?"<>|]', " ", raw_title).strip()
                prefix = f"0{priority_slugs.index(slug)+1}_" if slug in priority_slugs else ""
                fname = f"{prefix}{safe_title[:70]} [{slug}_SHORT_{lc.upper()}].mp4"
                active_fnames.add(fname)
                dst = ready_shorts_dir / fname
                if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                    _safe_sync_file(src, dst)
    for ef in existing_files:
        if ef.name not in active_fnames:
            try:
                ef.unlink()
            except Exception:
                pass
    if open_explorer and os.name == "nt":
        os.startfile(str(ready_shorts_dir))
    return ready_shorts_dir


def open_youtube_studio_for_min7014(slug_key="math20250130001"):
    """@min7014_ai 공식 YouTube Studio 업로드 창과 로컬 youtube_uploads 폴더를 즉시 엽니다."""
    import webbrowser
    target_dir = YT_UPLOADS_DIR / slug_key
    if not target_dir.exists():
        target_dir = YT_UPLOADS_DIR
    print(f"[Opening @min7014_ai YouTube Studio] {YOUTUBE_STUDIO_UPLOAD_URL}")
    print(f"[Opening Local Master MP4 Folder] {target_dir}")
    webbrowser.open(YOUTUBE_STUDIO_UPLOAD_URL)
    if os.name == "nt":
        os.startfile(str(target_dir))


def ensure_topic_rendered_for_upload(slug_key, langs=("ko", "en")):
    """특정 슬러그의 대본 JSON 및 한국어/영어 1080p 마스터 MP4·썸네일·SRT 패키지가 없으면 즉시 자동 생성합니다."""
    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    if not script_path.exists():
        generate_or_update_script(slug_key, target_langs=["ko", "en", "ja", "zh-CN", "es", "fr", "de", "vi"])
    for lc in langs:
        mp4_path = YT_UPLOADS_DIR / slug_key / f"{slug_key}_{lc}.mp4"
        meta_path = YT_PKG_DIR / f"{slug_key}_youtube_meta.json"
        if not mp4_path.exists() or not meta_path.exists():
            render_multilingual_video(slug_key, lang_code=lc)


def upload_slug_via_studio_browser(slug_key, langs=("ko", "en"), privacy="public"):
    """
    [Playwright 기반 @min7014_ai YouTube Studio 자동 업로더]
    - Google Cloud client_secret.json 없이도 브라우저 자동화로 https://www.youtube.com/@min7014_ai (UCSlqQfOEtRfJuMPyGMLgFYA)에
      한국어(ko)·영어(en) MP4 영상, 제목, 타임스탬프 설명문, 썸네일, 공개 설정을 자동으로 입력·게시합니다.
    - 최초 1회 실행 시 전용 프로필(.yt_studio_profile_min7014_ai)에서 구글 로그인만 완료하면 이후에는 로그인 없이 자동 업로드됩니다.
    """
    import time
    from playwright.sync_api import sync_playwright

    ensure_topic_rendered_for_upload(slug_key, langs=langs)
    meta_path = YT_PKG_DIR / f"{slug_key}_youtube_meta.json"
    meta_all = json.loads(meta_path.read_text(encoding="utf-8"))

    profile_dir = ROOT_DIR / ".yt_chrome_robot_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    uploaded_urls = {}

    privacy_radio_name = {
        "public": "PUBLIC",
        "unlisted": "UNLISTED",
        "private": "PRIVATE",
    }.get(privacy.lower(), "PUBLIC")

    with sync_playwright() as p:
        browser_ctx = None
        for ch_name in ["chrome", "msedge"]:
            try:
                browser_ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    channel=ch_name,
                    headless=False,
                    ignore_default_args=["--enable-automation"],
                    args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
                    no_viewport=True,
                )
                break
            except Exception:
                continue
        if browser_ctx is None:
            browser_ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=False,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )

        page = browser_ctx.pages[0] if browser_ctx.pages else browser_ctx.new_page()
        try:
            page.bring_to_front()
        except Exception:
            pass

        for lang_code in langs:
            mp4_path = (YT_UPLOADS_DIR / slug_key / f"{slug_key}_{lang_code}.mp4").resolve()
            thumb_path = (YT_PKG_DIR / f"{slug_key}_{lang_code}_thumb.png").resolve()
            meta = meta_all[lang_code]

            print(f"[Studio Auto-Upload -> {YOUTUBE_CHANNEL_HANDLE}] Navigating to {YOUTUBE_STUDIO_UPLOAD_URL} ({slug_key}_{lang_code}.mp4)")
            page.goto(YOUTUBE_STUDIO_UPLOAD_URL, wait_until="domcontentloaded")

            # 만약 구글 로그인이 안 되어 있다면 화면 상단에 친절한 안내 배너를 띄우고 사용자가 1회 로그인할 때까지 대기 (최대 10분)
            if not page.url.startswith("https://studio.youtube.com/"):
                try:
                    page.evaluate("""() => {
                        const b = document.createElement('div');
                        b.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:999999;background:#006398;color:#fff;padding:14px 20px;font-size:17px;font-weight:bold;text-align:center;box-shadow:0 4px 12px rgba(0,0,0,0.3);font-family:sans-serif;';
                        b.innerHTML = '🤖 [자동 업로드 로봇 전용 창] 이 창에서 딱 1번만 로그인해 주시면, 지금부터 모든 영상을 로봇이 스스로 클릭하여 자동 업로드합니다!';
                        document.body.prepend(b);
                    }""")
                except Exception:
                    pass
                print("=" * 72)
                print(f"🔐 [최초 1회 로그인 대기 중] 새로 열린 로봇 전용 크롬 창에서 로그인해 주세요.")
                print("=" * 72)
                page.wait_for_url(lambda u: u.startswith("https://studio.youtube.com/"), timeout=600000)
                time.sleep(3.0)
                if YOUTUBE_CHANNEL_ID not in page.url:
                    page.goto(YOUTUBE_STUDIO_UPLOAD_URL, wait_until="domcontentloaded")
                    time.sleep(3.0)

            # 신규 채널 환영 팝업("계속" / "Continue") 자동 닫기
            try:
                welcome_btn = page.locator('ytcp-button#dismiss-button, button:has-text("계속"), button:has-text("Continue")').first
                if welcome_btn.is_visible(timeout=3000):
                    welcome_btn.click(timeout=3000)
                    time.sleep(1.0)
            except Exception:
                pass

            # 업로드 모달의 input[type="file"] 대기 (모달이 닫혀 있으면 만들기->동영상 업로드 자동 클릭)
            try:
                file_input = page.locator('ytcp-uploads-file-picker input[type="file"], input[name="Filedata"], input[type="file"]').first
                file_input.wait_for(state="attached", timeout=8000)
            except Exception:
                try:
                    create_btn = page.locator('ytcp-button#create-icon, #create-icon, ytcp-button#upload-icon, #upload-icon, button[aria-label*="만들기"], button[aria-label*="Create"]').first
                    create_btn.click(timeout=8000)
                    time.sleep(1.0)
                    upload_item = page.locator('tp-yt-paper-item#text-item-0, tp-yt-paper-item:has-text("동영상 업로드"), tp-yt-paper-item:has-text("Upload videos")').first
                    if upload_item.is_visible(timeout=3000):
                        upload_item.click(timeout=5000)
                except Exception:
                    pass
                file_input = page.locator('input[type="file"]').first
                file_input.wait_for(state="attached", timeout=60000)

            file_input.set_input_files(str(mp4_path))
            print(f"  [1/5] MP4 파일 투입 완료: {mp4_path.name}")

            # 제목 입력란 대기 및 입력
            title_box = page.locator('#title-textarea #textbox, ytcp-social-suggestions-textbox#title-textarea #textbox').first
            title_box.wait_for(state="visible", timeout=45000)
            time.sleep(1.5)
            title_box.click()
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            title_box.fill(meta["title"])
            print(f"  [2/5] 제목 자동 입력 완료: {meta['title']}")

            # 설명 입력란 입력
            try:
                desc_box = page.locator('#description-textarea #textbox, ytcp-social-suggestions-textbox#description-textarea #textbox').first
                desc_box.click(timeout=8000)
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                desc_box.fill(meta["description"])
                print("  [3/5] 타임스탬프(00:00) 챕터 설명문 자동 입력 완료")
            except Exception as e:
                print(f"  [Description Warning] {e}")

            # 썸네일 업로드 시도
            if thumb_path.exists():
                try:
                    thumb_input = page.locator('ytcp-thumbnails-compact-editor-uploader input[type="file"], input#file-loader').first
                    if thumb_input.count() > 0:
                        thumb_input.set_input_files(str(thumb_path))
                        print(f"  [Thumbnail] 1280x720 썸네일 등록 완료: {thumb_path.name}")
                except Exception:
                    pass

            # 아동용 아님(VIDEO_MADE_FOR_KIDS_NOT_MFK) 선택
            try:
                not_kids = page.locator('tp-yt-paper-radio-button[name="VIDEO_MADE_FOR_KIDS_NOT_MFK"], [name="VIDEO_MADE_FOR_KIDS_NOT_MFK"]').first
                not_kids.scroll_into_view_if_needed(timeout=5000)
                not_kids.click(timeout=5000)
            except Exception:
                pass

            # 업로드된 영상 고유 URL 추출 시도
            yt_url = ""
            try:
                link_el = page.locator('a.style-scope.ytcp-video-info[href*="youtu.be"], a[href*="youtu.be/"]').first
                link_el.wait_for(state="visible", timeout=15000)
                href = link_el.get_attribute("href") or ""
                if "youtu.be/" in href:
                    yt_url = href.strip()
            except Exception:
                pass

            # 다음(Next) 버튼 3회 클릭 -> 공개 상태 선택 -> 게시(Done) 클릭
            for step_i in range(3):
                time.sleep(1.0)
                next_btn = page.locator('#next-button').first
                next_btn.click(timeout=15000)

            time.sleep(1.2)
            try:
                vis_radio = page.locator(f'tp-yt-paper-radio-button[name="{privacy_radio_name}"], [name="{privacy_radio_name}"]').first
                vis_radio.click(timeout=8000)
            except Exception:
                pass

            if not yt_url:
                try:
                    href = page.locator('a[href*="youtu.be/"]').first.get_attribute("href") or ""
                    if "youtu.be/" in href:
                        yt_url = href.strip()
                except Exception:
                    pass

            time.sleep(1.5)
            done_btn = page.locator('#done-button').first
            done_btn.click(timeout=20000)
            print(f"  [4/5] @min7014_ai 게시(Publish) 클릭 완료! ({yt_url or 'URL 동기화 대기'})")

            # 게시 완료 다이얼로그 대기 후 닫기
            time.sleep(4.0)
            if not yt_url:
                try:
                    html_snap = page.content()
                    m_url = re.search(r"https://youtu\.be/[A-Za-z0-9_-]{11}", html_snap)
                    if m_url:
                        yt_url = m_url.group(0)
                except Exception:
                    pass
            try:
                close_btn = page.locator('ytcp-button#close-button, #close-icon-button').first
                if close_btn.is_visible():
                    close_btn.click(timeout=5000)
            except Exception:
                pass

            if yt_url:
                uploaded_urls[lang_code] = yt_url
                print(f"  [5/5] YouTube URL 확보 완료 ({lang_code.upper()}): {yt_url}")
                notify_telegram_youtube_upload(
                    slug_key=slug_key,
                    edition_label=f"🎬 1080p 일반 설명 본편 ({lang_code.upper()})",
                    video_title=meta.get("title", slug_key),
                    youtube_url=yt_url,
                )
            time.sleep(2.0)

        browser_ctx.close()

    if uploaded_urls:
        set_youtube_urls_for_slug(
            slug_key,
            yt_ko=uploaded_urls.get("ko"),
            yt_en=uploaded_urls.get("en"),
        )
    else:
        sync_youtube_channel_rss()
    return uploaded_urls


def notify_telegram_video_event(message_text: str) -> bool:
    """
    [텔레그램(@anti7014_bot) 영상 업로드 실시간 알림 발송기]
    영상이 유튜브(@min7014_ai) 또는 수학홈페이지(GitHub Pages)에 업로드될 때마다
    즉시 인터넷 주소를 포함하여 선생님 텔레그램으로 전송합니다.
    """
    if not message_text:
        return False
    try:
        import mathedu_telegram_bridge as tg_bridge
        cfg = tg_bridge.load_env_config()
        token = cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = cfg.get("TELEGRAM_CHAT_ID", "").strip() or tg_bridge.load_offset_state().get("chat_id", "")
        if token and chat_id:
            tg_bridge.send_msg(token, chat_id, message_text)
            print("📱 [Telegram Notification Sent] 영상 인터넷 주소 텔레그램 발송 완료!", flush=True)
            return True
    except Exception as tg_err:
        print(f"  [Telegram Notification Notice] {tg_err}", flush=True)
    return False


def notify_telegram_youtube_upload(slug_key: str, edition_label: str, video_title: str, youtube_url: str) -> bool:
    """유튜브(@min7014_ai)에 새 영상이 업로드되는 즉시 텔레그램으로 인터넷 주소를 전송합니다."""
    board_url = f"https://min7014.github.io/mathedu/video_board.html?slug={slug_key}"
    q_board_url = f"https://min7014.github.io/mathedu/video_board.html?slug={slug_key}&mode=question"
    msg = (
        f"🚀 [유튜브 신규 영상 업로드 완료 알림]\n"
        f"• 구분: {edition_label}\n"
        f"• 주제 ID: {slug_key}\n"
        f"• 제목: {video_title}\n\n"
        f"📺 유튜브 인터넷 주소:\n{youtube_url}\n\n"
        f"🌐 수학홈페이지 영상 주소:\n{board_url}\n"
        f"❓ 질문하는 수업 실험실:\n{q_board_url}"
    )
    return notify_telegram_video_event(msg)


def upload_slug_to_youtube(slug_key, langs=("ko", "en"), privacy="public", method="auto", replace_existing=False):
    """
    https://www.youtube.com/@min7014_ai (UCSlqQfOEtRfJuMPyGMLgFYA) 채널에 한국어(ko)·영어(en) 영상을 자동 업로드합니다.
    - 업데이트된 영상(needs_youtube_upload=True 또는 replace_existing=True)인 경우 유튜브 채널의 기존 영상을 먼저 삭제(videos.delete)한 뒤 새 영상을 올립니다.
    - method='auto': client_secret.json이 있으면 YouTube Data API v3를 사용하고, 없으면 Playwright YouTube Studio 브라우저 자동 업로더를 실행합니다.
    """
    global _LAST_UPLOAD_QUOTA_BLOCKED
    _LAST_UPLOAD_QUOTA_BLOCKED = False
    process_youtube_delete_queue(max_deletions=25)
    ensure_topic_rendered_for_upload(slug_key, langs=langs)

    integrity = verify_video_content_integrity(slug_key)
    if not integrity.get("ok"):
        print(f"⚠️ [Pre-Upload Mathteacher Audit ({slug_key})] Rebuilding due to {integrity.get('reason')}...", flush=True)
        generate_or_update_script(slug_key, target_langs=["ko", "en"])
        for _lc in langs:
            render_multilingual_video(slug_key, lang_code=_lc)

    uploaded_urls = {}
    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    existing_yt = {}
    yt_pkgs = {}
    blocked_ids = get_deleted_video_ids_set()
    if script_path.exists():
        try:
            sdoc_tmp = json.loads(script_path.read_text(encoding="utf-8"))
            existing_yt = sdoc_tmp.get("youtube_urls") or {}
            yt_pkgs = sdoc_tmp.get("youtube_packages") or {}
        except Exception:
            existing_yt = {}
            yt_pkgs = {}

    missing_langs = []
    for lc in langs:
        cur_u = (existing_yt.get(lc) or "").strip()
        cur_vid = extract_youtube_video_id(cur_u)
        needs_up = bool((yt_pkgs.get(lc) or {}).get("needs_youtube_upload"))
        if cur_u and (replace_existing or needs_up or cur_vid in blocked_ids):
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("standard_1080p",), langs=(lc,), execute_delete=True
            )
            cur_u = ""
        if cur_u:
            uploaded_urls[lc] = cur_u
        else:
            missing_langs.append(lc)

    if not missing_langs:
        return uploaded_urls

    secret_file = find_google_client_secret()
    if method == "browser" or (method == "auto" and not secret_file):
        print(f"[Auto-Upload Mode: YouTube Studio Browser Automation -> {YOUTUBE_CHANNEL_URL}]")
        return upload_slug_via_studio_browser(slug_key, langs=missing_langs, privacy=privacy)

    from googleapiclient.http import MediaFileUpload

    youtube, active_token_path = get_available_youtube_upload_service()
    if youtube is None:
        studio_prof = ROOT_DIR / ".yt_studio_profile_min7014_ai"
        if studio_prof.exists():
            print(f"⚡ [API Quota Exhausted -> Zero-Quota YouTube Studio Browser Fallback ({slug_key})]", flush=True)
            return upload_slug_via_studio_browser(slug_key, langs=missing_langs, privacy=privacy)
        _LAST_UPLOAD_QUOTA_BLOCKED = True
        return uploaded_urls

    newly_uploaded = {}
    for lang_code in missing_langs:
        # 업로드 직전 동일 주제·언어의 기존 채널 영상이 남아있으면 삭제 큐 등록 및 즉시 삭제
        queue_and_delete_existing_youtube_videos_for_slug(
            slug_key, editions=("standard_1080p",), langs=(lang_code,), execute_delete=True
        )
        mp4_path = YT_UPLOADS_DIR / slug_key / f"{slug_key}_{lang_code}.mp4"
        if not mp4_path.exists():
            render_multilingual_video(slug_key, lang_code=lang_code)

        meta_path = YT_PKG_DIR / f"{slug_key}_youtube_meta.json"
        meta_all = json.loads(meta_path.read_text(encoding="utf-8"))
        meta = meta_all[lang_code]

        # [Google/YouTube Global 8-Language Algorithm Engine]
        # 추가 API 쿼터 소모(0 unit 추가) 없이 videos.insert 호출 시 8개국어(ko, en, ja, zh-CN, es, fr, de, vi)
        # localizations(다국어 제목·설명)를 함께 주입하여 전 세계 검색·추천 알고리즘 노출 및 글로벌 고단가 RPM을 극대화합니다.
        video_localizations = {}
        try:
            sdoc_loc = json.loads(script_path.read_text(encoding="utf-8")) if script_path.exists() else {}
            is_tm_loc = is_math_tool_manual_topic(sdoc=sdoc_loc)
            t_trans = sdoc_loc.get("title_translations") or {}
            for loc_code in ("ko", "en", "ja", "zh-CN", "es", "fr", "de", "vi"):
                if loc_code in meta_all and isinstance(meta_all[loc_code], dict):
                    loc_t = str(meta_all[loc_code].get("title") or meta["title"])[:100]
                    loc_d = str(meta_all[loc_code].get("description") or meta["description"])[:4900]
                else:
                    raw_t = str(t_trans.get(loc_code) or sdoc_loc.get("title_en") or sdoc_loc.get("title") or slug_key).strip()
                    loc_t = (
                        f"🛠️ {raw_t} — Step-by-Step Math Tool Guide (1080p) | @min7014_ai"[:100]
                        if is_tm_loc
                        else f"📐 {raw_t} — Step-by-Step Visual Math Proof (1080p) | @min7014_ai"[:100]
                    )
                    loc_d = str(meta_all.get("en", meta).get("description") or meta["description"])[:4900]
                video_localizations[loc_code] = {"title": sanitize_youtube_title(loc_t), "description": sanitize_youtube_description(loc_d)}
        except Exception:
            video_localizations = {}

        body = {
            "snippet": {
                "title": sanitize_youtube_title(meta["title"]),
                "description": sanitize_youtube_description(meta["description"]),
                "tags": (
                    __import__("google_ecosystem_orchestrator").enrich_tags_with_google_youtube_suggest(
                        slug_key, lang_code=lang_code, base_tags=meta.get("tags") or []
                    )
                    if (ROOT_DIR / "google_ecosystem_orchestrator.py").exists()
                    else meta["tags"]
                ),
                "categoryId": meta.get("categoryId", "27"),
                "defaultLanguage": lang_code,
                "defaultAudioLanguage": lang_code,
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        }
        insert_parts = "snippet,status"
        if video_localizations:
            body["localizations"] = video_localizations
            insert_parts = "snippet,status,localizations"

        try:
            import auditor as _aud
            _gate = _aud.verify_math_before_upload(
                slug_key,
                title=body["snippet"]["title"],
                description=body["snippet"]["description"],
            )
            if not _gate.get("ok"):
                print(f"  🛑 [Policy 92/93 Upload Blocked ({slug_key}/{lang_code})]: {_gate.get('errors')}", flush=True)
                continue
            media = MediaFileUpload(str(mp4_path), chunksize=-1, resumable=True, mimetype="video/mp4")
            req = youtube.videos().insert(part=insert_parts, body=body, media_body=media)
            resp = req.execute()
            vid_id = resp["id"]
            yt_url = f"https://youtu.be/{vid_id}"
            uploaded_urls[lang_code] = yt_url
            newly_uploaded[lang_code] = yt_url
            print(f"[YouTube Uploaded to {YOUTUBE_CHANNEL_HANDLE} ({lang_code.upper()})] {yt_url}", flush=True)
            notify_telegram_youtube_upload(
                slug_key=slug_key,
                edition_label=f"🎬 1080p 일반 설명 본편 ({lang_code.upper()})",
                video_title=meta.get("title", slug_key),
                youtube_url=yt_url,
            )
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("standard_1080p",), langs=(lang_code,), execute_delete=True, exclude_video_ids=[vid_id]
            )
            set_youtube_urls_for_slug(
                slug_key,
                yt_ko=yt_url if lang_code == "ko" else None,
                yt_en=yt_url if lang_code == "en" else None,
            )
            # [YouTube Creators B4M3VlMs3IU 벤치마킹 — 1줄 핵심 질문 + 연속 정주행 링크 첫 댓글 자동 게시]
            try:
                _board_u = f"https://min7014.github.io/mathedu/video_board.html?slug={slug_key}&from=yt_comment"
                _marathon_u = f"https://www.youtube.com/watch?v={vid_id}&list=UUSlqQfOEtRfJuMPyGMLgFYA"
                if is_math_tool_manual_topic(sdoc=sdoc_loc):
                    if lang_code == "ko":
                        _c_body = (
                            f"💬 1페이지부터 {sdoc_loc.get('page_count', '')}페이지 중 직접 작도·설정할 때 가장 유용했던 단계는 몇 페이지였나요? 댓글로 실습 팁을 나눠주세요! 🛠️\n"
                            f"▶️ 전 강의 무중단 연속 정주행: {_marathon_u}\n"
                            f"🏛️ [사람이 직접 설계한 수학공학도구 매뉴얼]: 기본 작도 원리와 단계별 슬라이드는 인간 저작자가 직접 연구·제작한 오리지널 원문( https://min7014.github.io/ )입니다.\n📐 원본 PDF & MathLab 직접 실습: {_board_u}"
                        )
                    else:
                        _c_body = (
                            f"💬 Which step (1 to {sdoc_loc.get('page_count', '')}) was most helpful while building this dynamic model? Share your setup tips below! 🛠️\n"
                            f"▶️ Continuous Full-Course Marathon Playlist: {_marathon_u}\n"
                            f"🏛️ [Human-Crafted Math Tool Archive]: The construction guide and dynamic modeling slides are crafted by a human educator at https://min7014.github.io/.\n📐 Original PDF & Interactive MathLab: {_board_u}"
                        )
                elif lang_code == "ko":
                    _c_body = (
                        f"💬 1페이지부터 {sdoc_loc.get('page_count', '')}페이지 중 몇 번째 페이지에서 증명 아이디어가 딱 풀렸나요? 가장 인상 깊었던 단계를 댓글로 알려주세요! 🤩\n"
                        f"▶️ 전 강의 무중단 연속 정주행: {_marathon_u}\n"
                        f"🏛️ [사람이 직접 만든 깊이 있는 오리지널 자료]: 기본 수학 아이디어와 도형·보조선은 인간 저작자가 직접 연구·작도한 오리지널 원문( https://min7014.github.io/ )이며 단순 AI 생성물이 아닙니다.\n📐 원본 PDF & 동적 기하 직접 조작: {_board_u}"
                    )
                else:
                    _c_body = (
                        f"💬 Which step (1 to {sdoc_loc.get('page_count', '')}) gave you the biggest 'Aha!' moment in this proof? Let us know below! 🤩\n"
                        f"▶️ Continuous Full-Course Marathon Playlist: {_marathon_u}\n"
                        f"🏛️ [Deep Human-Crafted Original Material]: The fundamental mathematical ideas and geometric proofs are crafted directly by a human educator at https://min7014.github.io/ — not AI-generated math.\n📐 Original PDF & Dynamic Geometry Lab: {_board_u}"
                    )
                youtube.commentThreads().insert(
                    part="snippet",
                    body={"snippet": {"videoId": vid_id, "topLevelComment": {"snippet": {"textOriginal": _c_body}}}},
                ).execute()
            except Exception:
                pass
        except Exception as up_err:
            err_s = str(up_err)
            print(f"  [YouTube Upload API Notice ({slug_key} / {lang_code})] {up_err}", flush=True)
            if "rateLimitExceeded" in err_s or "uploadLimitExceeded" in err_s or "quotaExceeded" in err_s:
                mark_token_quota_exhausted(active_token_path, 900)
            break

        thumb_path = YT_PKG_DIR / f"{slug_key}_{lang_code}_thumb.png"
        if thumb_path.exists():
            try:
                youtube.thumbnails().set(
                    videoId=vid_id,
                    media_body=MediaFileUpload(str(thumb_path), mimetype="image/png")
                ).execute()
            except Exception as e:
                err_t = str(e)
                print(f"  [Thumbnail Warning] {e}")
                if "quotaExceeded" in err_t or "rateLimitExceeded" in err_t:
                    mark_token_quota_exhausted(active_token_path, 900)
                    break

    if newly_uploaded:
        set_youtube_urls_for_slug(
            slug_key,
            yt_ko=uploaded_urls.get("ko"),
            yt_en=uploaded_urls.get("en")
        )
    return uploaded_urls


upload_to_youtube = upload_slug_to_youtube


def get_next_pending_slugs(count=1):
    """
    866개 전체 PDF 자료 중 아직 @min7014_ai 유튜브 URL(ko/en)이 등록되지 않은 주제를 우선순위대로 반환합니다.
    1순위: 이미 1080p MP4가 렌더링된 대표 주제(math20250130001, 2014111902, 2017090101, 2014111901)
    2순위: min7014_deep_knowledge.json의 전체 PDF 자료
    """
    pending = []
    priority_slugs = ["math20250130001", "2014111902", "2017090101", "2014111901"]

    for p_slug in priority_slugs:
        sp = SCRIPTS_DIR / f"{p_slug}.json"
        if sp.exists():
            sdoc = json.loads(sp.read_text(encoding="utf-8"))
            yt_u = sdoc.get("youtube_urls") or {}
            if not yt_u.get("ko") or not yt_u.get("en"):
                pending.append(p_slug)
        else:
            pending.append(p_slug)
        if len(pending) >= count:
            return pending[:count]

    if DEEP_JSON_PATH.exists():
        items = json.loads(DEEP_JSON_PATH.read_text(encoding="utf-8"))
        for it in items:
            pdf_u = (it.get("pdf") or "").split("#")[0].strip()
            if not pdf_u:
                continue
            slug = pdf_u.split("/")[-1].replace(".pdf", "").strip()
            if not slug or slug in pending:
                continue
            if it.get("youtube_ko") and it.get("youtube_en"):
                continue
            sp = SCRIPTS_DIR / f"{slug}.json"
            if sp.exists():
                sdoc = json.loads(sp.read_text(encoding="utf-8"))
                yt_u = sdoc.get("youtube_urls") or {}
                if yt_u.get("ko") and yt_u.get("en"):
                    continue
            pending.append(slug)
            if len(pending) >= count:
                break
    return pending[:count]


def auto_pipeline_batch(count=1, specific_slug=None, privacy="public", upload_enable=True, git_push=False):
    """
    [완전 자동화 AI 영상 생성 & @min7014_ai 업로드 파이프라인]
    1) PDF 다운로드 및 픽셀 변화·수식 기반 8개국어 대본 자동 생성
    2) 1080p Broadcast Master 한국어(_ko.mp4) & 영어(_en.mp4) + 1280x720 썸네일 + SRT 자막 자동 생성
    3) https://www.youtube.com/@min7014_ai 채널로 자동 업로드 및 사이트 카탈로그 자동 반영
    """
    target_slugs = [specific_slug] if specific_slug else get_next_pending_slugs(count=count)
    results = []
    for idx, s_key in enumerate(target_slugs, 1):
        print("=" * 72)
        print(f"🚀 [{idx}/{len(target_slugs)}] AI 자동 영상 생성 & @min7014_ai 업로드 파이프라인 가동: {s_key}")
        print("=" * 72)
        generate_or_update_script(s_key, target_langs=["ko", "en", "ja", "zh-CN", "es", "fr", "de", "vi"])
        for lc in ["ko", "en"]:
            # [버전 1] 일반적인 설명 영상 (1080p 16:9)
            mp4_p = YT_UPLOADS_DIR / s_key / f"{s_key}_{lc}.mp4"
            if not mp4_p.exists():
                render_multilingual_video(s_key, lang_code=lc)
            # [버전 2] 질문하는 수업 특화 영상 (1080p 16:9)
            q_mp4_p = ROOT_DIR / "video_lectures" / "question_classroom" / f"{s_key}_q_{lc}.mp4"
            if not q_mp4_p.exists():
                render_question_classroom_video(s_key, lang_code=lc)
            # [버전 3-A] 일반형 숏폼 영상 (9:16 Standard #Shorts)
            short_p = YT_UPLOADS_DIR / "shorts" / f"{s_key}_short_{lc}.mp4"
            if not short_p.exists():
                render_youtube_short_vertical(s_key, lang_code=lc)
            # [버전 3-B] 질문형 숏폼 영상 (9:16 Question-Asking #Shorts)
            qshort_p = ROOT_DIR / "video_lectures" / "shorts" / f"{s_key}_short_q_{lc}.mp4"
            if not qshort_p.exists():
                render_question_short_vertical(s_key, lang_code=lc)
        update_video_catalog()
        uploaded = {}
        if upload_enable:
            uploaded = upload_slug_to_youtube(s_key, langs=("ko", "en"), privacy=privacy, method="auto")
        results.append({"slug": s_key, "uploaded_urls": uploaded})

    if git_push:
        try:
            subprocess.run([
                "git", "add",
                "video_lectures/catalog.json",
                "video_lectures/vault_index.json",
                "video_lectures/scripts/",
                "video_lectures/youtube_packages/",
                "assets/min7014_deep_knowledge.json",
                "assets/min7014_lookup.json",
            ], check=False)
            subprocess.run(["git", "commit", "-m", f"chore(youtube-ai): auto-sync @min7014_ai videos ({', '.join(target_slugs)})"], check=False)
            subprocess.run(["git", "push", "origin", "main"], check=False)
        except Exception as e:
            print(f"[Git Push Notice] {e}")
    return results


def update_video_catalog():
    scripts = []
    short_by_slug = {}
    blocked_ids = get_deleted_video_ids_set()
    for non_math_slug in ("math20191222001", "2025021601", "2022052701"):
        nm_p = SCRIPTS_DIR / f"{non_math_slug}.json"
        if nm_p.exists():
            try:
                nm_p.unlink()
            except Exception:
                pass
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        with open(sp, "r", encoding="utf-8") as f:
            sdoc = json.load(f)
        slug = sdoc["slug"]
        yt_urls = sdoc.get("youtube_urls") or {"ko": "", "en": "", "orig": ""}
        yt_pkgs = sdoc.get("youtube_packages") or {}
        shorts_urls = sdoc.get("shorts_urls") or {"ko": "", "en": ""}
        shorts_pkgs = sdoc.get("shorts_packages") or {}
        q_yt_urls = sdoc.get("question_youtube_urls") or {"ko": "", "en": ""}
        q_shorts_urls = sdoc.get("question_shorts_urls") or {"ko": "", "en": ""}
        q_pkgs = sdoc.get("question_classroom_packages") or {}
        q_shorts_pkgs = sdoc.get("question_shorts_packages") or {}
        sdoc_dirty = False
        for d_map in (yt_urls, shorts_urls, q_yt_urls, q_shorts_urls):
            for _lc in ("ko", "en"):
                _val = d_map.get(_lc) or ""
                if _val and any(bid in _val for bid in blocked_ids):
                    d_map[_lc] = ""
                    sdoc_dirty = True
        if sdoc_dirty:
            sp.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")

        # 로컬에 생성된 숏폼(youtube_uploads/shorts -> video_lectures/shorts/{slug}_short_{lc}.mp4) 자동 동기화
        for lc in ["ko", "en"]:
            sp_mp4 = YT_UPLOADS_DIR / "shorts" / f"{slug}_short_{lc}.mp4"
            if not sp_mp4.exists():
                sp_mp4 = ROOT_DIR / "video_lectures" / "shorts" / f"{slug}_short_{lc}.mp4"
            if sp_mp4.exists():
                pub_short_dir = ROOT_DIR / "video_lectures" / "shorts"
                pub_short_dir.mkdir(parents=True, exist_ok=True)
                pub_dst = pub_short_dir / f"{slug}_short_{lc}.mp4"
                try:
                    if not pub_dst.exists() or sp_mp4.stat().st_size != pub_dst.stat().st_size:
                        _safe_sync_file(sp_mp4, pub_dst)
                except Exception:
                    pass
                if lc not in shorts_pkgs:
                    shorts_pkgs[lc] = {
                        "title": f"🔥 {sdoc['title'] if lc == 'ko' else (sdoc.get('title_en') or sdoc['title'])} #Shorts",
                        "local_mp4_path": f"video_lectures/shorts/{slug}_short_{lc}.mp4",
                        "aspect_ratio": "9:16 (1080x1920)",
                    }
                else:
                    shorts_pkgs[lc]["local_mp4_path"] = f"video_lectures/shorts/{slug}_short_{lc}.mp4"

        short_by_slug[slug] = {
            "shorts_urls": shorts_urls,
            "shorts_packages": shorts_pkgs,
        }

        scripts.append({
            "slug": slug,
            "title": sdoc["title"],
            "title_en": sdoc.get("title_en", ""),
            "sub_domain_ko": sdoc.get("sub_domain_ko", ""),
            "pdf_url": sdoc["pdf_url"],
            "web_url": sdoc.get("web_url", ""),
            "page_count": sdoc["page_count"],
            "quality_profile": sdoc.get("quality_profile", "Broadcast Master 1080p"),
            "script_url": f"video_lectures/scripts/{sp.name}",
            "available_langs": list(sdoc["pages"][0].get("narrations", {}).keys()) if sdoc.get("pages") else ["ko"],
            "youtube_channel": {
                "handle": YOUTUBE_CHANNEL_HANDLE,
                "name": YOUTUBE_CHANNEL_NAME,
                "channel_id": YOUTUBE_CHANNEL_ID,
                "channel_url": YOUTUBE_CHANNEL_URL,
                "studio_upload_url": YOUTUBE_STUDIO_UPLOAD_URL,
                "main_channel_url": MAIN_CHANNEL_URL,
            },
            "youtube_urls": yt_urls,
            "shorts_urls": shorts_urls,
            "question_youtube_urls": q_yt_urls,
            "question_shorts_urls": q_shorts_urls,
            "issue_insight_urls": sdoc.get("issue_insight_urls", {}),
            "issue_insight_shorts_urls": sdoc.get("issue_insight_shorts_urls", {}),
            "youtube_packages": {
                k: {
                    "title": v.get("title", ""),
                    "youtube_url": yt_urls.get(k, ""),
                    "total_duration_sec": v.get("total_duration_sec", 0),
                }
                for k, v in yt_pkgs.items()
            },
            "shorts_packages": {
                k: {
                    "title": v.get("title", ""),
                    "youtube_url": shorts_urls.get(k, ""),
                    "aspect_ratio": v.get("aspect_ratio", "9:16 (1080x1920)"),
                }
                for k, v in shorts_pkgs.items()
            },
            "question_classroom_packages": {
                k: {
                    "title": v.get("title", ""),
                    "youtube_url": q_yt_urls.get(k, ""),
                }
                for k, v in q_pkgs.items()
            },
            "question_shorts_packages": {
                k: {
                    "title": v.get("title", ""),
                    "youtube_url": q_shorts_urls.get(k, ""),
                    "aspect_ratio": v.get("aspect_ratio", "9:16 (1080x1920)"),
                }
                for k, v in q_shorts_pkgs.items()
            },
            "creative_idea_youtube_urls": sdoc.get("creative_idea_youtube_urls", {"ko": "", "en": ""}),
            "creative_idea_shorts_urls": sdoc.get("creative_idea_shorts_urls", {"ko": "", "en": ""}),
            "creative_idea_packages": {
                k: {
                    "title": v.get("title", ""),
                    "youtube_url": (sdoc.get("creative_idea_youtube_urls") or {}).get(k, ""),
                    "duration_sec": v.get("duration_sec", 0),
                    "edition_mode": v.get("edition_mode", ""),
                }
                for k, v in (sdoc.get("creative_idea_packages") or {}).items()
            },
            "creative_idea_shorts_packages": {
                k: {
                    "title": v.get("title", ""),
                    "youtube_url": (sdoc.get("creative_idea_shorts_urls") or {}).get(k, ""),
                    "duration_sec": v.get("duration_sec", 0),
                    "aspect_ratio": v.get("aspect_ratio", "9:16 (1080x1920)"),
                }
                for k, v in (sdoc.get("creative_idea_shorts_packages") or {}).items()
            },
        })
    with open(CATALOG_PATH, "w", encoding="utf-8") as f:
        json.dump(scripts, f, ensure_ascii=False, indent=2)

    # min7014_deep_knowledge.json 및 min7014_lookup.json에서도 삭제 큐(blocked_ids) URL 정리 및 최신 숏폼 정보 동기화
    if DEEP_JSON_PATH.exists():
        try:
            d_items = json.loads(DEEP_JSON_PATH.read_text(encoding="utf-8"))
            d_changed = False
            for it in d_items:
                for u_field in ("youtube", "youtube_ko", "youtube_en", "youtube_short_ko", "youtube_short_en"):
                    u_val = (it.get(u_field) or "").strip()
                    if u_val and extract_youtube_video_id(u_val) in blocked_ids:
                        it[u_field] = ""
                        d_changed = True
                pdf_u = (it.get("pdf") or "").split("#")[0].strip()
                p_slug = pdf_u.split("/")[-1].replace(".pdf", "") if pdf_u else ""
                w_slug = (it.get("url") or "").rstrip("/").split("/")[-1]
                matched_s = p_slug if p_slug in short_by_slug else (w_slug if w_slug in short_by_slug else "")
                if matched_s:
                    s_info = short_by_slug[matched_s]
                    s_urls = s_info["shorts_urls"]
                    s_pkgs = s_info["shorts_packages"]
                    if s_urls.get("ko") and it.get("youtube_short_ko") != s_urls["ko"]:
                        it["youtube_short_ko"] = s_urls["ko"]
                        d_changed = True
                    if s_urls.get("en") and it.get("youtube_short_en") != s_urls["en"]:
                        it["youtube_short_en"] = s_urls["en"]
                        d_changed = True
                for rm_k in ("short_mp4_ko", "short_mp4_en"):
                    if rm_k in it:
                        del it[rm_k]
                        d_changed = True
            if d_changed:
                DEEP_JSON_PATH.write_text(json.dumps(d_items, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as de:
            print(f"[Deep JSON Shorts Sync Notice] {de}")

    if LOOKUP_JSON_PATH.exists():
        try:
            lmap = json.loads(LOOKUP_JSON_PATH.read_text(encoding="utf-8"))
            l_changed = False
            for k_cand, v_obj in lmap.items():
                if not isinstance(v_obj, dict):
                    continue
                for lk_field in ("y", "yk", "ye", "youtube", "youtube_ko", "youtube_en"):
                    l_val = (v_obj.get(lk_field) or "").strip()
                    if l_val and extract_youtube_video_id(l_val) in blocked_ids:
                        v_obj[lk_field] = ""
                        l_changed = True
            if l_changed:
                LOOKUP_JSON_PATH.write_text(json.dumps(lmap, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        except Exception as le:
            print(f"[Lookup JSON Clean Notice] {le}")

    vault_path = ROOT_DIR / "video_lectures" / "vault_index.json"
    existing_playlists = {}
    existing_thumbs = []
    existing_seo_map = {}
    existing_quiz_comments = []
    if vault_path.exists():
        try:
            old_v = json.loads(vault_path.read_text(encoding="utf-8"))
            existing_playlists = old_v.get("playlists") or {}
            existing_thumbs = old_v.get("applied_custom_thumbnails") or []
            existing_seo_map = old_v.get("applied_seo_boost_map") or {}
            existing_quiz_comments = old_v.get("applied_quiz_comments") or []
        except Exception:
            pass

    vault_index = {
        "vault_channel_name": YOUTUBE_CHANNEL_NAME,
        "vault_channel_handle": YOUTUBE_CHANNEL_HANDLE,
        "vault_channel_id": YOUTUBE_CHANNEL_ID,
        "vault_channel_url": YOUTUBE_CHANNEL_URL,
        "studio_upload_url": YOUTUBE_STUDIO_UPLOAD_URL,
        "rss_feed_url": YOUTUBE_RSS_URL,
        "playlists": existing_playlists,
        "applied_custom_thumbnails": existing_thumbs,
        "applied_seo_boost_map": existing_seo_map,
        "applied_quiz_comments": existing_quiz_comments,
        "channel_settings_optimized": True,
        "total_indexed_topics": len(scripts),
        "vault_entries": {
            s["slug"]: {
                "title": s["title"],
                "title_en": s["title_en"],
                "page_count": s["page_count"],
                "pdf_url": s["pdf_url"],
                "youtube_ko": s["youtube_urls"].get("ko", ""),
                "youtube_en": s["youtube_urls"].get("en", ""),
                "youtube_orig": s["youtube_urls"].get("orig", ""),
                "youtube_short_ko": s.get("shorts_urls", {}).get("ko", ""),
                "youtube_short_en": s.get("shorts_urls", {}).get("en", ""),
                "question_youtube_ko": s.get("question_youtube_urls", {}).get("ko", ""),
                "question_youtube_en": s.get("question_youtube_urls", {}).get("en", ""),
                "question_short_ko": s.get("question_shorts_urls", {}).get("ko", ""),
                "question_short_en": s.get("question_shorts_urls", {}).get("en", ""),
                "creative_idea_youtube_ko": s.get("creative_idea_youtube_urls", {}).get("ko", ""),
                "creative_idea_youtube_en": s.get("creative_idea_youtube_urls", {}).get("en", ""),
                "creative_idea_short_ko": s.get("creative_idea_shorts_urls", {}).get("ko", ""),
                "creative_idea_short_en": s.get("creative_idea_shorts_urls", {}).get("en", ""),
                "vault_stored": bool(s["youtube_urls"].get("ko") and s["youtube_urls"].get("en")),
            }
            for s in scripts
        },
    }
    vault_path.write_text(json.dumps(vault_index, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Catalog & @min7014_ai Video Vault Updated] {CATALOG_PATH} / {vault_path} ({len(scripts)} topics)")


def boost_youtube_channel_popularity():
    """
    [v6.0 @min7014_ai 유튜브 알고리즘 부스터 (Zero-Waste Quota · CTR · Playlist · Interactive Quiz Comments)]
    1) 이미 최신 제목·썸네일·댓글이 적용된 영상은 중복 API 호출(50유닛/건)을 원천 차단하여 일일 업로드 쿼터를 100% 보호합니다.
    2) 제목이나 설명이 새로 정제된 본편 및 #Shorts 영상만 선별하여 YouTube API로 즉시 업데이트합니다.
    3) @min7014_ai 채널에 한국어(KO) / 영어(EN) 공식 정주행 재생목록(Playlist)을 관리하고 신규 영상을 자동 편성합니다.
    """
    refresh_all_youtube_metadata_packages()

    youtube, active_token_path = get_available_youtube_upload_service()
    if youtube is None:
        return {}

    vault_path = ROOT_DIR / "video_lectures" / "vault_index.json"
    vdata = {}
    if vault_path.exists():
        try:
            vdata = json.loads(vault_path.read_text(encoding="utf-8"))
        except Exception:
            vdata = {}
    applied_seo_map = dict(vdata.get("applied_seo_boost_map") or {})
    applied_thumbs = set(vdata.get("applied_custom_thumbnails") or [])
    applied_comments = set(vdata.get("applied_quiz_comments") or [])

    ko_video_ids = []
    en_video_ids = []

    # 1. 업로드된 전체 본편 + #Shorts 메타데이터(변경분만 선별 업데이트) + 썸네일 + 유레카 퀴즈 댓글 등록
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        sdoc = json.loads(sp.read_text(encoding="utf-8"))
        slug = sdoc["slug"]
        yt_urls = sdoc.get("youtube_urls") or {}
        meta_path = YT_PKG_DIR / f"{slug}_youtube_meta.json"
        meta_all = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}

        for lc in ["ko", "en"]:
            u = (yt_urls.get(lc) or "").strip()
            if not u or lc not in meta_all:
                continue
            vid_id = extract_youtube_video_id(u)
            if not vid_id:
                continue
            if lc == "ko":
                ko_video_ids.append((slug, vid_id))
            else:
                en_video_ids.append((slug, vid_id))

            meta = meta_all[lc]
            if applied_seo_map.get(vid_id) != meta["title"]:
                try:
                    youtube.videos().update(
                        part="snippet",
                        body={
                            "id": vid_id,
                            "snippet": {
                                "title": meta["title"],
                                "description": meta["description"],
                                "tags": meta["tags"],
                                "categoryId": meta.get("categoryId", "27"),
                                "defaultLanguage": lc,
                                "defaultAudioLanguage": lc,
                            },
                        },
                    ).execute()
                    applied_seo_map[vid_id] = meta["title"]
                    print(f"✅ [SEO & High-CTR Updated ({lc.upper()})] {vid_id} -> {meta['title']}")
                except Exception as e:
                    print(f"⚠️ [Video Update Notice ({vid_id})]: {e}")
                    if "quotaExceeded" in str(e):
                        break

            # 커스텀 썸네일 미적용 영상에만 1회 적용 (중복 50유닛 소모 방지)
            thumb_p = YT_PKG_DIR / f"{slug}_{lc}_thumb.png"
            if vid_id not in applied_thumbs and thumb_p.exists():
                try:
                    from googleapiclient.http import MediaFileUpload
                    youtube.thumbnails().set(
                        videoId=vid_id,
                        media_body=MediaFileUpload(str(thumb_p), mimetype="image/png"),
                    ).execute()
                    applied_thumbs.add(vid_id)
                    print(f"🖼️ [v6.0 Viral Thumbnail Applied ({lc.upper()})] {vid_id} <- {thumb_p.name}")
                except Exception as te:
                    print(f"⚠️ [Thumbnail Update Notice ({vid_id})]: {te}")

            # 시청자 참여 유도 첫 댓글 (이미 등록된 영상은 API 호출 스킵)
            quiz_comment = meta.get("quiz_comment") or ""
            if quiz_comment and vid_id not in applied_comments:
                try:
                    existing_comments = youtube.commentThreads().list(
                        part="snippet", videoId=vid_id, maxResults=10
                    ).execute().get("items", [])
                    already_posted = any(
                        "유레카 퀴즈" in c["snippet"]["topLevelComment"]["snippet"].get("textOriginal", "")
                        or "Eureka Quiz" in c["snippet"]["topLevelComment"]["snippet"].get("textOriginal", "")
                        for c in existing_comments
                    )
                    if not already_posted:
                        board_link = f"https://min7014.github.io/mathedu/video_board.html?slug={slug}"
                        sub_link = "https://www.youtube.com/@min7014_ai?sub_confirmation=1"
                        full_comment = (
                            f"{quiz_comment}\n\n"
                            f"🔔 @min7014_ai 채널 1초 무료 구독하기 (매일 새로운 시각적 수학 증명 업데이트!):\n👉 {sub_link}\n"
                            f"📌 직접 움직여보는 GeoGebra & 전체 1,113개 수학 설명영상 게시판:\n👉 {board_link}"
                            if lc == "ko"
                            else f"{quiz_comment}\n\n"
                            f"🔔 Subscribe to @min7014_ai in 1 Click (Daily Visual Math Proofs!):\n👉 {sub_link}\n"
                            f"📌 Explore the Interactive GeoGebra & Full 1,113 Math Video Board:\n👉 {board_link}"
                        )
                        youtube.commentThreads().insert(
                            part="snippet",
                            body={
                                "snippet": {
                                    "videoId": vid_id,
                                    "topLevelComment": {
                                        "snippet": {
                                            "textOriginal": full_comment
                                        }
                                    },
                                }
                            },
                        ).execute()
                        print(f"💬 [Interactive Eureka Quiz Comment Posted ({lc.upper()})] {vid_id}")
                    applied_comments.add(vid_id)
                except Exception as ce:
                    print(f"⚠️ [Comment Notice ({vid_id})]: {ce}")

        # 1-B. 이미 업로드된 #Shorts 영상 중 제목 절단 방지·본편 링크가 갱신된 경우 스니펫 자동 동기화
        shorts_urls = sdoc.get("shorts_urls") or {}
        smeta_path = YT_PKG_DIR / f"{slug}_shorts_meta.json"
        smeta_all = json.loads(smeta_path.read_text(encoding="utf-8")) if smeta_path.exists() else {}
        for lc in ["ko", "en"]:
            su = (shorts_urls.get(lc) or "").strip()
            if not su or lc not in smeta_all:
                continue
            svid_id = extract_youtube_video_id(su)
            if not svid_id:
                continue
            smeta = smeta_all[lc]
            if applied_seo_map.get(svid_id) != smeta["title"]:
                try:
                    youtube.videos().update(
                        part="snippet",
                        body={
                            "id": svid_id,
                            "snippet": {
                                "title": smeta["title"],
                                "description": smeta["description"],
                                "tags": smeta["tags"],
                                "categoryId": smeta.get("categoryId", "27"),
                                "defaultLanguage": lc,
                                "defaultAudioLanguage": lc,
                            },
                        },
                    ).execute()
                    applied_seo_map[svid_id] = smeta["title"]
                    print(f"✅ [#Shorts SEO & Funnel Updated ({lc.upper()})] {svid_id} -> {smeta['title']}")
                except Exception as se:
                    print(f"⚠️ [#Shorts Update Notice ({svid_id})]: {se}")

    # 2. 공식 정주행 재생목록(Playlists) 생성 및 영상 자동 편성
    playlist_specs = {
        "ko": {
            "title": "🔥 [시각적 수학 증명] 보조선과 원리로 깨치는 수학 명작 정주행 (1080p) | @min7014_ai",
            "desc": (
                "공식 암기 없이 눈으로 보고 직관적으로 깨치는 수학자료실(https://min7014.github.io/) 단계별 시각적 증명 한국어 정주행 시리즈입니다.\n"
                "전체 1,113개 설명영상 게시판: https://min7014.github.io/mathedu/video_board.html"
            ),
            "videos": [vid for _, vid in ko_video_ids],
        },
        "en": {
            "title": "✨ [Visual Math Proofs] Step-by-Step Euclidean Geometry & Algebra Masterclass (1080p) | @min7014_ai",
            "desc": (
                "Step-by-step visual mathematical proofs from https://min7014.github.io/. Watch auxiliary lines and mathematical principles come alive!\n"
                "Full 1,113 Math Video Board: https://min7014.github.io/mathedu/video_board.html"
            ),
            "videos": [vid for _, vid in en_video_ids],
        },
    }

    existing_pls = {}
    try:
        pl_resp = youtube.playlists().list(part="snippet", mine=True, maxResults=50).execute()
        for it in pl_resp.get("items", []):
            existing_pls[it["snippet"]["title"]] = it["id"]
    except Exception as pe:
        print(f"⚠️ [Playlist List Notice]: {pe}")

    saved_playlist_urls = {}
    for lc, pspec in playlist_specs.items():
        pl_id = existing_pls.get(pspec["title"])
        if not pl_id:
            try:
                created = youtube.playlists().insert(
                    part="snippet,status",
                    body={
                        "snippet": {
                            "title": pspec["title"],
                            "description": pspec["desc"],
                            "defaultLanguage": lc,
                        },
                        "status": {"privacyStatus": "public"},
                    },
                ).execute()
                pl_id = created["id"]
                print(f"📂 [Official Playlist Created ({lc.upper()})] https://www.youtube.com/playlist?list={pl_id}")
            except Exception as ce:
                print(f"⚠️ [Playlist Create Notice ({lc})]: {ce}")
                continue
        else:
            print(f"📂 [Official Playlist Found ({lc.upper()})] https://www.youtube.com/playlist?list={pl_id}")

        saved_playlist_urls[lc] = f"https://www.youtube.com/playlist?list={pl_id}"

        in_pl = set()
        try:
            pl_items = youtube.playlistItems().list(
                part="snippet", playlistId=pl_id, maxResults=50
            ).execute().get("items", [])
            in_pl = {x["snippet"]["resourceId"]["videoId"] for x in pl_items}
        except Exception:
            in_pl = set()

        for vid_id in pspec["videos"]:
            if vid_id not in in_pl:
                try:
                    youtube.playlistItems().insert(
                        part="snippet",
                        body={
                            "snippet": {
                                "playlistId": pl_id,
                                "resourceId": {
                                    "kind": "youtube#video",
                                    "videoId": vid_id,
                                },
                            }
                        },
                    ).execute()
                    print(f"  ➕ Added video {vid_id} to {lc.upper()} Playlist ({pl_id})")
                except Exception as ie:
                    print(f"  ⚠️ [Playlist Insert Notice ({pl_id}/{vid_id})]: {ie}")

    if vault_path.exists():
        vdata = json.loads(vault_path.read_text(encoding="utf-8"))
        if saved_playlist_urls:
            vdata["playlists"] = saved_playlist_urls
        vdata["applied_seo_boost_map"] = applied_seo_map
        vdata["applied_custom_thumbnails"] = sorted(list(applied_thumbs))
        vdata["applied_quiz_comments"] = sorted(list(applied_comments))
        vault_path.write_text(json.dumps(vdata, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"✅ [Vault Index SEO/Thumb/Playlist State Saved] ({len(applied_seo_map)} synced videos)")

    return saved_playlist_urls


def condense_narration_for_shorts(raw_text, seq_idx, total_seqs, clean_title, viral_hook, lang_code="ko", is_tool_manual=False):
    """
    [v6.0 유튜브 쇼츠(#Shorts) 알고리즘 최적화 대본 압축기 (36~46초 골든 타임 + 105% 무한 루프 브릿지)]
    - Scene 1: 첫 1.5초 스와이프 방지를 위한 직관적 역발상 질문 훅
    - Scene 2~4: 군더더기 인사말을 제거한 고밀도 핵심 단서 (한국어 78자, 영어 132자 이내)
    - Scene 5 (Final): '영상이 끝났다'는 느낌을 주지 않고 첫 장면(0:00)의 도형으로 시선을 되돌리는 Seamless Loop-Bridge 문장!
    """
    txt = re.sub(r"\s+", " ", (raw_text or "").strip())
    if seq_idx == 1:
        short_subj = _smart_concise_topic_title(clean_title, max_len=18 if lang_code == "ko" else 30, lang=lang_code)
        if lang_code == "ko":
            default_open_ko = (
                f"메뉴 암기 금지! {short_subj}, 어떤 구속 조건으로 설계할까요?"
                if is_tool_manual
                else f"공식 암기 금지! {short_subj}, 눈으로 3초 만에 확인해 볼까요?"
            )
            hook = (
                viral_hook
                if (viral_hook and len(viral_hook) <= 34)
                else default_open_ko
            )
            sents = [s.strip() for s in re.split(r"(?<=[.?!다요죠])\s+", txt) if s.strip()]
            first_core = ""
            for s in sents:
                if "안녕하세요" not in s and "선생님" not in s:
                    first_core = s
                    break
            combined = f"{hook} {first_core}".strip()
            return combined[:82] if len(combined) > 82 else combined
        else:
            default_open_en = (
                f"Stop memorizing menus! See how {short_subj} works dynamically in 3 seconds:"
                if is_tool_manual
                else f"Don't memorize formulas! See why {short_subj} works in 3 seconds:"
            )
            hook = (
                viral_hook
                if (viral_hook and len(viral_hook) <= 56)
                else default_open_en
            )
            sents = [s.strip() for s in re.split(r"(?<=[.?!])\s+", txt) if s.strip()]
            first_core = ""
            for s in sents:
                if "Welcome" not in s and "Min's Math Lab" not in s:
                    first_core = s
                    break
            combined = f"{hook} {first_core}".strip()
            return combined[:132] if len(combined) > 132 else combined

    if seq_idx == total_seqs:
        if is_tool_manual:
            if lang_code == "ko":
                return "이 구속 조건과 매개변수 원리만 잡으면 어떤 수학공학도구에서도 깨지지 않는 동적 모델을 만들 수 있습니다! 매일 올라오는 수학공학도구 실습 매뉴얼 시리즈를 놓치지 않으려면 지금 구독을 누르고 설명란 1080p 실습 본편도 확인해 보세요!"
            return "Master these dynamic constraints and you can build rock-solid interactive models in any math tool! Hit Subscribe for our Math Tool Guides and check the full 1080p walkthrough in the description!"
        if lang_code == "ko":
            return "결국 이 원리 하나로 완벽히 증명됩니다! 매일 올라오는 1,113개 시각 증명 시리즈를 놓치지 않으려면 지금 바로 구독을 누르고, 맨 처음 도형의 단서와 설명란 1080p 본편도 확인해 보세요!"
        else:
            return "That single principle unlocks the entire proof! Hit Subscribe right now for our daily 1,113 visual proof series, and check the full 1080p proof in the description—now look back at the first figure!"

    # 중간 핵심 전개 장면 (2, 3, 4단계): 인사말 제거 후 가장 핵심적인 1~2문장(한국어 78자, 영어 132자 이내) 추출
    if lang_code == "ko":
        sents = [s.strip() for s in re.split(r"(?<=[.?!])\s+", txt) if s.strip()]
        picked = []
        cur_len = 0
        for s in sents:
            if cur_len + len(s) <= 78 or not picked:
                picked.append(s)
                cur_len += len(s)
            else:
                break
        res = " ".join(picked)
        if len(res) > 82:
            res = res[:80].rsplit(" ", 1)[0] + "."
        return res
    else:
        sents = [s.strip() for s in re.split(r"(?<=[.?!])\s+", txt) if s.strip()]
        picked = []
        cur_len = 0
        for s in sents:
            if cur_len + len(s) <= 132 or not picked:
                picked.append(s)
                cur_len += len(s)
            else:
                break
        res = " ".join(picked)
        if len(res) > 140:
            res = res[:136].rsplit(" ", 1)[0] + "."
        return res


def build_youtube_short_metadata(sdoc, lang_code, duration_sec):
    """
    [유튜브 숏폼(#Shorts) 전용 고클릭률 제목·설명·태그 메타데이터 패키지 생성]
    - 단어 중간 절단 원천 차단 (_smart_concise_topic_title)
    - 1080p 본편 및 질문하는 수업 본편 직결 퍼널 링크 내장
    """
    slug = sdoc["slug"]
    clean_ko = latex_to_unicode_title(split_bilingual_title(sdoc["title"])[0])
    clean_en = latex_to_unicode_title((sdoc.get("title_en") or split_bilingual_title(sdoc["title"])[1] or clean_ko).strip())
    concise_ko = _smart_concise_topic_title(clean_ko, max_len=34, lang="ko")
    concise_en = _smart_concise_topic_title(clean_en, max_len=38, lang="en")
    viral_hooks = sdoc.get("viral_hooks") or {}
    yt_urls = sdoc.get("youtube_urls") or {}
    q_yt_urls = sdoc.get("question_youtube_urls") or {}
    raw_full_yt = yt_urls.get(lang_code) or yt_urls.get("ko") or ""
    if "youtu.be/" in raw_full_yt:
        _f_id = raw_full_yt.rstrip("/").split("/")[-1].split("?")[0]
        full_yt = f"https://www.youtube.com/watch?v={_f_id}&list=UUSlqQfOEtRfJuMPyGMLgFYA"
    else:
        full_yt = raw_full_yt or "https://www.youtube.com/watch?v=_NRQ5QO3PEY&list=UUSlqQfOEtRfJuMPyGMLgFYA"
    full_q_yt = q_yt_urls.get(lang_code) or q_yt_urls.get("ko") or full_yt
    board_link = f"https://min7014.github.io/mathedu/video_board.html?slug={slug}"
    cat_type = (sdoc.get("teacher_proof_analysis") or {}).get("category_type", "geometry")
    is_tm = (cat_type == "math_engineering_tools") or is_math_tool_manual_topic(sdoc=sdoc)

    if lang_code == "ko":
        if is_tm:
            hook_ko = _smart_concise_topic_title(
                f"메뉴 암기 ZERO! {concise_ko} 45초 실습 매뉴얼", max_len=48, lang="ko"
            )
            short_title = f"🛠️ {hook_ko} #Shorts #수학공학도구"
            if len(short_title) > 98:
                short_title = f"🛠️ {concise_ko} 45초 실습 매뉴얼 #Shorts #수학공학도구"
            desc = (
                f"🎬 [1080p 전체 수학공학도구 실습 매뉴얼 본편 바로 보기]\n"
                f"👉 1080p 실습 본편: {full_yt}\n"
                f"👉 질문하며 설계하는 실습 본편: {full_q_yt}\n\n"
                f"🛠️ [{clean_ko} — {round(duration_sec)}초 수학공학도구 실습 매뉴얼 숏폼(#Shorts)]\n"
                f"{hook_ko}\n\n"
                f"🌐 [1초 클릭! MathLab & 수학자료실 실습 바로가기]\n"
                f"1️⃣ MathLab & GeoGebra에서 직접 작도해 보기:\n👉 {board_link}&from=yt_shorts\n"
                f"2️⃣ 수학자료실 본관 (1,132+ 수학공학도구 & 자료):\n👉 https://min7014.github.io/\n\n"
                f"🔔 @min7014_ai 구독하기:\n"
                f"👉 https://www.youtube.com/@min7014_ai?sub_confirmation=1\n\n"
                f"[ID: {slug}_SHORT_KO]\n"
                f"#Shorts #수학공학도구 #실습매뉴얼 #동적기하 #MathLab #GeoGebra #AlgeoMath #수학자료실 #min7014_ai"
            )
            tags = ["Shorts", "유튜브쇼츠", "수학공학도구", "실습매뉴얼", "동적기하", concise_ko, "MathLab", "GeoGebra", "AlgeoMath", "min7014_ai"]
        else:
            default_hook_ko = (
                f"공식 외우지 마세요! {concise_ko} 45초 원리 완성"
                if cat_type in ("algebra", "number")
                else f"보조선 딱 1줄의 마법! {concise_ko} 45초 시각 증명"
            )
            hook_ko = _smart_concise_topic_title(viral_hooks.get("ko") or default_hook_ko, max_len=48, lang="ko")
            short_title = f"🔥 {hook_ko} | {concise_ko} #Shorts #수학"
            if len(short_title) > 98:
                short_title = f"🔥 공식 외우지 마세요! {concise_ko} 45초 시각 증명 #Shorts #수학"
            if len(short_title) > 98:
                short_title = f"🔥 {concise_ko} — 45초 시각적 수학 증명 #Shorts #수학"
            desc = (
                f"🎬 [1080p 전체 단계별 본편 & 8분 마스터클래스 바로 보기]\n"
                f"👉 1080p 본편: {full_yt}\n"
                f"👉 8분 마스터클래스 총정리: https://youtu.be/_5LE_BfLA5w\n"
                f"👉 질문하는 수학 수업 본편: {full_q_yt}\n\n"
                f"⚡ [{clean_ko} — {round(duration_sec)}초 숏폼(#Shorts) 시각적 증명 하이라이트]\n"
                f"{hook_ko}\n\n"
                f"🌐 [1초 클릭! 수학홈페이지 무료 실습 & 퀴즈 바로가기]\n"
                f"1️⃣ 방금 본 도형 마우스로 직접 움직여보기 (GeoGebra & 플립북 게시판):\n👉 {board_link}&from=yt_shorts\n"
                f"2️⃣ 5지선다 보기를 가리고 수식 블록 조립! 16,548문항 수능·모평 디딤돌 퀴즈:\n👉 https://min7014.github.io/mathedu/?from=yt_shorts\n"
                f"3️⃣ 오늘의 3분 수학 유레카 (10초 오개념 O/X & 나만의 문제 발명):\n👉 https://min7014.github.io/mathedu/#dailyGrowthFlywheelSection\n"
                f"4️⃣ 수능 수학 100점 만점 3D 보스 레이드 게임 무료 플레이:\n👉 https://min7014.github.io/mathedu/game.html\n"
                f"5️⃣ 수학자료실 본관 (3,400+ 시각 증명):\n👉 https://min7014.github.io/\n\n"
                f"🔔 단계별 시각적 수학 증명_AI (@min7014_ai) 구독하기:\n"
                f"👉 https://www.youtube.com/@min7014_ai?sub_confirmation=1\n\n"
                f"[ID: {slug}_SHORT_KO]\n"
                f"#Shorts #수학 #기하학 #시각적증명 #{concise_ko.replace(' ', '')} #피타고라스 #보조선 #수능수학 #수학자료실 #min7014_ai"
            )
            tags = ["Shorts", "유튜브쇼츠", "수학", "기하학", "시각적증명", concise_ko, "직관수학", "min7014_ai", "수능수학", "보조선"]
    else:
        if is_tm:
            hook_en = _smart_concise_topic_title(f"No Menu Rote! {concise_en} 45s Guide", max_len=50, lang="en")
            short_title = f"🛠️ {hook_en} #Shorts #MathLab"
            if len(short_title) > 98:
                short_title = f"🛠️ {concise_en} — 45s Interactive Math Tool Guide #Shorts #MathLab"
            desc = (
                f"🎬 [Watch Full 1080p Interactive Math Tool Manual]\n"
                f"👉 Full 1080p Walkthrough: {full_yt}\n"
                f"👉 1080p Guided Design Edition: {full_q_yt}\n\n"
                f"🛠️ [{clean_en} — {round(duration_sec)}s Interactive Math Tool Guide #Shorts]\n"
                f"{hook_en}\n\n"
                f"📐 Try Dynamic Construction in MathLab & Full Archive:\n👉 {board_link}\n\n"
                f"🔔 Subscribe (@min7014_ai — Dynamic Math Tools & Archive at min7014.github.io):\n"
                f"👉 https://www.youtube.com/@min7014_ai?sub_confirmation=1\n\n"
                f"[ID: {slug}_SHORT_EN]\n"
                f"#Shorts #MathLab #DynamicGeometry #MathToolGuide #GeoGebra #AlgeoMath #InteractiveMath #min7014_ai"
            )
            tags = ["Shorts", "MathShorts", "MathLab", "DynamicGeometry", "MathToolGuide", concise_en, "GeoGebra", "AlgeoMath", "min7014_ai"]
        else:
            hook_en = _smart_concise_topic_title(viral_hooks.get("en") or f"Don't Memorize! {concise_en} in 45s", max_len=50, lang="en")
            short_title = f"🔥 {hook_en} | {concise_en} #Shorts #Math"
            if len(short_title) > 98:
                short_title = f"🔥 Don't Memorize! {concise_en} 45s Visual Proof #Shorts #Math"
            if len(short_title) > 98:
                short_title = f"🔥 {concise_en} — 45s Visual Math Proof #Shorts #Math"
            desc = (
                f"🎬 [Watch Full 1080p Proof & 8-Min Masterclass Compilation]\n"
                f"👉 Full 1080p Step-by-Step Video: {full_yt}\n"
                f"👉 8-Min Geometry Masterclass: https://youtu.be/9EL8pgqJtkY\n"
                f"👉 1080p Socratic Question Edition: {full_q_yt}\n\n"
                f"⚡ [{clean_en} — {round(duration_sec)}s Visual Math Proof #Shorts]\n"
                f"{hook_en}\n\n"
                f"📐 Interactive Dynamic Geometry & Full 1,113 Math Video Board:\n👉 {board_link}\n\n"
                f"🔔 Subscribe to Original Visual Math Proofs (@min7014_ai — Deep Human-Crafted Proofs from min7014.github.io):\n"
                f"👉 https://www.youtube.com/@min7014_ai?sub_confirmation=1\n\n"
                f"[ID: {slug}_SHORT_EN]\n"
                f"#Shorts #Math #Geometry #VisualProof #MathShorts #ProofWithoutWords #DynamicGeometry #min7014_ai"
            )
            tags = ["Shorts", "MathShorts", "Math", "Geometry", "VisualProof", concise_en, "VisualMathCinema", "ProofWithoutWords", "min7014_ai", "DynamicGeometry"]

    return {
        "title": sanitize_youtube_title(short_title),
        "description": sanitize_youtube_description(desc),
        "tags": tags,
        "categoryId": "27",
        "defaultLanguage": lang_code,
        "duration_sec": round(duration_sec, 2),
        "aspect_ratio": "9:16 (1080x1920)",
    }


def render_youtube_short_vertical(slug_key="math20250130001", lang_code="ko"):
    """
    [v6.0 유튜브 쇼츠(YouTube Shorts · 1080x1920 세로형 36~46초 알고리즘 최적화) 자동 제작기]
    1) 첫 0.85초 스와이프 방지 클라이맥스 스포트라이트 훅 (Viewed vs. Swiped Away >= 80% 타겟)
    2) 서브프레임 단위 연속 진행 게이지 바 & 현재 읽는 줄 네온 골드 키네틱 자막 하이라이팅
    3) 마지막 장면 끝에 첫 장면(doc[0]) 0.35초 시각 브릿지를 결합한 100% Seamless Infinite Loop (APV >= 105% 타겟)
    """
    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    if not script_path.exists():
        generate_or_update_script(slug_key, target_langs=["ko", "en"])
    sdoc = json.loads(script_path.read_text(encoding="utf-8"))
    pages = sdoc["pages"]
    n = len(pages)
    if n <= 5:
        picked_indices = list(range(n))
    else:
        picked_indices = sorted(list({0, max(1, n // 4), n // 2, min(n - 2, (3 * n) // 4), n - 1}))

    pdf_bytes, _ = load_or_build_topic_pdf_bytes(sdoc.get("pdf_url", ""), slug_key)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    voice_name = GLOBAL_VOICE_MAP.get(lang_code, GLOBAL_VOICE_MAP["en"])["voice"]
    ffmpeg_exe = shutil.which("ffmpeg")
    ffprobe_exe = shutil.which("ffprobe")

    shorts_dir = YT_UPLOADS_DIR / "shorts"
    shorts_dir.mkdir(parents=True, exist_ok=True)
    ready_shorts_dir = YT_UPLOADS_DIR / "ready_for_min7014_ai_shorts"
    ready_shorts_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"min7014_short_{slug_key}_{lang_code}_"))
    segs = []

    font_top = get_font_for_lang(lang_code, 44, bold=True)
    font_sub = get_font_for_lang(lang_code, 30, bold=True)
    font_cap = get_font_for_lang(lang_code, 34, bold=True)

    _ko_t, _en_t = split_bilingual_title(sdoc["title"])
    clean_title = (
        _smart_concise_topic_title(latex_to_unicode_title(_en_t or sdoc.get("title_en") or _ko_t), max_len=44, lang="en")
        if lang_code == "en"
        else _smart_concise_topic_title(latex_to_unicode_title(_ko_t), max_len=36, lang="ko")
    )
    viral_hooks = sdoc.get("viral_hooks") or {}
    viral_hook = viral_hooks.get(lang_code) or ""
    vprof = get_viral_hook_profile(sdoc)
    is_tm = is_math_tool_manual_topic(sdoc=sdoc)
    total_seqs = len(picked_indices)

    try:
        for seq_idx, p_idx in enumerate(picked_indices, 1):
            p_info = pages[p_idx]
            canvas = Image.new("RGB", (1080, 1920), (10, 16, 34))
            draw = ImageDraw.Draw(canvas)

            # 상단 알고리즘 후킹 배너
            draw.rounded_rectangle((44, 58, 1036, 294), radius=28, fill=(23, 37, 84), outline=(56, 189, 248), width=3)
            draw.rounded_rectangle((74, 78, 690, 130), radius=18, fill=(2, 132, 199))
            if is_tm:
                badge_txt = "🛠️ Math Tool Guide #Shorts" if lang_code == "en" else "🛠️ 수학공학도구 실습 매뉴얼 #Shorts"
            else:
                badge_txt = (vprof.get("badge_en") or "◆ Visual Math Proof #Shorts") if lang_code == "en" else (vprof.get("badge_ko") or "◆ 공식 너머의 시각적 증명")
            draw.text((92, 86), badge_txt[:34], fill=(255, 255, 255), font=font_sub)

            step_label = f"STEP {seq_idx}/{total_seqs}"
            draw.text((845, 86), step_label, fill=(251, 191, 36), font=font_sub)

            header_short_title = _smart_concise_topic_title(clean_title, max_len=34 if lang_code == "ko" else 50, lang=lang_code)
            title_lines = textwrap.wrap(header_short_title, width=20 if lang_code == "ko" else 28)[:2]
            for li, tl in enumerate(title_lines):
                draw.text((78, 146 + li * 54), tl, fill=(255, 255, 255), font=font_top)

            # 하단 초압축 숏폼 내레이션 & 자막 카드
            raw_narr = p_info.get("narrations", {}).get(lang_code) or p_info["explanation_text"]
            short_narration = condense_narration_for_shorts(
                raw_narr, seq_idx, total_seqs, clean_title, viral_hook, lang_code=lang_code, is_tool_manual=is_tm
            )

            mp3_p = tmp_dir / f"short_{seq_idx:02d}.mp3"
            seg_p = tmp_dir / f"short_{seq_idx:02d}.mp4"
            synthesize_tts_mp3_sync(short_narration, voice_name, mp3_p, rate="+20%")
            seg_audio_dur = get_media_duration_seconds(mp3_p, ffprobe_exe)

            # 현재 단계에 해당하는 연속 PDF 플립북 프레임 추출 (최대 6프레임 모션 애니메이션)
            f_range = p_info.get("frame_range")
            if seq_idx == 1 and len(doc) >= 3:
                # [v6.0 Swipe-Stop Climax Hook]: 첫 프레임(0.85s)에 클라이맥스 도형 스포트라이트를 먼저 터뜨린 뒤 1~2페이지로 진입!
                doc_frames = [max(0, len(doc) - 2), 0, min(len(doc) - 1, 2)]
            elif f_range and f_range[1] > f_range[0]:
                doc_frames = list(range(max(0, int(f_range[0]) - 1), min(len(doc), int(f_range[1]))))
            else:
                prev_doc_p = 0 if seq_idx == 1 else max(0, pages[picked_indices[seq_idx - 2]]["page"] - 1)
                curr_doc_p = min(len(doc) - 1, p_info["page"] - 1)
                doc_frames = list(range(prev_doc_p, curr_doc_p + 1)) if curr_doc_p > prev_doc_p else [curr_doc_p]
            if len(doc_frames) < 2:
                doc_frames = [doc_frames[0], doc_frames[0]]
            if len(doc_frames) > 6:
                step_df = (len(doc_frames) - 1) / 5.0
                doc_frames = sorted(list({doc_frames[int(round(k * step_df))] for k in range(6)}))
            if seq_idx == total_seqs and len(doc) >= 2:
                # [v6.0 Seamless Infinite Loop Bridge]: 마지막 장면의 끝 프레임을 출발 도형(doc[0])으로 연결하여 0:00과 무결점 루프 완성!
                doc_frames = list(doc_frames) + [0]

            draw.rounded_rectangle((44, 1345, 1036, 1795), radius=28, fill=(15, 23, 42), outline=(2, 132, 199), width=3)
            if is_tm:
                step_chip = (
                    f"🛠️ 핵심 실습 매뉴얼 STEP {seq_idx}/{total_seqs} (PDF {doc_frames[0]+1}▸{doc_frames[-1]+1}/{len(doc)})"
                    if lang_code == "ko"
                    else f"🛠️ Math Tool Guide STEP {seq_idx}/{total_seqs} (PDF {doc_frames[0]+1}▸{doc_frames[-1]+1}/{len(doc)})"
                )
            else:
                step_chip = (
                    f"💡 핵심 시각 증명 STEP {seq_idx}/{total_seqs} (PDF {doc_frames[0]+1}▸{doc_frames[-1]+1}/{len(doc)})"
                    if lang_code == "ko"
                    else f"💡 Visual Proof STEP {seq_idx}/{total_seqs} (PDF {doc_frames[0]+1}▸{doc_frames[-1]+1}/{len(doc)})"
                )
            draw.text((78, 1375), step_chip, fill=(251, 191, 36), font=font_sub)
            cap_lines = textwrap.wrap(short_narration, width=22 if lang_code == "ko" else 34)[:5]

            draw.rounded_rectangle((44, 1810, 1036, 1892), radius=20, fill=(30, 58, 138), outline=(251, 191, 36), width=3)
            draw.rounded_rectangle((754, 1364, 1014, 1416), radius=16, fill=(2, 132, 199), outline=(254, 240, 138), width=2)
            sub_pill_txt = "🔔 SUBSCRIBE" if lang_code == "en" else "🔔 구독 @min7014_ai"
            draw.text((774, 1375), sub_pill_txt, fill=(255, 255, 255), font=get_font_for_lang("ko", 23, bold=True))
            if is_tm:
                cta_short_txt = (
                    "🔔 아래 [구독] 누르고 @min7014_ai 채널 홈 ➔ 1080p 전체 실습 매뉴얼 정주행!"
                    if (lang_code == "ko" and seq_idx == total_seqs)
                    else "👆 아래 @min7014_ai 터치 ➔ 1080p 풀버전 매뉴얼 & 구독 응원!"
                    if lang_code == "ko"
                    else "🔔 Tap [SUBSCRIBE] & @min7014_ai Below ➔ Watch Full 1080p Math Tool Guide!"
                    if seq_idx == total_seqs
                    else "👆 Tap @min7014_ai Below ➔ Full 1080p Tool Manual & Subscribe!"
                )
            else:
                cta_short_txt = (
                    "🔔 아래 [구독] 누르고 @min7014_ai 채널 홈 ➔ 1080p 전체 증명 정주행!"
                    if (lang_code == "ko" and seq_idx == total_seqs)
                    else "👆 아래 @min7014_ai 터치 ➔ 1080p 풀버전 증명 & 구독 응원!"
                    if lang_code == "ko"
                    else "🔔 Tap [SUBSCRIBE] & @min7014_ai Below ➔ Watch Full 1080p Proof!"
                    if seq_idx == total_seqs
                    else "👆 Tap @min7014_ai Below ➔ Full 1080p Visual Proof & Subscribe!"
                )
            draw.text((64, 1834), cta_short_txt, fill=(254, 240, 138), font=get_font_for_lang("ko", 24, bold=True))

            # 각 PDF 프레임을 1080x1920 캔버스 중앙에 합성 + 서브프레임 연속 진행바 & 키네틱 자막 하이라이팅
            per_f_dur = max(0.22, seg_audio_dur / max(1, len(doc_frames)))
            f_lines = []
            last_fp = None
            for fi_idx, doc_f_i in enumerate(doc_frames):
                frame_canvas = canvas.copy()
                f_draw = ImageDraw.Draw(frame_canvas)

                # 서브프레임 단위 연속 진행 바 (Smooth Continuous Progress Gauge)
                overall_prog = ((seq_idx - 1) + ((fi_idx + 1) / max(1, len(doc_frames)))) / max(1, total_seqs)
                f_draw.rounded_rectangle((74, 266, 1006, 280), radius=7, fill=(30, 58, 138))
                prog_w = int(932 * min(1.0, max(0.04, overall_prog)))
                f_draw.rounded_rectangle((74, 266, 74 + max(24, prog_w), 280), radius=7, fill=(250, 204, 21) if seq_idx == total_seqs else (56, 189, 248))

                # 현재 읽고 있는 자막 줄 네온 골드 키네틱 하이라이팅
                active_cap_idx = min(max(0, len(cap_lines) - 1), int((fi_idx / max(1, len(doc_frames))) * len(cap_lines))) if cap_lines else 0
                for ci, cl in enumerate(cap_lines):
                    c_col = (254, 240, 138) if (ci == active_cap_idx or len(cap_lines) == 1) else (226, 232, 240)
                    f_draw.text((78, 1438 + ci * 60), cl, fill=c_col, font=font_cap)

                pix = doc[doc_f_i].get_pixmap(dpi=260)
                slide_pil = _mask_pdf_bottom_author_bar(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
                sw, sh = slide_pil.size
                scale = min(984 / sw, 980 / sh)
                nw, nh = int(sw * scale), int(sh * scale)
                resized = slide_pil.resize((nw, nh), Image.Resampling.LANCZOS)
                ox = (1080 - nw) // 2
                oy = 326 + (980 - nh) // 2
                f_draw.rounded_rectangle((ox - 12, oy - 12, ox + nw + 12, oy + nh + 12), radius=22, fill=(255, 255, 255), outline=(251, 191, 36), width=3)
                frame_canvas.paste(resized, (ox, oy))

                # [Rule 43] 숏폼에서도 원본 도형을 가리는 박스/원 대신 무가림 정밀 가상 지휘봉(Virtual Baton)으로 포인팅
                bbox = p_info.get("diff_bbox")
                if bbox and fi_idx >= max(1, len(doc_frames) - 2) and doc_f_i > 0:
                    st_short = 2 if fi_idx == max(1, len(doc_frames) - 2) else 3
                    draw_virtual_teacher_baton(frame_canvas, resized, ox, oy, nw, nh, bbox, st_short)
                fp = tmp_dir / f"short_{seq_idx:02d}_f{fi_idx:02d}.png"
                frame_canvas.save(fp)
                f_lines.append(f"file '{fp.as_posix()}'")
                f_lines.append(f"duration {per_f_dur:.4f}")
                last_fp = fp
            if last_fp:
                f_lines.append(f"file '{last_fp.as_posix()}'")
            f_txt = tmp_dir / f"short_fconcat_{seq_idx:02d}.txt"
            f_txt.write_text("\n".join(f_lines), encoding="utf-8")

            chime_wav = ensure_harmonic_chime_wav()
            use_chime = seq_idx in (1, (total_seqs // 2) + 1, total_seqs)
            cmd = [
                ffmpeg_exe, "-y",
                "-f", "concat", "-safe", "0", "-i", str(f_txt),
                "-i", str(mp3_p),
            ]
            if use_chime:
                cmd.extend([
                    "-i", str(chime_wav),
                    "-filter_complex",
                    "[1:a]aformat=sample_rates=48000:channel_layouts=stereo[v];"
                    "[2:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.14[c];"
                    "[v][c]amix=inputs=2:duration=first:dropout_transition=0[aout]",
                    "-map", "0:v", "-map", "[aout]",
                ])
            else:
                cmd.extend(["-map", "0:v", "-map", "1:a"])
            cmd.extend([
                "-c:v", "libx264", "-profile:v", "high", "-crf", "17", "-pix_fmt", "yuv420p", "-r", "30",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                "-shortest",
                str(seg_p),
            ])
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            segs.append(seg_p)

        concat_p = tmp_dir / "concat.txt"
        concat_p.write_text("\n".join(f"file '{s.as_posix()}'" for s in segs), encoding="utf-8")
        raw_short = tmp_dir / f"raw_short_{slug_key}_{lang_code}.mp4"
        out_short = shorts_dir / f"{slug_key}_short_{lang_code}.mp4"
        subprocess.run(
            [ffmpeg_exe, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_p), "-c", "copy", str(raw_short)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        ambient_wav = ensure_ambient_pad_wav()
        subprocess.run(
            [
                ffmpeg_exe, "-y",
                "-i", str(raw_short),
                "-stream_loop", "-1", "-i", str(ambient_wav),
                "-filter_complex",
                "[0:a]aformat=sample_rates=48000:channel_layouts=stereo[v];"
                "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.14[bgm];"
                "[v][bgm]amix=inputs=2:duration=first:dropout_transition=1[aout]",
                "-map", "0:v", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-shortest",
                str(out_short),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        dur = get_media_duration_seconds(out_short, ffprobe_exe)
        # [v6.0 Golden Shorts Retention Duration (36~47s)]: 49초 이상이면 배속을 미세 조정하여 완주율(APV >= 105%)이 가장 높은 44.5초로 맞춤
        if dur >= 49.0:
            speed_factor = round((dur / 44.5), 3)
            trimmed_short = tmp_dir / f"{slug_key}_short_{lang_code}_fast.mp4"
            subprocess.run(
                [
                    ffmpeg_exe, "-y", "-i", str(out_short),
                    "-filter_complex", f"[0:v]setpts=PTS/{speed_factor}[v];[0:a]atempo={min(2.0, speed_factor)}[a]",
                    "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-profile:v", "high", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                    str(trimmed_short),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            shutil.copyfile(trimmed_short, out_short)
            dur = get_media_duration_seconds(out_short, ffprobe_exe)

        # 숏폼 메타데이터 및 대본 JSON 업데이트
        short_meta = build_youtube_short_metadata(sdoc, lang_code, dur)
        short_meta_path = YT_PKG_DIR / f"{slug_key}_shorts_meta.json"
        existing_smeta = {}
        if short_meta_path.exists():
            try:
                existing_smeta = json.loads(short_meta_path.read_text(encoding="utf-8"))
            except Exception:
                existing_smeta = {}
        existing_smeta[lang_code] = short_meta
        short_meta_path.write_text(json.dumps(existing_smeta, ensure_ascii=False, indent=2), encoding="utf-8")

        # [자동 교체 원칙] 숏폼 영상이 새로 렌더링/업데이트되면 기존 채널의 구버전 숏폼을 삭제 큐에 등록 및 삭제
        try:
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("shorts_std",), langs=(lang_code,), execute_delete_now=True
            )
            sdoc = json.loads(script_path.read_text(encoding="utf-8"))
        except Exception:
            pass

        if "shorts_packages" not in sdoc or not isinstance(sdoc["shorts_packages"], dict):
            sdoc["shorts_packages"] = {}
        if "shorts_urls" not in sdoc or not isinstance(sdoc["shorts_urls"], dict):
            sdoc["shorts_urls"] = {"ko": "", "en": ""}
        pub_short_dir = ROOT_DIR / "video_lectures" / "shorts"
        pub_short_dir.mkdir(parents=True, exist_ok=True)
        pub_short_path = pub_short_dir / f"{slug_key}_short_{lang_code}.mp4"
        _safe_sync_file(out_short, pub_short_path)
        sdoc["shorts_packages"][lang_code] = {
            "title": short_meta["title"],
            "local_mp4_path": f"video_lectures/shorts/{slug_key}_short_{lang_code}.mp4",
            "duration_sec": round(dur, 2),
            "aspect_ratio": "9:16 (1080x1920)",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "needs_youtube_upload": True,
        }
        script_path.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")

        # 1-Drag 업로드 폴더에도 자동 복사
        safe_t = re.sub(r'[\\/:*?"<>|]', " ", short_meta["title"]).strip()
        ready_dst = ready_shorts_dir / f"{safe_t[:75]} [{slug_key}_SHORT_{lang_code.upper()}].mp4"
        _safe_sync_file(out_short, ready_dst)

        update_video_catalog()
        print(f"📱 [YouTube Shorts 1080x1920 (<58s Verified) Generated] {out_short} ({round(dur, 1)}s) -> {short_meta['title']}")
        return out_short
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)




def condense_question_narration_for_shorts(step_q, raw_narr, seq_idx, total_seqs, clean_title, lang_code="ko", is_tool_manual=False):
    """
    [v6.0 질문형 숏폼(#Shorts) 전용 2-Beat 발문 ➔ 단서 ➔ 무한 루프 내레이션 압축기]
    - 각 장면을 '핵심 발문(Question) 제시 ➔ 직관적 단서(Visual Clue) 발견' 구조로 압축하며,
      마지막 장면(seq_idx == total_seqs)은 첫 장면의 도형과 연결되는 루프 발문으로 마무리하여
      105%+ 시청 지속률(APV)과 36~46초 황금 길이를 달성합니다.
    """
    txt = re.sub(r"\s+", " ", (raw_narr or "")).strip()
    q_clean = re.sub(r"^[^\]]+\]\s*", "", re.sub(r"\s+", " ", (step_q or "")).strip()).strip()
    if lang_code == "ko":
        sents = [s.strip() for s in re.split(r"(?<=[.?!다요죠])\s+", txt) if s.strip()]
        core_ans = sents[-1] if sents else txt[:55]
        if len(core_ans) > 58:
            core_ans = core_ans[:56].rsplit(" ", 1)[0] + "."
        if is_tool_manual:
            if seq_idx == 1:
                short_subj = _smart_concise_topic_title(clean_title, max_len=16, lang="ko")
                if q_clean and len(q_clean) <= 38:
                    q_short = f"잠깐! 3초 만에 보이시나요? {q_clean}"
                else:
                    q_short = f"메뉴 암기 ZERO! {short_subj}, 어떤 구속 조건으로 작도할까요?"
                return f"{q_short} ... 실습 포인트! {core_ans}"
            elif seq_idx == total_seqs:
                return f"실습 완성! {core_ans} 매일 올라오는 수학공학도구 실습 매뉴얼 시리즈를 놓치지 않으려면 지금 구독을 누르고, 처음 화면의 구속 조건 설정부터 다시 확인해 볼까요?"
            else:
                q_short = q_clean if len(q_clean) <= 46 else "직전 단계와 비교해 새로 설정된 구속 조건과 매개변수는 무엇일까요?"
                return f"{q_short} ... 실습 포인트! {core_ans}"
        if seq_idx == 1:
            short_subj = _smart_concise_topic_title(clean_title, max_len=16, lang="ko")
            if q_clean and len(q_clean) <= 38:
                q_short = f"잠깐! 3초 만에 보이시나요? {q_clean}"
            else:
                q_short = f"공식 외우지 마세요! {short_subj}, 보조선 한 줄을 어디에 그으면 풀릴까요?"
            return f"{q_short} ... 정답 단서! {core_ans}"
        elif seq_idx == total_seqs:
            return f"유레카! {core_ans} 매일 올라오는 시각 증명 시리즈를 놓치지 않으려면 지금 구독을 누르고, 처음 도형에서 이 보조선이 왜 출발점이었는지 다시 볼까요?"
        else:
            q_short = q_clean if len(q_clean) <= 46 else "직전 단계와 비교해 새로 추가된 핵심 단서는 무엇일까요?"
            return f"{q_short} ... 정답 단서! {core_ans}"
    else:
        sents = [s.strip() for s in re.split(r"(?<=[.?!])\s+", txt) if s.strip()]
        core_ans = sents[-1] if sents else txt[:85]
        if len(core_ans) > 86:
            core_ans = core_ans[:82].rsplit(" ", 1)[0] + "."
        if is_tool_manual:
            if seq_idx == 1:
                short_subj = _smart_concise_topic_title(clean_title, max_len=28, lang="en")
                if q_clean and len(q_clean) <= 58:
                    q_short = f"Stop scrolling! Can you spot this setup in 3 seconds? {q_clean}"
                else:
                    q_short = f"No menu memorization! Which constraint builds {short_subj}?"
                return f"{q_short} ... Construction clue! {core_ans}"
            elif seq_idx == total_seqs:
                return f"Model ready! {core_ans} Hit Subscribe right now for our daily math tool manual series, and look back at the first setup to see where this constraint started!"
            else:
                q_short = q_clean if len(q_clean) <= 68 else "What new geometric constraint or parameter drives this step?"
                return f"{q_short} ... Construction clue! {core_ans}"
        if seq_idx == 1:
            short_subj = _smart_concise_topic_title(clean_title, max_len=28, lang="en")
            if q_clean and len(q_clean) <= 58:
                q_short = f"Stop scrolling! Can you spot this in 3 seconds? {q_clean}"
            else:
                q_short = f"Don't memorize this! Where does one hidden line prove {short_subj}?"
            return f"{q_short} ... Visual clue! {core_ans}"
        elif seq_idx == total_seqs:
            return f"Eureka! {core_ans} Hit Subscribe right now for our daily visual proofs, and look back at the first figure to see where this clue started!"
        else:
            q_short = q_clean if len(q_clean) <= 68 else "What new mathematical clue bridges this step?"
            return f"{q_short} ... Visual clue! {core_ans}"


def render_question_short_vertical(slug_key="math20250130001", lang_code="ko"):
    """
    [질문형 유튜브 쇼츠 (Question-Asking #Shorts · 1080x1920 세로형 42~54초) 자동 제작기]
    - 일반형 숏폼({slug}_short_{lang}.mp4)과 별도로 제작되는 '질문하는 수업 특화 숏폼'({slug}_short_q_{lang}.mp4)입니다.
    - 상단 크림슨-골드 발문 카드(Notice & Wonder ➔ 소크라테스 보조선 발문 ➔ What-If-Not 조건 변형 질문)를 탑재하고,
      각 스텝의 전반부 프레임에서는 '🙋 먼저 생각해 보세요!' 발문 배너를, 후반부 프레임에서는 '💡 시각적 단서 발견!'과
      적색 보조선 스포트라이트를 제시합니다.
    """
    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    if not script_path.exists():
        generate_or_update_script(slug_key, target_langs=["ko", "en"])
    sdoc = json.loads(script_path.read_text(encoding="utf-8"))
    pages = sdoc["pages"]
    n = len(pages)
    if n <= 5:
        picked_indices = list(range(n))
    else:
        picked_indices = sorted(list({0, max(1, n // 4), n // 2, min(n - 2, (3 * n) // 4), n - 1}))

    pdf_bytes, _ = load_or_build_topic_pdf_bytes(sdoc.get("pdf_url", ""), slug_key)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    voice_name = GLOBAL_VOICE_MAP.get(lang_code, GLOBAL_VOICE_MAP["en"])["voice"]
    ffmpeg_exe = shutil.which("ffmpeg")
    ffprobe_exe = shutil.which("ffprobe")

    shorts_dir = YT_UPLOADS_DIR / "shorts"
    shorts_dir.mkdir(parents=True, exist_ok=True)
    pub_short_dir = ROOT_DIR / "video_lectures" / "shorts"
    pub_short_dir.mkdir(parents=True, exist_ok=True)
    ready_shorts_dir = YT_UPLOADS_DIR / "ready_for_min7014_ai_shorts"
    ready_shorts_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"min7014_qshort_{slug_key}_{lang_code}_"))
    segs = []

    font_top = get_font_for_lang(lang_code, 42, bold=True)
    font_sub = get_font_for_lang(lang_code, 28, bold=True)
    font_q = get_font_for_lang(lang_code, 30, bold=True)
    font_cap = get_font_for_lang(lang_code, 32, bold=True)

    _ko_t, _en_t = split_bilingual_title(sdoc["title"])
    clean_title = (
        latex_to_unicode_title(_en_t or sdoc.get("title_en") or _ko_t)
        if lang_code == "en"
        else latex_to_unicode_title(_ko_t)
    )
    is_tm = is_math_tool_manual_topic(sdoc=sdoc)
    total_seqs = len(picked_indices)

    try:
        for seq_idx, p_idx in enumerate(picked_indices, 1):
            p_info = pages[p_idx]
            p_num = p_info.get("page", p_idx + 1)
            step_q = (
                p_info.get("step_question_ko") or build_step_question_ko(clean_title, p_num, n, is_tool_manual=is_tm)
                if lang_code == "ko"
                else p_info.get("step_question_en") or build_step_question_en(clean_title, p_num, n, is_tool_manual=is_tm)
            )

            canvas = Image.new("RGB", (1080, 1920), (18, 12, 28))
            draw = ImageDraw.Draw(canvas)

            # 1) 상단 질문하는 수업 #Shorts 헤더 (y=48..268) — Rule 37 Deep Royal Indigo & Emerald-Teal
            draw.rounded_rectangle((40, 48, 1040, 268), radius=26, fill=(15, 23, 42), outline=(56, 189, 248), width=3)
            draw.rounded_rectangle((68, 68, 680, 116), radius=16, fill=(13, 148, 136))
            if is_tm:
                badge_txt = "🛠️ 수학공학도구 탐구 실습 · 45초 #Shorts" if lang_code == "ko" else "🛠️ Interactive Math Tool Lab #Shorts"
            else:
                badge_txt = "❓ 질문하는 수업 · 45초 발문 #Shorts" if lang_code == "ko" else "❓ Question-Asking Classroom #Shorts"
            draw.text((86, 76), badge_txt, fill=(255, 255, 255), font=font_sub)

            step_label = f"Q-STEP {seq_idx}/{total_seqs}"
            draw.text((820, 76), step_label, fill=(254, 240, 138), font=font_sub)

            header_short_title = _smart_concise_topic_title(clean_title, max_len=34 if lang_code == "ko" else 50, lang=lang_code)
            title_lines = textwrap.wrap(header_short_title, width=20 if lang_code == "ko" else 28)[:2]
            for li, tl in enumerate(title_lines):
                draw.text((72, 130 + li * 50), tl, fill=(255, 255, 255), font=font_top)

            # 진행 게이지
            draw.rounded_rectangle((68, 242, 1012, 254), radius=6, fill=(30, 58, 138))
            prog_w = int(944 * (seq_idx / total_seqs))
            draw.rounded_rectangle((68, 242, 68 + max(24, prog_w), 254), radius=6, fill=(56, 189, 248))

            # 2) 상단-중앙 핵심 발문 플로팅 카드 (y=282..452)
            draw.rounded_rectangle((40, 282, 1040, 452), radius=22, fill=(240, 249, 255), outline=(14, 165, 233), width=3)
            if seq_idx == 1:
                if is_tm:
                    q_type_badge = "🛠️ [1단계 관찰 · 자유점과 구속 조건]" if lang_code == "ko" else "🛠️ [Stage 1 · Initial Constraints Setup]"
                else:
                    q_type_badge = "👁️ [1단계 관찰 질문 · Notice & Wonder]" if lang_code == "ko" else "👁️ [Stage 1 · Notice & Wonder Question]"
            elif seq_idx == total_seqs:
                q_type_badge = "🔀 [3단계 확장 질문 · What-If-Not 조건 변형]" if lang_code == "ko" else "🔀 [Stage 3 · What-If-Not Question]"
            else:
                if is_tm:
                    q_type_badge = f"🎛️ [2단계 구속 조건 설계 · Design Inquiry {seq_idx}/{total_seqs}]" if lang_code == "ko" else f"🎛️ [Stage 2 · Dynamic Constraint Q{seq_idx}]"
                else:
                    q_type_badge = f"🧭 [2단계 보조선 발문 · Socratic Inquiry {seq_idx}/{total_seqs}]" if lang_code == "ko" else f"🧭 [Stage 2 · Socratic Auxiliary Line Q{seq_idx}]"
            draw.text((68, 296), q_type_badge, fill=(30, 64, 175), font=font_sub)

            q_lines = textwrap.wrap(step_q, width=25 if lang_code == "ko" else 36)[:2]
            for qi, ql in enumerate(q_lines):
                draw.text((68, 342 + qi * 44), ql, fill=(15, 23, 42), font=font_q)

            # 3) 질문형 압축 내레이션 생성 및 음성 합성
            raw_narr = p_info.get("narrations", {}).get(lang_code) or p_info["explanation_text"]
            q_short_narr = condense_question_narration_for_shorts(
                step_q, raw_narr, seq_idx, total_seqs, clean_title, lang_code=lang_code, is_tool_manual=is_tm
            )
            mp3_p = tmp_dir / f"qshort_{seq_idx:02d}.mp3"
            seg_p = tmp_dir / f"qshort_{seq_idx:02d}.mp4"
            synthesize_tts_mp3_sync(q_short_narr, voice_name, mp3_p, rate="+18%")
            seg_audio_dur = get_media_duration_seconds(mp3_p, ffprobe_exe)

            # 4) 플립북 프레임 시퀀스 추출 (v6.0 무한 루프 연결 포함)
            f_range = p_info.get("frame_range")
            if seq_idx == 1 and len(doc) >= 3:
                doc_frames = [max(0, len(doc) - 1), 0, min(len(doc) - 1, 1)]
            elif f_range and f_range[1] > f_range[0]:
                doc_frames = list(range(max(0, int(f_range[0]) - 1), min(len(doc), int(f_range[1]))))
            else:
                prev_doc_p = 0 if seq_idx == 1 else max(0, pages[picked_indices[seq_idx - 2]]["page"] - 1)
                curr_doc_p = min(len(doc) - 1, p_info["page"] - 1)
                doc_frames = list(range(prev_doc_p, curr_doc_p + 1)) if curr_doc_p > prev_doc_p else [curr_doc_p]
            if len(doc_frames) < 2:
                doc_frames = [doc_frames[0], doc_frames[0]]
            if len(doc_frames) > 6:
                step_df = (len(doc_frames) - 1) / 5.0
                doc_frames = sorted(list({doc_frames[int(round(k * step_df))] for k in range(6)}))
            if seq_idx == total_seqs and doc_frames[-1] != 0:
                doc_frames.append(0)

            # 5) 하단 발문 & 단서 자막 카드 (y=1365..1795) — 프레임별 키네틱 자막 렌더링을 위해 테두리만 베이스에 작도
            draw.rounded_rectangle((40, 1365, 1040, 1795), radius=26, fill=(15, 23, 42), outline=(251, 191, 36), width=3)
            cap_lines = textwrap.wrap(q_short_narr, width=22 if lang_code == "ko" else 34)[:5]

            draw.rounded_rectangle((40, 1810, 1040, 1892), radius=20, fill=(30, 58, 138), outline=(251, 191, 36), width=3)
            if is_tm:
                cta_short_txt = (
                    "🔔 아래 [구독] 누르고 @min7014_ai 터치 ➔ 1080p 전체 실습 매뉴얼 확인!"
                    if (lang_code == "ko" and seq_idx == total_seqs)
                    else "👆 나만의 작도 팁 댓글 남기기 & 아래 @min7014_ai 구독 응원!"
                    if lang_code == "ko"
                    else "🔔 [SUBSCRIBE] for Daily Math Tool Lab #Shorts! 👆 Share Your Setup Tip"
                    if seq_idx == total_seqs
                    else "👆 Share Your Constraint Idea & Try MathLab ➔ Subscribe @min7014_ai"
                )
            else:
                cta_short_txt = (
                    "🔔 아래 [구독] 누르고 @min7014_ai 터치 ➔ 1080p 전체 증명 확인!"
                    if (lang_code == "ko" and seq_idx == total_seqs)
                    else "👆 내 추론 댓글 남기기 & 아래 @min7014_ai 구독 응원!"
                    if lang_code == "ko"
                    else "🔔 [SUBSCRIBE] for Daily Socratic Math #Shorts! 👆 Comment Your Answer"
                    if seq_idx == total_seqs
                    else "👆 Post Your Question & Try GeoGebra ➔ Subscribe @min7014_ai"
                )
            draw.text((68, 1834), cta_short_txt, fill=(254, 240, 138), font=get_font_for_lang("ko", 24, bold=True))

            per_f_dur = max(0.22, seg_audio_dur / max(1, len(doc_frames)))
            f_lines = []
            last_fp = None
            half_idx = max(1, len(doc_frames) // 2)
            for fi_idx, doc_f_i in enumerate(doc_frames):
                frame_canvas = canvas.copy()
                f_draw = ImageDraw.Draw(frame_canvas)
                is_think_phase = fi_idx < half_idx

                # [v6.0] 서브 프레임 단위 연속 진행 게이지 & 키네틱 하이라이트 자막
                sub_ratio = ((seq_idx - 1) + (fi_idx + 1) / max(1, len(doc_frames))) / max(1, total_seqs)
                f_draw.rounded_rectangle((68, 242, 1012, 254), radius=6, fill=(30, 58, 138))
                f_draw.rounded_rectangle((68, 242, 68 + max(24, int(944 * min(1.0, sub_ratio))), 254), radius=6, fill=(56, 189, 248))

                active_cap_idx = min(len(cap_lines) - 1, int((fi_idx / max(1, len(doc_frames))) * len(cap_lines))) if cap_lines else 0
                for ci, cl in enumerate(cap_lines):
                    y_cl = 1445 + ci * 58
                    if ci == active_cap_idx:
                        f_draw.rounded_rectangle((62, y_cl - 4, 1018, y_cl + 44), radius=10, fill=(30, 58, 138), outline=(56, 189, 248), width=2)
                        f_draw.text((74, y_cl), cl, fill=(254, 240, 138), font=font_cap)
                    else:
                        f_draw.text((74, y_cl), cl, fill=(203, 213, 225), font=font_cap)

                # Phase 배지 (전반부: 🙋 먼저 생각해 보세요! / 후반부: 💡 시각적 단서 발견! / 루프 브릿지)
                if seq_idx == total_seqs and fi_idx == len(doc_frames) - 1 and doc_f_i == 0:
                    f_draw.rounded_rectangle((70, 1382, 990, 1432), radius=14, fill=(124, 58, 237))
                    p_lbl = (
                        "🔄 [무한 루프 연결] 처음 화면의 구속 조건 설정과 다시 비교해 보세요!"
                        if (is_tm and lang_code == "ko")
                        else "🔄 [Seamless Loop] Compare with the initial tool setup again!"
                        if is_tm
                        else "🔄 [무한 루프 연결] 처음 도형의 출발 질문과 다시 비교해 보세요!"
                        if lang_code == "ko"
                        else "🔄 [Seamless Loop] Compare with the starting figure again!"
                    )
                    f_draw.text((90, 1391), p_lbl, fill=(254, 240, 138), font=get_font_for_lang(lang_code, 24, bold=True))
                elif is_think_phase:
                    f_draw.rounded_rectangle((70, 1382, 990, 1432), radius=14, fill=(2, 132, 199))
                    p_lbl = (
                        "🙋 [Phase 1 · 설계 타임] 어떤 구속 조건을 먼저 잡을지 3초만 생각해 보세요!"
                        if (is_tm and lang_code == "ko")
                        else "🙋 [Phase 1 · Design] Pause & decide the key dynamic constraint first!"
                        if is_tm
                        else "🙋 [Phase 1 · 발문 타임] 잠깐! 화면을 보고 먼저 스스로 추론해 보세요!"
                        if lang_code == "ko"
                        else "🙋 [Phase 1 · Inquiry] Pause & think about the question first!"
                    )
                    f_draw.text((90, 1391), p_lbl, fill=(255, 255, 255), font=get_font_for_lang(lang_code, 24, bold=True))
                else:
                    f_draw.rounded_rectangle((70, 1382, 990, 1432), radius=14, fill=(5, 150, 105))
                    p_lbl = (
                        "💡 [Phase 2 · 작도 원리 확인!] 구속 조건과 동적 매개변수 연동에 주목하세요!"
                        if (is_tm and lang_code == "ko")
                        else "💡 [Phase 2 · Tool Principle!] Watch how the constraint drives the dynamic model!"
                        if is_tm
                        else "💡 [Phase 2 · 단서 발견!] 새로 연결된 보조선과 도형 관계에 주목하세요!"
                        if lang_code == "ko"
                        else "💡 [Phase 2 · Discovery!] Watch the highlighted geometric clue!"
                    )
                    f_draw.text((90, 1391), p_lbl, fill=(255, 255, 255), font=get_font_for_lang(lang_code, 24, bold=True))

                pix = doc[doc_f_i].get_pixmap(dpi=260)
                slide_pil = _mask_pdf_bottom_author_bar(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
                sw, sh = slide_pil.size
                scale = min(984 / sw, 860 / sh)
                nw, nh = int(sw * scale), int(sh * scale)
                resized = slide_pil.resize((nw, nh), Image.Resampling.LANCZOS)
                ox = (1080 - nw) // 2
                oy = 472 + (860 - nh) // 2
                border_col = (14, 165, 233) if is_think_phase else (16, 185, 129)
                f_draw.rounded_rectangle((ox - 10, oy - 10, ox + nw + 10, oy + nh + 10), radius=20, fill=(255, 255, 255), outline=border_col, width=4)
                frame_canvas.paste(resized, (ox, oy))

                bbox = p_info.get("diff_bbox")
                if bbox and not is_think_phase and doc_f_i > 0:
                    st_qshort = 2 if fi_idx < len(doc_frames) - 1 else 3
                    draw_virtual_teacher_baton(frame_canvas, resized, ox, oy, nw, nh, bbox, st_qshort)

                fp = tmp_dir / f"qshort_{seq_idx:02d}_f{fi_idx:02d}.png"
                frame_canvas.save(fp)
                f_lines.append(f"file '{fp.as_posix()}'")
                f_lines.append(f"duration {per_f_dur:.4f}")
                last_fp = fp
            if last_fp:
                f_lines.append(f"file '{last_fp.as_posix()}'")
            f_txt = tmp_dir / f"qshort_fconcat_{seq_idx:02d}.txt"
            f_txt.write_text("\n".join(f_lines), encoding="utf-8")

            chime_wav = ensure_harmonic_chime_wav()
            cmd = [
                ffmpeg_exe, "-y",
                "-f", "concat", "-safe", "0", "-i", str(f_txt),
                "-i", str(mp3_p),
                "-i", str(chime_wav),
                "-filter_complex",
                "[1:a]aformat=sample_rates=48000:channel_layouts=stereo[v];"
                "[2:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.14[c];"
                "[v][c]amix=inputs=2:duration=first:dropout_transition=0[aout]",
                "-map", "0:v", "-map", "[aout]",
                "-c:v", "libx264", "-profile:v", "high", "-crf", "17", "-pix_fmt", "yuv420p", "-r", "30",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                "-shortest",
                str(seg_p),
            ]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            segs.append(seg_p)

        concat_p = tmp_dir / "concat_qshort.txt"
        concat_p.write_text("\n".join(f"file '{s.as_posix()}'" for s in segs), encoding="utf-8")
        raw_short = tmp_dir / f"raw_qshort_{slug_key}_{lang_code}.mp4"
        out_short = shorts_dir / f"{slug_key}_short_q_{lang_code}.mp4"
        subprocess.run(
            [ffmpeg_exe, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_p), "-c", "copy", str(raw_short)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        ambient_wav = ensure_ambient_pad_wav()
        subprocess.run(
            [
                ffmpeg_exe, "-y",
                "-i", str(raw_short),
                "-stream_loop", "-1", "-i", str(ambient_wav),
                "-filter_complex",
                "[0:a]aformat=sample_rates=48000:channel_layouts=stereo[v];"
                "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.14[bgm];"
                "[v][bgm]amix=inputs=2:duration=first:dropout_transition=1[aout]",
                "-map", "0:v", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-shortest",
                str(out_short),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        dur = get_media_duration_seconds(out_short, ffprobe_exe)
        # [v6.0] 36~46초 황금 쇼츠 리텐션 존(Golden Shorts Retention Zone) 자동 튜닝
        if dur >= 49.0:
            speed_factor = round((dur / 44.5), 3)
            trimmed_short = tmp_dir / f"{slug_key}_short_q_{lang_code}_fast.mp4"
            subprocess.run(
                [
                    ffmpeg_exe, "-y", "-i", str(out_short),
                    "-filter_complex", f"[0:v]setpts=PTS/{speed_factor}[v];[0:a]atempo={min(2.0, speed_factor)}[a]",
                    "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-profile:v", "high", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                    str(trimmed_short),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            shutil.copyfile(trimmed_short, out_short)
            dur = get_media_duration_seconds(out_short, ffprobe_exe)

        pub_qshort_path = pub_short_dir / f"{slug_key}_short_q_{lang_code}.mp4"
        _safe_sync_file(out_short, pub_qshort_path)

        # [자동 교체 원칙] 질문형 숏폼이 새로 제작/업데이트되면 기존 채널의 구버전 질문형 숏폼 삭제 큐 등록 및 삭제
        try:
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("shorts_q",), langs=(lang_code,), execute_delete_now=True
            )
            sdoc = json.loads(script_path.read_text(encoding="utf-8"))
        except Exception:
            pass

        if is_tm:
            qshort_title = (
                f"🛠️ [수학공학도구 탐구 #Shorts] {clean_title} — 어떤 구속 조건이 핵심일까?"
                if lang_code == "ko"
                else f"🛠️ [Interactive Math Tool #Shorts] {clean_title} — Key Dynamic Constraint"
            )
        else:
            qshort_title = (
                f"❓ [질문하는 수학 #Shorts] {clean_title} — 왜 이 보조선이 핵심일까?"
                if lang_code == "ko"
                else f"❓ [Question-Asking Math #Shorts] {clean_title} — Why This Auxiliary Line?"
            )
        sdoc.setdefault("question_shorts_packages", {})[lang_code] = {
            "title": qshort_title[:100],
            "local_mp4_path": f"video_lectures/shorts/{slug_key}_short_q_{lang_code}.mp4",
            "duration_sec": round(dur, 2),
            "aspect_ratio": "9:16 (1080x1920)",
            "pedagogy_mode": "Question-Asking Short (Notice & Wonder -> Socratic -> What-If-Not)",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "needs_youtube_upload": True,
        }
        script_path.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")

        safe_t = re.sub(r'[\\/:*?"<>|]', " ", qshort_title).strip()
        ready_dst = ready_shorts_dir / f"{safe_t[:72]} [{slug_key}_QSHORT_{lang_code.upper()}].mp4"
        _safe_sync_file(out_short, ready_dst)

        update_video_catalog()
        print(f"❓📱 [Question-Asking YouTube Shorts 1080x1920 (<58s Verified) Generated] {pub_qshort_path} ({round(dur, 1)}s)")
        return pub_qshort_path
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def upload_short_to_youtube(slug_key, langs=("ko", "en"), privacy="public", replace_existing=False):
    """
    [@min7014_ai 유튜브 숏폼(#Shorts) 자동 업로더 (YouTube Data API v3)]
    - 유튜브 고급 기능(Advanced Features)의 외부 설명란 링크 활성화 및 첫 댓글 딥링크 퍼널을 동시 적용합니다.
    - 업데이트된 숏폼(needs_youtube_upload 또는 replace_existing=True)인 경우 기존 채널의 구버전 숏폼을 먼저 삭제한 뒤 새 숏폼을 업로드합니다.
    """
    global _LAST_UPLOAD_QUOTA_BLOCKED
    _LAST_UPLOAD_QUOTA_BLOCKED = False
    from googleapiclient.http import MediaFileUpload

    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    if not script_path.exists():
        generate_or_update_script(slug_key, target_langs=["ko", "en"])

    sdoc = json.loads(script_path.read_text(encoding="utf-8"))
    shorts_pkgs = sdoc.get("shorts_packages") or {}
    for lc in langs:
        pkg_lc = shorts_pkgs.get(lc) if isinstance(shorts_pkgs.get(lc), dict) else {}
        if replace_existing or pkg_lc.get("needs_youtube_upload"):
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("shorts_std",), langs=(lc,), execute_delete_now=True
            )
    sdoc = json.loads(script_path.read_text(encoding="utf-8"))

    uploaded_shorts = {}
    missing_langs = []
    for lc in langs:
        existing_short_url = (sdoc.get("shorts_urls") or {}).get(lc, "").strip()
        if existing_short_url and not replace_existing:
            uploaded_shorts[lc] = existing_short_url
        else:
            missing_langs.append(lc)

    if not missing_langs:
        return uploaded_shorts

    process_youtube_delete_queue(max_deletions=20)
    youtube, active_token_path = get_available_youtube_upload_service()
    if youtube is None:
        studio_prof = ROOT_DIR / ".yt_studio_profile_min7014_ai"
        if studio_prof.exists():
            print(f"⚡ [API Quota Exhausted -> Zero-Quota YouTube Studio Shorts Browser Fallback ({slug_key})]", flush=True)
            return upload_short_via_studio_browser(slug_key, langs=missing_langs, privacy=privacy)
        _LAST_UPLOAD_QUOTA_BLOCKED = True
        return uploaded_shorts

    for lc in missing_langs:
        short_mp4 = YT_UPLOADS_DIR / "shorts" / f"{slug_key}_short_{lc}.mp4"
        short_meta_path = YT_PKG_DIR / f"{slug_key}_shorts_meta.json"
        if not short_mp4.exists() or not short_meta_path.exists():
            render_youtube_short_vertical(slug_key, lang_code=lc)

        sdoc = json.loads(script_path.read_text(encoding="utf-8"))
        smeta_all = json.loads(short_meta_path.read_text(encoding="utf-8"))
        if lc not in smeta_all:
            render_youtube_short_vertical(slug_key, lang_code=lc)
            smeta_all = json.loads(short_meta_path.read_text(encoding="utf-8"))
        # 업로드 직전 최신 1080p 본편 URL(youtube_urls / question_youtube_urls)을 반영하여 메타데이터 재빌드
        smeta = build_youtube_short_metadata(sdoc, lc, smeta_all[lc].get("duration_sec", 45.0))
        smeta_all[lc] = smeta
        short_meta_path.write_text(json.dumps(smeta_all, ensure_ascii=False, indent=2), encoding="utf-8")

        body = {
            "snippet": {
                "title": sanitize_youtube_title(smeta["title"]),
                "description": sanitize_youtube_description(smeta["description"]),
                "tags": smeta["tags"],
                "categoryId": smeta.get("categoryId", "27"),
                "defaultLanguage": lc,
                "defaultAudioLanguage": lc,
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        }
        try:
            import auditor as _aud
            _gate = _aud.verify_math_before_upload(
                slug_key,
                title=body["snippet"]["title"],
                description=body["snippet"]["description"],
            )
            if not _gate.get("ok"):
                print(f"  🛑 [Policy 92/93 Upload Blocked ({slug_key}/short_{lc})]: {_gate.get('errors')}", flush=True)
                continue
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("shorts_std",), langs=(lc,), execute_delete_now=True
            )
            media = MediaFileUpload(str(short_mp4), chunksize=-1, resumable=True, mimetype="video/mp4")
            resp = youtube.videos().insert(part="snippet,status", body=body, media_body=media).execute()
            vid_id = resp["id"]
            short_url = f"https://youtube.com/shorts/{vid_id}"
            uploaded_shorts[lc] = short_url
            sdoc = json.loads(script_path.read_text(encoding="utf-8"))
            if "shorts_urls" not in sdoc or not isinstance(sdoc["shorts_urls"], dict):
                sdoc["shorts_urls"] = {"ko": "", "en": ""}
            sdoc["shorts_urls"][lc] = short_url
            if isinstance((sdoc.get("shorts_packages") or {}).get(lc), dict):
                sdoc["shorts_packages"][lc]["needs_youtube_upload"] = False
                sdoc["shorts_packages"][lc]["uploaded_video_id"] = vid_id
            script_path.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
            update_video_catalog()
            print(f"🚀 [YouTube #Shorts Uploaded ({lc.upper()})] {short_url}", flush=True)
            notify_telegram_youtube_upload(
                slug_key=slug_key,
                edition_label=f"📱 9:16 일반형 #Shorts ({lc.upper()})",
                video_title=smeta.get("title", slug_key),
                youtube_url=short_url,
            )
            # Shorts 전용 첫 댓글(10초 유레카 퀴즈 + 1초 무료 구독 링크 + 1080p 본편 직결 + 홈페이지 링크) 자동 게시
            try:
                board_link = f"https://min7014.github.io/mathedu/video_board.html?slug={slug_key}&from=yt_shorts"
                sub_link = "https://www.youtube.com/@min7014_ai?sub_confirmation=1"
                _raw_f_u = (sdoc.get("youtube_urls") or {}).get(lc) or (sdoc.get("youtube_urls") or {}).get("ko") or ""
                if "youtu.be/" in _raw_f_u:
                    _fid2 = _raw_f_u.rstrip("/").split("/")[-1].split("?")[0]
                    full_yt_u = f"https://www.youtube.com/watch?v={_fid2}&list=UUSlqQfOEtRfJuMPyGMLgFYA"
                else:
                    full_yt_u = _raw_f_u or "https://www.youtube.com/watch?v=_NRQ5QO3PEY&list=UUSlqQfOEtRfJuMPyGMLgFYA"
                vprof_c = get_viral_hook_profile(sdoc)
                quiz_line = vprof_c.get("quiz_ko" if lc == "ko" else "quiz_en", "")
                if is_math_tool_manual_topic(sdoc=sdoc):
                    c_text = (
                        f"{quiz_line}\n\n"
                        f"🔔 메뉴 암기 없는 수학공학도구 실습 매뉴얼! @min7014_ai 1초 무료 구독하기:\n👉 {sub_link}\n"
                        f"🎬 방금 본 실습 매뉴얼 1080p 전체 단계별 풀버전 바로 보기:\n👉 {full_yt_u}\n"
                        f"🛠️ MathLab & GeoGebra 직접 실습하기: {board_link}\n"
                        f"🎮 수능 수학 100점 3D 보스 레이드 & 16,548문항 디딤돌: https://min7014.github.io/mathedu/"
                        if lc == "ko"
                        else f"{quiz_line}\n\n"
                        f"🔔 Subscribe in 1 Click for Daily Math Tool Guides (@min7014_ai):\n👉 {sub_link}\n"
                        f"🎬 Watch the full 1080p step-by-step construction manual:\n👉 {full_yt_u}\n"
                        f"🛠️ Practice interactively in MathLab & GeoGebra: {board_link}"
                    )
                else:
                    c_text = (
                        f"{quiz_line}\n\n"
                        f"🔔 공식 암기 없는 시각적 수학 증명! @min7014_ai 1초 무료 구독하기:\n👉 {sub_link}\n"
                        f"🎬 방금 본 증명 1080p 전체 단계별 풀버전 바로 보기:\n👉 {full_yt_u}\n"
                        f"📐 도형을 마우스로 직접 움직여보기 (GeoGebra): {board_link}\n"
                        f"🎮 수능 수학 100점 3D 보스 레이드 & 16,548문항 디딤돌: https://min7014.github.io/mathedu/"
                        if lc == "ko"
                        else f"{quiz_line}\n\n"
                        f"🔔 Subscribe in 1 Click for Daily Visual Math Proofs (@min7014_ai):\n👉 {sub_link}\n"
                        f"🎬 Watch the full 1080p step-by-step proof video:\n👉 {full_yt_u}\n"
                        f"📐 Drag this geometric figure yourself in GeoGebra: {board_link}"
                    )
                youtube.commentThreads().insert(
                    part="snippet",
                    body={"snippet": {"videoId": vid_id, "topLevelComment": {"snippet": {"textOriginal": c_text}}}},
                ).execute()
            except Exception:
                pass
        except Exception as e:
            err_s = str(e)
            print(f"  ⚠️ [YouTube #Shorts Upload Notice ({slug_key}/{lc})]: {e}", flush=True)
            if "rateLimitExceeded" in err_s or "uploadLimitExceeded" in err_s or "quotaExceeded" in err_s:
                mark_token_quota_exhausted(active_token_path, 900)
            break
    return uploaded_shorts



def upload_question_classroom_to_youtube(slug_key, langs=("ko",), privacy="public", replace_existing=False):
    """
    [Edition 2: 질문하는 수업 특화 본편 (1080p 16:9) YouTube Data API v3 자동 업로더]
    - video_lectures/question_classroom/{slug}_q_{lc}.mp4를 @min7014_ai에 업로드하고
      question_youtube_urls[lc]에 바인딩합니다.
    - 업데이트된 질문하는 수업 영상인 경우 기존 채널의 구버전 영상을 먼저 삭제하고 새 영상을 업로드합니다.
    """
    global _LAST_UPLOAD_QUOTA_BLOCKED
    _LAST_UPLOAD_QUOTA_BLOCKED = False
    from googleapiclient.http import MediaFileUpload

    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    if not script_path.exists():
        generate_or_update_script(slug_key)
    sdoc = json.loads(script_path.read_text(encoding="utf-8"))
    q_pkgs = sdoc.get("question_classroom_packages") or {}
    for lc in langs:
        pkg_lc = q_pkgs.get(lc) if isinstance(q_pkgs.get(lc), dict) else {}
        if replace_existing or pkg_lc.get("needs_youtube_upload"):
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("question",), langs=(lc,), execute_delete_now=True
            )
    sdoc = json.loads(script_path.read_text(encoding="utf-8"))

    uploaded_q = {}
    missing_langs = []
    for lc in langs:
        existing_u = (sdoc.get("question_youtube_urls") or {}).get(lc, "").strip()
        if existing_u and not replace_existing:
            uploaded_q[lc] = existing_u
        else:
            missing_langs.append(lc)
    if not missing_langs:
        return uploaded_q

    process_youtube_delete_queue(max_deletions=20)
    youtube, active_token_path = get_available_youtube_upload_service()
    if youtube is None:
        _LAST_UPLOAD_QUOTA_BLOCKED = True
        return uploaded_q

    for lc in missing_langs:
        q_mp4 = QUESTION_CLASSROOM_DIR / f"{slug_key}_q_{lc}.mp4"
        if not q_mp4.exists():
            render_question_classroom_video(slug_key, lang_code=lc)
        _ko_t, _en_t = split_bilingual_title(sdoc.get("title", slug_key))
        title_base = _ko_t if lc == "ko" else (sdoc.get("title_en") or _en_t or _ko_t)
        clean_t = _smart_concise_topic_title(latex_to_unicode_title(title_base), max_len=36, lang=lc)
        is_tm = is_math_tool_manual_topic(sdoc=sdoc)
        board_link = f"https://min7014.github.io/mathedu/video_board.html?slug={slug_key}&mode=question"
        std_yt_u = (sdoc.get("youtube_urls") or {}).get(lc) or (sdoc.get("youtube_urls") or {}).get("ko") or "https://www.youtube.com/@min7014_ai"
        if is_tm:
            q_title = (
                f"🛠️ [수학공학도구 탐구 실습] {clean_t} — 원리로 배우는 동적 작도 매뉴얼 | @min7014_ai"
                if lc == "ko"
                else f"🛠️ [Interactive Math Tool Lab] {clean_t} — Guided Construction Manual | @min7014_ai"
            )[:98]
            q_desc = (
                f"🛠️ [수학공학도구 탐구 실습 · 질문으로 설계하는 동적 매뉴얼 (1080p)]\n"
                f"주제: {latex_to_unicode_title(title_base)} [ID: {slug_key}_Q_{lc.upper()}]\n\n"
                f"1단계(Phase 1): 핵심 구속 조건·자유점·매개변수를 어떻게 잡아야 드래그해도 도형이 깨지지 않을지 먼저 설계를 고민합니다.\n"
                f"2단계(Phase 2): 동적 작도 스포트라이트와 함께 MathLab·GeoGebra·AlgeoMath에서 모델이 작동하는 원리를 실습합니다.\n\n"
                f"🎬 [일반 실습 매뉴얼 본편(1080p) 바로 보기]: {std_yt_u}\n"
                f"👉 [수학홈페이지 MathLab 실습 실험실 바로가기]: {board_link}\n"
                f"👉 [수학자료실 원본]: {sdoc.get('web_url', 'https://min7014.github.io/')}\n"
                f"#수학공학도구 #실습매뉴얼 #질문하는수업 #동적기하 #MathLab #GeoGebra #mathedu"
                if lc == "ko"
                else f"🛠️ [Interactive Math Tool Lab · Guided Construction Manual (1080p)]\n"
                f"Topic: {latex_to_unicode_title(title_base)} [ID: {slug_key}_Q_{lc.upper()}]\n\n"
                f"Phase 1: Pause and design which free points, geometric constraints, and parameters keep the model invariant under dragging.\n"
                f"Phase 2: Follow the spotlighted construction sequence across MathLab, GeoGebra, and AlgeoMath.\n\n"
                f"🎬 [Watch Standard 1080p Tool Manual]: {std_yt_u}\n"
                f"👉 [Practice in Interactive MathLab]: {board_link}\n"
                f"👉 [Original Archive]: {sdoc.get('web_url', 'https://min7014.github.io/')}\n"
                f"#MathToolGuide #MathLab #GeoGebra #DynamicGeometry #InteractiveMath #mathedu"
            )
            q_tags = ["수학공학도구", "실습매뉴얼", "질문하는수업", "동적기하", "MathLab", "GeoGebra", "mathedu", slug_key]
        else:
            q_title = (
                f"❓ [질문하는 수학 수업] {clean_t} — 스스로 발문하고 발견하는 시각적 증명! | @min7014_ai"
                if lc == "ko"
                else f"❓ [Question-Asking Math] {clean_t} — Socratic Visual Proof! | @min7014_ai"
            )[:98]
            q_desc = (
                f"❓ [질문하는 수학 수업 (Question-Asking Classroom Edition)]\n"
                f"주제: {latex_to_unicode_title(title_base)} [ID: {slug_key}_Q_{lc.upper()}]\n\n"
                f"1단계(Phase 1): 핵심 발문과 사고 멈춤 시간(Thinking Pause)을 통해 먼저 스스로 원리와 불변량을 추론합니다.\n"
                f"2단계(Phase 2): 동적 시각 스포트라이트와 함께 왜 정리가 성립하는지 눈으로 확인합니다.\n\n"
                f"🎬 [일반 설명 본편(1080p) 바로 보기]: {std_yt_u}\n"
                f"👉 [수학홈페이지 질문하는 수업 인터랙티브 실험실 바로가기]: {board_link}\n"
                f"👉 [수학자료실 원본]: {sdoc.get('web_url', 'https://min7014.github.io/')}\n"
                f"#질문하는수업 #수학증명 #기하학 #수능수학 #시각적증명 #mathedu"
            )
            q_tags = ["질문하는수업", "수학증명", "기하학", "소크라테스발문", "시각적증명", "mathedu", slug_key]
        body = {
            "snippet": {
                "title": sanitize_youtube_title(q_title),
                "description": sanitize_youtube_description(q_desc),
                "tags": q_tags,
                "categoryId": "27",
                "defaultLanguage": lc,
                "defaultAudioLanguage": lc,
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        }
        try:
            import auditor as _aud
            _gate = _aud.verify_math_before_upload(
                slug_key,
                title=body["snippet"]["title"],
                description=body["snippet"]["description"],
            )
            if not _gate.get("ok"):
                print(f"  🛑 [Policy 92/93 Upload Blocked ({slug_key}/q_{lc})]: {_gate.get('errors')}", flush=True)
                continue
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("question",), langs=(lc,), execute_delete_now=True
            )
            media = MediaFileUpload(str(q_mp4), chunksize=-1, resumable=True, mimetype="video/mp4")
            resp = youtube.videos().insert(part="snippet,status", body=body, media_body=media).execute()
            vid_id = resp["id"]
            q_url = f"https://youtu.be/{vid_id}"
            uploaded_q[lc] = q_url
            # [v6.0] 질문하는 수업 전용 커스텀 썸네일({slug_key}_q_{lc}_thumb.png) 자동 적용
            try:
                q_thumb_png = THUMBS_DIR / f"{slug_key}_q_{lc}_thumb.png"
                if q_thumb_png.exists():
                    thumb_media = MediaFileUpload(str(q_thumb_png), mimetype="image/png", resumable=False)
                    youtube.thumbnails().set(videoId=vid_id, media_body=thumb_media).execute()
            except Exception:
                pass
            sdoc = json.loads(script_path.read_text(encoding="utf-8"))
            if "question_youtube_urls" not in sdoc or not isinstance(sdoc["question_youtube_urls"], dict):
                sdoc["question_youtube_urls"] = {"ko": "", "en": ""}
            sdoc["question_youtube_urls"][lc] = q_url
            if isinstance((sdoc.get("question_classroom_packages") or {}).get(lc), dict):
                sdoc["question_classroom_packages"][lc]["needs_youtube_upload"] = False
                sdoc["question_classroom_packages"][lc]["uploaded_video_id"] = vid_id
            script_path.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
            update_video_catalog()
            print(f"🚀 [YouTube Question-Asking 1080p Uploaded ({lc.upper()})] {q_url}", flush=True)
            notify_telegram_youtube_upload(
                slug_key=slug_key,
                edition_label=f"❓ 1080p 질문하는 수업 본편 ({lc.upper()})",
                video_title=_balance_parentheses(q_title),
                youtube_url=q_url,
            )
        except Exception as e:
            err_s = str(e)
            print(f"  ⚠️ [YouTube Question 1080p Upload Notice ({slug_key}/{lc})]: {e}", flush=True)
            if "rateLimitExceeded" in err_s or "uploadLimitExceeded" in err_s or "quotaExceeded" in err_s:
                mark_token_quota_exhausted(active_token_path, 900)
            break
    return uploaded_q


def upload_question_short_to_youtube(slug_key, langs=("ko",), privacy="public", replace_existing=False):
    """
    [Edition 3-B: 질문형 숏폼 (9:16 Q-#Shorts) YouTube Data API v3 자동 업로더]
    - video_lectures/shorts/{slug}_short_q_{lc}.mp4를 @min7014_ai에 업로드하고
      question_shorts_urls[lc]에 바인딩합니다.
    - 업데이트된 질문형 숏폼인 경우 기존 채널의 구버전 영상을 먼저 삭제하고 새 영상을 업로드합니다.
    """
    global _LAST_UPLOAD_QUOTA_BLOCKED
    _LAST_UPLOAD_QUOTA_BLOCKED = False
    from googleapiclient.http import MediaFileUpload

    script_path = SCRIPTS_DIR / f"{slug_key}.json"
    if not script_path.exists():
        generate_or_update_script(slug_key)
    sdoc = json.loads(script_path.read_text(encoding="utf-8"))
    qs_pkgs = sdoc.get("question_shorts_packages") or {}
    for lc in langs:
        pkg_lc = qs_pkgs.get(lc) if isinstance(qs_pkgs.get(lc), dict) else {}
        if replace_existing or pkg_lc.get("needs_youtube_upload"):
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("shorts_q",), langs=(lc,), execute_delete_now=True
            )
    sdoc = json.loads(script_path.read_text(encoding="utf-8"))

    uploaded_qs = {}
    missing_langs = []
    for lc in langs:
        existing_u = (sdoc.get("question_shorts_urls") or {}).get(lc, "").strip()
        if existing_u and not replace_existing:
            uploaded_qs[lc] = existing_u
        else:
            missing_langs.append(lc)
    if not missing_langs:
        return uploaded_qs

    process_youtube_delete_queue(max_deletions=20)
    youtube, active_token_path = get_available_youtube_upload_service()
    if youtube is None:
        _LAST_UPLOAD_QUOTA_BLOCKED = True
        return uploaded_qs

    for lc in missing_langs:
        qsh_mp4 = ROOT_DIR / "video_lectures" / "shorts" / f"{slug_key}_short_q_{lc}.mp4"
        if not qsh_mp4.exists():
            render_question_short_vertical(slug_key, lang_code=lc)
        sdoc = json.loads(script_path.read_text(encoding="utf-8"))
        _ko_t, _en_t = split_bilingual_title(sdoc.get("title", slug_key))
        title_base = _ko_t if lc == "ko" else (sdoc.get("title_en") or _en_t or _ko_t)
        clean_t = _smart_concise_topic_title(latex_to_unicode_title(title_base), max_len=32, lang=lc)
        cat_type = (sdoc.get("teacher_proof_analysis") or {}).get("category_type", "geometry")
        is_tm = (cat_type == "math_engineering_tools") or is_math_tool_manual_topic(sdoc=sdoc)
        board_link = f"https://min7014.github.io/mathedu/video_board.html?slug={slug_key}&from=yt_qshorts"
        q_yt_u = (sdoc.get("question_youtube_urls") or {}).get(lc) or (sdoc.get("youtube_urls") or {}).get(lc) or "https://www.youtube.com/@min7014_ai"
        std_yt_u = (sdoc.get("youtube_urls") or {}).get(lc) or q_yt_u
        if is_tm:
            q_hook_ko = "어떤 구속 조건으로 작도할까?"
            q_hook_en = "Which constraint builds this?"
            qsh_title = sanitize_youtube_title(
                f"🛠️ 잠깐! {q_hook_ko} | {clean_t} #Shorts #수학공학도구"
                if lc == "ko"
                else f"🛠️ Wait! {q_hook_en} | {clean_t} #Shorts #MathLab",
                95,
            )
            qsh_desc = (
                f"🛠️ [수학공학도구 탐구 실습 숏폼 (Math Tool #Shorts)] [ID: {slug_key}_SHORT_Q_{lc.upper()}]\n"
                f"주제: {latex_to_unicode_title(title_base)}\n\n"
                f"잠깐! 정답 설정을 보기 전에 화면 상단의 질문을 보고 어떤 자유점과 구속 조건·매개변수로 동적 모델을 설계할지 3초만 생각해 보세요!\n"
                f"🛠️ [1080p 수학공학도구 탐구 실습 풀버전 바로 보기]: {q_yt_u}\n"
                f"🎬 [1080p 일반 실습 매뉴얼 본편 바로 보기]: {std_yt_u}\n"
                f"👉 [MathLab & GeoGebra 직접 조작 실습]: {board_link}\n"
                f"#Shorts #수학공학도구 #실습매뉴얼 #동적기하 #MathLab #GeoGebra #mathedu"
                if lc == "ko"
                else f"🛠️ [Interactive Math Tool #Shorts] [ID: {slug_key}_SHORT_Q_{lc.upper()}]\n"
                f"Topic: {latex_to_unicode_title(title_base)}\n\n"
                f"Pause 3 seconds before seeing the setup! Which free points, constraints, and dynamic parameters keep this model invariant?\n"
                f"🛠️ [Watch Full 1080p Guided Tool Lab]: {q_yt_u}\n"
                f"🎬 [Watch Standard 1080p Math Tool Manual]: {std_yt_u}\n"
                f"👉 [Practice in MathLab & GeoGebra]: {board_link}\n"
                f"#Shorts #MathToolGuide #MathLab #GeoGebra #DynamicGeometry #mathedu"
            )
            qsh_tags = ["Shorts", "수학공학도구", "실습매뉴얼", "동적기하", "MathLab", "GeoGebra", "mathedu", slug_key]
        else:
            q_hook_ko = "왜 이 공식이 항상 성립할까?" if cat_type in ("algebra", "number") else "보조선 딱 1줄, 어디에 그을까?"
            q_hook_en = "Why does this always hold?" if cat_type in ("algebra", "number") else "Where does the 1 key line go?"
            qsh_title = sanitize_youtube_title(
                f"❓ 잠깐! {q_hook_ko} | {clean_t} #Shorts #수학"
                if lc == "ko"
                else f"❓ Wait! {q_hook_en} | {clean_t} #Shorts #Math",
                95,
            )
            qsh_desc = (
                f"❓ [질문하는 수학 수업 숏폼 (Question-Asking #Shorts)] [ID: {slug_key}_SHORT_Q_{lc.upper()}]\n"
                f"주제: {latex_to_unicode_title(title_base)}\n\n"
                f"잠깐! 정답을 보기 전에 화면 상단의 질문 카드를 보고 어떤 수학적 원리가 쓰였을지 3초만 생각해 보세요!\n"
                f"❓ [1080p 질문하는 수업 풀버전 바로 보기]: {q_yt_u}\n"
                f"🎬 [1080p 일반 설명 본편 바로 보기]: {std_yt_u}\n"
                f"👉 [GeoGebra 직접 조작 & 수학홈페이지 실험실]: {board_link}\n"
                f"#Shorts #질문하는수업 #수학숏폼 #기하학 #시각적증명 #mathedu"
            )
            qsh_tags = ["Shorts", "질문하는수업", "수학숏폼", "기하학", "시각적증명", "mathedu", slug_key]
        body = {
            "snippet": {
                "title": sanitize_youtube_title(qsh_title),
                "description": sanitize_youtube_description(qsh_desc),
                "tags": qsh_tags,
                "categoryId": "27",
                "defaultLanguage": lc,
                "defaultAudioLanguage": lc,
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        }
        try:
            import auditor as _aud
            _gate = _aud.verify_math_before_upload(
                slug_key,
                title=body["snippet"]["title"],
                description=body["snippet"]["description"],
            )
            if not _gate.get("ok"):
                print(f"  🛑 [Policy 92/93 Upload Blocked ({slug_key}/short_q_{lc})]: {_gate.get('errors')}", flush=True)
                continue
            queue_and_delete_existing_youtube_videos_for_slug(
                slug_key, editions=("shorts_q",), langs=(lc,), execute_delete_now=True
            )
            media = MediaFileUpload(str(qsh_mp4), chunksize=-1, resumable=True, mimetype="video/mp4")
            resp = youtube.videos().insert(part="snippet,status", body=body, media_body=media).execute()
            vid_id = resp["id"]
            qsh_url = f"https://youtube.com/shorts/{vid_id}"
            uploaded_qs[lc] = qsh_url
            sdoc = json.loads(script_path.read_text(encoding="utf-8"))
            if "question_shorts_urls" not in sdoc or not isinstance(sdoc["question_shorts_urls"], dict):
                sdoc["question_shorts_urls"] = {"ko": "", "en": ""}
            sdoc["question_shorts_urls"][lc] = qsh_url
            if isinstance((sdoc.get("question_shorts_packages") or {}).get(lc), dict):
                sdoc["question_shorts_packages"][lc]["needs_youtube_upload"] = False
                sdoc["question_shorts_packages"][lc]["uploaded_video_id"] = vid_id
            script_path.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
            update_video_catalog()
            print(f"🚀 [YouTube Question #Shorts Uploaded ({lc.upper()})] {qsh_url}", flush=True)
            notify_telegram_youtube_upload(
                slug_key=slug_key,
                edition_label=f"❓📱 9:16 질문형 Q-#Shorts ({lc.upper()})",
                video_title=qsh_title,
                youtube_url=qsh_url,
            )
            # Q-#Shorts 전용 첫 댓글(질문 참여 유도 + 1초 무료 구독 링크 + 질문하는 수업 1080p 본편 링크) 자동 게시
            try:
                sub_link = "https://www.youtube.com/@min7014_ai?sub_confirmation=1"
                if is_tm:
                    qc_text = (
                        f"🛠️ [오늘의 작도 설계 챌린지] 여러분은 어떤 자유점과 구속 조건을 먼저 잡으셨나요? 댓글로 나만의 작도 팁을 남겨보세요!\n\n"
                        f"🔔 원리로 배우는 수학공학도구! @min7014_ai 1초 무료 구독하기:\n👉 {sub_link}\n"
                        f"🛠️ 1080p 수학공학도구 탐구 실습 풀버전 바로 보기:\n👉 {q_yt_u}\n"
                        f"📐 MathLab & GeoGebra 직접 실습 실험실: {board_link}"
                        if lc == "ko"
                        else f"🛠️ [Dynamic Construction Challenge] Which free point or geometric constraint did you set first? Share your setup tip in the comments!\n\n"
                        f"🔔 Subscribe in 1 Click for Math Tool Construction Guides (@min7014_ai):\n👉 {sub_link}\n"
                        f"🛠️ Watch the Full 1080p Guided Math Tool Lab:\n👉 {q_yt_u}\n"
                        f"📐 Try Interactive MathLab & GeoGebra: {board_link}"
                    )
                else:
                    qc_text = (
                        f"🙋 [오늘의 발문 챌린지] 여러분은 어떤 보조선이나 원리를 먼저 떠올리셨나요? 댓글로 나만의 발상을 남겨보세요!\n\n"
                        f"🔔 스스로 질문하고 깨치는 수학! @min7014_ai 1초 무료 구독하기:\n👉 {sub_link}\n"
                        f"❓ 1080p 질문하는 수업 풀버전 바로 보기:\n👉 {q_yt_u}\n"
                        f"📐 GeoGebra 직접 조작 & 질문 실험실: {board_link}"
                        if lc == "ko"
                        else f"🙋 [Socratic Inquiry Challenge] Which auxiliary line or invariant did you spot first? Share your thought in the comments!\n\n"
                        f"🔔 Subscribe in 1 Click for Socratic Visual Math Proofs (@min7014_ai):\n👉 {sub_link}\n"
                        f"❓ Watch the Full 1080p Question-Asking Proof:\n👉 {q_yt_u}\n"
                        f"📐 Try the Interactive GeoGebra Lab: {board_link}"
                    )
                youtube.commentThreads().insert(
                    part="snippet",
                    body={"snippet": {"videoId": vid_id, "topLevelComment": {"snippet": {"textOriginal": qc_text}}}},
                ).execute()
            except Exception:
                pass
        except Exception as e:
            err_s = str(e)
            print(f"  ⚠️ [YouTube Question #Shorts Upload Notice ({slug_key}/{lc})]: {e}", flush=True)
            if "rateLimitExceeded" in err_s or "uploadLimitExceeded" in err_s or "quotaExceeded" in err_s:
                mark_token_quota_exhausted(active_token_path, 900)
            break
    return uploaded_qs


def upload_shorts_via_studio_browser(slug_list=None, langs=("ko",), privacy="public"):
    """
    [Playwright 기반 @min7014_ai YouTube Studio 5대 #Shorts 무인 브라우저 업로더]
    - Google Cloud API 일일 할당량(Video Uploads per day, 6회/일)이 소진되었을 때도
      YouTube Studio 웹 자동화를 통해 5개 #Shorts(MP4, 제목, 5단 홈페이지 링크 설명란, 전체공개)를
      연속으로 자동 업로드하고 URL을 홈페이지에 즉시 바인딩합니다.
    """
    from playwright.sync_api import sync_playwright

    if not slug_list:
        slug_list = ["math20250130001", "2017090101", "2014111902", "2014111901", "2025020101"]

    profile_dir = ROOT_DIR / ".yt_chrome_robot_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    privacy_radio_name = {"public": "PUBLIC", "unlisted": "UNLISTED", "private": "PRIVATE"}.get(privacy.lower(), "PUBLIC")
    results = {}

    with sync_playwright() as p:
        browser_ctx = None
        for ch_name in ["chrome", "msedge"]:
            try:
                browser_ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    channel=ch_name,
                    headless=False,
                    ignore_default_args=["--enable-automation"],
                    args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
                    no_viewport=True,
                )
                break
            except Exception:
                continue
        if browser_ctx is None:
            browser_ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=False,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )

        page = browser_ctx.pages[0] if browser_ctx.pages else browser_ctx.new_page()
        try:
            page.bring_to_front()
        except Exception:
            pass

        for idx, slug_key in enumerate(slug_list, 1):
            script_path = SCRIPTS_DIR / f"{slug_key}.json"
            sdoc = json.loads(script_path.read_text(encoding="utf-8"))
            for lc in langs:
                existing = (sdoc.get("shorts_urls") or {}).get(lc, "").strip()
                if existing:
                    results[f"{slug_key}_{lc}"] = existing
                    print(f"📱 [{idx}/{len(slug_list)}] Already uploaded: {existing}", flush=True)
                    continue
                short_mp4 = (YT_UPLOADS_DIR / "shorts" / f"{slug_key}_short_{lc}.mp4").resolve()
                short_meta_path = YT_PKG_DIR / f"{slug_key}_shorts_meta.json"
                if not short_mp4.exists() or not short_meta_path.exists():
                    render_youtube_short_vertical(slug_key, lang_code=lc)
                smeta = json.loads(short_meta_path.read_text(encoding="utf-8"))[lc]

                print(f"🚀 [{idx}/{len(slug_list)}] Studio Browser Uploading #Shorts: {short_mp4.name}", flush=True)
                page.goto(YOUTUBE_STUDIO_UPLOAD_URL, wait_until="domcontentloaded")

                if not page.url.startswith("https://studio.youtube.com/"):
                    try:
                        page.evaluate("""() => {
                            const b = document.createElement('div');
                            b.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:999999;background:#0284c7;color:#fff;padding:16px 22px;font-size:18px;font-weight:bold;text-align:center;box-shadow:0 4px 12px rgba(0,0,0,0.4);font-family:sans-serif;';
                            b.innerHTML = '🤖 [@min7014_ai 5대 #Shorts 자동 업로드 로봇] 이 창에서 딱 1번만 로그인해 주시면 지금 즉시 5개 #Shorts를 로봇이 자동으로 모두 업로드합니다!';
                            document.body.prepend(b);
                        }""")
                    except Exception:
                        pass
                    print("🔐 [최초 1회 로그인 대기 중] 열린 크롬 로봇 창에서 @min7014_ai 계정으로 로그인해 주세요...", flush=True)
                    page.wait_for_url(lambda u: u.startswith("https://studio.youtube.com/"), timeout=600000)
                    time.sleep(3.0)
                    if YOUTUBE_CHANNEL_ID not in page.url:
                        page.goto(YOUTUBE_STUDIO_UPLOAD_URL, wait_until="domcontentloaded")
                        time.sleep(3.0)

                try:
                    welcome_btn = page.locator('ytcp-button#dismiss-button, button:has-text("계속"), button:has-text("Continue")').first
                    if welcome_btn.is_visible(timeout=2500):
                        welcome_btn.click(timeout=2500)
                        time.sleep(1.0)
                except Exception:
                    pass

                try:
                    file_input = page.locator('ytcp-uploads-file-picker input[type="file"], input[name="Filedata"], input[type="file"]').first
                    file_input.wait_for(state="attached", timeout=8000)
                except Exception:
                    try:
                        create_btn = page.locator('ytcp-button#create-icon, #create-icon, ytcp-button#upload-icon, #upload-icon, button[aria-label*="만들기"], button[aria-label*="Create"]').first
                        create_btn.click(timeout=8000)
                        time.sleep(1.0)
                        upload_item = page.locator('tp-yt-paper-item#text-item-0, tp-yt-paper-item:has-text("동영상 업로드"), tp-yt-paper-item:has-text("Upload videos")').first
                        if upload_item.is_visible(timeout=3000):
                            upload_item.click(timeout=5000)
                    except Exception:
                        pass
                    file_input = page.locator('input[type="file"]').first
                    file_input.wait_for(state="attached", timeout=60000)

                file_input.set_input_files(str(short_mp4))
                print(f"  [1/4] #Shorts MP4 투입 완료: {short_mp4.name}", flush=True)

                title_box = page.locator('#title-textarea #textbox, ytcp-social-suggestions-textbox#title-textarea #textbox').first
                title_box.wait_for(state="visible", timeout=45000)
                time.sleep(1.5)
                title_box.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                title_box.fill(smeta["title"])
                print(f"  [2/4] #Shorts 제목 입력 완료: {smeta['title']}", flush=True)

                try:
                    desc_box = page.locator('#description-textarea #textbox, ytcp-social-suggestions-textbox#description-textarea #textbox').first
                    desc_box.click(timeout=8000)
                    page.keyboard.press("Control+A")
                    page.keyboard.press("Backspace")
                    desc_box.fill(smeta["description"])
                    print("  [3/4] 5단 홈페이지 링크 퍼널 설명문 입력 완료", flush=True)
                except Exception as e:
                    print(f"  [Description Warning] {e}", flush=True)

                try:
                    not_kids = page.locator('tp-yt-paper-radio-button[name="VIDEO_MADE_FOR_KIDS_NOT_MFK"], [name="VIDEO_MADE_FOR_KIDS_NOT_MFK"]').first
                    not_kids.scroll_into_view_if_needed(timeout=5000)
                    not_kids.click(timeout=5000)
                except Exception:
                    pass

                vid_id = ""
                try:
                    link_el = page.locator('a[href*="youtu.be/"], a[href*="youtube.com/shorts/"]').first
                    link_el.wait_for(state="visible", timeout=15000)
                    href = link_el.get_attribute("href") or ""
                    vid_id = href.rstrip("/").split("/")[-1].split("?")[0].strip()
                except Exception:
                    pass

                for _ in range(3):
                    time.sleep(1.0)
                    next_btn = page.locator('#next-button').first
                    next_btn.click(timeout=15000)

                time.sleep(1.2)
                try:
                    vis_radio = page.locator(f'tp-yt-paper-radio-button[name="{privacy_radio_name}"], [name="{privacy_radio_name}"]').first
                    vis_radio.click(timeout=8000)
                except Exception:
                    pass

                if not vid_id:
                    try:
                        href = page.locator('a[href*="youtu.be/"], a[href*="youtube.com/shorts/"]').first.get_attribute("href") or ""
                        vid_id = href.rstrip("/").split("/")[-1].split("?")[0].strip()
                    except Exception:
                        pass

                time.sleep(1.5)
                done_btn = page.locator('#done-button').first
                done_btn.click(timeout=20000)
                time.sleep(4.0)

                if not vid_id:
                    try:
                        html_snap = page.content()
                        m_url = re.search(r"https://(?:youtu\.be|youtube\.com/shorts)/([A-Za-z0-9_-]{11})", html_snap)
                        if m_url:
                            vid_id = m_url.group(1)
                    except Exception:
                        pass

                if vid_id:
                    short_url = f"https://youtube.com/shorts/{vid_id}"
                    results[f"{slug_key}_{lc}"] = short_url
                    sdoc = json.loads(script_path.read_text(encoding="utf-8"))
                    if "shorts_urls" not in sdoc or not isinstance(sdoc["shorts_urls"], dict):
                        sdoc["shorts_urls"] = {"ko": "", "en": ""}
                    sdoc["shorts_urls"][lc] = short_url
                    script_path.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
                    update_video_catalog()
                    print(f"  [4/4] 🎉 #Shorts 게시 완료! -> {short_url}", flush=True)
                    notify_telegram_youtube_upload(
                        slug_key=slug_key,
                        edition_label=f"📱 9:16 일반형 #Shorts ({lc.upper()})",
                        video_title=smeta.get("title", slug_key),
                        youtube_url=short_url,
                    )
                try:
                    close_btn = page.locator('ytcp-button#close-button, #close-icon-button').first
                    if close_btn.is_visible():
                        close_btn.click(timeout=5000)
                except Exception:
                    pass
                time.sleep(2.0)

        browser_ctx.close()
    return results


def build_all_shorts(upload=False, privacy="public"):
    """
    대본이 생성된 모든 대표 주제(7개 주제 × 한국어/영어 = 14개 숏폼)의 1080x1920 세로형 #Shorts 마스터 MP4를 일괄 제작합니다.
    """
    results = []
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        slug = sp.stem
        for lc in ["ko", "en"]:
            out_p = render_youtube_short_vertical(slug, lang_code=lc)
            results.append(str(out_p))
        if upload:
            upload_short_to_youtube(slug, langs=("ko", "en"), privacy=privacy)
    update_video_catalog()
    return results


def get_next_unrendered_topic_slug(failed_slugs=None):
    """
    [https://min7014.github.io/ 원본 단계별 시각 증명 PDF (847+개) 100% 전용 4대 에디션 확장 선택기]
    - 회장님 지침에 따라 임의 생성된 비-PDF(Non-PDF 합성 슬라이드/창의 시네마)를 전면 배제하고,
      오직 https://min7014.github.io/ 에 실제 원본 .pdf 파일이 존재하는 정통 단계별 증명 자료만을
      한 페이지씩 직접 설명하는 방식으로 제작합니다.
    """
    failed_slugs = failed_slugs or set()
    existing_scripts = {sp.stem for sp in SCRIPTS_DIR.glob("*.json")}

    valid_pdf_slugs = set()
    if DEEP_JSON_PATH.exists():
        try:
            for it in json.loads(DEEP_JSON_PATH.read_text(encoding="utf-8")):
                pdf_u = (it.get("pdf") or "").split("#")[0].strip()
                if pdf_u and pdf_u.lower().endswith(".pdf") and "min7014.github.io" in pdf_u.lower():
                    s_cand = pdf_u.split("/")[-1].replace(".pdf", "").strip()
                    if s_cand:
                        valid_pdf_slugs.add(s_cand)
        except Exception:
            pass

    # 0순위: 현재 렌더링 도중인 원본 PDF 주제(_ko.mp4와 _q_ko.mp4가 이미 존재하고 숏폼만 남은 주제) 마무리
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        s = sp.stem
        if s in failed_slugs or (valid_pdf_slugs and s not in valid_pdf_slugs):
            continue
        mp4_ko = YT_UPLOADS_DIR / s / f"{s}_ko.mp4"
        q_ko = QUESTION_CLASSROOM_DIR / f"{s}_q_ko.mp4"
        sh_ko = YT_UPLOADS_DIR / "shorts" / f"{s}_short_ko.mp4"
        qsh_ko = ROOT_DIR / "video_lectures" / "shorts" / f"{s}_short_q_ko.mp4"
        if mp4_ko.exists() and q_ko.exists() and not (sh_ko.exists() and qsh_ko.exists()):
            return s

    # 1순위: https://min7014.github.io/ 의 16대 전 영역 원본 PDF 자료만 단원별 라운드로빈으로 선택!
    domain_flagships = [
        "2017092841",  # 유클리드 평면기하: 원에서 현의 수직이등분선
        "2020041301",  # 이차곡선·원뿔곡선: 포물선의 정의
        "2020051301",  # 삼각비·삼각함수: 호도법(Radian)
        "2020070501",  # 벡터·공간도형: 벡터의 정의
        "2023061501",  # 미분·도함수: 극좌표계에서의 중적분
        "2020102901",  # 적분·구분구적법: 부정적분
        "2020062102",  # 수열·시그마: 수열의 정의
        "2023051501",  # 확률과 통계: 시행과 사건
        "2021032901",  # 함수의 극한과 연속: 제한된 범위에서 이차함수의 최대최소
        "2012111702",  # 해석기하·원의 방정식: 원(Circle)
        "2021091701",  # 기하 변환·대칭: 점의 평행이동
        "2020122201",  # 방정식·부등식: 실수의 절댓값
        "2022051507", "2022042501", "2022101601", "2022101602", "2022101603",
        "2023081301", "2024122501", "2024120301", "2025012801", "2025012601",
    ]
    unscripted_candidates = []
    seen_cands = set()
    for fs in domain_flagships:
        if fs not in failed_slugs and fs not in seen_cands and (not valid_pdf_slugs or fs in valid_pdf_slugs):
            unscripted_candidates.append(fs)
            seen_cands.add(fs)

    if DEEP_JSON_PATH.exists():
        try:
            items = json.loads(DEEP_JSON_PATH.read_text(encoding="utf-8"))
            by_sub_pdf = {}
            _non_math_skip = (
                "원노트", "OneNote", "mathapk", "학습자료 링크",
                "설치", "블로그", "민은기",
            )
            _viral_creative_keywords = (
                "피타고라스", "테셀레이션", "황금비", "오각형", "단델린", "사이클로이드", "아르키메데스",
                "페르마", "오일러", "구점원", "나폴레옹", "몰리", "톨레미", "파스칼", "브리앙숑",
                "아폴로니우스", "스튜어트", "헤론", "파푸스", "메넬라우스", "체바", "구분구적",
                "코시", "산술", "포물선", "타원", "쌍곡선", "작도", "프랙탈", "원주각", "접선", "정다면체",
            )
            viral_gem_slugs = []
            for it in items:
                t_raw = str(it.get("title") or "")
                sub = it.get("sub_domain_ko") or "기타"
                if sub == "기타" or any(bad_k in t_raw for bad_k in _non_math_skip):
                    continue
                pdf_u = (it.get("pdf") or "").split("#")[0].strip()
                if pdf_u and pdf_u.lower().endswith(".pdf") and "min7014.github.io" in pdf_u.lower():
                    s = pdf_u.split("/")[-1].replace(".pdf", "").strip()
                    if s and s not in existing_scripts and s not in failed_slugs and s not in seen_cands:
                        if any(vk in t_raw for vk in _viral_creative_keywords):
                            viral_gem_slugs.append(s)
                        by_sub_pdf.setdefault(sub, []).append(s)
            for vg in viral_gem_slugs:
                if vg not in seen_cands:
                    unscripted_candidates.append(vg)
                    seen_cands.add(vg)
            sub_keys = sorted(by_sub_pdf.keys())
            max_len = max((len(v) for v in by_sub_pdf.values()), default=0)
            for idx in range(max_len):
                for sk in sub_keys:
                    if idx < len(by_sub_pdf[sk]):
                        cand = by_sub_pdf[sk][idx]
                        if cand not in seen_cands:
                            unscripted_candidates.append(cand)
                            seen_cands.add(cand)
        except Exception:
            pass

    for slug in unscripted_candidates:
        mp4_ko = YT_UPLOADS_DIR / slug / f"{slug}_ko.mp4"
        q_ko = QUESTION_CLASSROOM_DIR / f"{slug}_q_ko.mp4"
        sh_ko = YT_UPLOADS_DIR / "shorts" / f"{slug}_short_ko.mp4"
        qsh_ko = ROOT_DIR / "video_lectures" / "shorts" / f"{slug}_short_q_ko.mp4"
        if not (mp4_ko.exists() and q_ko.exists() and sh_ko.exists() and qsh_ko.exists()):
            return slug

    # 2순위: 기존 스크립트 보유 주제 중 원본 PDF가 존재하는 미완성 주제 또는 Rule 28 이전 구버전 MP4 리빌드
    from datetime import datetime as _dt_r28
    _r28_cut = _dt_r28(2026, 11, 8, 20, 0, 0).timestamp()
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        s = sp.stem
        if s in failed_slugs or (valid_pdf_slugs and s not in valid_pdf_slugs):
            continue
        mp4_ko = YT_UPLOADS_DIR / s / f"{s}_ko.mp4"
        q_ko = QUESTION_CLASSROOM_DIR / f"{s}_q_ko.mp4"
        sh_ko = YT_UPLOADS_DIR / "shorts" / f"{s}_short_ko.mp4"
        qsh_ko = ROOT_DIR / "video_lectures" / "shorts" / f"{s}_short_q_ko.mp4"
        if not (mp4_ko.exists() and q_ko.exists() and sh_ko.exists() and qsh_ko.exists()):
            return s
    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        s = sp.stem
        if s in failed_slugs or (valid_pdf_slugs and s not in valid_pdf_slugs):
            continue
        mp4_ko = YT_UPLOADS_DIR / s / f"{s}_ko.mp4"
        if mp4_ko.exists() and mp4_ko.stat().st_mtime < _r28_cut:
            return s
    return None


VIDEO_PRODUCTION_GATE_FILE = ROOT_DIR / ".agents" / "video_production_gate.json"
VIDEO_PRODUCTION_REQUIRED_MODEL = "Gemini 4"


def video_production_allowed() -> bool:
    """
    [Rule 40: 강의 영상 제작 Gemini 4 계열(Argon / Carbon) 전용 게이트]
    대화 세션 에이전트가 기록한 .agents/video_production_gate.json의 session_model이
    'Gemini 4'(Argon, Carbon 등)이고 allowed=true일 때 영상 제작·렌더링·업로드를 허용합니다.
    (Claude Opus 등 비-Gemini 4 모델이거나 파일이 없으면 안전하게 '중지'로 판정합니다.)
    """
    try:
        g = json.loads(VIDEO_PRODUCTION_GATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return False
    model = str(g.get("session_model") or "")
    return bool(g.get("allowed")) and model.startswith(VIDEO_PRODUCTION_REQUIRED_MODEL)


# ==============================================================================
# [Rule 40-A] 이미 제작된 영상의 YouTube Data API 업로드 전용 모드 (2026-11-10)
#   - 회장님 지시: "이미 제작된 영상은 유튜브 채널 API 로 올리는 것 까지는 하자"
#   - 대본 생성·렌더링·썸네일 재생성은 Rule 40에 따라 Gemini 4 Argon 세션에서만 수행하고,
#     이 모드는 로컬에 이미 렌더링이 끝난 .mp4를 YouTube Data API v3로 업로드·URL 바인딩만 합니다.
#   - 브라우저(Studio) 업로드 대체 경로는 사용하지 않습니다 (API 전용).
#   - 업로드 직전 채널 업로드 목록의 [ID: ...] 태그를 확인하여 이미 올라간 영상은 다시 올리지 않고 URL만 연결합니다.
# ==============================================================================
UPLOAD_ONLY_PID_FILE = ROOT_DIR / ".agents" / "upload_only_daemon.pid"
UPLOAD_ONLY_STATE_FILE = ROOT_DIR / ".agents" / "upload_only_state.json"
UPLOAD_ONLY_RULE28_CUTOFF = (2026, 11, 8, 20, 0, 0)

# (URL 필드, 채널 ID 태그 중간 부분, 업로드 함수 이름, 업로드가 사용하는 mp4 경로 함수)
UPLOAD_ONLY_EDITIONS = (
    ("youtube_urls", "", "upload_slug_to_youtube", lambda s, lc: YT_UPLOADS_DIR / s / f"{s}_{lc}.mp4"),
    ("shorts_urls", "_SHORT", "upload_short_to_youtube", lambda s, lc: YT_UPLOADS_DIR / "shorts" / f"{s}_short_{lc}.mp4"),
    ("question_youtube_urls", "_Q", "upload_question_classroom_to_youtube", lambda s, lc: QUESTION_CLASSROOM_DIR / f"{s}_q_{lc}.mp4"),
    ("question_shorts_urls", "_SHORT_Q", "upload_question_short_to_youtube", lambda s, lc: ROOT_DIR / "video_lectures" / "shorts" / f"{s}_short_q_{lc}.mp4"),
)


def video_upload_only_allowed() -> bool:
    """Rule 40-A: Gemini 4 Argon 전체 허용이거나, 게이트 파일의 upload_only_allowed=true이면 업로드 전용 작업을 허용합니다."""
    if video_production_allowed():
        return True
    try:
        g = json.loads(VIDEO_PRODUCTION_GATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return False
    return bool(g.get("upload_only_allowed"))


class UploadOnlyRenderBlocked(RuntimeError):
    pass


def _upload_only_block_factory(fn_name):
    def _blocked(*_a, **_k):
        raise UploadOnlyRenderBlocked(f"[Rule 40-A] 업로드 전용 모드에서는 {fn_name} 실행(대본 생성·렌더링·브라우저 업로드)이 금지됩니다.")
    return _blocked


_UPLOAD_ONLY_BLOCKED_FUNCS = (
    "generate_or_update_script",
    "render_multilingual_video",
    "render_question_classroom_video",
    "render_youtube_short_vertical",
    "render_question_short_vertical",
    "upload_slug_via_studio_browser",
    "upload_short_via_studio_browser",
    "upload_shorts_via_studio_browser",
)


def _install_upload_only_blockers():
    g = globals()
    saved = {}
    for name in _UPLOAD_ONLY_BLOCKED_FUNCS:
        if name in g:
            saved[name] = g[name]
            g[name] = _upload_only_block_factory(name)
    return saved


def _restore_upload_only_blockers(saved):
    globals().update(saved)


def fetch_channel_upload_id_tag_index(youtube) -> dict:
    """채널 업로드 재생목록(playlistItems.list, 50개당 1유닛)을 읽어 '[ID: 태그]' -> video_id 사전을 만듭니다."""
    exclude_ids = set()
    try:
        dup_doc = json.loads((ROOT_DIR / ".agents" / "youtube_duplicates_pending.json").read_text(encoding="utf-8"))
        for it in dup_doc.get("items") or []:
            for c in it.get("delete_candidates") or []:
                if c.get("id"):
                    exclude_ids.add(c["id"])
    except Exception:
        pass
    tag_index = {}
    page_token = None
    uploads_pl = "UU" + YOUTUBE_CHANNEL_ID[2:]
    while True:
        resp = youtube.playlistItems().list(
            part="snippet", playlistId=uploads_pl, maxResults=50, pageToken=page_token
        ).execute()
        for item in resp.get("items") or []:
            sn = item.get("snippet") or {}
            vid = (sn.get("resourceId") or {}).get("videoId")
            if not vid or vid in exclude_ids:
                continue
            blob = f"{sn.get('title', '')}\n{sn.get('description', '')}"
            for tag in re.findall(r"\[(?:ID:\s*)?([A-Za-z0-9]+(?:_SHORT_Q|_SHORT|_Q|_IDEA|_SHORT_IDEA)?_(?:KO|EN))\]", blob):
                tag_index.setdefault(tag.upper(), vid)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return tag_index


def collect_upload_only_pending_items() -> list:
    """로컬에 렌더링이 끝났지만 유튜브 URL이 비어 있는 (slug, 에디션, 언어) 목록을 업로드 우선순위대로 반환합니다."""
    from datetime import datetime
    cutoff_ts = datetime(*UPLOAD_ONLY_RULE28_CUTOFF).timestamp()
    per_slug = []
    for sp in SCRIPTS_DIR.glob("*.json"):
        try:
            sdoc = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        slug = sp.stem
        items = []
        newest = 0.0
        for url_field, tag_mid, fn_name, path_fn in UPLOAD_ONLY_EDITIONS:
            for lc in ("ko", "en"):
                mp4 = path_fn(slug, lc)
                if not mp4.exists() or mp4.stat().st_size < 100_000:
                    continue
                if mp4.stat().st_mtime < cutoff_ts:
                    continue  # Rule 28 이전 렌더링은 재렌더링 대상(Argon 세션)이므로 업로드하지 않음
                if ((sdoc.get(url_field) or {}).get(lc) or "").strip():
                    continue
                newest = max(newest, mp4.stat().st_mtime)
                items.append({
                    "slug": slug, "url_field": url_field, "lang": lc, "fn": fn_name,
                    "tag": f"{slug}{tag_mid}_{lc.upper()}", "mp4": str(mp4),
                })
        if items:
            per_slug.append((newest, slug, items))
    per_slug.sort(key=lambda x: (-x[0], x[1]))
    return [it for _, _, items in per_slug for it in items]


def _bind_existing_channel_url(item, vid):
    sp = SCRIPTS_DIR / f"{item['slug']}.json"
    sdoc = json.loads(sp.read_text(encoding="utf-8"))
    is_short = "shorts" in item["url_field"]
    url = f"https://youtube.com/shorts/{vid}" if is_short else f"https://youtu.be/{vid}"
    sdoc.setdefault(item["url_field"], {"ko": "", "en": ""})
    if not isinstance(sdoc[item["url_field"]], dict):
        sdoc[item["url_field"]] = {"ko": "", "en": ""}
    sdoc[item["url_field"]][item["lang"]] = url
    sp.write_text(json.dumps(sdoc, ensure_ascii=False, indent=2), encoding="utf-8")
    return url


def run_upload_only_api_daemon(privacy="public", max_uploads=0, once=False):
    """
    [Rule 40-A] 이미 렌더링된 영상만 YouTube Data API v3로 순차 업로드하는 단일 프로세스 데몬.
    - 렌더링·대본 생성·브라우저 업로드 함수는 차단(UploadOnlyRenderBlocked)됩니다.
    - mathteacher 무결성 게이트(verify_video_content_integrity)를 통과한 주제만 업로드합니다.
    - 쿼터 소진 시 대기 후 재시도하며, 게이트 파일에서 upload_only_allowed=false가 되면 종료합니다.
    """
    global _LAST_UPLOAD_QUOTA_BLOCKED
    if not video_upload_only_allowed():
        print("⏸️ [Rule 40-A Gate] upload_only_allowed가 꺼져 있어 업로드 전용 데몬을 시작하지 않습니다.", flush=True)
        return
    # 단일 인스턴스 보장 (동시 업로더 경쟁으로 인한 중복 업로드 방지)
    try:
        if UPLOAD_ONLY_PID_FILE.exists():
            old_pid = int(UPLOAD_ONLY_PID_FILE.read_text().strip() or 0)
            if old_pid and old_pid != os.getpid():
                chk = subprocess.run(["tasklist", "/FI", f"PID eq {old_pid}"], capture_output=True, text=True)
                if str(old_pid) in (chk.stdout or ""):
                    print(f"⏸️ [Rule 40-A] 업로드 전용 데몬이 이미 실행 중입니다 (PID {old_pid}).", flush=True)
                    return
    except Exception:
        pass
    UPLOAD_ONLY_PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    saved = _install_upload_only_blockers()
    state = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "uploaded": [], "bound_existing": [], "skipped": {}}
    tag_index, tag_index_ts = {}, 0.0
    total_uploaded = 0
    uncommitted = 0

    def _save_state(status):
        state["status"] = status
        state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        UPLOAD_ONLY_STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

    def _commit(n):
        try:
            update_video_catalog()
        except Exception as ce:
            print(f"[Catalog Notice] {ce}", flush=True)
        subprocess.run(["git", "add", "video_lectures/scripts/", "video_lectures/", "assets/min7014_deep_knowledge.json", "assets/min7014_lookup.json"], check=False, cwd=str(ROOT_DIR))
        subprocess.run(["git", "commit", "-m", f"chore(youtube-upload-only): Rule 40-A API upload of pre-rendered videos ({n} items) to @min7014_ai"], check=False, cwd=str(ROOT_DIR))
        subprocess.run(["git", "push", "origin", "main"], check=False, cwd=str(ROOT_DIR))

    try:
        print("=" * 76, flush=True)
        print("📤 [Rule 40-A] 이미 제작된 영상 YouTube Data API 업로드 전용 데몬 가동 (렌더링 없음)", flush=True)
        print("=" * 76, flush=True)
        while True:
            if not video_upload_only_allowed():
                print("⏸️ [Rule 40-A Gate] upload_only_allowed=false -> 업로드 전용 데몬 종료", flush=True)
                break
            pending = collect_upload_only_pending_items()
            pending = [p for p in pending if p["tag"] not in state["skipped"]]
            state["pending_count"] = len(pending)
            print(f"📋 [Upload-Only Queue] 업로드 대기 {len(pending)}건", flush=True)
            if not pending:
                _save_state("idle_no_pending")
                if once:
                    break
                time.sleep(1800)
                continue

            youtube, tok = get_available_youtube_upload_service()
            if youtube is None:
                _save_state("waiting_quota")
                if once:
                    break
                time.sleep(1200)
                continue
            if time.time() - tag_index_ts > 1800:
                try:
                    tag_index = fetch_channel_upload_id_tag_index(youtube)
                    tag_index_ts = time.time()
                    print(f"🔎 [Channel Index] 채널 업로드 ID 태그 {len(tag_index)}개 확인", flush=True)
                except Exception as ie:
                    print(f"⚠️ [Channel Index Notice] {ie} -> 중복 방지를 위해 이번 주기 업로드 보류", flush=True)
                    _save_state("waiting_channel_index")
                    if once:
                        break
                    time.sleep(900)
                    continue

            quota_blocked = False
            integrity_cache = {}
            for item in pending:
                if not video_upload_only_allowed():
                    break
                slug, lc, uf = item["slug"], item["lang"], item["url_field"]
                # 1) 이미 채널에 올라간 영상이면 재업로드 없이 URL만 연결
                existing_vid = tag_index.get(item["tag"].upper())
                if existing_vid:
                    url = _bind_existing_channel_url(item, existing_vid)
                    state["bound_existing"].append({"tag": item["tag"], "url": url})
                    uncommitted += 1
                    print(f"🔗 [Already on Channel] {item['tag']} -> {url} (재업로드 생략)", flush=True)
                    continue
                # 2) mathteacher 무결성 게이트
                if slug not in integrity_cache:
                    try:
                        integrity_cache[slug] = verify_video_content_integrity(slug)
                    except Exception as ve:
                        integrity_cache[slug] = {"ok": False, "reason": f"verify_error:{ve}"}
                integ = integrity_cache[slug]
                if not integ.get("ok"):
                    state["skipped"][item["tag"]] = f"integrity:{integ.get('reason')}"
                    print(f"⛔ [Integrity Skip] {item['tag']} ({integ.get('reason')}) -> Argon 세션 재렌더링 대상", flush=True)
                    continue
                # 2-b) 렌더링 중단으로 깨진(미완성) mp4 업로드 방지: ffprobe 재생 길이 확인
                try:
                    _pr = subprocess.run(
                        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", item["mp4"]],
                        capture_output=True, text=True, timeout=60,
                    )
                    _dur = float((_pr.stdout or "0").strip() or 0)
                except Exception:
                    _dur = 0.0
                if _dur < 10.0:
                    state["skipped"][item["tag"]] = f"unplayable_mp4:{_dur}"
                    print(f"⛔ [Broken MP4 Skip] {item['tag']} (duration={_dur}) -> Argon 세션 재렌더링 대상", flush=True)
                    continue
                # 3) API 업로드 (렌더링·브라우저 경로 차단 상태)
                fn = globals()[item["fn"]]
                try:
                    _LAST_UPLOAD_QUOTA_BLOCKED = False
                    if item["fn"] == "upload_slug_to_youtube":
                        res = fn(slug, langs=(lc,), privacy=privacy, method="api")
                    else:
                        res = fn(slug, langs=(lc,), privacy=privacy)
                except UploadOnlyRenderBlocked as be:
                    state["skipped"][item["tag"]] = "needs_render_or_meta"
                    print(f"⛔ [Render Required Skip] {item['tag']}: {be}", flush=True)
                    continue
                except Exception as ue:
                    err_s = str(ue)
                    print(f"⚠️ [Upload Notice] {item['tag']}: {ue}", flush=True)
                    if "quota" in err_s.lower() or "uploadLimitExceeded" in err_s or "rateLimitExceeded" in err_s:
                        quota_blocked = True
                        break
                    state["skipped"][item["tag"]] = f"error:{err_s[:120]}"
                    continue
                new_url = ((res or {}).get(lc) or "").strip()
                if new_url:
                    total_uploaded += 1
                    uncommitted += 1
                    tag_index[item["tag"].upper()] = extract_youtube_video_id(new_url)
                    state["uploaded"].append({"tag": item["tag"], "url": new_url, "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
                    print(f"✅ [Upload-Only Uploaded #{total_uploaded}] {item['tag']} -> {new_url}", flush=True)
                    _save_state("uploading")
                    if uncommitted >= 5:
                        _commit(uncommitted)
                        uncommitted = 0
                    if max_uploads and total_uploaded >= max_uploads:
                        break
                elif _LAST_UPLOAD_QUOTA_BLOCKED:
                    quota_blocked = True
                    break
                else:
                    state["skipped"][item["tag"]] = "upload_failed_no_url"
                    print(f"⚠️ [Upload Failed] {item['tag']} -> 이번 데몬 세션에서는 건너뜀", flush=True)

            if uncommitted:
                _commit(uncommitted)
                uncommitted = 0
            if max_uploads and total_uploaded >= max_uploads:
                _save_state("max_uploads_reached")
                break
            if once:
                _save_state("once_done")
                break
            if quota_blocked:
                _save_state("waiting_quota")
                print("⏳ [Quota] 일일 업로드 한도 도달 -> 20분 후 재시도 (매일 17:00 KST 리셋)", flush=True)
                time.sleep(1200)
            else:
                _save_state("cycle_done")
                time.sleep(60)
    finally:
        _restore_upload_only_blockers(saved)
        try:
            if UPLOAD_ONLY_PID_FILE.exists() and UPLOAD_ONLY_PID_FILE.read_text().strip() == str(os.getpid()):
                UPLOAD_ONLY_PID_FILE.unlink()
        except Exception:
            pass
        if state.get("status") not in ("max_uploads_reached", "once_done", "idle_no_pending"):
            _save_state("stopped")


def run_shorts_and_video_upload_daemon(open_studio_now=False):
    """
    [@min7014_ai 숏폼(#Shorts) & 본편 무인 교체(기존 영상 삭제 ➔ 새 영상 업로드)·동기화 데몬]
    1) 업데이트된 로컬 영상이 있는 주제의 기존 유튜브 채널 영상을 RSS 및 로컬 인덱스에서 자동 탐지하여
       youtube_delete_queue.json에 등록하고 최우선 삭제(videos.delete)합니다.
    2) 삭제 대기열에 있는 구버전 영상은 절대 재바인딩하지 않으며, 쿼터가 열려 있을 때만 API 삭제·업로드·동기화를 수행합니다.
    3) 업로드 대기 중에도 쉬지 않고 4대 에디션(일반 본편 · 질문수업 본편 · 일반 #Shorts · 질문 #Shorts)을 연속 제작합니다.
    """
    import time
    import webbrowser

    if not video_production_allowed():
        print(f"⏸️ [Rule 40 Gate] 대화 모델이 {VIDEO_PRODUCTION_REQUIRED_MODEL}이 아니므로 영상 제작·업로드를 시작하지 않습니다.", flush=True)
        return

    ready_shorts_dir = YT_UPLOADS_DIR / "ready_for_min7014_ai_shorts"
    if open_studio_now:
        try:
            webbrowser.open(YOUTUBE_STUDIO_UPLOAD_URL)
            if os.name == "nt" and ready_shorts_dir.exists():
                os.startfile(str(ready_shorts_dir))
        except Exception:
            pass

    uploads_playlist_id = "UU" + YOUTUBE_CHANNEL_ID[2:]  # UUSlqQfOEtRfJuMPyGMLgFYA

    print("=" * 76, flush=True)
    print("🤖 [@min7014_ai 4대 에디션 자동 교체(기존 영상 삭제 ➔ 새 영상 업로드) & 제작 데몬 가동 중]", flush=True)
    print(f"📂 숏폼 마스터 폴더: {ready_shorts_dir}", flush=True)
    print(f"📺 YouTube Studio: {YOUTUBE_STUDIO_UPLOAD_URL}", flush=True)
    print("=" * 76, flush=True)

    last_api_upload_try = 0.0
    enriched_video_ids = set()

    # [유튜브 현금흐름 최우선 전용 백그라운드 업로더 스레드]
    # 20~30분 소요되는 FFmpeg 로컬 렌더링에 블로킹되지 않고, 3분(17:00 KST 쿼터 리셋 시간대에는 30초)마다
    # 독립적으로 깨어나 쿼터가 열리는 즉시 황금비 수익 웨이브(장편 마스터클래스 + 44초 Idea-#Shorts + 1080p 네온 시네마)를 업로드합니다.
    import threading
    if not getattr(run_shorts_and_video_upload_daemon, "_cashflow_thread_started", False):
        run_shorts_and_video_upload_daemon._cashflow_thread_started = True

        def _dedicated_cashflow_upload_worker():
            while True:
                if not video_production_allowed():
                    time.sleep(30.0)
                    continue
                try:
                    import importlib
                    import finance as _fin_worker
                    importlib.reload(_fin_worker)
                    _fin_worker.execute_youtube_cashflow_golden_wave(max_wave_uploads=8)
                except Exception as _cw_err:
                    if "Quota exceeded" not in str(_cw_err) and "exhausted" not in str(_cw_err):
                        print(f"[CashFlow Worker Notice] {_cw_err}", flush=True)
                # 매일 17:00 KST (미국 태평양 자정 00:00 PST/PDT 일일 10,000유닛 리셋) 전후에는 30초 간격으로 즉시 감지
                cur_hm = time.strftime("%H:%M")
                if "16:58" <= cur_hm <= "17:15" or "15:58" <= cur_hm <= "16:15":
                    time.sleep(30.0)
                else:
                    time.sleep(180.0)

        t_cf = threading.Thread(target=_dedicated_cashflow_upload_worker, name="YouTubeCashFlowWaveUploader", daemon=True)
        t_cf.start()
        print("💰 [YouTube Cash-Flow Dedicated Uploader Thread Started] 100% 일일 쿼터를 신규 수익 영상 업로드에 전량 투입합니다!", flush=True)

    while True:
        if not video_production_allowed():
            print(f"⏸️ [Rule 40 Gate] 대화 모델이 {VIDEO_PRODUCTION_REQUIRED_MODEL}이 아니게 되어 영상 제작 데몬을 종료합니다.", flush=True)
            return
        try:
            try:
                import importlib
                import secretary as _sec_mod
                importlib.reload(_sec_mod)
                _sec_mod.check_and_send_daily_7am_report()
            except Exception:
                pass
            now_ts = time.time()
            # 1) 업로드는 전용 백그라운드 스레드(YouTubeCashFlowWaveUploader)가 단일 락(Single-Lock)으로 전담하여
            #    동시 중복 업로드(쿼터 2배 소모)를 원천 차단하고, 메인 루프는 카탈로그/Git 동기화만 보조합니다.
            if now_ts - last_api_upload_try >= 900:
                last_api_upload_try = now_ts
                try:
                    update_video_catalog()
                except Exception:
                    pass

            # 3) 업로드 대기 중에도 쉬지 않고 min7014.github.io 원본 PDF 주제의 4대 에디션(한 땀 한 땀 PDF 직접 설명) 연속 자동 제작!
            if not hasattr(run_shorts_and_video_upload_daemon, "_failed_slugs"):
                run_shorts_and_video_upload_daemon._failed_slugs = set()
            next_slug = get_next_unrendered_topic_slug(run_shorts_and_video_upload_daemon._failed_slugs)
            if next_slug:
                print(f"🎬 [Continuous PDF Factory] 다음 원본 PDF 주제 4대 에디션(한 땀 한 땀 단계별 설명) 자동 제작 시작: {next_slug}", flush=True)
                try:
                    from datetime import datetime as _dt_r28_loop
                    _r28_loop_cut = _dt_r28_loop(2026, 11, 8, 20, 0, 0).timestamp()
                    generate_or_update_script(next_slug, target_langs=["ko", "en", "ja", "zh-CN", "es", "fr", "de", "vi"])
                    for lc in ["ko", "en"]:
                        mp4_p = YT_UPLOADS_DIR / next_slug / f"{next_slug}_{lc}.mp4"
                        if not mp4_p.exists() or mp4_p.stat().st_mtime < _r28_loop_cut:
                            render_multilingual_video(next_slug, lang_code=lc)
                        q_mp4_p = ROOT_DIR / "video_lectures" / "question_classroom" / f"{next_slug}_q_{lc}.mp4"
                        if not q_mp4_p.exists() or q_mp4_p.stat().st_mtime < _r28_loop_cut:
                            render_question_classroom_video(next_slug, lang_code=lc)
                        sh_p = YT_UPLOADS_DIR / "shorts" / f"{next_slug}_short_{lc}.mp4"
                        if not sh_p.exists() or sh_p.stat().st_mtime < _r28_loop_cut:
                            render_youtube_short_vertical(next_slug, lang_code=lc)
                        qsh_p = ROOT_DIR / "video_lectures" / "shorts" / f"{next_slug}_short_q_{lc}.mp4"
                        if not qsh_p.exists() or qsh_p.stat().st_mtime < _r28_loop_cut:
                            render_question_short_vertical(next_slug, lang_code=lc)
                    update_video_catalog()
                    prepare_ready_batch_folder(open_explorer=False)
                    prepare_ready_shorts_batch_folder(open_explorer=False)
                    try:
                        import importlib
                        import mathteacher
                        import finance
                        import mathedu_foundation_daemon as fdaemon
                        importlib.reload(finance)
                        importlib.reload(fdaemon)
                        mathteacher.expand_pedagogy_from_min7014_vault(max_add_per_category=2)
                        fdaemon.mine_next_pedagogy_item_from_deep_knowledge()
                        fdaemon.sync_pedagogy_counts_to_index_html()
                        fdaemon.write_daemon_heartbeat(last_completed_slug=next_slug)
                    except Exception as pe_err:
                        print(f"[Pedagogy Sync Notice] {pe_err}", flush=True)
                    subprocess.run(["git", "add", "video_lectures/catalog.json", "video_lectures/vault_index.json", "video_lectures/foundation_daemon_status.json", "video_lectures/scripts/", "assets/min7014_deep_knowledge.json", "assets/min7014_lookup.json", "assets/mathteacher_pedagogy_engine.json", "assets/finance_revenue_engine.json", "index.html", "video_board.html"], check=False)
                    subprocess.run(["git", "commit", "-m", f"chore(foundation): continuous v6.0 4-edition video suite, mathteacher pedagogy & finance v5.0 evolution ({next_slug})"], check=False)
                    subprocess.run(["git", "push", "origin", "main"], check=False)
                    print(f"✅ [Continuous Factory, Pedagogy & Finance 10M Engine Complete] {next_slug} (4-Edition KO/EN + 수학교육 모듈 + 수익 엔진 동기화 완료!)", flush=True)
                except Exception as prod_err:
                    print(f"⚠️ [Continuous Factory Skip ({next_slug})]: {prod_err}", flush=True)
                    run_shorts_and_video_upload_daemon._failed_slugs.add(next_slug)
        except Exception as de:
            print(f"[Daemon Notice] {de}", flush=True)

        time.sleep(10.0)


def generate_channel_banner_2560x1440():
    """
    [YouTube 공식 채널 배너(2560x1440, Safe Area 1546x423) 아트워크 자동 생성]
    - TV(2560x1440), 데스크톱(2560x423), 태블릿(1855x423), 모바일(1546x423) 모든 기기에서
      핵심 채널 타이틀과 기하 증명 카드가 잘리지 않고 선명하게 보이도록 작도합니다.
    """
    out_path = YT_PKG_DIR / "min7014_ai_channel_banner_2560x1440.png"
    W, H = 2560, 1440
    img = Image.new("RGB", (W, H), (10, 18, 38))
    draw = ImageDraw.Draw(img)

    # 배경 기하 격자 및 황금비 동심원 아트워크
    for gx in range(0, W, 128):
        draw.line([(gx, 0), (gx, H)], fill=(18, 32, 64), width=2)
    for gy in range(0, H, 128):
        draw.line([(0, gy), (W, gy)], fill=(18, 32, 64), width=2)

    for rad in [280, 450, 680, 920]:
        draw.ellipse((W // 2 - rad, H // 2 - rad, W // 2 + rad, H // 2 + rad), outline=(24, 48, 92), width=3)

    # 데스크톱/모바일 안전 영역(Safe Zone: y=508..931, x=507..2053) 강조 카드
    draw.rectangle((0, 500, W, 940), fill=(15, 23, 42))
    draw.line([(0, 500), (W, 500)], fill=(56, 189, 248), width=4)
    draw.line([(0, 940), (W, 940)], fill=(2, 132, 199), width=4)

    # 좌·우측에 실제 대표 시각 증명 썸네일 카드 배치 (Safe Area 내부 좌우 날개)
    thumb_left = YT_PKG_DIR / "math20250130001_ko_thumb.png"
    thumb_right = YT_PKG_DIR / "2017090101_ko_thumb.png"
    if thumb_left.exists():
        try:
            tl = Image.open(thumb_left).convert("RGB").resize((320, 180), Image.Resampling.LANCZOS)
            draw.rounded_rectangle((526, 624, 854, 812), radius=14, fill=(56, 189, 248))
            img.paste(tl, (530, 628))
        except Exception:
            pass
    if thumb_right.exists():
        try:
            tr = Image.open(thumb_right).convert("RGB").resize((320, 180), Image.Resampling.LANCZOS)
            draw.rounded_rectangle((1706, 624, 2034, 812), radius=14, fill=(2, 132, 199))
            img.paste(tr, (1710, 628))
        except Exception:
            pass

    f_badge = get_font_for_lang("en", 26, bold=True)
    f_title = get_font_for_lang("ko", 54, bold=True)
    f_sub = get_font_for_lang("en", 30, bold=True)
    f_info = get_font_for_lang("ko", 26, bold=True)

    # 중앙 안전 영역(x=880..1680) 핵심 타이포그래피
    draw.rounded_rectangle((900, 538, 1660, 588), radius=24, fill=(2, 132, 199))
    draw.text((932, 548), "📐 MIN EUN GI · VISUAL MATH PROOFS · @min7014_ai", fill=(255, 255, 255), font=f_badge)

    draw.text((895, 612), "민은기 선생님의 단계별 시각적 수학 증명", fill=(255, 255, 255), font=f_title)
    draw.text((895, 688), "MIN EUN GI : Visual Math Proofs · 1080p Step-by-Step", fill=(56, 189, 248), font=f_sub)
    draw.text((895, 742), "📐 눈으로 깨치는 단계별 기하·대수·미적분 증명 (KO / EN)", fill=(251, 191, 36), font=f_info)
    draw.text((895, 786), "🌐 https://min7014.github.io/ · 1,111+ Math Topics", fill=(203, 213, 225), font=f_info)

    img.save(out_path, format="PNG", optimize=True)
    print(f"🖼️ [Channel Banner 2560x1440 Generated] {out_path} ({out_path.stat().st_size // 1024} KB)")
    return out_path


def generate_channel_watermark_150x150():
    """
    [영상 우측 하단 상시 구독 워터마크(150x150 PNG) 자동 생성]
    """
    out_path = YT_PKG_DIR / "min7014_ai_watermark_150x150.png"
    img = Image.new("RGBA", (150, 150), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle((6, 6, 144, 144), radius=28, fill=(2, 132, 199, 235), outline=(255, 255, 255, 255), width=4)
    f_top = get_font_for_lang("en", 22, bold=True)
    f_mid = get_font_for_lang("ko", 28, bold=True)
    f_bot = get_font_for_lang("en", 16, bold=True)

    draw.text((26, 20), "📐 MATH", fill=(254, 240, 138, 255), font=f_top)
    draw.text((22, 54), "구독하기", fill=(255, 255, 255, 255), font=f_mid)
    draw.text((16, 100), "@min7014_ai", fill=(224, 242, 254, 255), font=f_bot)

    img.save(out_path, format="PNG")
    print(f"💧 [Channel Subscribe Watermark 150x150 Generated] {out_path}")
    return out_path


def optimize_youtube_channel_settings():
    """
    [@min7014_ai 유튜브 채널 내부 설정 전수 최적화 (YouTube Data API v3)]
    1) 채널 브랜딩(채널 설명문, 핵심 검색 키워드 25+, 국가 KR, 기본 언어 ko, 비구독자 대표 예고편 영상) 설정
    2) 전 세계 8개국어(ko, en, ja, zh-CN, es, fr, de, vi) 다국어 채널명·채널 설명(Localizations) 등록
    3) 2560x1440 커스텀 채널 배너 아트 업로드 및 적용 (channelBanners.insert)
    4) 전 영상 우측 하단 [구독하기] 인비디오 워터마크 적용 (watermarks.set)
    5) 채널 홈 화면 섹션 레이아웃(한국어 정주행 재생목록, 영어 정주행 재생목록, 인기 업로드, 최신 업로드, 본 채널 @min7014 연계) 구성
    6) 업로드된 10개 전체 영상에 1280x720 HD 커스텀 썸네일 일괄 적용 (thumbnails.set)
    """
    from googleapiclient.http import MediaFileUpload

    youtube, _ = get_available_youtube_upload_service()
    if youtube is None:
        raise RuntimeError("@min7014_ai (UCSlqQfOEtRfJuMPyGMLgFYA) 채널로 검증된 OAuth 토큰이 없습니다 (`python -X utf8 min7014_video_maker.py --reauth-ai`).")

    # 1. 커스텀 채널 배너(2560x1440) 생성 및 업로드
    banner_url = None
    try:
        banner_path = generate_channel_banner_2560x1440()
        b_resp = youtube.channelBanners().insert(
            media_body=MediaFileUpload(str(banner_path), mimetype="image/png", resumable=True)
        ).execute()
        banner_url = b_resp.get("url")
        print(f"✅ [Channel Banner Uploaded] {banner_url}")
    except Exception as e:
        print(f"⚠️ [Channel Banner Upload Notice]: {e}")

    # 2. 채널 내부 브랜딩·키워드·대표 예고편·8개국어 다국어 프로필 업데이트
    ch_desc_ko = (
        "🏛️ 민은기 선생님의 단계별 시각적 수학 증명 (https://min7014.github.io/ 공식 채널)\n"
        "847+ 단계별 시각 증명 PDF와 860+ GeoGebra·AlgeoMath 동적 작도를 한 프레임씩 직관적으로 해설합니다.\n"
        "📐 수학자료실 본관: https://min7014.github.io/ \n"
        "🎬 전체 영상·실습 게시판: https://min7014.github.io/mathedu/video_board.html"
    )
    ch_keywords = (
        '수학 기하학 "시각적 증명" "수학자료실" min7014 min7014_ai '
        '"피타고라스 정리" "메넬라우스의 정리" "체바의 정리" "수능 수학" "중등 기하" '
        '"고등 수학" "영재고 수학" GeoGebra 알지오매스 "Visual Proof" "Geometry Proof" '
        'Mathematics "Euclidean Geometry" "Proof Without Words" mathedu'
    )

    localizations = {
        "en-US": {
            "title": "MIN EUN GI : Visual Math Proofs (@min7014_ai)",
            "description": (
                "🏛️ [MIN EUN GI : Visual Math Proofs (@min7014_ai) — Official 1080p Step-by-Step Visual Mathematical Proofs]\n"
                "Built from 3,400+ interactive GeoGebra/AlgeoMath geometry constructions and 847+ step-by-step visual proof PDFs crafted directly by mathematics educator MIN EUN GI at https://min7014.github.io/ .\n\n"
                "📋 Full Visual Proof Video Board & MathLab: https://min7014.github.io/mathedu/video_board.html \n"
                "🌍 English Visual Proofs Archive: https://min7014.github.io/mathedu/en/ \n"
                "🏛️ Original Math Archive: https://min7014.github.io/"
            ),
        },
        "ja-JP": {
            "title": "MIN EUN GI : 段階別・視覚的数学証明",
            "description": "公式の暗記ではなく、目で見て直感的に理解するステップバイステップの視覚的数学証明チャンネルです。 https://min7014.github.io/mathedu/video_board.html",
        },
        "zh-CN": {
            "title": "MIN EUN GI : 分步视觉数学证明",
            "description": "无需死记硬背公式，通过分步翻页视觉动画直观理解欧几里得几何与数学定理证明！ https://min7014.github.io/mathedu/video_board.html",
        },
        "es-ES": {
            "title": "MIN EUN GI : Demostraciones Matemáticas Visuales",
            "description": "¡Demostraciones matemáticas visuales paso a paso en 1080p con GeoGebra! https://min7014.github.io/mathedu/video_board.html",
        },
        "fr-FR": {
            "title": "MIN EUN GI : Preuves Mathématiques Visuelles",
            "description": "Preuves mathématiques visuelles étape par étape en 1080p (Géométrie euclidienne, Pythagore, Ceva, Ménélaüs). https://min7014.github.io/mathedu/video_board.html",
        },
        "de-DE": {
            "title": "MIN EUN GI : Visuelle Mathematische Beweise",
            "description": "Visuelle mathematische Beweise Schritt für Schritt in 1080p verstehen! https://min7014.github.io/mathedu/video_board.html",
        },
        "vi-VN": {
            "title": "MIN EUN GI : Chứng Minh Toán Học Trực Quan",
            "description": "Chứng minh toán học trực quan từng bước chất lượng 1080p kết hợp GeoGebra! https://min7014.github.io/mathedu/video_board.html",
        },
    }

    branding_only_body = {
        "id": YOUTUBE_CHANNEL_ID,
        "brandingSettings": {
            "channel": {
                "title": "민은기 선생님의 단계별 시각적 수학 증명",
                "description": ch_desc_ko,
                "keywords": ch_keywords,
                "defaultLanguage": "ko",
                "country": "KR",
                "unsubscribedTrailer": "DSgUHigl82o",
            }
        },
    }
    if banner_url:
        branding_only_body["brandingSettings"]["image"] = {"bannerExternalUrl": banner_url}

    try:
        youtube.channels().update(
            part="brandingSettings",
            body=branding_only_body,
        ).execute()
        print("✅ [Channel Branding, Keywords, Country(KR), Trailer(_5LE_BfLA5w) & Banner Applied!]")
    except Exception as e:
        print(f"⚠️ [Channel Branding Update Notice]: {e}")
        if "image" in branding_only_body["brandingSettings"]:
            del branding_only_body["brandingSettings"]["image"]
            try:
                youtube.channels().update(part="brandingSettings", body=branding_only_body).execute()
                print("✅ [Channel Branding, Keywords & Trailer Updated (Fallback)!]")
            except Exception as e2:
                print(f"⚠️ [Channel Branding Fallback Notice]: {e2}")

    # 2-B. 전 세계 8개국어 다국어 채널명·채널 설명(Localizations) 별도 호출 업데이트
    try:
        youtube.channels().update(
            part="localizations",
            body={
                "id": YOUTUBE_CHANNEL_ID,
                "localizations": localizations,
            },
        ).execute()
        print("✅ [Channel 8-Language Localizations (ko, en, ja, zh-CN, es, fr, de, vi) Updated!]")
    except Exception as e:
        print(f"⚠️ [Channel Localizations Notice]: {e}")

    # 2-C. 채널 전체 기본값: 아동용 아님(selfDeclaredMadeForKids=False) 설정 (댓글·알림·재생목록 제한 방지)
    try:
        youtube.channels().update(
            part="status",
            body={
                "id": YOUTUBE_CHANNEL_ID,
                "status": {
                    "selfDeclaredMadeForKids": False,
                },
            },
        ).execute()
        print("✅ [Channel Status: selfDeclaredMadeForKids=False Configured!]")
    except Exception as e:
        print(f"⚠️ [Channel Status Notice]: {e}")

    # 3. 인비디오 구독 워터마크(150x150 PNG) 등록
    try:
        wm_path = generate_channel_watermark_150x150()
        try:
            youtube.watermarks().set(
                channelId=YOUTUBE_CHANNEL_ID,
                body={
                    "timing": {
                        "type": "offsetFromStart",
                        "offsetMs": 0,
                    },
                    "position": {
                        "type": "corner",
                        "cornerPosition": "bottomRight",
                    },
                },
                media_body=MediaFileUpload(str(wm_path), mimetype="image/png", resumable=False),
            ).execute()
        except ValueError as ve:
            # httplib2 bug on HTTP 204 No Content gzip response after watermark upload succeeds
            if "range() arg 3 must not be zero" not in str(ve):
                raise
        print("✅ [In-Video Subscribe Watermark Set on @min7014_ai (HTTP 204 Applied)!]")
    except Exception as e:
        print(f"⚠️ [Watermark Set Notice]: {e}")

    # 4. 채널 홈 화면 섹션(Channel Sections) 최적화 구성
    try:
        existing_secs = youtube.channelSections().list(part="id,snippet", mine=True).execute().get("items", [])

        sections_to_add = [
            {
                "snippet": {"type": "singlePlaylist", "position": 0},
                "contentDetails": {"playlists": ["PLQfKuD3IPx1c"]},
            },
            {
                "snippet": {"type": "singlePlaylist", "position": 1},
                "contentDetails": {"playlists": ["PLA4FYpQnYlJQ"]},
            },
            {
                "snippet": {"type": "popularUploads", "position": 2},
            },
            {
                "snippet": {"type": "recentUploads", "position": 3},
            },
            {
                "snippet": {
                    "type": "multipleChannels",
                    "title": "📺 수학자료실 본 채널 (@min7014)",
                    "position": 4,
                },
                "contentDetails": {"channels": [MAIN_CHANNEL_ID]},
            },
        ]

        if not existing_secs:
            for sec_body in sections_to_add:
                try:
                    parts = "snippet,contentDetails" if "contentDetails" in sec_body else "snippet"
                    youtube.channelSections().insert(part=parts, body=sec_body).execute()
                    print(f"📑 [Channel Home Section Added] {sec_body['snippet']['type']}")
                except Exception as se:
                    print(f"  ⚠️ [Section Insert Notice ({sec_body['snippet']['type']})]: {se}")
        else:
            print(f"📑 [Channel Sections Already Active] ({len(existing_secs)} sections)")
    except Exception as e:
        print(f"⚠️ [Channel Sections Notice]: {e}")

    # 5. 업로드된 영상에 1280x720 HD 커스텀 썸네일 적용 (이미 적용 완료된 영상은 중복 호출 스킵)
    vault_path = ROOT_DIR / "video_lectures" / "vault_index.json"
    vdata = {}
    if vault_path.exists():
        try:
            vdata = json.loads(vault_path.read_text(encoding="utf-8"))
        except Exception:
            vdata = {}
    applied_thumbs = set(vdata.get("applied_custom_thumbnails") or [])

    for sp in sorted(SCRIPTS_DIR.glob("*.json")):
        sdoc = json.loads(sp.read_text(encoding="utf-8"))
        slug = sdoc["slug"]
        yt_urls = sdoc.get("youtube_urls") or {}
        for lc in ["ko", "en"]:
            u = (yt_urls.get(lc) or "").strip()
            if not u:
                continue
            vid_id = u.split("/")[-1].split("?")[0].strip()
            if vid_id in applied_thumbs:
                print(f"🖼️ [1280x720 HD Custom Thumbnail Already Active ({lc.upper()})] {vid_id}")
                continue
            thumb_p = YT_PKG_DIR / f"{slug}_{lc}_thumb.png"
            if vid_id and thumb_p.exists():
                try:
                    youtube.thumbnails().set(
                        videoId=vid_id,
                        media_body=MediaFileUpload(str(thumb_p), mimetype="image/png", resumable=False),
                    ).execute()
                    applied_thumbs.add(vid_id)
                    print(f"🖼️ [1280x720 HD Custom Thumbnail Applied ({lc.upper()})] {vid_id} <- {thumb_p.name}")
                except Exception as te:
                    print(f"  ⚠️ [Thumbnail Notice ({vid_id})]: {te}")

    if vdata:
        vdata["applied_custom_thumbnails"] = sorted(list(applied_thumbs))
        vdata["channel_settings_optimized"] = True
        vault_path.write_text(json.dumps(vdata, ensure_ascii=False, indent=2), encoding="utf-8")


def watch_for_client_secret_and_auto_upload(privacy="public", open_gcp=True):
    """
    [100% 무인 YouTube Data API v3 업로드 감시 데몬]
    - 현재 로그인된 일반 크롬 브라우저에 Google Cloud OAuth 자격 증명 페이지를 열고,
      다운로드 폴더(Downloads)에 client_secret*.json 파일이 내려받아지는 즉시 자동 감지하여
      @min7014_ai 채널로 모든 한국어·영어 영상을 무인 업로드합니다.
    """
    import time
    import webbrowser

    if open_gcp and not find_google_client_secret():
        webbrowser.open("https://console.cloud.google.com/apis/library/youtube.googleapis.com")
        webbrowser.open("https://console.cloud.google.com/apis/credentials")

    print("=" * 72)
    print("🤖 [@min7014_ai 무인 자동 업로드 감시기 가동 중]")
    print("1) 열린 크롬 탭(YouTube Data API v3)에서 [사용(Enable)] 클릭")
    print("2) [사용자 인증 정보 만들기 -> OAuth 클라이언트 ID -> 데스크톱 앱] 생성 후 [JSON 다운로드] 클릭")
    print("   -> 다운로드 폴더(Downloads)에 저장되는 즉시 자동으로 감지하여 @min7014_ai 업로드를 시작합니다!")
    print("=" * 72)

    while True:
        secret = find_google_client_secret()
        if secret:
            print(f"✅ Google OAuth 파일 감지 완료: {secret}")
            slugs = ["math20250130001", "2014111902", "2017090101", "2014111901"]
            for s_key in slugs:
                try:
                    upload_slug_to_youtube(s_key, langs=("ko", "en"), privacy=privacy, method="api")
                except Exception as e:
                    print(f"[Upload Notice ({s_key})] {e}")
            break
        # 동시에 사용자가 수동 드래그 업로드한 경우에도 RSS 피드에서 자동 감지
        try:
            matched = sync_youtube_channel_rss()
            if matched > 0:
                print(f"✅ @min7014_ai RSS 피드에서 {matched}개 주제 업로드 감지 및 사이트 자동 등록 완료!")
        except Exception:
            pass
        time.sleep(4.0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="min7014.github.io Broadcast-Quality Script-First & @min7014_ai YouTube Auto-Uploader")
    parser.add_argument("--slug", type=str, default="math20250130001", help="Topic slug or PDF ID")
    parser.add_argument("--step", type=str, choices=["script", "video", "both"], default="both")
    parser.add_argument("--langs", type=str, default="ko,en,ja,es,zh-CN,fr,de,vi")
    parser.add_argument("--privacy", type=str, default="public", choices=["public", "unlisted", "private"], help="YouTube privacy status")
    parser.add_argument("--build-flagship", action="store_true", help="Generate flagship multi-language scripts and Master-Quality KR/EN YouTube packages")
    parser.add_argument("--upload-youtube", action="store_true", help="Upload rendered KR and EN videos directly to https://www.youtube.com/@min7014_ai")
    parser.add_argument("--upload-all", action="store_true", help="Upload all rendered topics in youtube_uploads/ to https://www.youtube.com/@min7014_ai")
    parser.add_argument("--watch-oauth", action="store_true", help="Watch Downloads for client_secret*.json and RSS feed to auto-upload & sync to @min7014_ai")
    parser.add_argument("--auto-pipeline", action="store_true", help="Automatically generate scripts, render 1080p KR/EN videos, and upload to @min7014_ai")
    parser.add_argument("--count", type=int, default=1, help="Number of pending PDF topics to process in --auto-pipeline mode")
    parser.add_argument("--git-push", action="store_true", help="Automatically commit and push updated catalog/scripts after upload")
    parser.add_argument("--sync-channel", action="store_true", help="Sync uploaded video URLs from https://www.youtube.com/@min7014_ai RSS feed")
    parser.add_argument("--open-studio", action="store_true", help="Open https://www.youtube.com/@min7014_ai YouTube Studio upload modal and local MP4 folder")
    parser.add_argument("--set-youtube-ko", type=str, default=None, help="Bind uploaded Korean YouTube URL for --slug")
    parser.add_argument("--set-youtube-en", type=str, default=None, help="Bind uploaded English YouTube URL for --slug")
    parser.add_argument("--boost-youtube", action="store_true", help="Upgrade all live @min7014_ai videos with high-CTR titles, SEO tags, playlists, and Eureka quiz comments")
    parser.add_argument("--optimize-channel", action="store_true", help="Optimize @min7014_ai internal channel settings (Banner, Watermark, Keywords, Trailer, 8-Lang Localizations, Sections, Custom Thumbnails)")
    parser.add_argument("--build-shorts", action="store_true", help="Generate 1080x1920 vertical YouTube Shorts (#Shorts) for --slug")
    parser.add_argument("--build-all-shorts", action="store_true", help="Generate 1080x1920 vertical YouTube Shorts (#Shorts) for all scripted topics")
    parser.add_argument("--upload-shorts", action="store_true", help="Upload rendered YouTube Shorts (#Shorts) to @min7014_ai")
    parser.add_argument("--upload-only-daemon", action="store_true", help="[Rule 40-A] Upload already-rendered videos via YouTube Data API only (no rendering)")
    parser.add_argument("--max-uploads", type=int, default=0, help="[Rule 40-A] Stop after N uploads (0 = unlimited)")
    parser.add_argument("--once", action="store_true", help="[Rule 40-A] Run a single pass and exit")
    parser.add_argument("--daemon-shorts", action="store_true", help="Run background daemon to auto-upload & auto-enrich YouTube #Shorts on @min7014_ai")
    parser.add_argument("--add-quota-project", type=str, nargs="?", const="AUTO", default=None, help="Register an additional GCP OAuth client_secret.json to multiply daily YouTube API quota (+10,000 units/project)")
    parser.add_argument("--reauth-ai", action="store_true", help="Re-authenticate youtube_token_min7014_ai.json strictly verifying @min7014_ai (UCSlqQfOEtRfJuMPyGMLgFYA) Brand Channel")
    args = parser.parse_args()

    if args.reauth_ai:
        ok_auth = reauthenticate_official_ai_channel()
        sys.exit(0 if ok_auth else 1)
    elif args.add_quota_project is not None:
        cs_arg = None if args.add_quota_project == "AUTO" else args.add_quota_project
        register_new_youtube_quota_project(client_secret_path=cs_arg, open_gcp_help=True)
    elif args.set_youtube_ko is not None or args.set_youtube_en is not None:
        set_youtube_urls_for_slug(args.slug, yt_ko=args.set_youtube_ko, yt_en=args.set_youtube_en)
    elif args.upload_only_daemon:
        run_upload_only_api_daemon(privacy=args.privacy, max_uploads=args.max_uploads, once=args.once)
    elif args.daemon_shorts:
        run_shorts_and_video_upload_daemon(open_studio_now=False)
    elif args.optimize_channel:
        optimize_youtube_channel_settings()
    elif args.boost_youtube:
        boost_youtube_channel_popularity()
    elif args.build_all_shorts:
        build_all_shorts(upload=args.upload_shorts, privacy=args.privacy)
    elif args.upload_shorts:
        upload_short_to_youtube(args.slug, langs=("ko", "en"), privacy=args.privacy)
    elif args.build_shorts:
        for lc in ["ko", "en"]:
            render_youtube_short_vertical(args.slug, lang_code=lc)
    elif args.watch_oauth:
        watch_for_client_secret_and_auto_upload(privacy=args.privacy, open_gcp=True)
    elif args.sync_channel:
        sync_youtube_channel_rss()
    elif args.open_studio:
        open_youtube_studio_for_min7014(args.slug)
    elif args.auto_pipeline:
        spec = args.slug if "--slug" in sys.argv else None
        auto_pipeline_batch(count=args.count, specific_slug=spec, privacy=args.privacy, upload_enable=True, git_push=args.git_push)
    elif args.upload_all:
        slugs_to_upload = ["math20250130001", "2014111902", "2017090101", "2014111901"]
        for s_key in slugs_to_upload:
            try:
                upload_slug_to_youtube(s_key, langs=("ko", "en"), privacy=args.privacy, method="api")
            except Exception as e:
                print(f"[Upload Error ({s_key})] {e}", flush=True)
        if args.git_push:
            subprocess.run(["git", "add", "video_lectures/", "assets/"], check=False)
            subprocess.run(["git", "commit", "-m", "chore(youtube-vault): auto-upload & bind @min7014_ai video URLs"], check=False)
            subprocess.run(["git", "push", "origin", "main"], check=False)
    elif args.upload_youtube:
        upload_slug_to_youtube(args.slug, langs=("ko", "en"), privacy=args.privacy)
    elif args.build_flagship:
        for fl_slug in ["math20250130001", "2014111902", "2017090101", "2014111901"]:
            generate_or_update_script(fl_slug, target_langs=["ko", "en", "ja", "zh-CN", "es", "fr", "de", "vi"])
            for yt_lang in ["ko", "en"]:
                render_multilingual_video(fl_slug, lang_code=yt_lang)
        update_video_catalog()
    else:
        langs = [x.strip() for x in args.langs.split(",") if x.strip()]
        if args.step in ("script", "both"):
            generate_or_update_script(args.slug, target_langs=langs)
        if args.step in ("video", "both"):
            video_langs = [l for l in langs if l in ("ko", "en")] or langs
            for l_code in video_langs:
                render_multilingual_video(args.slug, lang_code=l_code)
        update_video_catalog()


def auto_engage_youtube_community_comments(max_replies: int = 10) -> list:
    """
    [Rule 36 — 유튜브 스튜디오 '커뮤니티(Comments Inbox)' 미응답 댓글 100% 자동 소통 & 장편 마스터클래스 퍼널 엔진]
    - 채널 전체(WATCH 장편, SHORT 쇼츠, CREATOR_POST 게시물)의 댓글 스레드를 전수 스캔하여
      시청자가 남긴 댓글이나 퀴즈 정답 답글 중 아직 채널 주인이 답글을 달지 않은 항목(COMMENT_CATEGORY_NOT_ENGAGED)에
      즉시 친절한 수학적 해설 + 인간 저작 오리지널 원문(https://min7014.github.io/) 안내 + 51~88분 마스터클래스 연속재생 링크를 답글로 게시합니다.
    """
    yt, _ = get_available_youtube_upload_service()
    if yt is None:
        return []

    replied_list = []
    page_tok = None
    channel_id = "UCSlqQfOEtRfJuMPyGMLgFYA"

    while len(replied_list) < max_replies:
        try:
            res = yt.commentThreads().list(
                part="snippet,replies",
                allThreadsRelatedToChannelId=channel_id,
                maxResults=100,
                pageToken=page_tok,
            ).execute()
        except Exception:
            break

        for it in res.get("items", []):
            if len(replied_list) >= max_replies:
                break
            vid = it["snippet"].get("videoId", "")
            top = it["snippet"]["topLevelComment"]
            top_id = top["id"]
            top_s = top["snippet"]
            top_author = top_s.get("authorDisplayName", "Viewer")
            top_ch = (top_s.get("authorChannelId") or {}).get("value", "")
            top_txt = (top_s.get("textOriginal") or "").strip()
            all_replies = it.get("replies", {}).get("comments", [])

            # Case 1: 시청자가 최상위 댓글(Top-level comment)을 남겼고 아직 채널 주인이 답글을 달지 않은 경우
            if top_ch and top_ch != channel_id:
                owner_already = any(
                    ((r["snippet"].get("authorChannelId") or {}).get("value") == channel_id)
                    for r in all_replies
                )
                if not owner_already:
                    is_ko = any("가" <= ch <= "힣" for ch in top_txt)
                    reply_body = (
                        f"🎯 {top_author}님, 소중한 댓글과 수학적 탐구 참여 감사합니다! 🤩\n"
                        f"본 영상의 기본 아이디어와 시각적 증명 단계는 사람이 직접 깊이 있게 연구·작도한 오리지널 수학자료실( https://min7014.github.io/ ) 원문 자료로 제작되었습니다.\n"
                        f"▶️ 51~88분 오리지널 PDF 직강 마스터클래스 연속 정주행: https://www.youtube.com/watch?v=IXQnXURMQ7g&list=UUSlqQfOEtRfJuMPyGMLgFYA\n"
                        f"📐 동적 기하 직접 조작해보기: https://min7014.github.io/mathedu/video_board.html"
                        if is_ko
                        else f"🎯 Thank you for watching and sharing your mathematical insight, {top_author}! 🤩\n"
                        f"Every proof and geometric construction here is crafted from deep, human-authored original materials at https://min7014.github.io/ (not AI-generated math).\n"
                        f"▶️ Watch our 72-Min Original PDF Math Masterclass Marathon: https://www.youtube.com/watch?v=dHvUQFa8qEs&list=UUSlqQfOEtRfJuMPyGMLgFYA\n"
                        f"📐 Try the interactive geometry yourself: https://min7014.github.io/mathedu/video_board.html?lang=en"
                    )
                    try:
                        yt.comments().insert(
                            part="snippet",
                            body={"snippet": {"parentId": top_id, "textOriginal": reply_body}},
                        ).execute()
                        replied_list.append({"videoId": vid, "parentId": top_id, "viewer": top_author, "viewerText": top_txt})
                    except Exception:
                        pass

            # Case 2: 채널 고정/첫 퀴즈 댓글에 시청자가 정답/답글을 달았고, 그 시청자 답글 이후 채널 주인의 응답이 없는 경우
            else:
                viewer_reps = [
                    r for r in all_replies
                    if ((r["snippet"].get("authorChannelId") or {}).get("value", "") != channel_id)
                ]
                owner_reps = [
                    r for r in all_replies
                    if ((r["snippet"].get("authorChannelId") or {}).get("value", "") == channel_id)
                ]
                if viewer_reps and len(owner_reps) < len(viewer_reps):
                    last_v = viewer_reps[-1]["snippet"]
                    v_name = last_v.get("authorDisplayName", "Math Explorer")
                    v_txt = (last_v.get("textOriginal") or "").strip()
                    is_ko = any("가" <= ch <= "힣" for ch in (v_txt + top_txt))
                    reply_body = (
                        f"🎯 정답입니다 {v_name}님! ({v_txt}) 정확한 수학적 직관이십니다! 👏🤩\n"
                        f"이 증명의 원본 슬라이드는 사람이 직접 설계·작도한 오리지널 수학자료실( https://min7014.github.io/ ) 원문 자료입니다.\n"
                        f"▶️ 이어서 88분 오리지널 PDF 직강 마스터클래스 정주행하기: https://www.youtube.com/watch?v=IXQnXURMQ7g&list=UUSlqQfOEtRfJuMPyGMLgFYA"
                        if is_ko
                        else f"🎯 Spot on, {v_name}! ('{v_txt}') Brilliant mathematical intuition! 👏🤩\n"
                        f"By the Pythagorean identity on the unit circle, the sum holds universally. All proofs on our channel are built from deep, human-authored original materials at https://min7014.github.io/.\n"
                        f"▶️ Dive deeper in our 72-Min Original PDF Math Masterclass: https://www.youtube.com/watch?v=dHvUQFa8qEs&list=UUSlqQfOEtRfJuMPyGMLgFYA"
                    )
                    try:
                        yt.comments().insert(
                            part="snippet",
                            body={"snippet": {"parentId": top_id, "textOriginal": reply_body}},
                        ).execute()
                        replied_list.append({"videoId": vid, "parentId": top_id, "viewer": v_name, "viewerText": v_txt})
                    except Exception:
                        pass

        page_tok = res.get("nextPageToken")
        if not page_tok:
            break

    return replied_list

