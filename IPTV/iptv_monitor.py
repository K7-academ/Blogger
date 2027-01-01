#!/usr/bin/env python3
"""
Щоденний моніторинг IPTV-каналів на основі репозиторію https://github.com/iptv-org/iptv/tree/master/streams
та автоматична заміна неробочих HLS-посилань на сторінках Blogger (API v3).

Особливості:
- Глибока перевірка HLS-потоків: master .m3u8 -> variant .m3u8 -> реальний відеосегмент (.ts/.m4s).
- Визначення та ранжування кандидатів за найкращою якістю зображення: роздільна здатність (HLS #EXT-X-STREAM-INF,
  H.264 SPS / MPEG-2 у MPEG-TS та метадані M3U), бітрейт (BANDWIDTH), частота кадрів (FRAME-RATE) і ABR.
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


def extract_metadata_quality(name: str, tvg_id: str = "") -> Tuple[int, int]:
    """
    Витягує заявлену роздільну здатність (height, width) із назви каналу M3U та tvg-id.
    Повертає (0, 0), якщо якість у метаданих не вказано.
    """
    raw_name = name or ""
    raw_tvg = tvg_id or ""

    # 1. Явний формат WxH у назві (наприклад 1920x1080, 1280x720)
    m_wh = re.search(r"(?:^|[^0-9])(\d{3,4})\s*[xX×]\s*(\d{3,4})(?:[^0-9]|$)", raw_name)
    if m_wh:
        w, h = int(m_wh.group(1)), int(m_wh.group(2))
        if 160 <= w <= 7680 and 144 <= h <= 4320:
            return h, w

    # 2. Явна вертикальна роздільна здатність у пікселях: (2160p), (1080p), 1080i, (720p), (576p) тощо
    heights = []
    for m_p in re.finditer(r"(?:^|[^0-9a-zA-Z])(\d{3,4})([pi])(?:\b|[^a-zA-Z0-9])", raw_name, flags=re.IGNORECASE):
        h = int(m_p.group(1))
        if 240 <= h <= 4320:
            heights.append(h)
    if heights:
        return max(heights), 0

    # 3. Стандартизовані текстові позначки якості у назві каналу або суфіксі tvg-id (@HD, @SD, @4K)
    tvg_suffix = raw_tvg.split("@", 1)[1] if "@" in raw_tvg else ""
    combined = f"{raw_name} {tvg_suffix}"

    if re.search(r"(?:^|[^a-zA-Z0-9])8k(?:$|[^a-zA-Z0-9])", combined, flags=re.IGNORECASE):
        return 4320, 0
    if re.search(r"(?:^|[^a-zA-Z0-9])(4k|uhd|ultra\s*hd)(?:$|[^a-zA-Z0-9])", combined, flags=re.IGNORECASE):
        return 2160, 0
    if re.search(r"(?:^|[^a-zA-Z0-9])(fhd|full\s*hd)(?:$|[^a-zA-Z0-9])", combined, flags=re.IGNORECASE):
        return 1080, 0
    if re.search(r"(?:^|[^a-zA-Z0-9])hd(?:$|[^a-zA-Z0-9])", combined, flags=re.IGNORECASE):
        return 720, 0
    if re.search(r"(?:^|[^a-zA-Z0-9])sd(?:$|[^a-zA-Z0-9])", combined, flags=re.IGNORECASE):
        return 480, 0

    return 0, 0


class _BitReader:
    """Побітовий зчитувач для розбору Exp-Golomb полів H.264 SPS (ITU-T H.264)."""

    def __init__(self, data: bytes):
        self.data = data
        self.bit_pos = 0
        self.total_bits = len(data) * 8

    def read_bits(self, count: int) -> int:
        if count == 0:
            return 0
        if self.bit_pos + count > self.total_bits:
            raise ValueError("EOF")
        val = 0
        for _ in range(count):
            byte_idx = self.bit_pos >> 3
            shift = 7 - (self.bit_pos & 7)
            val = (val << 1) | ((self.data[byte_idx] >> shift) & 1)
            self.bit_pos += 1
        return val

    def read_ue(self) -> int:
        zeros = 0
        while self.bit_pos < self.total_bits and self.read_bits(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("Invalid ue")
        if zeros == 0:
            return 0
        return (1 << zeros) - 1 + self.read_bits(zeros)

    def read_se(self) -> int:
        code = self.read_ue()
        return ((code + 1) >> 1) if (code & 1) else -(code >> 1)


def _remove_emulation_prevention(nal_body: bytes) -> bytes:
    """Видаляє emulation prevention bytes (0x00 0x00 0x03 -> 0x00 0x00) із RBSP."""
    out = bytearray()
    i = 0
    n = len(nal_body)
    while i < n:
        if i + 2 < n and nal_body[i] == 0 and nal_body[i + 1] == 0 and nal_body[i + 2] == 3:
            out.append(0)
            out.append(0)
            i += 3
        else:
            out.append(nal_body[i])
            i += 1
    return bytes(out)


def _parse_h264_sps_resolution(sps_rbsp: bytes) -> Tuple[int, int]:
    """Повертає (width, height) із RBSP-даних H.264 Sequence Parameter Set (SPS)."""
    try:
        br = _BitReader(sps_rbsp)
        profile_idc = br.read_bits(8)
        br.read_bits(8)  # constraint_set flags + reserved
        br.read_bits(8)  # level_idc
        br.read_ue()     # seq_parameter_set_id

        chroma_format_idc = 1
        separate_colour_plane_flag = 0

        if profile_idc in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            chroma_format_idc = br.read_ue()
            if chroma_format_idc == 3:
                separate_colour_plane_flag = br.read_bits(1)
            br.read_ue()  # bit_depth_luma_minus8
            br.read_ue()  # bit_depth_chroma_minus8
            br.read_bits(1)  # qpprime_y_zero_transform_bypass_flag
            if br.read_bits(1):  # seq_scaling_matrix_present_flag
                scaling_count = 8 if chroma_format_idc != 3 else 12
                for idx in range(scaling_count):
                    if br.read_bits(1):
                        size = 16 if idx < 6 else 64
                        last_scale = 8
                        next_scale = 8
                        for _ in range(size):
                            if next_scale != 0:
                                delta = br.read_se()
                                next_scale = (last_scale + delta + 256) % 256
                            last_scale = last_scale if next_scale == 0 else next_scale

        br.read_ue()  # log2_max_frame_num_minus4
        pic_order_cnt_type = br.read_ue()
        if pic_order_cnt_type == 0:
            br.read_ue()  # log2_max_pic_order_cnt_lsb_minus4
        elif pic_order_cnt_type == 1:
            br.read_bits(1)
            br.read_se()
            br.read_se()
            cycle_len = br.read_ue()
            for _ in range(cycle_len):
                br.read_se()

        br.read_ue()     # max_num_ref_frames
        br.read_bits(1)  # gaps_in_frame_num_value_allowed_flag
        pic_width_in_mbs_minus1 = br.read_ue()
        pic_height_in_map_units_minus1 = br.read_ue()
        frame_mbs_only_flag = br.read_bits(1)
        if not frame_mbs_only_flag:
            br.read_bits(1)  # mb_adaptive_frame_field_flag
        br.read_bits(1)  # direct_8x8_inference_flag

        crop_left = crop_right = crop_top = crop_bottom = 0
        if br.read_bits(1):  # frame_cropping_flag
            crop_left = br.read_ue()
            crop_right = br.read_ue()
            crop_top = br.read_ue()
            crop_bottom = br.read_ue()

        chroma_array_type = 0 if separate_colour_plane_flag else chroma_format_idc
        if chroma_array_type == 0:
            crop_unit_x = 1
            crop_unit_y = 2 - frame_mbs_only_flag
        elif chroma_array_type == 1:
            crop_unit_x = 2
            crop_unit_y = 2 * (2 - frame_mbs_only_flag)
        elif chroma_array_type == 2:
            crop_unit_x = 2
            crop_unit_y = 2 - frame_mbs_only_flag
        else:
            crop_unit_x = 1
            crop_unit_y = 2 - frame_mbs_only_flag

        width = (pic_width_in_mbs_minus1 + 1) * 16 - (crop_left + crop_right) * crop_unit_x
        height = (2 - frame_mbs_only_flag) * (pic_height_in_map_units_minus1 + 1) * 16 - (
            crop_top + crop_bottom
        ) * crop_unit_y

        if 160 <= width <= 7680 and 120 <= height <= 4320 and 0.5 <= (width / height) <= 3.0:
            return width, height
    except Exception:
        pass
    return 0, 0


def _extract_resolution_from_h264_stream(es_data: bytes) -> Tuple[int, int]:
    """Знаходить SPS NAL unit (type 7) у байтовому потоці Annex-B H.264 і повертає (width, height)."""
    n = len(es_data)
    i = 0
    while i < n - 5:
        idx = es_data.find(b"\x00\x00\x01", i)
        if idx == -1 or idx + 4 >= n:
            break
        nal_start = idx + 3
        nal_type = es_data[nal_start] & 0x1F
        if nal_type == 7:
            next_sc = es_data.find(b"\x00\x00\x01", nal_start + 1)
            nal_end = next_sc if next_sc != -1 else min(n, nal_start + 256)
            if nal_end > nal_start + 1 and es_data[nal_end - 1] == 0:
                nal_end -= 1
            rbsp = _remove_emulation_prevention(es_data[nal_start + 1 : nal_end])
            w, h = _parse_h264_sps_resolution(rbsp)
            if w > 0 and h > 0:
                return w, h
        i = nal_start + 1
    return 0, 0


def _extract_resolution_from_mpeg2_stream(es_data: bytes) -> Tuple[int, int]:
    """Витягує (width, height) із sequence header (00 00 01 B3) потоку MPEG-2 Video."""
    idx = es_data.find(b"\x00\x00\x01\xb3")
    if idx != -1 and idx + 7 <= len(es_data):
        b0, b1, b2 = es_data[idx + 4], es_data[idx + 5], es_data[idx + 6]
        width = (b0 << 4) | (b1 >> 4)
        height = ((b1 & 0x0F) << 8) | b2
        if 160 <= width <= 7680 and 120 <= height <= 4320 and 0.5 <= (width / height) <= 3.0:
            return width, height
    return 0, 0


def inspect_mpegts_segment(buf: bytes) -> dict:
    """
    Аналізує MPEG-TS сегмент:
    - визначає, чи аудіодоріжка має виключно несумісний із Chromium MSE кодек MP2 без AAC;
    - за можливості витягує фактичну роздільну здатність відео (width, height) із H.264 SPS або MPEG-2.
    """
    result = {"mp2_only": False, "width": 0, "height": 0}
    if len(buf) < 188 * 4 or buf[0] != 0x47:
        return result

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
        return result

    has_aac = False
    has_mp2 = False
    h264_pids = set()
    mpeg2_pids = set()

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
                        es_pid = ((sec[pos + 1] & 0x1F) << 8) | sec[pos + 2]
                        eslen = ((sec[pos + 3] & 0x0F) << 8) | sec[pos + 4]
                        if stype in (0x0F, 0x11):
                            has_aac = True
                        elif stype in (0x03, 0x04):
                            has_mp2 = True
                        elif stype == 0x1B:
                            h264_pids.add(es_pid)
                        elif stype in (0x01, 0x02):
                            mpeg2_pids.add(es_pid)
                        pos += 5 + eslen
                    break

    result["mp2_only"] = has_mp2 and not has_aac

    video_pids = h264_pids | mpeg2_pids
    if video_pids:
        pes_buffers: Dict[int, bytearray] = {pid: bytearray() for pid in video_pids}
        for off in range(0, len(buf) - 188, 188):
            pkt = buf[off : off + 188]
            if pkt[0] != 0x47:
                continue
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            if pid not in video_pids:
                continue
            pl, pusi = get_payload(pkt)
            if not pl:
                continue
            if pusi and len(pl) >= 9 and pl[0:3] == b"\x00\x00\x01":
                pes_hdr_len = pl[8]
                data_off = 9 + pes_hdr_len
                if data_off < len(pl):
                    pes_buffers[pid].extend(pl[data_off:])
            else:
                pes_buffers[pid].extend(pl)

        for pid in h264_pids:
            w, h = _extract_resolution_from_h264_stream(bytes(pes_buffers[pid]))
            if w > 0 and h > 0:
                result["width"], result["height"] = w, h
                return result

        for pid in mpeg2_pids:
            w, h = _extract_resolution_from_mpeg2_stream(bytes(pes_buffers[pid]))
            if w > 0 and h > 0:
                result["width"], result["height"] = w, h
                return result

    return result


def parse_mpegts_audio_is_mp2_only(buf: bytes) -> bool:
    """
    Перевіряє PMT-таблицю MPEG-TS сегмента: повертає True, якщо аудіодоріжка
    має виключно несумісний із Chromium MSE кодек MPEG-1/2 Audio (0x03/0x04) без AAC.
    """
    return bool(inspect_mpegts_segment(buf)["mp2_only"])


def parse_hls_stream_variants(master_text: str, base_url: str) -> List[dict]:
    """
    Розбирає всі варіанти якості #EXT-X-STREAM-INF у HLS master-плейлисті
    та сортує їх за спаданням якості зображення (height, width, bandwidth, frame_rate).
    """
    lines = [ln.strip() for ln in master_text.splitlines()]
    variants: List[dict] = []
    pending_attrs: Optional[dict] = None

    for line in lines:
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF:"):
            attr_str = line.split(":", 1)[1]
            attrs = {}
            for k, v in re.findall(r'([A-Z0-9-]+)\s*=\s*("[^"]*"|[^,]*)', attr_str, flags=re.IGNORECASE):
                attrs[k.upper()] = v.strip().strip('"')
            pending_attrs = attrs
            continue
        if line.startswith("#"):
            continue
        if pending_attrs is not None:
            width = 0
            height = 0
            res_str = pending_attrs.get("RESOLUTION", "")
            m_res = re.match(r"^(\d+)[xX](\d+)$", res_str)
            if m_res:
                width, height = int(m_res.group(1)), int(m_res.group(2))

            bw = 0
            for bw_key in ("BANDWIDTH", "AVERAGE-BANDWIDTH"):
                raw_bw = pending_attrs.get(bw_key, "")
                if raw_bw.isdigit():
                    bw = max(bw, int(raw_bw))

            fps = 0.0
            raw_fps = pending_attrs.get("FRAME-RATE", "")
            try:
                if raw_fps:
                    fps = float(raw_fps)
            except ValueError:
                fps = 0.0

            codecs = pending_attrs.get("CODECS", "").lower()
            has_video_codec = any(vc in codecs for vc in ("avc1", "hvc1", "hev1", "vp09", "av01", "mp4v", "dvh1", "dvhe"))
            has_audio_codec = any(ac in codecs for ac in ("mp4a", "ac-3", "ec-3", "opus", "mp3"))
            is_audio_only = (width == 0 and height == 0) and bool(codecs) and has_audio_codec and not has_video_codec

            variants.append(
                {
                    "url": urljoin(base_url, line),
                    "width": width,
                    "height": height,
                    "bandwidth": bw,
                    "frame_rate": fps,
                    "codecs": codecs,
                    "is_audio_only": is_audio_only,
                }
            )
            pending_attrs = None

    video_variants = [v for v in variants if not v["is_audio_only"]]
    chosen = video_variants if video_variants else variants
    chosen.sort(key=lambda v: (v["height"], v["width"], v["bandwidth"], v["frame_rate"]), reverse=True)
    return chosen


def extract_first_extinf_duration(playlist_text: str) -> float:
    """Повертає тривалість (у секундах) першого сегмента #EXTINF у медіаплейлисті."""
    m = re.search(r"#EXTINF:\s*([0-9]+(?:\.[0-9]+)?)", playlist_text)
    if m:
        try:
            dur = float(m.group(1))
            if 0.5 <= dur <= 60.0:
                return dur
        except ValueError:
            pass
    return 0.0


