import base64
import io
import json
import os
import re
import secrets
import socket
import threading
import time
import uuid
from functools import wraps
from urllib.parse import urlparse

import qrcode
from flask import Flask, g, jsonify, request, send_file, send_from_directory
from PIL import Image, ImageDraw, ImageFont, ImageOps
from waitress import serve

from db import (
    BACKUP_DIR,
    BASE_DIR,
    DATA_DIR,
    IS_SERVERLESS,
    backup_database,
    get_all_settings,
    get_customer,
    get_db,
    hash_pin,
    init_db,
    next_sequence,
    row_to_contact,
    row_to_customer,
    row_to_dish,
    row_to_ledger,
    row_to_order,
    row_to_receipt,
    row_to_staff,
    row_to_table,
    set_setting,
    upsert_customer,
    verify_pin,
)
from security import (
    ALL_WORKER_PERMS,
    GENERIC_DOC,
    GENERIC_NAME,
    issue_token,
    normalize_name,
    normalize_phone,
    normalize_text,
    parse_token,
    sign_receipt,
    validate_doc,
    verify_receipt,
    verify_token,
)
from pdf_ticket import get_or_create_receipt_pdf, get_receipt_pdf_bytes, invalidate_receipt_pdf_cache
from box_manager import export_box_package, import_box_package, reset_or_create_new_box
from cloud_sync import (
    SENSITIVE_SETTING_KEYS,
    _contact_to_cloud,
    _customer_to_cloud,
    _dish_to_cloud,
    _ledger_to_cloud,
    _order_to_cloud,
    _receipt_to_cloud,
    _staff_to_cloud,
    _table_to_cloud,
    delete_entity_from_cloud,
    ensure_postgres_schema,
    full_bidirectional_sync,
    get_cloud_config,
    get_cloud_health,
    get_schema_sql,
    is_cloud_configured,
    is_cloud_enabled,
    maybe_pull_cloud,
    pull_cloud_updates,
    push_entity_to_cloud,
    supabase_request,
    upload_image_to_supabase,
)

ASSETS_DIR = os.path.join(BASE_DIR, "assets")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads") if IS_SERVERLESS else os.path.join(ASSETS_DIR, "uploads")
FONTS_DIR = os.path.join(ASSETS_DIR, "fonts")
try:
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    if not IS_SERVERLESS:
        os.makedirs(FONTS_DIR, exist_ok=True)
except OSError:
    pass

app = Flask(__name__, static_folder=None)

_rate_lock = threading.Lock()
LOGIN_ATTEMPTS = {}
ORDER_RATE_LIMITS = {}
DELIVERY_RATE_LIMITS = {}
TRACK_RATE_LIMITS = {}

STAGES = ("espera", "preparando", "camino", "entregado")
TRACKED_MODES = ("Delivery", "Para Llevar")


def _extract_token() -> str:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    tok = request.headers.get("X-Admin-Token", "")
    if tok:
        return tok.strip()
    return ""


def get_current_session():
    if hasattr(g, "_validated_session"):
        return g._validated_session
    sess = parse_token(_extract_token())
    if not sess:
        g._validated_session = None
        return None
    try:
        with get_db() as conn:
            if sess.get("role") == "admin":
                settings = get_all_settings(conn)
                current_tv = int(settings.get("admin_token_version", 1) or 1)
                if int(sess.get("tv", 1)) != current_tv:
                    g._validated_session = None
                    return None
            else:
                srow = conn.execute(
                    "SELECT id, name, active, perms, pin_hash FROM staff_users WHERE id = ?",
                    (str(sess.get("user_id") or ""),),
                ).fetchone()
                if not srow or not bool(srow["active"]):
                    g._validated_session = None
                    return None
                expected_pf = str(srow["pin_hash"] or "")[-16:]
                tok_pf = str(sess.get("pf") or "")
                if tok_pf and expected_pf and not secrets.compare_digest(tok_pf, expected_pf):
                    g._validated_session = None
                    return None
                try:
                    live_perms = json.loads(srow["perms"] or "[]")
                    if isinstance(live_perms, list):
                        sess["perms"] = [p for p in live_perms if p in ALL_WORKER_PERMS]
                except Exception:
                    pass
                sess["user_name"] = str(srow["name"] or sess.get("user_name") or "Trabajador")
    except Exception:
        g._validated_session = None
        return None
    g._validated_session = sess
    return sess


def is_authenticated() -> bool:
    return get_current_session() is not None


def is_admin() -> bool:
    sess = get_current_session()
    return bool(sess and sess.get("role") == "admin")


def has_any_perm(*perms) -> bool:
    sess = get_current_session()
    if not sess:
        return False
    if sess.get("role") == "admin":
        return True
    user_perms = set(sess.get("perms") or [])
    return any(p in user_perms for p in perms)


def admin_required(fn):
    """Protege rutas del panel: exige sesion de Administrador."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if request.method == "OPTIONS":
            return ("", 204)
        sess = get_current_session()
        if not sess:
            return jsonify({"success": False, "auth": False, "error": "Sesión no autorizada. Ingresa tu PIN."}), 401
        if sess.get("role") != "admin":
            return jsonify({"success": False, "error": "Esta acción es exclusiva del Administrador."}), 403
        return fn(*args, **kwargs)

    return wrapper


def auth_required(fn):
    """Exige sesion valida (Administrador o Trabajador)."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if request.method == "OPTIONS":
            return ("", 204)
        if not is_authenticated():
            return jsonify({"success": False, "auth": False, "error": "Sesión no autorizada. Ingresa tu PIN."}), 401
        return fn(*args, **kwargs)

    return wrapper


def perm_required(*perms):
    """Exige Administrador o Trabajador con al menos uno de los permisos indicados."""

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if request.method == "OPTIONS":
                return ("", 204)
            sess = get_current_session()
            if not sess:
                return jsonify({"success": False, "auth": False, "error": "Sesión no autorizada. Ingresa tu PIN."}), 401
            if not has_any_perm(*perms):
                return jsonify({"success": False, "error": "No tienes permiso habilitado para esta sección."}), 403
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def _hit_rate_limit(bucket: dict, key: str, limit: int, window: float) -> bool:
    """True si se supero el limite (no registra el golpe cuando ya esta bloqueado)."""
    now = time.time()
    with _rate_lock:
        stamps = [t for t in bucket.get(key, []) if now - t < window]
        if len(stamps) >= limit:
            bucket[key] = stamps
            return True
        stamps.append(now)
        bucket[key] = stamps
        return False


def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# Inicializar SQLite WAL y migrar db.json si corresponde (compatible con Vercel, Gunicorn y Waitress)
init_db(get_local_ip())
if is_cloud_enabled():
    try:
        maybe_pull_cloud(min_interval=0.0)
    except Exception:
        pass


def _allowed_origin(origin: str) -> bool:
    if not origin:
        return False
    env_allowed = [o.strip().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
    clean = origin.rstrip("/")
    if clean in env_allowed:
        return True
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if (
        host in ("localhost", "127.0.0.1")
        or host.startswith("192.168.")
        or host.startswith("10.")
        or host.endswith(".vercel.app")
    ):
        return True
    try:
        with get_db() as conn:
            pub = str(get_all_settings(conn).get("public_url") or "").strip().rstrip("/")
        if pub and clean == pub:
            return True
    except Exception:
        pass
    return False


ALL_FEATURE_FLAGS = (
    "use_tables_qr",
    "use_kitchen_kds",
    "use_stock",
    "use_barcode",
    "use_weight_measure",
    "use_credit_ledger",
    "use_variants",
    "use_expiry_lots",
)

BUSINESS_PROFILES = {
    "gastronomia": {
        "id": "gastronomia",
        "label": "Gastronomía",
        "subtitle": "Restaurantes, cevicherías, cafés, pollerías, bares y dark kitchens",
        "module_labels": {
            "mod-1": "Comandas",
            "mod-2": "Salón",
            "mod-3": "Carta",
            "mod-4": "Directorio",
            "mod-5": "Caja",
        },
        "default_flags": {
            "use_tables_qr": True,
            "use_kitchen_kds": True,
            "use_stock": False,
            "use_barcode": False,
            "use_weight_measure": False,
            "use_credit_ledger": False,
            "use_variants": False,
            "use_expiry_lots": False,
        },
    },
    "bodega": {
        "id": "bodega",
        "label": "Bodega & Minimarket",
        "subtitle": "Bodegas, minimarkets, licorerías, verdulerías, carnicerías y pet shops",
        "module_labels": {
            "mod-1": "Pedidos",
            "mod-2": "Venta Rápida",
            "mod-3": "Almacén",
            "mod-4": "Clientes",
            "mod-5": "Caja",
        },
        "default_flags": {
            "use_tables_qr": False,
            "use_kitchen_kds": False,
            "use_stock": True,
            "use_barcode": True,
            "use_weight_measure": True,
            "use_credit_ledger": True,
            "use_variants": False,
            "use_expiry_lots": False,
        },
    },
    "tienda": {
        "id": "tienda",
        "label": "Tienda & Ferretería",
        "subtitle": "Ferreterías, zapaterías, ropa, librerías, bazares y electrónica",
        "module_labels": {
            "mod-1": "Pedidos",
            "mod-2": "Mostrador",
            "mod-3": "Catálogo",
            "mod-4": "Clientes",
            "mod-5": "Caja",
        },
        "default_flags": {
            "use_tables_qr": False,
            "use_kitchen_kds": False,
            "use_stock": True,
            "use_barcode": True,
            "use_weight_measure": True,
            "use_credit_ledger": True,
            "use_variants": True,
            "use_expiry_lots": False,
        },
    },
    "farmacia": {
        "id": "farmacia",
        "label": "Botica & Farmacia",
        "subtitle": "Farmacias, boticas, tiendas naturistas y ópticas",
        "module_labels": {
            "mod-1": "Despacho",
            "mod-2": "Mostrador",
            "mod-3": "Inventario",
            "mod-4": "Clientes",
            "mod-5": "Caja",
        },
        "default_flags": {
            "use_tables_qr": False,
            "use_kitchen_kds": False,
            "use_stock": True,
            "use_barcode": True,
            "use_weight_measure": False,
            "use_credit_ledger": False,
            "use_variants": False,
            "use_expiry_lots": True,
        },
    },
}


def _resolve_business_config(settings: dict) -> dict:
    env_profile = str(os.environ.get("BUSINESS_PROFILE", "")).strip().lower()
    raw_profile = str(settings.get("business_profile") or env_profile or "gastronomia").strip().lower()
    if raw_profile not in BUSINESS_PROFILES:
        raw_profile = "gastronomia"
    prof = BUSINESS_PROFILES[raw_profile]

    saved_flags = settings.get("feature_flags")
    if isinstance(saved_flags, str):
        try:
            saved_flags = json.loads(saved_flags)
        except Exception:
            saved_flags = {}
    if not isinstance(saved_flags, dict):
        saved_flags = {}

    merged_flags = {}
    for k in ALL_FEATURE_FLAGS:
        if k in saved_flags:
            merged_flags[k] = bool(saved_flags[k])
        else:
            merged_flags[k] = bool(prof["default_flags"].get(k, False))

    b_name = str(settings.get("restaurant_name") or os.environ.get("BUSINESS_NAME") or "Espadazo Marino").strip()
    b_logo = str(settings.get("business_logo") or "").strip()
    if "onboarding_completed" in settings:
        onboarding_done = bool(settings.get("onboarding_completed"))
    else:
        # En instalaciones nuevas con env REQUIRE_ONBOARDING=1 se abre el asistente inicial
        onboarding_done = str(os.environ.get("REQUIRE_ONBOARDING", "0")).strip().lower() not in ("1", "true", "yes")

    return {
        "restaurant_name": b_name,
        "business_logo": b_logo,
        "business_profile": raw_profile,
        "profile_label": prof["label"],
        "profile_subtitle": prof["subtitle"],
        "module_labels": dict(prof["module_labels"]),
        "feature_flags": merged_flags,
        "onboarding_completed": onboarding_done,
    }


def _check_license_status():
    """Control remoto de licencia SaaS via variables de entorno en Vercel (LICENSE_ACTIVE / LICENSE_EXPIRES)."""
    raw_active = str(os.environ.get("LICENSE_ACTIVE", "1")).strip().lower()
    if raw_active in ("0", "false", "off", "paused", "suspended", "no"):
        return False, "Tu licencia de uso se encuentra temporalmente pausada."
    exp_str = str(os.environ.get("LICENSE_EXPIRES", "")).strip()
    if exp_str and re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp_str):
        today_str = time.strftime("%Y-%m-%d")
        if today_str > exp_str:
            return False, f"Tu periodo de suscripción venció el {exp_str}."
    return True, ""


