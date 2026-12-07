#!/usr/bin/env python3
"""CROUS IdF bot: alertes Telegram instantanées + boutons, recherche limitée à l'Île-de-France."""
import json, os, random, re, sys, time, urllib.error, urllib.request
from datetime import datetime
from pathlib import Path

TOOL_ID = int(os.environ.get("CROUS_TOOL_ID", "47"))
POLL_INTERVAL = int(os.environ.get("CROUS_POLL_INTERVAL", "15"))
# Si le CROUS bloque l'IP du runner aussi longtemps, on quitte pour relancer sur une nouvelle machine.
BLOCKED_EXIT_AFTER = int(os.environ.get("BLOCKED_EXIT_AFTER", "420"))
RESTART_FLAG = Path(os.environ.get("RESTART_FLAG", "state/restart"))
MAX_RUNTIME = int(os.environ.get("MAX_RUNTIME", "0"))  # secondes, 0 = infini
TG_TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"].strip()
STATE_FILE = Path(os.environ.get("STATE_FILE", "state/seen.json"))
IDF = ("75", "77", "78", "91", "92", "93", "94", "95")
API = f"https://trouverunlogement.lescrous.fr/api/fr/search/{TOOL_ID}"

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Paris")
except Exception:
    TZ = None

S = {"items": {}, "checks": 0, "last": None, "err": None, "seen": None,
     "banner_id": None, "paused": False, "check_now": False, "total": 0,
     "fails": 0, "fail_since": None, "err_notified": False}


def now_str():
    return datetime.now(TZ).strftime("%H:%M:%S")


# ---------------- Telegram ----------------
def tg(method, **p):
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TG_TOKEN}/{method}",
        json.dumps(p).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=p.get("timeout", 0) + 15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        if "not modified" not in body:
            print(f"Telegram {method} KO: {e.code} {body[:200]}", flush=True)
        return {"ok": False, "description": body}
    except Exception as e:
        print(f"Telegram {method} KO: {e}", flush=True)
        return {"ok": False, "description": str(e)}


def keyboard():
    """Clavier PERMANENT en bas du chat. Chaque bouton commence par une /commande :
    sinon, dans un groupe (mode confidentialité), Telegram ne transmet PAS le clic au bot."""
    return {"keyboard": [
        [{"text": "/dispos 🏠"}, {"text": "/statut 📊"}],
        [{"text": "/verifier 🔄"}, {"text": "/reprendre ▶️" if S["paused"] else "/pause ⏸"}]],
        "resize_keyboard": True, "is_persistent": True}


def inline_kb():
    """Boutons sous le message : toujours reçus par le bot, même dans un groupe."""
    return {"inline_keyboard": [
        [{"text": "🏠 Dispos", "callback_data": "list"},
         {"text": "📊 Statut", "callback_data": "status"}],
        [{"text": "🔄 Vérifier", "callback_data": "check"},
         {"text": "▶️ Reprendre" if S["paused"] else "⏸ Pause", "callback_data": "pause"}]]}


def reply(text, inline=True):
    tg("sendMessage", chat_id=TG_CHAT, text=text, disable_notification=True,
       disable_web_page_preview=True, reply_markup=inline_kb() if inline else keyboard())


def status_text():
    n = len(S["items"])
    if S["paused"]:
        head = "⏸ EN PAUSE (aucune alerte envoyée)"
    elif S["err"]:
        head = f"🔴 Erreur de connexion : {S['err'][:100]}"
    else:
        head = "🟢 Surveillance active"
    return (f"{head}\n🏠 {n} logement(s) dispo en IdF\n"
            f"🕒 Dernière vérif : {S['last'] or '...'} · check #{S['checks']}\n"
            f"🔁 Toutes les {POLL_INTERVAL} s")


def send_keyboard(text="✅ Bot en ligne. Utilise les boutons en bas ⬇️"):
    reply(text, inline=False)


def link(acc_id):
    return f"https://trouverunlogement.lescrous.fr/tools/{TOOL_ID}/accommodations/{acc_id}"


def alert_new(i):
    res = i.get("residence", {})
    r = rent(i)
    price = f"{r:.0f} €/mois" if r is not None else "prix ?"
    resp = tg("sendMessage", chat_id=TG_CHAT, text=(
        f"🚨 NOUVEAU LOGEMENT CROUS\n\n"
        f"🏠 {res.get('label','?')} — {i.get('label','')}\n"
        f"📍 {res.get('address','')}\n"
        f"💶 {price}\n"
        f"🕒 Détecté à {now_str()}\n\n"
        f"👉 {link(i['id'])}\n⚡ Fonce, ça part vite !"),
        disable_web_page_preview=True,
        reply_markup={"inline_keyboard": [[{"text": "🔗 RÉSERVER MAINTENANT",
                                            "url": link(i["id"])}]]})
    return bool(resp.get("ok"))


