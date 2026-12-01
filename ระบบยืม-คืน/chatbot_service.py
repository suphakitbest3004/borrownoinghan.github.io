from __future__ import annotations

import os
import re
from datetime import datetime
import requests
from sqlalchemy import or_

from models import (
    Equipment, Category, Location, Borrowing, BorrowRequest,
    ReturnRecord, Fine, FineRate, SystemSetting, IssueReport, User
)
from security_utils import escape_like


def _get_contact_info():
    """ดึงข้อมูลติดต่อด่วนงานพัสดุจาก SystemSetting"""
    return {
        'title': SystemSetting.get('contact_title', 'ติดต่อด่วนงานพัสดุ'),
        'location': SystemSetting.get('contact_location', 'อาคาร 1 ชั้น 1 งานพัสดุ วิทยาลัยการอาชีพหนองหาน'),
        'hours': SystemSetting.get('contact_hours', 'วันจันทร์ - ศุกร์ (08:30 - 16:30 น.)'),
        'phone': SystemSetting.get('contact_phone', '042-xxxxxx หรือ โทรศัพท์ภายใน 104, 105'),
        'line': SystemSetting.get('contact_line', '@nonghan_parcel (ID Line: nonghan104)'),
        'note': SystemSetting.get('contact_note', 'กรณีอุปกรณ์ชำรุดฉุกเฉินในการเรียนการสอน สามารถติดต่อห้องพัสดุได้ทันที'),
    }


def _get_late_fine_rate():
    """ดึงอัตราค่าปรับคืนเกินกำหนดต่อวันจากฐานข้อมูล"""
    fr = FineRate.query.filter_by(rate_type='คืนเกินกำหนด (ต่อวัน)').first()
    if fr:
        return fr.amount_per_day
    fr_alt = FineRate.query.filter_by(rate_type='late_return').first()
    if fr_alt:
        return fr_alt.amount_per_day
    return 100.0


def _extract_equipment_keyword(message: str) -> str:
    """สกัดคำค้นหาชื่ออุปกรณ์ออกจากประโยคคำถามภาษาไทย/อังกฤษ"""
    text = message.strip()
    # Remove common Thai/English polite particles and question phrases
    remove_phrases = [
        'ตอนนี้มี', 'ตอนนี้', 'อยากทราบว่า', 'อยากรู้ว่า', 'ขอถามหน่อย', 'รบกวนถาม',
        'ช่วยเช็ค', 'ช่วยค้นหา', 'ค้นหาอุปกรณ์', 'ค้นหาพัสดุ', 'ค้นหา', 'เช็ค',
        'ตรวจสอบ', 'อยู่ที่ห้องไหน', 'อยู่ห้องไหน', 'เก็บที่ไหน', 'เก็บไว้ที่ไหน',
        'อยู่ที่ไหน', 'อยู่ไหน', 'ห้องไหน', 'ว่างกี่ตัว', 'ว่างกี่ชิ้น', 'ว่างกี่อัน',
        'เหลือกี่ตัว', 'เหลือกี่ชิ้น', 'เหลือกี่อัน', 'มีกี่ตัว', 'มีกี่ชิ้น', 'มีกี่อัน',
        'ว่างอยู่ไหม', 'ว่างไหม', 'ว่างมั้ย', 'เหลือไหม', 'เหลือมั้ย', 'พร้อมยืมไหม',
        'ให้ยืมไหม', 'ขอยืม', 'ยืม', 'มีอะไรบ้าง', 'อะไรบ้าง', 'เท่าไหร่', 'กี่ตัว',
        'กี่ชิ้น', 'กี่อัน', 'บ้าง', 'ครับ', 'ค่ะ', 'คะ', 'นะ', 'หน่อย', 'ด้วย', 'ได้ไหม',
        'มั้ย', 'ไหม', 'หรือเปล่า', 'รึเปล่า', 'มี', 'อยู่', 'ที่', '?', '？', '!'
    ]
    cleaned = text
    # Sort longest phrases first to avoid partial stripping artifacts
    for phrase in sorted(remove_phrases, key=len, reverse=True):
        cleaned = cleaned.replace(phrase, ' ')
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned


