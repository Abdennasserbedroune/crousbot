#!/usr/bin/env python3
"""CROUS Île-de-France -> Telegram.

- Cherche TOUTES les annonces CROUS dans la zone Île-de-France (recherche géographique
  + pagination). Avant, la recherche portait sur toute la France et s'arrêtait aux
  200 premières annonces : la plupart des logements IdF n'étaient jamais vus.
- Alerte immédiate (avec son) pour chaque nouveau logement + rappels jusqu'à "✅ Vu".
- Un seul type de boutons de contrôle : le clavier permanent en bas du chat.
- Tourne en continu : la vérification CROUS tourne dans son propre thread, Telegram
  dans le thread principal (comme le bot Geev).
"""
import html
import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

TOOL_ID = int(os.environ.get("CROUS_TOOL_ID", "48"))
POLL_INTERVAL = max(5, int(os.environ.get("CROUS_POLL_INTERVAL", "10")))
MAX_RUNTIME = int(os.environ.get("MAX_RUNTIME", "0") or 0)  # secondes, 0 = infini
TG_TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"].strip()
STATE_FILE = Path(os.environ.get("STATE_FILE", "state/seen.json"))
# Rappels sonores après une alerte, jusqu'à ce que tu appuies sur "✅ Vu".
REMIND_REPEATS = int(os.environ.get("CROUS_REMIND_REPEATS", "3"))
REMIND_EVERY = int(os.environ.get("CROUS_REMIND_EVERY", "60"))
# Une annonce qui disparaît puis revient après ce délai est ré-alertée.
REALERT_AFTER = int(os.environ.get("CROUS_REALERT_AFTER", "600"))
# Zone de recherche : lon_ouest,lat_nord,lon_est,lat_sud (couvre toute l'IdF).
BBOX = [float(x) for x in os.environ.get(
    "CROUS_BBOX", "1.40,49.25,3.60,48.10").split(",")]
IDF = ("75", "77", "78", "91", "92", "93", "94", "95")
PAGE_SIZE = int(os.environ.get("CROUS_PAGE_SIZE", "100"))
MAX_PAGES = 80
API = f"https://trouverunlogement.lescrous.fr/api/fr/search/{TOOL_ID}"
KB_VERSION = 2

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Paris")
except Exception:
    TZ = None

lock = threading.RLock()
stop = threading.Event()
wake = threading.Event()  # "Vérifier maintenant"

S = {
    "items": {},        # id -> annonce actuellement en ligne (IdF)
    "seen": None,       # id -> dernier timestamp où l'annonce était en ligne
    "pending": {},      # id -> {"msg": message_id, "left": n, "next": ts}
    "paused": False,
    "checks": 0, "last": None, "err": None, "zone_total": 0, "errors_in_row": 0,
    "kb": 0, "banner_id": None, "started": time.time(), "alerts": 0,
}


def now_str():
    return datetime.now(TZ).strftime("%H:%M:%S")


def log(msg):
    print(f"[{now_str()}] {msg}", flush=True)


# ---------------------------------------------------------------- state
def load():
    try:
        d = json.loads(STATE_FILE.read_text())
    except Exception:
        return
    if isinstance(d, list):
        d = {"seen": d}
    seen = d.get("seen")
    if isinstance(seen, list):  # ancien format : liste d'ids
        seen = {str(i): time.time() for i in seen}
    if isinstance(seen, dict):
        S["seen"] = {str(k): float(v) for k, v in seen.items()}
    S["paused"] = bool(d.get("paused", False))
    S["kb"] = int(d.get("kb", 0))
    S["banner_id"] = d.get("banner_id")


def save():
    with lock:
        data = {"seen": S["seen"] or {}, "paused": S["paused"], "kb": S["kb"],
                "banner_id": S["banner_id"]}
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- Telegram
class TgError(Exception):
    pass


def tg(method, _timeout=20, **p):
    p = {k: v for k, v in p.items() if v is not None}
    for _ in range(4):
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{TG_TOKEN}/{method}",
            json.dumps(p).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=_timeout) as r:
                return json.loads(r.read()).get("result")
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            try:
                info = json.loads(body)
            except ValueError:
                info = {}
            if e.code == 429:
                time.sleep(int((info.get("parameters") or {}).get("retry_after", 3)) + 1)
                continue
            raise TgError(f"{method}: {e.code} {info.get('description', body[:200])}")
    raise TgError(f"{method}: 429 trop de requêtes")


