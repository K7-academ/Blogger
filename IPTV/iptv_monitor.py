#!/usr/bin/env python3
"""
Щоденний моніторинг IPTV-каналів на основі репозиторію https://github.com/iptv-org/iptv/tree/master/streams
та автоматична заміна неробочих HLS-посилань на сторінках Blogger (API v3).

Особливості:
- Глибока перевірка HLS-потоків: master .m3u8 -> variant .m3u8 -> реальний відеосегмент (.ts/.m4s).
- Відсіювання DRM (SAMPLE-AES), прострочених заглушок (stub_, /stubs/, authnoaccess, subscrabe, VOD-заглушок),
  непідтримуваних протоколів (srt://, rtmp://) та несумісних із Chromium MSE аудіодоріжок (MP2).
- Перевірка CORS-заголовків (Access-Control-Allow-Origin) для прямих HTTPS-потоків.
- Автоматичне проксіювання через Cloudflare Worker (з перетворенням числових IP у sslip.io
  для уникнення помилки Cloudflare Error 1003 та передачею User-Agent із #EXTVLCOPT).
- Безпечне оновлення атрибута data-url у статичних сторінках Blogger через Blogger API v3 (pages.patch).
"""

import argparse
import html
import json
import os
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urljoin

import requests
from bs4 import BeautifulSoup

# Забезпечуємо коректне виведення UTF-8 у Windows/Linux консолях
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

STUB_PATTERNS = (
    "stub_",
    "/stubs/",
    "nedostupen",
    "subscrabe",
    "authnoaccess",
    "noaccess",
    "expired",
)

DRM_PATTERNS = (
    "SAMPLE-AES",
    'KEYFORMAT="urn:uuid:',
    "METHOD=SAMPLE-AES-CTR",
)

DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def fold_latin_diacritics(text: str) -> str:
    """Зводить латинські літери з діакритикою (Ó, č, ü, ñ) до базових ASCII, не змінюючи кирилицю (ї, й, є, ґ)."""
    out = []
    for ch in text:
        code = ord(ch)
        if code < 0x0250 or (0x1E00 <= code <= 0x1EFF):
            decomp = unicodedata.normalize("NFKD", ch)
            out.append("".join(c for c in decomp if not unicodedata.combining(c)))
        else:
            out.append(ch)
    return "".join(out)


GENERIC_SINGLE_WORDS = {
    "music",
    "sport",
    "sports",
    "news",
    "live",
    "hits",
    "rock",
    "dance",
    "radio",
    "channel",
    "video",
    "stream",
    "plus",
    "extra",
    "extras",
}


def normalize_key(text: str) -> str:
    """Нормалізує назву каналу для точного та безпечного порівняння."""
    cleaned = fold_latin_diacritics(text or "")
    cleaned = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", cleaned)
    cleaned = re.sub(r"\b(hd|sd|fhd|uhd|4k|1080p|720p|576p|480p|360p|tv)\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[^a-zA-Z0-9а-яА-ЯіІїЇєЄґҐ+]+", " ", cleaned)
    return " ".join(cleaned.lower().split())


def ip_to_sslip(url: str) -> str:
    """Перетворює числовий IPv4-хост у sslip.io для обходу Cloudflare Workers Error 1003."""
    m = re.match(r"^(https?://)(\d+)\.(\d+)\.(\d+)\.(\d+)(.*)$", url)
    if m:
        return f"{m.group(1)}{m.group(2)}-{m.group(3)}-{m.group(4)}-{m.group(5)}.sslip.io{m.group(6)}"
    return url


def is_raw_ip_url(url: str) -> bool:
    return bool(re.match(r"^https?://\d+\.\d+\.\d+\.\d+", url))


