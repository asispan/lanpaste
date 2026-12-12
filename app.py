import os
import sqlite3
import secrets
import hashlib
import hmac
import ipaddress
import string
import re
import unicodedata
from datetime import datetime, timedelta
from contextlib import contextmanager
from urllib.parse import urlparse
from flask import Flask, request, render_template, redirect, url_for, abort, jsonify, Response, send_file

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, "pastes.db")
UPLOAD_DIR = os.path.join(APP_DIR, "uploads")
MAX_PASTE_SIZE = 1 * 1024 * 1024  # 1 MiB per paste
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100 MiB per file


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}")
    if value <= 0:
        raise SystemExit(f"{name} must be > 0")
    return value


# Total storage cap for uploaded files + paste content (disk-fill protection).
MAX_TOTAL_BYTES = _env_int("LANPASTE_MAX_TOTAL_BYTES", 2 * 1024 ** 3)  # 2 GiB
MAX_FILES_PER_REQUEST = _env_int("LANPASTE_MAX_FILES_PER_REQUEST", 20)

EXPIRY_OPTIONS = {
    "10m": timedelta(minutes=10),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "never": None,
}

# Optional shared access token. Unset = open to everyone on the LAN (the
# original design). Set = every page and API call needs it, via the
# `X-Token` header or the `lp` cookie (visit /?token=<value> once to set it).
ACCESS_TOKEN = (os.environ.get("LANPASTE_TOKEN") or "").strip() or None
TOKEN_COOKIE = "lp"
TOKEN_COOKIE_MAX_AGE = 365 * 24 * 3600

