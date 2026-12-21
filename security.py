"""Seguridad y validaciones de Espadazo Marino.

- Sesiones de administrador firmadas con HMAC (sin estado, funcionan en Vercel y en la PC).
- Enlaces firmados para PDFs de comprobantes.
- Validacion de DNI / RUC (con digito verificador SUNAT), nombres y telefonos.
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time

SESSION_TTL = 12 * 3600  # 12 horas

_secret_cache = None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(txt: str) -> bytes:
    return base64.urlsafe_b64decode(txt + "=" * (-len(txt) % 4))


def get_secret() -> bytes:
    """Clave de firma. Nunca se sincroniza ni sale del servidor."""
    global _secret_cache
    if _secret_cache:
        return _secret_cache
    base = ""
    try:
        from cloud_sync import _get_env, _load_env_file_vars

        fv = _load_env_file_vars()
        base = (
            _get_env("ADMIN_SESSION_SECRET", fv)
            or _get_env("SUPABASE_SERVICE_ROLE_KEY", fv)
            or _get_env("SUPABASE_JWT_SECRET", fv)
        )
    except Exception:
        base = ""
    if not base:
        from db import get_all_settings, get_db, set_setting

        with get_db(write=True) as conn:
            base = str(get_all_settings(conn).get("session_secret") or "")
            if not base:
                base = secrets.token_hex(32)
                set_setting(conn, "session_secret", base)
    _secret_cache = hashlib.sha256(("espadazo-session|" + base).encode("utf-8")).digest()
    return _secret_cache


def _sign(msg: str) -> str:
    return _b64(hmac.new(get_secret(), msg.encode("utf-8"), hashlib.sha256).digest())


ALL_WORKER_PERMS = (
    "mod1_kitchen",
    "mod2_tables",
    "cashier",
    "mod3_catalog",
    "customers",
    "reports",
    "box_manage",
)


def issue_token(
    ttl: int = SESSION_TTL,
    role: str = "admin",
    user_id: str = "admin",
    user_name: str = "Administrador",
    perms=None,
    token_version: int = 1,
    pin_fingerprint: str = "",
) -> str:
    clean_role = "admin" if role == "admin" else "worker"
    clean_perms = list(ALL_WORKER_PERMS) if clean_role == "admin" else [p for p in (perms or []) if p in ALL_WORKER_PERMS]
    payload_dict = {
        "exp": int(time.time() + ttl),
        "r": clean_role,
        "uid": str(user_id or clean_role),
        "un": str(user_name or ("Administrador" if clean_role == "admin" else "Trabajador"))[:60],
        "p": clean_perms,
        "tv": int(token_version or 1),
        "n": secrets.token_hex(4),
    }
    if pin_fingerprint:
        payload_dict["pf"] = str(pin_fingerprint)[:16]
    payload = json.dumps(payload_dict, separators=(",", ":"))
    body = _b64(payload.encode("utf-8"))
    return f"{body}.{_sign(body)}"


def parse_token(token: str):
    """Devuelve dict de sesion si es valido o None si expiró / firma invalida."""
    try:
        body, sig = str(token or "").split(".", 1)
        if not hmac.compare_digest(sig, _sign(body)):
            return None
        payload = json.loads(_b64d(body).decode("utf-8"))
        if int(payload.get("exp", 0)) <= time.time():
            return None
        role = "worker" if payload.get("r") == "worker" else "admin"
        perms = list(ALL_WORKER_PERMS) if role == "admin" else [p for p in (payload.get("p") or []) if p in ALL_WORKER_PERMS]
        return {
            "role": role,
            "user_id": str(payload.get("uid") or role),
            "user_name": str(payload.get("un") or ("Administrador" if role == "admin" else "Trabajador")),
            "perms": perms,
            "tv": int(payload.get("tv", 1)),
            "pf": str(payload.get("pf") or ""),
            "exp": int(payload.get("exp", 0)),
        }
    except Exception:
        return None


def verify_token(token: str) -> bool:
    return parse_token(token) is not None


def sign_receipt(receipt_id: str) -> str:
    return _sign("receipt|" + str(receipt_id))[:22]


def verify_receipt(receipt_id: str, sig: str) -> bool:
    return bool(sig) and hmac.compare_digest(str(sig), sign_receipt(receipt_id))


# ---------------------------------------------------------------------------
# VALIDACIONES
# ---------------------------------------------------------------------------
GENERIC_DOC = "00000000"
GENERIC_NAME = "CLIENTES VARIOS"


def ruc_valid(ruc: str) -> bool:
    if not re.fullmatch(r"\d{11}", ruc or ""):
        return False
    if ruc[:2] not in ("10", "15", "16", "17", "20"):
        return False
    weights = [5, 4, 3, 2, 7, 6, 5, 4, 3, 2]
    total = sum(int(d) * w for d, w in zip(ruc[:10], weights))
    check = 11 - (total % 11)
    if check == 10:
        check = 0
    elif check == 11:
        check = 1
    return check == int(ruc[10])


def validate_doc(raw: str):
    """Devuelve (ok, tipo, valor, error). tipo: 'DNI' | 'RUC' | None (sin documento)."""
    doc = re.sub(r"\s+", "", str(raw or ""))
    if doc == "" or doc == GENERIC_DOC:
        return True, None, GENERIC_DOC, ""
    if not doc.isdigit():
        return False, None, doc, "El documento solo debe tener números."
    if len(doc) == 8:
        if len(set(doc)) == 1 or doc in ("12345678", "87654321"):
            return False, None, doc, "El DNI ingresado no es válido."
        return True, "DNI", doc, ""
    if len(doc) == 11:
        if not ruc_valid(doc):
            return False, None, doc, "El RUC no es válido (revisa los 11 dígitos)."
        return True, "RUC", doc, ""
    return False, None, doc, "Ingresa un DNI de 8 dígitos o un RUC de 11 dígitos."


def normalize_name(raw: str, maxlen: int = 80) -> str:
    txt = re.sub(r"\s+", " ", str(raw or "")).strip()
    txt = re.sub(r"[<>\"`{}\\\[\]]", "", txt)
    return txt[:maxlen].upper()


def normalize_text(raw: str, maxlen: int = 200) -> str:
    txt = re.sub(r"\s+", " ", str(raw or "")).strip()
    txt = re.sub(r"[<>`{}\\]", "", txt)
    return txt[:maxlen]


def normalize_phone(raw: str):
    """Devuelve solo digitos (agrega 51 a celulares peruanos de 9 digitos) o None si no es valido."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 9 and digits.startswith("9"):
        digits = "51" + digits
    if 9 <= len(digits) <= 15:
        return digits
    return None
