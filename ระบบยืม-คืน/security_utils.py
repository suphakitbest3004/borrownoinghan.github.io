from __future__ import annotations

import os
import re
import time
import hashlib
import secrets
from collections import defaultdict
from urllib.parse import urlsplit

# Unambiguous CAPTCHA alphabet (excludes 0/O, 1/I/L for clear readability)
_CAPTCHA_CHARS = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'
_CAPTCHA_COLORS = ['#0f172a', '#1d4ed8', '#047857', '#7c2d12', '#4338ca', '#be123c']


def get_or_create_secret_key(base_dir: str) -> str:
    """
    ดึง SECRET_KEY จาก environment variable หรือสร้างคีย์สุ่มแบบปลอดภัยเก็บไว้ในไฟล์ .secret_key
    เพื่อไม่ใช้รหัสลับแบบ Hardcoded ในซอร์สโค้ด
    """
    env_key = os.environ.get('SECRET_KEY', '').strip()
    if env_key:
        return env_key

    secret_file = os.path.join(base_dir, '.secret_key')
    try:
        if os.path.exists(secret_file):
            with open(secret_file, 'r', encoding='utf-8') as f:
                saved = f.read().strip()
                if len(saved) >= 32:
                    return saved
        new_key = secrets.token_hex(32)
        with open(secret_file, 'w', encoding='utf-8') as f:
            f.write(new_key)
        return new_key
    except OSError:
        # On read-only serverless platforms (e.g., Vercel), derive a deterministic key
        # from platform metadata so multi-instance sessions & CAPTCHAs stay consistent.
        seed = (
            os.environ.get('VERCEL_PROJECT_ID')
            or os.environ.get('VERCEL_GIT_REPO_ID')
            or os.environ.get('VERCEL_URL')
            or ''
        )
        if seed:
            return hashlib.sha256(f"nonghan-borrow-vercel:{seed}".encode('utf-8')).hexdigest()
        return secrets.token_hex(32)