# Host header allowlist (DNS-rebinding defence). Always allowed: localhost,
# *.local (mDNS), and loopback / private (RFC 1918, ULA) / link-local /
# CGNAT (100.64.0.0/10, e.g. Tailscale) IP literals. Extra names via
# LANPASTE_ALLOWED_HOSTS="paste.lan,*.ts.net".
ALLOWED_HOSTS = {
    h.strip().lower().rstrip(".")
    for h in os.environ.get("LANPASTE_ALLOWED_HOSTS", "").split(",")
    if h.strip()
}
CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_FILE_SIZE + 16 * 1024


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pastes (
                id TEXT PRIMARY KEY,
                title TEXT,
                content TEXT NOT NULL,
                language TEXT DEFAULT 'plaintext',
                created_at TEXT NOT NULL,
                expires_at TEXT,
                burn_after_read INTEGER DEFAULT 0,
                views INTEGER DEFAULT 0
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_expires ON pastes(expires_at)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS files (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                size INTEGER NOT NULL,
                mime TEXT,
                created_at TEXT NOT NULL,
                expires_at TEXT
            )
            """
        )
        # Migration: per-upload delete token hash (NULL for files uploaded before it existed).
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(files)").fetchall()}
        if "delete_hash" not in cols:
            conn.execute("ALTER TABLE files ADD COLUMN delete_hash TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_files_expires ON files(expires_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_files_created ON files(created_at)")


def generate_id(length=7, table="pastes"):
    alphabet = string.ascii_lowercase + string.digits
    while True:
        pid = "".join(secrets.choice(alphabet) for _ in range(length))
        with get_db() as conn:
            row = conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (pid,)).fetchone()
            if not row:
                return pid


def purge_expired():
    now = datetime.utcnow().isoformat()
    with get_db() as conn:
        conn.execute(
            "DELETE FROM pastes WHERE expires_at IS NOT NULL AND expires_at < ?",
            (now,),
        )
        expired = conn.execute(
            "SELECT id FROM files WHERE expires_at IS NOT NULL AND expires_at < ?",
            (now,),
        ).fetchall()
        for row in expired:
            try:
                os.remove(os.path.join(UPLOAD_DIR, row["id"]))
            except FileNotFoundError:
                pass
        conn.execute(
            "DELETE FROM files WHERE expires_at IS NOT NULL AND expires_at < ?",
            (now,),
        )


def used_bytes():
    with get_db() as conn:
        files = conn.execute("SELECT COALESCE(SUM(size), 0) FROM files").fetchone()[0]
        pastes = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) FROM pastes"
        ).fetchone()[0]
    return int(files) + int(pastes)


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_equal(given, expected):
    """Constant-time comparison that tolerates None / non-ASCII input."""
    if not given or not expected:
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def deny(code, message):
    if request.path.startswith("/api/"):
        return jsonify({"error": message}), code
    return render_template("error.html", code=code, message=message), code


def bare_host(host):
    """Strip port / IPv6 brackets / trailing dot from a Host header value."""
    host = (host or "").strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end != -1 else ""
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.rstrip(".")


def host_allowed(host):
    if not host:
        return False
    if host == "localhost" or host.endswith(".local"):
        return True
    for entry in ALLOWED_HOSTS:
        if host == entry or (entry.startswith("*.") and host.endswith(entry[1:])):
            return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip in CGNAT_NET


@app.before_request
def check_host():
    if not host_allowed(bare_host(request.host)):
        return deny(400, "Host not allowed. Add it to LANPASTE_ALLOWED_HOSTS.")
    return None


UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@app.before_request
def check_same_origin():
    """Block cross-site writes (CSRF): any website a LAN user visits could
    otherwise auto-submit forms to this server. Browsers send Origin (or at
    least Referer) on such requests; clients that send neither (curl, scripts)
    are not browsers and are allowed."""
    if request.method not in UNSAFE_METHODS:
        return None
    source = request.headers.get("Origin")
    if source is None:
        source = request.headers.get("Referer")
    if source is None:
        return None
    if urlparse(source).netloc.lower() != request.host.lower():
        return deny(403, "Cross-origin request blocked.")
    return None


@app.before_request
def access_gate():
    if not ACCESS_TOKEN or request.endpoint == "static":
        return None
    query_token = request.args.get("token")
    if query_token is not None and request.method == "GET":
        if not tokens_equal(query_token, ACCESS_TOKEN):
            return deny(401, "Invalid access token.")
        # Store it in a cookie and drop it from the URL / browser history.
        resp = redirect("/" + request.path.lstrip("/"))
        resp.set_cookie(
            TOKEN_COOKIE,
            ACCESS_TOKEN,
            max_age=TOKEN_COOKIE_MAX_AGE,
            httponly=True,
            samesite="Lax",
            secure=request.is_secure,
        )
        return resp
    given = request.headers.get("X-Token") or request.cookies.get(TOKEN_COOKIE)
    if not tokens_equal(given, ACCESS_TOKEN):
        return deny(401, "Access token required. Open /?token=<LANPASTE_TOKEN> once.")
    return None


def sanitize_filename(name):
    if not name:
        return "file"
    name = unicodedata.normalize("NFKC", name)
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    return name[:255] or "file"


def human_size(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} {unit}"
        n /= 1024
    return f"{n:.1f} GiB"


@app.route("/", methods=["GET"])
def index():
    purge_expired()
    with get_db() as conn:
        recent = conn.execute(
            """
            SELECT id, title, language, created_at, expires_at
            FROM pastes
            WHERE burn_after_read = 0
            ORDER BY created_at DESC
            LIMIT 20
            """
        ).fetchall()
    return render_template(
        "index.html",
        recent=recent,
        expiry_options=list(EXPIRY_OPTIONS.keys()),
    )


@app.route("/new", methods=["POST"])
def new_paste():
    content = request.form.get("content", "")
    if not content.strip():
        return redirect(url_for("index"))
    if len(content.encode("utf-8")) > MAX_PASTE_SIZE:
        abort(413)
    purge_expired()
    if used_bytes() + len(content.encode("utf-8")) > MAX_TOTAL_BYTES:
        return deny(507, "Storage full.")

    title = (request.form.get("title") or "").strip()[:200] or None
    language = (request.form.get("language") or "plaintext").strip()[:40]
    expiry_key = request.form.get("expiry", "1d")
    burn = 1 if request.form.get("burn") == "on" else 0

    delta = EXPIRY_OPTIONS.get(expiry_key, timedelta(days=1))
    now = datetime.utcnow()
    expires_at = (now + delta).isoformat() if delta else None

    pid = generate_id()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO pastes (id, title, content, language, created_at, expires_at, burn_after_read)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, title, content, language, now.isoformat(), expires_at, burn),
        )
    return redirect(url_for("view_paste", paste_id=pid))


def fetch_paste(paste_id):
    purge_expired()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM pastes WHERE id = ?", (paste_id,)
        ).fetchone()
        if not row:
            return None
        if row["burn_after_read"]:
            conn.execute("DELETE FROM pastes WHERE id = ?", (paste_id,))
        else:
            conn.execute(
                "UPDATE pastes SET views = views + 1 WHERE id = ?", (paste_id,)
            )
    return row


@app.route("/p/<paste_id>", methods=["GET"])
def view_paste(paste_id):
    row = fetch_paste(paste_id)
    if not row:
        abort(404)
    return render_template("view.html", paste=row)


@app.route("/raw/<paste_id>", methods=["GET"])
def raw_paste(paste_id):
    row = fetch_paste(paste_id)
    if not row:
        abort(404)
    return Response(row["content"], mimetype="text/plain; charset=utf-8")


@app.route("/dl/<paste_id>", methods=["GET"])
def download_paste(paste_id):
    row = fetch_paste(paste_id)
    if not row:
        abort(404)
    filename = f"{paste_id}.txt"
    return Response(
        row["content"],
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/paste", methods=["POST"])
def api_paste():
    data = request.get_json(silent=True) or request.form
    content = data.get("content", "")
    if not content.strip():
        return jsonify({"error": "content required"}), 400
    if len(content.encode("utf-8")) > MAX_PASTE_SIZE:
        return jsonify({"error": "too large"}), 413
    purge_expired()
    if used_bytes() + len(content.encode("utf-8")) > MAX_TOTAL_BYTES:
        return jsonify({"error": "storage full"}), 507

    title = (data.get("title") or "").strip()[:200] or None
    language = (data.get("language") or "plaintext").strip()[:40]
    expiry_key = data.get("expiry", "1d")
    burn = 1 if data.get("burn") in (True, "true", "on", 1, "1") else 0

    delta = EXPIRY_OPTIONS.get(expiry_key, timedelta(days=1))
    now = datetime.utcnow()
    expires_at = (now + delta).isoformat() if delta else None

    pid = generate_id()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO pastes (id, title, content, language, created_at, expires_at, burn_after_read)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, title, content, language, now.isoformat(), expires_at, burn),
        )
    return jsonify(
        {
            "id": pid,
            "url": url_for("view_paste", paste_id=pid, _external=True),
            "raw": url_for("raw_paste", paste_id=pid, _external=True),
            "expires_at": expires_at,
        }
    )


@app.route("/api/files", methods=["GET"])
def api_files_list():
    purge_expired()
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, name, size, mime, created_at, expires_at
            FROM files
            ORDER BY created_at DESC
            LIMIT 200
            """
        ).fetchall()
    items = [
        {
            "id": r["id"],
            "name": r["name"],
            "size": r["size"],
            "size_human": human_size(r["size"]),
            "mime": r["mime"],
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
            "url": url_for("download_file", file_id=r["id"], _external=False),
        }
        for r in rows
    ]
    resp = jsonify({"files": items})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/files", methods=["POST"])