def _render_license_suspended_html(reason: str) -> str:
    contact = str(os.environ.get("LICENSE_CONTACT", "The Frog S.A.C.")).strip()
    wa_raw = re.sub(r"\D", "", str(os.environ.get("LICENSE_WHATSAPP", "")))
    wa_btn = (
        f'<a href="https://wa.me/{wa_raw}?text=Hola%2C%20deseo%20reactivar%20mi%20licencia%20del%20sistema." '
        f'target="_blank" rel="noopener" style="display:inline-block;margin-top:18px;padding:12px 22px;'
        f'border-radius:12px;background:#25D366;color:#fff;font-weight:700;text-decoration:none;">'
        f'Contactar a Soporte por WhatsApp</a>'
        if len(wa_raw) >= 9
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Licencia Pausada — {contact}</title></head>
<body style="margin:0;font-family:system-ui,-apple-system,sans-serif;background:#0B111A;color:#F1F5F9;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:20px;">
  <div style="max-width:440px;width:100%;background:#151D2A;border:1px solid #29384D;border-radius:18px;padding:28px;text-align:center;box-shadow:0 20px 50px rgba(0,0,0,0.4);">
    <div style="width:52px;height:52px;border-radius:14px;background:rgba(224,93,56,0.16);color:#E05D38;display:flex;align-items:center;justify-content:center;margin:0 auto 14px;font-size:24px;font-weight:800;">!</div>
    <h1 style="margin:0 0 10px;font-size:1.3rem;">Servicio temporalmente pausado</h1>
    <p style="margin:0 0 12px;color:#94A3B8;font-size:0.92rem;line-height:1.5;">{reason}</p>
    <p style="margin:0;color:#CBD5E1;font-size:0.84rem;line-height:1.5;">Tus datos y registros están seguros y respaldados. Comunícate con <strong>{contact}</strong> para reactivar el acceso.</p>
    {wa_btn}
  </div>
</body></html>"""


@app.before_request
def enforce_license_guard():
    if request.method == "OPTIONS":
        return None
    if request.path in ("/api/health",) or request.path.startswith("/assets/"):
        return None
    ok, reason = _check_license_status()
    if not ok:
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "license_suspended": True, "error": reason}), 402
        return app.response_class(_render_license_suspended_html(reason), status=402, mimetype="text/html")
    return None


@app.after_request
def add_security_and_cache_headers(response):
    if request.path.startswith("/api/") or request.path in ("/admin",) or request.path.startswith("/seguimiento"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"

    origin = request.headers.get("Origin")
    if origin and _allowed_origin(origin):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Admin-Token"

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


@app.route("/api/<path:_any>", methods=["OPTIONS"])
def api_options(_any):
    return ("", 204)


def _load_portable_font(filename: str, size: int):
    path = os.path.join(FONTS_DIR, filename)
    if os.path.exists(path):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default()


def consolidate_table_orders(table_id: str, orders: list) -> dict:
    """Consolida todas las ordenes no pagadas (cuenta abierta) de una mesa y agrupa items repetidos."""
    unpaid = [o for o in orders if str(o.get("table_id")) == str(table_id) and not o.get("paid", False)]
    pending_count = len([o for o in unpaid if o.get("status") == "pedido"])
    delivered_count = len([o for o in unpaid if o.get("status") == "entregado"])
    total_amount = sum(float(o.get("total", 0)) for o in unpaid)

    grouped = {}
    for o in unpaid:
        is_pending = o.get("status") == "pedido"
        for it in o.get("items", []):
            name = str(it.get("name", "Platillo")).strip()
            option = str(it.get("option", "")).strip()
            unit_price = float(it.get("price", 0))
            qty = int(it.get("qty", 1))
            key = (name.lower(), option.lower())

            if key not in grouped:
                grouped[key] = {
                    "name": name,
                    "option": option,
                    "unit_price": unit_price,
                    "qty": 0,
                    "qty_pending": 0,
                    "qty_delivered": 0,
                    "subtotal": 0.0,
                }
            grouped[key]["qty"] += qty
            if is_pending:
                grouped[key]["qty_pending"] += qty
            else:
                grouped[key]["qty_delivered"] += qty
            grouped[key]["subtotal"] += unit_price * qty

    return {
        "is_occupied": len(unpaid) > 0,
        "active_orders": pending_count,
        "delivered_unpaid_orders": delivered_count,
        "unpaid_orders_count": len(unpaid),
        "open_total": total_amount,
        "consolidated_items": list(grouped.values()),
    }


def _normalize_dish_images(d: dict) -> dict:
    raw_imgs = d.get("images")
    if isinstance(raw_imgs, list) and len(raw_imgs) > 0:
        clean = [str(x).strip() for x in raw_imgs if str(x).strip()][:5]
    elif d.get("img"):
        clean = [str(d["img"]).strip()]
    else:
        clean = []
    d_copy = dict(d)
    d_copy["images"] = clean
    d_copy["img"] = clean[0] if clean else "assets/duo_espadazo.webp"
    return d_copy


def _resolve_base_url(settings: dict) -> str:
    public_url = str(settings.get("public_url") or "").strip().rstrip("/")
    if public_url:
        return public_url
    if IS_SERVERLESS:
        try:
            return request.host_url.rstrip("/")
        except RuntimeError:
            pass
    host_ip = settings.get("host_ip") or get_local_ip()
    port = settings.get("port", 8080)
    return f"http://{host_ip}:{port}"


# --- WEB ROUTES ---


@app.route("/")
def public_menu():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/admin")
def admin_panel():
    return send_from_directory(BASE_DIR, "admin.html")


@app.route("/seguimiento")
@app.route("/seguimiento/<token>")
def order_tracking_page(token=None):
    return send_from_directory(BASE_DIR, "seguimiento.html")


@app.route("/assets/<path:filename>")
def serve_assets(filename):
    if filename.startswith("uploads/") and IS_SERVERLESS:
        rel_name = filename[len("uploads/"):]
        cand = os.path.join(UPLOAD_DIR, rel_name)
        if os.path.exists(cand):
            return send_from_directory(UPLOAD_DIR, rel_name)
    return send_from_directory(ASSETS_DIR, filename)


@app.route("/QR_MESA_ESPADAZO_MARINO.png")
def serve_main_qr():
    return send_from_directory(BASE_DIR, "QR_MESA_ESPADAZO_MARINO.png")


@app.route("/qr_table/<table_id>")
def generate_table_qr(table_id):
    maybe_pull_cloud(min_interval=3.0)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM tables WHERE id = ?", (str(table_id),)).fetchone()
        settings = get_all_settings(conn)

    table_name = row["name"] if row else f"Mesa {table_id}"
    target_url = f"{_resolve_base_url(settings)}/?mesa={table_id}"

    qr = qrcode.QRCode(version=2, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=2)
    qr.add_data(target_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#1A1F26", back_color="#FFFFFF").convert("RGBA")

    W, H = 800, 1150
    card = Image.new("RGBA", (W, H), (248, 246, 242, 255))
    draw = ImageDraw.Draw(card)

    draw.rectangle([(0, 0), (W, 190)], fill="#FFFFFF")
    draw.rectangle([(0, 190), (W, 196)], fill="#C95332")

    logo_path = os.path.join(ASSETS_DIR, "logo_cropped.png")
    if os.path.exists(logo_path):
        logo_img = Image.open(logo_path).convert("RGBA")
        lw, lh = logo_img.size
        tw = 400
        th = int(lh * (tw / lw))
        logo_resized = logo_img.resize((tw, th), Image.Resampling.LANCZOS)
        card.paste(logo_resized, ((W - tw) // 2, 25), logo_resized)

    font_table = _load_portable_font("Roboto-Bold.ttf", 44)
    font_sub = _load_portable_font("Roboto-Bold.ttf", 24)
    font_instr = _load_portable_font("Roboto-Regular.ttf", 20)
    font_foot = _load_portable_font("Roboto-Regular.ttf", 16)

    draw.text((W // 2, 165), "— COCINA DEL MAR —", font=font_foot, fill="#C95332", anchor="mm")
    draw.text((W // 2, 255), f"¡BIENVENIDO A {table_name.upper()}!", font=font_table, fill="#1A1F26", anchor="mm")
    draw.text((W // 2, 310), "Escanea este código para ver la Carta Digital", font=font_sub, fill="#C95332", anchor="mm")
    draw.text((W // 2, 345), "Tus pedidos se asignarán automáticamente a tu mesa", font=font_instr, fill="#64707D", anchor="mm")

    qr_size = 460
    qr_resized = qr_img.resize((qr_size, qr_size), Image.Resampling.LANCZOS)
    box_pad = 20
    b_x1 = (W - qr_size) // 2 - box_pad
    b_y1 = 400 - box_pad
    b_x2 = (W + qr_size) // 2 + box_pad
    b_y2 = 400 + qr_size + box_pad
    draw.rounded_rectangle([(b_x1, b_y1), (b_x2, b_y2)], radius=20, fill="#FFFFFF", outline="#E8E3DA", width=2)
    card.paste(qr_resized, ((W - qr_size) // 2, 400), qr_resized)

    draw.text((W // 2, 920), "1. Abre tu cámara  •  2. Elige tus platos  •  3. Pide directo a cocina", font=font_instr, fill="#1A1F26", anchor="mm")
    draw.text((W // 2, 955), f"Enlace: {target_url}", font=font_foot, fill="#64707D", anchor="mm")

    draw.rectangle([(0, H - 75), (W, H)], fill="#141A21")
    draw.text((W // 2, H - 38), "Espadazo Marino • Sistema de Barra & Mesas Digitales", font=font_foot, fill="#94A3B8", anchor="mm")

    buf = io.BytesIO()
    card.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png", as_attachment=False)


# --- API ROUTES ---


@app.route("/api/health", methods=["GET"])
def api_health():
    if request.args.get("ping") == "1":
        pull_from_cloud(force=True)
    with get_db() as conn:
        cloud_on = is_cloud_enabled(conn)
        orders_cnt = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] if is_admin() else None
    cloud_reachable, cloud_error = get_cloud_health()
    out = {
        "ok": True,
        "engine": "sqlite-wal+supabase" if cloud_on else "sqlite-wal",
        "cloud_enabled": cloud_on,
        "cloud_reachable": cloud_reachable if cloud_on else False,
        "environment": "vercel-cloud" if IS_SERVERLESS else "local-pc",
    }
    if cloud_on and not cloud_reachable and cloud_error:
        out["cloud_error"] = cloud_error
    if orders_cnt is not None:
        out["orders"] = orders_cnt
    return jsonify(out)


@app.route("/api/auth/check", methods=["GET"])
def api_auth_check():
    sess = get_current_session()
    if not sess:
        return jsonify({"ok": False})
    # Si es trabajador, refrescar permisos y estado activo desde SQLite
    if sess.get("role") == "worker":
        maybe_pull_cloud(min_interval=3.0)
        with get_db() as conn:
            row = conn.execute("SELECT * FROM staff_users WHERE id = ?", (sess.get("user_id"),)).fetchone()
        if not row or not bool(row["active"]):
            return jsonify({"ok": False})
        u = row_to_staff(row)
        return jsonify({
            "ok": True,
            "user": {
                "id": u["id"],
                "name": u["name"],
                "role": "worker",
                "perms": u["perms"],
                "notes": u["notes"],
            },
        })
    return jsonify({
        "ok": True,
        "user": {
            "id": "admin",
            "name": "Administrador",
            "role": "admin",
            "perms": list(ALL_WORKER_PERMS),
            "notes": "",
        },
    })


@app.route("/api/login", methods=["POST"])
def api_login():
    client_ip = _client_ip()
    now = time.time()
    with _rate_lock:
        attempt = dict(LOGIN_ATTEMPTS.get(client_ip, {"count": 0, "locked_until": 0}))
        if attempt["locked_until"] > now:
            remaining = int(attempt["locked_until"] - now)
            return jsonify({"success": False, "error": f"Demasiados intentos. Bloqueado temporalmente por {remaining}s."}), 429

    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin", "")).strip()

    maybe_pull_cloud(min_interval=3.0)
    with get_db() as conn:
        settings = get_all_settings(conn)
        staff_rows = conn.execute("SELECT * FROM staff_users WHERE active = 1 ORDER BY created_at ASC").fetchall()
    stored_pin = settings.get("admin_pin_hash") or settings.get("admin_pin") or "1234"

    if verify_pin(str(stored_pin), pin):
        with _rate_lock:
            LOGIN_ATTEMPTS.pop(client_ip, None)
        if not str(stored_pin).startswith("pbkdf2_sha256$"):
            new_hash = hash_pin(pin)
            with get_db(write=True) as conn:
                set_setting(conn, "admin_pin_hash", new_hash)
                conn.execute("DELETE FROM settings WHERE key = 'admin_pin'")
            if is_cloud_enabled():
                push_entity_to_cloud(
                    "settings",
                    {"key": "admin_pin_hash", "value": json.dumps(new_hash, ensure_ascii=False)},
                    on_conflict="key",
                )
        user_obj = {"id": "admin", "name": "Administrador", "role": "admin", "perms": list(ALL_WORKER_PERMS), "notes": ""}
        admin_tv = int(settings.get("admin_token_version", 1) or 1)
        return jsonify({"success": True, "token": issue_token(role="admin", token_version=admin_tv), "user": user_obj})

    # Verificar PIN de Trabajadores activos
    for srow in staff_rows:
        if verify_pin(str(srow["pin_hash"] or ""), pin):
            with _rate_lock:
                LOGIN_ATTEMPTS.pop(client_ip, None)
            u = row_to_staff(srow)
            pin_fp = str(srow["pin_hash"] or "")[-16:]
            tok = issue_token(role="worker", user_id=u["id"], user_name=u["name"], perms=u["perms"], pin_fingerprint=pin_fp)
            return jsonify({"success": True, "token": tok, "user": u})

    with _rate_lock:
        attempt["count"] += 1
        if attempt["count"] >= 5:
            attempt["locked_until"] = now + 300
            LOGIN_ATTEMPTS[client_ip] = attempt
            return jsonify({"success": False, "error": "5 intentos fallidos. Bloqueado por 5 minutos por seguridad."}), 429
        LOGIN_ATTEMPTS[client_ip] = attempt
        rem_attempts = 5 - attempt["count"]

    return jsonify({"success": False, "error": f"PIN incorrecto ({rem_attempts} intentos restantes)"}), 401


@app.route("/api/public/config", methods=["GET"])
def api_public_config():
    """Configuracion publica no sensible para la carta (WhatsApp, nombre, rubro, aviso, categorias)."""
    maybe_pull_cloud(min_interval=5.0)
    with get_db() as conn:
        s = get_all_settings(conn)
    raw_cats = s.get("custom_categories", [])
    if not isinstance(raw_cats, list):
        raw_cats = []
    biz = _resolve_business_config(s)
    return jsonify(
        {
            "restaurant_name": biz["restaurant_name"],
            "business_logo": biz["business_logo"],
            "business_profile": biz["business_profile"],
            "profile_label": biz["profile_label"],
            "module_labels": biz["module_labels"],
            "feature_flags": biz["feature_flags"],
            "onboarding_completed": biz["onboarding_completed"],
            "phone": s.get("phone", "51987654321"),
            "broadcast_msg": s.get("broadcast_msg", ""),
            "public_url": _resolve_base_url(s),
            "custom_categories": raw_cats,
        }
    )


@app.route("/api/business/profile", methods=["GET", "POST"])
@auth_required
def api_business_profile():
    """Obtiene o actualiza el perfil de rubro, marca blanca e interruptores de funciones."""
    if request.method == "GET":
        maybe_pull_cloud(min_interval=3.0)
        with get_db() as conn:
            s = get_all_settings(conn)
        biz = _resolve_business_config(s)
        return jsonify({"success": True, "config": biz, "profiles": BUSINESS_PROFILES})

    if not is_admin():
        return jsonify({"success": False, "error": "Solo el Administrador puede cambiar el perfil del negocio."}), 403

    data = request.get_json(silent=True) or {}
    raw_profile = str(data.get("business_profile") or "").strip().lower()
    if raw_profile and raw_profile not in BUSINESS_PROFILES:
        return jsonify({"success": False, "error": "Rubro de negocio no válido."}), 400

    b_name = normalize_text(data.get("restaurant_name") or "", 80)
    b_logo = str(data.get("business_logo") or "").strip()[:400]
    if b_logo and not (b_logo.startswith("/") or b_logo.startswith("assets/") or re.match(r"^https?://", b_logo, re.IGNORECASE)):
        return jsonify({"success": False, "error": "URL de logo no válida."}), 400

    cloud_rows = []
    with get_db(write=True) as conn:
        cur = get_all_settings(conn)
        chosen_profile = raw_profile or str(cur.get("business_profile") or "gastronomia")
        if chosen_profile not in BUSINESS_PROFILES:
            chosen_profile = "gastronomia"

        prof_defaults = BUSINESS_PROFILES[chosen_profile]["default_flags"]
        raw_flags = data.get("feature_flags")
        if isinstance(raw_flags, dict):
            clean_flags = {k: bool(raw_flags.get(k, prof_defaults.get(k, False))) for k in ALL_FEATURE_FLAGS}
        else:
            clean_flags = dict(prof_defaults)

        set_setting(conn, "business_profile", chosen_profile)
        set_setting(conn, "feature_flags", clean_flags)
        set_setting(conn, "onboarding_completed", True)
        cloud_rows.append({"key": "business_profile", "value": json.dumps(chosen_profile, ensure_ascii=False)})
        cloud_rows.append({"key": "feature_flags", "value": json.dumps(clean_flags, ensure_ascii=False)})
        cloud_rows.append({"key": "onboarding_completed", "value": json.dumps(True)})

        if b_name:
            set_setting(conn, "restaurant_name", b_name)
            cloud_rows.append({"key": "restaurant_name", "value": json.dumps(b_name, ensure_ascii=False)})
        if "business_logo" in data:
            set_setting(conn, "business_logo", b_logo)
            cloud_rows.append({"key": "business_logo", "value": json.dumps(b_logo, ensure_ascii=False)})

        updated = get_all_settings(conn)

    if is_cloud_enabled():
        push_entity_to_cloud("settings", cloud_rows, on_conflict="key")

    return jsonify({"success": True, "config": _resolve_business_config(updated), "profiles": BUSINESS_PROFILES})


@app.route("/api/categories", methods=["POST"])
@perm_required("mod3_catalog")
def api_save_categories():
    """Guarda lista de categorias personalizadas y sincroniza con Supabase."""
    data = request.get_json(silent=True) or {}
    raw = data.get("categories")
    if not isinstance(raw, list):
        return jsonify({"success": False, "error": "Formato de categorías inválido."}), 400
    clean = []
    seen = set()
    for item in raw[:40]:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip().lower()[:40]
        lbl = str(item.get("label") or "").strip()[:50]
        if not cid or not lbl or cid in seen:
            continue
        seen.add(cid)
        clean.append({"id": cid, "label": lbl})
    with get_db(write=True) as conn:
        set_setting(conn, "custom_categories", clean)
        cloud_on = is_cloud_enabled(conn)
    if cloud_on:
        push_entity_to_cloud(
            "settings",
            [{"key": "custom_categories", "value": json.dumps(clean, ensure_ascii=False)}],
            on_conflict="key",
        )
    return jsonify({"success": True, "categories": clean})


@app.route("/api/stats", methods=["GET"])
@auth_required
def api_stats():
    maybe_pull_cloud(min_interval=3.0)
    with get_db() as conn:
        counts = conn.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'pedido' AND paid = 0 THEN 1 ELSE 0 END) AS active_orders_count,
                SUM(CASE WHEN status = 'entregado' AND paid = 0 THEN 1 ELSE 0 END) AS delivered_open_count,
                SUM(CASE WHEN paid = 1 THEN 1 ELSE 0 END) AS finalized_orders_count,
                SUM(CASE WHEN status = 'entregado' THEN 1 ELSE 0 END) AS delivered_orders_count,
                COUNT(*) AS total_orders_count,
                COALESCE(SUM(total), 0.0) AS total_sales_today
            FROM orders
            """
        ).fetchone()
        tables_total = conn.execute("SELECT COUNT(*) FROM tables").fetchone()[0]
        occupied_count = conn.execute(
            """
            SELECT COUNT(DISTINCT t.id)
            FROM tables t
            JOIN orders o ON o.table_id = t.id AND o.paid = 0
            """
        ).fetchone()[0]
        settings = get_all_settings(conn)
        cloud_cfg = get_cloud_config(conn)
        cloud_configured = is_cloud_configured(conn)
        cloud_on = is_cloud_enabled(conn)
        cloud_paused_by_user = bool(settings.get("cloud_sync_disabled"))

    cloud_ok, cloud_err = get_cloud_health()
    can_see_sales = has_any_perm("reports")
    return jsonify(
        {
            "active_orders_count": int(counts["active_orders_count"] or 0),
            "delivered_open_count": int(counts["delivered_open_count"] or 0),
            "finalized_orders_count": int(counts["finalized_orders_count"] or 0),
            "delivered_orders_count": int(counts["delivered_orders_count"] or 0),
            "total_orders_count": int(counts["total_orders_count"] or 0),
            "total_sales_today": float(counts["total_sales_today"] or 0.0) if can_see_sales else None,
            "tables_occupied": int(occupied_count or 0),
            "tables_total": int(tables_total or 0),
            "broadcast_msg": settings.get("broadcast_msg", ""),
            "phone": settings.get("phone", "51987654321"),
            "tax_rate": float(settings.get("tax_rate", 18.0)) if settings.get("tax_rate", 18.0) is not None else 18.0,
            "sunat_mode": bool(settings.get("sunat_mode", False)),
            "public_url": settings.get("public_url", ""),
            "detected_ip": get_local_ip(),
            "cloud_configured": cloud_configured,
            "cloud_enabled": cloud_on,
            "cloud_paused_by_user": cloud_paused_by_user,
            "cloud_reachable": bool(cloud_on and cloud_ok),
            "cloud_error": cloud_err if cloud_on and not cloud_ok else "",
            "environment": "cloud" if IS_SERVERLESS else "local",
            "supabase_url": cloud_cfg.get("supabase_url", ""),
            "supabase_anon_key": cloud_cfg.get("supabase_anon_key", ""),
        }
    )