def list_text():
    if not S["items"]:
        return "😴 Aucun logement disponible en Île-de-France pour le moment."
    out = [f"🏠 {len(S['items'])} logement(s) :"]
    for i in list(S["items"].values())[:25]:
        r = rent(i)
        out.append(f"• {i.get('residence',{}).get('label','?')} — {i.get('label','')}"
                   f" — {f'{r:.0f} €' if r is not None else '?'}\n  {link(i['id'])}")
    return "\n".join(out)[:4000]


OLD_LABELS = {"🏠 Dispos", "📊 Statut", "🔄 Vérifier", "⏸ Pause", "▶️ Reprendre"}


def handle(u):
    cb = u.get("callback_query")
    msg = u.get("message")
    if cb:
        chat = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
        raw = cb.get("data", "")
        tg("answerCallbackQuery", callback_query_id=cb["id"])  # arrête le sablier tout de suite
    else:
        chat = str((msg or {}).get("chat", {}).get("id", ""))
        raw = (msg or {}).get("text", "") or ""
    if chat != TG_CHAT or not raw:
        return
    raw = raw.strip()
    if raw.startswith("/"):
        t = raw.split()[0].split("@")[0].lstrip("/").lower()
    elif cb or raw in OLD_LABELS:
        t = raw.lower()
    else:
        return  # simple message du groupe : on ignore
    if "dispo" in t or t in ("list", "logements"):
        reply(list_text())
    elif "statut" in t or t in ("status", "start"):
        if t == "start":
            send_keyboard(status_text())
        else:
            reply(status_text())
    elif "vérifier" in t or "verifier" in t or t == "check":
        S["check_now"] = True
        if S["paused"]:
            reply("⏸ Le bot est en pause : appuie sur Reprendre d'abord.")
    elif "pause" in t or "reprendre" in t or t == "resume":
        S["paused"] = not S["paused"]
        save()
        send_keyboard("⏸ Pause : plus d'alertes." if S["paused"] else "▶️ Surveillance reprise.")


# ---------------- CROUS ----------------
POSTAL = re.compile(r"(?<!\d)(\d{5})(?!\d)")


def is_idf(acc):
    addr = acc.get("residence", {}).get("address", "") or ""
    codes = POSTAL.findall(addr)
    if not codes:
        return USE_BOUNDS  # pas de code postal : on fait confiance au filtre géographique
    return any(c[:2] in IDF for c in codes)


PAGE_SIZE = int(os.environ.get("CROUS_PAGE_SIZE", "100"))
MAX_PAGES = 5
# Rectangle Île-de-France (identique au filtre "Île-de-France" du site CROUS) :
# le serveur ne renvoie que les logements IdF -> 1 seule requête par vérif au lieu de 5.
IDF_BOUNDS = [{"lon": 1.4462445, "lat": 49.241431}, {"lon": 3.5592208, "lat": 48.1201456}]
USE_BOUNDS = True


def fetch_page(page, bounds):
    payload = json.dumps({
        "idTool": TOOL_ID, "need_aggregation": False, "page": page, "pageSize": PAGE_SIZE,
        "sector": None, "occupationModes": [], "location": bounds,
        "residence": None, "precision": 4 if bounds else None, "equipment": [],
        "price": {"max": 10000000}, "area": {"min": 0}, "adaptedPmr": False,
        "toolMechanism": "flow",
    }).encode()
    req = urllib.request.Request(API, payload, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "Origin": "https://trouverunlogement.lescrous.fr",
        "Referer": f"https://trouverunlogement.lescrous.fr/tools/{TOOL_ID}/search",
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")})
    with urllib.request.urlopen(req, timeout=12) as r:
        data = json.loads(r.read())
    if "errors" in data:
        raise ValueError(data["errors"])
    res = data.get("results", {}) or {}
    t = res.get("total")
    if isinstance(t, dict):
        t = t.get("value")
    return res.get("items", []) or [], t if isinstance(t, int) else None


def search():
    global USE_BOUNDS
    bounds = IDF_BOUNDS if USE_BOUNDS else None
    try:
        items, total = fetch_page(1, bounds)
    except ValueError as e:
        if not bounds:
            raise RuntimeError(e)
        print(f"Filtre IdF refusé par le serveur ({e}), recherche France entière", flush=True)
        USE_BOUNDS, bounds = False, None
        items, total = fetch_page(1, None)
    found = {i["id"]: i for i in items if "id" in i}
    page = 1
    # pages suivantes seulement si nécessaire (rare avec le filtre IdF)
    while total and len(found) < total and items and page < MAX_PAGES:
        page += 1
        time.sleep(1)
        items, _ = fetch_page(page, bounds)
        before = len(found)
        found.update({i["id"]: i for i in items if "id" in i})
        if len(found) == before:
            break
    S["total"] = total if total is not None else len(found)
    return [i for i in found.values() if is_idf(i)]


def rent(acc):
    for m in acc.get("occupationModes", []):
        if m.get("type") == "alone":
            return m.get("rent", {}).get("min", 0) / 100
    return None


def load():
    try:
        d = json.loads(STATE_FILE.read_text())
        if isinstance(d, list):
            d = {"seen": d}
        S["seen"] = set(d.get("seen", []))
        S["banner_id"] = d.get("banner_id")
        S["paused"] = d.get("paused", False)
    except Exception:
        pass


def save():
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps({
        "seen": sorted(S["seen"] or []), "banner_id": S["banner_id"], "paused": S["paused"]}))


