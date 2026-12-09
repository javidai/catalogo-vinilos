import html
import time
import re
import os
import json
import uuid
import csv
import io
from collections import Counter
from datetime import datetime
import requests
from flask import Flask, render_template, request, jsonify, send_file, send_from_directory, Response, abort

app = Flask(__name__)

DATA_DIR = "/app/data"
COVERS_DIR = os.path.join(DATA_DIR, "covers")
DB_FILE = os.path.join(DATA_DIR, "vinilos.json")
WISHLIST_FILE = os.path.join(DATA_DIR, "wishlist.json")
SHARE_FILE = os.path.join(DATA_DIR, "share_config.json")
DISCOGS_TOKEN = os.environ.get("DISCOGS_TOKEN", "").strip()

os.makedirs(COVERS_DIR, exist_ok=True)

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif"}


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def load_json_list(path):
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def save_json_list(path, data):
    tmp_file = path + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_file, path)


def get_or_create_share_token(regenerate=False):
    if not regenerate and os.path.exists(SHARE_FILE):
        try:
            with open(SHARE_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                if cfg.get("token"):
                    return cfg["token"]
        except Exception:
            pass
    token = uuid.uuid4().hex
    tmp_file = SHARE_FILE + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump({"token": token, "updated_at": datetime.now().isoformat()}, f, ensure_ascii=False, indent=2)
    os.replace(tmp_file, SHARE_FILE)
    return token


def _clean_short_extract(text, max_chars=340):
    s = " ".join(str(text or "").split()).strip()
    s = re.sub(r"\s+([,.;:!?])", r"\1", s)
    if not s:
        return ""
    if len(s) <= max_chars:
        return s

    window = s[:max_chars]
    stop_words = {
        "y", "e", "o", "u", "pero", "sino", "aunque", "porque", "pues",
        "que", "como", "si", "cuando", "donde", "mientras", "además", "ademas",
        "sin", "con", "de", "del", "en", "a", "al", "por", "para",
        "un", "una", "unos", "unas", "el", "la", "los", "las", "su", "sus",
        "se", "me", "te", "nos", "le", "les", "lo"
    }

    def _trim_dangling_tail(fragment):
        words = fragment.split()
        while len(words) > 4 and words[-1].lower().strip(",;:-–—«»\"'") in stop_words:
            words.pop()
        return " ".join(words).rstrip(",;:-–— ")

    # 1) Preferir punto/exclamación/interrogación entre el 45% y el 100% de max_chars
    min_punct = int(max_chars * 0.45)
    punct_matches = list(re.finditer(r"(?<!\.)[.!?](?!\.)(?=\s|$)", window))
    for m in reversed(punct_matches):
        if m.end() >= min_punct:
            return window[:m.end()].strip()

    # 2) Si no hay cierre de oración en esa franja, buscar una coma o punto y coma natural
    clause_matches = list(re.finditer(r"[,;](?=\s|$)", window))
    for m in reversed(clause_matches):
        candidate = window[:m.start()].strip()
        candidate = _trim_dangling_tail(candidate)
        if len(candidate) >= int(max_chars * 0.45):
            return candidate + "..."

    # 3) Último recurso: cortar en límite de palabra y limpiar conectores colgados al final
    cut = window.rsplit(" ", 1)[0].strip()
    cut = _trim_dangling_tail(cut)
    return (cut or window.rstrip()) + "..."


def _norm_match_text(s):
    s = html.unescape(str(s or "")).lower()
    s = re.sub(r"[^a-z0-9áéíóúüñ]+", " ", s)
    return " ".join(s.split())


def _translate_to_spanish(text):
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return ""
    try:
        r = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": "es", "dt": "t", "q": clean[:500]},
            headers={"User-Agent": "ArchivoVinilosSelfHosted/5.9"},
            timeout=5,
        )
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, list) and data and isinstance(data[0], list):
                translated = "".join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0]).strip()
                if translated:
                    return translated
    except Exception:
        pass
    return clean


def _query_musicbrainz_editorial(band, title):
    if not band or not title:
        return ""
    headers = {"User-Agent": "ArchivoVinilosSelfHosted/5.9 (+https://example.invalid)", "Accept": "application/json"}
    try:
        # 1) Wikipedia en español (artículo directo del álbum o con desambiguación)
        for candidate in (f"{title} (álbum de {band})", f"{title} (álbum)", title):
            slug = requests.utils.quote(candidate.replace(" ", "_"))
            rw = requests.get(f"https://es.wikipedia.org/api/rest_v1/page/summary/{slug}", headers=headers, timeout=5)
            if rw.status_code == 200:
                wdata = rw.json()
                extract = (wdata.get("extract") or "").strip()
                norm_ext = _norm_match_text(extract)
                if len(extract) >= 70 and all(tok in norm_ext for tok in _norm_match_text(band).split() if len(tok) >= 3):
                    if any(w in norm_ext for w in ("álbum", "disco", "banda", "grupo", "lanzado", "publicado", "estudio", "metal", "rock")):
                        return _clean_short_extract(extract, 300)
    except Exception:
        pass

    try:
        # 2) MusicBrainz release-group para contexto discográfico básico
        q = f'releasegroup:"{title}" AND artist:"{band}"'
        rm = requests.get(
            "https://musicbrainz.org/ws/2/release-group/",
            params={"query": q, "fmt": "json", "limit": 3},
            headers=headers,
            timeout=6,
        )
        if rm.status_code == 200:
            rgs = (rm.json() or {}).get("release-groups") or []
            for rg in rgs:
                rg_title = _norm_match_text(rg.get("title") or "")
                artists = " ".join(_norm_match_text((ac.get("artist") or {}).get("name") or "") for ac in (rg.get("artist-credit") or []))
                if _norm_match_text(title) in rg_title and _norm_match_text(band) in artists:
                    first_date = (rg.get("first-release-date") or "")[:4]
                    primary_type = (rg.get("primary-type") or "Álbum").lower()
                    tipo = "EP" if primary_type == "ep" else ("sencillo" if primary_type == "single" else "álbum de estudio")
                    tags = [t.get("name") for t in (rg.get("tags") or []) if t.get("name")][:3]
                    if first_date and tags:
                        return _clean_short_extract(
                            f"{rg.get('title')} es un {tipo} de {band} publicado originalmente en {first_date}, dentro de la órbita {', '.join(tags)}.",
                            300,
                        )
    except Exception:
        pass
    return ""