def parse_mpegts_audio_is_mp2_only(buf: bytes) -> bool:
    """
    Перевіряє PMT-таблицю MPEG-TS сегмента: повертає True, якщо аудіодоріжка
    має виключно несумісний із Chromium MSE кодек MPEG-1/2 Audio (0x03/0x04) без AAC.
    """
    if len(buf) < 188 * 4 or buf[0] != 0x47:
        return False

    pmt_pids = set()

    def get_payload(pkt: bytes) -> Tuple[Optional[bytes], int]:
        afc = (pkt[3] >> 4) & 0x03
        pusi = (pkt[1] >> 6) & 0x01
        idx = 4 + (1 + pkt[4] if afc in (2, 3) else 0)
        if afc == 2 or idx >= 188:
            return None, pusi
        return pkt[idx:], pusi

    for off in range(0, len(buf) - 188, 188):
        pkt = buf[off : off + 188]
        if pkt[0] != 0x47:
            continue
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        if pid == 0:
            pl, pusi = get_payload(pkt)
            if pl and pusi and len(pl) > 1:
                sec = pl[1 + pl[0] :]
                if len(sec) > 8 and sec[0] == 0x00:
                    seclen = ((sec[1] & 0x0F) << 8) | sec[2]
                    pos = 8
                    end = min(3 + seclen - 4, len(sec))
                    while pos + 4 <= end:
                        prog = (sec[pos] << 8) | sec[pos + 1]
                        ppid = ((sec[pos + 2] & 0x1F) << 8) | sec[pos + 3]
                        if prog != 0:
                            pmt_pids.add(ppid)
                        pos += 4
            if pmt_pids:
                break

    if not pmt_pids:
        return False

    has_aac = False
    has_mp2 = False
    for off in range(0, len(buf) - 188, 188):
        pkt = buf[off : off + 188]
        if pkt[0] != 0x47:
            continue
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        if pid in pmt_pids:
            pl, pusi = get_payload(pkt)
            if pl and pusi and len(pl) > 1:
                sec = pl[1 + pl[0] :]
                if len(sec) > 12 and sec[0] == 0x02:
                    seclen = ((sec[1] & 0x0F) << 8) | sec[2]
                    pil = ((sec[10] & 0x0F) << 8) | sec[11]
                    pos = 12 + pil
                    end = min(3 + seclen - 4, len(sec))
                    while pos + 5 <= end:
                        stype = sec[pos]
                        eslen = ((sec[pos + 3] & 0x0F) << 8) | sec[pos + 4]
                        if stype in (0x0F, 0x11):
                            has_aac = True
                        elif stype in (0x03, 0x04):
                            has_mp2 = True
                        pos += 5 + eslen
                    break

    return has_mp2 and not has_aac


def verify_hls_url(
    url: str,
    blog_origin: str,
    timeout: int = 8,
    require_cors: bool = True,
) -> Tuple[bool, str]:
    """
    Виконує повну перевірку HLS-посилання (master -> variant -> 1-й сегмент + перевірка заглушок, DRM, CORS, кодеків).
    Повертає (is_ok, reason).
    """
    if not (url.startswith("http://") or url.startswith("https://")):
        return False, "Непідтримуваний протокол"

    session = requests.Session()
    session.headers.update({"User-Agent": DEFAULT_BROWSER_UA, "Origin": blog_origin})

    try:
        r1 = session.get(url, timeout=timeout, stream=True)
        status1 = r1.status_code
        acao1 = r1.headers.get("Access-Control-Allow-Origin", "")
        raw_chunk = b""
        for part in r1.iter_content(chunk_size=4096):
            raw_chunk += part
            if len(raw_chunk) >= 32768:
                break
        final_u1 = r1.url
        r1.close()

        if status1 != 200:
            return False, f"Master HTTP {status1}"

        if require_cors and acao1 not in ("*", blog_origin):
            return False, f"Немає CORS на master (ACAO='{acao1}')"

        if len(raw_chunk) >= 376 and raw_chunk[0] == 0x47 and raw_chunk[188] == 0x47:
            return False, "Сирий MPEG-TS (не HLS .m3u8)"

        txt1 = raw_chunk.decode("utf-8", errors="replace")
        if "#EXTM3U" not in txt1:
            return False, "Відповідь не містить #EXTM3U"

        low1 = txt1.lower()
        if any(pat in low1 for pat in STUB_PATTERNS):
            return False, "Виявлено відеозаглушку (stub)"
        if "PLAYLIST-TYPE:VOD" in txt1.upper():
            return False, "Статичний VOD-плейлист (не прямий ефір)"
        if any(drm in txt1 for drm in DRM_PATTERNS):
            return False, "Потік захищено DRM"

        entries1 = [x.strip() for x in txt1.splitlines() if x.strip() and not x.startswith("#")]
        if not entries1:
            return False, "Порожній master-плейлист"

        next_url = urljoin(final_u1, entries1[0])

        # Якщо це master-плейлист із варіантами якості — перевіряємо перший variant
        if "#EXT-X-STREAM-INF" in txt1:
            r2 = session.get(next_url, timeout=timeout)
            if r2.status_code != 200 or "#EXTM3U" not in r2.text:
                return False, f"Variant HTTP {r2.status_code}"
            acao2 = r2.headers.get("Access-Control-Allow-Origin", "")
            if require_cors and acao2 not in ("*", blog_origin):
                return False, f"Немає CORS на variant (ACAO='{acao2}')"
            low2 = r2.text.lower()
            if any(pat in low2 for pat in STUB_PATTERNS):
                return False, "Виявлено відеозаглушку у variant"
            if "PLAYLIST-TYPE:VOD" in r2.text.upper():
                return False, "VOD-плейлист у variant"
            if any(drm in r2.text for drm in DRM_PATTERNS):
                return False, "Variant захищено DRM"
            entries2 = [x.strip() for x in r2.text.splitlines() if x.strip() and not x.startswith("#")]
            if not entries2:
                return False, "Порожній variant-плейлист"
            seg_url = urljoin(r2.url, entries2[0])
        else:
            seg_url = next_url

        # Завантажуємо початок першого медіасегмента для перевірки реального відеопотоку
        r3 = session.get(seg_url, timeout=timeout, stream=True)
        status3 = r3.status_code
        acao3 = r3.headers.get("Access-Control-Allow-Origin", "")
        seg_buf = b""
        for part in r3.iter_content(chunk_size=188 * 20):
            seg_buf += part
            if len(seg_buf) >= 188 * 120:
                break
        r3.close()

        if status3 != 200 or len(seg_buf) < 256:
            return False, f"Сегмент HTTP {status3} ({len(seg_buf)} Б)"
        if require_cors and acao3 not in ("*", blog_origin):
            return False, f"Немає CORS на сегменті (ACAO='{acao3}')"

        if parse_mpegts_audio_is_mp2_only(seg_buf):
            return False, "Несумісний із Chromium MSE аудіокодек MP2"

        return True, "OK (HLS + сегмент 200 + CORS)"

    except requests.exceptions.Timeout:
        return False, "Таймаут з'єднання"
    except Exception as exc:
        return False, f"Помилка мережі: {str(exc)[:80]}"