# --- IMAGE UPLOAD & WEBP OPTIMIZATION (MAX 5 PHOTOS) ---


@app.route("/api/upload-image", methods=["POST"])
@perm_required("mod3_catalog")
def api_upload_image():
    files = request.files.getlist("images") or request.files.getlist("file")
    if not files:
        return jsonify({"success": False, "error": "No se recibieron imágenes."}), 400

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    uploaded = []
    for f in files[:5]:
        if not f or not f.filename:
            continue
        raw_bytes = f.read()
        if not raw_bytes:
            continue
        original_kb = round(len(raw_bytes) / 1024.0, 1)
        try:
            im = Image.open(io.BytesIO(raw_bytes))
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                if im.mode == "P":
                    im = im.convert("RGBA")
                bg.paste(im, mask=im.split()[-1] if im.mode in ("RGBA", "LA") else None)
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")

            im.thumbnail((960, 960), Image.Resampling.LANCZOS)

            fname = f"dish_{int(time.time())}_{uuid.uuid4().hex[:6]}.webp"
            webp_buf = io.BytesIO()
            im.save(webp_buf, format="WEBP", quality=82, method=6)
            webp_bytes = webp_buf.getvalue()
            optimized_kb = round(len(webp_bytes) / 1024.0, 1)

            cloud_url = upload_image_to_supabase(fname, webp_bytes) if is_cloud_enabled() else None
            if cloud_url:
                saved_path = cloud_url
            elif IS_SERVERLESS:
                b64 = base64.b64encode(webp_bytes).decode("ascii")
                saved_path = f"data:image/webp;base64,{b64}"
            else:
                out_path = os.path.join(UPLOAD_DIR, fname)
                with open(out_path, "wb") as out_f:
                    out_f.write(webp_bytes)
                saved_path = f"assets/uploads/{fname}"

            uploaded.append(
                {
                    "path": saved_path,
                    "original_kb": original_kb,
                    "optimized_kb": optimized_kb,
                    "width": im.width,
                    "height": im.height,
                }
            )
        except Exception as e:
            print(f"[ERROR] Optimizando imagen {f.filename}: {e}")

    if not uploaded:
        return jsonify({"success": False, "error": "Ninguna imagen válida pudo procesarse."}), 400

    return jsonify({"success": True, "uploaded": uploaded})


# --- DISHES CRUD ---


@app.route("/api/dishes", methods=["GET", "POST"])
def api_dishes():
    if request.method == "GET":
        maybe_pull_cloud(min_interval=3.0)
        client_mode = (request.args.get("client") == "1") or (not is_authenticated())
        with get_db() as conn:
            if client_mode:
                rows = conn.execute("SELECT * FROM dishes WHERE published = 1 ORDER BY sort_order ASC, rowid ASC").fetchall()
            else:
                rows = conn.execute("SELECT * FROM dishes ORDER BY sort_order ASC, rowid ASC").fetchall()
        dishes = [_normalize_dish_images(row_to_dish(r)) for r in rows]
        return jsonify(dishes)

    if not has_any_perm("mod3_catalog"):
        return jsonify({"success": False, "auth": is_authenticated(), "error": "No tienes permiso para editar el catálogo."}), 403 if is_authenticated() else 401

    data = request.get_json(silent=True) or {}
    dish_id = str(data.get("id") or f"dish_{int(time.time())}_{uuid.uuid4().hex[:4]}")

    with get_db(write=True) as conn:
        existing_row = conn.execute("SELECT * FROM dishes WHERE id = ?", (dish_id,)).fetchone()
        existing = row_to_dish(existing_row) if existing_row else None

        raw_imgs = data.get("images")
        if isinstance(raw_imgs, list):
            clean_imgs = [str(x).strip() for x in raw_imgs if str(x).strip()][:5]
        elif data.get("img"):
            clean_imgs = [str(data["img"]).strip()]
        elif existing:
            clean_imgs = _normalize_dish_images(existing)["images"]
        else:
            clean_imgs = []

        biz_cfg = _resolve_business_config(get_all_settings(conn))
        if not clean_imgs:
            if biz_cfg["business_profile"] != "gastronomia" or biz_cfg["feature_flags"].get("use_stock"):
                clean_imgs = ["assets/logo.svg"]
            else:
                return jsonify({"success": False, "error": "Debes subir al menos 1 fotografía (máx. 5)."}), 400

        options = data.get("options") or (existing.get("options") if existing else ["Ají Suave", "Ají Medio", "Ají Bravo"])
        sort_order = (
            int(existing_row["sort_order"])
            if existing_row is not None
            else int(conn.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM dishes").fetchone()[0])
        )
        raw_barcode = re.sub(r"\s+", "", str(data.get("barcode") if "barcode" in data else (existing.get("barcode") if existing else "")))[:64]
        raw_unit = str(data.get("unit_type") if "unit_type" in data else (existing.get("unit_type") if existing else "unidad")).strip().lower()
        if raw_unit not in ("unidad", "kg", "g", "m", "l"):
            raw_unit = "unidad"
        raw_stock_in = data.get("stock") if "stock" in data else (existing.get("stock") if existing else None)
        if raw_stock_in is None or str(raw_stock_in).strip() == "":
            stock_val = None
        else:
            try:
                stock_val = round(max(0.0, float(raw_stock_in)), 3)
            except (TypeError, ValueError):
                stock_val = None
        raw_min_in = data.get("min_stock") if "min_stock" in data else (existing.get("min_stock") if existing else 0)
        try:
            min_stock_val = round(max(0.0, float(raw_min_in or 0)), 3)
        except (TypeError, ValueError):
            min_stock_val = 0.0

        new_dish = {
            "id": dish_id,
            "name": data.get("name", "Nuevo Platillo"),
            "category": data.get("category", "ceviches"),
            "price": float(data.get("price", 30.0)),
            "img": clean_imgs[0],
            "images": clean_imgs,
            "badge": data.get("badge", "RECOMENDADO"),
            "desc": data.get("desc", ""),
            "options": options,
            "published": bool(data.get("published", True)),
            "barcode": raw_barcode,
            "stock": stock_val,
            "min_stock": min_stock_val,
            "unit_type": raw_unit,
        }
        conn.execute(
            """
            INSERT OR REPLACE INTO dishes
            (id, name, category, price, img, images, badge, desc, options, published, sort_order, barcode, stock, min_stock, unit_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_dish["id"],
                new_dish["name"],
                new_dish["category"],
                new_dish["price"],
                new_dish["img"],
                json.dumps(new_dish["images"], ensure_ascii=False),
                new_dish["badge"],
                new_dish["desc"],
                json.dumps(new_dish["options"], ensure_ascii=False),
                1 if new_dish["published"] else 0,
                sort_order,
                new_dish["barcode"],
                new_dish["stock"],
                new_dish["min_stock"],
                new_dish["unit_type"],
            ),
        )

    if is_cloud_enabled():
        if not push_entity_to_cloud("dishes", _dish_to_cloud(new_dish, sort_order)):
            ensure_postgres_schema(get_cloud_config().get("postgres_url", ""))
            push_entity_to_cloud("dishes", _dish_to_cloud(new_dish, sort_order))

    return jsonify({"success": True, "dish": new_dish})


@app.route("/api/dishes/barcode/<code>", methods=["GET"])
@perm_required("mod3_catalog", "mod2_tables", "cashier")
def api_dish_by_barcode(code):
    """Busca un producto por codigo de barras exacto o etiqueta de balanza EAN-13 (prefijo 20-29)."""
    clean_code = re.sub(r"\s+", "", str(code or "")).strip()
    if not clean_code:
        return jsonify({"success": False, "found": False, "error": "Código vacío."}), 400
    maybe_pull_cloud(min_interval=2.0)
    scanned_weight = None
    with get_db() as conn:
        row = conn.execute("SELECT * FROM dishes WHERE barcode = ? LIMIT 1", (clean_code,)).fetchone()
        if not row and len(clean_code) == 13 and clean_code.isdigit() and clean_code[:2] in ("20", "21", "22", "23", "24", "25", "26", "27", "28", "29"):
            # Etiqueta de balanza EAN-13: 2 digitos prefijo + 5 digitos PLU + 5 digitos peso en gramos + 1 digito verificador
            plu = clean_code[2:7]
            grams = int(clean_code[7:12])
            row = conn.execute(
                "SELECT * FROM dishes WHERE barcode = ? OR barcode = ? LIMIT 1",
                (plu, clean_code[:7]),
            ).fetchone()
            if row and grams > 0:
                scanned_weight = round(grams / 1000.0, 3)
    if not row:
        return jsonify({"success": True, "found": False, "barcode": clean_code})
    dish = _normalize_dish_images(row_to_dish(row))
    return jsonify({"success": True, "found": True, "dish": dish, "scanned_weight": scanned_weight})


@app.route("/api/pos/quick-sale", methods=["POST"])
@perm_required("cashier", "mod2_tables")
def api_pos_quick_sale():
    """Venta rapida de mostrador (Bodega / Tienda / Farmacia): recalcula precios, descuenta stock, emite comprobante y soporta Fiado."""
    payload = request.get_json(silent=True) or {}
    raw_items = payload.get("items") or []
    if not isinstance(raw_items, list) or len(raw_items) == 0:
        return jsonify({"success": False, "error": "Agrega al menos un producto para cobrar."}), 400
    if len(raw_items) > 120:
        return jsonify({"success": False, "error": "Demasiados productos en una sola venta."}), 400

    ok_doc, doc_type, clean_doc, doc_err = validate_doc(payload.get("customer_doc") or "")
    if not ok_doc:
        return jsonify({"success": False, "error": doc_err}), 400

    pay_method = normalize_text(payload.get("payment_method") or "EFECTIVO", 40).upper()
    is_credit_sale = "FIADO" in pay_method or "A CUENTA" in pay_method
    if is_credit_sale and (not doc_type or clean_doc == GENERIC_DOC):
        return jsonify({"success": False, "error": "Para vender A Cuenta / Fiado debes ingresar el DNI o RUC del cliente."}), 400

    cust_name_in = normalize_name(payload.get("customer_name") or "")
    cust_phone = normalize_phone(payload.get("customer_phone") or "") or ""

    updated_dishes_cloud = []
    saved_customer = None
    created_ledger_entry = None
    with get_db(write=True) as conn:
        dish_rows = conn.execute("SELECT * FROM dishes").fetchall()
        dishes_by_id = {str(r["id"]): row_to_dish(r) for r in dish_rows}
        dish_sort_map = {str(r["id"]): int(r["sort_order"] or 0) for r in dish_rows}

        validated_items = []
        total = 0.0
        stock_deductions = {}
        for it in raw_items:
            if not isinstance(it, dict):
                return jsonify({"success": False, "error": "Formato de ítem inválido."}), 400
            did = str(it.get("id") or "").strip()
            d = dishes_by_id.get(did)
            if not d:
                return jsonify({"success": False, "error": f"Producto no encontrado ({did})."}), 400
            try:
                qty = round(float(it.get("qty", 1)), 3)
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "Cantidad inválida."}), 400
            if qty <= 0 or qty > 9999:
                return jsonify({"success": False, "error": "La cantidad debe ser mayor a 0."}), 400

            unit_price = round(max(0.0, float(d["price"])), 2)
            subtotal = round(unit_price * qty, 2)
            unit_lbl = d.get("unit_type") or "unidad"
            opt_txt = normalize_text(it.get("option") or (f"{qty:g} {unit_lbl}" if unit_lbl != "unidad" else ""), 120)
            validated_items.append({
                "id": d["id"],
                "name": d["name"],
                "price": unit_price,
                "qty": qty,
                "unit_type": unit_lbl,
                "option": opt_txt,
                "subtotal": subtotal,
            })
            total = round(total + subtotal, 2)
            if d.get("stock") is not None:
                stock_deductions[d["id"]] = stock_deductions.get(d["id"], 0.0) + qty

        # Descontar stock en almacén
        for did, dec_qty in stock_deductions.items():
            cur_d = dishes_by_id[did]
            new_stk = round(max(0.0, float(cur_d["stock"]) - dec_qty), 3)
            conn.execute("UPDATE dishes SET stock = ? WHERE id = ?", (new_stk, did))
            fresh_row = conn.execute("SELECT * FROM dishes WHERE id = ?", (did,)).fetchone()
            if fresh_row:
                updated_dishes_cloud.append((row_to_dish(fresh_row), dish_sort_map.get(did, 0)))

        # Resolver cliente
        cust_name = cust_name_in or GENERIC_NAME
        if doc_type:
            existing_c = get_customer(conn, clean_doc)
            if existing_c:
                cust_name = existing_c["name"]
                if not cust_phone:
                    cust_phone = existing_c.get("phone") or ""
            elif is_credit_sale and len(cust_name_in) < 2:
                return jsonify({"success": False, "error": "Ingresa el nombre del cliente para abrir su cuenta de fiado."}), 400

        settings = get_all_settings(conn)
        try:
            tax_rate = float(settings.get("tax_rate", 18.0))
        except Exception:
            tax_rate = 18.0
        divisor = 1.0 + (tax_rate / 100.0) if tax_rate > 0 else 1.0
        op_gravada = round(total / divisor, 2) if (total > 0 and tax_rate > 0) else total
        igv = round(total - op_gravada, 2) if tax_rate > 0 else 0.0
        seq = next_sequence(conn, "receipt", initial=4812)
        rec_id = f"RCP-{seq}"
        series_num = f"T001 - {seq:08d}"
        rec = {
            "id": rec_id,
            "number": series_num,
            "issued_at": time.strftime("%d/%m/%Y %H:%M:%S"),
            "table_id": "pos",
            "table_name": "Venta Rápida",
            "mode": "MOSTRADOR (POS)",
            "customer_name": cust_name,
            "customer_doc": clean_doc,
            "customer_phone": cust_phone,
            "payment_method": pay_method,
            "op_number": f"#OP-{secrets.randbelow(900000) + 100000}",
            "hash": secrets.token_hex(5),
            "items": validated_items,
            "op_gravada": op_gravada,
            "igv": igv,
            "total": total,
        }
        conn.execute(
            """
            INSERT INTO receipts
            (id, seq, number, issued_at, table_id, table_name, mode, customer_name, customer_doc,
             customer_phone, payment_method, op_number, hash, items, op_gravada, igv, total)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec["id"], seq, rec["number"], rec["issued_at"], rec["table_id"], rec["table_name"],
                rec["mode"], rec["customer_name"], rec["customer_doc"], rec["customer_phone"],
                rec["payment_method"], rec["op_number"], rec["hash"], json.dumps(rec["items"], ensure_ascii=False),
                rec["op_gravada"], rec["igv"], rec["total"],
            ),
        )
        if doc_type and cust_name and cust_name != GENERIC_NAME:
            saved_customer = upsert_customer(conn, clean_doc, doc_type, cust_name, phone=cust_phone, add_visits=1, add_amount=total)
            rec["customer_name"] = saved_customer["name"]
            conn.execute("UPDATE receipts SET customer_name = ? WHERE id = ?", (rec["customer_name"], rec["id"]))

        if is_credit_sale and total > 0 and doc_type:
            lg_id = f"ldg_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            lg_note = normalize_text(f"Venta POS {rec['number']} ({len(validated_items)} prod.)", 200)
            conn.execute(
                """
                INSERT INTO customer_ledger
                (id, customer_doc, entry_type, amount, payment_method, note, receipt_id, created_at, timestamp)
                VALUES (?, ?, 'charge', ?, 'A CUENTA / FIADO', ?, ?, ?, ?)
                """,
                (lg_id, clean_doc, total, lg_note, rec["id"], time.strftime("%d/%m/%Y %H:%M"), time.time()),
            )
            created_ledger_entry = row_to_ledger(conn.execute("SELECT * FROM customer_ledger WHERE id = ?", (lg_id,)).fetchone())

    if is_cloud_enabled():
        push_entity_to_cloud("receipts", _receipt_to_cloud({**rec, "seq": seq}))
        push_entity_to_cloud("sequences", {"name": "receipt", "val": seq}, on_conflict="name")
        for ud, usort in updated_dishes_cloud:
            push_entity_to_cloud("dishes", _dish_to_cloud(ud, usort))
        if saved_customer:
            push_entity_to_cloud("customers", _customer_to_cloud(saved_customer), on_conflict="doc")
        if created_ledger_entry:
            push_entity_to_cloud("customer_ledger", _ledger_to_cloud(created_ledger_entry), on_conflict="id")

    sig = sign_receipt(rec["id"])
    return jsonify({
        "success": True,
        "receipt": rec,
        "customer": saved_customer,
        "stock_updated": len(updated_dishes_cloud),
        "pdf_url": f"/api/receipts/{rec['id']}/pdf?sig={sig}",
    })