def _query_wikipedia_rich(band, title):
    return _query_musicbrainz_editorial(band, title)


def _query_discogs_and_catalog(band, title, discogs_id=""):
    if discogs_id:
        try:
            r = requests.get(
                f"https://api.discogs.com/releases/{requests.utils.quote(str(discogs_id))}",
                headers=discogs_headers(),
                timeout=6,
            )
            if r.status_code == 200:
                d = r.json()
                raw_notes = (d.get("notes") or "").strip()
                if raw_notes and len(raw_notes) > 40:
                    cleaned = _clean_short_extract(raw_notes, 300)
                    tr = _translate_to_spanish(cleaned)
                    return _clean_short_extract(tr or cleaned, 300)
        except Exception:
            pass
    return ""

def _extract_ddm_paragraphs(raw_html):
    text_html = str(raw_html or "")
    # Si viene página completa, acotar al contenedor principal del artículo
    m_art = re.search(r'<div[^>]+class="[^"]*(?:entry-content|td-post-content|post-content)[^"]*"[^>]*>(.*?)</div>\s*(?:<footer|<div[^>]+class="[^"]*(?:td-post-source|sharedaddy|yarpp|comments))', text_html, flags=re.I | re.S)
    if m_art:
        text_html = m_art.group(1)

    paras = []
    for m in re.findall(r"<p[^>]*>(.*?)</p>", text_html, flags=re.I | re.S):
        p_clean = " ".join(re.sub(r"<[^>]+>", " ", m).split()).strip()
        p_clean = re.sub(r"\s+([,.;:!?])", r"\1", p_clean)
        p_clean = re.sub(r"^(?:amigos|saludos|hola)[^,.]{0,40}dioses del metal[,:.!\s]+", "", p_clean, flags=re.I).strip()
        if p_clean:
            p_clean = p_clean[0].upper() + p_clean[1:]
        if len(p_clean) < 55:
            continue
        if re.search(r"^(?:reseña|crítica|por)\s+de\b", p_clean, flags=re.I):
            continue
        if p_clean.startswith(("“", "«", "\"")) and len(p_clean) < 110:
            continue
        if any(bad in p_clean.lower() for bad in ("cookie", "suscríbete", "política de privacidad", "todos los derechos", "deja una respuesta", "comentario", "track list", "tracklist")):
            continue
        paras.append(p_clean)
    return " ".join(paras[:2]).strip()


def _query_dioses_del_metal(band, title):
    if not band or not title:
        return ""
    headers = {
        "User-Agent": "ArchivoVinilosSelfHosted/5.9 (+https://example.invalid)",
        "Accept": "application/json, text/html;q=0.9",
    }
    q_title = _norm_match_text(title)
    query_str = f"{band} {q_title}".strip()
    band_norm = _norm_match_text(band)
    band_tokens = [tok for tok in band_norm.split() if len(tok) >= 2]
    title_tokens = [tok for tok in q_title.split() if len(tok) >= 2]
    significant_tokens = [tok for tok in q_title.split() if len(tok) >= 4] or title_tokens

    def _has_word(word, text):
        return bool(re.search(r"(?<![a-z0-9áéíóúüñ])" + re.escape(word) + r"(?![a-z0-9áéíóúüñ])", text))

    def _matches(clean_title, post_link, body_text=""):
        haystack_norm = _norm_match_text(f"{clean_title} {post_link} {body_text}")
        has_band = bool(band_tokens) and all(_has_word(tok, haystack_norm) for tok in band_tokens)
        has_title_phrase = bool(q_title) and _has_word(q_title, haystack_norm)
        has_tokens = bool(significant_tokens) and all(_has_word(tok, haystack_norm) for tok in significant_tokens)
        return has_band and (has_title_phrase or has_tokens)

    try:
        time.sleep(0.8)
        rs = requests.get(
            "https://diosesdelmetal.org/wp-json/wp/v2/search",
            params={"search": query_str, "per_page": 5},
            headers=headers,
            timeout=7,
        )
        if rs.status_code == 200 and isinstance(rs.json(), list):
            for hit in rs.json():
                hit_title = html.unescape(str(hit.get("title") or ""))
                hit_url = hit.get("url") or ""
                if not hit_url or not _matches(hit_title, hit_url):
                    continue

                self_links = ((hit.get("_links") or {}).get("self") or [])
                api_post_url = self_links[0].get("href") if self_links and isinstance(self_links[0], dict) else ""
                if api_post_url:
                    time.sleep(0.7)
                    r_api = requests.get(api_post_url, headers=headers, timeout=7)
                    if r_api.status_code == 200:
                        pdata = r_api.json()
                        raw_content = html.unescape(((pdata.get("content") or {}).get("rendered") or ""))
                        body_text = _extract_ddm_paragraphs(raw_content)
                        if len(body_text) >= 55:
                            return _clean_short_extract(body_text, 260)

                time.sleep(0.7)
                rp = requests.get(hit_url, headers=headers, timeout=7)
                if rp.status_code == 200:
                    body_text = _extract_ddm_paragraphs(html.unescape(rp.text))
                    if len(body_text) >= 55:
                        return _clean_short_extract(body_text, 260)
    except Exception:
        pass

    return ""


def fetch_spanish_album_summary(band, title, discogs_id=""):
    band = (band or "").strip()
    title = (title or "").strip()
    if not band or not title:
        return ""

    res = _query_wikipedia_rich(band, title)
    if res:
        return res

    res = _query_discogs_and_catalog(band, title, discogs_id=discogs_id)
    if res:
        return res

    res = _query_dioses_del_metal(band, title)
    if res:
        return res

    return ""


def cleanup_unused_covers():
    used_files = set()
    for path in (DB_FILE, WISHLIST_FILE):
        for item in load_json_list(path):
            cover = (item.get("cover_url") or "").strip()
            if cover.startswith("/covers/"):
                used_files.add(os.path.basename(cover))
    try:
        for fname in os.listdir(COVERS_DIR):
            fpath = os.path.join(COVERS_DIR, fname)
            if os.path.isfile(fpath) and fname not in used_files:
                os.remove(fpath)
    except Exception:
        pass