def check_current_stream(url: str, blog_origin: str, timeout: int, retries: int) -> Tuple[bool, str]:
    """Перевіряє поточне посилання каналу з повторами, щоб виключити тимчасові збої."""
    last_reason = ""
    for attempt in range(retries):
        ok, reason = verify_hls_url(url, blog_origin=blog_origin, timeout=timeout, require_cors=True)
        if ok:
            return True, reason
        last_reason = reason
        if attempt < retries - 1:
            time.sleep(1.5)
    return False, last_reason


def build_candidate_browser_urls(
    raw_url: str,
    worker_proxy: str,
    custom_ua: str = "",
    prefer_proxy: bool = False,
) -> List[str]:
    """Формує пріоритетний список URL для відтворення в браузері (прямий HTTPS або через Cloudflare Worker)."""
    if not (raw_url.startswith("http://") or raw_url.startswith("https://")):
        return []

    proxy_base = worker_proxy.rstrip("/") + "/"
    sslip_url = ip_to_sslip(raw_url)
    candidates: List[str] = []

    direct_ok = raw_url.startswith("https://") and not is_raw_ip_url(raw_url) and not custom_ua

    if direct_ok and not prefer_proxy:
        candidates.append(raw_url)

    if custom_ua:
        candidates.append(f"{proxy_base}?ua={quote(custom_ua, safe='')}&url={sslip_url}")

    candidates.append(f"{proxy_base}?url={sslip_url}")

    if not custom_ua:
        candidates.append(f"{proxy_base}?ua={quote('VLC/3.0.18', safe='')}&url={sslip_url}")

    if direct_ok and prefer_proxy:
        candidates.append(raw_url)

    # Видаляємо можливі дублікати зі збереженням порядку
    seen = set()
    ordered = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            ordered.append(c)
    return ordered


