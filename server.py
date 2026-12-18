"""Servidor de Lomas Turbo FC: consulta los datos de Clubes Pro de EA y sirve la página.

Uso:  python server.py     y abrir  http://localhost:8000
Solo usa la librería estándar de Python (3.9 o más nueva). No hay que instalar nada.
"""
import base64
import json
import signal
import os
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CLUB_NAME = os.environ.get("CLUB_NAME", "Lomas Turbo FC")
PLATFORM = os.environ.get("PLATFORM", "common-gen5")  # PS5 / Xbox Series / PC
CLUB_ID = os.environ.get("CLUB_ID", "384860")  # ID de Lomas Turbo FC (evita la búsqueda)
PORT = int(os.environ.get("PORT", "8000"))
CACHE_SECONDS = int(os.environ.get("CACHE_SECONDS", "120"))

BASE = "https://proclubs.ea.com/api/fc/"
# EA usa Akamai: solo deja pasar pedidos que parezcan venir de su propia web.
# "sec-fetch-site: same-origin" es el encabezado clave.
HEADERS = {
    "accept": "application/json",
    "accept-language": "en-US,en;q=0.9",
    "sec-ch-ua": '"Google Chrome";v="141", "Not?A_Brand";v="8", "Chromium";v="141"',
    "sec-fetch-site": "same-origin",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
    ),
}

# endpoint -> nombre del parámetro que lleva el ID del club
ENDPOINTS = {
    "clubs/info": "clubIds",
    "clubs/overallStats": "clubIds",
    "clubs/matches": "clubIds",
    "members/stats": "clubId",
    "members/career/stats": "clubId",
}

_cache = {}
_lock = threading.Lock()
_club = {"id": CLUB_ID, "name": CLUB_NAME}


HIST = Path(os.environ.get("DATA_DIR", str(Path(__file__).parent))) / "history.json"  # DATA_DIR: carpeta con disco persistente (hosting)
_hlock = threading.Lock()

# ---- Copia del historial en GitHub (rama "datos") para que no se pierda cuando el hosting reinicia ----
GH_TOKEN = os.environ.get("GH_TOKEN", "")
GH_REPO = os.environ.get("GH_REPO", "")  # ej: usuario/lomas-turbo
GH_BRANCH = os.environ.get("GH_BRANCH", "datos")
_gh = {"sha": None, "dirty": False}