def discogs_headers():
    headers = {
        "User-Agent": "ArchivoVinilosSelfHosted/2.3 (+https://example.invalid)"
    }
    if DISCOGS_TOKEN:
        headers["Authorization"] = f"Discogs token={DISCOGS_TOKEN}"
    return headers


def cache_remote_cover(cover_url):
    url = (cover_url or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        return url
    try:
        r = requests.get(url, headers=discogs_headers(), timeout=12)
        if r.status_code != 200 or not r.content:
            return url
        ctype = (r.headers.get("Content-Type") or "").lower()
        ext = "jpg"
        if "png" in ctype:
            ext = "png"
        elif "webp" in ctype:
            ext = "webp"
        elif "gif" in ctype:
            ext = "gif"
        filename = f"{uuid.uuid4().hex}.{ext}"
        with open(os.path.join(COVERS_DIR, filename), "wb") as f:
            f.write(r.content)
        return f"/covers/{filename}"
    except Exception:
        return url


@app.route("/")
def index():
    return render_template("index.html", shared_mode=False, share_token="")


@app.route("/compartir/<token>")
def shared_view(token):
    valid_token = get_or_create_share_token(regenerate=False)
    if token != valid_token:
        abort(404)
    return render_template("index.html", shared_mode=True, share_token=token)


@app.route("/api/share/token", methods=["GET", "POST"])
def manage_share_token():
    regen = request.method == "POST"
    token = get_or_create_share_token(regenerate=regen)
    return jsonify({"token": token, "path": f"/compartir/{token}"})



VALID_VINYL_STATUSES = ("EN CASA", "PEDIDO", "PREPARADO", "PRESTADO")


def _now_es_datetime():
    return datetime.now().strftime("%d/%m/%Y %H:%M")


def _format_es_date_str(val):
    s = str(val or "").strip()
    if not s:
        return ""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}:\d{2}))?", s)
    if m:
        base = f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
        return f"{base} {m.group(4)}" if m.group(4) else base
    return s


def normalize_vinyl_record(item):
    status = str(item.get("status") or "").strip().upper()
    loan = dict(item.get("loan") or {})
    is_loaned = bool(loan.get("is_loaned", False))
    requester = str(item.get("requester") or "").strip()
    status_at = str(item.get("status_updated_at") or "").strip()

    if status not in VALID_VINYL_STATUSES:
        status = "PRESTADO" if is_loaned else "EN CASA"

    if status == "PRESTADO":
        is_loaned = True
        if not str(loan.get("borrower") or "").strip() and requester:
            loan["borrower"] = requester
        if not str(loan.get("date") or "").strip():
            loan["date"] = datetime.now().strftime("%Y-%m-%d")
        if not status_at:
            status_at = _format_es_date_str(loan.get("date")) or _now_es_datetime()
    elif status in ("PEDIDO", "PREPARADO"):
        is_loaned = False
        loan["is_loaned"] = False
        if not status_at:
            status_at = _now_es_datetime()
    else:
        is_loaned = False
        loan["is_loaned"] = False
        requester = ""
        status_at = ""

    raw_rev = item.get("borrower_review") or {}
    rev_text = str(raw_rev.get("text") or "").strip()[:220]
    rev_author = str(raw_rev.get("author") or requester or loan.get("borrower") or "").strip()
    rev_at = str(raw_rev.get("updated_at") or "").strip()
    item["borrower_review"] = {
        "text": rev_text,
        "author": rev_author if rev_text else "",
        "updated_at": rev_at if rev_text else "",
    }

    fallback_dt = ""
    if status == "PRESTADO":
        fallback_dt = _format_es_date_str(loan.get("date"))
    if not status_at:
        status_at = fallback_dt or _format_es_date_str(item.get("created_at")) or _now_es_datetime()

    item["status"] = status
    item["requester"] = requester if status in ("PEDIDO", "PREPARADO", "PRESTADO") else ""
    item["status_updated_at"] = status_at
    item["loan"] = {
        "is_loaned": is_loaned,
        "borrower": str(loan.get("borrower") or "").strip() if is_loaned else "",
        "date": str(loan.get("date") or "").strip() if is_loaned else "",
        "lent_items": str(loan.get("lent_items") or "").strip() if is_loaned else "",
    }
    return item

@app.route("/api/public/<token>/vinyls", methods=["GET"])
def get_public_vinyls(token):
    valid_token = get_or_create_share_token(regenerate=False)
    if token != valid_token:
        return jsonify({"error": "Enlace no válido o revocado"}), 404
    vinyls = [normalize_vinyl_record(v) for v in load_json_list(DB_FILE)]
    sanitized = []
    for v in vinyls:
        loan = v.get("loan") or {}
        status = v.get("status", "EN CASA")
        requester = v.get("requester", "") if status in ("PEDIDO", "PREPARADO") else ""
        sanitized.append({
            "id": v.get("id", ""),
            "discogs_id": v.get("discogs_id", ""),
            "band": v.get("band", ""),
            "title": v.get("title", ""),
            "year": v.get("year", ""),
            "label": v.get("label", ""),
            "edition": v.get("edition", ""),
            "pressing_color": v.get("pressing_color", ""),
            "matrix_runout": v.get("matrix_runout", ""),
            "speed": v.get("speed", "33⅓ RPM"),
            "format": v.get("format", "LP"),
            "genre": v.get("genre", ""),
            "condition": v.get("condition", ""),
            "cover_url": v.get("cover_url", ""),
            "extras": v.get("extras", []),
            "extras_detail": v.get("extras_detail", ""),
            "notes": v.get("notes", ""),
            "status": status,
            "requester": requester if status in ("PEDIDO", "PREPARADO", "PRESTADO") else (loan.get("borrower", "") if loan.get("is_loaned") else ""),
            "status_updated_at": v.get("status_updated_at", ""),
            "borrower_review": v.get("borrower_review") or {"text": "", "author": "", "updated_at": ""},
            "loan": {
                "is_loaned": bool(loan.get("is_loaned", False)),
                "borrower": loan.get("borrower", "") if loan.get("is_loaned") else "",
                "date": loan.get("date", "") if loan.get("is_loaned") else "",
                "lent_items": loan.get("lent_items", "") if loan.get("is_loaned") else "",
            },
        })
    return jsonify(sanitized)