@app.route("/api/dishes/<dish_id>", methods=["DELETE", "PATCH"])
@perm_required("mod3_catalog")
def api_dish_detail(dish_id):
    updated_dish = None
    with get_db(write=True) as conn:
        if request.method == "DELETE":
            conn.execute("DELETE FROM dishes WHERE id = ?", (dish_id,))
        else:
            data = request.get_json(silent=True) or {}
            if "published" in data:
                conn.execute("UPDATE dishes SET published = ? WHERE id = ?", (1 if data["published"] else 0, dish_id))
            if "price" in data:
                conn.execute("UPDATE dishes SET price = ? WHERE id = ?", (float(data["price"]), dish_id))
            if "stock" in data:
                raw_s = data.get("stock")
                s_val = None if raw_s is None or str(raw_s).strip() == "" else round(max(0.0, float(raw_s)), 3)
                conn.execute("UPDATE dishes SET stock = ? WHERE id = ?", (s_val, dish_id))
            if "stock_delta" in data:
                cur_r = conn.execute("SELECT stock FROM dishes WHERE id = ?", (dish_id,)).fetchone()
                if cur_r:
                    cur_s = float(cur_r["stock"] or 0.0)
                    new_s = round(max(0.0, cur_s + float(data["stock_delta"])), 3)
                    conn.execute("UPDATE dishes SET stock = ? WHERE id = ?", (new_s, dish_id))
            if "barcode" in data:
                conn.execute("UPDATE dishes SET barcode = ? WHERE id = ?", (re.sub(r"\s+", "", str(data["barcode"] or ""))[:64], dish_id))
            row = conn.execute("SELECT * FROM dishes WHERE id = ?", (dish_id,)).fetchone()
            if row:
                updated_dish = dict(row)

    if is_cloud_enabled():
        if request.method == "DELETE":
            delete_entity_from_cloud("dishes", "id", dish_id)
        elif updated_dish:
            push_entity_to_cloud("dishes", _dish_to_cloud(updated_dish))
    return jsonify({"success": True})


# --- TABLES CRUD & CUENTA CONSOLIDADA ---