def _search_equipment(keyword: str, limit: int = 5):
    """ค้นหาพัสดุ/ครุภัณฑ์แบบเรียลไทม์จากฐานข้อมูล (ป้องกัน SQL/Wildcard Injection)"""
    safe_kw = escape_like(keyword, max_len=80)
    if not safe_kw:
        return []
    like_pattern = f"%{safe_kw}%"
    results = (
        Equipment.query
        .outerjoin(Category, Equipment.category_id == Category.category_id)
        .outerjoin(Location, Equipment.location_id == Location.location_id)
        .filter(
            or_(
                Equipment.name.ilike(like_pattern, escape='\\'),
                Equipment.equipment_code.ilike(like_pattern, escape='\\'),
                Equipment.description.ilike(like_pattern, escape='\\'),
                Category.category_name.ilike(like_pattern, escape='\\'),
                Location.location_name.ilike(like_pattern, escape='\\'),
            )
        )
        .order_by(Equipment.available_quantity.desc(), Equipment.name.asc())
        .limit(limit)
        .all()
    )
    return results


def _format_equipment_results(items, query_text: str):
    """จัดรูปแบบข้อความตอบกลับรายการอุปกรณ์"""
    lines = [f"🔍 **ผลการค้นหาพัสดุ/ครุภัณฑ์ ({len(items)} รายการ):**\n"]
    for idx, eq in enumerate(items, 1):
        loc_name = eq.location.location_name if eq.location else 'ไม่ระบุสถานที่'
        cat_name = eq.category.category_name if eq.category else 'ทั่วไป'
        avail_icon = "✅" if eq.available_quantity > 0 else "❌"
        lines.append(
            f"{idx}. **{eq.name}** (`{eq.equipment_code}`)\n"
            f"   • สถานะ: {avail_icon} ว่าง **{eq.available_quantity}** / {eq.total_quantity} ชิ้น ({eq.status_display})\n"
            f"   • สถานที่เก็บ: 📍 {loc_name} | หมวดหมู่: {cat_name}"
        )
    actions = [{'label': '🔍 เปิดดูในคลังพัสดุ', 'url': f'/catalog?q={query_text}'}]
    return "\n".join(lines), actions


def _build_personal_status_reply(user):
    """สร้างคำตอบสรุปสถานะการยืม คำขอยืม และค่าปรับของผู้ใช้งาน"""
    if not user:
        return (
            "🔐 **กรุณาเข้าสู่ระบบก่อนตรวจสอบสถานะส่วนตัวครับ**\n\n"
            "เมื่อเข้าสู่ระบบแล้ว คุณสามารถถามได้เลยว่ากำลังยืมอุปกรณ์ชิ้นไหนอยู่ กำหนดคืนวันไหน หรือมีคำขอรออนุมัติหรือไม่ครับ",
            [{'label': '🔑 เข้าสู่ระบบ', 'url': '/login'}]
        )

    active_borrows = (
        Borrowing.query
        .filter(Borrowing.user_id == user.user_id, Borrowing.status.in_(['borrowed', 'overdue']))
        .order_by(Borrowing.due_date.asc())
        .all()
    )
    pending_reqs = (
        BorrowRequest.query
        .filter_by(user_id=user.user_id, status='pending')
        .order_by(BorrowRequest.request_date.desc())
        .all()
    )
    unpaid_fines = (
        Fine.query
        .join(ReturnRecord, Fine.return_id == ReturnRecord.return_id)
        .join(Borrowing, ReturnRecord.borrow_id == Borrowing.borrow_id)
        .filter(Borrowing.user_id == user.user_id, Fine.payment_status == 'unpaid')
        .all()
    )

    lines = [f"📋 **สรุปสถานะการยืมของคุณ {user.full_name}:**\n"]

    if active_borrows:
        lines.append(f"**📦 กำลังยืมอยู่ ({len(active_borrows)} รายการ):**")
        for b in active_borrows:
            due_str = b.due_date.strftime('%d/%m/%Y %H:%M น.') if b.due_date else '-'
            overdue_tag = " ⚠️ **(เกินกำหนดคืน!)**" if b.is_overdue else ""
            eq_name = b.equipment.name if b.equipment else 'ไม่ทราบชื่ออุปกรณ์'
            lines.append(f"• {eq_name} ({b.quantity} ชิ้น) — กำหนดคืน: **{due_str}**{overdue_tag}")
    else:
        lines.append("• **รายการกำลังยืม:** ไม่มีรายการค้างส่งคืนในขณะนี้ ✅")

    if pending_reqs:
        lines.append(f"\n**⏳ คำขอรออนุมัติ ({len(pending_reqs)} รายการ):**")
        for r in pending_reqs:
            eq_name = r.equipment.name if r.equipment else 'อุปกรณ์'
            lines.append(f"• {eq_name} ({r.quantity} ชิ้น) — รอเจ้าหน้าที่อนุมัติ")

    if unpaid_fines:
        total_unpaid = sum(f.total_fine for f in unpaid_fines)
        lines.append(f"\n**💳 ค่าปรับค้างชำระ:** {total_unpaid:,.2f} บาท ({len(unpaid_fines)} รายการ)")

    actions = [{'label': '📋 ดูประวัติและ e-บัตรของฉัน', 'url': '/profile'}]
    if not active_borrows and not pending_reqs:
        actions.append({'label': '🔍 เลือกยืมพัสดุ/ครุภัณฑ์', 'url': '/catalog'})
    return "\n".join(lines), actions