@app.route("/api/public/<token>/vinyls/<vinyl_id>/request", methods=["POST"])
def public_request_vinyl(token, vinyl_id):
    valid_token = get_or_create_share_token(regenerate=False)
    if token != valid_token:
        return jsonify({"error": "Enlace no válido o revocado"}), 404

    payload = request.json or {}
    action = str(payload.get("action") or "request").strip().lower()
    requester = str(payload.get("requester") or "Javi Zapata").strip() or "Javi Zapata"

    vinyls = [normalize_vinyl_record(v) for v in load_json_list(DB_FILE)]
    for idx, v in enumerate(vinyls):
        if v.get("id") == vinyl_id:
            status = v.get("status", "EN CASA")
            if action == "cancel":
                if status != "PEDIDO":
                    return jsonify({"error": "Solo se puede anular una petición en estado PEDIDO"}), 400
                v["status"] = "EN CASA"
                v["requester"] = ""
                v["status_updated_at"] = _now_es_datetime()
                v["loan"] = {"is_loaned": False, "borrower": "", "date": "", "lent_items": ""}
            else:
                if status != "EN CASA":
                    return jsonify({"error": f"El disco está en estado {status} y no admite petición"}), 400
                v["status"] = "PEDIDO"
                v["requester"] = requester
                v["status_updated_at"] = _now_es_datetime()
                v["loan"] = {"is_loaned": False, "borrower": "", "date": "", "lent_items": ""}
            vinyls[idx] = v
            save_json_list(DB_FILE, vinyls)
            return jsonify({"ok": True, "vinyl": v})

    return jsonify({"error": "Vinilo no encontrado"}), 404


@app.route("/api/public/<token>/vinyls/<vinyl_id>/review", methods=["POST", "DELETE"])
def public_vinyl_review(token, vinyl_id):
    valid_token = get_or_create_share_token(regenerate=False)
    if token != valid_token:
        return jsonify({"error": "Enlace no válido o revocado"}), 404

    vinyls = [normalize_vinyl_record(v) for v in load_json_list(DB_FILE)]
    for idx, v in enumerate(vinyls):
        if v.get("id") == vinyl_id:
            if request.method == "DELETE":
                v["borrower_review"] = {"text": "", "author": "", "updated_at": ""}
                vinyls[idx] = v
                save_json_list(DB_FILE, vinyls)
                return jsonify({"ok": True, "vinyl": v})

            if v.get("status") != "PRESTADO":
                return jsonify({"error": "Solo se puede dejar o editar reseña mientras el disco esté PRESTADO"}), 400

            payload = request.json or {}
            text = " ".join(str(payload.get("text") or "").split()).strip()
            if len(text) > 220:
                text = text[:220].rstrip()

            if not text:
                v["borrower_review"] = {"text": "", "author": "", "updated_at": ""}
            else:
                borrower_name = str(
                    payload.get("author")
                    or (v.get("loan") or {}).get("borrower")
                    or v.get("requester")
                    or "Javi Zapata"
                ).strip()
                v["borrower_review"] = {
                    "text": text,
                    "author": borrower_name,
                    "updated_at": _now_es_datetime(),
                }

            vinyls[idx] = v
            save_json_list(DB_FILE, vinyls)
            return jsonify({"ok": True, "vinyl": v})

    return jsonify({"error": "Vinilo no encontrado"}), 404


@app.route("/api/vinyls/<vinyl_id>/review", methods=["DELETE"])
def owner_delete_vinyl_review(vinyl_id):
    vinyls = [normalize_vinyl_record(v) for v in load_json_list(DB_FILE)]
    for idx, v in enumerate(vinyls):
        if v.get("id") == vinyl_id:
            v["borrower_review"] = {"text": "", "author": "", "updated_at": ""}
            vinyls[idx] = v
            save_json_list(DB_FILE, vinyls)
            return jsonify({"ok": True, "vinyl": v})
    return jsonify({"error": "No encontrado"}), 404


@app.route("/api/album-summary", methods=["GET"])
def api_album_summary():
    band = request.args.get("band", "").strip()
    title = request.args.get("title", "").strip()
    discogs_id = request.args.get("discogs_id", "").strip()
    summary = fetch_spanish_album_summary(band, title, discogs_id=discogs_id)
    return jsonify({"summary": summary})


@app.route("/manifest.json")
def manifest():
    return jsonify({
        "name": "Archivo de Vinilos",
        "short_name": "Vinilos",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f1115",
        "theme_color": "#181b22",
        "icons": [
            {
                "src": "/icon.svg",
                "sizes": "any",
                "type": "image/svg+xml"
            }
        ]
    })