@app.route("/api/tables", methods=["GET", "POST"])
def api_tables():
    if request.method == "GET":
        maybe_pull_cloud(min_interval=3.0)
        staff_ok = has_any_perm("mod2_tables", "mod1_kitchen", "cashier", "reports")
        with get_db() as conn:
            t_rows = conn.execute("SELECT * FROM tables ORDER BY sort_order ASC, rowid ASC").fetchall()
            o_rows = conn.execute("SELECT * FROM orders WHERE paid = 0").fetchall() if staff_ok else []
        tables = [row_to_table(r) for r in t_rows]
        if not staff_ok:
            return jsonify([{"id": t["id"], "name": t["name"], "capacity": t["capacity"]} for t in tables])
        unpaid_orders = [row_to_order(r) for r in o_rows]
        res = []
        for t in tables:
            summary = consolidate_table_orders(t["id"], unpaid_orders)
            t_copy = dict(t)
            t_copy.update(summary)
            t_copy["status"] = "ocupada" if summary["is_occupied"] else "libre"
            t_copy["qr_url"] = f"/qr_table/{t['id']}"
            res.append(t_copy)
        return jsonify(res)

    if not has_any_perm("mod2_tables"):
        return jsonify({"success": False, "auth": is_authenticated(), "error": "No tienes permiso para gestionar mesas."}), 403 if is_authenticated() else 401

    data = request.get_json(silent=True) or {}
    t_id = str(data.get("id") or f"{int(time.time())}{uuid.uuid4().hex[:2]}").strip()
    name_val = str(data.get("name") or f"Mesa {t_id}").strip()[:60]
    cap_val = max(1, min(30, int(data.get("capacity") or 4)))
    with get_db(write=True) as conn:
        existing = conn.execute("SELECT * FROM tables WHERE id = ?", (t_id,)).fetchone()
        if existing:
            sort_order = int(existing["sort_order"] or 0)
            status_val = str(existing["status"] or "libre")
            conn.execute("UPDATE orders SET table_name = ? WHERE table_id = ? AND paid = 0", (name_val, t_id))
        else:
            sort_order = int(conn.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM tables").fetchone()[0])
            status_val = "libre"
        new_table = {
            "id": t_id,
            "name": name_val,
            "capacity": cap_val,
            "status": status_val,
        }
        conn.execute(
            "INSERT OR REPLACE INTO tables (id, name, capacity, status, sort_order) VALUES (?, ?, ?, ?, ?)",
            (new_table["id"], new_table["name"], new_table["capacity"], new_table["status"], sort_order),
        )
    if is_cloud_enabled():
        push_entity_to_cloud("tables", _table_to_cloud(new_table, sort_order))
    return jsonify({"success": True, "table": new_table})


@app.route("/api/tables/<table_id>/settle", methods=["POST"])
@perm_required("cashier")
def api_table_settle(table_id):
    """Cobra toda la cuenta acumulada de la mesa y la libera atomica y transaccionalmente."""
    paid_time = time.strftime("%I:%M %p")
    settled_order_rows = []
    updated_table_row = None
    with get_db(write=True) as conn:
        table_row = conn.execute("SELECT * FROM tables WHERE id = ?", (str(table_id),)).fetchone()
        unpaid_rows = conn.execute("SELECT * FROM orders WHERE table_id = ? AND paid = 0", (str(table_id),)).fetchall()
        unpaid_orders = [row_to_order(r) for r in unpaid_rows]
        summary_snapshot = consolidate_table_orders(table_id, unpaid_orders)
        settled_count = len(unpaid_orders)
        settled_total = sum(float(o.get("total", 0)) for o in unpaid_orders)

        conn.execute(
            "UPDATE orders SET paid = 1, status = 'entregado', paid_at = ? WHERE table_id = ? AND paid = 0",
            (paid_time, str(table_id)),
        )
        is_extra_takeaway = str(table_id).startswith("llevar_")
        if is_extra_takeaway:
            conn.execute("DELETE FROM tables WHERE id = ?", (str(table_id),))
        else:
            conn.execute("UPDATE tables SET status = 'libre' WHERE id = ?", (str(table_id),))

        if unpaid_rows:
            ids = [str(r["id"]) for r in unpaid_rows]
            placeholders = ",".join("?" for _ in ids)
            settled_order_rows = [
                dict(r) for r in conn.execute(f"SELECT * FROM orders WHERE id IN ({placeholders})", ids).fetchall()
            ]
        t_after = conn.execute("SELECT * FROM tables WHERE id = ?", (str(table_id),)).fetchone()
        if t_after:
            updated_table_row = dict(t_after)

    if is_cloud_enabled():
        if settled_order_rows:
            push_entity_to_cloud("orders", [_order_to_cloud(r) for r in settled_order_rows])
        if is_extra_takeaway:
            delete_entity_from_cloud("tables", "id", str(table_id))
        elif updated_table_row:
            push_entity_to_cloud("tables", _table_to_cloud(updated_table_row))

    return jsonify(
        {
            "success": True,
            "settled_count": settled_count,
            "settled_total": settled_total,
            "table_id": str(table_id),
            "table_name": table_row["name"] if table_row else f"Mesa {table_id}",
            "consolidated_items": summary_snapshot.get("consolidated_items", []),
        }
    )


@app.route("/api/tables/<table_id>", methods=["DELETE"])
@perm_required("mod2_tables")
def api_table_delete(table_id):
    with get_db(write=True) as conn:
        conn.execute("DELETE FROM tables WHERE id = ?", (str(table_id),))
    if is_cloud_enabled():
        delete_entity_from_cloud("tables", "id", str(table_id))
    return jsonify({"success": True})


# --- ORDERS MANAGEMENT (ACID + SEQUENCE ATOMICA) ---


def _check_order_rate_limit(client_ip: str) -> bool:
    now = time.time()
    window = 60.0
    limit = 120
    with _rate_lock:
        timestamps = [ts for ts in ORDER_RATE_LIMITS.get(client_ip, []) if now - ts < window]
        if len(timestamps) >= limit:
            ORDER_RATE_LIMITS[client_ip] = timestamps
            return False
        timestamps.append(now)
        ORDER_RATE_LIMITS[client_ip] = timestamps
        return True


@app.route("/api/orders", methods=["GET", "POST"])
def api_orders():
    if request.method == "GET":
        if not has_any_perm("mod1_kitchen", "mod2_tables", "cashier", "reports"):
            return jsonify({"success": False, "auth": is_authenticated(), "error": "No tienes permiso para ver comandas."}), 403 if is_authenticated() else 401
        maybe_pull_cloud(min_interval=3.0)
        status_filter = request.args.get("status")
        with get_db() as conn:
            if status_filter == "pedido":
                rows = conn.execute(
                    "SELECT * FROM orders WHERE status = 'pedido' AND paid = 0 ORDER BY rowid DESC"
                ).fetchall()
            elif status_filter == "entregado":
                rows = conn.execute(
                    "SELECT * FROM orders WHERE status = 'entregado' AND paid = 0 ORDER BY rowid DESC"
                ).fetchall()
            elif status_filter == "finalizado":
                rows = conn.execute("SELECT * FROM orders WHERE paid = 1 ORDER BY rowid DESC").fetchall()
            else:
                rows = conn.execute("SELECT * FROM orders ORDER BY rowid DESC").fetchall()
            contacts_map = {
                str(r["order_id"]): row_to_contact(r)
                for r in conn.execute("SELECT * FROM order_contacts").fetchall()
            }
            settings = get_all_settings(conn)
        base_url = _resolve_base_url(settings)
        out = []
        for r in rows:
            o = row_to_order(r)
            c = contacts_map.get(o["id"])
            if c:
                o["contact"] = c
                o["track_url"] = f"{base_url}/seguimiento/{c['track_token']}"
            out.append(o)
        return jsonify(out)

    client_ip = _client_ip()
    if not _check_order_rate_limit(client_ip):
        return jsonify({"success": False, "error": "Demasiados pedidos desde esta IP. Intenta en unos segundos."}), 429

    data = request.get_json(silent=True) or {}
    items = data.get("items") or []
    if not isinstance(items, list) or len(items) == 0:
        return jsonify({"success": False, "error": "Debes agregar al menos un platillo a tu pedido."}), 400

    now_ts = time.time()
    now_str = time.strftime("%I:%M %p")
    req_tid = str(data.get("table_id") or "").strip()
    req_tname = str(data.get("table_name") or "").strip()
    service_mode = str(data.get("service_mode") or "En Barra").strip()
    is_delivery = service_mode.lower() == "delivery" or req_tid.lower() == "delivery"
    is_takeaway_public = (service_mode.lower() == "para llevar") and bool(data.get("customer"))

    customer_in = data.get("customer") if isinstance(data.get("customer"), dict) else {}
    contact_record = None
    saved_customer = None
    order_stage = ""

    if is_delivery:
        if _hit_rate_limit(DELIVERY_RATE_LIMITS, client_ip, limit=20, window=600.0):
            return jsonify({"success": False, "error": "Demasiados pedidos delivery desde esta IP. Intenta en unos minutos."}), 429
        cust_name = normalize_name(customer_in.get("name") or "")
        cust_phone = normalize_phone(customer_in.get("phone") or "")
        cust_addr = normalize_text(customer_in.get("address") or "", 180)
        cust_ref = normalize_text(customer_in.get("reference") or "", 140)
        raw_doc = str(customer_in.get("doc") or "").strip()

        if len(cust_name) < 2:
            return jsonify({"success": False, "error": "Ingresa tu nombre completo para el Delivery."}), 400
        if not cust_phone:
            return jsonify({"success": False, "error": "Ingresa un número de teléfono o WhatsApp válido (mín. 9 dígitos)."}), 400
        if len(cust_addr) < 5:
            return jsonify({"success": False, "error": "La dirección de entrega es obligatoria para pedidos Delivery."}), 400

        ok_doc, doc_type, clean_doc, doc_err = validate_doc(raw_doc)
        if not ok_doc:
            return jsonify({"success": False, "error": doc_err}), 400

        service_mode = "Delivery"
        order_stage = "espera"
        contact_record = {
            "name": cust_name,
            "phone": cust_phone,
            "address": cust_addr,
            "reference": cust_ref,
            "doc": clean_doc if doc_type else "",
            "doc_type": doc_type,
            "track_token": secrets.token_urlsafe(16),
            "created_at": now_ts,
        }
    elif is_takeaway_public:
        cust_name = normalize_name(customer_in.get("name") or "")
        cust_phone = normalize_phone(customer_in.get("phone") or "") or ""
        cust_ref = normalize_text(customer_in.get("reference") or "", 140)
        raw_doc = str(customer_in.get("doc") or "").strip()
        if len(cust_name) < 2:
            return jsonify({"success": False, "error": "Ingresa tu nombre para recoger el pedido."}), 400
        ok_doc, doc_type, clean_doc, doc_err = validate_doc(raw_doc)
        if not ok_doc:
            return jsonify({"success": False, "error": doc_err}), 400
        order_stage = "espera"
        contact_record = {
            "name": cust_name,
            "phone": cust_phone,
            "address": "Recojo en Local",
            "reference": cust_ref,
            "doc": clean_doc if doc_type else "",
            "doc_type": doc_type,
            "track_token": secrets.token_urlsafe(16),
            "created_at": now_ts,
        }

    updated_table_row = None
    with get_db(write=True) as conn:
        if is_cloud_enabled(conn):
            pull_cloud_updates(conn, min_interval=1.0)

        # Validar platillos y recalcular precios/total desde la BD (evita manipulacion de precios en cliente)
        if len(items) > 100:
            return jsonify({"success": False, "error": "Demasiados platillos en un solo pedido."}), 400

        dish_rows = conn.execute("SELECT id, name, price, img FROM dishes WHERE published = 1").fetchall()
        dishes_by_id = {str(r["id"]).strip(): r for r in dish_rows}
        dishes_by_name = {str(r["name"]).strip().lower(): r for r in dish_rows}

        validated_items = []
        computed_total = 0.0
        for raw_it in items:
            if not isinstance(raw_it, dict):
                return jsonify({"success": False, "error": "Formato de platillo inválido."}), 400
            raw_id = str(raw_it.get("id") or "").strip()
            raw_name = str(raw_it.get("name") or "").strip()
            try:
                qty = int(raw_it.get("qty", 0))
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "Cantidad de platillo inválida."}), 400
            if qty < 1 or qty > 99:
                return jsonify({"success": False, "error": "La cantidad por platillo debe estar entre 1 y 99."}), 400

            dish_row = dishes_by_id.get(raw_id) if raw_id else None
            if dish_row is None and raw_name:
                dish_row = dishes_by_name.get(raw_name.lower())
            if dish_row is None:
                label = raw_name or raw_id or "desconocido"
                return jsonify({"success": False, "error": f"El platillo '{label}' no está disponible en la carta."}), 400

            unit_price = round(max(0.0, float(dish_row["price"])), 2)
            validated_items.append({
                "id": str(dish_row["id"]),
                "name": str(dish_row["name"]),
                "price": unit_price,
                "qty": qty,
                "option": normalize_text(raw_it.get("option") or "", 160),
                "img": str(dish_row["img"] or ""),
            })
            computed_total = round(computed_total + (unit_price * qty), 2)

        if not validated_items:
            return jsonify({"success": False, "error": "Debes agregar al menos un platillo válido a tu pedido."}), 400

        if is_delivery:
            final_tid = "delivery"
            final_tname = f"Delivery — {contact_record['name']}"
        elif is_takeaway_public:
            final_tid = "llevar"
            final_tname = f"Para Llevar — {contact_record['name']}"
        else:
            tables_list = [row_to_table(r) for r in conn.execute("SELECT * FROM tables ORDER BY sort_order ASC, rowid ASC").fetchall()]
            resolved_table = None
            if req_tid:
                resolved_table = next((t for t in tables_list if str(t["id"]) == req_tid), None)
            if not resolved_table and req_tname:
                norm_name = req_tname.lower()
                resolved_table = next(
                    (t for t in tables_list if t["name"].lower() == norm_name or str(t["id"]).lower() == norm_name),
                    None,
                )
            if not resolved_table and not req_tid:
                if "llevar" in service_mode.lower():
                    resolved_table = next((t for t in tables_list if str(t["id"]) == "llevar"), None)
                elif tables_list:
                    resolved_table = tables_list[0]

            final_tid = str(resolved_table["id"]) if resolved_table else (req_tid or "1")
            final_tname = resolved_table["name"] if resolved_table else (req_tname or f"Mesa {final_tid}")

            # Logica Para Llevar en local: funciona como una mesa; si ya esta ocupada por otro cliente,
            # se crea automaticamente una nueva mesa "Para Llevar 2", "Para Llevar 3", etc.
            if final_tid.lower() == "llevar" or final_tname.lower() == "para llevar":
                service_mode = "Para Llevar"
                occupied_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM orders WHERE table_id = ? AND paid = 0",
                        (final_tid,),
                    ).fetchone()[0]
                )
                if occupied_cnt > 0:
                    existing_ids = {str(t["id"]) for t in tables_list}
                    n = 2
                    chosen_tid = None
                    chosen_tname = None
                    while n <= 50:
                        cand_id = f"llevar_{n}"
                        cand_name = f"Para Llevar {n}"
                        if cand_id in existing_ids:
                            cand_occ = int(
                                conn.execute(
                                    "SELECT COUNT(*) FROM orders WHERE table_id = ? AND paid = 0",
                                    (cand_id,),
                                ).fetchone()[0]
                            )
                            if cand_occ == 0:
                                chosen_tid, chosen_tname = cand_id, cand_name
                                break
                        else:
                            next_sort = int(
                                conn.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM tables").fetchone()[0]
                            )
                            conn.execute(
                                "INSERT INTO tables (id, name, capacity, status, sort_order) VALUES (?, ?, ?, 'ocupada', ?)",
                                (cand_id, cand_name, 1, next_sort),
                            )
                            chosen_tid, chosen_tname = cand_id, cand_name
                            break
                        n += 1
                    if chosen_tid:
                        final_tid = chosen_tid
                        final_tname = chosen_tname

        seq = next_sequence(conn, "order", initial=100)
        order_id = f"ORD-{seq:04d}"

        new_order = {
            "id": order_id,
            "table_id": final_tid,
            "table_name": final_tname,
            "service_mode": service_mode,
            "time": now_str,
            "timestamp": now_ts,
            "items": validated_items,
            "total": computed_total,
            "notes": normalize_text(data.get("notes", ""), 240),
            "status": "pedido",
            "paid": False,
            "stage": order_stage,
        }

        conn.execute(
            """
            INSERT INTO orders
            (id, seq, table_id, table_name, service_mode, time, timestamp, items, total, notes, status, paid, paid_at, stage)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pedido', 0, '', ?)
            """,
            (
                new_order["id"],
                seq,
                new_order["table_id"],
                new_order["table_name"],
                new_order["service_mode"],
                new_order["time"],
                new_order["timestamp"],
                json.dumps(new_order["items"], ensure_ascii=False),
                new_order["total"],
                new_order["notes"],
                order_stage,
            ),
        )

        if contact_record:
            contact_record["order_id"] = order_id
            conn.execute(
                """
                INSERT INTO order_contacts
                (order_id, name, phone, address, reference, doc, track_token, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    contact_record["name"],
                    contact_record["phone"],
                    contact_record["address"],
                    contact_record["reference"],
                    contact_record["doc"],
                    contact_record["track_token"],
                    contact_record["created_at"],
                ),
            )
            if contact_record.get("doc") and contact_record.get("doc_type"):
                saved_customer = upsert_customer(
                    conn,
                    contact_record["doc"],
                    contact_record["doc_type"],
                    contact_record["name"],
                    phone=contact_record["phone"],
                    add_visits=0,
                    add_amount=0.0,
                )

        if not is_delivery:
            conn.execute("UPDATE tables SET status = 'ocupada' WHERE id = ?", (final_tid,))
            t_row = conn.execute("SELECT * FROM tables WHERE id = ?", (final_tid,)).fetchone()
            if t_row:
                updated_table_row = dict(t_row)

        settings = get_all_settings(conn)

    if is_cloud_enabled():
        push_entity_to_cloud("orders", _order_to_cloud({**new_order, "seq": seq}))
        push_entity_to_cloud("sequences", {"name": "order", "val": seq}, on_conflict="name")
        if updated_table_row:
            push_entity_to_cloud("tables", _table_to_cloud(updated_table_row))
        if contact_record:
            push_entity_to_cloud("order_contacts", _contact_to_cloud(contact_record), on_conflict="order_id")
        if saved_customer:
            push_entity_to_cloud("customers", _customer_to_cloud(saved_customer), on_conflict="doc")

    resp = {"success": True, "order": new_order}
    if contact_record:
        base_url = _resolve_base_url(settings)
        resp["track_token"] = contact_record["track_token"]
        resp["track_url"] = f"{base_url}/seguimiento/{contact_record['track_token']}"
    return jsonify(resp)


def _sanitize_courier_url(raw_url):
    """Valida y limpia un enlace de seguimiento externo (Yango, inDrive, etc.). Devuelve (ok, url, error)."""
    txt = str(raw_url or "").strip()
    if not txt:
        return True, "", ""
    # Si el texto pegado desde WhatsApp/app incluye mensaje + URL, extraer la primera URL http(s)
    m = re.search(r"https?://[^\s<>\"']+", txt, re.IGNORECASE)
    if m:
        txt = m.group(0).rstrip(".,;)")
    if len(txt) > 600:
        return False, "", "El enlace es demasiado largo (máx. 600 caracteres)."
    try:
        parsed = urlparse(txt)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
            return False, "", "Ingresa un enlace válido que empiece con https:// (ej. link de compartir viaje de Yango o inDrive)."
    except Exception:
        return False, "", "Formato de enlace no válido."
    return True, txt, ""


def _detect_courier_provider(url: str) -> str:
    low = str(url or "").lower()
    if not low:
        return ""
    if "yango" in low or "yandex" in low:
        return "Yango"
    if "indrive" in low or "indriver" in low:
        return "inDrive"
    if "uber" in low:
        return "Uber"
    if "pedidosya" in low:
        return "PedidosYa"
    if "rappi" in low:
        return "Rappi"
    return "Motorizado"


@app.route("/api/orders/<order_id>", methods=["PATCH", "DELETE"])
@perm_required("mod1_kitchen", "cashier")
def api_order_detail(order_id):
    if request.method == "DELETE" and not is_admin():
        return jsonify({"success": False, "error": "Solo el Administrador puede eliminar comandas."}), 403
    target = None
    target_row = None
    updated_contact_row = None
    with get_db(write=True) as conn:
        if request.method == "DELETE":
            conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
            conn.execute("DELETE FROM order_contacts WHERE order_id = ?", (order_id,))
        else:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not row:
                return jsonify({"success": False, "error": "Orden no encontrada"}), 404
            target = row_to_order(row)
            data = request.get_json(silent=True) or {}

            if target.get("paid", False) and not data.get("force") and "courier_url" not in data:
                return jsonify({"success": False, "error": "La comanda ya fue cobrada y finalizada."}), 409

            new_stage = target.get("stage") or ""
            new_status = target["status"]
            new_paid = 1 if target.get("paid") else 0
            new_paid_at = target.get("paid_at") or ""

            if "courier_url" in data:
                ok_url, clean_courier_url, url_err = _sanitize_courier_url(data.get("courier_url"))
                if not ok_url:
                    return jsonify({"success": False, "error": url_err}), 400
                c_existing = conn.execute("SELECT * FROM order_contacts WHERE order_id = ?", (order_id,)).fetchone()
                if c_existing:
                    conn.execute(
                        "UPDATE order_contacts SET courier_url = ? WHERE order_id = ?",
                        (clean_courier_url, order_id),
                    )
                    c_fresh = conn.execute("SELECT * FROM order_contacts WHERE order_id = ?", (order_id,)).fetchone()
                    updated_contact_row = dict(c_fresh) if c_fresh else None
                if clean_courier_url and "stage" not in data and new_stage in ("", "espera", "preparando") and not new_paid:
                    new_stage = "camino"
                    new_status = "pedido"

            if "stage" in data and data["stage"] in STAGES:
                new_stage = data["stage"]
                new_status = "entregado" if new_stage == "entregado" else "pedido"
            elif "status" in data:
                new_status = data["status"]
                if new_stage:
                    new_stage = "entregado" if new_status == "entregado" else ("preparando" if new_stage == "entregado" else new_stage)
            elif "paid" not in data and "courier_url" not in data:
                new_status = "entregado" if target["status"] == "pedido" else "pedido"
                if new_stage:
                    new_stage = "entregado" if new_status == "entregado" else "preparando"

            if data.get("paid") is True:
                new_paid = 1
                new_status = "entregado"
                if new_stage or target.get("service_mode") in TRACKED_MODES:
                    new_stage = "entregado"
                new_paid_at = time.strftime("%I:%M %p")

            conn.execute(
                "UPDATE orders SET status = ?, stage = ?, paid = ?, paid_at = ? WHERE id = ?",
                (new_status, new_stage, new_paid, new_paid_at, order_id),
            )
            target["status"] = new_status
            target["stage"] = new_stage
            target["paid"] = bool(new_paid)
            target["paid_at"] = new_paid_at
            if updated_contact_row:
                target["contact"] = row_to_contact(updated_contact_row)
            target_row = dict(conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())

    if is_cloud_enabled():
        if request.method == "DELETE":
            delete_entity_from_cloud("orders", "id", order_id)
            delete_entity_from_cloud("order_contacts", "order_id", order_id)
        else:
            if target_row:
                push_entity_to_cloud("orders", _order_to_cloud(target_row))
            if updated_contact_row:
                if not push_entity_to_cloud("order_contacts", _contact_to_cloud(updated_contact_row), on_conflict="order_id"):
                    ensure_postgres_schema(get_cloud_config().get("postgres_url", ""))
                    push_entity_to_cloud("order_contacts", _contact_to_cloud(updated_contact_row), on_conflict="order_id")

    if request.method == "DELETE":
        return jsonify({"success": True})
    return jsonify({"success": True, "order": target})


# --- SEGUIMIENTO EN VIVO PARA EL COMENSAL (DELIVERY / PARA LLEVAR) ---


@app.route("/api/track/<token>", methods=["GET"])
def api_track_order(token):
    if _hit_rate_limit(TRACK_RATE_LIMITS, _client_ip(), limit=60, window=60.0):
        return jsonify({"success": False, "error": "Demasiadas consultas. Espera unos segundos."}), 429
    clean_tok = str(token or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{12,64}", clean_tok):
        return jsonify({"success": False, "error": "Enlace de seguimiento no válido."}), 404

    maybe_pull_cloud(min_interval=2.0)
    with get_db() as conn:
        c_row = conn.execute("SELECT * FROM order_contacts WHERE track_token = ?", (clean_tok,)).fetchone()
        if not c_row:
            return jsonify({"success": False, "error": "Pedido no encontrado o expirado."}), 404
        o_row = conn.execute("SELECT * FROM orders WHERE id = ?", (c_row["order_id"],)).fetchone()
        if not o_row:
            return jsonify({"success": False, "error": "Pedido no encontrado."}), 404
        settings = get_all_settings(conn)

    order = row_to_order(o_row)
    stage = order.get("stage") or ("entregado" if order["status"] == "entregado" else "espera")
    full_name = str(c_row["name"] or "").strip()
    parts = [p for p in full_name.split() if p]
    short_name = f"{parts[0]} {parts[1][0]}." if len(parts) >= 2 else (parts[0] if parts else "Cliente")

    courier_url = ""
    try:
        courier_url = str(c_row["courier_url"] or "").strip()
    except Exception:
        courier_url = ""

    return jsonify(
        {
            "success": True,
            "order_id": order["id"],
            "service_mode": order["service_mode"],
            "stage": stage,
            "status": order["status"],
            "paid": order["paid"],
            "time": order["time"],
            "customer_name": short_name,
            "items": order["items"],
            "total": order["total"],
            "courier_url": courier_url,
            "courier_provider": _detect_courier_provider(courier_url),
            "restaurant_name": settings.get("restaurant_name", "Espadazo Marino"),
            "restaurant_phone": settings.get("phone", "51987654321"),
        }
    )


# --- TICKETS DE CONTROL INTERNO / PRE-CUENTA ---


@app.route("/api/receipts", methods=["GET", "POST"])
@perm_required("reports", "cashier")
def api_receipts():
    if request.method == "GET":
        maybe_pull_cloud(min_interval=3.0)
        with get_db() as conn:
            rows = conn.execute("SELECT * FROM receipts ORDER BY seq DESC LIMIT 200").fetchall()
        return jsonify([row_to_receipt(r) for r in rows])

    if not has_any_perm("cashier"):
        return jsonify({"success": False, "error": "No tienes permiso para emitir comprobantes."}), 403

    payload = request.get_json(silent=True) or {}
    ok_doc, doc_type, clean_doc, doc_err = validate_doc(payload.get("customer_doc") or "")
    if not ok_doc:
        return jsonify({"success": False, "error": doc_err}), 400

    raw_name = normalize_name(payload.get("customer_name") or "")
    raw_phone = normalize_phone(payload.get("customer_phone") or "") or str(payload.get("customer_phone") or "").strip()
    saved_customer = None

    with get_db(write=True) as conn:
        if is_cloud_enabled(conn):
            pull_cloud_updates(conn, min_interval=1.0)
        existing_cust = get_customer(conn, clean_doc) if doc_type else None
        if existing_cust and (not raw_name or raw_name == GENERIC_NAME):
            cust_name = existing_cust["name"]
            if not raw_phone:
                raw_phone = existing_cust.get("phone") or ""
        else:
            cust_name = raw_name or GENERIC_NAME

        settings = get_all_settings(conn)
        try:
            tax_rate = float(settings.get("tax_rate", 18.0))
        except Exception:
            tax_rate = 18.0
        if tax_rate < 0 or tax_rate > 40:
            tax_rate = 18.0

        seq = next_sequence(conn, "receipt", initial=4812)
        series_num = f"T001 - {seq:08d}"
        rec_id = f"TCK-{seq}"
        total = round(float(payload.get("total", 0.0)), 2)
        divisor = 1.0 + (tax_rate / 100.0)
        op_gravada = round(total / divisor, 2) if (total > 0 and tax_rate > 0) else total
        igv = round(total - op_gravada, 2) if tax_rate > 0 else 0.0
        op_num = f"#OP-{secrets.randbelow(900000) + 100000}"
        hash_code = secrets.token_hex(5)

        pay_method_clean = (payload.get("payment_method") or "YAPE / PLIN").strip().upper()
        is_credit_sale = "FIADO" in pay_method_clean or "A CUENTA" in pay_method_clean
        if is_credit_sale and (not doc_type or clean_doc == GENERIC_DOC):
            return jsonify({"success": False, "error": "Para vender A Cuenta / Fiado debes ingresar el DNI o RUC del cliente."}), 400

        rec = {
            "id": rec_id,
            "number": series_num,
            "issued_at": time.strftime("%d/%m/%Y %H:%M:%S"),
            "table_id": str(payload.get("table_id", "")),
            "table_name": payload.get("table_name", "En Barra"),
            "mode": payload.get("mode", f"CONSUMO ({str(payload.get('table_name', 'SALON')).upper()})"),
            "customer_name": cust_name,
            "customer_doc": clean_doc,
            "customer_phone": raw_phone,
            "payment_method": pay_method_clean,
            "op_number": op_num,
            "hash": hash_code,
            "items": payload.get("items", []),
            "op_gravada": op_gravada,
            "igv": igv,
            "total": total,
        }

        conn.execute(
            """
            INSERT INTO receipts
            (id, seq, number, issued_at, table_id, table_name, mode, customer_name, customer_doc,
             customer_phone, payment_method, op_number, hash, items, op_gravada, igv, total)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec["id"],
                seq,
                rec["number"],
                rec["issued_at"],
                rec["table_id"],
                rec["table_name"],
                rec["mode"],
                rec["customer_name"],
                rec["customer_doc"],
                rec["customer_phone"],
                rec["payment_method"],
                rec["op_number"],
                rec["hash"],
                json.dumps(rec["items"], ensure_ascii=False),
                rec["op_gravada"],
                rec["igv"],
                rec["total"],
            ),
        )
        if doc_type and cust_name and cust_name != GENERIC_NAME:
            saved_customer = upsert_customer(
                conn,
                clean_doc,
                doc_type,
                cust_name,
                phone=raw_phone,
                add_visits=1,
                add_amount=total,
            )
            rec["customer_name"] = saved_customer["name"]
            conn.execute("UPDATE receipts SET customer_name = ? WHERE id = ?", (rec["customer_name"], rec["id"]))

        created_ledger_entry = None
        if is_credit_sale and total > 0 and doc_type:
            lg_id = f"ldg_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            lg_ts = time.time()
            lg_now = time.strftime("%d/%m/%Y %H:%M")
            lg_note = normalize_text(f"Venta al crédito {rec['number']} ({rec['table_name']})", 200)
            conn.execute(
                """
                INSERT INTO customer_ledger
                (id, customer_doc, entry_type, amount, payment_method, note, receipt_id, created_at, timestamp)
                VALUES (?, ?, 'charge', ?, 'A CUENTA / FIADO', ?, ?, ?, ?)
                """,
                (lg_id, clean_doc, total, lg_note, rec["id"], lg_now, lg_ts),
            )
            created_ledger_entry = row_to_ledger(
                conn.execute("SELECT * FROM customer_ledger WHERE id = ?", (lg_id,)).fetchone()
            )
        settings = get_all_settings(conn)

    if is_cloud_enabled():
        push_entity_to_cloud("receipts", _receipt_to_cloud({**rec, "seq": seq}))
        push_entity_to_cloud("sequences", {"name": "receipt", "val": seq}, on_conflict="name")
        if saved_customer:
            push_entity_to_cloud("customers", _customer_to_cloud(saved_customer), on_conflict="doc")
        if created_ledger_entry:
            if not push_entity_to_cloud("customer_ledger", _ledger_to_cloud(created_ledger_entry), on_conflict="id"):
                ensure_postgres_schema(get_cloud_config().get("postgres_url", ""))
                push_entity_to_cloud("customer_ledger", _ledger_to_cloud(created_ledger_entry), on_conflict="id")

    base_url = _resolve_base_url(settings)
    sig = sign_receipt(rec["id"])
    return jsonify(
        {
            "success": True,
            "receipt": rec,
            "customer": saved_customer,
            "pdf_url": f"/api/receipts/{rec['id']}/pdf?sig={sig}",
            "external_pdf_url": f"{base_url}/api/receipts/{rec['id']}/pdf?sig={sig}",
        }
    )