def tg_safe(method, **p):
    try:
        return tg(method, **p)
    except Exception as e:
        if "not modified" not in str(e):
            log(f"Telegram {e}")
        return None


def send(text, markup=None, silent=False, reply_to=None):
    return tg_safe("sendMessage", chat_id=TG_CHAT, text=text, parse_mode="HTML",
                   disable_web_page_preview=True, reply_markup=markup,
                   disable_notification=silent or None,
                   reply_parameters={"message_id": reply_to,
                                     "allow_sending_without_reply": True} if reply_to else None)


BTN_LIST, BTN_STATUS, BTN_CHECK = "🏠 Dispos", "📊 Statut", "🔄 Vérifier"
BTN_PAUSE, BTN_RESUME = "⏸ Pause", "▶️ Reprendre"


def keyboard():
    """Clavier permanent en bas du chat : le SEUL jeu de boutons de contrôle."""
    return {"keyboard": [[{"text": BTN_LIST}, {"text": BTN_STATUS}],
                         [{"text": BTN_CHECK},
                          {"text": BTN_RESUME if S["paused"] else BTN_PAUSE}]],
            "resize_keyboard": True, "is_persistent": True}


COMMANDS = [("dispos", "Logements dispo en IdF"), ("statut", "État du bot"),
            ("verifier", "Vérifier maintenant"), ("pause", "Pause / reprise des alertes"),
            ("start", "Afficher les boutons")]


# ---------------------------------------------------------------- CROUS
POSTAL = re.compile(r"(?<!\d)(\d{5})(?!\d)")


MODE = {"geo": True}  # False = repli sur la recherche France entière


def in_bbox(acc):
    loc = (acc.get("residence") or {}).get("location") or {}
    lon, lat = loc.get("lon"), loc.get("lat")
    if not isinstance(lon, (int, float)) or not isinstance(lat, (int, float)):
        return None
    lon1, lat1, lon2, lat2 = BBOX
    return min(lon1, lon2) <= lon <= max(lon1, lon2) and min(lat1, lat2) <= lat <= max(lat1, lat2)


def is_idf(acc):
    """Garde les annonces IdF. En recherche géographique, seules celles dont le code
    postal est clairement hors IdF (Oise, Eure-et-Loir...) sont retirées."""
    addr = (acc.get("residence") or {}).get("address") or ""
    codes = POSTAL.findall(addr)
    if codes:
        return any(c[:2] in IDF for c in codes)
    if MODE["geo"]:
        return True  # pas de code postal : on préfère alerter que rater
    return bool(in_bbox(acc))