def _build_staff_summary_reply(user):
    """สรุปสถานะงานสำหรับเจ้าหน้าที่และ Admin"""
    pending_reqs = BorrowRequest.query.filter_by(status='pending').count()
    active_borrows = Borrowing.query.filter(Borrowing.status.in_(['borrowed', 'overdue'])).count()
    overdue_borrows = [
        b for b in Borrowing.query.filter(Borrowing.status.in_(['borrowed', 'overdue'])).all()
        if b.is_overdue
    ]
    pending_issues = IssueReport.query.filter_by(status='pending').count()

    lines = [
        f"📊 **สรุปภาพรวมงานพัสดุสำหรับเจ้าหน้าที่ ({user.full_name}):**\n",
        f"• ⏳ คำขอยืมรออนุมัติ: **{pending_reqs} รายการ**",
        f"• 📦 กำลังถูกยืมอยู่ทั้งหมด: **{active_borrows} รายการ**",
        f"• ⚠️ รายการเกินกำหนดคืน: **{len(overdue_borrows)} รายการ**",
        f"• 💬 ปัญหาที่ผู้ใช้แจ้งรอตอบกลับ: **{pending_issues} เรื่อง**"
    ]
    actions = [
        {'label': '📋 จัดการคำขอยืม', 'url': '/admin/requests'},
        {'label': '📥 รับคืนพัสดุ', 'url': '/admin/returns'},
        {'label': '💬 ตอบกลับปัญหาผู้ใช้', 'url': '/admin/issues'},
    ]
    return "\n".join(lines), actions