@app.route("/api/receipts/<receipt_id>", methods=["PATCH"])
@perm_required("cashier")
def api_receipt_update(receipt_id):
    data = request.get_json(silent=True) or {}
    rec_row = None
    saved_customer = None
    with get_db(write=True) as conn:
        row = conn.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        if not row:
            return jsonify({"success": False, "error": "Ticket no encontrado"}), 404
        rec = row_to_receipt(row)
        prev_doc = str(rec.get("customer_doc") or GENERIC_DOC).strip()

        raw_doc = data.get("customer_doc") if "customer_doc" in data else prev_doc
        ok_doc, doc_type, clean_doc, doc_err = validate_doc(raw_doc)
        if not ok_doc:
            return jsonify({"success": False, "error": doc_err}), 400

        cust_name = normalize_name(data.get("customer_name") or rec["customer_name"]) or GENERIC_NAME
        cust_phone = normalize_phone(data.get("customer_phone")) if data.get("customer_phone") else str(
            data.get("customer_phone") if "customer_phone" in data else rec["customer_phone"]
        ).strip()
        cust_phone = cust_phone or ""
        pay_method = (data.get("payment_method") or rec["payment_method"]).strip().upper()

        if doc_type and cust_name and cust_name != GENERIC_NAME:
            is_first_link = prev_doc != clean_doc
            saved_customer = upsert_customer(
                conn,
                clean_doc,
                doc_type,
                cust_name,
                phone=cust_phone,
                add_visits=1 if is_first_link else 0,
                add_amount=float(rec.get("total") or 0.0) if is_first_link else 0.0,
            )
            cust_name = saved_customer["name"]

        conn.execute(
            """
            UPDATE receipts
            SET customer_name = ?, customer_doc = ?, customer_phone = ?, payment_method = ?
            WHERE id = ?
            """,
            (cust_name, clean_doc, cust_phone, pay_method, receipt_id),
        )
        rec.update(
            {
                "customer_name": cust_name,
                "customer_doc": clean_doc,
                "customer_phone": cust_phone,
                "payment_method": pay_method,
            }
        )
        rec_row = dict(conn.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone())
    invalidate_receipt_pdf_cache(receipt_id)
    if is_cloud_enabled():
        if rec_row:
            push_entity_to_cloud("receipts", _receipt_to_cloud(rec_row))
        if saved_customer:
            push_entity_to_cloud("customers", _customer_to_cloud(saved_customer), on_conflict="doc")
    return jsonify({"success": True, "receipt": rec, "customer": saved_customer})


@app.route("/api/receipts/<receipt_id>/pdf", methods=["GET"])
def api_receipt_pdf(receipt_id):
    sig = str(request.args.get("sig") or "").strip()
    if not is_admin() and not verify_receipt(receipt_id, sig):
        return jsonify({"error": "Enlace de comprobante no autorizado o inválido."}), 403

    maybe_pull_cloud(min_interval=2.0)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        if not row:
            return jsonify({"error": "Ticket no encontrado"}), 404
        rec = row_to_receipt(row)
        settings = get_all_settings(conn)

    pdf_buf = io.BytesIO(get_receipt_pdf_bytes(rec, settings))
    pdf_buf.seek(0)
    safe_fname = rec["number"].replace(" ", "")
    as_att = request.args.get("inline") != "1"
    return send_file(
        pdf_buf,
        mimetype="application/pdf",
        as_attachment=as_att,
        download_name=f"Ticket_{safe_fname}.pdf",
    )


# --- CLIENTES MEMORIZADOS (DNI / RUC BLINDADO, SOLO ADMINISTRADOR) ---