def format_quality_summary(quality: dict) -> str:
    """Формує стислий опис якості відеопотоку для логів та звіту."""
    w = int(quality.get("width", 0) or 0)
    h = int(quality.get("height", 0) or 0)
    bw_kbps = int(quality.get("bandwidth_kbps", 0) or 0)
    fps = float(quality.get("frame_rate", 0.0) or 0.0)
    src = quality.get("quality_source", "unknown")

    parts = []
    if w > 0 and h > 0:
        parts.append(f"{w}x{h}")
    elif h > 0:
        parts.append(f"{h}p")
    if bw_kbps > 0:
        parts.append(f"{bw_kbps} kbps")
    if fps > 0:
        fps_str = f"{fps:.0f}" if abs(fps - round(fps)) < 0.05 else f"{fps:.2f}"
        parts.append(f"{fps_str} fps")
    if not parts:
        return "невизначена"
    return f"{', '.join(parts)} [{src}]"


def verify_hls_url_detailed(
    url: str,
    blog_origin: str,
    timeout: int = 8,
    require_cors: bool = True,
) -> Tuple[bool, str, dict]:
    """
    Виконує повну перевірку HLS-посилання (master -> variant -> 1-й сегмент + перевірка заглушок, DRM, CORS, кодеків)
    та повертає технічні параметри якості відео (width, height, bandwidth, frame_rate, is_abr, quality_source).
    """
    empty_quality = {
        "width": 0,
        "height": 0,
        "bandwidth": 0,
        "frame_rate": 0.0,
        "is_abr": False,
        "quality_source": "unknown",
    }

    if not (url.startswith("http://") or url.startswith("https://")):
        return False, "Непідтримуваний протокол", empty_quality

    session = requests.Session()
    referer = blog_origin.rstrip("/") + "/"
    session.headers.update(
        {
            "User-Agent": DEFAULT_BROWSER_UA,
            "Origin": blog_origin,
            "Referer": referer,
        }
    )

    def _check_response_chain(resp: requests.Response, stage_name: str) -> Optional[str]:
        """Перевіряє всі проміжні редиректи (history) та фінальний URL на CORS і заглушки (stub)."""
        for hop in resp.history:
            hop_url = (hop.url or "").lower()
            loc_url = (hop.headers.get("Location") or "").lower()
            if any(pat in hop_url or pat in loc_url for pat in STUB_PATTERNS):
                return f"Редирект на відеозаглушку ({stage_name})"
            if require_cors:
                hop_acao = hop.headers.get("Access-Control-Allow-Origin", "")
                if hop_acao not in ("*", blog_origin):
                    return f"Немає CORS на редиректі HTTP {hop.status_code} ({stage_name}, ACAO='{hop_acao}')"
        final_low = (resp.url or "").lower()
        if any(pat in final_low for pat in STUB_PATTERNS):
            return f"URL вказує на відеозаглушку ({stage_name})"
        return None

    def _verify_media_segment(seg_url: str, seg_duration: float) -> Tuple[bool, str, dict]:
        if any(pat in seg_url.lower() for pat in STUB_PATTERNS):
            return False, "URL сегмента вказує на відеозаглушку (stub)", {}
        r3 = session.get(seg_url, timeout=timeout, stream=True)
        chain_err3 = _check_response_chain(r3, "сегмент")
        status3 = r3.status_code
        acao3 = r3.headers.get("Access-Control-Allow-Origin", "")
        content_len_hdr = r3.headers.get("Content-Length", "")
        seg_buf = b""
        if not chain_err3 and status3 == 200:
            for part in r3.iter_content(chunk_size=188 * 25):
                seg_buf += part
                if len(seg_buf) >= 188 * 250:
                    break
        r3.close()

        if chain_err3:
            return False, chain_err3, {}
        if status3 != 200 or len(seg_buf) < 256:
            return False, f"Сегмент HTTP {status3} ({len(seg_buf)} Б)", {}
        if require_cors and acao3 not in ("*", blog_origin):
            return False, f"Немає CORS на сегменті (ACAO='{acao3}')", {}

        ts_info = inspect_mpegts_segment(seg_buf)
        if ts_info["mp2_only"]:
            return False, "Несумісний із Chromium MSE аудіокодек MP2", {}

        est_bw = 0
        if content_len_hdr.isdigit() and seg_duration > 0:
            est_bw = int(int(content_len_hdr) * 8 / seg_duration)

        return True, "OK", {
            "ts_width": ts_info["width"],
            "ts_height": ts_info["height"],
            "est_bandwidth": est_bw,
        }

    try:
        r1 = session.get(url, timeout=timeout, stream=True)
        chain_err1 = _check_response_chain(r1, "master")
        status1 = r1.status_code
        acao1 = r1.headers.get("Access-Control-Allow-Origin", "")
        raw_chunk = b""
        if not chain_err1 and status1 == 200:
            for part in r1.iter_content(chunk_size=4096):
                raw_chunk += part
                if len(raw_chunk) >= 65536:
                    break
        final_u1 = r1.url
        r1.close()

        if chain_err1:
            return False, chain_err1, empty_quality
        if status1 != 200:
            return False, f"Master HTTP {status1}", empty_quality

        if require_cors and acao1 not in ("*", blog_origin):
            return False, f"Немає CORS на master (ACAO='{acao1}')", empty_quality

        if len(raw_chunk) >= 376 and raw_chunk[0] == 0x47 and raw_chunk[188] == 0x47:
            return False, "Сирий MPEG-TS (не HLS .m3u8)", empty_quality

        txt1 = raw_chunk.decode("utf-8", errors="replace")
        if "#EXTM3U" not in txt1:
            return False, "Відповідь не містить #EXTM3U", empty_quality

        low1 = txt1.lower()
        if any(pat in low1 for pat in STUB_PATTERNS):
            return False, "Виявлено відеозаглушку (stub)", empty_quality
        if "PLAYLIST-TYPE:VOD" in txt1.upper():
            return False, "Статичний VOD-плейлист (не прямий ефір)", empty_quality
        if any(drm in txt1 for drm in DRM_PATTERNS):
            return False, "Потік захищено DRM", empty_quality

        entries1 = [x.strip() for x in txt1.splitlines() if x.strip() and not x.startswith("#")]
        if not entries1:
            return False, "Порожній master-плейлист", empty_quality

        # Якщо це master-плейлист із варіантами якості — перевіряємо варіанти від найвищої якості до нижчої
        if "#EXT-X-STREAM-INF" in txt1:
            variants = parse_hls_stream_variants(txt1, final_u1)
            if not variants:
                variants = [{"url": urljoin(final_u1, entries1[0]), "width": 0, "height": 0, "bandwidth": 0, "frame_rate": 0.0}]

            last_fail_reason = "Не вдалося перевірити variant"
            for var in variants[:3]:
                try:
                    if any(pat in var["url"].lower() for pat in STUB_PATTERNS):
                        last_fail_reason = "URL variant вказує на відеозаглушку (stub)"
                        continue
                    r2 = session.get(var["url"], timeout=timeout)
                    chain_err2 = _check_response_chain(r2, "variant")
                    if chain_err2:
                        last_fail_reason = chain_err2
                        continue
                    if r2.status_code != 200 or "#EXTM3U" not in r2.text:
                        last_fail_reason = f"Variant HTTP {r2.status_code}"
                        continue
                    acao2 = r2.headers.get("Access-Control-Allow-Origin", "")
                    if require_cors and acao2 not in ("*", blog_origin):
                        last_fail_reason = f"Немає CORS на variant (ACAO='{acao2}')"
                        continue
                    low2 = r2.text.lower()
                    if any(pat in low2 for pat in STUB_PATTERNS):
                        last_fail_reason = "Виявлено відеозаглушку у variant"
                        continue
                    if "PLAYLIST-TYPE:VOD" in r2.text.upper():
                        last_fail_reason = "VOD-плейлист у variant"
                        continue
                    if any(drm in r2.text for drm in DRM_PATTERNS):
                        last_fail_reason = "Variant захищено DRM"
                        continue
                    entries2 = [x.strip() for x in r2.text.splitlines() if x.strip() and not x.startswith("#")]
                    if not entries2:
                        last_fail_reason = "Порожній variant-плейлист"
                        continue

                    seg_url = urljoin(r2.url, entries2[0])
                    seg_dur = extract_first_extinf_duration(r2.text)
                    seg_ok, seg_reason, seg_meta = _verify_media_segment(seg_url, seg_dur)
                    if not seg_ok:
                        last_fail_reason = seg_reason
                        continue

                    w = var["width"] or seg_meta.get("ts_width", 0)
                    h = var["height"] or seg_meta.get("ts_height", 0)
                    bw = var["bandwidth"] or seg_meta.get("est_bandwidth", 0)
                    src = "hls_manifest" if var["height"] > 0 else ("mpegts_sps" if h > 0 else "unknown")
                    quality = {
                        "width": w,
                        "height": h,
                        "bandwidth": bw,
                        "frame_rate": var["frame_rate"],
                        "is_abr": True,
                        "quality_source": src,
                    }
                    q_label = format_quality_summary({**quality, "bandwidth_kbps": round(bw / 1000) if bw else 0})
                    return True, f"OK (HLS + сегмент 200 + CORS | {q_label})", quality
                except requests.exceptions.Timeout:
                    last_fail_reason = "Таймаут variant/сегмента"
                except Exception as exc:
                    last_fail_reason = f"Помилка variant: {str(exc)[:60]}"

            return False, last_fail_reason, empty_quality

        # Однорівневий медіаплейлист без #EXT-X-STREAM-INF
        seg_url = urljoin(final_u1, entries1[0])
        seg_dur = extract_first_extinf_duration(txt1)
        seg_ok, seg_reason, seg_meta = _verify_media_segment(seg_url, seg_dur)
        if not seg_ok:
            return False, seg_reason, empty_quality

        w = seg_meta.get("ts_width", 0)
        h = seg_meta.get("ts_height", 0)
        bw = seg_meta.get("est_bandwidth", 0)
        quality = {
            "width": w,
            "height": h,
            "bandwidth": bw,
            "frame_rate": 0.0,
            "is_abr": False,
            "quality_source": "mpegts_sps" if h > 0 else "unknown",
        }
        q_label = format_quality_summary({**quality, "bandwidth_kbps": round(bw / 1000) if bw else 0})
        return True, f"OK (HLS + сегмент 200 + CORS | {q_label})", quality

    except requests.exceptions.Timeout:
        return False, "Таймаут з'єднання", empty_quality
    except Exception as exc:
        return False, f"Помилка мережі: {str(exc)[:80]}", empty_quality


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
    ok, reason, _quality = verify_hls_url_detailed(
        url=url,
        blog_origin=blog_origin,
        timeout=timeout,
        require_cors=require_cors,
    )
    return ok, reason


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
) -> Optional[Tuple[str, str, str, dict]]:
    """
    Шукає робочу заміну для неробочого каналу у завантаженому індексі iptv-org/streams,
    перевіряє групу релевантних кандидатів і обирає потік із найкращою якістю зображення
    (роздільна здатність, бітрейт, частота кадрів, ABR).
    Повертає (new_browser_url, source_desc, verified_reason, quality_meta) або None.
    """
    target_tvg_ids = {t.lower().split("@")[0] for t in channel_cfg.get("tvg_ids", [])}
    strict_match = bool(channel_cfg.get("strict_match", False))
    allowed_files = {f.lower() for f in channel_cfg.get("allowed_files", [])}
    target_aliases = {normalize_key(a) for a in channel_cfg.get("aliases", [])}
    if not (strict_match and (target_tvg_ids or target_aliases)):
        target_aliases.add(normalize_key(channel_label))
    target_aliases.discard("")

    matched_candidates: List[dict] = []
    seen_raw = set()

    for st in iptv_streams:
        raw_u = st.get("url", "")
        if not (raw_u.startswith("http://") or raw_u.startswith("https://")):
            continue
        if allowed_files and st["file"].lower() not in allowed_files:
            continue
        if raw_u in seen_raw:
            continue

        match_score = 0
        st_norm = st["norm_name"]
        if st["tvg_base"] and st["tvg_base"] in target_tvg_ids:
            match_score = 100
        elif st_norm and st_norm in target_aliases:
            match_score = 80
        elif not strict_match and len(st_norm) >= 6:
            for alias in target_aliases:
                if (
                    len(alias) >= 6
                    and alias not in GENERIC_SINGLE_WORDS
                    and len(st_norm) <= len(alias) + 18
                ):
                    if re.search(rf"(?:^|\s){re.escape(alias)}(?:\s|$)", st_norm):
                        match_score = 50
                        break

        if match_score > 0:
            meta_h, meta_w = extract_metadata_quality(st["name"], st.get("tvg_id", ""))
            low_name = st["name"].lower()
            seen_raw.add(raw_u)
            matched_candidates.append(
                {
                    "stream": st,
                    "match_score": match_score,
                    "is_exact": 1 if match_score >= 80 else 0,
                    "meta_height": meta_h,
                    "meta_width": meta_w,
                    "not_geo_blocked": 0 if "[geo-blocked]" in low_name else 1,
                    "not_not247": 0 if "[not 24/7]" in low_name else 1,
                    "is_https": 1 if raw_u.startswith("https://") else 0,
                }
            )

    worker_proxy = config["worker_proxy"]
    proxy_base = worker_proxy.rstrip("/") + "/"
    blog_origin = config["blog_origin"]
    timeout = int(config.get("request_timeout_sec", 8))
    prefer_proxy = bool(channel_cfg.get("prefer_proxy", False))
    max_probe = max(1, int(config.get("max_candidates_to_probe", 12)))
    probe_workers = max(1, min(5, int(config.get("candidate_probe_workers", 5))))
    current_norm = unquote(current_url)

    # Додаємо заздалегідь перевірені резервні потоки з конфігурації каналу (fallback_urls)
    for idx, fb in enumerate(channel_cfg.get("fallback_urls", []), start=1):
        if isinstance(fb, str):
            fb_url = fb.strip()
            fb_name = f"{channel_label} (fallback #{idx})"
            fb_ua = ""
            fb_prefer_proxy = None
        elif isinstance(fb, dict):
            fb_url = (fb.get("url") or "").strip()
            fb_name = (fb.get("name") or f"{channel_label} (fallback #{idx})").strip()
            fb_ua = (fb.get("ua") or "").strip()
            fb_prefer_proxy = fb.get("prefer_proxy")
        else:
            continue

        if not (fb_url.startswith("http://") or fb_url.startswith("https://")):
            continue
        if fb_url in seen_raw:
            continue

        fb_meta_h, fb_meta_w = extract_metadata_quality(fb_name)
        seen_raw.add(fb_url)
        matched_candidates.append(
            {
                "stream": {
                    "file": "config_fallback",
                    "name": fb_name,
                    "norm_name": normalize_key(fb_name),
                    "tvg_id": "",
                    "tvg_base": "",
                    "ua": fb_ua,
                    "url": fb_url,
                },
                "match_score": 100,
                "is_exact": 1,
                "meta_height": fb_meta_h,
                "meta_width": fb_meta_w,
                "not_geo_blocked": 1,
                "not_not247": 1,
                "is_https": 1 if fb_url.startswith("https://") else 0,
                "prefer_proxy_override": fb_prefer_proxy,
            }
        )

    # Якщо поточний прямий URL не проксійований і відсутній серед кандидатів iptv-org,
    # додаємо його проксіювання через Worker як кандидата (рятує від Referer/CORS-блокування)
    if (
        current_url.startswith(("http://", "https://"))
        and not current_url.startswith(proxy_base)
        and current_url not in seen_raw
    ):
        cur_meta_h, cur_meta_w = extract_metadata_quality(channel_label)
        seen_raw.add(current_url)
        matched_candidates.append(
            {
                "stream": {
                    "file": "current_stream_proxy",
                    "name": f"{channel_label} (Worker proxy)",
                    "norm_name": normalize_key(channel_label),
                    "tvg_id": "",
                    "tvg_base": "",
                    "ua": "",
                    "url": current_url,
                },
                "match_score": 100,
                "is_exact": 1,
                "meta_height": cur_meta_h,
                "meta_width": cur_meta_w,
                "not_geo_blocked": 1,
                "not_not247": 1,
                "is_https": 1 if current_url.startswith("https://") else 0,
            }
        )

    if not matched_candidates:
        return None

    # Попереднє сортування кандидатів: спершу точні збіги, далі найвища заявлена якість зображення
    matched_candidates.sort(
        key=lambda c: (
            c["is_exact"],
            c["meta_height"],
            c["meta_width"],
            c["not_geo_blocked"],
            c["not_not247"],
            c["match_score"],
            c["is_https"],
        ),
        reverse=True,
    )

    def _probe_candidate(cand: dict) -> Optional[dict]:
        st = cand["stream"]
        cand_prefer_proxy = (
            bool(cand["prefer_proxy_override"])
            if cand.get("prefer_proxy_override") is not None
            else prefer_proxy
        )
        browser_urls = build_candidate_browser_urls(
            raw_url=st["url"],
            worker_proxy=worker_proxy,
            custom_ua=st.get("ua", ""),
            prefer_proxy=cand_prefer_proxy,
        )
        for cand_url in browser_urls:
            if cand_url == current_url or unquote(cand_url) == current_norm:
                continue
            ok, reason, q_verified = verify_hls_url_detailed(
                cand_url,
                blog_origin=blog_origin,
                timeout=timeout,
                require_cors=True,
            )
            if ok:
                v_h = int(q_verified.get("height", 0) or 0)
                v_w = int(q_verified.get("width", 0) or 0)
                v_bw = int(q_verified.get("bandwidth", 0) or 0)
                v_fps = float(q_verified.get("frame_rate", 0.0) or 0.0)
                v_abr = 1 if q_verified.get("is_abr") else 0
                v_src = q_verified.get("quality_source", "unknown")

                eff_h = v_h if v_h > 0 else cand["meta_height"]
                eff_w = v_w if v_w > 0 else cand["meta_width"]
                eff_src = v_src if v_h > 0 else ("m3u_metadata" if cand["meta_height"] > 0 else "unknown")
                is_direct = 0 if cand_url.startswith(proxy_base) else 1

                quality_info = {
                    "width": eff_w,
                    "height": eff_h,
                    "bandwidth_kbps": round(v_bw / 1000) if v_bw > 0 else 0,
                    "frame_rate": round(v_fps, 2) if v_fps > 0 else 0.0,
                    "is_abr": bool(v_abr),
                    "quality_source": eff_src,
                }
                rank_key = (
                    eff_h,
                    eff_w,
                    v_bw,
                    v_fps,
                    1 if v_h > 0 else 0,
                    v_abr,
                    cand["not_geo_blocked"],
                    cand["not_not247"],
                    cand["match_score"],
                    is_direct,
                )
                return {
                    "url": cand_url,
                    "source": f"{st['file']} ({st['name']})",
                    "reason": reason,
                    "quality": quality_info,
                    "rank_key": rank_key,
                }
        return None

    # Перевіряємо спершу точні збіги (tvg-id / alias), а неточні (partial) — лише якщо точних робочих немає
    tiers = [
        [c for c in matched_candidates if c["is_exact"] == 1],
        [c for c in matched_candidates if c["is_exact"] == 0],
    ]

    total_evaluated = 0
    for tier in tiers:
        if not tier:
            continue
        for start in range(0, len(tier), max_probe):
            batch = tier[start : start + max_probe]
            working_results: List[dict] = []
            with ThreadPoolExecutor(max_workers=min(probe_workers, len(batch))) as pool:
                futs = [pool.submit(_probe_candidate, cand) for cand in batch]
                for fut in as_completed(futs):
                    total_evaluated += 1
                    res = fut.result()
                    if res is not None:
                        working_results.append(res)

            if working_results:
                working_results.sort(key=lambda item: item["rank_key"], reverse=True)
                best = working_results[0]
                best_quality = dict(best["quality"])
                best_quality["candidates_evaluated"] = total_evaluated
                best_quality["working_candidates_found"] = len(working_results)
                return best["url"], best["source"], best["reason"], best_quality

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


