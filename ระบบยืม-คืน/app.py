import os
import re
import csv
import io
import json
from pathlib import Path
from datetime import datetime, timedelta
from functools import wraps
from flask import (
    Flask, render_template, request, redirect, url_for, flash,
    session, jsonify, g, abort, Response
)
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.engine import URL

from models import (
    db, User, Category, Location, FineRate, Supplier, SupplierProduct,
    Equipment, BorrowRequest, BorrowRequestItem, Borrowing, BorrowingDetail, ReturnRecord, Fine,
    Maintenance, Notification, PurchaseOrder, PurchaseOrderItem,
    GoodsReceipt, GoodsReceiptItem, IssueReport, SystemSetting, AuditLog
)
import notification_service
import chatbot_service
from security_utils import (
    get_or_create_secret_key, generate_svg_captcha,
    issue_bot_token, verify_bot_guard, SlidingRateLimiter,
    get_client_ip, is_safe_redirect_url, escape_like,
    contains_sqli_pattern, is_probed_file_path
)

# Local .env values are used for development; host-provided environment
# variables take precedence.
load_dotenv(Path(__file__).with_name('.env'))

UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), 'static', 'uploads')
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'webp', 'svg'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def create_app(test_config=None):
    app = Flask(__name__)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    app.config['SECRET_KEY'] = get_or_create_secret_key(base_dir)
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['SESSION_COOKIE_SECURE'] = os.environ.get('FLASK_HTTPS', '').lower() == 'true'
    # Refresh edited Jinja templates without enabling Flask's interactive debugger.
    app.config['TEMPLATES_AUTO_RELOAD'] = True
    auth_rate_limiter = SlidingRateLimiter(max_attempts=5, window_seconds=300, lockout_seconds=180)
    
    # -------------------------------------------------------------
    # DATABASE CONFIGURATION (รองรับทั้ง MySQL, DATABASE_URL และ SQLite บน Vercel)
    # -------------------------------------------------------------
    is_vercel = bool(os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'))
    DB_TYPE = os.environ.get('DB_TYPE', 'mysql').lower()  # กำหนด 'mysql' หรือ 'sqlite'
    if test_config and test_config.get('SQLALCHEMY_DATABASE_URI', '').startswith('sqlite:'):
        DB_TYPE = 'sqlite'
    MYSQL_HOST = os.environ.get('MYSQL_HOST', '127.0.0.1')
    MYSQL_PORT = int(os.environ.get('MYSQL_PORT', 3306))
    MYSQL_USER = os.environ.get('MYSQL_USER', 'root')
    MYSQL_PASSWORD = os.environ.get('MYSQL_PASSWORD', '')
    MYSQL_DB = os.environ.get('MYSQL_DB', 'nonghan_borrow_db')

    # บน Vercel จะไม่มีฐานข้อมูล MySQL ในเครื่อง (127.0.0.1) หากไม่ได้ตั้งค่า DATABASE_URL หรือ Remote MySQL Host
    # ให้สลับมาใช้ SQLite (/tmp/inventory.db) อัตโนมัติเพื่อไม่ให้เกิด 500 FUNCTION_INVOCATION_FAILED
    if is_vercel and not os.environ.get('DATABASE_URL') and MYSQL_HOST in ('127.0.0.1', 'localhost', ''):
        DB_TYPE = 'sqlite'

    db_path = os.path.join(os.path.dirname(__file__), 'inventory.db')
    if is_vercel and not os.environ.get('DATABASE_URL') and DB_TYPE == 'sqlite':
        import shutil
        import tempfile
        tmp_db = os.path.join(tempfile.gettempdir(), 'inventory.db')
        if not os.path.exists(tmp_db) and os.path.exists(db_path):
            try:
                shutil.copy2(db_path, tmp_db)
            except Exception:
                pass
        db_path = tmp_db
    engine_options = {'pool_pre_ping': True}

    if os.environ.get('DATABASE_URL') and not (test_config and test_config.get('SQLALCHEMY_DATABASE_URI', '').startswith('sqlite:')):
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
        raw_db_url = os.environ.get('DATABASE_URL', '').strip()
        if raw_db_url.startswith('postgres://'):
            raw_db_url = 'postgresql://' + raw_db_url[len('postgres://'):]
        elif raw_db_url.startswith('mysql://'):
            raw_db_url = 'mysql+pymysql://' + raw_db_url[len('mysql://'):]

        # Handle Cloud MySQL SSL query params (e.g. Aiven ?ssl-mode=REQUIRED) cleanly for PyMySQL
        if raw_db_url.startswith('mysql+pymysql://'):
            parts = urlsplit(raw_db_url)
            q_params = dict(parse_qsl(parts.query, keep_blank_values=True))
            ssl_requested = False
            for ssl_key in ('ssl-mode', 'ssl_mode', 'sslmode', 'ssl'):
                if ssl_key in q_params:
                    val = q_params.pop(ssl_key, '').lower()
                    if val in ('required', 'require', 'verify_ca', 'verify_identity', 'true', '1', ''):
                        ssl_requested = True
            q_params.setdefault('charset', 'utf8mb4')
            raw_db_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q_params), parts.fragment))
            if ssl_requested or os.environ.get('MYSQL_SSL', '').lower() == 'true':
                engine_options['connect_args'] = {'ssl': {}}

        app.config['SQLALCHEMY_DATABASE_URI'] = raw_db_url
    elif DB_TYPE == 'mysql':
        import socket
        mysql_online = False
        conn_timeout = 3.0 if MYSQL_HOST not in ('127.0.0.1', 'localhost') else 0.5
        try:
            with socket.create_connection((MYSQL_HOST, MYSQL_PORT), timeout=conn_timeout):
                mysql_online = True
        except OSError:
            mysql_online = False

        if mysql_online:
            app.config['SQLALCHEMY_DATABASE_URI'] = URL.create(
                'mysql+pymysql', username=MYSQL_USER, password=MYSQL_PASSWORD,
                host=MYSQL_HOST, port=MYSQL_PORT, database=MYSQL_DB,
                query={'charset': 'utf8mb4'}
            )
            if os.environ.get('MYSQL_SSL', '').lower() == 'true':
                engine_options['connect_args'] = {'ssl': {}}
        else:
            raise RuntimeError(f"Cannot connect to MySQL at {MYSQL_HOST}:{MYSQL_PORT}; refusing to use SQLite")
    elif DB_TYPE == 'sqlite':
        app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
    else:
        raise ValueError("DB_TYPE must be 'mysql' or 'sqlite'")

    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = engine_options
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    if is_vercel:
        import tempfile
        vercel_upload = os.path.join(tempfile.gettempdir(), 'uploads')
        os.makedirs(vercel_upload, exist_ok=True)
        app.config['UPLOAD_FOLDER'] = vercel_upload
    else:
        app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max
    if test_config:
        app.config.update(test_config)

    db.init_app(app)

    def _sync_borrowing_detail(borrowing, req_item=None, return_record=None, approved_by=None):
        """Create or synchronize a BorrowingDetail row linked to borrowings and related tables."""
        if not borrowing or not borrowing.borrow_id:
            return None
        req = borrowing.borrow_request or (BorrowRequest.query.get(borrowing.request_id) if borrowing.request_id else None)
        user_obj = borrowing.user or (User.query.get(borrowing.user_id) if borrowing.user_id else None)
        eq_obj = borrowing.equipment or (Equipment.query.get(borrowing.equipment_id) if borrowing.equipment_id else None)
        if req_item is None and borrowing.request_id and borrowing.equipment_id:
            req_item = BorrowRequestItem.query.filter_by(
                request_id=borrowing.request_id,
                equipment_id=borrowing.equipment_id
            ).first()
        ret_obj = return_record or borrowing.return_record

        detail = BorrowingDetail.query.filter_by(borrow_id=borrowing.borrow_id).first()
        if not detail:
            detail = BorrowingDetail(borrow_id=borrowing.borrow_id)
            db.session.add(detail)

        detail.request_id = borrowing.request_id
        detail.request_item_id = req_item.item_id if req_item else detail.request_item_id
        detail.user_id = borrowing.user_id
        detail.equipment_id = borrowing.equipment_id
        detail.approved_by = approved_by if approved_by is not None else (req.approved_by if req else detail.approved_by)
        detail.return_id = ret_obj.return_id if ret_obj else detail.return_id
        detail.borrower_name = user_obj.full_name if user_obj else (detail.borrower_name or '-')
        detail.equipment_code = eq_obj.equipment_code if eq_obj else (detail.equipment_code or '-')
        detail.equipment_name = eq_obj.name if eq_obj else (detail.equipment_name or '-')
        detail.quantity = borrowing.quantity
        detail.returned_quantity = borrowing.quantity if borrowing.status == 'returned' else 0
        detail.borrow_date = borrowing.borrow_date or datetime.utcnow()
        detail.due_date = borrowing.due_date
        detail.return_date = ret_obj.return_date if ret_obj else detail.return_date
        detail.status = borrowing.status
        detail.condition_status = ret_obj.condition_status if ret_obj else detail.condition_status
        detail.purpose = (req.purpose or '')[:255] if req else detail.purpose
        return detail

    with app.app_context():
        db.create_all()
        # Ensure per-item approval/rejection columns exist on borrow_request_items
        try:
            inspector = sa_inspect(db.engine)
            bri_cols = {col['name'] for col in inspector.get_columns('borrow_request_items')}
            added_status_col = False
            with db.engine.begin() as conn:
                if 'approved_quantity' not in bri_cols:
                    conn.execute(text("ALTER TABLE borrow_request_items ADD COLUMN approved_quantity INTEGER NULL"))
                if 'status' not in bri_cols:
                    conn.execute(text("ALTER TABLE borrow_request_items ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'pending'"))
                    added_status_col = True
                if 'rejection_reason' not in bri_cols:
                    conn.execute(text("ALTER TABLE borrow_request_items ADD COLUMN rejection_reason VARCHAR(255) NULL"))
            if added_status_col:
                for req_row in BorrowRequest.query.filter(BorrowRequest.status.in_(['approved', 'rejected'])).all():
                    borrowed_eq_ids = {b.equipment_id for b in (req_row.borrowings or [])}
                    for item_row in (req_row.items or []):
                        if req_row.status == 'rejected':
                            item_row.status = 'rejected'
                            item_row.approved_quantity = 0
                            item_row.rejection_reason = req_row.rejection_reason
                        elif not borrowed_eq_ids or item_row.equipment_id in borrowed_eq_ids:
                            item_row.status = 'approved'
                            item_row.approved_quantity = item_row.quantity
                        else:
                            item_row.status = 'rejected'
                            item_row.approved_quantity = 0
                db.session.commit()
        except Exception as mig_err:
            app.logger.warning(f"BorrowRequestItem column migration check skipped/warned: {mig_err}")
        # Ensure per-item receive/cancel columns exist on purchase_order_items
        try:
            inspector = sa_inspect(db.engine)
            poi_cols = {col['name'] for col in inspector.get_columns('purchase_order_items')}
            added_poi_status = False
            with db.engine.begin() as conn:
                if 'received_quantity' not in poi_cols:
                    conn.execute(text("ALTER TABLE purchase_order_items ADD COLUMN received_quantity INTEGER NULL"))
                if 'status' not in poi_cols:
                    conn.execute(text("ALTER TABLE purchase_order_items ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'pending'"))
                    added_poi_status = True
                if 'cancel_reason' not in poi_cols:
                    conn.execute(text("ALTER TABLE purchase_order_items ADD COLUMN cancel_reason VARCHAR(255) NULL"))
            if added_poi_status:
                for po_row in PurchaseOrder.query.filter(PurchaseOrder.status.in_(['received', 'cancelled'])).all():
                    for poi in (po_row.items or []):
                        if po_row.status == 'received':
                            poi.status = 'received'
                            poi.received_quantity = poi.quantity
                        else:
                            poi.status = 'cancelled'
                            poi.received_quantity = 0
                db.session.commit()
        except Exception as poi_err:
            app.logger.warning(f"PurchaseOrderItem column migration check skipped/warned: {poi_err}")
        # Keep legacy single-item requests visible as one-item multi-item requests.
        legacy_requests = BorrowRequest.query.filter(~BorrowRequest.items.any()).all()
        if legacy_requests:
            db.session.add_all(BorrowRequestItem(
                request_id=legacy_request.request_id,
                equipment_id=legacy_request.equipment_id,
                quantity=legacy_request.quantity,
                status=legacy_request.status,
                approved_quantity=(legacy_request.quantity if legacy_request.status == 'approved' else (0 if legacy_request.status == 'rejected' else None)),
                rejection_reason=(legacy_request.rejection_reason if legacy_request.status == 'rejected' else None)
            ) for legacy_request in legacy_requests)
            db.session.commit()
        # Backfill/sync borrowing_details for all existing borrowings
        try:
            synced_details = 0
            for bw_row in Borrowing.query.order_by(Borrowing.borrow_id.asc()).all():
                if not BorrowingDetail.query.filter_by(borrow_id=bw_row.borrow_id).first():
                    _sync_borrowing_detail(bw_row)
                    synced_details += 1
            if synced_details:
                db.session.commit()
        except Exception as bd_err:
            app.logger.warning(f"BorrowingDetail backfill skipped/warned: {bd_err}")
        # Bootstrap default admin & fine rate only when connecting to a brand-new empty DB
        if User.query.count() == 0:
            admin_user = User(
                student_or_citizen_id='ADM-001',
                first_name='สมชาย',
                last_name='บริการดี',
                email='admin@nonghan.ac.th',
                phone_number='081-234-5678',
                role='admin',
                department='งานพัสดุและสินทรัพย์'
            )
            admin_user.set_password('admin123')
            db.session.add(admin_user)
            if FineRate.query.count() == 0:
                db.session.add(FineRate(
                    rate_type='คืนเกินกำหนด (ต่อวัน)',
                    amount_per_day=100.0,
                    description='คิดอัตราค่าปรับ 100 บาทต่อวันเมื่อเลยกำหนดเวลาคืน'
                ))
            db.session.commit()

    def record_audit(action, entity_type, entity_id=None, details=None):
        """เพิ่มบันทึกเหตุการณ์สำคัญใน transaction ปัจจุบัน"""
        db.session.add(AuditLog(
            actor_id=session.get('user_id'),
            action=action,
            entity_type=entity_type,
            entity_id=str(entity_id) if entity_id is not None else None,
            details=json.dumps(details, ensure_ascii=False, default=str) if details is not None else None
        ))

    # -------------------------------------------------------------
    # SECURITY MIDDLEWARE: CLEAN URL ENFORCEMENT & SQLi GUARD
    # -------------------------------------------------------------
    @app.before_request
    def security_request_guard():
        # Block probing for file structures (.php, .env, .db, .py, ..)
        if is_probed_file_path(request.path):
            abort(404)

        # Block overt SQL injection probes in URL path or query parameters
        if contains_sqli_pattern(request.path):
            abort(400)
        for val in request.args.values():
            if contains_sqli_pattern(val):
                abort(400)

    @app.after_request
    def apply_security_headers(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        response.headers.setdefault('X-XSS-Protection', '1; mode=block')
        return response

    @app.errorhandler(400)
    def handle_bad_request(e):
        return render_template('auth/login.html', bot_token=issue_bot_token(session, 'login')), 400

    @app.errorhandler(404)
    def handle_not_found(e):
        return Response('404 - ไม่พบหน้าที่ร้องขอ', status=404, mimetype='text/plain; charset=utf-8')

    @app.errorhandler(500)
    def handle_server_error(e):
        return Response('500 - เกิดข้อผิดพลาดภายในระบบ กรุณาลองใหม่อีกครั้ง', status=500, mimetype='text/plain; charset=utf-8')

    # Context processor for templates
    @app.context_processor
    def inject_global_data():
        current_user = None
        unread_count = 0
        if 'user_id' in session:
            current_user = User.query.get(session['user_id'])
            if current_user:
                unread_count = Notification.query.filter_by(
                    user_id=current_user.user_id, is_read=False
                ).count()
        
        # Pending requests & issues count for staff/admin badge
        pending_requests_count = 0
        pending_issues_count = 0
        if current_user and current_user.role in ['admin', 'staff']:
            pending_requests_count = BorrowRequest.query.filter_by(status='pending').count()
            pending_issues_count = IssueReport.query.filter_by(status='pending').count()

        return {
            'current_user': current_user,
            'unread_count': unread_count,
            'pending_requests_count': pending_requests_count,
            'pending_issues_count': pending_issues_count,
            'now': datetime.utcnow()
        }

    # Auth decorators
    def login_required(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                flash('กรุณาเข้าสู่ระบบก่อนทำรายการ', 'warning')
                next_rel = request.full_path.rstrip('?')
                return redirect(url_for('login', next=next_rel if is_safe_redirect_url(next_rel) else None))
            return f(*args, **kwargs)
        return decorated_function

    def roles_required(*allowed_roles):
        def decorator(f):
            @wraps(f)
            def decorated_function(*args, **kwargs):
                if 'user_id' not in session:
                    flash('กรุณาเข้าสู่ระบบก่อนทำรายการ', 'warning')
                    next_rel = request.full_path.rstrip('?')
                    return redirect(url_for('login', next=next_rel if is_safe_redirect_url(next_rel) else None))
                user = User.query.get(session['user_id'])
                if not user or user.role not in allowed_roles:
                    flash('คุณไม่มีสิทธิ์เข้าถึงหน้านี้ (ต้องการสิทธิ์: ' + ', '.join(allowed_roles) + ')', 'danger')
                    return redirect(url_for('index'))
                return f(*args, **kwargs)
            return decorated_function
        return decorator

    # -------------------------------------------------------------
    # SECURITY CAPTCHA ENDPOINT (CLEAN URL - NO FILE EXTENSION)
    # -------------------------------------------------------------
    @app.route('/security/captcha')
    def security_captcha():
        """สร้างภาพ SVG CAPTCHA แบบไดนามิกสำหรับป้องกันบอทในการเข้าสู่ระบบและสมัครสมาชิก"""
        import time as _time
        code, svg_markup = generate_svg_captcha(length=5)
        session['captcha_code'] = code
        session['captcha_ts'] = _time.time()
        resp = Response(svg_markup, mimetype='image/svg+xml')
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        resp.headers['Pragma'] = 'no-cache'
        return resp

    # -------------------------------------------------------------
    # AUTHENTICATION (WITH ANTI-BOT PROTECTION & RATE LIMITING)
    # -------------------------------------------------------------
    @app.route('/login', methods=['GET', 'POST'])
    def login():
        client_ip = get_client_ip(request)
        if request.method == 'POST':
            # Support quick_role ONLY during automated unit test suite execution
            quick_role = request.form.get('quick_role')
            if quick_role and app.config.get('TESTING'):
                demo_user = User.query.filter_by(role=quick_role).first()
                if demo_user:
                    session['user_id'] = demo_user.user_id
                    return redirect(url_for('profile' if demo_user.role in ['student', 'teacher'] else 'admin_requests'))

            email = request.form.get('email', '').strip().lower()
            password = request.form.get('password', '')

            user = User.query.filter_by(email=email).first()
            if user and user.check_password(password):
                auth_rate_limiter.reset(client_ip, 'login')
                session.clear()
                session['user_id'] = user.user_id
                flash(f'ยินดีต้อนรับคุณ {user.full_name}', 'success')
                next_page = request.args.get('next', '')
                if is_safe_redirect_url(next_page):
                    return redirect(next_page)
                if user.role in ['admin', 'staff']:
                    return redirect(url_for('admin_requests'))
                return redirect(url_for('catalog'))
            else:
                auth_rate_limiter.record_failure(client_ip, 'login')
                flash('อีเมลหรือรหัสผ่านไม่ถูกต้อง กรุณาลองใหม่อีกครั้ง', 'danger')

        return render_template('auth/login.html', bot_token=issue_bot_token(session, 'login'))

    @app.route('/register', methods=['GET', 'POST'])
    def register():
        client_ip = get_client_ip(request)
        if request.method == 'POST':
            blocked, wait_secs = auth_rate_limiter.is_blocked(client_ip, 'register')
            if blocked:
                flash(f'มีการส่งคำขอสมัครสมาชิกถี่เกินไป กรุณารออีก {wait_secs} วินาที', 'danger')
                return render_template('auth/register.html', bot_token=issue_bot_token(session, 'register')), 429

            bot_ok, bot_err = verify_bot_guard(
                session, 'register', request.form,
                min_seconds=0.8, testing=bool(app.config.get('TESTING'))
            )
            if not bot_ok:
                auth_rate_limiter.record_failure(client_ip, 'register')
                flash(bot_err, 'danger')
                return render_template('auth/register.html', bot_token=issue_bot_token(session, 'register')), 400

            student_or_citizen_id = request.form.get('student_or_citizen_id', '').strip()
            first_name = request.form.get('first_name', '').strip()
            last_name = request.form.get('last_name', '').strip()
            email = request.form.get('email', '').strip().lower()
            password = request.form.get('password', '')
            confirm_password = request.form.get('confirm_password', '')
            phone_number = request.form.get('phone_number', '').strip()
            role = request.form.get('role', 'student').strip()
            line_user_id = request.form.get('line_user_id', '').strip()
            department = request.form.get('department', '').strip()

            if not all([student_or_citizen_id, first_name, last_name, email, password]):
                flash('กรุณากรอกข้อมูลที่จำเป็นให้ครบถ้วน', 'danger')
                return render_template('auth/register.html', bot_token=issue_bot_token(session, 'register'))

            if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
                flash('รูปแบบอีเมลไม่ถูกต้อง', 'danger')
                return render_template('auth/register.html', bot_token=issue_bot_token(session, 'register'))

            if len(password) < 6:
                flash('รหัสผ่านต้องมีความยาวอย่างน้อย 6 ตัวอักษร', 'danger')
                return render_template('auth/register.html', bot_token=issue_bot_token(session, 'register'))

            if confirm_password and password != confirm_password:
                flash('รหัสผ่านและการยืนยันรหัสผ่านไม่ตรงกัน', 'danger')
                return render_template('auth/register.html', bot_token=issue_bot_token(session, 'register'))

            if User.query.filter_by(email=email).first():
                flash('อีเมลนี้ถูกใช้งานในระบบแล้ว กรุณาใช้อีเมลอื่น', 'danger')
                return render_template('auth/register.html', bot_token=issue_bot_token(session, 'register'))

            new_user = User(
                student_or_citizen_id=student_or_citizen_id,
                first_name=first_name,
                last_name=last_name,
                email=email,
                phone_number=phone_number,
                role=role if role in ['student', 'teacher'] else 'student',
                line_user_id=line_user_id,
                department=department
            )
            new_user.set_password(password)
            db.session.add(new_user)
            db.session.commit()
            auth_rate_limiter.reset(client_ip, 'register')

            # Welcome notification
            notification_service.send_notification(
                new_user,
                "🎉 ยินดีต้อนรับสู่ระบบยืม-คืน",
                f"สวัสดีคุณ {new_user.full_name} บัญชีของคุณได้รับการลงทะเบียนเรียบร้อยแล้ว สามารถเริ่มยื่นคำขอยืมวัสดุ/ครุภัณฑ์ได้ทันที",
                notif_type='info'
            )

            flash('ลงทะเบียนสำเร็จ! กรุณาเข้าสู่ระบบด้วยบัญชีของคุณ', 'success')
            return redirect(url_for('login'))

        return render_template('auth/register.html', bot_token=issue_bot_token(session, 'register'))

    @app.route('/logout')
    def logout():
        session.clear()
        flash('ออกจากระบบเรียบร้อยแล้ว', 'info')
        return redirect(url_for('login'))

    # -------------------------------------------------------------
    # SEO & SEARCH ENGINE INDEXING (Google, Bing, etc.)
    # -------------------------------------------------------------
    @app.route('/robots.txt')
    def robots_txt():
        return app.send_static_file('robots.txt')

    @app.route('/sitemap.xml')
    def sitemap_xml():
        host_url = request.host_url.rstrip('/')
        xml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url>
        <loc>{host_url}/</loc>
        <changefreq>daily</changefreq>
        <priority>1.0</priority>
    </url>
    <url>
        <loc>{host_url}/catalog</loc>
        <changefreq>daily</changefreq>
        <priority>0.9</priority>
    </url>
    <url>
        <loc>{host_url}/login</loc>
        <changefreq>monthly</changefreq>
        <priority>0.5</priority>
    </url>
</urlset>"""
        return Response(xml_content, mimetype='application/xml')

    # -------------------------------------------------------------
    # HOME / LANDING PAGE
    # -------------------------------------------------------------
    @app.route('/')
    def index():
        if 'user_id' in session:
            user = User.query.get(session['user_id'])
            if user:
                if user.role in ['admin', 'staff']:
                    return redirect(url_for('admin_requests'))
                return redirect(url_for('catalog'))
        return render_template('index.html')

    # -------------------------------------------------------------
    # CATALOG & BROWSING
    # -------------------------------------------------------------
    @app.route('/catalog')
    def catalog():
        search_query = request.args.get('q', '').strip()
        cat_id = request.args.get('category', type=int)
        item_type = request.args.get('type', '').strip()

        query = Equipment.query
        if search_query:
            safe_q = escape_like(search_query)
            query = query.filter(
                (Equipment.name.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.equipment_code.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.description.ilike(f'%{safe_q}%', escape='\\'))
            )
        if cat_id:
            query = query.filter_by(category_id=cat_id)
        if item_type:
            query = query.join(Category).filter(Category.type == item_type)

        items = query.order_by(Equipment.name.asc()).all()
        borrowable_items = Equipment.query.filter(
            Equipment.status == 'available', Equipment.available_quantity > 0
        ).order_by(Equipment.name.asc()).all()
        categories = Category.query.order_by(Category.category_name.asc()).all()

        return render_template('catalog.html', items=items, borrowable_items=borrowable_items,
                               categories=categories, search_query=search_query,
                               selected_cat=cat_id, item_type=item_type)

    class _DisplayRequestItem:
        """Read-only item projection for grouped borrow request display."""

        def __init__(self, item_id, request_id, equipment_id, quantity, equipment,
                     status='pending', approved_quantity=None, rejection_reason=None):
            self.item_id = item_id
            self.request_id = request_id
            self.equipment_id = equipment_id
            self.quantity = quantity
            self.equipment = equipment
            self.status = status or 'pending'
            self.approved_quantity = approved_quantity
            self.rejection_reason = rejection_reason

        @property
        def status_display(self):
            mapping = {
                'pending': 'รออนุมัติ',
                'approved': 'อนุมัติแล้ว',
                'rejected': 'ไม่อนุมัติ'
            }
            return mapping.get(self.status, self.status)

        @property
        def status_badge_class(self):
            mapping = {
                'pending': 'badge-warning',
                'approved': 'badge-success',
                'rejected': 'badge-danger'
            }
            return mapping.get(self.status, 'badge-secondary')

    class _GroupedBorrowRequest:
        """รวมคำขอยืมของผู้ใช้คนเดียวกันในวันเดียวกันและสถานะเดียวกันให้แสดงเป็นรายการเดียว"""

        def __init__(self, group):
            primary = group[0]
            self._primary = primary
            self.request_id = primary.request_id
            self.request_ids = [r.request_id for r in group]
            self.user_id = primary.user_id
            self.user = primary.user
            self.status = primary.status
            self.approved_by = primary.approved_by
            self.approver = getattr(primary, 'approver', None)

            dates = [r.request_date for r in group if r.request_date]
            self.request_date = max(dates) if dates else primary.request_date

            due_dates = [r.expected_return_date for r in group if r.expected_return_date]
            self.expected_return_date = max(due_dates) if due_dates else primary.expected_return_date

            purposes = []
            for r in group:
                text = (r.purpose or '').strip()
                if text and text not in purposes:
                    purposes.append(text)
            self.purpose = '; '.join(purposes)

            reasons = []
            for r in group:
                text = (r.rejection_reason or '').strip()
                if text and text not in reasons:
                    reasons.append(text)
            self.rejection_reason = '; '.join(reasons)

            raw_items = []
            for r in group:
                if r.items:
                    raw_items.extend(r.items)
                else:
                    raw_items.append(_DisplayRequestItem(
                        item_id=None,
                        request_id=r.request_id,
                        equipment_id=r.equipment_id,
                        quantity=r.quantity,
                        equipment=r.equipment,
                        status=r.status,
                        approved_quantity=(r.quantity if r.status == 'approved' else (0 if r.status == 'rejected' else None)),
                        rejection_reason=(r.rejection_reason if r.status == 'rejected' else None)
                    ))

            if primary.status == 'pending':
                self.items = raw_items
            else:
                merged_items = {}
                for item in raw_items:
                    item_status = getattr(item, 'status', None) or primary.status
                    item_reason = getattr(item, 'rejection_reason', None) or ''
                    merge_key = (item.equipment_id, item_status, item_reason)
                    if merge_key not in merged_items:
                        merged_items[merge_key] = _DisplayRequestItem(
                            item_id=getattr(item, 'item_id', None),
                            request_id=item.request_id,
                            equipment_id=item.equipment_id,
                            quantity=item.quantity,
                            equipment=item.equipment,
                            status=item_status,
                            approved_quantity=getattr(item, 'approved_quantity', None),
                            rejection_reason=item_reason or None
                        )
                    else:
                        merged_items[merge_key].quantity += item.quantity
                        if merged_items[merge_key].approved_quantity is not None or getattr(item, 'approved_quantity', None) is not None:
                            merged_items[merge_key].approved_quantity = (
                                (merged_items[merge_key].approved_quantity or 0) +
                                (getattr(item, 'approved_quantity', None) or 0)
                            )
                self.items = list(merged_items.values())

            self.equipment_id = self.items[0].equipment_id if self.items else primary.equipment_id
            self.equipment = self.items[0].equipment if self.items else primary.equipment
            self.quantity = sum(i.quantity for i in self.items) if self.items else sum(r.quantity for r in group)

            borrowings = []
            for r in group:
                if r.borrowings:
                    borrowings.extend(r.borrowings)
            self.borrowings = borrowings

        def __getattr__(self, name):
            return getattr(self._primary, name)

    def _ensure_group_request_items(reqs):
        """Ensure legacy requests inside a multi-request group have BorrowRequestItem rows."""
        if len(reqs) <= 1:
            return
        added = False
        for req in reqs:
            if not req.items:
                db.session.add(BorrowRequestItem(
                    request_id=req.request_id,
                    equipment_id=req.equipment_id,
                    quantity=req.quantity
                ))
                added = True
        if added:
            db.session.commit()

    def _group_requests_by_user_day(requests_list):
        """Group BorrowRequest rows by (user_id, request calendar date, status)."""
        grouped = {}
        ordered_keys = []
        for req in requests_list:
            req_day = req.request_date.date() if req.request_date else None
            key = (req.user_id, req_day, req.status)
            if key not in grouped:
                grouped[key] = []
                ordered_keys.append(key)
            grouped[key].append(req)

        result = []
        for key in ordered_keys:
            group = grouped[key]
            if len(group) == 1:
                result.append(group[0])
            else:
                if key[2] == 'pending':
                    _ensure_group_request_items(group)
                result.append(_GroupedBorrowRequest(group))
        return result

    def _get_same_day_pending_group(borrow_req):
        """Return all pending requests from the same user on the same calendar date."""
        req_day = borrow_req.request_date.date() if borrow_req.request_date else None
        candidates = BorrowRequest.query.filter_by(
            user_id=borrow_req.user_id, status='pending'
        ).order_by(BorrowRequest.request_date.asc()).all()
        same_day = [
            r for r in candidates
            if (r.request_date.date() if r.request_date else None) == req_day
        ]
        return same_day or [borrow_req]

    # -------------------------------------------------------------
    # REQUIREMENT 1: USER PROFILE (ดูข้อมูลส่วนตัวของตนเอง)
    # -------------------------------------------------------------
    @app.route('/profile')
    @login_required
    def profile():
        user = User.query.get(session['user_id'])
        if not user:
            session.clear()
            return redirect(url_for('login'))

        # User's borrow requests (grouped per day + status so same-day requests merge cleanly)
        raw_requests = BorrowRequest.query.filter_by(user_id=user.user_id).order_by(BorrowRequest.request_date.desc()).all()
        requests_list = _group_requests_by_user_day(raw_requests)
        
        # User's active borrowings (also grouped per borrow day for compact 2-step view)
        active_borrowings = Borrowing.query.filter_by(user_id=user.user_id).filter(
            Borrowing.status.in_(['borrowed', 'overdue'])
        ).order_by(Borrowing.borrow_date.desc(), Borrowing.due_date.asc()).all()
        grouped_active_borrowings = _group_borrowings_by_user_day(active_borrowings)

        # User's returned history (grouped per return day like admin recent returns)
        history_borrowings = Borrowing.query.filter_by(user_id=user.user_id, status='returned').order_by(Borrowing.borrow_date.desc()).all()
        user_returns = (
            ReturnRecord.query.join(Borrowing)
            .filter(Borrowing.user_id == user.user_id)
            .order_by(ReturnRecord.return_date.desc())
            .all()
        )
        grouped_history_returns = _group_returns_by_user_day(user_returns)

        # Stats
        stats = {
            'total_requests': len(requests_list),
            'active_borrowed': len(active_borrowings),
            'completed_returns': len(history_borrowings),
            'overdue_count': sum(1 for b in active_borrowings if b.is_overdue)
        }

        fine_rate = FineRate.query.filter_by(rate_type='คืนเกินกำหนด (ต่อวัน)').first()
        fine_per_day = fine_rate.amount_per_day if fine_rate else 100.0

        return render_template(
            'profile.html',
            user=user,
            requests_list=requests_list,
            active_borrowings=active_borrowings,
            grouped_active_borrowings=grouped_active_borrowings,
            history_borrowings=history_borrowings,
            grouped_history_returns=grouped_history_returns,
            stats=stats,
            fine_per_day=fine_per_day,
            cart_submitted=session.pop('borrow_request_submitted', False)
        )

    @app.route('/profile/update', methods=['POST'])
    @login_required
    def profile_update():
        flash('ข้อมูลส่วนตัวของผู้ใช้งานสามารถดูได้อย่างเดียว ไม่อนุญาตให้แก้ไขด้วยตนเองตามนโยบายระบบ', 'warning')
        return redirect(url_for('profile'))

    # -------------------------------------------------------------
    # BORROW REQUEST SUBMISSION (USER)
    # -------------------------------------------------------------
    @app.route('/borrow/request', methods=['POST'])
    @login_required
    def submit_borrow_request():
        equipment_ids = request.form.getlist('equipment_ids[]')
        quantities = request.form.getlist('quantities[]')
        # Preserve compatibility with existing clients that submit a single item.
        if not equipment_ids:
            equipment_ids = [request.form.get('equipment_id', '')]
            quantities = [request.form.get('quantity', '1')]
        expected_days = request.form.get('expected_days', 3, type=int)
        expected_date_str = request.form.get('expected_return_date')
        purpose = request.form.get('purpose', '').strip()

        requested = {}
        try:
            for index, raw_id in enumerate(equipment_ids):
                equipment_id = int(raw_id)
                quantity = int(quantities[index]) if index < len(quantities) else 0
                if equipment_id < 1 or quantity < 1:
                    raise ValueError
                requested[equipment_id] = requested.get(equipment_id, 0) + quantity
        except (TypeError, ValueError):
            flash('รายการอุปกรณ์หรือจำนวนที่ขอไม่ถูกต้อง กรุณาตรวจสอบแล้วลองใหม่', 'danger')
            return redirect(url_for('catalog'))

        if not requested:
            flash('กรุณาเลือกอุปกรณ์อย่างน้อย 1 รายการก่อนส่งคำขอ', 'warning')
            return redirect(url_for('catalog'))

        equipment_lines = []
        for equipment_id, quantity in requested.items():
            equipment = Equipment.query.get(equipment_id)
            if not equipment:
                flash('ไม่พบอุปกรณ์บางรายการในคำขอ กรุณาเลือกอุปกรณ์ใหม่อีกครั้ง', 'danger')
                return redirect(url_for('catalog'))
            if equipment.status != 'available' or equipment.available_quantity < quantity:
                flash(f'{equipment.name} มีของพร้อมให้ยืม {equipment.available_quantity} ชิ้น แต่ขอ {quantity} ชิ้น', 'danger')
                return redirect(url_for('catalog'))
            equipment_lines.append((equipment, quantity))

        now_utc = datetime.utcnow()
        today_date = now_utc.date()

        # Calculate return date
        if expected_date_str:
            try:
                expected_return_date = datetime.strptime(expected_date_str, '%Y-%m-%d')
                expected_return_date = expected_return_date.replace(hour=16, minute=30)
            except ValueError:
                expected_return_date = now_utc + timedelta(days=max(1, expected_days))
        else:
            expected_return_date = now_utc + timedelta(days=max(1, expected_days))

        # Check if the same user already has a pending request on the same calendar date
        pending_candidates = BorrowRequest.query.filter_by(
            user_id=session['user_id'], status='pending'
        ).order_by(BorrowRequest.request_date.desc()).all()
        existing_req = next(
            (r for r in pending_candidates if r.request_date and r.request_date.date() == today_date),
            None
        )

        is_merged = False
        if existing_req:
            is_merged = True
            if not existing_req.items:
                db.session.add(BorrowRequestItem(
                    request_id=existing_req.request_id,
                    equipment_id=existing_req.equipment_id,
                    quantity=existing_req.quantity,
                    status='pending'
                ))
                db.session.flush()

            existing_by_eq = {item.equipment_id: item for item in existing_req.items if item.status == 'pending'}
            for equipment, quantity in equipment_lines:
                already_qty = existing_by_eq[equipment.equipment_id].quantity if equipment.equipment_id in existing_by_eq else 0
                if equipment.available_quantity < already_qty + quantity:
                    flash(
                        f'{equipment.name} มีของพร้อมให้ยืม {equipment.available_quantity} ชิ้น '
                        f'(ในคำขอเดิมวันนี้มีแล้ว {already_qty} ชิ้น เพิ่มอีก {quantity} ชิ้นไม่ได้)',
                        'danger'
                    )
                    return redirect(url_for('catalog'))

            for equipment, quantity in equipment_lines:
                if equipment.equipment_id in existing_by_eq:
                    existing_by_eq[equipment.equipment_id].quantity += quantity
                else:
                    db.session.add(BorrowRequestItem(
                        request_id=existing_req.request_id,
                        equipment_id=equipment.equipment_id,
                        quantity=quantity,
                        status='pending'
                    ))

            existing_req.request_date = now_utc
            if purpose:
                existing_parts = [p.strip() for p in (existing_req.purpose or '').split(';') if p.strip()]
                if purpose not in existing_parts:
                    existing_parts.append(purpose)
                    existing_req.purpose = '; '.join(existing_parts)
            if expected_return_date and (not existing_req.expected_return_date or expected_return_date > existing_req.expected_return_date):
                existing_req.expected_return_date = expected_return_date

            borrow_req = existing_req
            record_audit('merge_submit', 'borrow_request', borrow_req.request_id, {
                'added_items': [{'equipment_id': equipment.equipment_id, 'quantity': quantity}
                                for equipment, quantity in equipment_lines]
            })
        else:
            borrow_req = BorrowRequest(
                user_id=session['user_id'],
                equipment_id=equipment_lines[0][0].equipment_id,
                quantity=equipment_lines[0][1],
                purpose=purpose,
                request_date=now_utc,
                expected_return_date=expected_return_date,
                status='pending'
            )
            db.session.add(borrow_req)
            db.session.flush()
            db.session.add_all(BorrowRequestItem(
                request_id=borrow_req.request_id,
                equipment_id=equipment.equipment_id,
                quantity=quantity
            ) for equipment, quantity in equipment_lines)
            record_audit('submit', 'borrow_request', borrow_req.request_id, {
                'items': [{'equipment_id': equipment.equipment_id, 'quantity': quantity}
                          for equipment, quantity in equipment_lines]
            })

        db.session.commit()

        # Send alert to staff users
        staff_users = User.query.filter(User.role.in_(['staff', 'admin'])).all()
        current_u = User.query.get(session['user_id'])
        notif_title = (
            f"📥 มีรายการยืมเพิ่มเติมในคำขอ #{borrow_req.request_id}"
            if is_merged else
            f"📥 มีคำขอยืมใหม่ #{borrow_req.request_id}"
        )
        for staff in staff_users:
            notification_service.send_notification(
                staff,
                notif_title,
                f"ผู้ยืม: {current_u.full_name} ({current_u.role_display})\n"
                f"รายการ: {'; '.join(f'{equipment.name} จำนวน {quantity}' for equipment, quantity in equipment_lines)}\n"
                f"วัตถุประสงค์: {purpose or 'ไม่ได้ระบุ'}\n"
                f"กรุณาตรวจสอบและกดอนุมัติที่หน้าจัดการคำขอยืม",
                notif_type='info'
            )

        session['borrow_request_submitted'] = True
        if is_merged:
            flash(f'เพิ่มรายการเข้าคำขอยืมเดิมของวันนี้ (#REQ-{borrow_req.request_id}) สำเร็จแล้ว!', 'success')
        else:
            flash('ยื่นคำขอยืมสำเร็จ! ระบบได้ส่งข้อมูลให้เจ้าหน้าที่ตรวจสอบและรอการอนุมัติแล้ว', 'success')
        return redirect(url_for('profile'))

    # -------------------------------------------------------------
    # REQUIREMENT 2: STAFF APPROVAL & NOTIFICATIONS (เจ้าหน้าที่กดอนุมัติ)
    # -------------------------------------------------------------
    @app.route('/admin/requests')
    @roles_required('admin', 'staff')
    def admin_requests():
        status_filter = request.args.get('status', 'pending')
        query = BorrowRequest.query
        if status_filter != 'all':
            query = query.filter_by(status=status_filter)
        
        raw_requests = query.order_by(BorrowRequest.request_date.desc()).all()
        requests_list = _group_requests_by_user_day(raw_requests)
        return render_template('admin/requests.html', requests_list=requests_list, current_filter=status_filter)

    @app.route('/admin/requests/<int:request_id>/decide', methods=['POST'])
    @roles_required('admin', 'staff')
    def decide_request(request_id):
        borrow_req = BorrowRequest.query.get_or_404(request_id)
        if borrow_req.status != 'pending':
            flash('คำขอยืมนี้ได้รับการดำเนินการครบทุกรายการแล้ว', 'warning')
            return redirect(url_for('admin_requests'))

        group_requests = _get_same_day_pending_group(borrow_req)
        _ensure_group_request_items(group_requests)
        for r in group_requests:
            if not r.items:
                db.session.add(BorrowRequestItem(
                    request_id=r.request_id,
                    equipment_id=r.equipment_id,
                    quantity=r.quantity,
                    status='pending'
                ))
        db.session.flush()

        pending_item_map = {}
        for r in group_requests:
            for item in r.items:
                if item.status == 'pending':
                    pending_item_map[item.item_id] = item

        raw_decisions = request.form.get('decisions_json', '')
        try:
            decisions = json.loads(raw_decisions) if raw_decisions else []
        except (TypeError, ValueError):
            decisions = []

        if not isinstance(decisions, list) or not decisions:
            flash('กรุณาเลือกอนุมัติหรือไม่อนุมัติอย่างน้อย 1 รายการก่อนยืนยัน', 'warning')
            return redirect(url_for('admin_requests'))

        default_reason = request.form.get('default_rejection_reason', '').strip()
        approved_entries = []
        rejected_entries = []
        eq_deductions = {}

        for entry in decisions:
            if not isinstance(entry, dict):
                continue
            try:
                item_id = int(entry.get('item_id'))
            except (TypeError, ValueError):
                continue
            item = pending_item_map.get(item_id)
            if not item:
                continue
            action = str(entry.get('decision', '')).strip().lower()
            if action == 'approved':
                try:
                    req_qty = int(entry.get('approved_quantity') or item.quantity)
                except (TypeError, ValueError):
                    req_qty = item.quantity
                if req_qty < 1 or req_qty > item.quantity:
                    flash(f'จำนวนที่อนุมัติของ {item.equipment.name} ต้องอยู่ระหว่าง 1 ถึง {item.quantity} ชิ้น', 'danger')
                    return redirect(url_for('admin_requests'))
                approved_entries.append((item, req_qty))
                eq_deductions[item.equipment_id] = eq_deductions.get(item.equipment_id, 0) + req_qty
            elif action == 'rejected':
                reason = str(entry.get('reason') or '').strip() or default_reason
                rejected_entries.append((item, reason))

        if not approved_entries and not rejected_entries:
            flash('กรุณาเลือกอนุมัติหรือไม่อนุมัติอย่างน้อย 1 รายการก่อนยืนยัน', 'warning')
            return redirect(url_for('admin_requests'))

        # Validate total stock availability for all items marked approved
        insufficient = []
        for eq_id, needed_qty in eq_deductions.items():
            eq = Equipment.query.get(eq_id)
            if not eq or eq.status != 'available' or eq.available_quantity < needed_qty:
                insufficient.append(
                    f'{eq.name if eq else "ไม่พบอุปกรณ์"} '
                    f'(พร้อม {eq.available_quantity if eq else 0}, ต้องการอนุมัติ {needed_qty})'
                )
        if insufficient:
            flash(f'ไม่สามารถอนุมัติบางรายการได้ เนื่องจากสต็อกไม่เพียงพอ: {", ".join(insufficient)}', 'danger')
            return redirect(url_for('admin_requests'))

        staff_user = User.query.get(session['user_id'])
        borrow_now = datetime.utcnow()
        req_map = {r.request_id: r for r in group_requests}

        # Apply approved items
        for item, req_qty in approved_entries:
            eq = item.equipment
            eq.available_quantity -= req_qty
            if eq.available_quantity == 0:
                eq.status = 'borrowed'
            item.status = 'approved'
            item.approved_quantity = req_qty
            item.rejection_reason = None
            parent_req = req_map.get(item.request_id, borrow_req)
            new_bw = Borrowing(
                request_id=parent_req.request_id,
                user_id=borrow_req.user_id,
                equipment_id=item.equipment_id,
                quantity=req_qty,
                borrow_date=borrow_now,
                due_date=parent_req.expected_return_date,
                status='borrowed'
            )
            db.session.add(new_bw)
            db.session.flush()
            _sync_borrowing_detail(new_bw, req_item=item, approved_by=staff_user.user_id)

        # Apply rejected items
        for item, reason in rejected_entries:
            item.status = 'rejected'
            item.approved_quantity = 0
            item.rejection_reason = reason or 'ไม่ผ่านการอนุมัติ'

        # Recompute parent BorrowRequest statuses in the same-day group
        for req_obj in group_requests:
            item_statuses = [it.status for it in req_obj.items]
            if any(st == 'pending' for st in item_statuses):
                req_obj.status = 'pending'
            elif any(st == 'approved' for st in item_statuses):
                req_obj.status = 'approved'
                req_obj.approved_by = staff_user.user_id
                rej_notes = [
                    f"{it.equipment.name}: {it.rejection_reason}"
                    for it in req_obj.items if it.status == 'rejected' and it.rejection_reason
                ]
                if rej_notes:
                    req_obj.rejection_reason = '; '.join(rej_notes)[:250]
            else:
                req_obj.status = 'rejected'
                req_obj.approved_by = staff_user.user_id
                rej_notes = [
                    (it.rejection_reason or '') for it in req_obj.items if it.status == 'rejected'
                ]
                unique_notes = [n for n in dict.fromkeys(x.strip() for x in rej_notes if x.strip())]
                req_obj.rejection_reason = ('; '.join(unique_notes) or default_reason or 'ไม่ผ่านการอนุมัติ')[:250]

        record_audit('decide', 'borrow_request', borrow_req.request_id, {
            'user_id': borrow_req.user_id,
            'group_request_ids': [r.request_id for r in group_requests],
            'approved': [{'item_id': it.item_id, 'equipment_id': it.equipment_id, 'quantity': q} for it, q in approved_entries],
            'rejected': [{'item_id': it.item_id, 'equipment_id': it.equipment_id, 'reason': rs} for it, rs in rejected_entries]
        })
        db.session.commit()

        # Notify borrower with exact per-item outcome
        summary_lines = [f"คำขอยืม #REQ-{borrow_req.request_id}"]
        if approved_entries:
            summary_lines.append(
                "✅ อนุมัติ: " + ", ".join(f"{it.equipment.name} ({q} ชิ้น)" for it, q in approved_entries)
            )
        if rejected_entries:
            summary_lines.append(
                "❌ ไม่อนุมัติ: " + ", ".join(
                    f"{it.equipment.name}" + (f" ({rs})" if rs else "") for it, rs in rejected_entries
                )
            )
        notification_service.send_notification(
            borrow_req.user,
            f"📋 ผลการพิจารณาคำขอยืม #REQ-{borrow_req.request_id}",
            "\n".join(summary_lines),
            notif_type='success' if approved_entries and not rejected_entries else ('warning' if approved_entries else 'danger')
        )

        flash(
            f'บันทึกผลการพิจารณาคำขอ #REQ-{borrow_req.request_id} สำเร็จ '
            f'(อนุมัติ {len(approved_entries)} รายการ, ไม่อนุมัติ {len(rejected_entries)} รายการ)',
            'success'
        )
        return redirect(url_for('admin_requests'))

    @app.route('/admin/requests/<int:request_id>/approve', methods=['POST'])
    @roles_required('admin', 'staff')
    def approve_request(request_id):
        borrow_req = BorrowRequest.query.get_or_404(request_id)
        if borrow_req.status != 'pending':
            flash('คำขอยืมนี้ได้รับการดำเนินการไปแล้ว', 'warning')
            return redirect(url_for('admin_requests'))

        group_requests = _get_same_day_pending_group(borrow_req)
        _ensure_group_request_items(group_requests)

        all_pending_items = []
        for req_obj in group_requests:
            if req_obj.items:
                all_pending_items.extend([it for it in req_obj.items if it.status == 'pending'])
            else:
                all_pending_items.append(BorrowRequestItem(
                    request_id=req_obj.request_id,
                    equipment_id=req_obj.equipment_id,
                    quantity=req_obj.quantity,
                    equipment=req_obj.equipment,
                    status='pending'
                ))

        selected_ids = request.form.getlist('approved_item_ids[]')
        request_items = all_pending_items
        rejected_items = []
        if selected_ids and any(item.item_id is not None for item in all_pending_items):
            allowed_ids = {int(x) for x in selected_ids if str(x).isdigit()}
            request_items = [item for item in all_pending_items if item.item_id in allowed_ids]
            rejected_items = [item for item in all_pending_items if item.item_id not in allowed_ids]
            if not request_items:
                flash('กรุณาเลือกรายการอุปกรณ์อย่างน้อย 1 รายการเพื่ออนุมัติ', 'warning')
                return redirect(url_for('admin_requests'))
        unavailable = [item for item in request_items
                       if not item.equipment or item.equipment.status != 'available'
                       or item.equipment.available_quantity < item.quantity]
        if unavailable:
            details = ', '.join(
                f'{item.equipment.name if item.equipment else "ไม่พบอุปกรณ์"} '
                f'(พร้อม {item.equipment.available_quantity if item.equipment else 0}, ขอ {item.quantity})'
                for item in unavailable
            )
            flash(f'ไม่สามารถอนุมัติคำขอทั้งชุดได้ เนื่องจากสต็อกไม่เพียงพอ: {details}', 'danger')
            return redirect(url_for('admin_requests'))

        staff_user = User.query.get(session['user_id'])

        # 1. Update stock and item status
        for item in request_items:
            equipment = item.equipment
            equipment.available_quantity -= item.quantity
            if equipment.available_quantity == 0:
                equipment.status = 'borrowed'
            item.status = 'approved'
            item.approved_quantity = item.quantity
        for item in rejected_items:
            item.status = 'rejected'
            item.approved_quantity = 0
            item.rejection_reason = 'ไม่ได้รับเลือกอนุมัติ'

        # 2. Update request status for the same-day group
        for req_obj in group_requests:
            req_obj.status = 'approved'
            req_obj.approved_by = staff_user.user_id

        # 3. Create active Borrowing record & linked BorrowingDetail
        borrow_now = datetime.utcnow()
        req_map = {r.request_id: r for r in group_requests}
        for item in request_items:
            new_bw = Borrowing(
                request_id=item.request_id or borrow_req.request_id,
                user_id=borrow_req.user_id,
                equipment_id=item.equipment_id,
                quantity=item.quantity,
                borrow_date=borrow_now,
                due_date=(req_map[item.request_id].expected_return_date if item.request_id in req_map else borrow_req.expected_return_date),
                status='borrowed'
            )
            db.session.add(new_bw)
            db.session.flush()
            _sync_borrowing_detail(new_bw, req_item=item, approved_by=staff_user.user_id)
        record_audit('approve', 'borrow_request', borrow_req.request_id, {
            'user_id': borrow_req.user_id,
            'group_request_ids': [r.request_id for r in group_requests],
            'items': [{'equipment_id': item.equipment_id, 'quantity': item.quantity}
                      for item in request_items]
        })
        db.session.commit()

        # 4. Trigger Automatic Notification (LINE, Email, In-app)
        notification_service.notify_request_approved(borrow_req, staff_user)

        flash(f'อนุมัติคำขอยืม #{borrow_req.request_id} ({borrow_req.user.full_name}) สำเร็จ และส่งข้อความแจ้งเตือนเรียบร้อยแล้ว!', 'success')
        return redirect(url_for('admin_requests'))

    @app.route('/admin/requests/<int:request_id>/reject', methods=['POST'])
    @roles_required('admin', 'staff')
    def reject_request(request_id):
        borrow_req = BorrowRequest.query.get_or_404(request_id)
        if borrow_req.status != 'pending':
            flash('คำขอยืมนี้ได้รับการดำเนินการไปแล้ว', 'warning')
            return redirect(url_for('admin_requests'))

        reason = request.form.get('rejection_reason', '').strip()
        staff_user = User.query.get(session['user_id'])
        group_requests = _get_same_day_pending_group(borrow_req)

        for req_obj in group_requests:
            req_obj.status = 'rejected'
            req_obj.rejection_reason = reason
            req_obj.approved_by = staff_user.user_id
            for item in (req_obj.items or []):
                if item.status == 'pending':
                    item.status = 'rejected'
                    item.approved_quantity = 0
                    item.rejection_reason = reason
        record_audit('reject', 'borrow_request', borrow_req.request_id, {
            'reason': reason,
            'group_request_ids': [r.request_id for r in group_requests]
        })
        db.session.commit()

        # Trigger Rejection Notification
        notification_service.notify_request_rejected(borrow_req, staff_user, reason)

        flash(f'ปฏิเสธคำขอยืม #{borrow_req.request_id} แล้ว พร้อมส่งข้อความแจ้งเตือนสาเหตุไปยังผู้ยืม', 'info')
        return redirect(url_for('admin_requests'))

    # -------------------------------------------------------------
    # AUTO-NUMBER GENERATORS (ระบบสร้างรหัสอัตโนมัติ)
    # -------------------------------------------------------------
    def generate_next_equipment_codes(count=1):
        """
        สร้างรหัสพัสดุ/ครุภัณฑ์ถัดไปอัตโนมัติ (Auto-number) ในรูปแบบ EQ-0001, EQ-0002...
        ตรวจจับตัวเลขสูงสุดจากรหัสที่มีอยู่เดิมในระบบเพื่อรับประกันว่าไม่ซ้ำและเรียงลำดับต่อเนื่อง
        """
        all_codes = [eq.equipment_code for eq in Equipment.query.all() if eq.equipment_code]
        max_num = 0
        pattern = re.compile(r'(\d+)$')
        for c in all_codes:
            m = pattern.search(c.strip())
            if m:
                try:
                    num = int(m.group(1))
                    if num > max_num:
                        max_num = num
                except ValueError:
                    pass

        generated = []
        curr = max_num + 1
        existing_set = set(all_codes)
        while len(generated) < count:
            candidate = f"EQ-{curr:04d}"
            if candidate not in existing_set:
                generated.append(candidate)
                existing_set.add(candidate)
            curr += 1
        return generated

    def generate_next_equipment_code():
        """สร้างรหัสพัสดุ/ครุภัณฑ์เดี่ยวถัดไป"""
        return generate_next_equipment_codes(1)[0]

    def generate_next_product_code():
        """
        สร้างรหัสสินค้าบริษัทคู่ค้าถัดไปอัตโนมัติ (Auto-number) ในรูปแบบ PRD-0001, PRD-0002...
        """
        all_codes = [p.product_code for p in SupplierProduct.query.all() if p.product_code]
        max_num = 0
        pattern = re.compile(r'(\d+)$')
        for c in all_codes:
            m = pattern.search(c.strip())
            if m:
                try:
                    num = int(m.group(1))
                    if num > max_num:
                        max_num = num
                except ValueError:
                    pass

        curr = max_num + 1
        existing_set = set(all_codes)
        while True:
            candidate = f"PRD-{curr:04d}"
            if candidate not in existing_set:
                return candidate
            curr += 1

    def generate_next_po_number():
        """
        สร้างเลขที่ใบสั่งซื้ออัตโนมัติ ในรูปแบบ PO-YYYYMM-XXXX
        """
        now_str = datetime.utcnow().strftime('%Y%m')
        prefix = f"PO-{now_str}-"
        matching = PurchaseOrder.query.filter(PurchaseOrder.po_number.like(f'{prefix}%')).all()
        max_num = 0
        for po in matching:
            suffix = po.po_number[len(prefix):]
            if suffix.isdigit():
                max_num = max(max_num, int(suffix))
        curr = max(len(matching) + 1, max_num + 1)
        while True:
            candidate = f"{prefix}{curr:04d}"
            if not PurchaseOrder.query.filter_by(po_number=candidate).first():
                return candidate
            curr += 1

    def generate_next_receipt_number(receipt_type='purchase'):
        """
        สร้างเลขที่ใบรับเข้าอัตโนมัติ ในรูปแบบ GR-YYYYMM-XXXX, DR-YYYYMM-XXXX ฯลฯ
        """
        now_str = datetime.utcnow().strftime('%Y%m')
        prefix = {'purchase': 'GR', 'direct': 'DR', 'donation': 'DN', 'transfer': 'TF'}.get(receipt_type, 'GR')
        pattern = f"{prefix}-{now_str}-"
        matching = GoodsReceipt.query.filter(GoodsReceipt.receipt_number.like(f'{pattern}%')).all()
        max_num = 0
        for gr in matching:
            suffix = gr.receipt_number[len(pattern):]
            if suffix.isdigit():
                max_num = max(max_num, int(suffix))
        curr = max(len(matching) + 1, max_num + 1)
        while True:
            candidate = f"{pattern}{curr:04d}"
            if not GoodsReceipt.query.filter_by(receipt_number=candidate).first():
                return candidate
            curr += 1

    @app.route('/api/equipment/next-code')
    @roles_required('admin', 'staff')
    def api_equipment_next_code():
        """API ส่งคืนรหัสครุภัณฑ์ถัดไปสำหรับ UI Pre-fill"""
        count = request.args.get('count', 1, type=int)
        if count > 1:
            codes = generate_next_equipment_codes(count)
            return jsonify({'success': True, 'next_codes': codes, 'next_code': codes[0]})
        code = generate_next_equipment_code()
        return jsonify({'success': True, 'next_code': code})

    @app.route('/api/products/next-code')
    @roles_required('admin', 'staff')
    def api_products_next_code():
        """API ส่งคืนรหัสสินค้าคู่ค้าถัดไปสำหรับ UI Pre-fill"""
        code = generate_next_product_code()
        return jsonify({'success': True, 'next_code': code})

    # -------------------------------------------------------------
    # REQUIREMENT 3 & 4: CRUD EQUIPMENT & IMAGE UPLOAD
    # -------------------------------------------------------------
    @app.route('/admin/equipment')
    @roles_required('admin', 'staff')
    def admin_equipment():
        search_query = request.args.get('q', '').strip()
        cat_id = request.args.get('category', type=int)

        query = Equipment.query
        if search_query:
            safe_q = escape_like(search_query)
            query = query.filter(
                (Equipment.name.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.equipment_code.ilike(f'%{safe_q}%', escape='\\'))
            )
        if cat_id:
            query = query.filter_by(category_id=cat_id)

        equipment_list = query.order_by(Equipment.equipment_id.desc()).all()
        categories = Category.query.all()
        locations = Location.query.all()
        next_equipment_code = generate_next_equipment_code()
        return render_template(
            'admin/equipment.html',
            equipment_list=equipment_list,
            categories=categories,
            locations=locations,
            search_query=search_query,
            selected_cat=cat_id,
            next_equipment_code=next_equipment_code
        )

    @app.route('/admin/equipment/<int:equipment_id>/qr.svg')
    @roles_required('admin', 'staff')
    def equipment_qr(equipment_id):
        equipment = Equipment.query.get_or_404(equipment_id)
        try:
            import qrcode
            from qrcode.image.svg import SvgPathImage
            qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M,
                               box_size=8, border=3)
            qr.add_data(f'EQ:{equipment.equipment_code}')
            qr.make(fit=True)
            image = qr.make_image(image_factory=SvgPathImage)
            output = io.BytesIO()
            image.save(output)
            return Response(output.getvalue(), mimetype='image/svg+xml', headers={
                'Content-Disposition': 'inline; filename="equipment-qr.svg"',
                'Cache-Control': 'private, max-age=3600'
            })
        except ImportError:
            return Response('QR code module is not installed', status=503, mimetype='text/plain')

    @app.route('/admin/equipment/add', methods=['POST'])
    @roles_required('admin', 'staff')
    def add_equipment():
        code = request.form.get('equipment_code', '').strip()
        name = request.form.get('name', '').strip()
        category_id = request.form.get('category_id', type=int)
        location_id = request.form.get('location_id', type=int)
        total_quantity = request.form.get('total_quantity', 1, type=int)
        status = request.form.get('status', 'available')
        description = request.form.get('description', '').strip()

        if not name or not category_id or not location_id:
            flash('กรุณากรอกชื่อ หมวดหมู่ และสถานที่จัดเก็บให้ครบถ้วน', 'danger')
            return redirect(url_for('admin_equipment'))

        # Auto-number fallback if empty
        if not code:
            code = generate_next_equipment_code()
        elif Equipment.query.filter_by(equipment_code=code).first():
            flash(f'รหัสพัสดุ/ครุภัณฑ์ {code} มีอยู่ในระบบแล้ว', 'danger')
            return redirect(url_for('admin_equipment'))

        # Handle Image Upload (Requirement 4)
        image_path = None
        if 'image' in request.files:
            file = request.files['image']
            if file and file.filename != '' and allowed_file(file.filename):
                filename = secure_filename(f"{int(datetime.utcnow().timestamp())}_{file.filename}")
                file.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
                image_path = f"uploads/{filename}"

        eq = Equipment(
            equipment_code=code,
            name=name,
            category_id=category_id,
            location_id=location_id,
            total_quantity=total_quantity,
            available_quantity=total_quantity,
            status=status,
            image_path=image_path,
            description=description
        )
        db.session.add(eq)
        db.session.flush()
        record_audit('equipment_created', 'equipment', eq.equipment_id, {
            'equipment_code': eq.equipment_code, 'quantity': eq.total_quantity
        })
        db.session.commit()

        flash(f'เพิ่มรายการ {name} (รหัส {code}) สำเร็จเรียบร้อยแล้ว', 'success')
        return redirect(url_for('admin_equipment'))

    @app.route('/admin/equipment/new')
    @roles_required('admin', 'staff')
    def new_equipment_page():
        categories = Category.query.order_by(Category.category_name.asc()).all()
        locations = Location.query.order_by(Location.location_name.asc()).all()
        next_equipment_code = generate_next_equipment_code()
        return render_template(
            'admin/equipment_new.html',
            categories=categories,
            locations=locations,
            next_equipment_code=next_equipment_code
        )

    @app.route('/admin/equipment/batch-add', methods=['POST'])
    @roles_required('admin', 'staff')
    def batch_add_equipment():
        codes = request.form.getlist('equipment_code[]')
        names = request.form.getlist('name[]')
        category_ids = request.form.getlist('category_id[]')
        location_ids = request.form.getlist('location_id[]')
        total_quantities = request.form.getlist('total_quantity[]')
        statuses = request.form.getlist('status[]')
        descriptions = request.form.getlist('description[]')

        images = request.files.getlist('image[]')

        added_count = 0
        duplicate_codes = []

        existing_codes_in_batch = set(eq.equipment_code for eq in Equipment.query.all() if eq.equipment_code)
        pattern = re.compile(r'(\d+)$')

        def get_batch_next_code():
            max_num = 0
            for c in existing_codes_in_batch:
                m = pattern.search(c.strip())
                if m:
                    try:
                        n = int(m.group(1))
                        if n > max_num:
                            max_num = n
                    except ValueError:
                        pass
            curr = max_num + 1
            while True:
                candidate = f"EQ-{curr:04d}"
                if candidate not in existing_codes_in_batch:
                    existing_codes_in_batch.add(candidate)
                    return candidate
                curr += 1

        for i in range(len(names)):
            name = names[i].strip() if i < len(names) else ''
            if not name:
                continue

            code = codes[i].strip() if i < len(codes) else ''
            if not code:
                code = get_batch_next_code()
            elif code in existing_codes_in_batch:
                duplicate_codes.append(code)
                continue
            else:
                existing_codes_in_batch.add(code)

            try:
                cat_id = int(category_ids[i]) if i < len(category_ids) and category_ids[i] else 1
            except (ValueError, TypeError):
                cat_id = 1

            try:
                loc_id = int(location_ids[i]) if i < len(location_ids) and location_ids[i] else 1
            except (ValueError, TypeError):
                loc_id = 1

            try:
                qty = int(total_quantities[i]) if i < len(total_quantities) and total_quantities[i] else 1
            except (ValueError, TypeError):
                qty = 1

            status = statuses[i] if i < len(statuses) and statuses[i] else 'available'
            desc = descriptions[i].strip() if i < len(descriptions) else ''

            image_path = None
            if i < len(images) and images[i] and images[i].filename != '' and allowed_file(images[i].filename):
                file = images[i]
                filename = secure_filename(f"{int(datetime.utcnow().timestamp())}_{i}_{file.filename}")
                file.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
                image_path = f"uploads/{filename}"

            eq = Equipment(
                equipment_code=code,
                name=name,
                category_id=cat_id,
                location_id=loc_id,
                total_quantity=qty,
                available_quantity=qty,
                status=status,
                image_path=image_path,
                description=desc
            )
            db.session.add(eq)
            added_count += 1

        if added_count > 0:
            db.session.commit()
            if duplicate_codes:
                flash(f'บันทึกข้อมูลทั้งหมดสำเร็จ {added_count} รายการ (ข้ามรหัสที่ซ้ำในระบบ: {", ".join(duplicate_codes)})', 'warning')
            else:
                flash(f'บันทึกข้อมูลวัสดุและครุภัณฑ์ทั้งหมด ({added_count} รายการ) สำเร็จเรียบร้อยแล้ว!', 'success')
        else:
            if duplicate_codes:
                flash(f'ไม่สามารถบันทึกได้ เนื่องจากรหัสพัสดุซ้ำในระบบ: {", ".join(duplicate_codes)}', 'danger')
            else:
                flash('ไม่พบข้อมูลที่จะบันทึก กรุณากรอกชื่อรายการอย่างน้อย 1 รายการ', 'warning')

        return redirect(url_for('admin_equipment'))

    @app.route('/admin/equipment/<int:equipment_id>/edit', methods=['POST'])
    @roles_required('admin', 'staff')
    def edit_equipment(equipment_id):
        eq = Equipment.query.get_or_404(equipment_id)
        eq.name = request.form.get('name', eq.name).strip()
        eq.category_id = request.form.get('category_id', eq.category_id, type=int)
        eq.location_id = request.form.get('location_id', eq.location_id, type=int)
        
        diff_total = request.form.get('total_quantity', eq.total_quantity, type=int) - eq.total_quantity
        eq.total_quantity += diff_total
        eq.available_quantity = max(0, eq.available_quantity + diff_total)

        eq.status = request.form.get('status', eq.status)
        eq.description = request.form.get('description', eq.description).strip()

        # Handle Image Upload (Requirement 4)
        if 'image' in request.files:
            file = request.files['image']
            if file and file.filename != '' and allowed_file(file.filename):
                filename = secure_filename(f"{int(datetime.utcnow().timestamp())}_{file.filename}")
                file.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
                eq.image_path = f"uploads/{filename}"

        record_audit('equipment_updated', 'equipment', eq.equipment_id, {
            'equipment_code': eq.equipment_code, 'available_quantity': eq.available_quantity,
            'total_quantity': eq.total_quantity
        })
        db.session.commit()
        flash(f'แก้ไขข้อมูล {eq.name} สำเร็จเรียบร้อยแล้ว', 'success')
        return redirect(url_for('admin_equipment'))

    @app.route('/admin/equipment/<int:equipment_id>/delete', methods=['POST'])
    @roles_required('admin')
    def delete_equipment(equipment_id):
        eq = Equipment.query.get_or_404(equipment_id)
        # Check if active borrowings exist
        active_b = Borrowing.query.filter_by(equipment_id=eq.equipment_id, status='borrowed').first()
        if active_b:
            flash('ไม่สามารถลบได้ เนื่องจากมีรายการที่กำลังถูกยืมอยู่ในขณะนี้', 'danger')
            return redirect(url_for('admin_equipment'))

        name = eq.name
        record_audit('equipment_deleted', 'equipment', eq.equipment_id, {'equipment_code': eq.equipment_code, 'name': name})
        db.session.delete(eq)
        db.session.commit()
        flash(f'ลบรายการ {name} ออกจากระบบเรียบร้อยแล้ว', 'info')
        return redirect(url_for('admin_equipment'))

    # -------------------------------------------------------------
    # REQUIREMENT 3: CRUD USERS (จัดการผู้ใช้งาน)
    # -------------------------------------------------------------
    @app.route('/admin/users')
    @roles_required('admin')
    def admin_users():
        search_query = request.args.get('q', '').strip()
        role_filter = request.args.get('role', '').strip()

        query = User.query
        if search_query:
            safe_q = escape_like(search_query)
            query = query.filter(
                (User.first_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.last_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.email.ilike(f'%{safe_q}%', escape='\\')) |
                (User.student_or_citizen_id.ilike(f'%{safe_q}%', escape='\\'))
            )
        if role_filter and role_filter in {'student', 'teacher', 'staff', 'admin'}:
            query = query.filter_by(role=role_filter)

        users_list = query.order_by(User.user_id.desc()).all()
        return render_template('admin/users.html', users_list=users_list, search_query=search_query, selected_role=role_filter)

    @app.route('/admin/users/add', methods=['POST'])
    @roles_required('admin')
    def add_user():
        student_or_citizen_id = request.form.get('student_or_citizen_id', '').strip()
        first_name = request.form.get('first_name', '').strip()
        last_name = request.form.get('last_name', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        phone_number = request.form.get('phone_number', '').strip()
        role = request.form.get('role', 'student').strip()
        department = request.form.get('department', '').strip()
        line_user_id = request.form.get('line_user_id', '').strip()

        if not student_or_citizen_id or not first_name or not last_name or not email:
            flash('กรุณากรอกรหัสประจำตัว ชื่อ-สกุล และอีเมลให้ครบถ้วน', 'danger')
            return redirect(url_for('admin_users'))

        if not password or len(password) < 6:
            flash('กรุณากำหนดรหัสผ่านอย่างน้อย 6 ตัวอักษร (ไม่อนุญาตให้ใช้รหัสผ่านว่างหรือค่าเริ่มต้นที่ไม่ปลอดภัย)', 'danger')
            return redirect(url_for('admin_users'))

        if role not in {'student', 'teacher', 'staff', 'admin'}:
            role = 'student'

        if User.query.filter_by(email=email).first():
            flash('อีเมลนี้มีอยู่ในระบบแล้ว', 'danger')
            return redirect(url_for('admin_users'))

        u = User(
            student_or_citizen_id=student_or_citizen_id,
            first_name=first_name,
            last_name=last_name,
            email=email,
            phone_number=phone_number,
            role=role,
            department=department,
            line_user_id=line_user_id
        )
        u.set_password(password)
        db.session.add(u)
        db.session.flush()
        record_audit('user_created', 'user', u.user_id, {'role': u.role})
        db.session.commit()

        flash(f'เพิ่มผู้ใช้งาน {u.full_name} ({u.role_display}) สำเร็จเรียบร้อยแล้ว', 'success')
        return redirect(url_for('admin_users'))

    @app.route('/admin/users/<int:user_id>/edit', methods=['POST'])
    @roles_required('admin')
    def edit_user(user_id):
        u = User.query.get_or_404(user_id)
        u.first_name = request.form.get('first_name', u.first_name).strip()
        u.last_name = request.form.get('last_name', u.last_name).strip()
        u.student_or_citizen_id = request.form.get('student_or_citizen_id', u.student_or_citizen_id).strip()
        u.phone_number = request.form.get('phone_number', u.phone_number).strip()
        requested_role = request.form.get('role', u.role).strip()
        if requested_role in {'student', 'teacher', 'staff', 'admin'}:
            u.role = requested_role
        u.department = request.form.get('department', u.department).strip()
        u.line_user_id = request.form.get('line_user_id', u.line_user_id).strip()

        new_password = request.form.get('new_password', '').strip()
        if new_password:
            if len(new_password) < 6:
                flash('รหัสผ่านใหม่ต้องมีความยาวอย่างน้อย 6 ตัวอักษร', 'danger')
                return redirect(url_for('admin_users'))
            u.set_password(new_password)

        record_audit('user_updated', 'user', u.user_id, {'role': u.role, 'password_changed': bool(new_password)})
        db.session.commit()
        flash(f'แก้ไขข้อมูลผู้ใช้ {u.full_name} เรียบร้อยแล้ว', 'success')
        return redirect(url_for('admin_users'))

    @app.route('/admin/users/<int:user_id>/delete', methods=['POST'])
    @roles_required('admin')
    def delete_user(user_id):
        if user_id == session.get('user_id'):
            flash('ไม่สามารถลบบัญชีของตนเองที่กำลังเข้าสู่ระบบอยู่ได้', 'danger')
            return redirect(url_for('admin_users'))

        u = User.query.get_or_404(user_id)
        name = u.full_name

        # 1. ตรวจสอบว่ามีรายการอุปกรณ์ที่กำลังยืมอยู่และยังไม่คืนหรือไม่
        active_bw_count = Borrowing.query.filter_by(user_id=u.user_id).filter(
            Borrowing.status.in_(['borrowed', 'overdue'])
        ).count()
        if active_bw_count > 0:
            flash(f'ไม่สามารถลบ {name} ได้ เนื่องจากยังมีรายการอุปกรณ์ที่กำลังยืมอยู่ {active_bw_count} รายการ กรุณาบันทึกการรับคืนอุปกรณ์เข้าคลังก่อนทำการลบ', 'danger')
            return redirect(url_for('admin_users'))

        force = request.form.get('force') == '1'

        # 2. ตรวจสอบประวัติธุรกรรมที่ผูกอยู่
        requests_count = BorrowRequest.query.filter_by(user_id=u.user_id).count()
        approved_count = BorrowRequest.query.filter_by(approved_by=u.user_id).count()
        borrowings_count = Borrowing.query.filter_by(user_id=u.user_id).count()
        returns_count = ReturnRecord.query.filter_by(received_by=u.user_id).count()
        fines_count = Fine.query.filter_by(issued_by=u.user_id).count()
        pos_count = PurchaseOrder.query.filter_by(created_by=u.user_id).count()
        goods_count = GoodsReceipt.query.filter_by(received_by=u.user_id).count()
        maint_count = Maintenance.query.filter_by(recorded_by=u.user_id).count()

        total_linked = (requests_count + approved_count + borrowings_count + 
                        returns_count + fines_count + pos_count + goods_count + maint_count)

        if total_linked > 0 and not force:
            reasons = []
            if borrowings_count > 0: reasons.append(f"ประวัติการยืม-คืน {borrowings_count} รายการ")
            if requests_count > 0: reasons.append(f"คำขอยืม {requests_count} รายการ")
            if approved_count > 0: reasons.append(f"เป็นผู้อนุมัติคำขอ {approved_count} รายการ")
            if pos_count > 0: reasons.append(f"เป็นผู้สร้างใบสั่งซื้อ {pos_count} รายการ")
            if returns_count > 0: reasons.append(f"เป็นผู้ตรวจรับคืน {returns_count} รายการ")
            if fines_count > 0: reasons.append(f"เป็นผู้ออกใบเสร็จค่าปรับ {fines_count} รายการ")

            flash(
                f'ไม่สามารถลบ {name} ได้ เนื่องจากมีประวัติธุรกรรมในระบบผูกอยู่ ({", ".join(reasons)}) '
                f'ตามมาตรฐานความปลอดภัยฐานข้อมูล (Foreign Key Constraint) หากต้องการลบจริงๆ ให้เลือกตัวเลือก "ลบประวัติที่เกี่ยวข้องทั้งหมด"',
                'warning'
            )
            return redirect(url_for('admin_users'))

        try:
            # ลบการแจ้งเตือนของผู้ใช้
            Notification.query.filter_by(user_id=u.user_id).delete()

            if force:
                # กรณีที่ผู้ใช้เป็นเจ้าหน้าที่ที่เคยอนุมัติ/รับของ ให้โอนย้ายไปยังแอดมินคนอื่น เพื่อไม่ให้เอกสารเสีย
                another_admin = User.query.filter(User.role == 'admin', User.user_id != u.user_id).first()
                fallback_admin_id = another_admin.user_id if another_admin else None

                BorrowRequest.query.filter_by(approved_by=u.user_id).update({'approved_by': fallback_admin_id})
                ReturnRecord.query.filter_by(received_by=u.user_id).update({'received_by': fallback_admin_id})
                Fine.query.filter_by(issued_by=u.user_id).update({'issued_by': fallback_admin_id})
                PurchaseOrder.query.filter_by(created_by=u.user_id).update({'created_by': fallback_admin_id})
                GoodsReceipt.query.filter_by(received_by=u.user_id).update({'received_by': fallback_admin_id})
                Maintenance.query.filter_by(recorded_by=u.user_id).update({'recorded_by': fallback_admin_id})

                # ลบประวัติการยืมและคำขอของผู้ใช้นี้
                for bw in Borrowing.query.filter_by(user_id=u.user_id).all():
                    if bw.return_record:
                        if bw.return_record.fine:
                            db.session.delete(bw.return_record.fine)
                        db.session.delete(bw.return_record)
                    db.session.delete(bw)

                for br in BorrowRequest.query.filter_by(user_id=u.user_id).all():
                    db.session.delete(br)

            record_audit('user_deleted', 'user', u.user_id, {'role': u.role})
            db.session.delete(u)
            db.session.commit()
            flash(f'ลบผู้ใช้งาน {name} ออกจากระบบเรียบร้อยแล้ว', 'success')
        except Exception as e:
            db.session.rollback()
            flash(f'เกิดข้อผิดพลาดในการลบผู้ใช้งาน {name}: มีข้อมูลประวัติการยืมหรือเอกสารในระบบผูกอยู่ (MySQL Foreign Key Constraint)', 'danger')

        return redirect(url_for('admin_users'))

    # -------------------------------------------------------------
    # REQUIREMENT 3: CRUD CATEGORIES (เพิ่มประเภทใหม่ได้)
    # -------------------------------------------------------------
    @app.route('/admin/categories')
    @roles_required('admin', 'staff')
    def admin_categories():
        categories = Category.query.all()
        return render_template('admin/categories.html', categories=categories)

    @app.route('/admin/categories/add', methods=['POST'])
    @roles_required('admin', 'staff')
    def add_category():
        category_name = request.form.get('category_name', '').strip()
        cat_type = request.form.get('type', 'durable_goods')
        if not category_name:
            flash('กรุณาระบุชื่อหมวดหมู่/ประเภท', 'danger')
            return redirect(url_for('admin_categories'))

        cat = Category(category_name=category_name, type=cat_type)
        db.session.add(cat)
        db.session.commit()
        flash(f'เพิ่มประเภทใหม่ "{category_name}" สำเร็จเรียบร้อยแล้ว', 'success')
        return redirect(url_for('admin_categories'))

    @app.route('/admin/categories/<int:category_id>/edit', methods=['POST'])
    @roles_required('admin', 'staff')
    def edit_category(category_id):
        cat = Category.query.get_or_404(category_id)
        cat.category_name = request.form.get('category_name', cat.category_name).strip()
        cat.type = request.form.get('type', cat.type)
        db.session.commit()
        flash(f'แก้ไขประเภท "{cat.category_name}" เรียบร้อยแล้ว', 'success')
        return redirect(url_for('admin_categories'))

    @app.route('/admin/categories/<int:category_id>/delete', methods=['POST'])
    @roles_required('admin')
    def delete_category(category_id):
        cat = Category.query.get_or_404(category_id)
        if cat.equipment_list:
            flash(f'ไม่สามารถลบประเภท "{cat.category_name}" ได้ เนื่องจากมีรายการวัสดุ/ครุภัณฑ์ผูกอยู่', 'danger')
            return redirect(url_for('admin_categories'))
        name = cat.category_name
        db.session.delete(cat)
        db.session.commit()
        flash(f'ลบประเภท "{name}" สำเร็จแล้ว', 'info')
        return redirect(url_for('admin_categories'))

    # -------------------------------------------------------------
    # CRUD LOCATIONS & MASTER DATA
    # -------------------------------------------------------------
    @app.route('/admin/locations')
    @roles_required('admin', 'staff')
    def admin_locations():
        locations = Location.query.all()
        return render_template('admin/locations.html', locations=locations)

    @app.route('/admin/locations/add', methods=['POST'])
    @roles_required('admin', 'staff')
    def add_location():
        name = request.form.get('location_name', '').strip()
        desc = request.form.get('description', '').strip()
        if not name:
            flash('กรุณาระบุชื่อสถานที่จัดเก็บ', 'danger')
            return redirect(url_for('admin_locations'))
        loc = Location(location_name=name, description=desc)
        db.session.add(loc)
        db.session.commit()
        flash(f'เพิ่มสถานที่จัดเก็บ "{name}" สำเร็จ', 'success')
        return redirect(url_for('admin_locations'))

    @app.route('/admin/locations/<int:location_id>/edit', methods=['POST'])
    @roles_required('admin', 'staff')
    def edit_location(location_id):
        loc = Location.query.get_or_404(location_id)
        loc.location_name = request.form.get('location_name', loc.location_name).strip()
        loc.description = request.form.get('description', loc.description).strip()
        db.session.commit()
        flash(f'แก้ไขสถานที่จัดเก็บ "{loc.location_name}" เรียบร้อยแล้ว', 'success')
        return redirect(url_for('admin_locations'))

    @app.route('/admin/locations/<int:location_id>/delete', methods=['POST'])
    @roles_required('admin')
    def delete_location(location_id):
        loc = Location.query.get_or_404(location_id)
        if loc.equipment_list:
            flash(f'ไม่สามารถลบสถานที่ "{loc.location_name}" ได้เนื่องจากมีอุปกรณ์จัดเก็บอยู่', 'danger')
            return redirect(url_for('admin_locations'))
        name = loc.location_name
        db.session.delete(loc)
        db.session.commit()
        flash(f'ลบสถานที่ "{name}" สำเร็จแล้ว', 'info')
        return redirect(url_for('admin_locations'))

    # -------------------------------------------------------------
    # RETURNS & FINES (การรับคืนอุปกรณ์และการคำนวณค่าปรับ)
    # -------------------------------------------------------------
    def _apply_date_range_filter(query, date_col, start_str, end_str):
        """Filter a SQLAlchemy query inclusively by YYYY-MM-DD start/end date bounds."""
        if start_str:
            try:
                start_dt = datetime.strptime(start_str, '%Y-%m-%d')
                query = query.filter(date_col >= start_dt)
            except ValueError:
                pass
        if end_str:
            try:
                end_dt = datetime.strptime(end_str, '%Y-%m-%d') + timedelta(days=1)
                query = query.filter(date_col < end_dt)
            except ValueError:
                pass
        return query

    class _GroupedBorrowing:
        """รวมรายการอุปกรณ์ที่กำลังยืมของผู้ใช้คนเดียวกันในวันเดียวกันให้แสดงเป็นกลุ่มเดียว"""

        def __init__(self, group):
            primary = group[0]
            self.group_id = f"{primary.user_id}_{(primary.borrow_date.strftime('%Y%m%d') if primary.borrow_date else 'none')}"
            self.primary_borrow_id = primary.borrow_id
            self.request_id = primary.request_id
            self.user_id = primary.user_id
            self.user = primary.user
            self.items = group
            self.borrow_date = max((b.borrow_date for b in group if b.borrow_date), default=primary.borrow_date)
            self.due_date = min((b.due_date for b in group if b.due_date), default=primary.due_date)
            self.total_quantity = sum(b.quantity for b in group)
            self.is_overdue = any(b.is_overdue for b in group)
            now_utc = datetime.utcnow()
            max_late = 0
            for b in group:
                if b.is_overdue:
                    diff = now_utc - b.due_date
                    ld = max(1, diff.days + (1 if diff.seconds > 3600 else 0))
                    if ld > max_late:
                        max_late = ld
            self.max_late_days = max_late

    class _GroupedReturnRecord:
        """รวมรายการรับคืนล่าสุดของผู้ยืมคนเดียวกันในวันเดียวกันให้คลิกดูรายละเอียดและพิมพ์เอกสารได้ในที่เดียว"""

        def __init__(self, group):
            primary = group[0]
            self.group_id = f"ret_{primary.borrowing.user_id}_{(primary.return_date.strftime('%Y%m%d') if primary.return_date else 'none')}"
            self.primary_return_id = primary.return_id
            self.user = primary.borrowing.user
            self.items = group
            self.return_date = max((r.return_date for r in group if r.return_date), default=primary.return_date)
            self.total_quantity = sum(r.borrowing.quantity for r in group)
            self.total_fine = sum((r.fine.total_fine if r.fine else 0.0) for r in group)
            self.has_unpaid = any((r.fine and r.fine.payment_status != 'paid') for r in group)
            self.has_damage = any(r.condition_status in ('damaged', 'lost') for r in group)
            self.max_late_days = max((r.late_days or 0 for r in group), default=0)
            receivers = []
            for r in group:
                if r.receiver and r.receiver.full_name not in receivers:
                    receivers.append(r.receiver.full_name)
            self.receiver_names = ', '.join(receivers) if receivers else '-'

    def _group_returns_by_user_day(returns_list):
        """Group ReturnRecord rows by (user_id, return calendar date)."""
        grouped = {}
        ordered_keys = []
        for ret in returns_list:
            if not ret.borrowing:
                continue
            r_day = ret.return_date.date() if ret.return_date else None
            key = (ret.borrowing.user_id, r_day)
            if key not in grouped:
                grouped[key] = []
                ordered_keys.append(key)
            grouped[key].append(ret)
        return [_GroupedReturnRecord(grouped[k]) for k in ordered_keys]

    def _group_borrowings_by_user_day(borrowings_list):
        """Group active Borrowing rows by (user_id, borrow calendar date)."""
        grouped = {}
        ordered_keys = []
        for bw in borrowings_list:
            b_day = bw.borrow_date.date() if bw.borrow_date else None
            key = (bw.user_id, b_day)
            if key not in grouped:
                grouped[key] = []
                ordered_keys.append(key)
            grouped[key].append(bw)
        return [_GroupedBorrowing(grouped[k]) for k in ordered_keys]

    def _process_single_return(borrowing, return_qty, condition_status, damage_fine,
                               payment_method, payment_status, staff_user, return_time, rate_per_day):
        """Process a full or partial return for one Borrowing row and return (return_record, fine_record)."""
        if return_qty < borrowing.quantity:
            borrowing.quantity -= return_qty
            target_borrowing = Borrowing(
                request_id=borrowing.request_id,
                user_id=borrowing.user_id,
                equipment_id=borrowing.equipment_id,
                quantity=return_qty,
                borrow_date=borrowing.borrow_date,
                due_date=borrowing.due_date,
                status='returned'
            )
            db.session.add(target_borrowing)
            db.session.flush()
        else:
            target_borrowing = borrowing
            target_borrowing.status = 'returned'

        late_days = 0
        late_fine = 0.0
        if return_time > target_borrowing.due_date:
            diff = return_time - target_borrowing.due_date
            late_days = max(1, diff.days + (1 if diff.seconds > 3600 else 0))
            late_fine = late_days * rate_per_day

        total_fine = late_fine + max(0.0, damage_fine or 0.0)

        return_record = ReturnRecord(
            borrow_id=target_borrowing.borrow_id,
            return_date=return_time,
            condition_status=condition_status,
            late_days=late_days,
            received_by=staff_user.user_id
        )
        db.session.add(return_record)
        db.session.flush()
        if target_borrowing is not borrowing:
            _sync_borrowing_detail(borrowing)
        _sync_borrowing_detail(target_borrowing, return_record=return_record)

        equipment = target_borrowing.equipment
        if condition_status != 'lost':
            equipment.available_quantity += return_qty
            if condition_status == 'damaged':
                equipment.status = 'damaged'
            elif equipment.available_quantity > 0 and equipment.status == 'borrowed':
                equipment.status = 'available'

        record_audit('return', 'borrowing', target_borrowing.borrow_id, {
            'equipment_id': equipment.equipment_id,
            'returned_qty': return_qty,
            'condition': condition_status,
            'late_days': late_days,
            'fine_total': total_fine
        })

        fine_record = None
        if total_fine > 0:
            receipt_no = f"REC-{datetime.now().strftime('%Y%m%d')}-{return_record.return_id:04d}"
            fine_record = Fine(
                return_id=return_record.return_id,
                receipt_number=receipt_no,
                late_fine=late_fine,
                damage_fine=max(0.0, damage_fine or 0.0),
                total_fine=total_fine,
                payment_method=payment_method,
                payment_status=payment_status,
                paid_at=return_time if payment_status == 'paid' else None,
                issued_by=staff_user.user_id
            )
            db.session.add(fine_record)

        return target_borrowing, return_record, fine_record, total_fine

    @app.route('/admin/returns/decide', methods=['POST'])
    @roles_required('admin', 'staff')
    def decide_returns():
        raw_returns = request.form.get('returns_json', '')
        try:
            items_payload = json.loads(raw_returns) if raw_returns else []
        except (TypeError, ValueError):
            items_payload = []

        if not isinstance(items_payload, list) or not items_payload:
            flash('กรุณาเลือกรายการอุปกรณ์อย่างน้อย 1 รายการเพื่อรับคืน', 'warning')
            return redirect(url_for('admin_returns'))

        payment_method = request.form.get('payment_method', 'cash')
        payment_status = request.form.get('payment_status', 'unpaid')
        if payment_method not in ('cash', 'transfer'):
            payment_method = 'cash'
        if payment_status not in ('paid', 'unpaid'):
            payment_status = 'unpaid'

        staff_user = User.query.get(session['user_id'])
        return_time = datetime.utcnow()
        fr = FineRate.query.filter_by(rate_type='คืนเกินกำหนด (ต่อวัน)').first()
        rate_per_day = fr.amount_per_day if fr else 100.0

        processed = []
        created_fines = []
        notifications_queue = []

        for entry in items_payload:
            if not isinstance(entry, dict):
                continue
            try:
                borrow_id = int(entry.get('borrow_id'))
            except (TypeError, ValueError):
                continue
            borrowing = Borrowing.query.get(borrow_id)
            if not borrowing or borrowing.status not in ('borrowed', 'overdue'):
                continue

            try:
                return_qty = int(entry.get('return_qty') or borrowing.quantity)
            except (TypeError, ValueError):
                return_qty = borrowing.quantity
            if return_qty < 1 or return_qty > borrowing.quantity:
                flash(f'จำนวนรับคืนของ {borrowing.equipment.name} ต้องอยู่ระหว่าง 1 ถึง {borrowing.quantity} ชิ้น', 'danger')
                db.session.rollback()
                return redirect(url_for('admin_returns'))

            condition_status = str(entry.get('condition_status') or 'normal').strip()
            if condition_status not in ('normal', 'damaged', 'lost'):
                condition_status = 'normal'
            try:
                damage_fine = max(0.0, float(entry.get('damage_fine') or 0.0))
            except (TypeError, ValueError):
                damage_fine = 0.0

            target_bw, ret_rec, fine_rec, total_fine = _process_single_return(
                borrowing, return_qty, condition_status, damage_fine,
                payment_method, payment_status, staff_user, return_time, rate_per_day
            )
            processed.append((target_bw, return_qty))
            if fine_rec:
                created_fines.append(fine_rec)
            notifications_queue.append((target_bw, ret_rec, total_fine))

        if not processed:
            flash('ไม่พบรายการที่สามารถบันทึกการรับคืนได้', 'warning')
            db.session.rollback()
            return redirect(url_for('admin_returns'))

        db.session.commit()

        for target_bw, ret_rec, total_fine in notifications_queue:
            notification_service.notify_return_completed(target_bw, ret_rec, staff_user, total_fine)

        borrower_name = processed[0][0].user.full_name
        total_pcs = sum(q for _, q in processed)
        flash(
            f'บันทึกการรับคืนสำเร็จ {len(processed)} รายการ ({total_pcs} ชิ้น) ของ {borrower_name}'
            + (f' • ออกใบเสร็จค่าปรับ {len(created_fines)} ฉบับ' if created_fines else ''),
            'success'
        )
        if len(created_fines) == 1:
            return redirect(url_for('fine_receipt', fine_id=created_fines[0].fine_id))
        return redirect(url_for('admin_returns'))

    @app.route('/admin/returns', methods=['GET', 'POST'])
    @roles_required('admin', 'staff')
    def admin_returns():
        if request.method == 'POST':
            borrow_id = request.form.get('borrow_id', type=int)
            condition_status = request.form.get('condition_status', 'normal')
            damage_fine = request.form.get('damage_fine', 0.0, type=float)
            payment_method = request.form.get('payment_method', 'cash')
            payment_status = request.form.get('payment_status', 'unpaid')

            borrowing = Borrowing.query.get_or_404(borrow_id)
            if borrowing.status not in ('borrowed', 'overdue'):
                flash('รายการนี้ถูกบันทึกการรับคืนไปแล้ว', 'warning')
                return redirect(url_for('admin_returns'))

            return_qty = request.form.get('return_qty', type=int) or borrowing.quantity
            if return_qty < 1 or return_qty > borrowing.quantity:
                flash(f'จำนวนรับคืนต้องอยู่ระหว่าง 1 ถึง {borrowing.quantity} ชิ้น', 'danger')
                return redirect(url_for('admin_returns'))

            staff_user = User.query.get(session['user_id'])
            return_time = datetime.utcnow()
            fr = FineRate.query.filter_by(rate_type='คืนเกินกำหนด (ต่อวัน)').first()
            rate_per_day = fr.amount_per_day if fr else 100.0

            target_bw, return_record, fine_record, total_fine = _process_single_return(
                borrowing, return_qty, condition_status, damage_fine,
                payment_method, payment_status, staff_user, return_time, rate_per_day
            )
            db.session.commit()

            # Notify borrower
            notification_service.notify_return_completed(target_bw, return_record, staff_user, total_fine)

            flash(f'บันทึกการรับคืนรายการ {target_bw.equipment.name} เรียบร้อยแล้ว (ผู้ยืม: {target_bw.user.full_name})', 'success')
            if fine_record:
                return redirect(url_for('fine_receipt', fine_id=fine_record.fine_id))
            return redirect(url_for('admin_returns'))

        # GET method
        search_q = request.args.get('q', '').strip()
        start_date = request.args.get('start_date', '').strip()
        end_date = request.args.get('end_date', '').strip()

        query = Borrowing.query.filter(Borrowing.status.in_(['borrowed', 'overdue']))
        if search_q:
            safe_q = escape_like(search_q)
            query = query.join(User).join(Equipment).filter(
                (User.first_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.last_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.student_or_citizen_id.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.name.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.equipment_code.ilike(f'%{safe_q}%', escape='\\'))
            )
        query = _apply_date_range_filter(query, Borrowing.borrow_date, start_date, end_date)

        active_borrowings = query.order_by(Borrowing.borrow_date.desc()).all()
        grouped_borrowings = _group_borrowings_by_user_day(active_borrowings)

        ret_query = ReturnRecord.query
        if search_q:
            safe_q = escape_like(search_q)
            ret_query = ret_query.join(Borrowing).join(User).join(Equipment).filter(
                (User.first_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.last_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.student_or_citizen_id.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.name.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.equipment_code.ilike(f'%{safe_q}%', escape='\\'))
            )
        ret_query = _apply_date_range_filter(ret_query, ReturnRecord.return_date, start_date, end_date)
        ret_limit = None if (start_date or end_date or search_q) else 100
        recent_returns = (
            ret_query.order_by(ReturnRecord.return_date.desc()).limit(ret_limit).all()
            if ret_limit else
            ret_query.order_by(ReturnRecord.return_date.desc()).all()
        )
        grouped_recent_returns = _group_returns_by_user_day(recent_returns)[:15]
        fr = FineRate.query.filter_by(rate_type='คืนเกินกำหนด (ต่อวัน)').first()
        fine_per_day = fr.amount_per_day if fr else 100.0

        return render_template(
            'admin/returns.html',
            active_borrowings=active_borrowings,
            grouped_borrowings=grouped_borrowings,
            recent_returns=recent_returns,
            grouped_recent_returns=grouped_recent_returns,
            fine_per_day=fine_per_day,
            search_q=search_q,
            start_date=start_date,
            end_date=end_date
        )

    # -------------------------------------------------------------
    # RECEIPT & FINES VIEW
    # -------------------------------------------------------------
    @app.route('/admin/fines')
    @roles_required('admin', 'staff')
    def admin_fines():
        fines_list = Fine.query.order_by(Fine.fine_id.desc()).all()
        fine_rate = FineRate.query.filter_by(rate_type='คืนเกินกำหนด (ต่อวัน)').first()
        return render_template('admin/fines.html', fines_list=fines_list, fine_rate=fine_rate)

    @app.route('/admin/fines/<int:fine_id>/pay', methods=['POST'])
    @roles_required('admin', 'staff')
    def pay_fine(fine_id):
        fine = Fine.query.get_or_404(fine_id)
        payment_method = request.form.get('payment_method', 'cash')
        fine.payment_status = 'paid'
        fine.payment_method = payment_method
        fine.paid_at = datetime.utcnow()
        record_audit('payment_recorded', 'fine', fine.fine_id, {
            'receipt_number': fine.receipt_number, 'amount': fine.total_fine,
            'payment_method': payment_method
        })
        db.session.commit()
        flash(f'บันทึกการชำระเงินใบเสร็จเลขที่ {fine.receipt_number} สำเร็จแล้ว', 'success')
        return redirect(url_for('fine_receipt', fine_id=fine.fine_id))

    @app.route('/admin/fines/receipt/<int:fine_id>')
    @login_required
    def fine_receipt(fine_id):
        fine = Fine.query.get_or_404(fine_id)
        # Security check: User can only view their own receipt, Staff/Admin can view all
        current_u = User.query.get(session['user_id'])
        if current_u.role in ['student', 'teacher'] and fine.return_record.borrowing.user_id != current_u.user_id:
            abort(403)
        return render_template('admin/receipt.html', fine=fine)

    # -------------------------------------------------------------
    # PRINT DOCUMENTS (เอกสารพิมพ์)
    # -------------------------------------------------------------
    @app.route('/admin/borrowings/<int:borrow_id>/permit')
    @app.route('/borrow/permit/<int:borrow_id>')
    @login_required
    def borrow_permit(borrow_id):
        """ใบยืม / ใบอนุญาตยืมวัสดุและครุภัณฑ์ สำหรับผู้ยืมและเจ้าหน้าที่/ผู้ดูแลดูและพิมพ์"""
        borrowing = Borrowing.query.get_or_404(borrow_id)
        current_u = User.query.get(session['user_id'])
        if current_u.role not in ('admin', 'staff') and borrowing.user_id != current_u.user_id:
            abort(403)

        b_day = borrowing.borrow_date.date() if borrowing.borrow_date else None
        same_day_borrowings = [
            b for b in Borrowing.query.filter_by(user_id=borrowing.user_id).order_by(Borrowing.borrow_id.asc()).all()
            if (b.borrow_date.date() if b.borrow_date else None) == b_day
        ] or [borrowing]

        purposes = []
        approver = borrowing.borrow_request.approver if borrowing.borrow_request else None
        for b in same_day_borrowings:
            if b.borrow_request:
                text_p = (b.borrow_request.purpose or '').strip()
                if text_p and text_p not in purposes:
                    purposes.append(text_p)
                if not approver and b.borrow_request.approver:
                    approver = b.borrow_request.approver

        borrow_items = [{
            'equipment': b.equipment,
            'quantity': b.quantity,
            'status_display': b.status_display,
            'due_date': b.due_date
        } for b in same_day_borrowings]

        back_url = url_for('admin_requests') if current_u.role in ('admin', 'staff') else url_for('profile')
        return render_template(
            'admin/borrow_permit.html',
            borrowing=borrowing,
            borrower=borrowing.user,
            borrow_items=borrow_items,
            total_quantity=sum(i['quantity'] for i in borrow_items),
            borrow_date=borrowing.borrow_date,
            due_date=max((b.due_date for b in same_day_borrowings if b.due_date), default=borrowing.due_date),
            purpose='; '.join(purposes) if purposes else 'ไม่ระบุวัตถุประสงค์',
            approver=approver,
            doc_number=f"BF-{borrowing.borrow_id:05d}",
            doc_title='ใบยืม / ใบอนุญาตยืมวัสดุ / ครุภัณฑ์',
            doc_date_label='วันที่ยืม/อนุมัติ',
            back_url=back_url
        )

    @app.route('/requests/<int:request_id>/permit')
    @login_required
    def request_borrow_permit(request_id):
        """ดูและพิมพ์ใบยืมจากคำขอยืม (รองรับทั้งผู้ยืมและเจ้าหน้าที่/ผู้ดูแล)"""
        borrow_req = BorrowRequest.query.get_or_404(request_id)
        current_u = User.query.get(session['user_id'])
        if current_u.role not in ('admin', 'staff') and borrow_req.user_id != current_u.user_id:
            abort(403)

        req_day = borrow_req.request_date.date() if borrow_req.request_date else None
        same_day_reqs = [
            r for r in BorrowRequest.query.filter_by(
                user_id=borrow_req.user_id, status=borrow_req.status
            ).order_by(BorrowRequest.request_id.asc()).all()
            if (r.request_date.date() if r.request_date else None) == req_day
        ] or [borrow_req]

        linked_borrowings = []
        for r in same_day_reqs:
            linked_borrowings.extend(r.borrowings or [])

        if linked_borrowings:
            return redirect(url_for('borrow_permit', borrow_id=linked_borrowings[0].borrow_id))

        purposes = []
        borrow_items = []
        for r in same_day_reqs:
            t = (r.purpose or '').strip()
            if t and t not in purposes:
                purposes.append(t)
            if r.items:
                for it in r.items:
                    if getattr(it, 'status', 'pending') == 'rejected':
                        continue
                    qty = it.approved_quantity if (getattr(it, 'status', 'pending') == 'approved' and it.approved_quantity) else it.quantity
                    borrow_items.append({
                        'equipment': it.equipment,
                        'quantity': qty,
                        'status_display': it.status_display if hasattr(it, 'status_display') else r.status_display,
                        'due_date': r.expected_return_date
                    })
            elif r.equipment:
                borrow_items.append({
                    'equipment': r.equipment,
                    'quantity': r.quantity,
                    'status_display': r.status_display,
                    'due_date': r.expected_return_date
                })

        if not borrow_items and borrow_req.equipment:
            borrow_items = [{
                'equipment': borrow_req.equipment,
                'quantity': borrow_req.quantity,
                'status_display': borrow_req.status_display,
                'due_date': borrow_req.expected_return_date
            }]

        back_url = url_for('admin_requests') if current_u.role in ('admin', 'staff') else url_for('profile')
        return render_template(
            'admin/borrow_permit.html',
            borrowing=None,
            borrower=borrow_req.user,
            borrow_items=borrow_items,
            total_quantity=sum(i['quantity'] for i in borrow_items),
            borrow_date=borrow_req.request_date,
            due_date=borrow_req.expected_return_date,
            purpose='; '.join(purposes) if purposes else 'ไม่ระบุวัตถุประสงค์',
            approver=borrow_req.approver,
            doc_number=f"REQ-{borrow_req.request_id:05d}",
            doc_title=('ใบคำขอยืมวัสดุ / ครุภัณฑ์ (รอพิจารณา)' if borrow_req.status == 'pending' else 'ใบยืม / ใบอนุญาตยืมวัสดุ / ครุภัณฑ์'),
            doc_date_label='วันที่ยื่นคำขอ',
            back_url=back_url
        )

    @app.route('/admin/returns/<int:return_id>/form')
    @app.route('/returns/<int:return_id>/form')
    @login_required
    def return_form_print(return_id):
        """ใบรับคืนวัสดุ/ครุภัณฑ์ สำหรับพิมพ์ (ผู้ยืมเจ้าของรายการและเจ้าหน้าที่/ผู้ดูแลดูและพิมพ์ได้)"""
        ret = ReturnRecord.query.get_or_404(return_id)
        current_u = User.query.get(session['user_id'])
        if current_u.role not in ('admin', 'staff') and ret.borrowing.user_id != current_u.user_id:
            abort(403)
        back_url = url_for('admin_returns') if current_u.role in ('admin', 'staff') else url_for('profile')
        return render_template('admin/return_form.html', ret=ret, back_url=back_url)

    @app.route('/admin/reports/monthly')
    @roles_required('admin', 'staff')
    def report_monthly():
        """รายงานสรุปการยืม-คืนรายเดือน"""
        from calendar import monthrange
        now_date = datetime.utcnow()
        selected_month = request.args.get('month', now_date.month, type=int)
        year_be = request.args.get('year', now_date.year + 543, type=int)
        year_ce = year_be - 543
        if not 1 <= selected_month <= 12:
            selected_month = now_date.month
        if year_ce < 1900 or year_ce > 2100:
            year_ce = now_date.year
            year_be = year_ce + 543
        _, last_day = monthrange(year_ce, selected_month)
        start_date = datetime(year_ce, selected_month, 1)
        end_date = datetime(year_ce, selected_month, last_day, 23, 59, 59)
        month_names_th = ['มกราคม','กุมภาพันธ์','มีนาคม','เมษายน','พฤษภาคม','มิถุนายน',
                          'กรกฎาคม','สิงหาคม','กันยายน','ตุลาคม','พฤศจิกายน','ธันวาคม']
        month_name = month_names_th[selected_month - 1]
        borrowings = Borrowing.query.filter(
            Borrowing.borrow_date >= start_date,
            Borrowing.borrow_date <= end_date
        ).order_by(Borrowing.borrow_date.asc()).all()
        fines = Fine.query.join(ReturnRecord).filter(
            ReturnRecord.return_date >= start_date,
            ReturnRecord.return_date <= end_date
        ).all()
        requests_month = BorrowRequest.query.filter(
            BorrowRequest.request_date >= start_date,
            BorrowRequest.request_date <= end_date
        ).all()
        total_requests = len(requests_month)
        approved_count = sum(1 for r in requests_month if r.status == 'approved')
        returned_count = sum(1 for b in borrowings if b.status == 'returned')
        overdue_count = sum(1 for b in borrowings if b.is_overdue)
        total_fines = sum(f.total_fine for f in fines)
        pending_fines = sum(f.total_fine for f in fines if f.payment_status == 'unpaid')
        return render_template(
            'admin/report_monthly.html',
            borrowings=borrowings, fines=fines, month_name=month_name, year=year_be,
            selected_month=selected_month, total_requests=total_requests,
            approved_count=approved_count, returned_count=returned_count,
            overdue_count=overdue_count, total_fines=total_fines, pending_fines=pending_fines
        )

    @app.route('/admin/reports/equipment-register')
    @roles_required('admin', 'staff')
    def report_equipment_register():
        """ทะเบียนครุภัณฑ์ สำหรับพิมพ์"""
        selected_type = request.args.get('type', '').strip()
        selected_status = request.args.get('status', '').strip()
        query = Equipment.query
        if selected_type:
            query = query.join(Category).filter(Category.type == selected_type)
        if selected_status:
            query = query.filter(Equipment.status == selected_status)
        equipment_list = query.order_by(Equipment.equipment_code.asc()).all()
        available_count = sum(1 for e in equipment_list if e.status == 'available')
        borrowed_count = sum(1 for e in equipment_list if e.status == 'borrowed')
        damaged_count = sum(1 for e in equipment_list if e.status in ['damaged', 'maintenance'])
        total_qty = sum(e.total_quantity for e in equipment_list)
        available_qty = sum(e.available_quantity for e in equipment_list)
        return render_template(
            'admin/report_equipment_register.html',
            equipment_list=equipment_list, selected_type=selected_type, selected_status=selected_status,
            available_count=available_count, borrowed_count=borrowed_count,
            damaged_count=damaged_count, total_qty=total_qty, available_qty=available_qty
        )

    @app.route('/admin/reports/borrow-return')
    @roles_required('admin', 'staff')
    def report_borrow_return():
        """
        รายงานการยืมและการคืนวัสดุ/ครุภัณฑ์
        สามารถระบุสาขาวิชา/แผนกวิชา และระบุช่วงวัน/เดือน/ปี ได้ ทั้งรายงานการยืมและรายงานการคืน
        """
        report_type = request.args.get('type', 'borrow').strip()  # 'borrow', 'return', 'all'
        selected_dept = request.args.get('department', '').strip()
        start_date_str = request.args.get('start_date', '').strip()
        end_date_str = request.args.get('end_date', '').strip()

        now = datetime.utcnow()
        if not start_date_str:
            start_date_str = now.replace(day=1).strftime('%Y-%m-%d')
        if not end_date_str:
            end_date_str = now.strftime('%Y-%m-%d')

        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d')
        except ValueError:
            start_date = now.replace(day=1)
            start_date_str = start_date.strftime('%Y-%m-%d')

        try:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
        except ValueError:
            end_date = now.replace(hour=23, minute=59, second=59)
            end_date_str = now.strftime('%Y-%m-%d')

        # Collect available departments from DB + default college departments
        default_depts = [
            "แผนกวิชาช่างอิเล็กทรอนิกส์",
            "แผนกวิชาช่างยนต์",
            "แผนกวิชาช่างไฟฟ้ากำลัง",
            "แผนกวิชาช่างกลโรงงาน",
            "แผนกวิชาคอมพิวเตอร์ธุรกิจ",
            "แผนกวิชาการบัญชี",
            "แผนกวิชาการตลาด",
            "งานพัสดุและสินทรัพย์"
        ]
        db_depts = [d[0] for d in db.session.query(User.department).filter(User.department.isnot(None), User.department != '').distinct().all() if d[0]]
        all_departments = sorted(list(set(default_depts + db_depts)))

        borrow_items = []
        return_items = []

        # Query Borrowings
        if report_type in ['borrow', 'all']:
            b_query = Borrowing.query.join(User).join(Equipment).filter(
                Borrowing.borrow_date >= start_date,
                Borrowing.borrow_date <= end_date
            )
            if selected_dept:
                safe_dept = escape_like(selected_dept)
                b_query = b_query.filter(User.department.ilike(f'%{safe_dept}%', escape='\\'))
            borrow_items = b_query.order_by(Borrowing.borrow_date.desc()).all()

        # Query Returns
        if report_type in ['return', 'all']:
            r_query = ReturnRecord.query.join(Borrowing, ReturnRecord.borrow_id == Borrowing.borrow_id)\
                                        .join(User, Borrowing.user_id == User.user_id)\
                                        .join(Equipment, Borrowing.equipment_id == Equipment.equipment_id)\
                                        .filter(
                                            ReturnRecord.return_date >= start_date,
                                            ReturnRecord.return_date <= end_date
                                        )
            if selected_dept:
                safe_dept = escape_like(selected_dept)
                r_query = r_query.filter(User.department.ilike(f'%{safe_dept}%', escape='\\'))
            return_items = r_query.order_by(ReturnRecord.return_date.desc()).all()

        if request.args.get('format') == 'csv':
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(['ประเภท', 'วันที่', 'ผู้ยืม', 'รหัสผู้ยืม', 'แผนก', 'รหัสพัสดุ', 'รายการ', 'จำนวน', 'สถานะ/สภาพ', 'ผู้ตรวจรับ', 'ค่าปรับ (บาท)'])

            def safe_csv(value):
                value = '' if value is None else str(value)
                return "'" + value if value.startswith(('=', '+', '-', '@', '\t', '\r')) else value

            for borrowing in borrow_items:
                writer.writerow([safe_csv('ยืม'), safe_csv(borrowing.borrow_date.strftime('%Y-%m-%d %H:%M')),
                    safe_csv(borrowing.user.full_name), safe_csv(borrowing.user.student_or_citizen_id),
                    safe_csv(borrowing.user.department), safe_csv(borrowing.equipment.equipment_code),
                    safe_csv(borrowing.equipment.name), borrowing.quantity, safe_csv(borrowing.status_display), '', ''])
            for returned in return_items:
                borrowing = returned.borrowing
                writer.writerow([safe_csv('คืน'), safe_csv(returned.return_date.strftime('%Y-%m-%d %H:%M')),
                    safe_csv(borrowing.user.full_name), safe_csv(borrowing.user.student_or_citizen_id),
                    safe_csv(borrowing.user.department), safe_csv(borrowing.equipment.equipment_code),
                    safe_csv(borrowing.equipment.name), borrowing.quantity, safe_csv(returned.condition_display),
                    safe_csv(returned.receiver.full_name if returned.receiver else ''),
                    returned.fine.total_fine if returned.fine else 0])

            csv_content = '\ufeff' + output.getvalue()
            filename = f"borrow-return-{start_date_str}-{end_date_str}.csv"
            return Response(csv_content, mimetype='text/csv; charset=utf-8', headers={
                'Content-Disposition': f'attachment; filename={filename}'
            })

        # Summary statistics
        total_borrow_count = len(borrow_items)
        total_borrow_qty = sum(b.quantity for b in borrow_items)
        active_borrow_count = sum(1 for b in borrow_items if b.status in ['borrowed', 'overdue'])
        overdue_borrow_count = sum(1 for b in borrow_items if b.is_overdue)

        total_return_count = len(return_items)
        total_return_qty = sum(r.borrowing.quantity for r in return_items if r.borrowing)
        normal_return_count = sum(1 for r in return_items if r.condition_status == 'normal')
        damaged_return_count = sum(1 for r in return_items if r.condition_status in ['damaged', 'lost'])
        total_fines = sum(r.fine.total_fine for r in return_items if r.fine)

        # Thai formatted dates for display
        thai_months = ['ม.ค.', 'ก.พ.', 'มี.ค.', 'เม.ย.', 'พ.ค.', 'มิ.ย.', 'ก.ค.', 'ส.ค.', 'ก.ย.', 'ต.ค.', 'พ.ย.', 'ธ.ค.']
        s_parts = start_date_str.split('-')
        e_parts = end_date_str.split('-')
        start_date_th = f"{int(s_parts[2])} {thai_months[int(s_parts[1])-1]} {int(s_parts[0]) + 543}"
        end_date_th = f"{int(e_parts[2])} {thai_months[int(e_parts[1])-1]} {int(e_parts[0]) + 543}"

        return render_template(
            'admin/report_borrow_return.html',
            report_type=report_type,
            selected_dept=selected_dept,
            start_date=start_date_str,
            end_date=end_date_str,
            start_date_th=start_date_th,
            end_date_th=end_date_th,
            all_departments=all_departments,
            borrow_items=borrow_items,
            return_items=return_items,
            total_borrow_count=total_borrow_count,
            total_borrow_qty=total_borrow_qty,
            active_borrow_count=active_borrow_count,
            overdue_borrow_count=overdue_borrow_count,
            total_return_count=total_return_count,
            total_return_qty=total_return_qty,
            normal_return_count=normal_return_count,
            damaged_return_count=damaged_return_count,
            total_fines=total_fines,
            today_date=f"{now.day} {thai_months[now.month-1]} {now.year + 543}"
        )

    # -------------------------------------------------------------
    # NOTIFICATIONS & DISPATCH LOG
    # -------------------------------------------------------------

    @app.route('/notifications')
    @login_required
    def notifications_page():
        user = User.query.get(session['user_id'])
        notifs = Notification.query.filter_by(user_id=user.user_id).order_by(Notification.created_at.desc()).all()
        # Mark all as read
        for n in notifs:
            n.is_read = True
        db.session.commit()
        return render_template('notifications.html', notifications=notifs)

    @app.route('/api/notifications/unread_count')
    def api_unread_count():
        if 'user_id' not in session:
            return jsonify({'count': 0})
        count = Notification.query.filter_by(user_id=session['user_id'], is_read=False).count()
        return jsonify({'count': count})

    @app.route('/admin/notification-logs')
    @roles_required('admin', 'staff')
    def notification_logs():
        logs = notification_service.dispatch_logs
        return render_template('admin/notification_logs.html', logs=logs)

    @app.route('/admin/audit-logs')
    @roles_required('admin')
    def audit_logs():
        action_filter = request.args.get('action', '').strip()
        query = AuditLog.query
        if action_filter:
            query = query.filter_by(action=action_filter)
        logs = query.order_by(AuditLog.created_at.desc()).limit(300).all()
        actions = [row[0] for row in db.session.query(AuditLog.action).distinct().order_by(AuditLog.action).all()]
        return render_template('admin/audit_logs.html', logs=logs, actions=actions, action_filter=action_filter)

    def get_issue_contact_info():
        """ดึงข้อมูลติดต่อด่วนสำหรับแสดงในหน้ารายงานปัญหา (สามารถแก้ไขได้โดยเจ้าหน้าที่/Admin)"""
        return {
            'title': SystemSetting.get('contact_title', 'ติดต่อด่วนงานพัสดุ'),
            'location': SystemSetting.get('contact_location', 'อาคาร 1 ชั้น 1 งานพัสดุ วิทยาลัยการอาชีพหนองหาน'),
            'hours': SystemSetting.get('contact_hours', 'วันจันทร์ - ศุกร์ (08:30 - 16:30 น.)'),
            'phone': SystemSetting.get('contact_phone', '042-xxxxxx หรือ โทรศัพท์ภายใน 104, 105'),
            'line': SystemSetting.get('contact_line', '@nonghan_parcel (ID Line: nonghan104)'),
            'note': SystemSetting.get('contact_note', 'กรณีอุปกรณ์ชำรุดฉุกเฉินในการเรียนการสอน หรือพบเหตุขัดข้องเร่งด่วน สามารถติดต่อห้องพัสดุได้ทันที')
        }

    # -------------------------------------------------------------
    # USER ISSUE REPORTING & TICKETS (ระบบรายงานปัญหาการใช้งาน)
    # -------------------------------------------------------------
    @app.route('/issues', methods=['GET', 'POST'])
    @login_required
    def user_issues():
        """หน้าสำหรับผู้ใช้งานยื่นรายงานปัญหา และดูประวัติปัญหาที่ตนเองแจ้ง"""
        user = User.query.get(session['user_id'])
        if request.method == 'POST':
            title = request.form.get('title', '').strip()
            category = request.form.get('category', 'equipment').strip()
            equipment_id = request.form.get('equipment_id', type=int)
            description = request.form.get('description', '').strip()
            contact_info = request.form.get('contact_info', '').strip()

            if not title or not description:
                flash('กรุณากรอกหัวข้อปัญหาและรายละเอียดปัญหาให้ครบถ้วน', 'danger')
                return redirect(url_for('user_issues'))

            # Handle Image Upload if attached
            image_path = None
            if 'image' in request.files:
                file = request.files['image']
                if file and file.filename != '' and allowed_file(file.filename):
                    filename = secure_filename(f"issue_{int(datetime.utcnow().timestamp())}_{file.filename}")
                    file.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
                    image_path = f"uploads/{filename}"

            report = IssueReport(
                user_id=user.user_id,
                equipment_id=equipment_id if equipment_id and equipment_id > 0 else None,
                title=title,
                category=category,
                description=description,
                contact_info=contact_info or user.phone_number or '',
                image_path=image_path,
                status='pending'
            )
            db.session.add(report)
            db.session.commit()

            # Create an in-app notification for the user to confirm receipt
            confirm_notif = Notification(
                user_id=user.user_id,
                title='บันทึกการรายงานปัญหาเรียบร้อยแล้ว',
                message=f'ระบบได้รับเรื่อง "{title}" ของคุณเรียบร้อยแล้ว เจ้าหน้าที่จะดำเนินการตรวจสอบโดยเร็ว',
                type='info',
                is_read=False
            )
            db.session.add(confirm_notif)
            db.session.commit()

            flash('ส่งรายงานปัญหาเรียบร้อยแล้ว เจ้าหน้าที่จะดำเนินการตรวจสอบโดยเร็วที่สุด', 'success')
            return redirect(url_for('user_issues'))

        # GET request
        my_issues = IssueReport.query.filter_by(user_id=user.user_id).order_by(IssueReport.created_at.desc()).all()
        equipment_list = Equipment.query.order_by(Equipment.name.asc()).all()

        return render_template(
            'issues.html',
            my_issues=my_issues,
            equipment_list=equipment_list,
            user=user,
            contact_info=get_issue_contact_info()
        )

    @app.route('/admin/issues')
    @roles_required('admin', 'staff')
    def admin_issues():
        """หน้าสำหรับเจ้าหน้าที่/Admin การตอบกลับปัญหาที่ผู้ใช้งานรายงานมา"""
        status_filter = request.args.get('status', 'all').strip()
        cat_filter = request.args.get('category', 'all').strip()
        search_q = request.args.get('q', '').strip()

        query = IssueReport.query.join(User, IssueReport.user_id == User.user_id)

        if status_filter != 'all':
            query = query.filter(IssueReport.status == status_filter)
        if cat_filter != 'all':
            query = query.filter(IssueReport.category == cat_filter)
        if search_q:
            safe_q = escape_like(search_q)
            query = query.filter(
                (IssueReport.title.ilike(f'%{safe_q}%', escape='\\')) |
                (IssueReport.description.ilike(f'%{safe_q}%', escape='\\')) |
                (User.first_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.last_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.student_or_citizen_id.ilike(f'%{safe_q}%', escape='\\'))
            )

        issues = query.order_by(IssueReport.created_at.desc()).all()

        # Stats
        total_issues = IssueReport.query.count()
        pending_count = IssueReport.query.filter_by(status='pending').count()
        in_progress_count = IssueReport.query.filter_by(status='in_progress').count()
        resolved_count = IssueReport.query.filter_by(status='resolved').count()

        return render_template(
            'admin/issues.html',
            issues=issues,
            status_filter=status_filter,
            cat_filter=cat_filter,
            search_q=search_q,
            total_issues=total_issues,
            pending_count=pending_count,
            in_progress_count=in_progress_count,
            resolved_count=resolved_count,
            contact_info=get_issue_contact_info()
        )

    @app.route('/admin/issues/contact-info', methods=['POST'])
    @roles_required('admin', 'staff')
    def admin_issues_update_contact():
        """อัปเดตข้อมูลการติดต่อด่วนที่แสดงให้ผู้ใช้งานเห็นในหน้ารายงานปัญหา"""
        SystemSetting.set('contact_title', request.form.get('contact_title', '').strip(), 'หัวข้อติดต่อด่วน')
        SystemSetting.set('contact_location', request.form.get('contact_location', '').strip(), 'สถานที่ตั้งห้องพัสดุ')
        SystemSetting.set('contact_hours', request.form.get('contact_hours', '').strip(), 'เวลาให้บริการ')
        SystemSetting.set('contact_phone', request.form.get('contact_phone', '').strip(), 'เบอร์โทรศัพท์/โทรภายใน')
        SystemSetting.set('contact_line', request.form.get('contact_line', '').strip(), 'LINE / ช่องทางติดต่ออื่น')
        SystemSetting.set('contact_note', request.form.get('contact_note', '').strip(), 'หมายเหตุเพิ่มเติม')
        db.session.commit()
        flash('อัปเดตข้อมูลการติดต่อที่แสดงให้ผู้ใช้งานเห็นเรียบร้อยแล้ว', 'success')
        return redirect(url_for('admin_issues'))

    @app.route('/admin/issues/<int:report_id>/update', methods=['POST'])
    @roles_required('admin', 'staff')
    def admin_issue_update(report_id):
        """อัปเดตสถานะปัญหา และตอบกลับไปยังผู้แจ้ง"""
        issue = IssueReport.query.get_or_404(report_id)
        new_status = request.form.get('status', issue.status).strip()
        admin_response = request.form.get('admin_response', '').strip()
        staff_user = User.query.get(session['user_id'])

        issue.status = new_status
        issue.admin_response = admin_response
        if new_status in ['resolved', 'closed']:
            issue.resolved_by = staff_user.user_id

        db.session.commit()

        # Notify the reporter about the update
        status_labels = {
            'pending': 'รอดำเนินการ',
            'in_progress': 'กำลังตรวจสอบ',
            'resolved': 'แก้ไขแล้ว',
            'closed': 'ปิดงาน'
        }
        notif_msg = f'ปัญหาเรื่อง "{issue.title}" ได้รับการอัปเดตสถานะเป็น "{status_labels.get(new_status, new_status)}"'
        if admin_response:
            notif_msg += f'\nข้อความจากเจ้าหน้าที่: {admin_response}'

        reporter_notif = Notification(
            user_id=issue.user_id,
            title=f'อัปเดตรายงานปัญหา: {issue.title}',
            message=notif_msg,
            type='approval' if new_status == 'resolved' else 'info',
            is_read=False
        )
        db.session.add(reporter_notif)
        db.session.commit()

        flash(f'อัปเดตสถานะรายงานปัญหา #{issue.report_id} เรียบร้อยแล้ว พร้อมส่งการแจ้งเตือนไปยังผู้แจ้ง', 'success')
        return redirect(url_for('admin_issues'))

    @app.route('/admin/issues/<int:report_id>/delete', methods=['POST'])
    @roles_required('admin')
    def admin_issue_delete(report_id):
        """ลบรายการปัญหา (เฉพาะ Admin)"""
        issue = IssueReport.query.get_or_404(report_id)
        db.session.delete(issue)
        db.session.commit()
        flash(f'ลบรายงานปัญหา #{report_id} สำเร็จ', 'info')
        return redirect(url_for('admin_issues'))

    # -------------------------------------------------------------
    # REQUIREMENT: PURCHASE ORDERS & SUPPLIERS MANAGEMENT (การสั่งซื้อพัสดุและครุภัณฑ์)
    # -------------------------------------------------------------
    class _GroupedPurchaseOrder:
        """รวมใบสั่งซื้อของผู้จัดจำหน่ายเดียวกันในวันเดียวกันและสถานะเดียวกันให้แสดงเป็นแถวเดียว"""

        def __init__(self, group):
            primary = group[0]
            self.group_id = (
                f"po_{primary.supplier_id}_"
                f"{(primary.order_date.strftime('%Y%m%d') if primary.order_date else 'none')}_"
                f"{primary.status}"
            )
            self.po_id = primary.po_id
            self.po_ids = [p.po_id for p in group]
            self.orders = group
            self.po_number = primary.po_number
            self.supplier = primary.supplier
            self.supplier_id = primary.supplier_id
            self.creator = primary.creator
            self.status = primary.status
            self.status_display = primary.status_display
            self.status_badge_class = primary.status_badge_class
            self.order_date = max((p.order_date for p in group if p.order_date), default=primary.order_date)
            deliveries = [p.expected_delivery_date for p in group if p.expected_delivery_date]
            self.expected_delivery_date = max(deliveries) if deliveries else None
            self.total_amount = sum((p.total_amount or 0.0) for p in group)
            notes = []
            for p in group:
                t = (p.note or '').strip()
                if t and t not in notes:
                    notes.append(t)
            self.note = '; '.join(notes)
            items = []
            for p in group:
                items.extend(p.items or [])
            self.items = items
            self.items_count = sum(i.quantity for i in items)

    def _group_purchase_orders_by_supplier_day(orders_list):
        """Group PurchaseOrder rows by (supplier_id, order calendar date, status)."""
        grouped = {}
        ordered_keys = []
        for po in orders_list:
            o_day = po.order_date.date() if po.order_date else None
            key = (po.supplier_id, o_day, po.status)
            if key not in grouped:
                grouped[key] = []
                ordered_keys.append(key)
            grouped[key].append(po)
        return [_GroupedPurchaseOrder(grouped[k]) for k in ordered_keys]

    def _get_same_day_po_group(po):
        """Return all POs in the same status for the same supplier on the same calendar date."""
        o_day = po.order_date.date() if po.order_date else None
        candidates = PurchaseOrder.query.filter_by(
            supplier_id=po.supplier_id, status=po.status
        ).order_by(PurchaseOrder.order_date.asc()).all()
        same_day = [
            p for p in candidates
            if (p.order_date.date() if p.order_date else None) == o_day
        ]
        return same_day or [po]

    @app.route('/admin/purchases')
    @roles_required('admin', 'staff')
    def purchase_orders_list():
        status_filter = request.args.get('status', 'all')
        search_query = request.args.get('q', '').strip()
        start_date = request.args.get('start_date', '').strip()
        end_date = request.args.get('end_date', '').strip()

        query = PurchaseOrder.query
        if status_filter != 'all':
            query = query.filter_by(status=status_filter)
        if search_query:
            safe_q = escape_like(search_query)
            query = query.join(Supplier).filter(
                (PurchaseOrder.po_number.ilike(f'%{safe_q}%', escape='\\')) |
                (Supplier.company_name.ilike(f'%{safe_q}%', escape='\\'))
            )
        query = _apply_date_range_filter(query, PurchaseOrder.order_date, start_date, end_date)

        orders = query.order_by(PurchaseOrder.order_date.desc()).all()
        grouped_orders = _group_purchase_orders_by_supplier_day(orders)

        total_orders_count = PurchaseOrder.query.count()
        pending_count = PurchaseOrder.query.filter_by(status='pending').count()
        received_count = PurchaseOrder.query.filter_by(status='received').count()
        total_spend = db.session.query(db.func.sum(PurchaseOrder.total_amount)).scalar() or 0.0
        suppliers_count = Supplier.query.count()

        return render_template(
            'admin/purchases.html',
            orders=orders,
            grouped_orders=grouped_orders,
            status_filter=status_filter,
            search_query=search_query,
            start_date=start_date,
            end_date=end_date,
            total_orders_count=total_orders_count,
            pending_count=pending_count,
            received_count=received_count,
            total_spend=total_spend,
            suppliers_count=suppliers_count
        )

    @app.route('/admin/purchases/new', methods=['GET', 'POST'])
    @app.route('/admin/purchases/new/supplier/<int:supplier_id>', methods=['GET', 'POST'])
    @app.route('/admin/purchases/new/reorder/<int:reorder_from>', methods=['GET', 'POST'])
    @roles_required('admin', 'staff')
    def purchase_order_new(supplier_id=None, reorder_from=None):
        if request.method == 'POST':
            supplier_id = request.form.get('supplier_id', type=int)
            po_number = request.form.get('po_number', '').strip()
            order_date_str = request.form.get('order_date')
            expected_date_str = request.form.get('expected_delivery_date')
            note = request.form.get('note', '').strip()

            if not supplier_id:
                flash('กรุณาเลือกบริษัทคู่ค้า / ผู้จัดจำหน่าย', 'danger')
                return redirect(url_for('purchase_order_new'))

            supplier = Supplier.query.get_or_404(supplier_id)

            # Auto-generate PO number if not provided or empty
            if not po_number:
                po_number = generate_next_po_number()

            # Check duplicate PO
            existing_po = PurchaseOrder.query.filter_by(po_number=po_number).first()
            if existing_po:
                po_number = generate_next_po_number()

            order_date = datetime.utcnow()
            if order_date_str:
                try:
                    order_date = datetime.strptime(order_date_str, '%Y-%m-%d')
                except ValueError:
                    order_date = datetime.utcnow()

            expected_delivery_date = None
            if expected_date_str:
                try:
                    expected_delivery_date = datetime.strptime(expected_date_str, '%Y-%m-%d')
                except ValueError:
                    expected_delivery_date = None

            # Parse items from form
            item_names = request.form.getlist('item_name[]')
            item_codes = request.form.getlist('item_code[]')
            quantities = request.form.getlist('quantity[]')
            units = request.form.getlist('unit[]')
            unit_prices = request.form.getlist('unit_price[]')
            equipment_ids = request.form.getlist('equipment_id[]')
            notes_list = request.form.getlist('notes[]')

            if not item_names or len(item_names) == 0:
                flash('กรุณาเพิ่มรายการวัสดุ/ครุภัณฑ์ที่ต้องการสั่งซื้ออย่างน้อย 1 รายการ', 'danger')
                return redirect(url_for('purchase_order_new', supplier_id=supplier_id))

            po = PurchaseOrder(
                po_number=po_number,
                supplier_id=supplier_id,
                order_date=order_date,
                expected_delivery_date=expected_delivery_date,
                total_amount=0.0,
                status='pending',
                note=note,
                created_by=session['user_id']
            )
            db.session.add(po)
            db.session.flush()

            grand_total = 0.0
            valid_items_count = 0
            for i in range(len(item_names)):
                name = item_names[i].strip()
                if not name:
                    continue
                code = item_codes[i].strip() if i < len(item_codes) else ''
                unit = units[i].strip() if i < len(units) and units[i].strip() else 'ชิ้น'
                try:
                    qty = int(quantities[i]) if i < len(quantities) else 1
                    qty = max(1, qty)
                except (ValueError, TypeError):
                    qty = 1
                try:
                    price = float(unit_prices[i]) if i < len(unit_prices) else 0.0
                    price = max(0.0, price)
                except (ValueError, TypeError):
                    price = 0.0

                eq_id = None
                if i < len(equipment_ids) and equipment_ids[i] and str(equipment_ids[i]).isdigit():
                    eq_id = int(equipment_ids[i])

                item_note = notes_list[i].strip() if i < len(notes_list) else ''

                line_total = qty * price
                grand_total += line_total

                po_item = PurchaseOrderItem(
                    po_id=po.po_id,
                    equipment_id=eq_id,
                    item_name=name,
                    item_code=code,
                    quantity=qty,
                    unit=unit,
                    unit_price=price,
                    total_price=line_total,
                    notes=item_note
                )
                db.session.add(po_item)
                valid_items_count += 1

            if valid_items_count == 0:
                db.session.rollback()
                flash('ไม่พบรายการสินค้าที่ระบุชื่อ กรุณากรอกชื่อสินค้าอย่างน้อย 1 รายการ', 'danger')
                return redirect(url_for('purchase_order_new', supplier_id=supplier_id))

            po.total_amount = grand_total
            db.session.commit()

            flash(f'สร้างใบสั่งซื้อ {po.po_number} สำหรับ {supplier.company_name} สำเร็จ! (รวม {valid_items_count} รายการ ยอดรวม ฿{grand_total:,.2f})', 'success')
            return redirect(url_for('purchase_order_detail', po_id=po.po_id))

        # GET request
        suppliers = Supplier.query.order_by(Supplier.company_name.asc()).all()
        selected_supplier_id = supplier_id or request.args.get('supplier_id', type=int)
        reorder_from_id = reorder_from or request.args.get('reorder_from', type=int)

        reorder_po = None
        if reorder_from_id:
            reorder_po = PurchaseOrder.query.get(reorder_from_id)
            if reorder_po and not selected_supplier_id:
                selected_supplier_id = reorder_po.supplier_id

        # Generate recommended PO number (Auto-number)
        suggested_po_number = generate_next_po_number()

        # Equipment list for system search
        all_equipment = Equipment.query.order_by(Equipment.name.asc()).all()

        # Recent purchase orders for reorder dropdown
        recent_pos = PurchaseOrder.query.order_by(PurchaseOrder.order_date.desc()).limit(15).all()

        return render_template(
            'admin/purchase_new.html',
            suppliers=suppliers,
            selected_supplier_id=selected_supplier_id,
            suggested_po_number=suggested_po_number,
            all_equipment=all_equipment,
            recent_pos=recent_pos,
            reorder_po=reorder_po,
            today_date=datetime.utcnow().strftime('%Y-%m-%d')
        )

    @app.route('/admin/purchases/<int:po_id>')
    @roles_required('admin', 'staff')
    def purchase_order_detail(po_id):
        po = PurchaseOrder.query.get_or_404(po_id)
        return render_template('admin/purchase_detail.html', po=po)

    @app.route('/admin/purchases/<int:po_id>/decide', methods=['POST'])
    @roles_required('admin', 'staff')
    def decide_purchase_order(po_id):
        po = PurchaseOrder.query.get_or_404(po_id)
        if po.status != 'pending':
            flash('ใบสั่งซื้อนี้ได้รับการดำเนินการครบทุกรายการแล้ว', 'warning')
            return redirect(url_for('purchase_orders_list'))

        group_pos = _get_same_day_po_group(po)
        pending_item_map = {}
        for p in group_pos:
            for it in (p.items or []):
                if (it.status or 'pending') == 'pending':
                    pending_item_map[it.item_id] = it

        raw_decisions = request.form.get('decisions_json', '')
        try:
            decisions = json.loads(raw_decisions) if raw_decisions else []
        except (TypeError, ValueError):
            decisions = []

        if not isinstance(decisions, list) or not decisions:
            flash('กรุณาเลือกตรวจรับหรือยกเลิกอย่างน้อย 1 รายการก่อนยืนยัน', 'warning')
            return redirect(url_for('purchase_orders_list'))

        update_inventory = request.form.get('update_inventory', '1') == '1'
        default_reason = request.form.get('default_cancel_reason', '').strip()
        staff_user = User.query.get(session['user_id'])
        now_utc = datetime.utcnow()

        received_by_po = {}
        received_count = 0
        cancelled_count = 0
        stock_updated = 0

        for entry in decisions:
            if not isinstance(entry, dict):
                continue
            try:
                item_id = int(entry.get('item_id'))
            except (TypeError, ValueError):
                continue
            item = pending_item_map.get(item_id)
            if not item:
                continue
            action = str(entry.get('decision', '')).strip().lower()
            if action == 'received':
                try:
                    rec_qty = int(entry.get('received_quantity') or item.quantity)
                except (TypeError, ValueError):
                    rec_qty = item.quantity
                if rec_qty < 1 or rec_qty > item.quantity:
                    flash(f'จำนวนที่ตรวจรับของ {item.item_name} ต้องอยู่ระหว่าง 1 ถึง {item.quantity}', 'danger')
                    db.session.rollback()
                    return redirect(url_for('purchase_orders_list'))

                item.status = 'received'
                item.received_quantity = rec_qty
                item.cancel_reason = None
                received_count += 1
                received_by_po.setdefault(item.po_id, []).append((item, rec_qty))

                if update_inventory and item.equipment_id:
                    eq = Equipment.query.get(item.equipment_id)
                    if eq:
                        eq.total_quantity += rec_qty
                        eq.available_quantity += rec_qty
                        if eq.status == 'borrowed' and eq.available_quantity > 0:
                            eq.status = 'available'
                        stock_updated += 1
            elif action == 'cancelled':
                reason = str(entry.get('reason') or '').strip() or default_reason
                item.status = 'cancelled'
                item.received_quantity = 0
                item.cancel_reason = reason or 'ยกเลิกรายการ'
                cancelled_count += 1

        if received_count == 0 and cancelled_count == 0:
            flash('กรุณาเลือกตรวจรับหรือยกเลิกอย่างน้อย 1 รายการก่อนยืนยัน', 'warning')
            return redirect(url_for('purchase_orders_list'))

        # Create GoodsReceipt per PO that received items
        for target_po_id, rec_list in received_by_po.items():
            target_po = next((p for p in group_pos if p.po_id == target_po_id), po)
            receipt = GoodsReceipt(
                receipt_number=generate_next_receipt_number('purchase'),
                po_id=target_po.po_id,
                receipt_type='purchase',
                supplier_name=target_po.supplier.company_name if target_po.supplier else None,
                received_date=now_utc,
                status='completed',
                total_items=len(rec_list),
                total_quantity=sum(q for _, q in rec_list),
                received_by=staff_user.user_id
            )
            db.session.add(receipt)
            db.session.flush()
            for it, rec_qty in rec_list:
                db.session.add(GoodsReceiptItem(
                    receipt_id=receipt.receipt_id,
                    equipment_id=it.equipment_id,
                    item_name=it.item_name,
                    item_code=it.item_code,
                    quantity=rec_qty,
                    unit=it.unit or 'ชิ้น',
                    condition='new',
                    note=it.notes,
                    inventory_updated=bool(update_inventory and it.equipment_id)
                ))

        # Recompute parent PO statuses
        for p in group_pos:
            statuses = [(it.status or 'pending') for it in (p.items or [])]
            if not statuses:
                continue
            if any(st == 'pending' for st in statuses):
                p.status = 'pending'
            elif any(st == 'received' for st in statuses):
                p.status = 'received'
            else:
                p.status = 'cancelled'

        record_audit('decide', 'purchase_order', po.po_id, {
            'group_po_ids': [p.po_id for p in group_pos],
            'received_count': received_count,
            'cancelled_count': cancelled_count,
            'stock_updated': stock_updated
        })
        db.session.commit()

        flash(
            f'บันทึกผลการตรวจรับ/ยกเลิกคำสั่งซื้อ {po.po_number} สำเร็จ '
            f'(ตรวจรับ {received_count} รายการ, ยกเลิก {cancelled_count} รายการ'
            + (f', อัปเดตสต็อก {stock_updated} รายการ' if stock_updated else '') + ')',
            'success'
        )
        next_url = request.form.get('next', '').strip()
        if next_url and is_safe_redirect_url(next_url):
            return redirect(next_url)
        return redirect(url_for('purchase_orders_list'))

    @app.route('/admin/purchases/<int:po_id>/status', methods=['POST'])
    @roles_required('admin', 'staff')
    def purchase_order_update_status(po_id):
        po = PurchaseOrder.query.get_or_404(po_id)
        new_status = request.form.get('status')
        update_inventory = request.form.get('update_inventory') == '1'

        if new_status in ['pending', 'received', 'cancelled']:
            old_status = po.status
            po.status = new_status

            for item in (po.items or []):
                if new_status == 'received':
                    item.status = 'received'
                    item.received_quantity = item.quantity
                    item.cancel_reason = None
                elif new_status == 'cancelled':
                    item.status = 'cancelled'
                    item.received_quantity = 0
                else:
                    item.status = 'pending'
                    item.received_quantity = None
                    item.cancel_reason = None

            if new_status == 'received' and old_status != 'received' and update_inventory:
                staff_user = User.query.get(session['user_id'])
                receipt = GoodsReceipt(
                    receipt_number=generate_next_receipt_number('purchase'),
                    po_id=po.po_id,
                    receipt_type='purchase',
                    supplier_name=po.supplier.company_name if po.supplier else None,
                    received_date=datetime.utcnow(),
                    status='completed',
                    total_items=len(po.items or []),
                    total_quantity=sum(i.quantity for i in (po.items or [])),
                    received_by=staff_user.user_id
                )
                db.session.add(receipt)
                db.session.flush()

                items_updated = 0
                for item in po.items:
                    updated_flag = False
                    if item.equipment_id:
                        eq = Equipment.query.get(item.equipment_id)
                        if eq:
                            eq.total_quantity += item.quantity
                            eq.available_quantity += item.quantity
                            if eq.status == 'borrowed' and eq.available_quantity > 0:
                                eq.status = 'available'
                            items_updated += 1
                            updated_flag = True
                    db.session.add(GoodsReceiptItem(
                        receipt_id=receipt.receipt_id,
                        equipment_id=item.equipment_id,
                        item_name=item.item_name,
                        item_code=item.item_code,
                        quantity=item.quantity,
                        unit=item.unit or 'ชิ้น',
                        condition='new',
                        note=item.notes,
                        inventory_updated=updated_flag
                    ))
                flash(f'ปรับสถานะเป็น "ตรวจรับเข้าคลังแล้ว" และเพิ่มสต็อกพัสดุในระบบแล้ว ({items_updated} รายการ)', 'success')
            else:
                flash(f'ปรับสถานะใบสั่งซื้อ {po.po_number} เป็น "{po.status_display}" เรียบร้อยแล้ว', 'info')

            db.session.commit()

        return redirect(url_for('purchase_order_detail', po_id=po.po_id))

    # -------------------------------------------------------------
    # SUPPLIERS MANAGEMENT (ข้อมูลบริษัทคู่ค้า/ผู้จัดจำหน่าย และสินค้าที่ขาย)
    # -------------------------------------------------------------
    @app.route('/admin/suppliers')
    @roles_required('admin', 'staff')
    def suppliers_list():
        search_query = request.args.get('q', '').strip()
        query = Supplier.query
        if search_query:
            safe_q = escape_like(search_query)
            query = query.filter(
                (Supplier.company_name.ilike(f'%{safe_q}%', escape='\\')) |
                (Supplier.contact_name.ilike(f'%{safe_q}%', escape='\\')) |
                (Supplier.phone.ilike(f'%{safe_q}%', escape='\\'))
            )
        suppliers = query.order_by(Supplier.company_name.asc()).all()
        categories = Category.query.all()
        next_product_code = generate_next_product_code()
        return render_template(
            'admin/suppliers.html',
            suppliers=suppliers,
            categories=categories,
            search_query=search_query,
            next_product_code=next_product_code
        )

    @app.route('/admin/suppliers/add', methods=['POST'])
    @roles_required('admin', 'staff')
    def supplier_add():
        company_name = request.form.get('company_name', '').strip()
        contact_name = request.form.get('contact_name', '').strip()
        phone = request.form.get('phone', '').strip()
        address = request.form.get('address', '').strip()
        email = request.form.get('email', '').strip()
        tax_id = request.form.get('tax_id', '').strip()

        if not company_name:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
                return jsonify({'success': False, 'message': 'กรุณาระบุชื่อบริษัท'}), 400
            flash('กรุณาระบุชื่อบริษัท', 'danger')
            return redirect(url_for('suppliers_list'))

        sup = Supplier(
            company_name=company_name,
            contact_name=contact_name,
            phone=phone,
            address=address,
            email=email,
            tax_id=tax_id
        )
        db.session.add(sup)
        db.session.commit()

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
            return jsonify({'success': True, 'supplier': sup.to_dict(), 'message': 'เพิ่มข้อมูลบริษัทเรียบร้อยแล้ว'})

        flash(f'เพิ่มบริษัทคู่ค้า "{sup.company_name}" สำเร็จ', 'success')
        return redirect(url_for('suppliers_list'))

    @app.route('/admin/suppliers/<int:supplier_id>/edit', methods=['POST'])
    @roles_required('admin', 'staff')
    def supplier_edit(supplier_id):
        sup = Supplier.query.get_or_404(supplier_id)
        company_name = request.form.get('company_name', '').strip()
        if company_name:
            sup.company_name = company_name
        sup.contact_name = request.form.get('contact_name', sup.contact_name or '').strip()
        sup.phone = request.form.get('phone', sup.phone or '').strip()
        sup.address = request.form.get('address', sup.address or '').strip()
        sup.email = request.form.get('email', sup.email or '').strip()
        sup.tax_id = request.form.get('tax_id', sup.tax_id or '').strip()

        db.session.commit()

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
            return jsonify({'success': True, 'supplier': sup.to_dict(), 'message': 'แก้ไขข้อมูลบริษัทเรียบร้อยแล้ว'})

        flash(f'แก้ไขข้อมูลบริษัท "{sup.company_name}" สำเร็จ', 'success')
        return redirect(request.referrer or url_for('suppliers_list'))

    @app.route('/admin/suppliers/<int:supplier_id>/products/add', methods=['POST'])
    @roles_required('admin', 'staff')
    def supplier_product_add(supplier_id):
        sup = Supplier.query.get_or_404(supplier_id)
        product_name = request.form.get('product_name', '').strip()
        product_code = request.form.get('product_code', '').strip()
        category_name = request.form.get('category_name', '').strip()
        unit = request.form.get('unit', 'ชิ้น').strip()
        unit_price = request.form.get('unit_price', 0.0, type=float)
        description = request.form.get('description', '').strip()
        equipment_id = request.form.get('equipment_id', type=int)

        if not product_name:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'success': False, 'message': 'กรุณาระบุชื่อสินค้า'}), 400
            flash('กรุณาระบุชื่อสินค้า', 'danger')
            return redirect(url_for('suppliers_list'))

        # Auto-number fallback if empty
        if not product_code:
            product_code = generate_next_product_code()

        prod = SupplierProduct(
            supplier_id=sup.supplier_id,
            equipment_id=equipment_id if equipment_id else None,
            product_name=product_name,
            product_code=product_code,
            category_name=category_name,
            unit=unit or 'ชิ้น',
            unit_price=unit_price,
            description=description
        )
        db.session.add(prod)
        db.session.commit()

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({
                'success': True,
                'product': prod.to_dict(),
                'next_product_code': generate_next_product_code()
            })

        flash(f'เพิ่มสินค้า "{product_name}" ในแค็ตตาล็อกของ {sup.company_name} เรียบร้อยแล้ว', 'success')
        return redirect(request.referrer or url_for('suppliers_list'))

    # -------------------------------------------------------------
    # AJAX / JSON APIs FOR SEAMLESS DYNAMIC EXPERIENCE
    # -------------------------------------------------------------
    @app.route('/api/suppliers/<int:supplier_id>')
    @roles_required('admin', 'staff')
    def api_supplier_detail(supplier_id):
        sup = Supplier.query.get_or_404(supplier_id)
        return jsonify(sup.to_dict())

    @app.route('/api/suppliers/<int:supplier_id>/products')
    @roles_required('admin', 'staff')
    def api_supplier_products(supplier_id):
        sup = Supplier.query.get_or_404(supplier_id)
        products = [p.to_dict() for p in sup.products]
        return jsonify({
            'supplier': sup.to_dict(),
            'products': products
        })

    @app.route('/api/equipment/search')
    @roles_required('admin', 'staff')
    def api_equipment_search():
        q = request.args.get('q', '').strip()
        query = Equipment.query
        if q:
            safe_q = escape_like(q)
            query = query.filter(
                (Equipment.name.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.equipment_code.ilike(f'%{safe_q}%', escape='\\'))
            )
        items = query.order_by(Equipment.name.asc()).limit(25).all()
        return jsonify([item.to_dict() for item in items])

    @app.route('/api/purchases/<int:po_id>/items')
    @roles_required('admin', 'staff')
    def api_purchase_items(po_id):
        po = PurchaseOrder.query.get_or_404(po_id)
        return jsonify({
            'po_id': po.po_id,
            'po_number': po.po_number,
            'supplier_id': po.supplier_id,
            'supplier_name': po.supplier.company_name,
            'total_amount': po.total_amount,
            'items': [item.to_dict() for item in po.items]
        })

    # -------------------------------------------------------------
    # DASHBOARD & REPORTS (ภาพรวมสถิติและรายงาน)
    # -------------------------------------------------------------
    @app.route('/admin/dashboard')
    @roles_required('admin', 'staff')
    def admin_dashboard():
        total_equipment = Equipment.query.count()
        total_items_qty = db.session.query(db.func.sum(Equipment.total_quantity)).scalar() or 0
        total_available_qty = db.session.query(db.func.sum(Equipment.available_quantity)).scalar() or 0
        active_borrows_count = Borrowing.query.filter(Borrowing.status.in_(['borrowed', 'overdue'])).count()
        pending_requests_count = BorrowRequest.query.filter_by(status='pending').count()
        overdue_count = Borrowing.query.filter_by(status='overdue').count()
        total_fines_revenue = db.session.query(db.func.sum(Fine.total_fine)).filter_by(payment_status='paid').scalar() or 0.0

        categories = Category.query.order_by(Category.category_name.asc()).all()
        locations = Location.query.order_by(Location.location_name.asc()).all()
        recent_requests = BorrowRequest.query.order_by(BorrowRequest.request_date.desc()).limit(5).all()
        recent_borrowings = Borrowing.query.order_by(Borrowing.borrow_date.desc()).limit(5).all()

        # Distinct departments & years for interactive Filters panel
        dept_rows = db.session.query(User.department).filter(User.department.isnot(None), User.department != '').distinct().all()
        departments = sorted({d[0].strip() for d in dept_rows if d[0] and d[0].strip()})

        current_year = datetime.utcnow().year
        year_set = {current_year, current_year - 1}
        for b in Borrowing.query.with_entities(Borrowing.borrow_date).all():
            if b.borrow_date:
                year_set.add(b.borrow_date.year)
        years = sorted(year_set, reverse=True)

        return render_template(
            'admin/dashboard.html',
            total_equipment=total_equipment,
            total_items_qty=total_items_qty,
            total_available_qty=total_available_qty,
            active_borrows_count=active_borrows_count,
            pending_requests_count=pending_requests_count,
            overdue_count=overdue_count,
            total_fines_revenue=total_fines_revenue,
            categories=categories,
            locations=locations,
            departments=departments,
            years=years,
            current_year=current_year,
            recent_requests=recent_requests,
            recent_borrowings=recent_borrowings
        )

    @app.route('/api/dashboard/analytics')
    @roles_required('admin', 'staff')
    def api_dashboard_analytics():
        """ส่งข้อมูลสถิติและกราฟวิเคราะห์เชิงลึกแบบเรียลไทม์สำหรับ Dashboard & Reports"""
        q = request.args.get('q', '').strip()
        year_val = request.args.get('year', 'all').strip()
        department = request.args.get('department', 'all').strip()
        category_id = request.args.get('category_id', type=int)
        location_id = request.args.get('location_id', type=int)
        role_filter = request.args.get('role', 'all').strip()
        status_filter = request.args.get('status', 'all').strip()

        safe_q = escape_like(q) if q else ''

        # 1. Filtered Borrowings
        bw_query = (
            Borrowing.query
            .join(User, Borrowing.user_id == User.user_id)
            .join(Equipment, Borrowing.equipment_id == Equipment.equipment_id)
        )
        if safe_q:
            bw_query = bw_query.filter(
                (Equipment.name.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.equipment_code.ilike(f'%{safe_q}%', escape='\\')) |
                (User.first_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.last_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.department.ilike(f'%{safe_q}%', escape='\\'))
            )
        if department != 'all':
            bw_query = bw_query.filter(User.department == department)
        if category_id:
            bw_query = bw_query.filter(Equipment.category_id == category_id)
        if location_id:
            bw_query = bw_query.filter(Equipment.location_id == location_id)
        if role_filter in {'student', 'teacher', 'staff', 'admin'}:
            bw_query = bw_query.filter(User.role == role_filter)
        if status_filter in {'borrowed', 'returned', 'overdue'}:
            if status_filter == 'overdue':
                bw_query = bw_query.filter(Borrowing.status.in_(['borrowed', 'overdue']))
            else:
                bw_query = bw_query.filter(Borrowing.status == status_filter)

        all_bw = bw_query.all()
        if status_filter == 'overdue':
            all_bw = [b for b in all_bw if b.is_overdue]

        # Year filter applied cleanly (supports both MySQL and SQLite)
        target_year = int(year_val) if year_val.isdigit() else None
        if target_year:
            filtered_bw = [b for b in all_bw if b.borrow_date and b.borrow_date.year == target_year]
        else:
            filtered_bw = all_bw

        # 2. Filtered Returns (within selected filters & year)
        ret_query = (
            ReturnRecord.query
            .join(Borrowing, ReturnRecord.borrow_id == Borrowing.borrow_id)
            .join(User, Borrowing.user_id == User.user_id)
            .join(Equipment, Borrowing.equipment_id == Equipment.equipment_id)
        )
        if safe_q:
            ret_query = ret_query.filter(
                (Equipment.name.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.equipment_code.ilike(f'%{safe_q}%', escape='\\')) |
                (User.first_name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.last_name.ilike(f'%{safe_q}%', escape='\\'))
            )
        if department != 'all':
            ret_query = ret_query.filter(User.department == department)
        if category_id:
            ret_query = ret_query.filter(Equipment.category_id == category_id)
        if location_id:
            ret_query = ret_query.filter(Equipment.location_id == location_id)
        if role_filter in {'student', 'teacher', 'staff', 'admin'}:
            ret_query = ret_query.filter(User.role == role_filter)

        all_returns = ret_query.all()
        if target_year:
            filtered_returns = [r for r in all_returns if r.return_date and r.return_date.year == target_year]
        else:
            filtered_returns = all_returns

        # 3. Filtered Equipment Inventory
        eq_query = Equipment.query
        if safe_q:
            eq_query = eq_query.filter(
                (Equipment.name.ilike(f'%{safe_q}%', escape='\\')) |
                (Equipment.equipment_code.ilike(f'%{safe_q}%', escape='\\'))
            )
        if category_id:
            eq_query = eq_query.filter(Equipment.category_id == category_id)
        if location_id:
            eq_query = eq_query.filter(Equipment.location_id == location_id)
        filtered_eq = eq_query.all()

        # 4. Filtered BorrowRequests & Issues
        req_query = (
            BorrowRequest.query
            .join(User, BorrowRequest.user_id == User.user_id)
            .join(Equipment, BorrowRequest.equipment_id == Equipment.equipment_id)
        )
        if department != 'all':
            req_query = req_query.filter(User.department == department)
        if category_id:
            req_query = req_query.filter(Equipment.category_id == category_id)
        if location_id:
            req_query = req_query.filter(Equipment.location_id == location_id)
        if role_filter in {'student', 'teacher', 'staff', 'admin'}:
            req_query = req_query.filter(User.role == role_filter)
        if safe_q:
            req_query = req_query.filter(
                (Equipment.name.ilike(f'%{safe_q}%', escape='\\')) |
                (User.first_name.ilike(f'%{safe_q}%', escape='\\'))
            )
        all_reqs = req_query.all()
        if target_year:
            all_reqs = [r for r in all_reqs if r.request_date and r.request_date.year == target_year]

        issue_count = IssueReport.query.filter_by(status='pending').count()

        # --- KPIs ---
        total_borrows = len(filtered_bw)
        returned_count = sum(1 for b in filtered_bw if b.status == 'returned')
        overdue_count = sum(1 for b in filtered_bw if b.is_overdue)
        borrowed_on_time = sum(1 for b in filtered_bw if b.status in ['borrowed', 'overdue'] and not b.is_overdue)
        active_count = borrowed_on_time + overdue_count
        return_rate = round((returned_count / total_borrows) * 100, 1) if total_borrows > 0 else 0.0
        total_avail_qty = sum(e.available_quantity for e in filtered_eq)
        total_stock_qty = sum(e.total_quantity for e in filtered_eq)
        pending_reqs_count = sum(1 for r in all_reqs if r.status == 'pending')

        fines_revenue = 0.0
        for r in filtered_returns:
            if r.fine and r.fine.payment_status == 'paid':
                fines_revenue += float(r.fine.total_fine or 0.0)

        # --- Chart 1: Borrow Status Pie ---
        status_pie = {
            'labels': ['คืนแล้ว', 'กำลังยืม (ปกติ)', 'เกินกำหนดคืน'],
            'values': [returned_count, borrowed_on_time, overdue_count]
        }

        # --- Chart 2: Monthly Borrow vs Return (12 Months) ---
        thai_months = ['ม.ค.', 'ก.พ.', 'มี.ค.', 'เม.ย.', 'พ.ค.', 'มิ.ย.', 'ก.ค.', 'ส.ค.', 'ก.ย.', 'ต.ค.', 'พ.ย.', 'ธ.ค.']
        monthly_borrow = [0] * 12
        monthly_return = [0] * 12
        for b in filtered_bw:
            if b.borrow_date:
                monthly_borrow[b.borrow_date.month - 1] += 1
        for r in filtered_returns:
            if r.return_date:
                monthly_return[r.return_date.month - 1] += 1

        # --- Chart 3: Borrowings by User Role (Doughnut) ---
        role_map = {
            'student': 'นักเรียน/นักศึกษา',
            'teacher': 'อาจารย์/ครูผู้สอน',
            'staff': 'เจ้าหน้าที่พัสดุ',
            'admin': 'ผู้ดูแลระบบ'
        }
        role_counts = {k: 0 for k in role_map}
        for b in filtered_bw:
            if b.user and b.user.role in role_counts:
                role_counts[b.user.role] += 1
        role_labels = [role_map[k] for k, v in role_counts.items() if v > 0]
        role_values = [v for v in role_counts.values() if v > 0]
        if not role_values:
            role_labels = ['ยังไม่มีข้อมูล']
            role_values = [0]

        # --- Chart 4: Borrowings by Category (Horizontal Bar) ---
        cat_counts = {}
        for b in filtered_bw:
            cat_name = b.equipment.category.category_name if (b.equipment and b.equipment.category) else 'ไม่ระบุหมวดหมู่'
            cat_counts[cat_name] = cat_counts.get(cat_name, 0) + 1
        cat_sorted = sorted(cat_counts.items(), key=lambda x: x[1], reverse=True)

        # --- Chart 5: Department Treemap ---
        dept_counts = {}
        for b in filtered_bw:
            d_name = (b.user.department.strip() if (b.user and b.user.department and b.user.department.strip()) else 'ไม่ระบุสาขา/แผนก')
            dept_counts[d_name] = dept_counts.get(d_name, 0) + 1
        dept_sorted = sorted(dept_counts.items(), key=lambda x: x[1], reverse=True)
        dept_total = sum(v for _, v in dept_sorted) or 1
        dept_treemap = [
            {'name': k, 'count': v, 'pct': round((v / dept_total) * 100, 1)}
            for k, v in dept_sorted
        ]

        # --- Chart 6: Inventory Stock Status Pie ---
        inv_avail = sum(e.available_quantity for e in filtered_eq)
        inv_borrowed = sum(max(0, e.total_quantity - e.available_quantity) for e in filtered_eq if e.status != 'maintenance')
        inv_maint = sum(e.total_quantity for e in filtered_eq if e.status == 'maintenance')
        inventory_pie = {
            'labels': ['พร้อมให้ยืมในคลัง', 'กำลังถูกยืมออก', 'ส่งซ่อม/ชำรุด'],
            'values': [inv_avail, inv_borrowed, inv_maint]
        }

        # --- Chart 7: Workflow Funnel / Diverging Stages ---
        req_approved = sum(1 for r in all_reqs if r.status == 'approved')
        req_rejected = sum(1 for r in all_reqs if r.status == 'rejected')
        workflow_funnel = {
            'labels': ['คำขอรออนุมัติ', 'อนุมัติแล้ว', 'กำลังยืมอยู่', 'คืนเรียบร้อย', 'ปฏิเสธคำขอ', 'ปัญหาแจ้งค้าง'],
            'values': [pending_reqs_count, req_approved, active_count, returned_count, req_rejected, issue_count]
        }

        # --- Chart 8: Top Borrowed Equipment (Horizontal Bar) ---
        eq_borrow_counts = {}
        for b in filtered_bw:
            if b.equipment:
                short_name = b.equipment.name.split('(')[0].strip()
                eq_borrow_counts[short_name] = eq_borrow_counts.get(short_name, 0) + b.quantity
        top_eq_sorted = sorted(eq_borrow_counts.items(), key=lambda x: x[1], reverse=True)[:6]

        return jsonify({
            'kpis': {
                'total_borrows': total_borrows,
                'total_avail_qty': total_avail_qty,
                'total_stock_qty': total_stock_qty,
                'return_rate': return_rate,
                'active_count': active_count,
                'overdue_count': overdue_count,
                'pending_reqs_count': pending_reqs_count,
                'fines_revenue': round(fines_revenue, 2),
                'equipment_items_count': len(filtered_eq),
            },
            'status_pie': status_pie,
            'monthly': {
                'labels': thai_months,
                'borrow': monthly_borrow,
                'return': monthly_return,
            },
            'role_doughnut': {
                'labels': role_labels,
                'values': role_values,
            },
            'category_bar': {
                'labels': [k for k, _ in cat_sorted],
                'values': [v for _, v in cat_sorted],
            },
            'dept_treemap': dept_treemap,
            'inventory_pie': inventory_pie,
            'workflow_funnel': workflow_funnel,
            'top_equipment_bar': {
                'labels': [k for k, _ in top_eq_sorted],
                'values': [v for _, v in top_eq_sorted],
            },
            'chart_year_label': f"พ.ศ. {target_year + 543}" if target_year else "ทุกปีรวมกัน"
        })

    # -------------------------------------------------------------
    # GOODS RECEIVING — การรับเข้าวัสดุและครุภัณฑ์ใหม่
    # -------------------------------------------------------------
    class _GroupedGoodsReceipt:
        """รวมใบรับเข้าจากแหล่งที่มาเดียวกันในวันเดียวกันและประเภทเดียวกันให้แสดงเป็นแถวเดียว"""

        def __init__(self, group):
            primary = group[0]
            source = (
                (primary.supplier_name or '').strip()
                or (primary.purchase_order.supplier.company_name if primary.purchase_order and primary.purchase_order.supplier else '')
                or '-'
            )
            date_key = primary.received_date.strftime('%Y%m%d') if primary.received_date else 'none'
            self.group_id = f"gr_{primary.receipt_id}_{date_key}"
            self.primary_receipt_id = primary.receipt_id
            self.receipt_number = primary.receipt_number
            self.receipts = group
            self.receipt_type = primary.receipt_type
            self.receipt_type_short = primary.receipt_type_short
            self.receipt_type_badge = primary.receipt_type_badge
            self.source_name = source
            self.received_date = max((r.received_date for r in group if r.received_date), default=primary.received_date)
            self.total_items = sum((r.total_items or len(r.items or [])) for r in group)
            self.total_quantity = sum((r.total_quantity or 0) for r in group)
            receivers = []
            for r in group:
                if r.receiver and r.receiver.full_name not in receivers:
                    receivers.append(r.receiver.full_name)
            self.receiver_names = ', '.join(receivers) if receivers else '-'
            refs = []
            for r in group:
                t = (r.document_ref or '').strip()
                if t and t not in refs:
                    refs.append(t)
            self.document_refs = ', '.join(refs) if refs else '-'
            notes = []
            for r in group:
                t = (r.note or '').strip()
                if t and t not in notes:
                    notes.append(t)
            self.note = '; '.join(notes)

    def _group_goods_receipts_by_source_day(receipts_list):
        """Group GoodsReceipt rows by (source_name, received calendar date, receipt_type)."""
        grouped = {}
        ordered_keys = []
        for r in receipts_list:
            source = (
                (r.supplier_name or '').strip()
                or (r.purchase_order.supplier.company_name if r.purchase_order and r.purchase_order.supplier else '')
                or '-'
            )
            r_day = r.received_date.date() if r.received_date else None
            key = (source.lower(), r_day, r.receipt_type)
            if key not in grouped:
                grouped[key] = []
                ordered_keys.append(key)
            grouped[key].append(r)
        return [_GroupedGoodsReceipt(grouped[k]) for k in ordered_keys]

    @app.route('/admin/goods-receiving')
    @roles_required('admin', 'staff')
    def goods_receiving():
        """หน้าหลักรับเข้าวัสดุ/ครุภัณฑ์ + ประวัติการรับเข้า"""
        status_filter = request.args.get('status', 'all')
        type_filter = request.args.get('type', 'all')
        search_query = request.args.get('q', '').strip()
        start_date = request.args.get('start_date', '').strip()
        end_date = request.args.get('end_date', '').strip()

        query = GoodsReceipt.query
        if status_filter != 'all':
            query = query.filter_by(status=status_filter)
        if type_filter != 'all':
            query = query.filter_by(receipt_type=type_filter)
        if search_query:
            safe_q = escape_like(search_query)
            query = query.filter(
                (GoodsReceipt.receipt_number.ilike(f'%{safe_q}%', escape='\\')) |
                (GoodsReceipt.supplier_name.ilike(f'%{safe_q}%', escape='\\')) |
                (GoodsReceipt.document_ref.ilike(f'%{safe_q}%', escape='\\'))
            )
        query = _apply_date_range_filter(query, GoodsReceipt.received_date, start_date, end_date)

        receipts = query.order_by(GoodsReceipt.received_date.desc()).all()
        grouped_receipts = _group_goods_receipts_by_source_day(receipts)

        # Stats
        total_receipts = GoodsReceipt.query.count()
        total_items_received = db.session.query(db.func.sum(GoodsReceipt.total_quantity)).scalar() or 0
        this_month = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0)
        month_receipts = GoodsReceipt.query.filter(GoodsReceipt.received_date >= this_month).count()

        # Pending POs for quick receive (grouped by supplier + day, filtered by date if selected)
        po_query = PurchaseOrder.query.filter_by(status='pending')
        po_query = _apply_date_range_filter(po_query, PurchaseOrder.order_date, start_date, end_date)
        pending_pos = po_query.order_by(PurchaseOrder.order_date.desc()).all()
        grouped_pending_pos = _group_purchase_orders_by_supplier_day(pending_pos)

        return render_template(
            'admin/goods_receiving.html',
            receipts=receipts,
            grouped_receipts=grouped_receipts,
            status_filter=status_filter,
            type_filter=type_filter,
            search_query=search_query,
            start_date=start_date,
            end_date=end_date,
            total_receipts=total_receipts,
            total_items_received=total_items_received,
            month_receipts=month_receipts,
            pending_pos=pending_pos,
            grouped_pending_pos=grouped_pending_pos
        )

    @app.route('/admin/goods-receiving/new', methods=['GET', 'POST'])
    @roles_required('admin', 'staff')
    def goods_receiving_new():
        """บันทึกการรับเข้าวัสดุ/ครุภัณฑ์ใหม่ (รับเข้าตรง)"""
        if request.method == 'POST':
            receipt_type = request.form.get('receipt_type', 'direct')
            supplier_name = request.form.get('supplier_name', '').strip()
            document_ref = request.form.get('document_ref', '').strip()
            note = request.form.get('note', '').strip()
            received_date_str = request.form.get('received_date', '')

            # Parse received date
            if received_date_str:
                try:
                    received_date = datetime.strptime(received_date_str, '%Y-%m-%d')
                except ValueError:
                    received_date = datetime.utcnow()
            else:
                received_date = datetime.utcnow()

            # Auto-generate receipt number
            receipt_number = generate_next_receipt_number(receipt_type)

            staff_user = User.query.get(session['user_id'])

            receipt = GoodsReceipt(
                receipt_number=receipt_number,
                receipt_type=receipt_type,
                supplier_name=supplier_name or None,
                received_date=received_date,
                status='completed',
                note=note or None,
                document_ref=document_ref or None,
                received_by=staff_user.user_id
            )
            db.session.add(receipt)
            db.session.flush()

            # Parse items
            item_names = request.form.getlist('item_name[]')
            item_codes = request.form.getlist('item_code[]')
            quantities = request.form.getlist('quantity[]')
            units = request.form.getlist('unit[]')
            conditions = request.form.getlist('condition[]')
            equipment_ids = request.form.getlist('equipment_id[]')
            item_notes = request.form.getlist('item_note[]')

            total_items_count = 0
            total_qty = 0
            items_updated = 0

            for i in range(len(item_names)):
                name = item_names[i].strip() if i < len(item_names) else ''
                if not name:
                    continue

                code = item_codes[i].strip() if i < len(item_codes) else ''
                unit = units[i].strip() if i < len(units) and units[i].strip() else 'ชิ้น'
                condition = conditions[i] if i < len(conditions) else 'new'
                item_note = item_notes[i].strip() if i < len(item_notes) else ''

                try:
                    qty = max(1, int(quantities[i])) if i < len(quantities) else 1
                except (ValueError, TypeError):
                    qty = 1

                eq_id = None
                if i < len(equipment_ids) and equipment_ids[i] and str(equipment_ids[i]).isdigit():
                    eq_id = int(equipment_ids[i])

                # Create receipt item
                ri = GoodsReceiptItem(
                    receipt_id=receipt.receipt_id,
                    equipment_id=eq_id,
                    item_name=name,
                    item_code=code,
                    quantity=qty,
                    unit=unit,
                    condition=condition,
                    note=item_note or None,
                    inventory_updated=False
                )
                db.session.add(ri)

                # Auto-update equipment quantity
                if eq_id:
                    eq = Equipment.query.get(eq_id)
                    if eq:
                        eq.total_quantity += qty
                        eq.available_quantity += qty
                        if eq.status in ['borrowed', 'maintenance', 'damaged'] and eq.available_quantity > 0:
                            eq.status = 'available'
                        ri.inventory_updated = True
                        items_updated += 1

                total_items_count += 1
                total_qty += qty

            if total_items_count == 0:
                db.session.rollback()
                flash('กรุณาเพิ่มรายการวัสดุ/ครุภัณฑ์อย่างน้อย 1 รายการ', 'danger')
                return redirect(url_for('goods_receiving_new'))

            receipt.total_items = total_items_count
            receipt.total_quantity = total_qty
            record_audit('goods_received', 'goods_receipt', receipt.receipt_number, {
                'items': total_items_count, 'quantity': total_qty, 'stock_updates': items_updated
            })
            db.session.commit()

            flash(
                f'บันทึกการรับเข้าเลขที่ {receipt.receipt_number} สำเร็จ! '
                f'({total_items_count} รายการ รวม {total_qty} ชิ้น'
                f'{f", อัปเดตสต็อก {items_updated} รายการ" if items_updated else ""})',
                'success'
            )
            return redirect(url_for('goods_receiving_detail', receipt_id=receipt.receipt_id))

        # GET — render form
        equipment_list = Equipment.query.order_by(Equipment.name.asc()).all()
        categories = Category.query.order_by(Category.category_name.asc()).all()
        locations = Location.query.order_by(Location.location_name.asc()).all()
        suppliers = Supplier.query.order_by(Supplier.company_name.asc()).all()

        return render_template(
            'admin/goods_receiving_new.html',
            equipment_list=equipment_list,
            categories=categories,
            locations=locations,
            suppliers=suppliers,
            today_date=datetime.utcnow().strftime('%Y-%m-%d')
        )

    @app.route('/admin/goods-receiving/from-po/<int:po_id>', methods=['POST'])
    @roles_required('admin', 'staff')
    def goods_receiving_from_po(po_id):
        """รับเข้าจากใบสั่งซื้อ (PO) — อัปเดตสต็อกอัตโนมัติ"""
        po = PurchaseOrder.query.get_or_404(po_id)
        if po.status == 'received':
            flash('ใบสั่งซื้อนี้ได้รับการตรวจรับเข้าคลังแล้ว', 'warning')
            return redirect(url_for('goods_receiving'))

        staff_user = User.query.get(session['user_id'])

        # Auto-generate receipt number
        receipt_number = generate_next_receipt_number('purchase')

        receipt = GoodsReceipt(
            receipt_number=receipt_number,
            po_id=po.po_id,
            receipt_type='purchase',
            supplier_name=po.supplier.company_name,
            received_date=datetime.utcnow(),
            status='completed',
            note=f'รับเข้าจากใบสั่งซื้อ {po.po_number}',
            document_ref=po.po_number,
            received_by=staff_user.user_id
        )
        db.session.add(receipt)
        db.session.flush()

        total_items = 0
        total_qty = 0
        items_updated = 0

        for po_item in po.items:
            if (po_item.status or 'pending') != 'pending':
                continue
            ri = GoodsReceiptItem(
                receipt_id=receipt.receipt_id,
                equipment_id=po_item.equipment_id,
                item_name=po_item.item_name,
                item_code=po_item.item_code,
                quantity=po_item.quantity,
                unit=po_item.unit,
                condition='new',
                inventory_updated=False
            )
            db.session.add(ri)
            po_item.status = 'received'
            po_item.received_quantity = po_item.quantity

            if po_item.equipment_id:
                eq = Equipment.query.get(po_item.equipment_id)
                if eq:
                    eq.total_quantity += po_item.quantity
                    eq.available_quantity += po_item.quantity
                    if eq.status in ['borrowed', 'maintenance', 'damaged'] and eq.available_quantity > 0:
                        eq.status = 'available'
                    ri.inventory_updated = True
                    items_updated += 1

            total_items += 1
            total_qty += po_item.quantity

        receipt.total_items = total_items
        receipt.total_quantity = total_qty

        # Update PO status
        po.status = 'received'
        record_audit('goods_received_from_po', 'goods_receipt', receipt.receipt_number, {
            'po_number': po.po_number, 'items': total_items, 'quantity': total_qty,
            'stock_updates': items_updated
        })
        db.session.commit()

        flash(
            f'ตรวจรับเข้าคลังจาก PO {po.po_number} สำเร็จ! '
            f'(เลขที่ใบรับ: {receipt.receipt_number}, {total_items} รายการ, อัปเดตสต็อก {items_updated} รายการ)',
            'success'
        )
        return redirect(url_for('goods_receiving_detail', receipt_id=receipt.receipt_id))

    @app.route('/admin/goods-receiving/<int:receipt_id>')
    @roles_required('admin', 'staff')
    def goods_receiving_detail(receipt_id):
        """ดูรายละเอียดใบรับเข้าวัสดุ/ครุภัณฑ์"""
        receipt = GoodsReceipt.query.get_or_404(receipt_id)
        return render_template('admin/goods_receiving_detail.html', receipt=receipt)

    @app.route('/admin/goods-receiving/<int:receipt_id>/delete', methods=['POST'])
    @roles_required('admin')
    def goods_receiving_delete(receipt_id):
        """ลบใบรับเข้า พร้อม rollback สต็อกที่อัปเดตไปแล้ว"""
        receipt = GoodsReceipt.query.get_or_404(receipt_id)
        receipt_number = receipt.receipt_number

        try:
            # Rollback inventory for items that were updated
            rollback_count = 0
            for item in receipt.items:
                if item.inventory_updated and item.equipment_id:
                    eq = Equipment.query.get(item.equipment_id)
                    if eq:
                        eq.total_quantity = max(0, eq.total_quantity - item.quantity)
                        eq.available_quantity = max(0, eq.available_quantity - item.quantity)
                        if eq.available_quantity == 0 and eq.total_quantity > 0:
                            eq.status = 'borrowed'
                        rollback_count += 1

            # If receipt was from PO, revert matching PO items & PO status back to pending
            if receipt.po_id and receipt.purchase_order:
                deleted_names = {(it.item_name, it.equipment_id) for it in (receipt.items or [])}
                for poi in (receipt.purchase_order.items or []):
                    if (poi.item_name, poi.equipment_id) in deleted_names and poi.status == 'received':
                        poi.status = 'pending'
                        poi.received_quantity = None
                receipt.purchase_order.status = 'pending'

            record_audit('goods_receipt_deleted', 'goods_receipt', receipt.receipt_number, {
                'inventory_rollbacks': rollback_count
            })
            db.session.delete(receipt)
            db.session.commit()

            msg = f'ลบใบรับเข้าเลขที่ {receipt_number} เรียบร้อยแล้ว'
            if rollback_count > 0:
                msg += f' (คืนค่าสต็อก {rollback_count} รายการ)'
            flash(msg, 'success')
        except Exception as e:
            db.session.rollback()
            flash(f'เกิดข้อผิดพลาดในการลบใบรับเข้า: {str(e)}', 'danger')

        return redirect(url_for('goods_receiving'))

    @app.route('/admin/goods-receiving/<int:receipt_id>/print')
    @roles_required('admin', 'staff')
    def goods_receiving_print(receipt_id):
        """พิมพ์ใบรับเข้าวัสดุ/ครุภัณฑ์ (เอกสารทางการ)"""
        receipt = GoodsReceipt.query.get_or_404(receipt_id)
        return render_template('admin/goods_receiving_print.html', receipt=receipt)

    @app.route('/api/equipment/create', methods=['POST'])
    @roles_required('admin', 'staff')
    def api_equipment_create():
        """สร้างรายการครุภัณฑ์ใหม่ผ่าน AJAX (ใช้จากหน้ารับเข้า)"""
        data = request.get_json() if request.is_json else request.form
        code = (data.get('equipment_code') or '').strip()
        name = (data.get('name') or '').strip()
        category_id = data.get('category_id', type=int) if hasattr(data, 'get') else None
        location_id = data.get('location_id', type=int) if hasattr(data, 'get') else None
        description = (data.get('description') or '').strip()

        if request.is_json:
            try:
                category_id = int(data.get('category_id', 0)) if data.get('category_id') else None
                location_id = int(data.get('location_id', 0)) if data.get('location_id') else None
            except (ValueError, TypeError):
                category_id = None
                location_id = None

        if not name:
            return jsonify({'success': False, 'message': 'กรุณาระบุชื่อรายการ'}), 400

        if not category_id or not location_id:
            return jsonify({'success': False, 'message': 'กรุณาเลือกหมวดหมู่และสถานที่จัดเก็บ'}), 400

        if not code:
            code = generate_next_equipment_code()
        elif Equipment.query.filter_by(equipment_code=code).first():
            return jsonify({'success': False, 'message': f'รหัสพัสดุ/ครุภัณฑ์ {code} มีอยู่ในระบบแล้ว'}), 400

        eq = Equipment(
            equipment_code=code,
            name=name,
            category_id=category_id,
            location_id=location_id,
            total_quantity=0,
            available_quantity=0,
            status='available',
            description=description
        )
        db.session.add(eq)
        db.session.commit()

        return jsonify({
            'success': True,
            'equipment': eq.to_dict(),
            'message': f'สร้างรายการ {name} ({code}) สำเร็จ'
        })

    # -------------------------------------------------------------
    # AI / SMART CHATBOT ASSISTANT API (แชทบอทผู้ช่วยอัจฉริยะ)
    # -------------------------------------------------------------
    @app.route('/api/chatbot', methods=['POST'])
    def api_chatbot():
        """API สำหรับแชทบอทผู้ช่วยอัจฉริยะ เชื่อมต่อฐานข้อมูลเรียลไทม์ (และ Gemini API ถ้าระบุไว้)"""
        data = request.get_json(silent=True) or {}
        message = (data.get('message') or '').strip()
        history = data.get('history') or []

        current_user = None
        if 'user_id' in session:
            current_user = db.session.get(User, session['user_id'])

        result = chatbot_service.process_chat_message(message, user=current_user, history=history)
        return jsonify(result)

    return app

if __name__ == '__main__':
    app = create_app()
    print("ระบบยืม-คืนวัสดุและครุภัณฑ์ วิทยาลัยการอาชีพหนองหาน พร้อมทำงานที่ http://127.0.0.1:5000")
    app.run(debug=os.environ.get('FLASK_DEBUG', '').lower() == 'true', host='0.0.0.0', port=5000)