def api_files_upload():
    expiry_key = request.form.get("expiry", "1d")
    delta = EXPIRY_OPTIONS.get(expiry_key, timedelta(days=1))

    uploads = [u for u in request.files.getlist("file") if u and u.filename]
    if not uploads:
        return jsonify({"error": "no file"}), 400
    if len(uploads) > MAX_FILES_PER_REQUEST:
        return jsonify({"error": f"too many files (max {MAX_FILES_PER_REQUEST} per request)"}), 400

    purge_expired()
    # Werkzeug has already spooled the request body to a temp file by now (bounded
    # by MAX_CONTENT_LENGTH); refuse before it is copied into UPLOAD_DIR.
    if used_bytes() + (request.content_length or 0) > MAX_TOTAL_BYTES:
        return jsonify({"error": "storage full"}), 507

    saved = []
    for upload in uploads:
        if not upload or not upload.filename:
            continue
        name = sanitize_filename(upload.filename)
        fid = generate_id(table="files")
        delete_token = secrets.token_urlsafe(16)
        dest = os.path.join(UPLOAD_DIR, fid)
        upload.save(dest)
        size = os.path.getsize(dest)
        if size > MAX_FILE_SIZE:
            os.remove(dest)
            return jsonify({"error": "too large", "name": name, "files": saved}), 413
        # Re-check with the real size (covers chunked uploads without
        # Content-Length and concurrent uploads).
        if used_bytes() + size > MAX_TOTAL_BYTES:
            os.remove(dest)
            return jsonify({"error": "storage full", "name": name, "files": saved}), 507

        now = datetime.utcnow()
        expires_at = (now + delta).isoformat() if delta else None
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO files (id, name, size, mime, created_at, expires_at, delete_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid,
                    name,
                    size,
                    upload.mimetype or None,
                    now.isoformat(),
                    expires_at,
                    hash_token(delete_token),
                ),
            )
        saved.append(
            {
                "id": fid,
                "name": name,
                "size": size,
                "size_human": human_size(size),
                "url": url_for("download_file", file_id=fid, _external=False),
                "expires_at": expires_at,
                # Shown once; only its hash is stored. Required to delete this file.
                "delete_token": delete_token,
            }
        )

    if not saved:
        return jsonify({"error": "no file"}), 400
    return jsonify({"files": saved})