def check():
    try:
        items = search()
        ids = {i["id"] for i in items}
        failed = set()
        if S["seen"] is not None:
            for i in items:
                if i["id"] not in S["seen"] and not alert_new(i):
                    failed.add(i["id"])  # pas marqué "vu" -> on réessaie au prochain check
        S["items"] = {i["id"]: i for i in items}
        new_seen = ids - failed  # une annonce qui disparaît puis revient est ré-alertée
        if S["seen"] != new_seen:
            S["seen"] = new_seen
            save()
        if S["err_notified"]:
            reply("🟢 Connexion au CROUS rétablie, surveillance active.")
        S["err"], S["fails"], S["fail_since"], S["err_notified"] = None, 0, None, False
        print(f"[{now_str()}] OK {len(ids)} logements IdF"
              + (f" | {len(failed)} alerte(s) non envoyée(s)" if failed else ""), flush=True)
    except Exception as e:
        S["err"] = str(e)
        S["fails"] += 1
        S["fail_since"] = S["fail_since"] or time.time()
        print(f"[{now_str()}] ERREUR ({S['fails']}): {e}", flush=True)
        if S["fails"] == 5 and not S["err_notified"]:
            S["err_notified"] = True
            reply(f"🔴 Le site CROUS ne répond plus ({S['err'][:80]}). "
                  "Je réessaie et je change de serveur si ça dure.")
    S["checks"] += 1
    S["last"] = now_str()


def next_delay():
    """Intervalle normal + petit aléa ; en cas d'erreurs, on ralentit (sinon le blocage dure)."""
    if S["fails"]:
        return min(120, POLL_INTERVAL * 2 ** min(S["fails"], 4)) + random.uniform(0, 5)
    return POLL_INTERVAL + random.uniform(0, 3)


def restart_elsewhere(reason):
    print(f"{reason} -> redémarrage sur un nouveau runner", flush=True)
    save()
    RESTART_FLAG.parent.mkdir(parents=True, exist_ok=True)
    RESTART_FLAG.write_text(reason)
    sys.exit(0)


def main():
    start = time.time()
    load()
    RESTART_FLAG.unlink(missing_ok=True)
    print(f"Bot démarré (tool {TOOL_ID}, every {POLL_INTERVAL}s)", flush=True)
    tg("deleteWebhook")  # un webhook actif empêcherait getUpdates (boutons morts)
    tg("setMyCommands", commands=[
        {"command": "dispos", "description": "🏠 Logements dispo en IdF"},
        {"command": "statut", "description": "📊 État du bot"},
        {"command": "verifier", "description": "🔄 Vérifier maintenant"},
        {"command": "pause", "description": "⏸ Pause / reprise des alertes"}])
    send_keyboard()
    offset, next_check = None, 0
    while True:
        if not S["paused"] and (S["check_now"] or time.time() >= next_check):
            manual = S["check_now"]
            S["check_now"] = False
            check()
            if manual:
                reply(status_text())
            next_check = time.time() + next_delay()
            if S["fail_since"] and time.time() - S["fail_since"] > BLOCKED_EXIT_AFTER:
                restart_elsewhere("CROUS injoignable depuis cette IP")
        if MAX_RUNTIME and time.time() - start > MAX_RUNTIME:
            restart_elsewhere("Fin de session planifiée")
        wait = 25 if S["paused"] else max(0, min(25, int(next_check - time.time())))
        r = tg("getUpdates", timeout=wait, offset=offset,
               allowed_updates=["message", "callback_query"])
        if not r.get("ok"):
            time.sleep(3)
            continue
        for u in r["result"]:
            offset = u["update_id"] + 1
            try:
                handle(u)
            except Exception as e:
                print("handle err:", e, flush=True)


if __name__ == "__main__":
    main()