def _generate_gemini_reply(message: str, history: list, user, db_context: str):
    """เรียกใช้ Google Gemini API (ถ้ามีการตั้งค่า GEMINI_API_KEY ใน .env)"""
    api_key = os.environ.get('GEMINI_API_KEY', '').strip()
    if not api_key:
        return None

    model = os.environ.get('GEMINI_MODEL', 'gemini-2.5-flash').strip()
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"

    user_desc = (
        f"ผู้ใช้งานปัจจุบัน: {user.full_name} (บทบาท: {user.role_display})"
        if user else "ผู้ใช้งานปัจจุบัน: ผู้เยี่ยมชม (ยังไม่ได้เข้าสู่ระบบ)"
    )

    system_instruction = (
        "คุณคือ 'น้องพัสดุ AI' ผู้ช่วยอัจฉริยะประจำระบบยืม-คืนวัสดุและครุภัณฑ์ วิทยาลัยการอาชีพหนองหาน\n"
        "หน้าที่ของคุณคือตอบคำถามเป็นภาษาไทยที่สุภาพ กระชับ ชัดเจน และอ้างอิงเฉพาะข้อมูลจริงจากฐานข้อมูลด้านล่างนี้เท่านั้น "
        "ห้ามแต่งตัวเลข ชื่ออุปกรณ์ วันกำหนดคืน หรือค่าปรับขึ้นเองเด็ดขาด\n"
        f"{user_desc}\n\n"
        "=== ข้อมูลเรียลไทม์จากฐานข้อมูลระบบ ===\n"
        f"{db_context}\n"
        "===================================="
    )

    contents = []
    for item in (history or [])[-6:]:
        role = 'model' if item.get('role') == 'bot' else 'user'
        text = (item.get('text') or '').strip()
        if text:
            contents.append({'role': role, 'parts': [{'text': text}]})
    contents.append({'role': 'user', 'parts': [{'text': message}]})

    payload = {
        'system_instruction': {'parts': [{'text': system_instruction}]},
        'contents': contents,
        'generationConfig': {
            'temperature': 0.3,
            'maxOutputTokens': 600,
        }
    }

    try:
        resp = requests.post(endpoint, json=payload, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            candidates = data.get('candidates', [])
            if candidates:
                parts = candidates[0].get('content', {}).get('parts', [])
                text = "".join(p.get('text', '') for p in parts).strip()
                if text:
                    return text
    except Exception:
        pass
    return None


def _build_db_context_snapshot(message: str, user) -> tuple[str, list]:
    """รวบรวมบริบทข้อมูลจากฐานข้อมูลสำหรับใช้ร่วมกับ Gemini หรือ Rule-Based"""
    contact = _get_contact_info()
    fine_rate = _get_late_fine_rate()
    actions = []

    context_parts = [
        f"เวลาทำการและติดต่องานพัสดุ: {contact['title']} | สถานที่: {contact['location']} | "
        f"เวลา: {contact['hours']} | โทร: {contact['phone']} | LINE: {contact['line']}",
        f"ระเบียบการยืม: ยื่นคำขอยืมออนไลน์ในเมนูคลังวัสดุ/ครุภัณฑ์ และกำหนดวันที่ต้องการส่งคืนได้ (ค่าเริ่มต้น 3 วัน) "
        f"ต้องรอเจ้าหน้าที่อนุมัติก่อนรับของ หากคืนเกินกำหนดมีค่าปรับวันละ {fine_rate:,.0f} บาท/วัน"
    ]

    kw = _extract_equipment_keyword(message)
    matched_eq = _search_equipment(kw, limit=5) if len(kw) >= 2 else []
    if matched_eq:
        eq_lines = ["อุปกรณ์ที่ตรงกับคำค้นในคลัง:"]
        for eq in matched_eq:
            loc = eq.location.location_name if eq.location else 'ไม่ระบุ'
            eq_lines.append(
                f"- {eq.name} ({eq.equipment_code}): คงเหลือพร้อมยืม {eq.available_quantity}/{eq.total_quantity} ชิ้น, "
                f"สถานะ={eq.status_display}, เก็บที่={loc}"
            )
        context_parts.append("\n".join(eq_lines))
        actions.append({'label': '🔍 เปิดดูในคลังพัสดุ', 'url': f'/catalog?q={kw}'})

    if user:
        active_borrows = Borrowing.query.filter(
            Borrowing.user_id == user.user_id,
            Borrowing.status.in_(['borrowed', 'overdue'])
        ).all()
        if active_borrows:
            b_lines = ["รายการที่ผู้ใช้นี้กำลังยืมอยู่:"]
            for b in active_borrows:
                due_str = b.due_date.strftime('%d/%m/%Y %H:%M') if b.due_date else '-'
                b_lines.append(f"- {b.equipment.name if b.equipment else 'อุปกรณ์'} x{b.quantity} กำหนดคืน {due_str} (เกินกำหนด={b.is_overdue})")
            context_parts.append("\n".join(b_lines))
        else:
            context_parts.append("ผู้ใช้นี้ไม่มีรายการอุปกรณ์ที่กำลังค้างส่งคืน")
        actions.append({'label': '📋 ดูประวัติยืม', 'url': '/profile'})

    return "\n\n".join(context_parts), actions


def process_chat_message(message: str, user=None, history=None) -> dict:
    """
    ประมวลผลข้อความคำถามจากผู้ใช้ด้วย Smart Rule-Based + Real-time DB
    (และใช้ Gemini API เสริมหากตั้งค่า GEMINI_API_KEY ไว้)
    """
    raw_msg = (message or '').strip()
    if not raw_msg:
        return {
            'reply': 'สวัสดีครับ! พิมพ์คำถามที่ต้องการสอบถามได้เลย เช่น ค้นหาอุปกรณ์ เช็คสถานะการยืม หรือสอบถามเวลาเปิดทำการครับ 😊',
            'actions': [],
            'source': 'rule_based'
        }

    msg = raw_msg.lower()
    contact = _get_contact_info()
    fine_rate = _get_late_fine_rate()

    # Check if Gemini API Key is available for natural conversation
    if os.environ.get('GEMINI_API_KEY', '').strip():
        db_context, auto_actions = _build_db_context_snapshot(raw_msg, user)
        gemini_reply = _generate_gemini_reply(raw_msg, history or [], user, db_context)
        if gemini_reply:
            return {
                'reply': gemini_reply,
                'actions': auto_actions[:2],
                'source': 'gemini'
            }

    # 1. Greeting / Help
    if msg in ['สวัสดี', 'สวัสดีครับ', 'สวัสดีค่ะ', 'หวัดดี', 'hi', 'hello', 'help', 'ช่วยด้วย', 'ทำอะไรได้บ้าง']:
        reply = (
            "สวัสดีครับ! ผมคือ **น้องพัสดุ** ผู้ช่วยประจำระบบยืม-คืนวัสดุและครุภัณฑ์ วิทยาลัยการอาชีพหนองหาน 🤖\n\n"
            "คุณสามารถสอบถามผมได้หลายเรื่องเลยครับ เช่น:\n"
            "• 🔍 **เช็คสต็อก/ที่เก็บ:** *\"ตอนนี้มีมัลติมิเตอร์ว่างกี่ตัว?\"* หรือ *\"โปรเจกเตอร์อยู่ห้องไหน?\"*\n"
            "• 📋 **เช็คการยืมส่วนตัว:** *\"ตอนนี้ผมยืมอะไรอยู่บ้าง คืนวันไหน?\"*\n"
            "• 📖 **ระเบียบและเวลาเปิด:** *\"ยืมได้กี่วัน?\"*, *\"คืนช้าปรับเท่าไหร่?\"*, *\"ห้องพัสดุเปิดกี่โมง?\"*\n"
            "• ⚠️ **แจ้งปัญหา:** *\"อุปกรณ์ชำรุดแจ้งยังไง?\"*"
        )
        return {
            'reply': reply,
            'actions': [
                {'label': '🔍 คลังวัสดุ/ครุภัณฑ์', 'url': '/catalog'},
                {'label': '⚠️ รายงานปัญหา', 'url': '/issues'}
            ],
            'source': 'rule_based'
        }

    # 2. Staff / Admin quick operational summary
    if user and user.role in ['admin', 'staff'] and any(
        k in msg for k in ['รออนุมัติ', 'สรุปงาน', 'ค้างคืน', 'เกินกำหนดทั้งหมด', 'ปัญหาค้าง', 'ภาพรวมวันนี้']
    ):
        reply, actions = _build_staff_summary_reply(user)
        return {'reply': reply, 'actions': actions, 'source': 'rule_based'}

    # 3. Personal borrow status ("ตอนนี้ผมยืมอะไรอยู่บ้าง", "คืนวันไหน", "คำขอของฉัน", "ค่าปรับของฉัน")
    personal_keywords = [
        'ยืมอะไร', 'ยืมอยู่', 'คืนวันไหน', 'กำหนดคืน', 'สถานะการยืม', 'สถานะของฉัน',
        'คำขอของฉัน', 'ของฉัน', 'ประวัติการยืม', 'ค่าปรับของฉัน', 'ค้างคืน', 'ฉันยืม', 'ผมยืม', 'หนูยืม'
    ]
    if any(k in msg for k in personal_keywords):
        reply, actions = _build_personal_status_reply(user)
        return {'reply': reply, 'actions': actions, 'source': 'rule_based'}

    # 4. Issue reporting / broken equipment / emergency contact
    issue_keywords = [
        'แจ้งปัญหา', 'รายงานปัญหา', 'พัง', 'เสีย', 'ชำรุด', 'ซ่อม', 'ใช้งานไม่ได้',
        'เปิดไม่ติด', 'แจ้งซ่อม', 'ผิดพลาด', 'บั๊ก', 'bug', 'ปัญหา'
    ]
    if any(k in msg for k in issue_keywords):
        reply = (
            "⚠️ **การแจ้งปัญหาอุปกรณ์ชำรุด หรือปัญหาการใช้งานระบบ:**\n\n"
            "1. เข้าไปที่เมนู **\"⚠️ รายงานปัญหา\"** กรอกหัวข้อปัญหา หมวดหมู่ เลือกอุปกรณ์ที่เกี่ยวข้อง และแนบรูปถ่ายความเสียหายได้ทันที\n"
            "2. เมื่อเจ้าหน้าที่ตรวจสอบและแก้ไขแล้ว ระบบจะส่งแจ้งเตือนผลกลับไปยังบัญชีของคุณทันที\n\n"
            f"📞 **{contact['title']} (กรณีเร่งด่วน):**\n"
            f"• 📍 สถานที่: {contact['location']}\n"
            f"• ☎️ โทรศัพท์: {contact['phone']}\n"
            f"• 💬 LINE: {contact['line']}"
        )
        actions = [{'label': '⚠️ ไปหน้าแจ้งปัญหาทันที', 'url': '/issues' if user else '/login'}]
        return {'reply': reply, 'actions': actions, 'source': 'rule_based'}

    # 5. FAQ: Fines & late return
    fine_keywords = ['ค่าปรับ', 'ปรับ', 'คืนช้า', 'เกินกำหนด', 'ทำหาย', 'สูญหาย']
    if any(k in msg for k in fine_keywords):
        reply = (
            "💰 **ระเบียบค่าปรับและการคืนเกินกำหนด:**\n\n"
            f"• **กรณีคืนอุปกรณ์เกินกำหนด:** มีอัตราค่าปรับ **{fine_rate:,.0f} บาท / วัน**\n"
            "• **แจ้งเตือนล่วงหน้า:** ระบบจะส่งแจ้งเตือนผ่าน Email และ LINE ก่อนถึงกำหนดคืนเพื่อป้องกันค่าปรับ\n"
            "• **กรณีอุปกรณ์ชำรุดระหว่างใช้งาน หรือสูญหาย:** ให้รีบแจ้งเจ้าหน้าที่งานพัสดุหรือส่งรายงานผ่านเมนู *รายงานปัญหา* เพื่อพิจารณาตรวจสอบตามระเบียบของวิทยาลัยฯ"
        )
        actions = [{'label': '📋 เช็คกำหนดคืนของฉัน', 'url': '/profile' if user else '/login'}]
        return {'reply': reply, 'actions': actions, 'source': 'rule_based'}

    # 6. FAQ: Office hours & contact
    contact_keywords = [
        'เปิดกี่โมง', 'ปิดกี่โมง', 'เวลาทำการ', 'เวลาเปิด', 'เวลาปิด',
        'ให้บริการ', 'ห้องพัสดุ', 'งานพัสดุ', 'ติดต่อ', 'เบอร์โทร', 'โทรภายใน', 'โทรหา',
        'ไลน์', 'line', 'อาคารไหน'
    ]
    if any(k in msg for k in contact_keywords):
        reply = (
            f"🏫 **{contact['title']}**\n\n"
            f"• 📍 **สถานที่:** {contact['location']}\n"
            f"• 🕒 **เวลาให้บริการ:** {contact['hours']}\n"
            f"• ☎️ **โทรศัพท์:** {contact['phone']}\n"
            f"• 💬 **LINE / ติดต่อ:** {contact['line']}\n"
        )
        if contact['note']:
            reply += f"\nℹ️ *หมายเหตุ: {contact['note']}*"
        return {
            'reply': reply,
            'actions': [{'label': '⚠️ หน้าแจ้งปัญหาและติดต่อด่วน', 'url': '/issues' if user else '/login'}],
            'source': 'rule_based'
        }

    # 7. FAQ: Borrow duration & procedure
    rule_keywords = ['กี่วัน', 'ระยะเวลา', 'วิธียืม', 'ขั้นตอน', 'วิธีคืน', 'ยืมยังไง', 'ยืมอย่างไร', 'ระเบียบ', 'อนุมัติ', 'e-บัตร']
    if any(k in msg for k in rule_keywords):
        reply = (
            "📖 **ขั้นตอนและระยะเวลาการยืม-คืนวัสดุและครุภัณฑ์:**\n\n"
            "1. **เลือกอุปกรณ์:** ค้นหารายการที่ต้องการในหน้า *\"คลังวัสดุ/ครุภัณฑ์\"* แล้วกดปุ่มขอยืม\n"
            "2. **ระบุจำนวนและวันส่งคืน:** เลือกวันที่คาดว่าจะส่งคืนได้ตามความจำเป็นในการเรียน/โครงการ (ค่าแนะนำเริ่มต้น 3 วัน)\n"
            "3. **รอเจ้าหน้าที่อนุมัติ:** เมื่อเจ้าหน้าที่กดอนุมัติ จะได้รับการแจ้งเตือนและสามารถไปรับของที่ห้องพัสดุได้\n"
            "4. **การส่งคืน:** นำอุปกรณ์ไปคืนที่งานพัสดุภายในวันที่กำหนด (เวลาทำการ 08:30 - 16:30 น.) เพื่อหลีกเลี่ยงค่าปรับวันละ "
            f"{fine_rate:,.0f} บาทครับ"
        )
        return {
            'reply': reply,
            'actions': [{'label': '🔍 ไปหน้าคลังวัสดุ/ครุภัณฑ์', 'url': '/catalog'}],
            'source': 'rule_based'
        }

    # 8. Real-time Equipment Search
    keyword = _extract_equipment_keyword(raw_msg)
    if keyword and len(keyword) >= 2:
        items = _search_equipment(keyword, limit=5)
        if items:
            reply, actions = _format_equipment_results(items, keyword)
            return {'reply': reply, 'actions': actions, 'source': 'rule_based'}

    # Check broad inventory query ("มีอะไรให้ยืมบ้าง", "อุปกรณ์ทั้งหมด", "คลังพัสดุ")
    if any(k in msg for k in ['มีอะไรให้ยืม', 'มีอุปกรณ์อะไร', 'รายการทั้งหมด', 'พัสดุทั้งหมด', 'อุปกรณ์ว่าง', 'เช็คสต็อก']):
        available_items = (
            Equipment.query
            .filter(Equipment.available_quantity > 0)
            .order_by(Equipment.available_quantity.desc())
            .limit(5)
            .all()
        )
        total_eq = Equipment.query.count()
        if available_items:
            lines = [f"📦 **ตัวอย่างพัสดุ/ครุภัณฑ์ที่พร้อมให้ยืมตอนนี้** (จากทั้งหมด {total_eq} รายการ):\n"]
            for idx, eq in enumerate(available_items, 1):
                loc = eq.location.location_name if eq.location else 'ไม่ระบุ'
                lines.append(f"{idx}. **{eq.name}** (`{eq.equipment_code}`) — ว่าง **{eq.available_quantity}** ชิ้น (📍 {loc})")
            return {
                'reply': "\n".join(lines),
                'actions': [{'label': '🔍 ดูคลังพัสดุทั้งหมด', 'url': '/catalog'}],
                'source': 'rule_based'
            }

    # Fallback if no match
    fallback_msg = (
        f"ขออภัยครับ ผมยังไม่พบข้อมูลที่ตรงกับ \"{raw_msg}\" ในขณะนี้ 😅\n\n"
        "ลองถามด้วยคำสั้นๆ ได้เลยนะครับ เช่น:\n"
        "• พิมพ์ชื่ออุปกรณ์ที่ต้องการหา เช่น *\"มัลติมิเตอร์\"*, *\"โปรเจกเตอร์\"*\n"
        "• *\"ตอนนี้ผมยืมอะไรอยู่บ้าง?\"*\n"
        "• *\"คืนช้ามีค่าปรับเท่าไหร่?\"*\n"
        "• *\"ห้องพัสดุเปิดกี่โมง?\"*"
    )
    return {
        'reply': fallback_msg,
        'actions': [
            {'label': '🔍 ค้นหาในคลังพัสดุ', 'url': f'/catalog?q={keyword or raw_msg}'},
            {'label': '⚠️ ติดต่อ/รายงานปัญหา', 'url': '/issues' if user else '/login'}
        ],
        'source': 'rule_based'
    }