def generate_svg_captcha(length: int = 5) -> tuple[str, str]:
    """
    สร้างรหัส CAPTCHA และภาพ SVG แบบไดนามิก พร้อมเส้นรบกวนและการเอียงตัวอักษร
    เพื่อป้องกันบอทอ่านค่าจาก HTML/DOM
    """
    code = ''.join(secrets.choice(_CAPTCHA_CHARS) for _ in range(length))
    width, height = 176, 52

    svg_parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<defs><linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">'
        '<stop offset="0%" stop-color="#f8fafc"/><stop offset="100%" stop-color="#e2e8f0"/>'
        '</linearGradient></defs>',
        f'<rect width="{width}" height="{height}" rx="8" fill="url(#bg)" stroke="#cbd5e1" stroke-width="1"/>'
    ]

    # Distractor noise lines
    for _ in range(5):
        x1 = secrets.randbelow(width // 2)
        y1 = secrets.randbelow(height)
        cx = 40 + secrets.randbelow(width - 80)
        cy = secrets.randbelow(height)
        x2 = (width // 2) + secrets.randbelow(width // 2)
        y2 = secrets.randbelow(height)
        color = secrets.choice(['#94a3b8', '#cbd5e1', '#64748b'])
        svg_parts.append(
            f'<path d="M {x1} {y1} Q {cx} {cy} {x2} {y2}" fill="none" stroke="{color}" stroke-width="1.4" opacity="0.65"/>'
        )

    # Distractor noise dots
    for _ in range(18):
        dx = 6 + secrets.randbelow(width - 12)
        dy = 6 + secrets.randbelow(height - 12)
        r = 1 + (secrets.randbelow(2) * 0.6)
        color = secrets.choice(['#94a3b8', '#64748b', '#475569'])
        svg_parts.append(f'<circle cx="{dx}" cy="{dy}" r="{r}" fill="{color}" opacity="0.45"/>')

    # Characters with rotation & jitter
    start_x = 20
    step_x = 29
    for idx, ch in enumerate(code):
        x = start_x + (idx * step_x) + secrets.randbelow(5) - 2
        y = 33 + secrets.randbelow(7) - 3
        angle = secrets.randbelow(33) - 16
        color = secrets.choice(_CAPTCHA_COLORS)
        font_size = 24 + secrets.randbelow(5)
        svg_parts.append(
            f'<text x="{x}" y="{y}" fill="{color}" font-family="monospace, sans-serif" '
            f'font-size="{font_size}" font-weight="800" '
            f'transform="rotate({angle} {x} {y})">{ch}</text>'
        )

    svg_parts.append('</svg>')
    return code, ''.join(svg_parts)


def issue_bot_token(session_obj, purpose: str) -> str:
    """สร้างโทเคนป้องกันบอทแบบใช้ครั้งเดียวพร้อมเวลาที่โหลดฟอร์ม"""
    token = secrets.token_urlsafe(24)
    session_obj[f'_bot_guard_{purpose}'] = {
        'token': token,
        'issued_at': time.time()
    }
    return token


def verify_bot_guard(session_obj, purpose: str, form_data, min_seconds: float = 0.5, testing: bool = False) -> tuple[bool, str]:
    """
    ตรวจสอบการส่งฟอร์มป้องกันบอทหลายชั้น:
    1. Honeypot trap field (ต้องว่าง)
    2. Single-use form token & minimum human interaction time
    3. Dynamic CAPTCHA verification (case-insensitive & single-use)
    """
    if testing:
        return True, ''

    # 1. Honeypot check
    honeypot = (form_data.get('website_url') or '').strip()
    if honeypot:
        return False, 'ตรวจพบพฤติกรรมอัตโนมัติ (Bot Detected) กรุณาลองใหม่อีกครั้ง'

    # 2. Form token & timing check
    guard_key = f'_bot_guard_{purpose}'
    guard_data = session_obj.pop(guard_key, None)
    submitted_token = (form_data.get('_bot_token') or '').strip()

    if not guard_data or not submitted_token or not secrets.compare_digest(guard_data.get('token', ''), submitted_token):
        return False, 'โทเคนความปลอดภัยหมดอายุหรือไม่ถูกต้อง กรุณารีเฟรชหน้าแล้วลองใหม่'

    elapsed = time.time() - float(guard_data.get('issued_at', 0))
    if elapsed < min_seconds:
        return False, 'การส่งข้อมูลเร็วผิดปกติ กรุณากรอกข้อมูลและรหัสยืนยันให้ถูกต้อง'

    # 3. CAPTCHA check (consume immediately so it cannot be replayed)
    expected_captcha = (session_obj.pop('captcha_code', '') or '').strip().upper()
    captcha_ts = float(session_obj.pop('captcha_ts', 0) or 0)
    submitted_captcha = (form_data.get('captcha_code') or '').strip().upper()

    if not expected_captcha or (time.time() - captcha_ts) > 300:
        return False, 'รหัสยืนยันตัวตน (CAPTCHA) หมดอายุแล้ว กรุณากรอกรหัสใหม่'

    if not submitted_captcha or not secrets.compare_digest(expected_captcha, submitted_captcha):
        return False, 'รหัสยืนยันตัวตน (CAPTCHA) ไม่ถูกต้อง กรุณาลองใหม่อีกครั้ง'

    return True, ''


class SlidingRateLimiter:
    """จำกัดความถี่การพยายามเข้าสู่ระบบ/สมัครสมาชิกผิดพลาดเพื่อป้องกัน Brute-force และ Bot"""

    def __init__(self, max_attempts: int = 5, window_seconds: int = 300, lockout_seconds: int = 180):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self._failures = defaultdict(list)
        self._lockouts = {}

    def _prune(self, key: str, now: float):
        cutoff = now - self.window_seconds
        self._failures[key] = [ts for ts in self._failures[key] if ts > cutoff]

    def is_blocked(self, client_ip: str, action: str) -> tuple[bool, int]:
        key = f"{action}:{client_ip}"
        now = time.time()
        locked_until = self._lockouts.get(key, 0)
        if locked_until > now:
            return True, int(locked_until - now) + 1
        if key in self._lockouts:
            del self._lockouts[key]
        return False, 0

    def record_failure(self, client_ip: str, action: str):
        key = f"{action}:{client_ip}"
        now = time.time()
        self._prune(key, now)
        self._failures[key].append(now)
        if len(self._failures[key]) >= self.max_attempts:
            self._lockouts[key] = now + self.lockout_seconds
            self._failures[key] = []

    def reset(self, client_ip: str, action: str):
        key = f"{action}:{client_ip}"
        self._failures.pop(key, None)
        self._lockouts.pop(key, None)


def get_client_ip(request_obj) -> str:
    forwarded = request_obj.headers.get('X-Forwarded-For', '')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request_obj.remote_addr or '127.0.0.1'


def is_safe_redirect_url(target: str) -> bool:
    """ป้องกัน Open Redirect โดยอนุญาตเฉพาะ relative path ภายในเว็บไซต์เท่านั้น"""
    if not target:
        return False
    parsed = urlsplit(target)
    return not parsed.scheme and not parsed.netloc and target.startswith('/') and not target.startswith('//')


def escape_like(value: str, max_len: int = 120) -> str:
    """Escape SQL LIKE/ILIKE wildcards (%, _, \\) เพื่อป้องกัน Wildcard Injection และจำกัดความยาว"""
    if not value:
        return ''
    trimmed = value.strip()[:max_len]
    return trimmed.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


# Patterns indicating active SQL injection / path traversal probes in URLs or query strings
_SQLI_PROBE_REGEX = re.compile(
    r"(\bunion\b\s+(all\s+)?\bselect\b|"
    r"\bselect\b.+\bfrom\b\s+information_schema|"
    r";\s*(drop|delete|truncate|alter|insert|update)\s+|"
    r"'\s*(or|and)\s+['\"]?\d+['\"]?\s*=\s*['\"]?\d+|"
    r"\b(sleep|benchmark)\s*\(\s*\d+\s*\)|"
    r"\bwaitfor\s+delay\b|"
    r"--\s*$|/\*.*\*/)",
    re.IGNORECASE
)

_FORBIDDEN_FILE_EXT_REGEX = re.compile(
    r"\.(php\d?|phtml|asp|aspx|jsp|jspx|cgi|pl|py|pyc|env|db|sqlite3?|sql|bak|old|orig|ini|log|yml|yaml|toml|git)$",
    re.IGNORECASE
)


def contains_sqli_pattern(text: str) -> bool:
    """ตรวจจับรูปแบบ SQL Injection พื้นฐานในพารามิเตอร์หรือ URL"""
    if not text:
        return False
    return bool(_SQLI_PROBE_REGEX.search(text))


def is_probed_file_path(path: str) -> bool:
    """ป้องกันการเข้าถึงหรือสแกนโครงสร้างไฟล์ (เช่น .php, .env, .db, .py)"""
    if not path:
        return False
    lower_path = path.lower()
    if lower_path.startswith('/static/'):
        return False
    if '..' in lower_path or '/.' in lower_path:
        return True
    return bool(_FORBIDDEN_FILE_EXT_REGEX.search(lower_path))