@app.route("/api/customers", methods=["GET", "POST"])
@perm_required("customers", "cashier", "reports")
def api_customers():
    if request.method == "POST" and not has_any_perm("customers", "cashier"):
        return jsonify({"success": False, "error": "No tienes permiso para registrar clientes."}), 403
    if request.method == "GET":
        maybe_pull_cloud(min_interval=3.0)
        q = str(request.args.get("q") or "").strip().lower()
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM customers ORDER BY visits DESC, total_spent DESC, name ASC LIMIT 300"
            ).fetchall()
            bal_rows = conn.execute(
                """
                SELECT customer_doc,
                       ROUND(SUM(CASE WHEN entry_type = 'charge' THEN amount ELSE -amount END), 2) AS balance
                FROM customer_ledger
                GROUP BY customer_doc
                """
            ).fetchall()
        bal_map = {str(r["customer_doc"]): max(0.0, float(r["balance"] or 0.0)) for r in bal_rows}
        customers = []
        for r in rows:
            c = row_to_customer(r)
            c["credit_balance"] = round(bal_map.get(str(c["doc"]), 0.0), 2)
            customers.append(c)
        if q:
            customers = [
                c
                for c in customers
                if q in c["doc"].lower() or q in c["name"].lower() or q in c["phone"].lower()
            ]
        return jsonify(customers)

    data = request.get_json(silent=True) or {}
    ok_doc, doc_type, clean_doc, doc_err = validate_doc(data.get("doc") or "")
    if not ok_doc or not doc_type:
        return jsonify({"success": False, "error": doc_err or "Ingresa un DNI (8 dígitos) o RUC (11 dígitos) válido."}), 400
    name = normalize_name(data.get("name") or "")
    if len(name) < 2 or name == GENERIC_NAME:
        return jsonify({"success": False, "error": "Ingresa el nombre completo o razón social."}), 400
    phone = normalize_phone(data.get("phone") or "") or ""
    force_rename = bool(data.get("force_rename"))

    with get_db(write=True) as conn:
        existing = get_customer(conn, clean_doc)
        if existing and not force_rename and existing["name"] != name:
            return jsonify(
                {
                    "success": False,
                    "conflict": True,
                    "existing": existing,
                    "error": f"El {doc_type} {clean_doc} ya está vinculado a {existing['name']}. Usa 'Editar' si deseas corregir el nombre.",
                }
            ), 409
        saved = upsert_customer(conn, clean_doc, doc_type, name, phone=phone, add_visits=0, add_amount=0.0)
        if existing and force_rename:
            conn.execute("UPDATE customers SET name = ?, phone = ? WHERE doc = ?", (name, phone or existing["phone"], clean_doc))
            saved = get_customer(conn, clean_doc)

    if is_cloud_enabled() and saved:
        push_entity_to_cloud("customers", _customer_to_cloud(saved), on_conflict="doc")
    return jsonify({"success": True, "customer": saved})