@app.route("/f/<file_id>", methods=["GET"])
def download_file(file_id):
    purge_expired()
    with get_db() as conn:
        row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if not row:
        abort(404)
    path = os.path.join(UPLOAD_DIR, row["id"])
    if not os.path.exists(path):
        abort(404)
    # Never echo the client-supplied MIME type back (stored for info only):
    # always a non-renderable type, forced download, no sniffing.
    resp = send_file(
        path,
        mimetype="application/octet-stream",
        as_attachment=True,
        download_name=row["name"],
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route("/api/files/<file_id>", methods=["DELETE", "POST"])
def delete_file(file_id):
    if request.method == "POST" and request.form.get("_method", "").upper() != "DELETE":
        abort(405)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    given = (
        request.headers.get("X-Delete-Token")
        or data.get("delete_token")
        or request.form.get("delete_token")
    )
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, delete_hash FROM files WHERE id = ?", (file_id,)
        ).fetchone()
        if not row:
            return jsonify({"error": "not found"}), 404
        if row["delete_hash"]:
            if not isinstance(given, str) or not tokens_equal(hash_token(given), row["delete_hash"]):
                return jsonify({"error": "invalid delete token"}), 403
        elif not ACCESS_TOKEN:
            # Legacy file uploaded before delete tokens existed: nobody holds a token.
            # Deletable only when the instance is protected by LANPASTE_TOKEN (the
            # request has then already passed access_gate); otherwise it expires
            # normally or the operator removes it on disk.
            return jsonify({"error": "legacy file has no delete token"}), 403
        conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
    try:
        os.remove(os.path.join(UPLOAD_DIR, file_id))
    except FileNotFoundError:
        pass
    return jsonify({"ok": True})


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    return resp


@app.errorhandler(404)
def not_found(_):
    return render_template("error.html", code=404, message="Not found or expired."), 404


@app.errorhandler(413)
def too_large(_):
    return render_template("error.html", code=413, message="Upload too large."), 413


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, debug=False)