@app.route("/icon.svg")
def icon_svg():
    svg = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
      <rect width="128" height="128" rx="28" fill="#181b22"/>
      <circle cx="64" cy="64" r="48" fill="#111318" stroke="#3c4354" stroke-width="4"/>
      <circle cx="64" cy="64" r="34" fill="none" stroke="#262b38" stroke-width="2"/>
      <circle cx="64" cy="64" r="22" fill="none" stroke="#262b38" stroke-width="2"/>
      <circle cx="64" cy="64" r="14" fill="#e11d48"/>
      <circle cx="64" cy="64" r="4" fill="#0f1115"/>
    </svg>'''
    return Response(svg, mimetype="image/svg+xml")


import base64
import mimetypes
import re
import unicodedata

MUSIC_ROOT = "/music"
AUDIO_EXTS = (".mp3", ".flac", ".ogg", ".m4a", ".opus", ".wav")

def _norm_str(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    s = re.sub(r"^the\s+", "", s.strip())
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s

def _mime_for_path(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    mapping = {
        ".mp3": "audio/mpeg",
        ".flac": "audio/flac",
        ".ogg": "audio/ogg",
        ".opus": "audio/opus",
        ".m4a": "audio/mp4",
        ".wav": "audio/wav",
    }
    return mapping.get(ext) or (mimetypes.guess_type(path)[0] or "application/octet-stream")

def _find_band_dirs(band: str) -> list[str]:
    if not os.path.isdir(MUSIC_ROOT):
        return []
    target = _norm_str(band)
    if not target:
        return []
    matches = []
    for entry in os.scandir(MUSIC_ROOT):
        if not entry.is_dir():
            continue
        norm_name = _norm_str(entry.name)
        if not norm_name:
            continue
        if norm_name == target or target in norm_name or norm_name in target:
            matches.append(entry.path)
    return sorted(matches)

def _collect_album_tracks(band: str, title: str) -> list[dict]:
    band_dirs = _find_band_dirs(band)
    if not band_dirs:
        return []
    norm_title = _norm_str(title)
    title_tokens = [t for t in norm_title.split() if len(t) > 1]

    candidates = []
    for bdir in band_dirs:
        for root, _, files in os.walk(bdir):
            audio_files = sorted(
                [f for f in files if f.lower().endswith(AUDIO_EXTS)],
                key=lambda x: x.lower(),
            )
            if not audio_files:
                continue
            rel_path = os.path.relpath(root, bdir)
            norm_rel = _norm_str(rel_path if rel_path != "." else "")
            score = 0
            if norm_title:
                if norm_rel == norm_title:
                    score += 100
                elif norm_title in norm_rel:
                    score += 70
                if title_tokens:
                    hits = sum(1 for tok in title_tokens if tok in norm_rel)
                    score += hits * 15
                # Comprobar también nombres de archivo si están directos bajo la carpeta de banda
                file_hits = sum(
                    1 for f in audio_files
                    if any(tok in _norm_str(f) for tok in title_tokens)
                )
                score += file_hits * 8
            candidates.append((score, root, rel_path, audio_files))

    if not candidates:
        return []

    candidates.sort(key=lambda x: x[0], reverse=True)
    chosen = []
    if norm_title and candidates[0][0] > 0:
        best_score = candidates[0][0]
        # Si hay varios discos que empatan o coinciden fuertemente, priorizar el mejor score
        for sc, root, rel_path, audio_files in candidates:
            if sc >= max(15, best_score - 10):
                for fname in audio_files:
                    full_p = os.path.join(root, fname)
                    token = base64.urlsafe_b64encode(full_p.encode("utf-8")).decode("ascii")
                    folder_label = "" if rel_path == "." else rel_path
                    chosen.append({
                        "token": token,
                        "filename": fname,
                        "title": os.path.splitext(fname)[0],
                        "album_folder": folder_label,
                    })
        if chosen:
            return chosen

    # Fallback: tomar pistas de las carpetas encontradas para esa banda
    for _, root, rel_path, audio_files in candidates[:3]:
        for fname in audio_files:
            full_p = os.path.join(root, fname)
            token = base64.urlsafe_b64encode(full_p.encode("utf-8")).decode("ascii")
            folder_label = "" if rel_path == "." else rel_path
            chosen.append({
                "token": token,
                "filename": fname,
                "title": os.path.splitext(fname)[0],
                "album_folder": folder_label,
            })
    return chosen

@app.route("/api/sample-tracks", methods=["GET"])
def api_sample_tracks():
    band = request.args.get("band", "").strip()
    title = request.args.get("title", "").strip()
    tracks = _collect_album_tracks(band, title)
    return jsonify({"band": band, "title": title, "tracks": tracks})

@app.route("/api/sample-stream/<token>", methods=["GET"])
def api_sample_stream(token):
    try:
        padded = token + "=" * ((4 - len(token) % 4) % 4)
        full_path = base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8")
    except Exception:
        return jsonify({"error": "Token inválido"}), 400

    real_music_root = os.path.realpath(MUSIC_ROOT)
    real_target = os.path.realpath(full_path)
    if not real_target.startswith(real_music_root + os.sep):
        return jsonify({"error": "Acceso denegado"}), 403
    if not os.path.isfile(real_target) or not real_target.lower().endswith(AUDIO_EXTS):
        return jsonify({"error": "Archivo de audio no encontrado"}), 404

    file_size = os.path.getsize(real_target)
    mime = _mime_for_path(real_target)
    range_header = request.headers.get("Range")

    if range_header:
        m = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if m:
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else file_size - 1
            start = max(0, min(start, file_size - 1))
            end = max(start, min(end, file_size - 1))
            length = end - start + 1
            with open(real_target, "rb") as f:
                f.seek(start)
                chunk = f.read(length)
            resp = Response(chunk, status=206, mimetype=mime)
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            resp.headers["Accept-Ranges"] = "bytes"
            resp.headers["Content-Length"] = str(length)
            return resp

    resp = send_file(real_target, mimetype=mime, conditional=True)
    resp.headers["Accept-Ranges"] = "bytes"
    return resp

THUMBS_DIR = os.path.join(DATA_DIR if "DATA_DIR" in globals() else "/app/data", "thumbs")
COVERS_DIR = os.path.join(DATA_DIR if "DATA_DIR" in globals() else "/app/data", "covers")

@app.route("/thumbs/<path:filename>")
def serve_thumb(filename):
    os.makedirs(THUMBS_DIR, exist_ok=True)
    real_covers = os.path.realpath(COVERS_DIR)
    real_thumbs = os.path.realpath(THUMBS_DIR)
    src_path = os.path.realpath(os.path.join(real_covers, filename))
    if not src_path.startswith(real_covers + os.sep) or not os.path.isfile(src_path):
        return jsonify({"error": "No encontrado"}), 404

    rel_name = os.path.relpath(src_path, real_covers)
    base_no_ext = os.path.splitext(rel_name)[0]
    thumb_path = os.path.realpath(os.path.join(real_thumbs, base_no_ext + ".jpg"))
    if not thumb_path.startswith(real_thumbs + os.sep):
        return jsonify({"error": "Ruta no válida"}), 403

    try:
        os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
        if not os.path.isfile(thumb_path) or os.path.getmtime(thumb_path) < os.path.getmtime(src_path):
            from PIL import Image
            with Image.open(src_path) as im:
                im = im.convert("RGB")
                max_w = 560
                if im.width > max_w:
                    ratio = max_w / float(im.width)
                    new_h = max(1, int(round(im.height * ratio)))
                    im = im.resize((max_w, new_h), Image.Resampling.LANCZOS)
                im.save(thumb_path, format="JPEG", quality=78, optimize=True)
        resp = send_file(thumb_path, mimetype="image/jpeg", conditional=True)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp
    except Exception:
        resp = send_file(src_path, conditional=True)
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp

@app.route("/covers/<path:filename>")
def serve_cover(filename):
    return send_from_directory(COVERS_DIR, filename)


@app.route("/api/discogs/search", methods=["GET"])
def discogs_search():
    barcode = request.args.get("barcode", "").strip()
    q = request.args.get("q", "").strip()
    band = request.args.get("band", "").strip()
    title = request.args.get("title", "").strip()

    params = {"type": "release", "format": "Vinyl", "per_page": 25, "page": 1}
    if barcode:
        params["barcode"] = barcode
    elif q:
        params["q"] = q
    else:
        if band:
            params["artist"] = band
        if title:
            params["release_title"] = title

    if len(params) <= 2:
        return jsonify({"error": "Indica un código de barras, búsqueda o banda/título"}), 400

    try:
        r = requests.get(
            "https://api.discogs.com/database/search",
            params=params,
            headers=discogs_headers(),
            timeout=12,
        )
        if r.status_code != 200:
            return jsonify({"error": f"Discogs respondió con código {r.status_code}"}), r.status_code

        payload = r.json()
        results = []
        for item in payload.get("results", []):
            raw_title = item.get("title", "")
            parsed_band = ""
            parsed_title = raw_title
            if " - " in raw_title:
                parts = raw_title.split(" - ", 1)
                parsed_band = parts[0].strip()
                parsed_title = parts[1].strip()

            fmts = item.get("format") or []
            fmt_join = " ".join(str(x) for x in fmts).lower()
            is_vinyl = any(k in fmt_join for k in ("vinyl", "vinilo", "lp", '12"', '10"', '7"', "flexi-disc", "lathe cut"))
            is_non_vinyl = any(k in fmt_join for k in ("cd", "cdr", "cassette", "dvd", "blu-ray", "sacd", "file", "mp3", "flac", "wav"))
            if not is_vinyl or is_non_vinyl:
                continue
            mapped_format = "LP"
            if "box set" in fmt_join:
                mapped_format = "Box Set"
            elif "picture disc" in fmt_join:
                mapped_format = "Picture Disc"
            elif "gatefold" in fmt_join:
                mapped_format = "Gatefold"
            elif "2xlp" in fmt_join or "2x12" in fmt_join or ("lp" in fmt_join and "2" in fmts):
                mapped_format = "2xLP"
            elif '7"' in fmt_join:
                mapped_format = '7"'
            elif '12"' in fmt_join and "lp" not in fmt_join:
                mapped_format = '12"'

            labels = item.get("label") or []
            label_name = labels[0] if labels else ""
            country = item.get("country", "")
            catno = item.get("catno", "")
            edition_parts = [p for p in [country, catno, ", ".join(fmts)] if p]

            styles = item.get("style") or []
            genres = item.get("genre") or []
            genre_str = ", ".join(styles[:2]) if styles else ", ".join(genres[:2])
            year_str = str(item.get("year") or "")
            edition_str = " · ".join(edition_parts)

            results.append({
                "discogs_id": str(item.get("id") or ""),
                "band": parsed_band,
                "title": parsed_title,
                "year": year_str,
                "label": label_name,
                "edition": edition_str,
                "format": mapped_format,
                "genre": genre_str,
                "cover_url": item.get("cover_image") or item.get("thumb") or "",
            })

        return jsonify({"results": results})
    except requests.RequestException as e:
        return jsonify({"error": f"Error de conexión con Discogs: {e}"}), 502


# --- COLECCIÓN ---

@app.route("/api/vinyls", methods=["GET"])
def get_vinyls():
    return jsonify([normalize_vinyl_record(v) for v in load_json_list(DB_FILE)])


@app.route("/api/vinyls", methods=["POST"])
def create_vinyl():
    vinyls = load_json_list(DB_FILE)
    data = request.json or {}
    cached_cover = cache_remote_cover(data.get("cover_url", ""))
    band = data.get("band", "").strip()
    title = data.get("title", "").strip()
    notes = data.get("notes", "").strip()
    if not notes:
        notes = fetch_spanish_album_summary(band, title, discogs_id=str(data.get("discogs_id", "")).strip())

    new_item = {
        "id": str(uuid.uuid4()),
        "discogs_id": str(data.get("discogs_id", "")).strip(),
        "band": band,
        "title": title,
        "year": str(data.get("year", "")).strip(),
        "label": data.get("label", "").strip(),
        "edition": data.get("edition", "").strip(),
        "pressing_color": data.get("pressing_color", "").strip(),
        "matrix_runout": data.get("matrix_runout", "").strip(),
        "speed": data.get("speed", "33⅓ RPM").strip(),
        "format": data.get("format", "LP").strip(),
        "genre": data.get("genre", "").strip(),
        "condition": data.get("condition", "NM (Near Mint)").strip(),
        "cover_url": cached_cover,
        "extras": data.get("extras", []),
        "extras_detail": data.get("extras_detail", "").strip(),
        "notes": notes,
        "status": str(data.get("status") or ("PRESTADO" if data.get("loan", {}).get("is_loaned") else "EN CASA")).strip().upper(),
        "requester": str(data.get("requester") or data.get("loan", {}).get("borrower", "")).strip(),
        "loan": {
            "is_loaned": bool(data.get("loan", {}).get("is_loaned", False)),
            "borrower": data.get("loan", {}).get("borrower", "").strip(),
            "date": data.get("loan", {}).get("date", "").strip(),
            "lent_items": data.get("loan", {}).get("lent_items", "").strip(),
        },
        "loan_history": data.get("loan_history", []),
        "created_at": datetime.now().isoformat(),
    }
    new_item = normalize_vinyl_record(new_item)
    vinyls.insert(0, new_item)
    save_json_list(DB_FILE, vinyls)
    cleanup_unused_covers()
    return jsonify(new_item), 201


@app.route("/api/vinyls/<vinyl_id>", methods=["PUT"])
def update_vinyl(vinyl_id):
    vinyls = load_json_list(DB_FILE)
    data = request.json or {}
    for idx, item in enumerate(vinyls):
        if item["id"] == vinyl_id:
            prev_loan = item.get("loan", {})
            new_loan = data.get("loan", {})
            history = item.get("loan_history", [])

            if prev_loan.get("is_loaned") and not new_loan.get("is_loaned"):
                history.insert(0, {
                    "borrower": prev_loan.get("borrower", ""),
                    "date_out": prev_loan.get("date", ""),
                    "date_in": datetime.now().strftime("%Y-%m-%d"),
                    "lent_items": prev_loan.get("lent_items", ""),
                })

            raw_cover = data.get("cover_url", item.get("cover_url", "")).strip()
            cached_cover = cache_remote_cover(raw_cover)

            band = data.get("band", item["band"]).strip()
            title = data.get("title", item["title"]).strip()
            notes = data.get("notes", item.get("notes", "")).strip()
            if not notes:
                notes = fetch_spanish_album_summary(band, title, discogs_id=str(data.get("discogs_id", "")).strip())

            requested_status = str(data.get("status") or "").strip().upper()
            if requested_status not in VALID_VINYL_STATUSES:
                requested_status = "PRESTADO" if bool(new_loan.get("is_loaned", False)) else str(item.get("status") or "EN CASA").strip().upper()
                if requested_status not in VALID_VINYL_STATUSES:
                    requested_status = "EN CASA"

            requester_val = str(data.get("requester") if "requester" in data else item.get("requester", "")).strip()
            borrower_val = str(new_loan.get("borrower") or requester_val or item.get("requester", "")).strip()

            if requested_status == "PRESTADO":
                loan_obj = {
                    "is_loaned": True,
                    "borrower": borrower_val,
                    "date": str(new_loan.get("date") or prev_loan.get("date") or datetime.now().strftime("%Y-%m-%d")).strip(),
                    "lent_items": str(new_loan.get("lent_items") or prev_loan.get("lent_items") or "").strip(),
                }
                requester_final = borrower_val
            else:
                loan_obj = {
                    "is_loaned": False,
                    "borrower": "",
                    "date": "",
                    "lent_items": "",
                }
                requester_final = "" if requested_status == "EN CASA" else (requester_val or borrower_val)

            prev_status = str(item.get("status") or ("PRESTADO" if prev_loan.get("is_loaned") else "EN CASA")).strip().upper()
            prev_status_at = str(item.get("status_updated_at") or "").strip()
            if requested_status != prev_status or not prev_status_at:
                next_status_at = _now_es_datetime()
            else:
                next_status_at = prev_status_at

            item.update({
                "discogs_id": str(data.get("discogs_id", item.get("discogs_id", ""))).strip(),
                "band": band,
                "title": title,
                "year": str(data.get("year", item.get("year", ""))).strip(),
                "label": data.get("label", item.get("label", "")).strip(),
                "edition": data.get("edition", item.get("edition", "")).strip(),
                "pressing_color": data.get("pressing_color", item.get("pressing_color", "")).strip(),
                "matrix_runout": data.get("matrix_runout", item.get("matrix_runout", "")).strip(),
                "speed": data.get("speed", item.get("speed", "33⅓ RPM")).strip(),
                "format": data.get("format", item.get("format", "LP")).strip(),
                "genre": data.get("genre", item.get("genre", "")).strip(),
                "condition": data.get("condition", item.get("condition", "NM (Near Mint)")).strip(),
                "cover_url": cached_cover,
                "extras": data.get("extras", item.get("extras", [])),
                "extras_detail": data.get("extras_detail", item.get("extras_detail", "")).strip(),
                "notes": notes,
                "status": requested_status,
                "requester": requester_final,
                "status_updated_at": next_status_at,
                "borrower_review": item.get("borrower_review") or {"text": "", "author": "", "updated_at": ""},
                "loan": loan_obj,
                "loan_history": history,
            })
            vinyls[idx] = normalize_vinyl_record(item)
            save_json_list(DB_FILE, vinyls)
            cleanup_unused_covers()
            return jsonify(item)
    return jsonify({"error": "No encontrado"}), 404


@app.route("/api/vinyls/<vinyl_id>", methods=["DELETE"])
def delete_vinyl(vinyl_id):
    vinyls = load_json_list(DB_FILE)
    new_list = [v for v in vinyls if v["id"] != vinyl_id]
    if len(new_list) == len(vinyls):
        return jsonify({"error": "No encontrado"}), 404
    save_json_list(DB_FILE, new_list)
    cleanup_unused_covers()
    return jsonify({"ok": True})


@app.route("/api/stats", methods=["GET"])
def get_stats():
    vinyls = load_json_list(DB_FILE)
    by_label = Counter()
    by_format = Counter()
    loaned = 0

    for v in vinyls:
        lbl = (v.get("label") or "").strip() or "Sin sello especificado"
        fmt = (v.get("format") or "").strip() or "LP"
        by_label[lbl] += 1
        by_format[fmt] += 1
        if v.get("loan", {}).get("is_loaned"):
            loaned += 1

    return jsonify({
        "total": len(vinyls),
        "in_shelf": len(vinyls) - loaned,
        "loaned": loaned,
        "unique_labels": len([k for k in by_label if k != "Sin sello especificado"]),
        "by_label": [{"label": k, "count": c} for k, c in by_label.most_common()],
        "by_format": [{"format": k, "count": c} for k, c in by_format.most_common()],
    })


# --- LISTA DE DESEOS ---

@app.route("/api/wishlist", methods=["GET"])
def get_wishlist():
    return jsonify(load_json_list(WISHLIST_FILE))


@app.route("/api/wishlist", methods=["POST"])
def add_wishlist():
    items = load_json_list(WISHLIST_FILE)
    data = request.json or {}
    cached_cover = cache_remote_cover(data.get("cover_url", ""))
    band = data.get("band", "").strip()
    title = data.get("title", "").strip()
    notes = data.get("notes", "").strip()
    if not notes:
        notes = fetch_spanish_album_summary(band, title, discogs_id=str(data.get("discogs_id", "")).strip())

    entry = {
        "id": str(uuid.uuid4()),
        "discogs_id": str(data.get("discogs_id", "")).strip(),
        "band": band,
        "title": title,
        "year": str(data.get("year", "")).strip(),
        "label": data.get("label", "").strip(),
        "edition": data.get("edition", "").strip(),
        "format": data.get("format", "LP").strip(),
        "genre": data.get("genre", "").strip(),
        "cover_url": cached_cover,
        "priority": data.get("priority", "Baja").strip(),
        "target_price": data.get("target_price", "").strip(),
        "notes": notes,
        "created_at": datetime.now().isoformat(),
    }
    items.insert(0, entry)
    save_json_list(WISHLIST_FILE, items)
    cleanup_unused_covers()
    return jsonify(entry), 201


@app.route("/api/wishlist/<item_id>", methods=["PUT"])
def update_wishlist(item_id):
    items = load_json_list(WISHLIST_FILE)
    data = request.json or {}
    for idx, item in enumerate(items):
        if item["id"] == item_id:
            raw_cover = data.get("cover_url", item.get("cover_url", "")).strip()
            cached_cover = cache_remote_cover(raw_cover)
            band = data.get("band", item["band"]).strip()
            title = data.get("title", item["title"]).strip()
            notes = data.get("notes", item.get("notes", "")).strip()
            if not notes:
                notes = fetch_spanish_album_summary(band, title, discogs_id=str(data.get("discogs_id", "")).strip())

            item.update({
                "discogs_id": str(data.get("discogs_id", item.get("discogs_id", ""))).strip(),
                "band": band,
                "title": title,
                "year": str(data.get("year", item.get("year", ""))).strip(),
                "label": data.get("label", item.get("label", "")).strip(),
                "edition": data.get("edition", item.get("edition", "")).strip(),
                "format": data.get("format", item.get("format", "LP")).strip(),
                "genre": data.get("genre", item.get("genre", "")).strip(),
                "cover_url": cached_cover,
                "priority": data.get("priority", item.get("priority", "Baja")).strip(),
                "target_price": data.get("target_price", item.get("target_price", "")).strip(),
                "notes": notes,
            })
            items[idx] = item
            save_json_list(WISHLIST_FILE, items)
            cleanup_unused_covers()
            return jsonify(item)
    return jsonify({"error": "No encontrado"}), 404


@app.route("/api/wishlist/<item_id>", methods=["DELETE"])
def delete_wishlist(item_id):
    items = load_json_list(WISHLIST_FILE)
    new_list = [i for i in items if i["id"] != item_id]
    if len(new_list) == len(items):
        return jsonify({"error": "No encontrado"}), 404
    save_json_list(WISHLIST_FILE, new_list)
    cleanup_unused_covers()
    return jsonify({"ok": True})


@app.route("/api/wishlist/<item_id>/move-to-collection", methods=["POST"])
def move_wishlist_to_collection(item_id):
    items = load_json_list(WISHLIST_FILE)
    target = next((i for i in items if i["id"] == item_id), None)
    if not target:
        return jsonify({"error": "No encontrado"}), 404

    vinyls = load_json_list(DB_FILE)
    notes = target.get("notes", "").strip()
    if not notes:
        notes = fetch_spanish_album_summary(target.get("band", ""), target.get("title", ""))

    new_vinyl = {
        "id": str(uuid.uuid4()),
        "discogs_id": target.get("discogs_id", ""),
        "band": target.get("band", ""),
        "title": target.get("title", ""),
        "year": target.get("year", ""),
        "label": target.get("label", ""),
        "edition": target.get("edition", ""),
        "pressing_color": "",
        "matrix_runout": "",
        "speed": "33⅓ RPM",
        "format": target.get("format", "LP"),
        "genre": target.get("genre", ""),
        "condition": "NM (Near Mint)",
        "cover_url": target.get("cover_url", ""),
        "extras": [],
        "extras_detail": "",
        "notes": notes,
        "loan": {"is_loaned": False, "borrower": "", "date": "", "lent_items": ""},
        "loan_history": [],
        "created_at": datetime.now().isoformat(),
    }
    vinyls.insert(0, new_vinyl)
    save_json_list(DB_FILE, vinyls)

    remaining = [i for i in items if i["id"] != item_id]
    save_json_list(WISHLIST_FILE, remaining)
    return jsonify({"ok": True, "vinyl": new_vinyl})


# --- SUBIDA Y EXPORTACIÓN/IMPORTACIÓN ---

@app.route("/api/upload-cover", methods=["POST"])
def upload_cover():
    if "file" not in request.files:
        return jsonify({"error": "Sin archivo"}), 400
    file = request.files["file"]
    if file.filename == "" or not allowed_file(file.filename):
        return jsonify({"error": "Formato no válido"}), 400
    ext = file.filename.rsplit(".", 1)[1].lower()
    filename = f"{uuid.uuid4().hex}.{ext}"
    file.save(os.path.join(COVERS_DIR, filename))
    return jsonify({"url": f"/covers/{filename}"})


@app.route("/api/export/json", methods=["GET"])
def export_json():
    vinyls = load_json_list(DB_FILE)
    payload = json.dumps(vinyls, ensure_ascii=False, indent=2)
    return Response(
        payload,
        mimetype="application/json",
        headers={"Content-Disposition": "attachment;filename=catalogo_vinilos.json"},
    )


@app.route("/api/export/csv", methods=["GET"])
def export_csv():
    vinyls = load_json_list(DB_FILE)
    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow([
        "Banda", "Título", "Año", "Sello", "Edición/País", "Color/Gramaje", "Matriz/Runout",
        "Velocidad", "Formato", "Género", "Estado", "Extras incluidos", "Detalle extras",
        "Prestado", "Prestado a", "Fecha préstamo", "Qué se prestó", "Discogs ID", "Descripción / Notas"
    ])
    for v in vinyls:
        loan = v.get("loan", {})
        writer.writerow([
            v.get("band", ""),
            v.get("title", ""),
            v.get("year", ""),
            v.get("label", ""),
            v.get("edition", ""),
            v.get("pressing_color", ""),
            v.get("matrix_runout", ""),
            v.get("speed", "33⅓ RPM"),
            v.get("format", ""),
            v.get("genre", ""),
            v.get("condition", ""),
            ", ".join(v.get("extras", [])),
            v.get("extras_detail", ""),
            "Sí" if loan.get("is_loaned") else "No",
            loan.get("borrower", ""),
            loan.get("date", ""),
            loan.get("lent_items", ""),
            v.get("discogs_id", ""),
            v.get("notes", ""),
        ])
    return Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment;filename=catalogo_vinilos.csv"},
    )


@app.route("/api/import/json", methods=["POST"])
def import_json():
    data = request.json
    if not isinstance(data, list):
        return jsonify({"error": "El JSON debe ser una lista de vinilos"}), 400
    save_json_list(DB_FILE, data)
    cleanup_unused_covers()
    return jsonify({"ok": True, "count": len(data)})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