@app.route("/api/customers/<doc>/ledger", methods=["GET", "POST"])
@perm_required("customers", "cashier", "reports")
def api_customer_ledger(doc):
    ok_doc, doc_type, clean_doc, doc_err = validate_doc(doc)
    if not ok_doc or not doc_type:
        return jsonify({"success": False, "error": doc_err or "Documento inválido."}), 400

    if request.method == "GET":
        maybe_pull_cloud(min_interval=2.0)
        with get_db() as conn:
            cust = get_customer(conn, clean_doc)
            if not cust:
                return jsonify({"success": False, "error": "Cliente no encontrado."}), 404
            rows = conn.execute(
                "SELECT * FROM customer_ledger WHERE customer_doc = ? ORDER BY timestamp DESC, rowid DESC LIMIT 200",
                (clean_doc,),
            ).fetchall()
        entries = [row_to_ledger(r) for r in rows]
        total_charged = round(sum(e["amount"] for e in entries if e["entry_type"] == "charge"), 2)
        total_paid = round(sum(e["amount"] for e in entries if e["entry_type"] == "payment"), 2)
        balance = round(max(0.0, total_charged - total_paid), 2)
        cust["credit_balance"] = balance
        return jsonify(
            {
                "success": True,
                "customer": cust,
                "balance": balance,
                "total_charged": total_charged,
                "total_paid": total_paid,
                "entries": entries,
            }
        )

    if not has_any_perm("customers", "cashier"):
        return jsonify({"success": False, "error": "No tienes permiso para registrar movimientos de cuenta."}), 403

    data = request.get_json(silent=True) or {}
    entry_type = "payment" if str(data.get("entry_type") or "").strip().lower() == "payment" else "charge"
    try:
        amount = round(float(data.get("amount", 0)), 2)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Monto inválido."}), 400
    if amount <= 0 or amount > 1000000:
        return jsonify({"success": False, "error": "El monto debe ser mayor a S/ 0.00."}), 400

    pay_method = normalize_text(data.get("payment_method") or ("EFECTIVO" if entry_type == "payment" else "A CUENTA / FIADO"), 40).upper()
    note = normalize_text(data.get("note") or "", 200)
    register_in_cash = bool(data.get("register_in_cash", True)) if entry_type == "payment" else False

    created_receipt = None
    created_seq = None
    with get_db(write=True) as conn:
        cust = get_customer(conn, clean_doc)
        if not cust:
            return jsonify({"success": False, "error": "Cliente no encontrado en el directorio."}), 404

        receipt_id = ""
        if register_in_cash:
            settings = get_all_settings(conn)
            try:
                tax_rate = float(settings.get("tax_rate", 18.0))
            except Exception:
                tax_rate = 18.0
            divisor = 1.0 + (tax_rate / 100.0) if tax_rate > 0 else 1.0
            op_gravada = round(amount / divisor, 2) if tax_rate > 0 else amount
            igv = round(amount - op_gravada, 2) if tax_rate > 0 else 0.0
            created_seq = next_sequence(conn, "receipt", initial=4812)
            receipt_id = f"RCP-{created_seq}"
            rec_num = f"T001 - {created_seq:08d}"
            op_num = f"#OP-{secrets.randbelow(900000) + 100000}"
            hash_code = secrets.token_hex(5)
            created_receipt = {
                "id": receipt_id,
                "number": rec_num,
                "issued_at": time.strftime("%d/%m/%Y %H:%M:%S"),
                "table_id": "fiado",
                "table_name": "Abono Cuenta Corriente",
                "mode": "ABONO FIADO",
                "customer_name": cust["name"],
                "customer_doc": clean_doc,
                "customer_phone": cust.get("phone") or "",
                "payment_method": pay_method,
                "op_number": op_num,
                "hash": hash_code,
                "items": [{"name": "Abono a cuenta corriente", "qty": 1, "price": amount, "option": note}],
                "op_gravada": op_gravada,
                "igv": igv,
                "total": amount,
            }
            conn.execute(
                """
                INSERT INTO receipts
                (id, seq, number, issued_at, table_id, table_name, mode, customer_name, customer_doc,
                 customer_phone, payment_method, op_number, hash, items, op_gravada, igv, total)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_receipt["id"],
                    created_seq,
                    created_receipt["number"],
                    created_receipt["issued_at"],
                    created_receipt["table_id"],
                    created_receipt["table_name"],
                    created_receipt["mode"],
                    created_receipt["customer_name"],
                    created_receipt["customer_doc"],
                    created_receipt["customer_phone"],
                    created_receipt["payment_method"],
                    created_receipt["op_number"],
                    created_receipt["hash"],
                    json.dumps(created_receipt["items"], ensure_ascii=False),
                    created_receipt["op_gravada"],
                    created_receipt["igv"],
                    created_receipt["total"],
                ),
            )

        lg_id = f"ldg_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        lg_ts = time.time()
        lg_now = time.strftime("%d/%m/%Y %H:%M")
        conn.execute(
            """
            INSERT INTO customer_ledger
            (id, customer_doc, entry_type, amount, payment_method, note, receipt_id, created_at, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (lg_id, clean_doc, entry_type, amount, pay_method, note, receipt_id, lg_now, lg_ts),
        )
        saved_entry = row_to_ledger(conn.execute("SELECT * FROM customer_ledger WHERE id = ?", (lg_id,)).fetchone())
        rows = conn.execute(
            "SELECT * FROM customer_ledger WHERE customer_doc = ? ORDER BY timestamp DESC, rowid DESC LIMIT 200",
            (clean_doc,),
        ).fetchall()

    if is_cloud_enabled():
        if not push_entity_to_cloud("customer_ledger", _ledger_to_cloud(saved_entry), on_conflict="id"):
            ensure_postgres_schema(get_cloud_config().get("postgres_url", ""))
            push_entity_to_cloud("customer_ledger", _ledger_to_cloud(saved_entry), on_conflict="id")
        if created_receipt and created_seq is not None:
            push_entity_to_cloud("receipts", _receipt_to_cloud({**created_receipt, "seq": created_seq}))
            push_entity_to_cloud("sequences", {"name": "receipt", "val": created_seq}, on_conflict="name")

    entries = [row_to_ledger(r) for r in rows]
    total_charged = round(sum(e["amount"] for e in entries if e["entry_type"] == "charge"), 2)
    total_paid = round(sum(e["amount"] for e in entries if e["entry_type"] == "payment"), 2)
    balance = round(max(0.0, total_charged - total_paid), 2)
    return jsonify(
        {
            "success": True,
            "entry": saved_entry,
            "balance": balance,
            "total_charged": total_charged,
            "total_paid": total_paid,
            "entries": entries,
            "receipt": created_receipt,
        }
    )


@app.route("/api/customers/<doc>", methods=["GET", "PATCH", "DELETE"])
@perm_required("customers", "cashier", "reports")
def api_customer_detail(doc):
    if request.method in ("PATCH", "DELETE") and not has_any_perm("customers"):
        return jsonify({"success": False, "error": "No tienes permiso para modificar o eliminar clientes."}), 403
    ok_doc, doc_type, clean_doc, doc_err = validate_doc(doc)
    if not ok_doc or not doc_type:
        return jsonify({"success": False, "found": False, "error": doc_err or "Documento inválido."}), 400

    if request.method == "GET":
        maybe_pull_cloud(min_interval=3.0)
        with get_db() as conn:
            cust = get_customer(conn, clean_doc)
        if not cust:
            return jsonify({"success": True, "found": False, "doc": clean_doc, "doc_type": doc_type})
        return jsonify({"success": True, "found": True, "customer": cust})

    if request.method == "DELETE":
        with get_db(write=True) as conn:
            conn.execute("DELETE FROM customers WHERE doc = ?", (clean_doc,))
        if is_cloud_enabled():
            delete_entity_from_cloud("customers", "doc", clean_doc)
        return jsonify({"success": True})

    data = request.get_json(silent=True) or {}
    name = normalize_name(data.get("name") or "")
    phone = normalize_phone(data.get("phone") or "") if data.get("phone") else ""
    if len(name) < 2 or name == GENERIC_NAME:
        return jsonify({"success": False, "error": "Nombre o razón social inválido."}), 400

    with get_db(write=True) as conn:
        existing = get_customer(conn, clean_doc)
        if not existing:
            saved = upsert_customer(conn, clean_doc, doc_type, name, phone=phone or "")
        else:
            conn.execute(
                "UPDATE customers SET name = ?, phone = ? WHERE doc = ?",
                (name, phone if "phone" in data else existing["phone"], clean_doc),
            )
            saved = get_customer(conn, clean_doc)

    if is_cloud_enabled() and saved:
        push_entity_to_cloud("customers", _customer_to_cloud(saved), on_conflict="doc")
    return jsonify({"success": True, "customer": saved})


# --- SETTINGS, CLOUD SYNC & BACKUPS ---


@app.route("/api/settings", methods=["GET", "POST"])
@admin_required
def api_settings():
    if request.method == "GET":
        maybe_pull_cloud(min_interval=3.0)
        with get_db() as conn:
            s = get_all_settings(conn)
            cfg = get_cloud_config(conn)
            cloud_on = is_cloud_enabled(conn)
        s.pop("admin_pin_hash", None)
        s.pop("admin_pin", None)
        s.pop("supabase_key", None)
        s.pop("supabase_service_key", None)
        s.pop("postgres_url", None)
        s.pop("session_secret", None)
        s["admin_pin_configured"] = True
        s["is_serverless"] = IS_SERVERLESS
        s["cloud_enabled"] = cloud_on
        if not IS_SERVERLESS:
            s["detected_local_ip"] = get_local_ip()
            s["supabase_url"] = cfg.get("supabase_url", "")
            s["supabase_key_configured"] = bool(cfg.get("supabase_key"))
            s["postgres_url_configured"] = bool(cfg.get("postgres_url"))
        else:
            s.pop("supabase_url", None)
        return jsonify(s)

    data = request.get_json(silent=True) or {}
    cloud_push_rows = []
    new_admin_token = None
    with get_db(write=True) as conn:
        for k, v in data.items():
            if k == "admin_pin":
                pin_val = str(v or "").strip()
                if pin_val:
                    new_hash = hash_pin(pin_val)
                    cur_settings = get_all_settings(conn)
                    new_tv = int(cur_settings.get("admin_token_version", 1) or 1) + 1
                    set_setting(conn, "admin_pin_hash", new_hash)
                    set_setting(conn, "admin_token_version", new_tv)
                    conn.execute("DELETE FROM settings WHERE key = 'admin_pin'")
                    cloud_push_rows.append({"key": "admin_pin_hash", "value": json.dumps(new_hash, ensure_ascii=False)})
                    cloud_push_rows.append({"key": "admin_token_version", "value": json.dumps(new_tv)})
                    new_admin_token = issue_token(role="admin", token_version=new_tv)
            elif k in ("supabase_key", "postgres_url"):
                val_str = str(v or "").strip()
                if val_str:
                    set_setting(conn, k, val_str)
            elif k not in ("admin_pin_hash", "admin_token_version", "detected_local_ip", "cloud_enabled", "supabase_key_configured", "postgres_url_configured", "admin_pin_configured"):
                set_setting(conn, k, v)
                if k not in SENSITIVE_SETTING_KEYS:
                    cloud_push_rows.append({"key": str(k), "value": json.dumps(v, ensure_ascii=False)})
        updated = get_all_settings(conn)
        cfg = get_cloud_config(conn)
        cloud_on = is_cloud_enabled(conn)

    if cloud_on and cloud_push_rows:
        push_entity_to_cloud("settings", cloud_push_rows, on_conflict="key")

    updated.pop("admin_pin_hash", None)
    updated.pop("admin_pin", None)
    updated.pop("supabase_key", None)
    updated.pop("supabase_service_key", None)
    updated.pop("postgres_url", None)
    updated.pop("session_secret", None)
    updated["admin_pin_configured"] = True
    updated["cloud_enabled"] = cloud_on
    updated["supabase_url"] = cfg.get("supabase_url", "")
    updated["supabase_key_configured"] = bool(cfg.get("supabase_key"))
    updated["postgres_url_configured"] = bool(cfg.get("postgres_url"))
    resp_payload = {"success": True, "settings": updated}
    if new_admin_token:
        resp_payload["new_token"] = new_admin_token
    return jsonify(resp_payload)


@app.route("/api/cloud/status", methods=["GET"])
@admin_required
def api_cloud_status():
    with get_db() as conn:
        cfg = get_cloud_config(conn)
        cloud_on = is_cloud_enabled(conn)
    return jsonify(
        {
            "cloud_enabled": cloud_on,
            "environment": "vercel-cloud" if IS_SERVERLESS else "local-pc",
            "supabase_url": cfg.get("supabase_url", ""),
            "supabase_key_configured": bool(cfg.get("supabase_key")),
            "postgres_url_configured": bool(cfg.get("postgres_url")),
            "schema_sql": get_schema_sql(),
        }
    )


@app.route("/api/cloud/sync", methods=["POST"])
@admin_required
def api_cloud_sync():
    data = request.get_json(silent=True) or {}
    with get_db(write=True) as conn:
        s_url = str(data.get("supabase_url") or "").strip().rstrip("/")
        s_key = str(data.get("supabase_key") or "").strip()
        pg_url = str(data.get("postgres_url") or "").strip()

        if s_url:
            set_setting(conn, "supabase_url", s_url)
        if s_key:
            set_setting(conn, "supabase_key", s_key)
        if pg_url:
            set_setting(conn, "postgres_url", pg_url)

        res = full_bidirectional_sync(conn)

    status_code = 200 if res.get("success") else 400
    return jsonify(res), status_code


@app.route("/api/backup", methods=["POST"])
@admin_required
def api_backup():
    path = backup_database()
    return jsonify({"success": True, "backup_file": os.path.basename(path)})


@app.route("/api/box/export", methods=["GET"])
@perm_required("box_manage")
def api_box_export():
    try:
        pkg_path = export_box_package()
        return send_file(
            pkg_path,
            as_attachment=True,
            mimetype="application/zip",
            download_name=os.path.basename(pkg_path),
        )
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/box/import", methods=["POST"])
@perm_required("box_manage")
def api_box_import():
    pkg = request.files.get("package") or request.files.get("file")
    if not pkg:
        return jsonify({"success": False, "error": "No se seleccionó ningún archivo de caja (.caja o .zip)."}), 400
    try:
        raw_bytes = pkg.read()
        res = import_box_package(raw_bytes)
        return jsonify(res)
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400
    except Exception as e:
        return jsonify({"success": False, "error": f"Error al importar caja: {str(e)}"}), 500


@app.route("/api/box/new", methods=["POST"])
@perm_required("box_manage")
def api_box_new():
    data = request.get_json(silent=True) or {}
    mode = data.get("mode", "new_shift")
    try:
        res = reset_or_create_new_box(mode)
        return jsonify(res)
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400
    except Exception as e:
        return jsonify({"success": False, "error": f"Error al reiniciar caja: {str(e)}"}), 500


# --- GESTION DE PERSONAL / TRABAJADORES (SOLO ADMINISTRADOR) ---


def _pin_collides(conn, raw_pin: str, exclude_staff_id: str = "") -> bool:
    settings = get_all_settings(conn)
    admin_pin = str(settings.get("admin_pin_hash") or settings.get("admin_pin") or "1234")
    if verify_pin(admin_pin, raw_pin):
        return True
    rows = conn.execute("SELECT id, pin_hash FROM staff_users").fetchall()
    for r in rows:
        if exclude_staff_id and str(r["id"]) == str(exclude_staff_id):
            continue
        if verify_pin(str(r["pin_hash"] or ""), raw_pin):
            return True
    return False


@app.route("/api/staff", methods=["GET", "POST"])
@admin_required
def api_staff():
    if request.method == "GET":
        maybe_pull_cloud(min_interval=3.0)
        with get_db() as conn:
            rows = conn.execute("SELECT * FROM staff_users ORDER BY created_at DESC, name ASC").fetchall()
        return jsonify([row_to_staff(r) for r in rows])

    data = request.get_json(silent=True) or {}
    name = normalize_text(data.get("name") or "", 60)
    pin = re.sub(r"\D", "", str(data.get("pin") or ""))
    notes = normalize_text(data.get("notes") or "", 200)
    raw_perms = data.get("perms") if isinstance(data.get("perms"), list) else []
    perms = [p for p in raw_perms if p in ALL_WORKER_PERMS]
    active = bool(data.get("active", True))

    if len(name) < 2:
        return jsonify({"success": False, "error": "Ingresa un nombre o etiqueta para el trabajador (ej. Cocina, Mozo 1, Contador)."}), 400
    if not (4 <= len(pin) <= 8):
        return jsonify({"success": False, "error": "El PIN debe tener entre 4 y 8 dígitos numéricos."}), 400
    if not perms:
        return jsonify({"success": False, "error": "Activa al menos 1 módulo o permiso para este trabajador."}), 400

    staff_id = f"wrk_{int(time.time())}_{uuid.uuid4().hex[:4]}"
    now_txt = time.strftime("%d/%m/%Y %H:%M")
    pin_h = hash_pin(pin)

    with get_db(write=True) as conn:
        if _pin_collides(conn, pin):
            return jsonify({"success": False, "error": "Ese PIN ya está en uso por el Administrador u otro trabajador. Elige un PIN distinto."}), 409
        conn.execute(
            """
            INSERT INTO staff_users (id, name, role, pin_hash, pin_plain, perms, notes, active, created_at)
            VALUES (?, ?, 'worker', ?, '', ?, ?, ?, ?)
            """,
            (staff_id, name, pin_h, json.dumps(perms, ensure_ascii=False), notes, 1 if active else 0, now_txt),
        )
        saved_row = dict(conn.execute("SELECT * FROM staff_users WHERE id = ?", (staff_id,)).fetchone())

    if is_cloud_enabled():
        if not push_entity_to_cloud("staff_users", _staff_to_cloud(saved_row), on_conflict="id"):
            ensure_postgres_schema(get_cloud_config().get("postgres_url", ""))
            push_entity_to_cloud("staff_users", _staff_to_cloud(saved_row), on_conflict="id")

    return jsonify({"success": True, "staff": row_to_staff(saved_row)})


@app.route("/api/staff/<staff_id>", methods=["PATCH", "DELETE"])
@admin_required
def api_staff_detail(staff_id):
    if request.method == "DELETE":
        with get_db(write=True) as conn:
            conn.execute("DELETE FROM staff_users WHERE id = ?", (str(staff_id),))
        if is_cloud_enabled():
            delete_entity_from_cloud("staff_users", "id", str(staff_id))
        return jsonify({"success": True})

    data = request.get_json(silent=True) or {}
    # En serverless (Vercel), sincronizar antes de editar si el contenedor esta frio
    with get_db() as conn_check:
        exists_local = conn_check.execute("SELECT 1 FROM staff_users WHERE id = ?", (str(staff_id),)).fetchone()
    if not exists_local and is_cloud_enabled():
        maybe_pull_cloud(min_interval=0)

    with get_db(write=True) as conn:
        cur = conn.execute("SELECT * FROM staff_users WHERE id = ?", (str(staff_id),)).fetchone()
        if not cur:
            return jsonify({"success": False, "error": "Trabajador no encontrado."}), 404

        name = normalize_text(data.get("name", cur["name"]), 60)
        notes = normalize_text(data.get("notes", cur["notes"]), 200)
        active = bool(data["active"]) if "active" in data else bool(cur["active"])
        if "perms" in data and isinstance(data["perms"], list):
            perms = [p for p in data["perms"] if p in ALL_WORKER_PERMS]
            if not perms:
                return jsonify({"success": False, "error": "Activa al menos 1 módulo o permiso para este trabajador."}), 400
            perms_json = json.dumps(perms, ensure_ascii=False)
        else:
            perms_json = cur["perms"]

        pin_h = cur["pin_hash"]
        raw_new_pin = re.sub(r"\D", "", str(data.get("pin") or ""))
        if raw_new_pin:
            if not (4 <= len(raw_new_pin) <= 8):
                return jsonify({"success": False, "error": "El nuevo PIN debe tener entre 4 y 8 dígitos numéricos."}), 400
            if _pin_collides(conn, raw_new_pin, exclude_staff_id=str(staff_id)):
                return jsonify({"success": False, "error": "Ese PIN ya está en uso. Elige un PIN distinto."}), 409
            pin_h = hash_pin(raw_new_pin)

        conn.execute(
            """
            UPDATE staff_users
            SET name = ?, pin_hash = ?, pin_plain = '', perms = ?, notes = ?, active = ?
            WHERE id = ?
            """,
            (name, pin_h, perms_json, notes, 1 if active else 0, str(staff_id)),
        )
        saved_row = dict(conn.execute("SELECT * FROM staff_users WHERE id = ?", (str(staff_id),)).fetchone())

    if is_cloud_enabled():
        if not push_entity_to_cloud("staff_users", _staff_to_cloud(saved_row), on_conflict="id"):
            ensure_postgres_schema(get_cloud_config().get("postgres_url", ""))
            push_entity_to_cloud("staff_users", _staff_to_cloud(saved_row), on_conflict="id")

    return jsonify({"success": True, "staff": row_to_staff(saved_row)})


@app.route("/api/reports/export.csv", methods=["GET"])
@perm_required("reports")
def api_reports_export_csv():
    """Exporta reporte CSV contable universal (compatible con Excel)."""
    import csv

    maybe_pull_cloud(min_interval=3.0)
    with get_db() as conn:
        settings = get_all_settings(conn)
        try:
            tax_rate = float(settings.get("tax_rate", 18.0))
        except Exception:
            tax_rate = 18.0
        orders = [row_to_order(r) for r in conn.execute("SELECT * FROM orders ORDER BY timestamp DESC").fetchall()]
        receipts = [row_to_receipt(r) for r in conn.execute("SELECT * FROM receipts ORDER BY seq DESC").fetchall()]

    divisor = 1.0 + (tax_rate / 100.0)
    buf = io.StringIO()
    buf.write("\ufeff")  # BOM UTF-8 para tildes en Excel
    w = csv.writer(buf)
    w.writerow([
        "TIPO", "ID / COMPROBANTE", "FECHA / HORA", "CANAL / ORIGEN",
        "ESTADO", "COBRADO", "TIPO DOC", "NRO DOC", "CLIENTE",
        "MEDIO PAGO", "NRO OPERACION", "OP. GRAVADA (S/)", f"IGV {tax_rate:g}% (S/)", "TOTAL (S/)", "DETALLE"
    ])
    for r in receipts:
        items_txt = "; ".join(f"{it.get('qty', 1)}x {it.get('name', '')}" for it in (r.get("items") or []))
        doc_val = str(r.get("customer_doc") or "")
        doc_t = "RUC" if len(doc_val) == 11 else ("DNI" if len(doc_val) == 8 and doc_val != "00000000" else "GEN")
        w.writerow([
            "COMPROBANTE",
            r["number"],
            r["issued_at"],
            r["table_name"],
            "EMITIDO",
            "SI",
            doc_t,
            doc_val,
            r["customer_name"],
            r["payment_method"],
            r.get("op_number") or "",
            f"{float(r.get('op_gravada') or 0):.2f}",
            f"{float(r.get('igv') or 0):.2f}",
            f"{float(r['total']):.2f}",
            items_txt,
        ])
    for o in orders:
        items_txt = "; ".join(f"{it.get('qty', 1)}x {it.get('name', '')}" for it in (o.get("items") or []))
        tot = float(o["total"] or 0.0)
        op_g = round(tot / divisor, 2) if (tot > 0 and tax_rate > 0) else tot
        igv_v = round(tot - op_g, 2) if tax_rate > 0 else 0.0
        w.writerow([
            "ORDEN",
            o["id"],
            o["time"],
            f"{o['table_name']} ({o['service_mode']})",
            o["status"],
            "SI" if o["paid"] else "NO",
            "",
            "",
            "",
            "",
            "",
            f"{op_g:.2f}",
            f"{igv_v:.2f}",
            f"{tot:.2f}",
            items_txt,
        ])

    raw_bytes = buf.getvalue().encode("utf-8")
    fname = f"Reporte_Contable_{time.strftime('%Y%m%d_%H%M')}.csv"
    return send_file(io.BytesIO(raw_bytes), mimetype="text/csv; charset=utf-8", as_attachment=True, download_name=fname)


@app.route("/api/reports/sunat-mode", methods=["POST"])
@perm_required("reports")
def api_set_sunat_mode():
    """Activa o desactiva el Modo Tributario SUNAT (Módulo 5 y Reporte Excel)."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("sunat_mode", False))
    with get_db(write=True) as conn:
        set_setting(conn, "sunat_mode", enabled)
        cloud_on = is_cloud_enabled(conn)
    if cloud_on:
        push_entity_to_cloud(
            "settings",
            [{"key": "sunat_mode", "value": json.dumps(enabled)}],
            on_conflict="key",
        )
    return jsonify({"success": True, "sunat_mode": enabled})


@app.route("/api/reports/export.xlsx", methods=["GET"])
@perm_required("reports")
def api_reports_export_xlsx():
    """Exporta Reporte Excel (.xlsx): 5 hojas SUNAT 2026 si sunat_mode=True, o 3 hojas Control Interno si False."""
    from excel_report import build_internal_sales_xlsx, build_sunat_2026_xlsx

    maybe_pull_cloud(min_interval=3.0)
    with get_db() as conn:
        settings = get_all_settings(conn)
        orders = [row_to_order(r) for r in conn.execute("SELECT * FROM orders ORDER BY timestamp DESC").fetchall()]
        receipts = [row_to_receipt(r) for r in conn.execute("SELECT * FROM receipts ORDER BY seq DESC").fetchall()]

    q_sunat = request.args.get("sunat")
    if q_sunat in ("1", "true", "True"):
        sunat_on = True
    elif q_sunat in ("0", "false", "False"):
        sunat_on = False
    else:
        sunat_on = bool(settings.get("sunat_mode", False))

    if sunat_on:
        xlsx_bytes = build_sunat_2026_xlsx(receipts, orders, settings)
        fname = f"Reporte_Contable_SUNAT_2026_{time.strftime('%Y%m%d_%H%M')}.xlsx"
    else:
        xlsx_bytes = build_internal_sales_xlsx(receipts, orders, settings)
        fname = f"Reporte_Ventas_Interno_{time.strftime('%Y%m%d_%H%M')}.xlsx"

    return send_file(
        io.BytesIO(xlsx_bytes),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=fname,
    )


def _daily_backup_loop():
    while True:
        try:
            today_prefix = f"database_{time.strftime('%Y%m%d')}_"
            os.makedirs(BACKUP_DIR, exist_ok=True)
            has_today = any(f.startswith(today_prefix) for f in os.listdir(BACKUP_DIR))
            if not has_today:
                backup_database()
        except Exception as e:
            print(f"[WARN] Error en respaldo automatico: {e}")
        time.sleep(12 * 3600)


def _cloud_sync_loop():
    while True:
        time.sleep(4)
        try:
            if is_cloud_enabled():
                maybe_pull_cloud(min_interval=3.5)
        except Exception as e:
            print(f"[WARN] Error en sincronizacion cloud: {e}")


def start_background_workers():
    threading.Thread(target=_daily_backup_loop, daemon=True).start()
    threading.Thread(target=_cloud_sync_loop, daemon=True).start()


if __name__ == "__main__":
    local_ip = get_local_ip()
    port = int(os.environ.get("PORT", 8080))
    start_background_workers()
    print("=" * 64)
    print("  ESPADAZO MARINO - SERVIDOR PRODUCCION (WAITRESS + HIBRIDO CLOUD)")
    print(f"  • Acceso Local: http://localhost:{port}")
    print(f"  • Acceso Red Wi-Fi: http://{local_ip}:{port}")
    print(f"  • Panel de Administración: http://localhost:{port}/admin")
    print("=" * 64)
    serve(app, host="0.0.0.0", port=port, threads=16)