def gh(method, path, body=None, raw=False):
    req = urllib.request.Request(
        "https://api.github.com/repos/" + GH_REPO + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "Authorization": "Bearer " + GH_TOKEN,
            "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
            "User-Agent": "lomas-turbo",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    return data if raw else json.loads(data or b"{}")


def gh_branch():
    try:
        gh("GET", f"/git/ref/heads/{GH_BRANCH}")
        return
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    main = gh("GET", "/git/ref/heads/main")["object"]["sha"]
    gh("POST", "/git/refs", {"ref": f"refs/heads/{GH_BRANCH}", "sha": main})


def gh_pull():
    """Al arrancar: trae el historial guardado en GitHub y lo une con el local."""
    gh_branch()
    try:
        meta = gh("GET", f"/contents/history.json?ref={GH_BRANCH}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return
        raise
    _gh["sha"] = meta.get("sha")
    remote = json.loads(gh("GET", f"/contents/history.json?ref={GH_BRANCH}", raw=True).decode("utf-8") or "{}")
    with _hlock:
        try:
            local = json.loads(HIST.read_text(encoding="utf-8")) if HIST.exists() else {}
        except Exception:
            local = {}
        remote.update(local)
        HIST.write_text(json.dumps(remote, ensure_ascii=False), encoding="utf-8")


def gh_push():
    with _hlock:
        if not _gh["dirty"] or not HIST.exists():
            return
        content = HIST.read_bytes()
        _gh["dirty"] = False
    body = {"message": "Actualizar historial", "branch": GH_BRANCH, "content": base64.b64encode(content).decode()}
    for _ in range(2):
        if _gh["sha"]:
            body["sha"] = _gh["sha"]
        try:
            _gh["sha"] = gh("PUT", "/contents/history.json", body)["content"]["sha"]
            return
        except urllib.error.HTTPError as e:
            if e.code in (409, 422):  # el archivo cambió: pedir el sha actual y reintentar
                try:
                    _gh["sha"] = gh("GET", f"/contents/history.json?ref={GH_BRANCH}").get("sha")
                except Exception:
                    _gh["sha"] = None
                continue
            break
        except Exception:
            break
    _gh["dirty"] = True


def gh_sync():
    while True:
        time.sleep(600)  # sube los cambios cada 10 minutos
        try:
            gh_push()
        except Exception:
            _gh["dirty"] = True


def save_history(mtype, matches):
    """Guarda cada partido que EA devuelve, para no perder los que pasan de los últimos 10."""
    if not isinstance(matches, list) or not matches:
        return
    with _hlock:
        try:
            data = json.loads(HIST.read_text(encoding="utf-8")) if HIST.exists() else {}
        except Exception:
            data = {}
        for m in matches:
            mid = str(m.get("matchId") or m.get("timestamp"))
            data[mid] = {"type": mtype, "m": m}
        HIST.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        _gh["dirty"] = True


def poller():
    while True:
        for mt in ("leagueMatch", "friendlyMatch", "playoffMatch"):
            try:
                save_history(mt, club_call("clubs/matches", {"matchType": mt, "maxResultCount": 10}))
            except Exception:
                pass
        time.sleep(300)


class EAError(Exception):
    pass


def ea_get(endpoint, params):
    """GET a EA con cache corto para no abusar de su servidor."""
    url = BASE + endpoint + "?" + urllib.parse.urlencode(params)
    now = time.time()
    with _lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data is None:
                data = []
    except urllib.error.HTTPError as e:
        raise EAError(f"EA respondió {e.code} en {endpoint}")
    except Exception as e:  # red caída, timeout, JSON inválido
        raise EAError(f"No se pudo consultar a EA ({endpoint}): {e}")
    with _lock:
        _cache[url] = (now, data)
    return data


def _items(data):
    """La búsqueda puede devolver una lista o un objeto con una lista adentro."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list):
                return v
        return list(data.values())
    return []


def find_club():
    if _club["id"]:
        return _club
    data = ea_get(
        "allTimeLeaderboard/search",
        {"platform": PLATFORM, "clubName": CLUB_NAME},
    )
    found = []
    for it in _items(data):
        if not isinstance(it, dict):
            continue
        info = it.get("clubInfo") if isinstance(it.get("clubInfo"), dict) else it
        cid = it.get("clubId") or info.get("clubId")
        name = info.get("name") or it.get("name") or ""
        if cid:
            found.append((str(cid), name))
    if not found:
        raise EAError(
            f'No encontré el club "{CLUB_NAME}" en {PLATFORM}. '
            "Revisá el nombre o probá con /api/raw?endpoint=search para ver qué devuelve EA."
        )
    exact = [f for f in found if f[1].strip().lower() == CLUB_NAME.strip().lower()]
    cid, name = (exact or found)[0]
    _club["id"], _club["name"] = cid, name or CLUB_NAME
    return _club


def club_call(endpoint, extra=None):
    club = find_club()
    params = {"platform": PLATFORM, ENDPOINTS[endpoint]: club["id"]}
    params.update(extra or {})
    return ea_get(endpoint, params)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(parsed.query)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                html = (Path(__file__).parent / "index.html").read_bytes()
                return self._send(200, html, "text/html; charset=utf-8")
            if path == "/api/datos":  # dorsales y museo, editables en datos.json
                return self._send(200, (Path(__file__).parent / "datos.json").read_bytes())
            if path in ("/logo.png", "/logo.jpg"):
                f = Path(__file__).parent / path.lstrip("/")
                return self._send(200, f.read_bytes(), "image/png" if path.endswith("png") else "image/jpeg")
            if path == "/api/club":
                club = find_club()
                return self._json(
                    {
                        "clubId": club["id"],
                        "name": club["name"],
                        "info": club_call("clubs/info"),
                        "overall": club_call("clubs/overallStats"),
                    }
                )
            if path == "/api/members":
                return self._json(club_call("members/stats"))
            if path == "/api/career":
                return self._json(club_call("members/career/stats"))
            if path == "/api/matches":
                mtype = q.get("type", ["leagueMatch"])[0]
                if mtype not in ("leagueMatch", "friendlyMatch", "playoffMatch"):
                    return self._json({"error": "tipo de partido inválido"}, 400)
                data = club_call("clubs/matches", {"matchType": mtype, "maxResultCount": 10})
                save_history(mtype, data)
                return self._json(data)
            if path == "/api/history":
                with _hlock:
                    raw = json.loads(HIST.read_text(encoding="utf-8")) if HIST.exists() else {}
                return self._json(list(raw.values()))
            if path == "/api/lva":  # partidos de la Liga Virtual Argentina cargados a mano
                return self._send(200, (Path(__file__).parent / "lva.json").read_bytes())
            if path == "/api/raw":  # para depurar: ver lo que devuelve EA tal cual
                ep = q.get("endpoint", [""])[0]
                if ep == "search":
                    return self._json(
                        ea_get(
                            "allTimeLeaderboard/search",
                            {"platform": PLATFORM, "clubName": CLUB_NAME},
                        )
                    )
                if ep not in ENDPOINTS:
                    return self._json({"error": "endpoint no permitido", "validos": list(ENDPOINTS) + ["search"]}, 400)
                extra = {"matchType": "leagueMatch", "maxResultCount": 10} if ep == "clubs/matches" else None
                return self._json(club_call(ep, extra))
            return self._json({"error": "no encontrado"}, 404)
        except EAError as e:
            return self._json({"error": str(e)}, 502)
        except Exception as e:
            return self._json({"error": f"error interno: {e}"}, 500)


if __name__ == "__main__":
    print(f"Lomas Turbo FC -> http://localhost:{PORT}  (club: {CLUB_NAME}, plataforma: {PLATFORM})")
    if GH_TOKEN and GH_REPO:
        try:
            gh_pull()
            print("Historial restaurado desde GitHub")
        except Exception as e:
            print("No se pudo restaurar el historial desde GitHub:", e)
        threading.Thread(target=gh_sync, daemon=True).start()

        def _bye(*a):  # el hosting avisa antes de apagar: subir lo pendiente
            try:
                gh_push()
            finally:
                os._exit(0)

        signal.signal(signal.SIGTERM, _bye)
    threading.Thread(target=poller, daemon=True).start()  # guarda partidos cada 5 min
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