def fetch_page(page):
    lon1, lat1, lon2, lat2 = BBOX
    location = ([{"lon": lon1, "lat": lat1}, {"lon": lon2, "lat": lat2}]
                if MODE["geo"] else None)
    payload = json.dumps({
        "idTool": TOOL_ID, "need_aggregation": True, "page": page, "pageSize": PAGE_SIZE,
        "sector": None, "occupationModes": [],
        "location": location,
        "residence": None, "precision": 4, "equipment": [],
        "price": {"max": 10000000}, "area": {"min": 0}, "adaptedPmr": False,
        "toolMechanism": "residual",
    }).encode()
    req = urllib.request.Request(API, payload, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/plain, */*",
        "Accept-Language": "fr-FR,fr;q=0.9",
        "Origin": "https://trouverunlogement.lescrous.fr",
        "Referer": f"https://trouverunlogement.lescrous.fr/tools/{TOOL_ID}/search",
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")})
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.loads(r.read())
    if not isinstance(data, dict) or "errors" in data or "results" not in data:
        raise RuntimeError(f"réponse CROUS inattendue : {str(data)[:200]}")
    res = data.get("results") or {}
    total = res.get("total")
    if isinstance(total, dict):
        total = total.get("value")
    return res.get("items") or [], total if isinstance(total, int) else None


def search():
    try:
        return search_all()
    except (urllib.error.HTTPError, RuntimeError) as e:
        if not MODE["geo"] or (isinstance(e, urllib.error.HTTPError) and e.code >= 500):
            raise
        MODE["geo"] = False
        log(f"Recherche géographique refusée ({e}) -> repli sur la France entière")
        return search_all()


def search_all():
    """Toutes les pages de la zone. Lève une exception si une page échoue : on ne
    travaille jamais sur une liste partielle (sinon fausses disparitions/réalertes)."""
    found, total = {}, None
    for page in range(1, MAX_PAGES + 1):
        items, t = fetch_page(page)
        if t is not None:
            total = t
        fresh = [i for i in items if str(i.get("id")) not in found]
        for i in fresh:
            found[str(i["id"])] = i
        if not fresh or (total is not None and len(found) >= total):
            break
        if total is None and len(items) < PAGE_SIZE:
            break
        time.sleep(0.3)
    if total is not None and len(found) < total:
        log(f"⚠️ {len(found)} annonces récupérées sur {total} annoncées par le CROUS")
    S["zone_total"] = total if total is not None else len(found)
    return {k: v for k, v in found.items() if is_idf(v)}


def rent(acc):
    vals = []
    for m in acc.get("occupationModes") or []:
        v = ((m.get("rent") or {}).get("min"))
        if isinstance(v, (int, float)) and v > 0:
            if m.get("type") == "alone":
                return v / 100
            vals.append(v / 100)
    return min(vals) if vals else None


def area(acc):
    a = acc.get("area") or {}
    lo, hi = a.get("min"), a.get("max")
    if not lo:
        return None
    return f"{lo:g}–{hi:g} m²" if hi and hi != lo else f"{lo:g} m²"


def link(acc_id):
    return f"https://trouverunlogement.lescrous.fr/tools/{TOOL_ID}/accommodations/{acc_id}"


def describe(i):
    res = i.get("residence") or {}
    r, a = rent(i), area(i)
    lines = [f"<b>{html.escape(res.get('label') or '?')}</b>"]
    if i.get("label"):
        lines.append(html.escape(i["label"]))
    if res.get("address"):
        lines.append(f"📍 {html.escape(res['address'])}")
    extra = " · ".join(x for x in (f"💶 {r:.0f} €/mois" if r is not None else "",
                                    f"📐 {a}" if a else "") if x)
    if extra:
        lines.append(extra)
    return "\n".join(lines)


def alert_markup(acc_id, acked=False):
    row = [{"text": "🔗 Ouvrir / Réserver", "url": link(acc_id)}]
    if not acked:
        row.append({"text": "✅ Vu", "callback_data": f"ack:{acc_id}"})
    return {"inline_keyboard": [row]}


def alert_new(acc_id, i):
    msg = send(f"🚨 <b>NOUVEAU LOGEMENT CROUS</b> 🚨\n\n{describe(i)}\n\n"
               f"🕒 Repéré à {now_str()} — fonce, ça part vite !\n{link(acc_id)}",
               alert_markup(acc_id))
    if not msg:
        return False
    S["alerts"] += 1
    if REMIND_REPEATS > 0:
        S["pending"][acc_id] = {"msg": msg["message_id"], "left": REMIND_REPEATS,
                                "next": time.time() + REMIND_EVERY}
    return True


def send_reminders():
    now = time.time()
    for acc_id, p in list(S["pending"].items()):
        if acc_id not in S["items"]:  # parti : plus la peine de rappeler
            S["pending"].pop(acc_id, None)
            tg_safe("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=p["msg"],
                    reply_markup={"inline_keyboard": []})
            continue
        if now < p["next"]:
            continue
        n = REMIND_REPEATS - p["left"] + 1
        send(f"⏰ Rappel {n}/{REMIND_REPEATS} : ce logement CROUS est toujours dispo !\n"
             f"{describe(S['items'][acc_id])}", alert_markup(acc_id), reply_to=p["msg"])
        p["left"] -= 1
        p["next"] = now + REMIND_EVERY
        if p["left"] <= 0:
            S["pending"].pop(acc_id, None)


def check():
    try:
        items = search()
    except Exception as e:
        with lock:
            S["err"] = f"{type(e).__name__}: {e}"[:200]
            S["errors_in_row"] += 1
            S["checks"] += 1
            S["last"] = now_str()
            n = S["errors_in_row"]
        log(f"ERREUR CROUS ({n}x) : {S['err']}")
        if n in (6, 60) or (n > 60 and n % 360 == 0):
            send(f"🔴 Le site CROUS ne répond plus ({n} échecs de suite).\n"
                 f"<code>{html.escape(S['err'])}</code>\nJe continue d'essayer.", silent=True)
        return
    now = time.time()
    with lock:
        was_down = S["errors_in_row"] >= 6
        first_run = S["seen"] is None
        seen = S["seen"] or {}
        new = [k for k in items
               if k not in seen or now - seen[k] > REALERT_AFTER + POLL_INTERVAL]
        S["items"] = items
        failed = set()
        if first_run:
            if items:
                send(f"📋 {len(items)} logement(s) CROUS déjà dispo en IdF au démarrage :\n\n"
                     + list_text(header=False), silent=True)
        else:
            for k in new:
                if not alert_new(k, items[k]):
                    failed.add(k)  # pas marqué vu -> réessayé au prochain check
        for k in items:
            if k not in failed:
                seen[k] = now
        # oublie les annonces disparues depuis plus d'un jour
        S["seen"] = {k: v for k, v in seen.items() if now - v < 86400}
        S["err"] = None
        S["errors_in_row"] = 0
        S["checks"] += 1
        S["last"] = now_str()
    if was_down:
        send("🟢 Le site CROUS répond de nouveau.", silent=True)
    save()
    log(f"OK {len(items)} logement(s) IdF (zone : {S['zone_total']})"
        + (f" | {len(new)} nouveau(x)" if new and not first_run else "")
        + (f" | {len(failed)} alerte(s) non envoyée(s)" if failed else ""))


def checker_loop():
    while not stop.is_set():
        if not S["paused"]:
            try:
                check()
            except Exception:
                traceback.print_exc()
        wake.wait(POLL_INTERVAL)
        wake.clear()


def reminder_loop():
    while not stop.wait(5):
        try:
            with lock:
                if not S["paused"]:
                    send_reminders()
        except Exception:
            traceback.print_exc()


# ---------------------------------------------------------------- UI
def list_text(header=True):
    with lock:
        items = list(S["items"].items())
    if not items:
        return "😴 Aucun logement CROUS disponible en Île-de-France pour le moment."
    items.sort(key=lambda kv: (rent(kv[1]) or 1e9))
    out = [f"🏠 <b>{len(items)} logement(s) dispo en IdF</b>\n"] if header else []
    for k, i in items[:30]:
        r = rent(i)
        res = i.get("residence") or {}
        out.append(f"• <a href=\"{link(k)}\">{html.escape(res.get('label') or '?')}</a>"
                   f" — {html.escape(i.get('label') or '')}"
                   f" — {f'{r:.0f} €' if r is not None else '?'}")
    if len(items) > 30:
        out.append(f"… et {len(items) - 30} autre(s).")
    return "\n".join(out)[:4000]


def status_text():
    with lock:
        if S["paused"]:
            head = "⏸ <b>EN PAUSE</b> — aucune alerte envoyée"
        elif S["err"]:
            head = f"🔴 <b>Erreur CROUS</b> : <code>{html.escape(S['err'][:150])}</code>"
        else:
            head = "🟢 <b>Surveillance active</b>"
        up = int(time.time() - S["started"]) // 60
        return (f"{head}\n🏠 {len(S['items'])} logement(s) dispo en IdF\n"
                f"🕒 Dernière vérif : {S['last'] or '…'} (check #{S['checks']})\n"
                f"🔁 Toutes les {POLL_INTERVAL} s · {S['alerts']} alerte(s) envoyée(s)\n"
                f"⏱ En ligne depuis {up // 60} h {up % 60:02d} min")


def action_of(text):
    t = (text or "").split("@")[0].strip().lstrip("/").lower()
    if not t:
        return None
    if "dispo" in t or "logement" in t or t == "list":
        return "list"
    if "statut" in t or "status" in t:
        return "status"
    if "rifier" in t or t == "check":  # vérifier / verifier
        return "check"
    if "reprendre" in t or t == "resume":
        return "resume"
    if "pause" in t:
        return "pause" if t != "pause" else "toggle"  # /pause = bascule
    if t == "start" or "aide" in t or t == "help":
        return "start"
    return None


def do_action(action):
    if action == "list":
        send(list_text(), keyboard(), silent=True)
    elif action == "status":
        send(status_text(), keyboard(), silent=True)
    elif action == "check":
        if S["paused"]:
            send("⏸ Le bot est en pause : appuie sur ▶️ Reprendre d'abord.", keyboard(),
                 silent=True)
        else:
            send("🔄 Vérification lancée…", keyboard(), silent=True)
            wake.set()
    elif action in ("pause", "resume", "toggle"):
        with lock:
            S["paused"] = (not S["paused"]) if action == "toggle" else action == "pause"
            if S["paused"]:
                S["pending"].clear()
        save()
        send("⏸ Pause : plus aucune alerte." if S["paused"]
             else "▶️ Surveillance reprise.", keyboard(), silent=True)
        if not S["paused"]:
            wake.set()
    else:
        send("👋 Bot CROUS Île-de-France.\nJe t'envoie une alerte 🚨 dès qu'un logement "
             "CROUS apparaît en IdF.\n\nUtilise les boutons en bas ⬇️", keyboard(),
             silent=True)


def handle(u):
    cb = u.get("callback_query")
    msg = u.get("message")
    if cb:
        chat = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
        data = cb.get("data") or ""
        if chat != TG_CHAT:
            tg_safe("answerCallbackQuery", callback_query_id=cb["id"])
            return
        if data.startswith("ack:"):
            acc_id = data[4:]
            with lock:
                S["pending"].pop(acc_id, None)
            tg_safe("answerCallbackQuery", callback_query_id=cb["id"],
                    text="✅ OK, plus de rappel pour ce logement")
            tg_safe("editMessageReplyMarkup", chat_id=TG_CHAT,
                    message_id=cb["message"]["message_id"],
                    reply_markup=alert_markup(acc_id, acked=True))
            return
        # anciens boutons du bandeau épinglé : on répond quand même
        tg_safe("answerCallbackQuery", callback_query_id=cb["id"])
        do_action(action_of(data) or "start")
        return
    if not msg:
        return
    if str((msg.get("chat") or {}).get("id", "")) != TG_CHAT:
        return
    do_action(action_of(msg.get("text")) or "start")


def setup_chat():
    tg_safe("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
    if S["banner_id"]:  # ancien bandeau épinglé avec boutons : on le nettoie
        tg_safe("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=S["banner_id"],
                reply_markup={"inline_keyboard": []})
        tg_safe("unpinChatMessage", chat_id=TG_CHAT, message_id=S["banner_id"])
        S["banner_id"] = None
        save()
    if S["kb"] != KB_VERSION:  # (ré)installe le clavier une seule fois, pas à chaque run
        if send("✅ Bot CROUS IdF mis à jour.\n🚨 Alertes instantanées pour chaque nouveau "
                "logement CROUS en Île-de-France.\nBoutons en bas ⬇️", keyboard(), silent=True):
            S["kb"] = KB_VERSION
            save()


# ---------------------------------------------------------------- main
def main():
    load()
    log(f"Bot démarré (tool {TOOL_ID}, toutes les {POLL_INTERVAL}s, zone {BBOX})")
    try:
        me = tg("getMe")
        log(f"Telegram OK : @{me.get('username')}")
        tg_safe("deleteWebhook")  # getUpdates ne marche pas si un webhook est défini
    except Exception as e:
        log(f"Telegram indisponible au démarrage : {e}")
    setup_chat()

    threading.Thread(target=checker_loop, daemon=True, name="crous-check").start()
    threading.Thread(target=reminder_loop, daemon=True, name="crous-remind").start()

    deadline = S["started"] + MAX_RUNTIME if MAX_RUNTIME else None
    offset = None
    while deadline is None or time.time() < deadline:
        wait = 50 if deadline is None else max(1, min(50, int(deadline - time.time())))
        try:
            updates = tg("getUpdates", _timeout=wait + 15, offset=offset, timeout=wait,
                         allowed_updates=["message", "callback_query"]) or []
        except Exception as e:
            log(f"getUpdates : {e}")
            time.sleep(5)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            try:
                handle(u)
            except Exception:
                traceback.print_exc()

    log("Fin de session planifiée, arrêt propre (le run suivant prend le relais)")
    if offset is not None:  # confirme les derniers messages pour ne pas les rejouer
        tg_safe("getUpdates", offset=offset, timeout=0, limit=1)
    stop.set()
    wake.set()
    save()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        save()