def fetch_iptv_org_streams(config: dict) -> Tuple[str, List[dict]]:
    """
    Завантажує актуальні файли з https://github.com/iptv-org/iptv/tree/master/streams.
    Якщо у конфігурації задано ["ALL"], отримує повний список файлів через GitHub Contents API.
    """
    repo = config.get("iptv_org_repo", "iptv-org/iptv")
    branch = config.get("iptv_org_branch", "master")
    streams_files = list(config.get("streams_files", ["ua.m3u"]))
    timeout = int(config.get("request_timeout_sec", 8))

    session = requests.Session()
    headers = {"User-Agent": DEFAULT_BROWSER_UA, "Accept": "application/vnd.github+json"}
    gh_token = os.environ.get("GITHUB_TOKEN")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    session.headers.update(headers)

    # Отримуємо останній SHA коміту директорії streams/
    commit_sha = "unknown"
    try:
        cr = session.get(
            f"https://api.github.com/repos/{repo}/commits",
            params={"path": "streams", "sha": branch, "per_page": 1},
            timeout=timeout,
        )
        if cr.status_code == 200 and cr.json():
            commit_sha = cr.json()[0]["sha"][:10]
    except Exception:
        pass

    if streams_files == ["ALL"]:
        cr2 = session.get(
            f"https://api.github.com/repos/{repo}/contents/streams",
            params={"ref": branch},
            timeout=15,
        )
        cr2.raise_for_status()
        streams_files = [
            item["name"]
            for item in cr2.json()
            if item.get("type") == "file" and item["name"].endswith(".m3u")
        ]

    def load_file(filename: str) -> List[dict]:
        raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/streams/{filename}"
        entries: List[dict] = []
        try:
            r = session.get(raw_url, timeout=15)
            if r.status_code != 200:
                print(f"[WARN] Не вдалося завантажити {filename}: HTTP {r.status_code}")
                return entries
            cur: Optional[dict] = None
            for raw_line in r.text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("#EXTINF:"):
                    tvg_m = re.search(r'tvg-id="([^"]*)"', line)
                    ua_m = re.search(r'http-user-agent="([^"]*)"', line)
                    name = line.split(",")[-1].strip()
                    tvg_full = tvg_m.group(1).strip() if tvg_m else ""
                    tvg_base = tvg_full.split("@")[0].strip() if tvg_full else ""
                    cur = {
                        "file": filename,
                        "name": name,
                        "norm_name": normalize_key(name),
                        "tvg_id": tvg_full,
                        "tvg_base": tvg_base.lower(),
                        "ua": ua_m.group(1).strip() if ua_m else "",
                    }
                elif line.startswith("#EXTVLCOPT:") and cur is not None:
                    opt = line.split(":", 1)[1].strip()
                    if opt.lower().startswith("http-user-agent="):
                        cur["ua"] = opt.split("=", 1)[1].strip()
                elif not line.startswith("#") and cur is not None:
                    cur["url"] = line
                    entries.append(cur)
                    cur = None
        except Exception as exc:
            print(f"[WARN] Помилка завантаження {filename}: {exc}")
        return entries

    all_streams: List[dict] = []
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(streams_files)))) as pool:
        futs = [pool.submit(load_file, fn) for fn in streams_files]
        for fut in as_completed(futs):
            all_streams.extend(fut.result())

    print(
        f"[INFO] Завантажено {len(all_streams)} потоків із {len(streams_files)} файлів "
        f"{repo}/streams (коміт: {commit_sha})"
    )
    return commit_sha, all_streams