def insert_channel_button_in_html(
    page_html: str,
    channel_label: str,
    new_url: str,
    insert_after_label: Optional[str] = None,
) -> Tuple[str, bool]:
    """
    Акуратно вставляє нову кнопку каналу в контейнер <div id="channelList"> сторінки Blogger
    (після вказаного каналу insert_after_label або перед закриваючим </div>), не зачіпаючи решту розмітки.
    """
    m_list = re.search(
        r'(<div\b[^>]*\bid=["\']channelList["\'][^>]*>)(.*?)(</div>)',
        page_html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if not m_list:
        return page_html, False

    open_tag, inner_html, close_tag = m_list.group(1), m_list.group(2), m_list.group(3)
    new_escaped = html.escape(new_url, quote=True)
    label_escaped = html.escape(channel_label)
    btn_html = (
        f'    <button class="channel-btn" onclick="playChannel(this)" '
        f'data-url="{new_escaped}">{label_escaped}</button>'
    )

    updated_inner = None
    if insert_after_label:
        for target_lbl in (insert_after_label, html.escape(insert_after_label)):
            m_after = re.search(
                rf'(<button\b[^>]*>\s*{re.escape(target_lbl)}\s*</button>)',
                inner_html,
                flags=re.DOTALL,
            )
            if m_after:
                pos = m_after.end()
                updated_inner = inner_html[:pos] + "\n" + btn_html + inner_html[pos:]
                break

    if updated_inner is None:
        sep = "" if (not inner_html or inner_html.endswith("\n")) else "\n"
        updated_inner = inner_html + sep + btn_html + "\n"

    updated_html = page_html[: m_list.start()] + open_tag + updated_inner + close_tag + page_html[m_list.end() :]
    return updated_html, True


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
        "added": [],
        "broken_no_replacement": [],
    }

    channels_cfg = page_cfg.get("channels", {})
    existing_labels = {label for label, _u in channels_to_check}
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
            new_url, src_desc, ver_reason, quality_meta = found
            updated_html, did_replace = replace_button_url_in_html(updated_html, current_url, new_url)
            if did_replace:
                changes_made += 1
                q_summary = format_quality_summary(quality_meta)
                w_cnt = quality_meta.get("working_candidates_found", 1)
                print(f"  [REPLACED] {label} <- {src_desc} | якість: {q_summary} (обрано найкращий із {w_cnt}) | {new_url}")
                report["replaced"].append(
                    {
                        "channel": label,
                        "old_url": current_url,
                        "new_url": new_url,
                        "source": src_desc,
                        "reason_old_failed": reason,
                        "verify": ver_reason,
                        "quality": quality_meta,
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

    # Перевіряємо канали з конфігурації, позначені auto_add=true, яких ще немає на сторінці Blogger
    for cfg_label, ch_cfg in channels_cfg.items():
        if not ch_cfg.get("auto_add") or cfg_label in existing_labels:
            continue
        found = find_replacement_stream(
            channel_label=cfg_label,
            channel_cfg=ch_cfg,
            current_url="",
            iptv_streams=iptv_streams,
            config=config,
        )
        if found:
            new_url, src_desc, ver_reason, quality_meta = found
            updated_html, did_insert = insert_channel_button_in_html(
                updated_html,
                channel_label=cfg_label,
                new_url=new_url,
                insert_after_label=ch_cfg.get("insert_after"),
            )
            if did_insert:
                changes_made += 1
                existing_labels.add(cfg_label)
                report["total_channels"] += 1
                q_summary = format_quality_summary(quality_meta)
                w_cnt = quality_meta.get("working_candidates_found", 1)
                print(f"  [ADDED]    {cfg_label} <- {src_desc} | якість: {q_summary} (обрано найкращий із {w_cnt}) | {new_url}")
                report["added"].append(
                    {
                        "channel": cfg_label,
                        "url": new_url,
                        "source": src_desc,
                        "verify": ver_reason,
                        "quality": quality_meta,
                    }
                )
            else:
                print(f"  [WARN]    Знайдено потік для нового каналу '{cfg_label}', але не вдалося вставити кнопку в #channelList")
        else:
            print(f"  [PENDING] Новий канал '{cfg_label}' очікує на робочий потік (на сторінку не додано)")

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