def find_replacement_stream(
    channel_label: str,
    channel_cfg: dict,
    current_url: str,
    iptv_streams: List[dict],
    config: dict,
) -> Optional[Tuple[str, str, str]]:
    """
    Шукає робочу заміну для неробочого каналу у завантаженому індексі iptv-org/streams.
    Повертає (new_browser_url, source_file, verified_reason) або None.
    """
    target_tvg_ids = {t.lower().split("@")[0] for t in channel_cfg.get("tvg_ids", [])}
    strict_match = bool(channel_cfg.get("strict_match", False))
    allowed_files = {f.lower() for f in channel_cfg.get("allowed_files", [])}
    target_aliases = {normalize_key(a) for a in channel_cfg.get("aliases", [])}
    if not (strict_match and (target_tvg_ids or target_aliases)):
        target_aliases.add(normalize_key(channel_label))
    target_aliases.discard("")

    matched_candidates: List[Tuple[int, dict]] = []
    seen_raw = set()

    for st in iptv_streams:
        raw_u = st.get("url", "")
        if not (raw_u.startswith("http://") or raw_u.startswith("https://")):
            continue
        if allowed_files and st["file"].lower() not in allowed_files:
            continue
        if raw_u in seen_raw:
            continue

        score = 0
        st_norm = st["norm_name"]
        if st["tvg_base"] and st["tvg_base"] in target_tvg_ids:
            score = 100
        elif st_norm and st_norm in target_aliases:
            score = 80
        elif not strict_match and len(st_norm) >= 6:
            for alias in target_aliases:
                if (
                    len(alias) >= 6
                    and alias not in GENERIC_SINGLE_WORDS
                    and len(st_norm) <= len(alias) + 18
                ):
                    if re.search(rf"(?:^|\s){re.escape(alias)}(?:\s|$)", st_norm):
                        score = 50
                        break

        if score > 0:
            # Невеликий бонус потокам без позначки [Geo-blocked] та HTTPS
            if "[geo-blocked]" not in st["name"].lower():
                score += 5
            if raw_u.startswith("https://"):
                score += 3
            seen_raw.add(raw_u)
            matched_candidates.append((score, st))

    matched_candidates.sort(key=lambda pair: pair[0], reverse=True)

    worker_proxy = config["worker_proxy"]
    blog_origin = config["blog_origin"]
    timeout = int(config.get("request_timeout_sec", 8))
    prefer_proxy = bool(channel_cfg.get("prefer_proxy", False))
    current_norm = unquote(current_url)

    for _score, st in matched_candidates:
        browser_urls = build_candidate_browser_urls(
            raw_url=st["url"],
            worker_proxy=worker_proxy,
            custom_ua=st.get("ua", ""),
            prefer_proxy=prefer_proxy,
        )
        for cand_url in browser_urls:
            if cand_url == current_url or unquote(cand_url) == current_norm:
                continue
            ok, reason = verify_hls_url(cand_url, blog_origin=blog_origin, timeout=timeout, require_cors=True)
            if ok:
                return cand_url, f"{st['file']} ({st['name']})", reason

    return None


def get_blogger_service():
    """Авторизація в Google Blogger API v3 через OAuth2 (token.json або змінна середовища TOKEN_JSON)."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    scopes = ["https://www.googleapis.com/auth/blogger"]
    token_path = Path("token.json")

    if not token_path.exists():
        token_env = os.environ.get("TOKEN_JSON")
        if token_env:
            token_path.write_text(token_env, encoding="utf-8")
        else:
            raise RuntimeError(
                "Не знайдено OAuth2-токен. Встановіть секрет TOKEN_JSON або розмістіть token.json."
            )

    creds = Credentials.from_authorized_user_file(str(token_path), scopes)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("blogger", "v3", credentials=creds)


def replace_button_url_in_html(page_html: str, old_url: str, new_url: str) -> Tuple[str, bool]:
    """
    Точково замінює значення атрибута data-url у вихідному HTML сторінки Blogger,
    не змінюючи решту верстки, CSS та JavaScript.
    """
    old_escaped = html.escape(old_url, quote=True)
    new_escaped = html.escape(new_url, quote=True)

    # Перевіряємо як неекранований (&), так і HTML-екранований (&amp;) варіант атрибута
    for needle in (
        f'data-url="{old_url}"',
        f"data-url='{old_url}'",
        f'data-url="{old_escaped}"',
        f"data-url='{old_escaped}'",
    ):
        if needle in page_html:
            quote_ch = '"' if needle.startswith('data-url="') else "'"
            replacement = f"data-url={quote_ch}{new_escaped}{quote_ch}"
            return page_html.replace(needle, replacement, 1), True

    return page_html, False


def process_page(
    page_cfg: dict,
    config: dict,
    iptv_streams: List[dict],
    service=None,
    dry_run: bool = False,
) -> dict:
    """Перевіряє всі канали сторінки Blogger і замінює неробочі посилання."""
    blog_id = config["blog_id"]
    blog_origin = config["blog_origin"]
    page_id = page_cfg["page_id"]
    page_name = page_cfg["name"]
    selector = page_cfg.get("button_selector", "#channelList button[data-url]")
    timeout = int(config.get("request_timeout_sec", 8))
    retries = int(config.get("retries_before_replace", 2))
    max_workers = int(config.get("max_workers", 10))

    print(f"\n================ Сторінка: {page_name} (ID: {page_id}) ================")

    if service is not None:
        page_obj = service.pages().get(blogId=blog_id, pageId=page_id).execute()
        page_html = page_obj.get("content", "")
    else:
        # У режимі dry-run без TOKEN_JSON завантажуємо публічний HTML сторінки
        pub_url = page_cfg["public_url"]
        r = requests.get(pub_url, headers={"User-Agent": DEFAULT_BROWSER_UA}, timeout=15)
        r.raise_for_status()
        page_html = r.text

    soup = BeautifulSoup(page_html, "html.parser")
    buttons = soup.select(selector)
    print(f"[INFO] Знайдено {len(buttons)} кнопок каналів за селектором '{selector}'")

    channels_to_check = []
    for btn in buttons:
        label = " ".join(btn.get_text(" ", strip=True).split())
        url = (btn.get("data-url") or "").strip()
        if url:
            channels_to_check.append((label, url))

    # Паралельна перевірка всіх поточних каналів сторінки
    status_map: Dict[Tuple[str, str], Tuple[bool, str]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(check_current_stream, url, blog_origin, timeout, retries): (label, url)
            for label, url in channels_to_check
        }
        for fut in as_completed(future_map):
            key = future_map[fut]
            status_map[key] = fut.result()

    updated_html = page_html
    report = {
        "page_name": page_name,
        "page_id": page_id,
        "total_channels": len(channels_to_check),
        "working": [],
        "replaced": [],
        "broken_no_replacement": [],
    }

    channels_cfg = page_cfg.get("channels", {})
    changes_made = 0

    for label, current_url in channels_to_check:
        is_ok, reason = status_map[(label, current_url)]
        if is_ok:
            print(f"  [OK]      {label}")
            report["working"].append({"channel": label, "url": current_url})
            continue

        print(f"  [BROKEN]  {label} -> {reason}")
        ch_cfg = channels_cfg.get(label, {"tvg_ids": [], "aliases": [label], "prefer_proxy": False})
        found = find_replacement_stream(
            channel_label=label,
            channel_cfg=ch_cfg,
            current_url=current_url,
            iptv_streams=iptv_streams,
            config=config,
        )

        if found:
            new_url, src_desc, ver_reason = found
            updated_html, did_replace = replace_button_url_in_html(updated_html, current_url, new_url)
            if did_replace:
                changes_made += 1
                print(f"  [REPLACED] {label} <- {src_desc} | {new_url}")
                report["replaced"].append(
                    {
                        "channel": label,
                        "old_url": current_url,
                        "new_url": new_url,
                        "source": src_desc,
                        "reason_old_failed": reason,
                        "verify": ver_reason,
                    }
                )
            else:
                print(f"  [WARN]    Знайдено заміну для '{label}', але не вдалося точно зіставити data-url в HTML")
                report["broken_no_replacement"].append(
                    {"channel": label, "url": current_url, "reason": f"{reason} (HTML replace miss)"}
                )
        else:
            print(f"  [NO FIX]  Робочої заміни в iptv-org/streams не знайдено для '{label}'")
            report["broken_no_replacement"].append(
                {"channel": label, "url": current_url, "reason": reason}
            )

    if changes_made > 0:
        if dry_run or service is None:
            print(f"[DRY-RUN] Знайдено {changes_made} замін для '{page_name}' (у Blogger не збережено).")
        else:
            service.pages().patch(
                blogId=blog_id,
                pageId=page_id,
                body={"content": updated_html},
            ).execute()
            print(f"[SAVED]   Сторінку '{page_name}' успішно оновлено в Blogger ({changes_made} замін).")
    else:
        print(f"[INFO]    Для сторінки '{page_name}' оновлення не потрібні.")

    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Щоденний моніторинг та автооновлення HLS-посилань каналів Blogger із iptv-org/iptv/streams"
    )
    parser.add_argument("--config", default="channels_config.json", help="Шлях до файлу конфігурації JSON")
    parser.add_argument("--report", default="last_run_report.json", help="Шлях для збереження звіту виконання")
    parser.add_argument("--dry-run", action="store_true", help="Тестовий запуск без запису змін у Blogger")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    config = json.loads(cfg_path.read_text(encoding="utf-8"))

    commit_sha, iptv_streams = fetch_iptv_org_streams(config)

    service = None
    if not args.dry_run:
        service = get_blogger_service()
    else:
        print("[INFO] Запуск у режимі --dry-run (перевірка за публічними сторінками без запису в Blogger).")

    full_report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "iptv_org_streams_commit": commit_sha,
        "streams_indexed": len(iptv_streams),
        "dry_run": args.dry_run,
        "pages": [],
    }

    for page_cfg in config.get("pages", []):
        page_report = process_page(
            page_cfg=page_cfg,
            config=config,
            iptv_streams=iptv_streams,
            service=service,
            dry_run=args.dry_run,
        )
        full_report["pages"].append(page_report)

    Path(args.report).write_text(json.dumps(full_report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[DONE] Звіт збережено у {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
