#!/usr/bin/env python3
"""
Prévisions J+1 Gard / Basse Vallée du Rhône
Moyenne 50/50 AROME HD + ICON-CH1 (via Open-Meteo) -> page HTML unique.

Usage :
    python3 previ.py                 # demain (date locale), écrit previ.html
    python3 previ.py --date 2026-10-22
    python3 previ.py --demo          # données synthétiques (test de mise en page)

Cron conseillé (17h45 locale) :
    45 17 * * *  cd /chemin/previ_gard && python3 previ.py
"""
from html import escape as hesc
import re
import argparse, json, math, random, shutil, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# ----------------------------------------------------------------- CONFIG --
PARIS, UTC = ZoneInfo("Europe/Paris"), timezone.utc

MODELS = {                       # nom Open-Meteo : poids
    "meteofrance_arome_france_hd": 0.5,
    "meteoswiss_icon_ch1": 0.5,
}

# Échéances : (libellé, heure locale, fenêtre picto en heures locales)
ECHEANCES = [("8h", 8, (6, 10)), ("12h", 12, (10, 14)), ("16h", 16, (14, 18))]

# Fenêtres "climato" en UTC, jour J = [18h UTC J-1 ; 18h UTC J]
TN_START_UTC, TN_END_UTC = 18, 18      # veille 18h -> jour 18h
TX_START_UTC, TX_END_UTC = 6, 18       # jour J 6h -> 18h

# (nom, latitude, longitude) -- coordonnées approximatives, à affiner
STATIONS = [
    ("Montjoyer",        44.4970, 4.7640),
    ("Pierrelatte",      44.3775, 4.6985),
    ("Pont-St-Esprit",   44.2564, 4.6444),
    ("Bagnols/Cèze",     44.1618, 4.6194),
    ("Orange",           44.1383, 4.8089),
    ("Laudun",           44.1000, 4.6800),
    ("Sabran",           44.1700, 4.5200),
    ("Roquemaure",       44.0500, 4.7750),
    ("Pouzilhac",        44.0200, 4.5400),
    ("Remoulins",        43.9378, 4.5636),
    ("Avignon",          43.9493, 4.8055),
    ("Beaucaire",        43.8070, 4.6430),
    ("Nîmes",            43.8367, 4.3601),
    ("Uzès",             44.0120, 4.4196),
    ("Verfeuil",         44.1900, 4.4500),
    ("Lussan",           44.2200, 4.2800),
    ("Barjac",           44.3050, 4.3570),
    ("Alès",             44.1250, 4.0830),
]

ZONE_DEMANDEE = {}      # commune -> zone indiquée dans communes.json (facultatif)
PICTOS_ATMOGRAMME = ["dessines"]   # "dessines" (soleil/lune dessinés dans la page) ou "meteoblue" (fichiers PNG) ; clé "_pictos_atmogramme" de communes.json
TENDANCE_VILLES = ["Pierrelatte", "Bagnols/Cèze", "Alès", "Avignon", "Nîmes"]   # villes dont on fait la moyenne (clé "_tendance" de communes.json)
TENDANCE_MODELES = {"icon_eu": 1.0, "ecmwf_ifs025": 1.0, "meteofrance_arpege_europe": 1.0}   # modèles qui couvrent J+2 à J+4

def _lire_coordonnee(v):
    """Accepte [lat, lon], [lat, lon, "zone"], {"lat":…, "lon":…} (ou latitude/longitude) ; virgule décimale tolérée."""
    zone = None
    if isinstance(v, dict):
        la, lo = v.get("lat", v.get("latitude")), v.get("lon", v.get("lng", v.get("longitude")))
        zone = v.get("zone")
    elif isinstance(v, (list, tuple)) and len(v) >= 2:
        la, lo = v[0], v[1]
        zone = v[2] if len(v) > 2 else None
    else:
        raise ValueError("format non reconnu")
    la, lo = (float(str(x).replace(",", ".")) for x in (la, lo))
    if not (-90 <= la <= 90 and -180 <= lo <= 180):
        raise ValueError("coordonnées hors limites")
    return la, lo, zone

def _charger_stations(defaut):
    """communes.json (s'il existe) est la liste COMPLÈTE des communes affichées, dans cet ordre :
    ajouter une ligne ajoute une commune, en supprimer une la retire."""
    f = Path(__file__).with_name("communes.json")
    if not f.exists():
        return defaut
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("le fichier doit contenir un objet { \"Commune\": [lat, lon], … }")
    except Exception as e:
        print(f"Avertissement : communes.json illisible ({e}) ; liste par défaut utilisée.", file=sys.stderr)
        return defaut
    connus = {n: (la, lo) for n, la, lo in defaut}
    out = []
    if data.get("_pictos_atmogramme") in ("dessines", "meteoblue"):
        PICTOS_ATMOGRAMME[0] = data["_pictos_atmogramme"]
    if isinstance(data.get("_tendance"), list) and data["_tendance"]:
        TENDANCE_VILLES[:] = [str(x) for x in data["_tendance"]]
    for nom, v in data.items():
        nom = str(nom)
        if nom.startswith("_"):
            continue
        try:
            la, lo, zone = _lire_coordonnee(v)
        except Exception as e:
            print(f"Avertissement : coordonnées invalides pour « {nom} » dans communes.json ({e}).", file=sys.stderr)
            if nom not in connus:
                continue
            (la, lo), zone = connus[nom], None
        out.append((nom, la, lo))
        if zone:
            ZONE_DEMANDEE[nom] = str(zone)
    if not out:
        print("Avertissement : aucune commune valide dans communes.json ; liste par défaut utilisée.", file=sys.stderr)
        return defaut
    ajoutees = [n for n, _, _ in out if n not in connus]
    if ajoutees:
        print("Communes ajoutées via communes.json : " + ", ".join(ajoutees), file=sys.stderr)
    return out

STATIONS = _charger_stations(STATIONS)

# Mode correctif (phase 2) : biais à retrancher/ajouter par station (°C), à alimenter
# plus tard avec Météo-France / Infoclimat. Ex : {"Orange": {"t": -0.5}}
CORRECTIONS = {}

# Pictos meteoblue (jeu "day", 35 codes) : fichiers NN_day*.png dans ce dossier.
ICON_DIR = Path("icons")
PICTO_FR = {
    1: "Ciel dégagé", 2: "Dégagé, quelques cirrus", 3: "Dégagé avec cirrus",
    4: "Dégagé, quelques nuages bas", 5: "Dégagé, nuages bas et quelques cirrus",
    6: "Dégagé, nuages bas et cirrus", 7: "Partiellement nuageux",
    8: "Partiellement nuageux, quelques cirrus", 9: "Partiellement nuageux avec cirrus",
    10: "Mitigé, risque orageux", 11: "Mitigé, quelques cirrus, risque orageux",
    12: "Mitigé avec cirrus, risque orageux", 13: "Dégagé mais brumeux",
    14: "Brumeux, quelques cirrus", 15: "Brumeux avec cirrus",
    16: "Brouillard / stratus bas", 17: "Brouillard, quelques cirrus", 18: "Brouillard avec cirrus",
    19: "Très nuageux", 20: "Très nuageux, quelques cirrus", 21: "Très nuageux avec cirrus",
    22: "Couvert", 23: "Couvert, pluie", 24: "Couvert, neige", 25: "Couvert, forte pluie",
    26: "Couvert, forte neige", 27: "Pluie, orages probables", 28: "Pluie faible, orages probables",
    29: "Orage, forte neige", 30: "Forte pluie, orages probables", 31: "Mitigé, averses",
    32: "Mitigé, averses de neige", 33: "Couvert, pluie faible", 34: "Couvert, neige faible",
    35: "Couvert, pluie et neige mêlées",
}

HOURLY = ["temperature_2m", "wind_gusts_10m", "wind_speed_10m", "wind_direction_10m",
          "precipitation", "cloud_cover", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high",
          "weather_code"]

# ------------------------------------------------------------ OUTILS ------
def r10(x):                      # rafales : dizaine la plus proche
    return None if x is None else int(math.floor(x / 10 + 0.5)) * 10

PLUIE_CLASSES = [(1, "0,1 à 1"), (2, "1 à 2"), (5, "2 à 5"), (10, "5 à 10"), (20, "10 à 20"),
                 (50, "20 à 50"), (100, "50 à 100"), (150, "100 à 150"), (200, "150 à 200")]

def classe_pluie(v):
    """Tranche de cumul en mm : « 0 », « 0,1 à 1 », « 1 à 2 », … « > 200 » (bornes hautes incluses)."""
    if v is None:
        return "–"
    if v < 0.1:
        return "0"
    v = round(v, 1)
    for borne, label in PLUIE_CLASSES:
        if v <= borne:
            return label
    return "> 200"

HEURE_BASCULE = 15      # avant 15 h (heure de Paris) la page présente le jour même ; à partir de 15 h, le lendemain

def jour_cible(now=None):
    """Jour présenté par la page. La mise à jour du soir (vers 18 h) présente le lendemain, et ce jour reste affiché
    jusqu'à 15 h le lendemain : un passage nocturne n'avance donc plus la page au jour suivant."""
    now = now or datetime.now(PARIS)
    return now.date() if now.hour < HEURE_BASCULE else (now + timedelta(days=1)).date()

def rnd(x):                      # arrondi "commercial" (0,5 -> haut)
    return None if x is None else int(math.floor(x + 0.5))

def compass(deg):
    pts = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"]
    return pts[int((deg % 360) / 22.5 + 0.5) % 16]

def loc_to_utc(d, hour):
    return datetime(d.year, d.month, d.day, hour, tzinfo=PARIS).astimezone(UTC).replace(tzinfo=None)

def utc_dt(d, hour):
    return datetime(d.year, d.month, d.day, hour)

def frange(a, b):                # heures de a à b inclus, pas 1h
    t = a
    while t <= b:
        yield t
        t += timedelta(hours=1)

# ------------------------------------------------------------ DONNÉES -----
def _get_json(req, timeout):
    """Télécharge et décode du JSON ; en cas de problème, l'erreur dit ce que le serveur a renvoyé."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            statut, ctype = getattr(r, "status", 200), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        corps = e.read()[:300].decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code} : {corps}") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"réponse non JSON (statut {statut}, type {ctype or '?'}, {len(raw)} octets) : "
                           f"{raw[:200].decode('utf-8', 'replace')!r}") from None
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"erreur API : {data.get('reason')}")
    return data

def fetch(d, stations=None, models=None, jours_avant=1, jours_apres=0, batch_size=5, retries=4, timeout=90):
    """Interroge Open-Meteo par petits lots de communes, sur 2 jours seulement
    (18h UTC de la veille -> fin du jour d), avec nouvelles tentatives en cas d'échec.
    Si un lot échoue, repli automatique : sans les nuages moyens, puis avec AROME seul."""
    start, end = d - timedelta(days=jours_avant), d + timedelta(days=jours_apres)
    points = stations or STATIONS
    modeles = list(models or MODELS)
    sans_mid = [v for v in HOURLY if v != "cloud_cover_mid"]
    configs = [("complète", HOURLY, modeles, retries),
               ("sans nuages moyens", sans_mid, modeles, 2),
               ("premier modèle seul", sans_mid, modeles[:1], 2)]
    payloads = []
    for i in range(0, len(points), batch_size):
        lot = points[i:i + batch_size]
        data = None
        for nom, variables, mods, essais in configs:
            params = {
                "latitude": ",".join(str(s[1]) for s in lot),
                "longitude": ",".join(str(s[2]) for s in lot),
                "hourly": ",".join(variables),
                "models": ",".join(mods),
                "timezone": "UTC",
                "start_date": start.isoformat(), "end_date": end.isoformat(),
                "wind_speed_unit": "kmh",
            }
            url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(url, headers={"User-Agent": "Meteo-Midi/1.0 (GitHub Actions)"})
            for essai in range(1, essais + 1):
                try:
                    data = _get_json(req, timeout)
                    break
                except Exception as e:
                    print(f"Lot {i // batch_size + 1} [{nom}] : tentative {essai}/{essais} échouée ({e})", file=sys.stderr)
                    if essai < essais:
                        time.sleep(5 * essai ** 2)          # 5 s, 20 s, 45 s
            if data is not None:
                if nom != "complète":
                    print(f"Lot {i // batch_size + 1} : repli utilisé ({nom})", file=sys.stderr)
                break
        if data is None:
            raise RuntimeError(f"Open-Meteo injoignable pour le lot {i // batch_size + 1} (voir les messages ci-dessus)")
        lot_data = data if isinstance(data, list) else [data]
        if len(mods) == 1:                                  # modèle unique : Open-Meteo ne suffixe plus les noms
            for item in lot_data:
                h = item.get("hourly", {})
                for v in variables:
                    if v in h and f"{v}_{mods[0]}" not in h:
                        h[f"{v}_{mods[0]}"] = h[v]
        payloads.extend(lot_data)
        time.sleep(1)
    return payloads

def demo_data(n_points=None, models=None, debut=None, jours=5):
    out, base = [], debut or (datetime.now(UTC).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1))
    times = [(base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(24 * jours)]
    n = len(times)

    def walk(lo, hi, step):
        v, res = random.uniform(lo, hi), []
        for _ in range(n):
            v = min(hi, max(lo, v + random.uniform(-step, step)))
            res.append(v)
        return res

    for _ in range(n_points or len(STATIONS)):
        h = {"time": times}
        axe = random.choice([320, 340, 150])
        for m in (models or MODELS):
            ph = random.uniform(0, 6)
            h[f"temperature_2m_{m}"] = [12 + 7 * math.sin((i - 9) / 24 * 2 * math.pi) + random.uniform(-0.4, 0.4) for i in range(n)]
            h[f"wind_gusts_10m_{m}"] = walk(15, 90, 7)
            h[f"wind_speed_10m_{m}"] = walk(5, 45, 4)
            h[f"wind_direction_10m_{m}"] = [(axe + d) % 360 for d in walk(-35, 35, 6)]
            h[f"precipitation_{m}"] = [max(0.0, 1.6 * math.sin(i / 4 + ph)) if math.sin(i / 9 + ph) > 0.75 else 0 for i in range(n)]
            h[f"cloud_cover_{m}"] = [min(100, max(0, 50 + 50 * math.sin(i / 9 + ph))) for i in range(n)]
            h[f"cloud_cover_low_{m}"] = walk(0, 70, 9)
            h[f"cloud_cover_mid_{m}"] = walk(0, 70, 9)
            h[f"cloud_cover_high_{m}"] = walk(0, 100, 12)
            h[f"weather_code_{m}"] = [random.choice([0, 1, 2, 3, 61, 80, 95]) for _ in range(n)]
        out.append({"hourly": h})
    return out

class Station:
    """Séries horaires (UTC) par modèle + fonctions de fusion pondérée."""
    def __init__(self, name, payload, models=None):
        self.name = name
        self.models = models or MODELS
        h = payload["hourly"]
        times = [datetime.strptime(t, "%Y-%m-%dT%H:%M") for t in h["time"]]
        self.series = {}
        for v in HOURLY:
            for m in self.models:
                arr = h.get(f"{v}_{m}")
                if arr is None and len(self.models) == 1:
                    arr = h.get(v)
                if arr:
                    self.series[(v, m)] = {t: x for t, x in zip(times, arr) if x is not None}
        self.models_used = sorted({m for (v, m), s in self.series.items()
                                   if v == "temperature_2m" and s})

    def raw(self, v, m, t):
        return self.series.get((v, m), {}).get(t)

    def mean(self, v, t):
        num = den = 0.0
        for m, w in self.models.items():
            x = self.raw(v, m, t)
            if x is not None:
                num += w * x; den += w
        return num / den if den else None

    def direction(self, t):
        """Moyenne vectorielle pondérée par vitesse et par poids de modèle."""
        u = v = 0.0; ok = False
        for m, w in self.models.items():
            d, s = self.raw("wind_direction_10m", m, t), self.raw("wind_speed_10m", m, t)
            if d is None:
                continue
            s = s if s else 1.0
            u += w * s * math.sin(math.radians(d)); v += w * s * math.cos(math.radians(d)); ok = True
        return (math.degrees(math.atan2(u, v)) % 360) if ok else None

    def codes(self, t):
        return [c for m in self.models if (c := self.raw("weather_code", m, t)) is not None]

# ------------------------------------------------------------ CALCULS -----
def sky_stats(st, t0, t1):
    """Nébulosité moyenne sur [t0 ; t1] : (totale, basse, moyenne, haute), None si absente."""
    hrs = list(frange(t0, t1))
    def avg(v):
        xs = [x for t in hrs if (x := st.mean(v, t)) is not None]
        return sum(xs) / len(xs) if xs else None
    return avg("cloud_cover"), avg("cloud_cover_low"), avg("cloud_cover_mid"), avg("cloud_cover_high")

def opaque_cover(cc, cl, cm, ch):
    """Couverture par les nuages opaques (bas + moyens), hors cirrus fins.
    Recouvrement aléatoire entre couches ; si les nuages moyens manquent, on les déduit du total."""
    cc = 50.0 if cc is None else cc
    cl, ch = cl or 0.0, ch or 0.0
    if cm is None:
        d = (1 - cl / 100) * (1 - ch / 100)
        cm = max(0.0, min(100.0, 100 * (1 - (1 - cc / 100) / d))) if d > 0.02 else 0.0
    return 100 * (1 - (1 - cl / 100) * (1 - cm / 100))

def picto(st, t0, t1):
    """Code meteoblue (1-35, jeu "day") pour la fenêtre [t0 ; t1].
    Heuristique maison : le ciel est classé d'après les nuages OPAQUES (bas + moyens) ;
    les nuages hauts (cirrus) n'ajoutent qu'un voile (pictos « avec cirrus »)."""
    hrs = list(frange(t0, t1))
    cc, cl, cm, ch = sky_stats(st, t0, t1)
    ch = ch or 0.0
    op = opaque_cover(cc, cl, cm, ch)
    # cumul ramené à l'équivalent de 4 h : identique pour les fenêtres du tableau (4 pas), adapté à l'heure seule
    p = sum(x for t in hrs[1:] if (x := st.mean("precipitation", t)) is not None) * 4 / max(len(hrs) - 1, 1)
    temps = [x for t in hrs if (x := st.mean("temperature_2m", t)) is not None]
    codes = [c for t in hrs for c in st.codes(t)]

    def cir():                           # 0 = rien, 1 = quelques cirrus, 2 = cirrus
        return 0 if ch < 10 else 1 if ch < 40 else 2

    thunder = any(c in (95, 96, 99) for c in codes)
    snow_code = any(c in (71, 73, 75, 77, 85, 86) for c in codes)
    rain_code = any(c in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82) for c in codes)
    wet = p >= 0.3
    snow = snow_code or (wet and temps and max(temps) < 1.0)
    shower = any(c in (80, 81, 82, 85, 86) for c in codes) or (wet and op < 85)
    fog = bool(codes) and sum(c in (45, 48) for c in codes) > len(codes) / 2

    # Précipitations / orages (prioritaires)
    if thunder and wet:
        return 29 if snow else 30 if p >= 8 else 27 if p >= 1.5 else 28
    if thunder:
        return 10 + cir()
    if wet and snow:
        if snow_code and rain_code and p >= 0.5: return 35
        if shower: return 32
        return 26 if p >= 6 else 24 if p >= 1 else 34
    if wet:
        if shower: return 31
        return 25 if p >= 10 else 23 if p >= 1.5 else 33
    if fog:
        return 16 + cir()
    # Ciel (nuages opaques) + voile de cirrus
    if op < 20:
        low = (cl or 0.0) >= 5 or op >= 5
        base = {(0, 0): 1, (0, 1): 2, (0, 2): 3, (1, 0): 4, (1, 1): 5, (1, 2): 6}
        return base[(1 if low else 0, cir())]
    if op < 55:
        return 7 + cir()
    if op < 85:
        return 19 + cir()
    return 22

def sun_times_utc(lat, lon, d):
    """Lever et coucher du soleil (datetimes UTC naïfs) le jour d ; formules NOAA simplifiées (± 2 min)."""
    g = 2 * math.pi / 365 * (d.timetuple().tm_yday - 1 + 0.5)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    la = math.radians(lat)
    c = math.cos(math.radians(90.833)) / (math.cos(la) * math.cos(decl)) - math.tan(la) * math.tan(decl)
    if not -1 <= c <= 1:
        return None
    ha = math.degrees(math.acos(c))
    base = datetime(d.year, d.month, d.day)
    return (base + timedelta(minutes=720 - 4 * (lon + ha) - eqt),
            base + timedelta(minutes=720 - 4 * (lon - ha) - eqt))

def _rr(x, n=1):
    return None if x is None else round(x, n)

def picto_jour(codes):
    """Pictogramme représentatif d'une journée à partir de plusieurs pictogrammes (villes x créneaux) : orage s'il concerne
    au moins 20 % des cas, sinon pluie ou neige à partir de 34 %, sinon brouillard (50 %), sinon le ciel le plus fréquent."""
    codes = [c for c in codes if c]
    if not codes:
        return None
    K = [cls(c) for c in codes]
    n = len(codes)
    def part(*ks): return sum(k in ks for k in K) / n
    def mode(sel):
        cand = [c for c, k in zip(codes, K) if sel(k)]
        if not cand:
            cand = codes
        moy = sum(SKY_OF.get(c, 2) for c in cand) / len(cand)
        return max(set(cand), key=lambda c: (cand.count(c), -abs(SKY_OF.get(c, 2) - moy)))
    if part("orage") >= 0.2:
        return mode(lambda k: k == "orage")
    if part("pluie", "orage", "neige") >= 0.34:
        return mode(lambda k: k in ("pluie", "neige", "orage"))
    if part("brume") >= 0.5:
        return mode(lambda k: k == "brume")
    return mode(lambda k: k in ("sec", "menace"))

def tendance(d, nb_jours=3, payloads=None):
    """Tn et Tx moyens (sur les villes de TENDANCE_VILLES) et pictogramme global pour les jours d+1 … d+nb_jours.
    Définitions identiques au tableau : Tn de 18 h UTC la veille à 18 h UTC, Tx de 6 h à 18 h UTC, ciel sur 6 h-18 h locales."""
    coords = {n: (la, lo) for n, la, lo in STATIONS}
    pts = [(v, *coords[v]) for v in TENDANCE_VILLES if v in coords]
    if not pts:
        return None
    payloads = payloads or fetch(d, stations=pts, models=TENDANCE_MODELES, jours_avant=0, jours_apres=nb_jours)
    sts = [Station(n, p, TENDANCE_MODELES) for (n, _, _), p in zip(pts, payloads)]
    out = []
    for k in range(1, nb_jours + 1):
        dj = d + timedelta(days=k)
        tns, txs, codes, rrs, gms, dirs = [], [], [], [], [], []
        for st in sts:
            t_all = [x for t in frange(utc_dt(dj - timedelta(days=1), 18), utc_dt(dj, 18)) if (x := st.mean("temperature_2m", t)) is not None]
            t_jour = [x for t in frange(utc_dt(dj, 6), utc_dt(dj, 18)) if (x := st.mean("temperature_2m", t)) is not None]
            if len(t_all) >= 18: tns.append(min(t_all))                 # fenêtre suffisamment couverte par les modèles
            if len(t_jour) >= 8: txs.append(max(t_jour))
            s0, e0, h1 = utc_dt(dj - timedelta(days=1), 18), utc_dt(dj, 18), timedelta(hours=1)
            pr = [x for t in frange(s0 + h1, e0) if (x := st.mean("precipitation", t)) is not None]
            if len(pr) >= 18: rrs.append(sum(pr))                        # cumul de la journée (18 h UTC -> 18 h UTC)
            gs = [(x, t) for t in frange(s0 + h1, e0) if (x := st.mean("wind_gusts_10m", t)) is not None]
            if len(gs) >= 18:
                gx, tx_ = max(gs)
                gms.append(gx); dirs.append((st.direction(tx_), gx))     # rafale maximale de la ville et sa direction
            for _, _, (a, b) in ECHEANCES:
                if st.mean("temperature_2m", loc_to_utc(dj, (a + b) // 2)) is None:      # pas de donnée de modèle pour ce créneau
                    continue
                codes.append(picto(st, loc_to_utc(dj, a), loc_to_utc(dj, b)))
        out.append({"date": dj, "tn": rnd(sum(tns) / len(tns)) if tns else None, "tx": rnd(sum(txs) / len(txs)) if txs else None,
                    "rr": sum(rrs) / len(rrs) if rrs else None, "g": r10(sum(gms) / len(gms)) if gms else None,
                    "gd": vec_dir([(dd, w) for dd, w in dirs if dd is not None]) if dirs else None,
                    "picto": picto_jour(codes), "villes": len(sts)})
    return out

def hourly_series(st, d):
    """24 valeurs horaires (heures locales 0-23 du jour d) pour l'atmogramme de la commune."""
    out = {k: [] for k in ("t", "g", "w", "dd", "p", "cl", "cm", "ch", "pi", "nu")}
    coords = {n: (la, lo) for n, la, lo in STATIONS}.get(st.name)
    soleil = sun_times_utc(coords[0], coords[1], d) if coords else None
    for h in range(24):
        t = loc_to_utc(d, h)
        out["pi"].append(picto(st, t, t + timedelta(hours=1)))          # ciel de l'heure h -> h+1
        out["nu"].append(0 if soleil is None or soleil[0] <= t + timedelta(minutes=30) <= soleil[1] else 1)
        out["t"].append(_rr(st.mean("temperature_2m", t), 1))
        out["g"].append(_rr(st.mean("wind_gusts_10m", t), 0))
        out["w"].append(_rr(st.mean("wind_speed_10m", t), 0))
        dd = st.direction(t)
        out["dd"].append(None if dd is None else int(round(dd)))
        out["p"].append(_rr(st.mean("precipitation", t + timedelta(hours=1)), 2))   # cumul de l'heure h -> h+1
        out["cl"].append(_rr(st.mean("cloud_cover_low", t), 0))
        out["cm"].append(_rr(st.mean("cloud_cover_mid", t), 0))
        out["ch"].append(_rr(st.mean("cloud_cover_high", t), 0))
    out["sun"] = [x.replace(tzinfo=UTC).astimezone(PARIS).strftime("%H:%M") for x in soleil] if soleil else None
    out["pc"] = [classe_pluie(x) if x is not None else "–" for x in out["p"]]
    out["rc"] = classe_pluie(sum(x for x in out["p"] if x is not None))
    return out

def compute(st, d):
    corr = CORRECTIONS.get(st.name, {})
    dt = corr.get("t", 0.0)
    res = {"ech": []}
    for label, hloc, (a, b) in ECHEANCES:
        t = loc_to_utc(d, hloc)
        temp = st.mean("temperature_2m", t)
        gust = st.mean("wind_gusts_10m", t)
        # rafale/dir sur la tranche +-1h pour ne pas rater un pic ponctuel
        gmax = max([g for k in (-1, 0, 1) if (g := st.mean("wind_gusts_10m", t + timedelta(hours=k))) is not None], default=gust)
        res["ech"].append({
            "label": label,
            "t": rnd(temp + dt) if temp is not None else None,
            "gust": r10(gmax), "dir": st.direction(t),
            "picto": picto(st, loc_to_utc(d, a), loc_to_utc(d, b)),
        })
    s_tn, e_tn = utc_dt(d - timedelta(days=1), TN_START_UTC), utc_dt(d, TN_END_UTC)
    temps = [x for t in frange(s_tn, e_tn) if (x := st.mean("temperature_2m", t)) is not None]
    tx_t = [x for t in frange(utc_dt(d, TX_START_UTC), utc_dt(d, TX_END_UTC)) if (x := st.mean("temperature_2m", t)) is not None]
    res["tn"] = rnd(min(temps) + dt) if temps else None
    res["tx"] = rnd(max(tx_t) + dt) if tx_t else None
    # précip : l'échéance horaire h cumule (h-1 ; h]
    res["rr"] = sum(p for t in frange(s_tn + timedelta(hours=1), e_tn) if (p := st.mean("precipitation", t)) is not None)
    gs = [g for t in frange(s_tn + timedelta(hours=1), e_tn) if (g := st.mean("wind_gusts_10m", t)) is not None]
    res["gmax"] = r10(max(gs)) if gs else None
    res["gmax_dir"] = None
    if gs:
        tmax = max((t for t in frange(s_tn + timedelta(hours=1), e_tn) if st.mean("wind_gusts_10m", t) is not None),
                   key=lambda t: st.mean("wind_gusts_10m", t))
        res["gmax_dir"] = st.direction(tmax)
    res["models"] = len(st.models_used)
    res["hourly"] = hourly_series(st, d)
    return res

# ------------------------------------------------------------ BULLETIN ----
DIR_FR = {"N": "nord", "NNE": "nord-nord-est", "NE": "nord-est", "ENE": "est-nord-est",
          "E": "est", "ESE": "est-sud-est", "SE": "sud-est", "SSE": "sud-sud-est",
          "S": "sud", "SSO": "sud-sud-ouest", "SO": "sud-ouest", "OSO": "ouest-sud-ouest",
          "O": "ouest", "ONO": "ouest-nord-ouest", "NO": "nord-ouest", "NNO": "nord-nord-ouest"}
SKY_OF = {**{c: 0 for c in (1, 2, 3)}, **{c: 1 for c in (4, 5, 6, 13, 14, 15)},
          **{c: 2 for c in (7, 8, 9, 10, 11, 12)}, 19: 3, 20: 3, 21: 3, 22: 4}
FOG = {16, 17, 18}
THUNDER = {27, 28, 29, 30}
THUNDER_RISK = {10, 11, 12}
SNOW = {24, 26, 29, 32, 34, 35}
SKY_TXT = ["ensoleillé", "peu nuageux", "partiellement nuageux", "très nuageux", "couvert"]
WET = set(range(23, 36))
MOMENTS = ["le matin", "à midi", "l'après-midi"]

def liste(noms, n=4):
    noms = list(noms)
    if len(noms) > n:
        return ", ".join(noms[:n]) + "…"
    return noms[0] if len(noms) == 1 else ", ".join(noms[:-1]) + " et " + noms[-1]

def vec_dir(pairs):
    """Direction moyenne (vecteur) de couples (degrés, poids)."""
    u = sum(w * math.sin(math.radians(d)) for d, w in pairs if d is not None)
    v = sum(w * math.cos(math.radians(d)) for d, w in pairs if d is not None)
    return math.degrees(math.atan2(u, v)) % 360 if (u or v) else None

def bulletin(rows):
    """Quelques phrases de synthèse construites à partir des valeurs du tableau."""
    R = [(n, r) for n, r, _ in rows]
    N = len(R)
    out = []

    # --- Ciel
    desc = []
    for i in range(len(ECHEANCES)):
        cats = [r["ech"][i]["picto"] for _, r in R]
        sec = [SKY_OF[c] for c in cats if c in SKY_OF]
        wet = sum(c in WET for c in cats)
        fog = sum(c in FOG for c in cats)
        if wet >= N / 2:
            desc.append("pluvieux")
        elif fog >= N / 3:
            desc.append("brumeux")
        elif sec:
            desc.append(SKY_TXT[min(4, int(sum(sec) / len(sec) + 0.5))])
        else:
            desc.append("variable")
    if len(set(desc)) == 1:
        out.append(f"<b>Ciel :</b> {desc[0]} toute la journée.")
    else:
        out.append("<b>Ciel :</b> " + ", ".join(f"{d} {m}" for d, m in zip(desc, MOMENTS)) + ".")

    # --- Précipitations
    rr_max_n, rr_max = max(((n, r["rr"]) for n, r in R), key=lambda x: x[1])
    wet_st = [n for n, r in R if r["rr"] >= 1.0]
    orage_st = [n for n, r in R if any(e["picto"] in THUNDER | THUNDER_RISK for e in r["ech"])]
    neige_st = [n for n, r in R if any(e["picto"] in SNOW for e in r["ech"])]
    if wet_st:
        par_ech = [sum(r["ech"][i]["picto"] in WET for _, r in R) for i in range(len(ECHEANCES))]
        i_max = par_ech.index(max(par_ech))
        txt = (f"pluie sur {len(wet_st)} commune{'s' if len(wet_st) > 1 else ''} "
               f"({liste(wet_st)}), surtout {MOMENTS[i_max]}, avec des cumuls de {classe_pluie(rr_max)} mm "
               f"à {rr_max_n} sur 24 h.")
    elif rr_max >= 0.2:
        txt = f"quelques gouttes possibles localement (moins de 1 mm)."
    else:
        txt = "pas de précipitation significative."
    if orage_st:
        txt += f" Risque d'orage : {liste(orage_st)}."
    if neige_st:
        txt += f" Neige possible : {liste(neige_st)}."
    out.append("<b>Précipitations :</b> " + txt)

    # --- Températures
    tn = [(r["tn"], n) for n, r in R if r["tn"] is not None]
    tx = [(r["tx"], n) for n, r in R if r["tx"] is not None]
    if tn and tx:
        tn_lo, tn_hi = min(tn), max(tn)
        tx_lo, tx_hi = min(tx), max(tx)
        moy = rnd(sum(t for t, _ in tx) / len(tx))
        out.append(f"<b>Températures :</b> minimales de {tn_lo[0]} °C ({tn_lo[1]}) à {tn_hi[0]} °C ({tn_hi[1]}) ; "
                   f"maximales de {tx_lo[0]} °C ({tx_lo[1]}) à {tx_hi[0]} °C ({tx_hi[1]}), "
                   f"{moy} °C en moyenne.")

    # --- Vent
    g = [(r["gmax"], n, r["gmax_dir"]) for n, r in R if r["gmax"] is not None]
    if g:
        gm, gn, _ = max(g)
        med = sorted(x[0] for x in g)[len(g) // 2]
        if gm < 30:
            out.append("<b>Vent :</b> faible, rafales inférieures à 30 km/h.")
        else:
            d = vec_dir([(x[2], x[0]) for x in g])
            nom = DIR_FR[compass(d)] if d is not None else ""
            mistral = d is not None and (d >= 315 or d <= 22.5) and med >= 50
            de = "d'" if nom[:1] in "eo" else "de "
            txt = f"vent {de}{nom}{' (mistral)' if mistral else ''}, rafales courantes de {med} km/h, jusqu'à {gm} km/h à {gn}."
            fortes = [n for v, n, _ in g if v >= 60]
            if fortes and len(fortes) < N:
                txt += f" Rafales ≥ 60 km/h sur {liste(fortes)}."
            elif len(fortes) == N:
                txt += " Rafales ≥ 60 km/h sur l'ensemble des communes."
            out.append("<b>Vent :</b> " + txt)
    return out

# --------------------------------------------------- BULLETIN LITTÉRAIRE ----
NB = "\u00a0"                      # espace insécable
ZONES = {
    "la vallée du Rhône": ["Montjoyer", "Pierrelatte", "Pont-St-Esprit", "Bagnols/Cèze",
                           "Laudun", "Roquemaure", "Orange", "Avignon", "Beaucaire"],
    "les garrigues": ["Nîmes", "Uzès", "Remoulins", "Pouzilhac", "Verfeuil", "Sabran"],
    "le piémont cévenol": ["Lussan", "Barjac", "Alès"],
}
def _completer_zones():
    """Retire des zones les communes absentes de la liste et rattache chaque commune ajoutée à sa zone
    (celle indiquée dans communes.json, sinon celle de la commune la plus proche)."""
    coords = {n: (la, lo) for n, la, lo in STATIONS}
    for z in list(ZONES):
        ZONES[z] = [m for m in ZONES[z] if m in coords]
        if not ZONES[z]:
            del ZONES[z]
    connus = {m: z for z, mem in ZONES.items() for m in mem}
    for n, la, lo in STATIONS:
        if n in connus:
            continue
        voulu = ZONE_DEMANDEE.get(n, "").strip().lower()
        zone = next((z for z in ZONES if voulu and (voulu == z.lower() or voulu in z.lower())), None)
        if zone is None and connus:
            kx = math.cos(math.radians(la))
            proche = min(connus, key=lambda m: (coords[m][0] - la) ** 2 + ((coords[m][1] - lo) * kx) ** 2)
            zone = connus[proche]
        if zone is None:
            zone = "le secteur"
            ZONES.setdefault(zone, [])
        ZONES[zone].append(n)

_completer_zones()
CIRRUS = {2, 3, 5, 6, 8, 9, 11, 12, 14, 15, 17, 18, 20, 21}

def deg(v):
    return f"{rnd(v)}{NB}°C"

def plage(lo, hi):
    """« de 3 °C à 7 °C », ou « de 3 °C » si les deux valeurs sont identiques."""
    return f"de {deg(lo)}" if rnd(lo) == rnd(hi) else f"de {deg(lo)} à {deg(hi)}"

def et(noms):
    noms = list(noms)
    return noms[0] if len(noms) == 1 else ", ".join(noms[:-1]) + " et " + noms[-1]

def cap(s):
    return s[:1].upper() + s[1:]

def pluriel(zone):
    return zone.startswith("les ")

def lieu(noms):
    """« sur la vallée du Rhône », « du côté de Nîmes et Uzès », « sur l’ensemble du secteur »."""
    noms = list(dict.fromkeys(noms))
    n, tot = len(noms), sum(len(v) for v in ZONES.values())
    if n >= 0.8 * tot:
        return "sur l’ensemble du secteur"
    pleines = [z for z, mem in ZONES.items() if sum(m in noms for m in mem) >= 0.75 * len(mem)]
    couvert = {m for z in pleines for m in ZONES[z]} & set(noms)
    if pleines and len(couvert) >= 0.8 * n:
        reste = [m for m in noms if m not in couvert]
        txt = "sur " + et(pleines)
        return txt + (f", ainsi qu’à {et(reste)}" if reste else "")
    if n > 5:
        return f"sur de nombreuses communes, dont {et(noms[:3])}"
    return f"à {et(noms)}"

def cls(code):
    if code in (27, 28, 29, 30): return "orage"
    if code in SNOW: return "neige"
    if code in (23, 25, 31, 33): return "pluie"
    if code in FOG: return "brume"
    if code in (10, 11, 12): return "menace"
    return "sec"

def stats_ech(R, i):
    st = {"wet": [], "orage": [], "menace": [], "neige": [], "brume": []}
    idx, cir = [], 0
    for name, r in R:
        c = r["ech"][i]["picto"]; k = cls(c)
        if k in ("pluie", "orage", "neige"): st["wet"].append(name)
        if k in ("orage", "menace", "neige", "brume"): st[k].append(name)
        if k in ("sec", "menace") and c in SKY_OF:
            idx.append(SKY_OF[c]); cir += c in CIRRUS
    st["idx"] = sum(idx) / len(idx) if idx else 3.5
    st["cir"] = cir / len(idx) if idx else 0.0
    return st

def vent_ech(R, i):
    g = [(r["ech"][i]["gust"], r["ech"][i]["dir"], n) for n, r in R if r["ech"][i]["gust"] is not None]
    if not g:
        return None
    return {"mean": sum(x[0] for x in g) / len(g),
            "dir": vec_dir([(x[1], x[0]) for x in g if x[1] is not None]),
            "max": max(g, key=lambda x: x[0])}

def de_nom(d):
    nom = DIR_FR[compass(d)]
    return ("d’" if nom[0] in "eo" else "de ") + nom

def is_mistral(d, g):
    return d is not None and (d >= 315 or d <= 22.5) and g >= 45

def vent_nom(d, g):
    if g < 15:
        return "des brises légères"
    if is_mistral(d, g):
        return "un mistral modéré" if g < 55 else "un mistral soutenu" if g < 75 else "un mistral violent"
    fort = ("un vent faible" if g < 25 else "un vent modéré" if g < 40 else "un vent assez soutenu" if g < 55
            else "un vent soutenu" if g < 70 else "un vent fort" if g < 90 else "un vent violent")
    return fort + (" " + de_nom(d) if d is not None else "")

def ciel(st, rng):
    """Groupe nominal « un ciel … » (après « sous », « offrir »…)."""
    i, cir = st["idx"], st["cir"] >= 0.4
    if i < 0.6:
        return rng.choice(["un ciel d’un bleu presque limpide", "un ciel largement dégagé"]) if not cir else \
               rng.choice(["un ciel bleu, simplement voilé de cirrus", "un ciel dégagé, strié çà et là de nuages élevés"])
    if i < 1.4:
        return rng.choice(["un ciel peu nuageux", "un ciel où ne flottent que quelques nuages"]) if not cir else \
               "un ciel peu nuageux, légèrement voilé en altitude"
    if i < 2.4:
        return rng.choice(["un ciel partagé entre nuages et éclaircies",
                           "un ciel changeant, où les éclaircies alternent avec les passages nuageux"])
    if i < 3.4:
        return rng.choice(["un ciel très nuageux, qui ne laisse filtrer que de timides éclaircies",
                           "un ciel lourdement chargé"])
    return rng.choice(["un ciel couvert", "un plafond nuageux compact et uniforme"])

def niveau_tx(m):
    return ("une chaleur écrasante" if m >= 35 else "une chaleur marquée" if m >= 30
            else "des valeurs estivales" if m >= 25 else "une douceur agréable" if m >= 20
            else "des valeurs modérées" if m >= 15 else "une fraîcheur marquée" if m >= 10
            else "un temps froid" if m >= 5 else "un froid vif")

def lit_situation(R, S, V, rng):
    vs = [v for v in V if v]
    zone = "le Gard et la basse vallée du Rhône"
    out = []
    if vs:
        g = sum(v["mean"] for v in vs) / len(vs)
        d = vec_dir([(v["dir"], v["mean"]) for v in vs if v["dir"] is not None])
        if g < 20:
            out.append(rng.choice([f"Le vent s’efface et laisse {zone} sous l’emprise d’une circulation très faible.",
                                   f"Une atmosphère calme s’installe sur {zone}, presque sans souffle."]))
        elif is_mistral(d, g):
            out.append(rng.choice([f"Un flux de nord-ouest bien établi s’engouffre dans le couloir rhodanien : le mistral s’invite sur {zone}.",
                                   f"Le mistral dévale le couloir rhodanien et balaie {zone}."]))
        elif d is not None and 100 <= d <= 200 and g >= 25:
            out.append(f"Un flux de sud-est, le « marin », s’établit sur {zone} en apportant l’humidité de la Méditerranée.")
        else:
            q = "faible" if g < 25 else "modéré" if g < 40 else "assez soutenu" if g < 55 else "soutenu" if g < 70 else "fort"
            out.append(f"Un flux {q} {de_nom(d) if d is not None else 'variable'} s’établit sur {zone}.")
    N = len(R)
    wet_any = {n for s in S for n in s["wet"]}
    rrmax = max([r["rr"] for _, r in R if r["rr"] is not None] or [0])
    idx = sum(s["idx"] for s in S) / len(S)
    orage = {n for s in S for n in s["orage"]}
    i0, i2 = S[0]["idx"], S[2]["idx"]
    if not wet_any and rrmax < 0.5:
        if i0 - i2 >= 1.2:
            out.append("Le temps sera sec, avec un début de journée gris avant de larges éclaircies.")
        elif i2 - i0 >= 1.2:
            out.append("Le temps sera sec, mais le soleil du matin cédera peu à peu la place aux nuages.")
        else:
            out.append("Le temps sera sec et " + ("largement ensoleillé." if idx < 0.8 else
                       "alternera éclaircies et nuages." if idx < 1.8 else "gris, le soleil devant composer avec des nuages nombreux."))
    elif len(wet_any) < 0.3 * N:
        out.append("Le temps reste globalement sec, mais quelques ondées viendront perturber la journée" +
                   (", parfois orageuses." if orage else "."))
    else:
        out.append("Le temps se montre franchement instable" + (", avec des orages sur le secteur." if orage else ", avec de la pluie sur une bonne partie du secteur."))
    return " ".join(out)

def lit_matin(R, S, V, rng):
    s, out = S[0], []
    share = len(s["wet"]) / len(R)
    if share >= 0.6:
        out.append(f"Le jour se lève sous un ciel bas et pluvieux, la pluie s’installant {lieu(s['wet'])}.")
    else:
        t = rng.choice(["Le jour se lève sous {c}", "L’aube se dessine sous {c}",
                        "Les premières lueurs du jour éclairent {c}"]).format(c=ciel(s, rng))
        if s["brume"]:
            t += f", avec des brumes ou des brouillards {lieu(s['brume'])}"
        out.append(t + ".")
        if s["wet"]:
            out.append(("Quelques gouttes ou ondées isolées" if share < 0.15 else "Des ondées")
                       + f" se manifestent {lieu(s['wet'])}.")
        if s["orage"]:
            out.append(f"Le ciel gronde déjà {lieu(s['orage'])}.")
    T = [(r["ech"][0]["t"], n) for n, r in R if r["ech"][0]["t"] is not None]
    if T:
        lo, hi, m = min(T), max(T), sum(t for t, _ in T) / len(T)
        q = ("un matin glacial, avec du gel presque partout" if m < 0 else "un matin froid, propice à la gelée blanche dans les points bas" if m < 3
             else "un matin frais" if m < 8 else "un matin doux" if m < 13 else "un matin tiède" if m < 19
             else "un matin déjà chaud" if m < 25 else "un matin d’une chaleur déjà lourde")
        if lo[0] == hi[0]:
            out.append(f"À 8{NB}h, le thermomètre affiche {deg(lo[0])} partout{NB}: {q}.")
        else:
            out.append(f"À 8{NB}h, le thermomètre affiche de {deg(lo[0])} ({lo[1]}) à {deg(hi[0])} ({hi[1]}), "
                       f"soit {deg(rnd(m))} en moyenne{NB}: {q}.")
    tn = [(r["tn"], n) for n, r in R if r["tn"] is not None]
    if tn:
        gel = [n for v, n in tn if v <= 0]
        trop = [n for v, n in tn if v >= 20]
        if gel:
            mn = min(tn)
            mx = max(v for v, _ in tn if v <= 0)
            out.append(f"En fin de nuit, le gel a pu s’installer {lieu(gel)}, avec des minimales "
                       + (f"voisines de {deg(mn[0])}." if rnd(mn[0]) == rnd(mx) else f"descendant jusqu’à {deg(mn[0])} à {mn[1]}."))
        elif trop:
            out.append(f"La nuit aura été tropicale {lieu(trop)}, sans que les minimales ne passent sous 20{NB}°C.")
    v = V[0]
    if v:
        if v["mean"] < 15:
            out.append("Le vent est quasi nul, tout au plus quelques brises légères.")
        else:
            out.append(f"{cap(vent_nom(v['dir'], v['mean']))} " + rng.choice(["souffle dès le lever", "se fait déjà sentir au lever"])
                       + f", avec des rafales d’environ {r10(v['mean'])}{NB}km/h en moyenne.")
    return " ".join(out)

def lit_apres_midi(R, S, V, rng):
    out = []
    d_idx = S[2]["idx"] - S[0]["idx"]
    wet12, wet16 = S[1]["wet"], S[2]["wet"]
    union = list(dict.fromkeys(wet12 + wet16))
    if len(S[2]["wet"]) / len(R) >= 0.6:
        out.append("L’après-midi s’écoule sous un ciel bas et pluvieux.")
    elif d_idx >= 0.8:
        out.append(rng.choice(["Les nuages gagnent peu à peu du terrain", "Le ciel se charge progressivement"])
                   + f", pour offrir en fin d’après-midi {ciel(S[2], rng)}.")
    elif d_idx <= -0.8:
        out.append(rng.choice(["Les nuages s’effilochent et laissent place à de belles éclaircies",
                               "Le ciel se déchire peu à peu"]) + f", si bien que la journée s’achève sous {ciel(S[2], rng)}.")
    else:
        calme = S[2]["idx"] < 1.8 and not union
        out.append(rng.choice([f"L’après-midi s’écoule sous {ciel(S[2], rng)}, dans la continuité de la matinée.",
                               f"Rien ne vient troubler la quiétude du ciel : l’après-midi se déroule sous {ciel(S[2], rng)}."]
                              if calme else [f"L’après-midi s’écoule sous {ciel(S[2], rng)}, dans la continuité de la matinée."]))
    if union and len(S[2]["wet"]) / len(R) < 0.6:
        quand = ("dès la mi-journée, avant de se calmer" if len(wet12) > len(wet16) + 1 else
                 "en cours d’après-midi" if len(wet16) > len(wet12) + 1 else "tout au long de l’après-midi")
        out.append(("Quelques ondées isolées" if len(union) <= 3 else "Des ondées")
                   + f" se développent {lieu(union)} {quand}.")
    orage = list(dict.fromkeys(S[1]["orage"] + S[2]["orage"]))
    menace = [n for n in dict.fromkeys(S[1]["menace"] + S[2]["menace"]) if n not in orage]
    if orage:
        out.append(f"Des orages éclatent {lieu(orage)}, accompagnés de pluies parfois soutenues.")
    elif menace:
        out.append(f"Des nuages à développement orageux ne sont pas exclus {lieu(menace)}.")
    TX = [(r["tx"], n) for n, r in R if r["tx"] is not None]
    T8 = [r["ech"][0]["t"] for _, r in R if r["ech"][0]["t"] is not None]
    if TX:
        lo, hi, m = min(TX), max(TX), sum(t for t, _ in TX) / len(TX)
        delta = rnd(m - sum(T8) / len(T8)) if T8 else None
        if rnd(lo[0]) == rnd(hi[0]):
            t = f"Les maximales plafonnent à {deg(lo[0])}, {niveau_tx(m)}"
        else:
            t = rng.choice([f"Les maximales s’échelonnent de {deg(lo[0])} ({lo[1]}) à {deg(hi[0])} ({hi[1]})",
                            f"Le thermomètre culmine entre {deg(lo[0])} ({lo[1]}) et {deg(hi[0])} ({hi[1]})"])
            t += f", soit {deg(m)} en moyenne, {niveau_tx(m)}"
        if delta is not None:
            t += (f". Le mercure gagne {delta} degrés depuis le lever, une belle amplitude diurne" if delta >= 10 else
                  f". Le mercure ne progresse que de {max(delta, 0)} degrés depuis le lever, une journée peu contrastée" if delta <= 3 else
                  f". Le mercure progresse de {delta} degrés depuis le lever")
        out.append(t + ".")
        zm = {z: sum(r["tx"] for n, r in R if n in mem and r["tx"] is not None) /
                 max(1, sum(1 for n, r in R if n in mem and r["tx"] is not None)) for z, mem in ZONES.items()}
        hot, cold = max(zm, key=zm.get), min(zm, key=zm.get)
        if zm[hot] - zm[cold] >= 1.5:
            out.append(f"C’est {hot} qui affiche les valeurs les plus élevées, tandis que {cold} "
                       f"{'restent' if pluriel(cold) else 'reste'} en retrait.")
    v1, v2 = V[1], V[2]
    if V[0] and (v1 or v2):
        vv = v2 or v1
        g0, g1 = V[0]["mean"], vv["mean"]
        pic = vv["max"]
        if g1 >= 15 or g0 >= 15:
            pointe = f", avec des pointes à {r10(pic[0])}{NB}km/h à {pic[2]}" if pic[0] >= g1 + 8 else ""
            if g1 >= 1.2 * g0 and g1 >= 25:
                t = (f"Le vent se renforce{NB}: {vent_nom(vv['dir'], g1)}, avec des rafales d’environ "
                     f"{r10(g1)}{NB}km/h en moyenne" + (f" et des pointes à {r10(pic[0])}{NB}km/h à {pic[2]}" if pointe else ""))
            elif g1 <= 0.8 * g0:
                t = f"Le vent mollit progressivement, les rafales ne dépassant guère {r10(g1)}{NB}km/h en moyenne en fin de journée"
            else:
                t = f"Le vent se maintient{NB}: {vent_nom(vv['dir'], g1)}{pointe}"
            if V[0]["dir"] is not None and vv["dir"] is not None and min(abs(V[0]["dir"] - vv["dir"]), 360 - abs(V[0]["dir"] - vv["dir"])) >= 60 and g1 >= 20:
                t += f", en tournant au secteur {DIR_FR[compass(vv['dir'])]}"
            out.append(t + ".")
    return " ".join(out)

def lit_resume(R, S, V, rng):
    out = []
    tn = [r["tn"] for _, r in R if r["tn"] is not None]
    tx = [r["tx"] for _, r in R if r["tx"] is not None]
    rr = [(r["rr"], n) for n, r in R if r["rr"] is not None]
    gm = [(r["gmax"], n) for n, r in R if r["gmax"] is not None]
    bits = []
    if tn and tx:
        bits.append(f"des minimales {plage(min(tn), max(tn))} et des maximales {plage(min(tx), max(tx))}")
    rrmax = max(rr) if rr else (0, "")
    cl = classe_pluie(rrmax[0])
    bits.append((f"des cumuls de pluie sur 24{NB}h supérieurs à 200{NB}mm à {rrmax[1]}" if cl == "> 200"
                 else f"des cumuls de pluie sur 24{NB}h de {cl}{NB}mm à {rrmax[1]}") if rrmax[0] > 1 else
                "quelques gouttes sans conséquence" if rrmax[0] >= 0.1 else "aucune pluie")
    if gm:
        g = max(gm)
        bits.append(f"des rafales maximales de {g[0]}{NB}km/h à {g[1]}")
    out.append("La journée apporte " + ", ".join(bits[:-1]) + " et " + bits[-1] + "." if len(bits) > 1 else "")
    orage = any(s["orage"] for s in S)
    gmax = max(gm)[0] if gm else 0
    idx = sum(s["idx"] for s in S) / len(S)
    wet_any = {n for s in S for n in s["wet"]}
    if gmax >= 90:
        out.append("Ces rafales justifient la plus grande prudence : arbres, chantiers et routes exposées sont à surveiller.")
    elif orage or rrmax[0] >= 30:
        out.append("Les orages et les fortes pluies appellent à la vigilance, notamment près des cours d’eau sujets aux crues rapides.")
    elif gmax >= 70:
        out.append("Ces rafales appellent à la prudence sur les routes exposées et pour tout ce qui est mal arrimé.")
    elif tx and sum(tx) / len(tx) >= 35:
        out.append("Cette chaleur appelle à la prudence : hydratation, ombre et repos aux heures les plus chaudes seront de mise.")
    elif tx and sum(tx) / len(tx) >= 30 and not wet_any:
        out.append("Une journée chaude et sèche : pensez à vous hydrater et à limiter l’effort en milieu d’après-midi.")
    elif tx and sum(tx) / len(tx) < 5:
        out.append("Un froid vif s’installe : mieux vaut bien se couvrir, surtout aux heures matinales.")
    elif wet_any:
        out.append("Le parapluie sera de sortie par moments : les ondées resteront toutefois de courte durée.")
    elif S[0]["idx"] - S[2]["idx"] >= 1.2:
        out.append("Un matin voilé, puis un après-midi lumineux : la patience sera récompensée.")
    elif S[2]["idx"] - S[0]["idx"] >= 1.2:
        out.append("Mieux vaut profiter du soleil du matin : l’après-midi sera plus gris.")
    elif idx < 0.8 and gmax >= 55:
        out.append("Une belle journée lumineuse, mais où le vent rappellera qu’il est maître des lieux.")
    elif idx < 0.8:
        out.append("Une journée lumineuse, à passer dehors sans hésiter.")
    elif idx < 1.8:
        out.append("Une journée agréable, où le soleil saura se faire désirer sans jamais disparaître.")
    else:
        out.append("Une journée grise, mais clémente.")
    return " ".join(x for x in out if x)

def _md_inline(txt):
    """Texte → HTML sûr ; **gras** et *italique* seulement."""
    txt = hesc(txt, quote=False)
    txt = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", txt)
    return re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<i>\1</i>", txt)

def bulletin_manuel(d):
    """Bulletin écrit à la main dans bulletin.txt (à côté de previ.py). None s'il n'y a pas de fichier ou s'il est vide.
    Format : paragraphes séparés par une ligne vide ; « # Titre » ; « ## Le matin » en tête de paragraphe pour un intertitre ;
    « > note » pour une ligne discrète ; première ligne facultative « date : AAAA-MM-JJ » (ou JJ/MM/AAAA) :
    si elle ne correspond pas au jour de la page, un message neutre remplace le texte."""
    f = Path(__file__).with_name("bulletin.txt")
    if not f.exists():
        return None
    brut = f.read_bytes()
    try:
        texte = brut.decode("utf-8-sig")
    except UnicodeDecodeError:
        texte = brut.decode("cp1252", "replace")
    if not texte.strip():
        return None
    lignes = texte.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cible = None
    i = next((k for k, l in enumerate(lignes) if l.strip()), None)
    m = re.match(r"^\s*(?:date|pour(?:\s+le)?)\s*:\s*(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})\s*$", lignes[i], re.I) if i is not None else None
    if m:
        try:
            v = m.group(1)
            cible = date.fromisoformat(v) if "-" in v else date(int(v[-4:]), int(v.split("/")[1]), int(v.split("/")[0]))
        except ValueError:
            print(f"Avertissement : date illisible dans bulletin.txt ({m.group(1)}), ignorée.", file=sys.stderr)
        del lignes[i]
    titre = f"Bulletin météo · {cap(JOURS[d.weekday()])} {d.day} {MOIS[d.month-1]}"
    if cible is not None and cible != d:
        print(f"bulletin.txt est daté du {cible} mais la page est celle du {d} : texte non affiché.", file=sys.stderr)
        return (f'<article class="lit"><h2>{titre}</h2><p>Le bulletin de ce jour n’a pas encore été rédigé.</p></article>')
    parties = []
    for bloc in re.split(r"\n\s*\n", "\n".join(lignes).strip()):
        ls = [l.strip() for l in bloc.split("\n") if l.strip()]
        if ls and ls[0].startswith("# "):
            titre = hesc(ls[0][2:].strip(), quote=False)
            ls = ls[1:]
        if not ls:
            continue
        if ls[0].startswith("## "):
            lab = ls[0][3:].strip().rstrip(".:") + "."
            parties.append(f'<p><span class="lh">{_md_inline(lab)}</span> {_md_inline(" ".join(ls[1:]))}</p>')
        elif ls[0].startswith(">"):
            parties.append('<p class="note">' + _md_inline(" ".join(l.lstrip("> ").strip() for l in ls)) + "</p>")
        else:
            parties.append(f'<p>{_md_inline(" ".join(ls))}</p>')
    if not parties:
        return None
    return f'<article class="lit"><h2>{titre}</h2>' + "".join(parties) + "</article>"

def bulletin_du_jour(rows, d):
    """Le texte de bulletin.txt s'il existe, sinon le bulletin automatique."""
    try:
        man = bulletin_manuel(d)
        if man is not None:
            return man
    except Exception as e:                                   # ne jamais bloquer la page
        print(f"Avertissement : bulletin.txt ignoré ({type(e).__name__} {e}).", file=sys.stderr)
    return bulletin_litteraire(rows, d)

def bulletin_litteraire(rows, d):
    """Bulletin rédigé (situation, matin, après-midi, résumé), varié d’un jour à l’autre."""
    try:
        R = [(n, r) for n, r, _ in rows]
        rng = random.Random(d.toordinal())
        S = [stats_ech(R, i) for i in range(3)]
        V = [vent_ech(R, i) for i in range(3)]
        parts = [("Situation.", lit_situation(R, S, V, rng)), ("Le matin.", lit_matin(R, S, V, rng)),
                 ("L’après-midi.", lit_apres_midi(R, S, V, rng)), ("En résumé.", lit_resume(R, S, V, rng))]
        titre = f"{cap(JOURS[d.weekday()])} {d.day} {MOIS[d.month-1]}"
        corps = "".join(f'<p><span class="lh">{t}</span> {x}</p>' for t, x in parts if x)
        return (f'<article class="lit"><h2>Bulletin météo · {titre}</h2>{corps}'
                '<p class="note">Bulletin rédigé automatiquement à partir de la moyenne des modèles AROME HD et ICON-CH1. '
                'Il ne remplace ni les prévisions ni la vigilance de Météo-France.</p></article>')
    except Exception as e:                                  # ne jamais bloquer la page
        print(f"Bulletin littéraire ignoré : {type(e).__name__} {e}", file=sys.stderr)
        return ""

# ------------------------------------------------------------ CARTE -------
TABS = ('<nav class="tabs"><button data-v="tableau" class="on">Tableau</button><button data-v="carte">Carte</button>'
        '<button data-v="tendance">Tendance</button>'
        '<span class="tsep" id="tsep" hidden></span>'
        '<div class="mapbar" id="mapbar" hidden><button data-m="0" class="on">8 h</button><button data-m="1">12 h</button>'
        '<button data-m="2">16 h</button><button data-m="3">Synthèse 24 h</button></div></nav>')
MAPCTL = ('<div class="mapctl" id="mapctl" hidden><button type="button" id="b-dens" title="Taille des cadres de commune">Cadres : auto</button>'
          '<button type="button" id="b-fit" title="Revenir à la vue d’ensemble">Tout voir</button></div>')

MAP_TEMPLATE = r"""<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css">
<style>
.tabs{display:flex;gap:8px;margin:0;flex-wrap:wrap;align-items:center}
.tsep{width:1px;height:24px;background:var(--line);margin:0 4px}
.tsep[hidden],.mapbar[hidden],.mapctl[hidden]{display:none}
.mapctl{display:flex;flex-direction:row;gap:6px;flex:none;margin-left:auto;align-self:flex-end}
.tabs button,.mapbar button,.mapctl button{background:#0f2a55;color:var(--mut);border:1px solid var(--line);border-radius:999px;
  padding:6px 18px;font-size:13px;cursor:pointer;font-family:inherit}
.tabs button.on,.mapbar button.on{background:var(--acc);color:#06203a;border-color:var(--acc);font-weight:600}
.mapbar{display:flex;gap:6px;flex-wrap:wrap}
body.vue-carte{height:100vh;overflow-x:hidden;overflow-y:auto;display:flex;flex-direction:column;padding:8px 14px 10px}
body.vue-carte .banner{margin:0 0 6px;flex:none}
body.vue-carte .banner .logo{display:none}
body.vue-carte .bl{flex:1;max-width:none;flex-direction:row;align-items:center;gap:22px}
body.vue-carte .tl h1{font-size:17px;white-space:nowrap}
body.vue-carte .tl .sub{display:none}
body.vue-carte #vue-carte{flex:1 0 auto;min-height:0}
body.vue-carte footer{display:none}
#mapwrap{height:100%;display:grid;grid-template-columns:400px auto;grid-template-rows:auto minmax(0,1fr);gap:8px 18px;
  justify-content:center;align-content:start}
.logo-map{grid-column:2;grid-row:1;justify-self:center;height:76px;width:auto;border-radius:8px;
  box-shadow:0 2px 12px rgba(0,0,0,.5);border:1px solid var(--line)}
#bulside{grid-column:1;grid-row:1 / span 2;min-height:0;display:flex;flex-direction:column;gap:6px}
#map{grid-column:2;grid-row:2;width:var(--W,var(--S,860px));height:var(--H,var(--S,860px));border-radius:10px;border:1px solid var(--line);
  background:#0b1d3a;position:relative;overflow:hidden}
.bulfoot{flex:none;font-size:11px;color:var(--mut);line-height:1.5}.bulfoot a{color:var(--acc)}
@media (max-width:1100px){
  body.vue-carte{height:auto;overflow:auto;display:block}
  #mapwrap{display:flex;flex-direction:column;align-items:center;height:auto}
  #bulside{order:3;width:100%;max-width:700px}.logo-map{height:64px}
}
#map.leaflet-container{background:#0b1d3a;font-family:inherit}
.mkw{background:none;border:0}
.tuiles-sombres{filter:url(#fond-sombre)}
.leaflet-control-layers,.leaflet-bar a{background:#0f2a55;color:#e8f0ff;border-color:#2f5aa0}
.leaflet-control-layers{border:1px solid #2f5aa0;font-family:inherit;font-size:12px}
.leaflet-control-attribution{background:rgba(9,25,52,.75)!important;color:#9db8e6!important}
.leaflet-control-attribution a{color:#4fc3f7!important}
.mk{position:absolute;left:0;right:0;bottom:0;box-sizing:border-box;display:flex;flex-direction:column;align-items:center;
  background:rgba(9,25,52,.86);border:1px solid #2f5aa0;border-radius:11px;color:#e8f0ff;line-height:1.15;
  text-align:center;box-shadow:0 2px 9px rgba(0,0,0,.6);padding:5px 5px 6px}
.mk .mn{font-size:12.5px;font-weight:600;line-height:16px;color:#d6e5ff;max-width:100%;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.mk .mi{height:46px;margin:3px 0 2px;display:flex;align-items:center;justify-content:center}
.mk .pic{height:44px;width:auto}.mk .emo{font-size:36px;line-height:44px}
.mk .mt b{font-size:22px;font-weight:700}.mk .mt.tx b{font-size:24px;font-weight:800;color:#ff1f1f}
.mk .mt.tn b{font-size:15px;font-weight:700;color:#4dc3ff}
.mk .mr.z{opacity:.4}
.mk .mr{font-size:11px;color:#9ad0ff;white-space:nowrap;margin-top:1px}
.mk .mg{display:flex;align-items:center;justify-content:center;gap:4px;font-size:11px;color:#cfe0ff;white-space:nowrap;margin-top:2px}
.mk .mg b{font-size:14px;color:#fff}.mk .mg i{font-style:normal;color:#8fd3ff}
.mk .ar{flex:none;display:block}
.mk .row{display:flex;align-items:center;justify-content:center;gap:5px;margin:2px 0}
.mk .tt{display:flex;flex-direction:column;align-items:center;line-height:1.05}
.mk.sm{padding:3px 4px 4px;border-radius:9px}
.mk.sm .mn{font-size:11.5px;line-height:14px}
.mk.sm .mi{height:30px;margin:0}.mk.sm .pic{height:30px}.mk.sm .emo{font-size:24px;line-height:30px}
.mk.sm .mt b{font-size:18px}.mk.sm .mt.tx b{font-size:19px}.mk.sm .mt.tn b{font-size:13px}
.mk.sm .mr{font-size:9.5px;margin-top:0}
.mk.sm .mg{font-size:10px;margin-top:1px;gap:3px}.mk.sm .mg b{font-size:12.5px}
.mk.sm .ar{width:18px;height:18px}
.mk.xs{padding:2px 3px 3px;border-radius:8px}
.mk.xs .mn{font-size:10.5px;line-height:12px}
.mk.xs .row{gap:3px;margin:1px 0}
.mk.xs .mi{height:24px}.mk.xs .pic{height:24px}.mk.xs .emo{font-size:19px;line-height:24px}
.mk.xs .mt b{font-size:15px}.mk.xs .mt.tx b{font-size:16px}.mk.xs .mt.tn b{font-size:11px}
.mk.xs .mr{font-size:8.5px}
.mk.xs .mg{font-size:9px;gap:2px;margin-top:0}.mk.xs .mg b{font-size:11px}
.mk.xs .ar{width:14px;height:14px}
.mk.ph{padding:2px 3px 3px;border-radius:7px}
.mk.ph .mn{font-size:9.5px;line-height:10.5px;white-space:normal;overflow:visible;text-overflow:clip;overflow-wrap:anywhere;min-height:11px}
.mk.ph .row{gap:2px;margin:1px 0}
.mk.ph .mi{height:22px}.mk.ph .pic{height:22px}.mk.ph .emo{font-size:17px;line-height:22px}
.mk.ph .mt b{font-size:14px}.mk.ph .mt.tx b{font-size:14px}.mk.ph .mt.tn b{font-size:10px}.mk.ph .u{display:none}
.mk.ph .mr{font-size:8px}
.mk.ph .mg{font-size:8.5px;gap:2px;margin-top:0}.mk.ph .mg b{font-size:10.5px}
.mk.ph .ar{width:12px;height:12px}
.atmo-hint{display:none;color:var(--mut);font-size:11.5px;margin:0 0 4px}
.mk .wv{text-align:left;line-height:1.2}
#map.fb{background:radial-gradient(circle at 50% 40%,#12305f,#0a1c3b 75%)}
.fbx{position:absolute;left:0;top:0;right:0;bottom:0}
.fbm{position:absolute;transform:translate(-50%,-100%);width:104px;z-index:2}
.fbl{position:absolute;left:0;top:0;pointer-events:none}
.fbm .mk{position:relative}
.fbnote{position:absolute;left:10px;bottom:6px;font-size:11px;color:var(--mut)}
.mk{cursor:pointer}
th.n.clk{cursor:pointer}th.n.clk:hover{color:var(--acc);text-decoration:underline}
.atmo-bg{position:fixed;left:0;top:0;right:0;bottom:0;background:rgba(3,10,25,.76);z-index:9999;
  display:flex;align-items:center;justify-content:center;padding:12px}
.atmo-bg[hidden]{display:none}
.atmo-box{position:relative;width:100%;max-width:1200px;max-height:96vh;overflow:auto;
  background:linear-gradient(180deg,#12305f,#0b1d3f);border:1px solid #2f5aa0;border-radius:12px;
  padding:14px 18px 12px;box-shadow:0 10px 40px rgba(0,0,0,.6)}
.atmo-box h3{margin:0 44px 6px 0;font-size:20px;color:#fff;font-weight:600}
.atmo-box h3 span{color:var(--acc);font-weight:500;font-size:14px}
.atmo-box h3 .sp{font-style:normal}
.atmo-x{position:absolute;right:10px;top:8px;width:34px;height:34px;border-radius:50%;border:1px solid var(--line);
  background:#0f2a55;color:#e8f0ff;font-size:20px;line-height:1;cursor:pointer}
.atmo-x:hover{background:var(--acc);color:#06203a}

#bulside .lit{margin:0;padding:16px 18px 10px;flex:1;min-height:0;overflow:auto}
#bulside .lit h2{font-size:18px;margin-bottom:8px}
#bulside .lit p{font-size:14.5px;line-height:1.6;text-align:left;hyphens:manual}
#bulside .lit p.note{font-size:12px;line-height:1.5}
.lit{margin-top:16px;background:linear-gradient(180deg,#112b55,#0d2147);border:1px solid var(--line);
  border-left:4px solid var(--acc);border-radius:10px;padding:16px 24px 10px;
  font-family:Georgia,"Times New Roman",serif}
.lit h2{margin:0 0 6px;font-size:18px;font-weight:600;color:#fff;letter-spacing:.3px}
.lit p{margin:9px 0;font-size:15.5px;line-height:1.65;color:#e3ecff;text-align:justify;hyphens:auto}
.lit .lh{color:var(--acc);font-variant:small-caps;font-weight:700;letter-spacing:.6px;margin-right:4px}
.lit p.note{font-size:11.5px;color:var(--mut);font-style:italic;text-align:left;margin-top:12px;
  font-family:"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
@media (max-width:760px){
  body.vue-carte{padding:8px 8px 12px}
  body.vue-carte .tl h1{white-space:normal;font-size:16px}
  body.vue-carte .banner{flex-wrap:wrap;gap:6px}
  body.vue-carte .bl{flex:1 1 100%;flex-direction:column;align-items:flex-start;gap:4px}
  body.vue-carte .mapctl{margin-left:0;width:100%;justify-content:flex-end}
  #mapwrap{gap:8px}
  .logo-map{height:46px}
  #bulside{max-width:none;width:100%}
  #b-dens{display:none}
  .atmo-bg{padding:6px;align-items:flex-start}
  .atmo-box{padding:10px 10px 8px;max-height:97vh;width:100%;min-width:0;box-sizing:border-box}
  #atmo-svg{max-width:100%}
  .atmo-box h3{font-size:17px}.atmo-box h3 span{display:block;margin-top:2px}.atmo-box h3 .sp{display:none}
  .atmo-hint{display:block}
  #atmo-svg{overflow-x:auto;-webkit-overflow-scrolling:touch}
  #atmo-svg svg{min-width:880px}
}
</style>
<svg width="0" height="0" style="position:absolute" aria-hidden="true"><filter id="fond-sombre" color-interpolation-filters="sRGB"><feColorMatrix type="matrix" values="-0.2551 -0.8582 -0.0866 0.0000 1.2392 -0.2750 -0.9250 -0.0934 0.0000 1.3953 -0.2778 -0.9345 -0.0943 0.0000 1.5184 0.0000 0.0000 0.0000 1.0000 0.0000"/></filter></svg>
<section id="vue-carte" hidden>
  <div id="mapwrap">
    <img class="logo-map" src="logo.jpg" alt="Météo-Midi · La météo dans le Gard rhodanien" onerror="this.style.display='none'">
    <aside id="bulside">
  __BULLETIN__
      <div class="bulfoot">Édité le __EDITE__ · Pictogrammes © <a href="https://content.meteoblue.com/en/research-education/specifications/standards/symbols-and-pictograms">meteoblue</a> · Fond de carte © OpenStreetMap contributors</div>
    </aside>
    <div id="map"></div>
  </div>
</section>
<div id="atmo" class="atmo-bg" hidden>
  <div class="atmo-box" role="dialog" aria-modal="true" aria-labelledby="atmo-t">
    <button class="atmo-x" type="button" aria-label="Fermer">×</button>
    <h3 id="atmo-t"></h3>
    <div class="atmo-hint">↔ Faites glisser le graphique pour voir toutes les heures</div>
    <div id="atmo-svg"></div>
  </div>
</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<script>
(function(){
  var D = __DATA__;
  var mode = 0, map = null, inited = false, mk = [], lines = [], FB = null;
  var DENS = {ph:{w:70, h:[68,68,68,84]}, xs:{w:80, h:[62,62,62,82]}, sm:{w:92, h:[82,82,82,100]}, lg:{w:104, h:[136,136,136,170]}}, pref = 'auto', curD = 'sm', BOUNDS = null;
  function isPhone(){ return window.innerWidth <= 760; }
  function wantDens(){
    if (isPhone()) return 'ph';                 // smartphone : cadres miniatures
    if (pref === 'compact') return 'sm';
    if (pref === 'full') return 'lg';
    if (!inited) return 'sm';
    var vp = viewport(), P = anchorPts();       // vue d'ensemble : cadres détaillés si la grille les accepte ; zoomé : selon le zoom
    if (allInside(P, vp)) {                      // du plus lisible au plus compact, selon la place disponible
      var ordre = ['lg', 'sm'];
      for (var k = 0; k < ordre.length; k++) if (gridPlan(P.length, vp, DENS[ordre[k]].w, DENS[ordre[k]].h[mode])) return ordre[k];
      return 'xs';
    }
    return (map && map.getZoom() >= 10.75) ? 'lg' : 'sm';
  }
  function dims(){ var d = DENS[curD]; return {w:d.w, h:d.h[mode]}; }
  function $(s){return document.querySelector(s);}
  function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;');}
  function gcls(g){return g==null?'':(g>=80?'w3':g>=60?'w2':g>=40?'w1':'');}
  function T(v){return v==null?'–':'<b>'+v+'<span class="u">°C</span></b>';}
  function arrow(dd, g){                       // flèche épaisse, orientée vers où souffle le vent, colorée selon la rafale
    if (g == null || dd == null) return '';
    return '<svg class="ar" viewBox="-12 -12 24 24" width="24" height="24" aria-hidden="true"><g transform="rotate('+Math.round((dd+180)%360)+')">'
      + '<path d="M0,-11 L9.5,-1 L3.8,-1 L3.8,11 L-3.8,11 L-3.8,-1 L-9.5,-1 Z" fill="'+wcol(g)+'" stroke="#06142b" stroke-width="1.3" stroke-linejoin="round"/></g></svg>';
  }
  function wind(g, d, dd){
    if (g == null) return '<div class="mg">–</div>';
    return '<div class="mg">'+arrow(dd, g)+'<span><b>'+g+'</b>'+(curD === 'ph' ? '' : ' km/h')+'</span></div>';
  }
  function card(c){
    var sm = curD !== 'lg', cl = curD === 'ph' ? 'mk ph' : curD === 'xs' ? 'mk xs' : sm ? 'mk sm' : 'mk';
    var name = '<div class="mn">'+esc(c.name)+'</div>';
    if (mode < 3) {
      var e = c.ech[mode], ic = '<div class="mi">'+(D.icons[e.p]||'')+'</div>', tt = '<div class="mt">'+T(e.t)+'</div>';
      return '<div class="'+cl+'">'+name+(sm ? '<div class="row">'+ic+tt+'</div>' : ic+tt)+wind(e.g, e.d, e.dd)+'</div>';
    }
    var rr = '<div class="mr'+((c.rr!=null && c.rr>=0.1) ? '' : ' z')+'">'+(c.rc||'0')+' mm</div>';   // toujours présente : cadres de même hauteur
    var ic2 = '<div class="mi">'+(D.icons[c.ech[1].p]||'')+'</div>', tx = '<div class="mt tx">'+T(c.tx)+'</div>', tn = '<div class="mt tn">'+T(c.tn)+'</div>';
    return '<div class="'+cl+'">'+name+(sm ? '<div class="row">'+ic2+'<div class="tt">'+tx+tn+'</div></div>' : ic2+tx+tn)+rr+wind(c.gmax, c.gd, c.gdd)+'</div>';
  }
  var CONT = {top:14, right:14, bottom:30, left:60};
  function setCont(){ var ph = isPhone(); CONT.top = ph ? 8 : 14; CONT.right = ph ? 8 : 14; CONT.bottom = ph ? 44 : 30; CONT.left = ph ? 8 : 60; }   // marges de la carte : commandes à gauche, attribution en bas
  function viewport(){                           // zone visible (coordonnées « layer » de Leaflet, ou pixels de la boîte de repli)
    if (map) { var sz = map.getSize(), tl = map.containerPointToLayerPoint([0, 0]); return {x0: tl.x, y0: tl.y, w: sz.x, h: sz.y}; }
    var b = $('.fbx'); return {x0: 0, y0: 0, w: b ? b.clientWidth : 800, h: b ? b.clientHeight : 800};
  }
  function fbAnchors(vp){                        // repli sans fond de carte : projection simple, communes réparties dans la boîte
    var latc = (FB.a+FB.b)/2, lonc = (FB.x0+FB.x1)/2, kx = 111.32*Math.cos(latc*Math.PI/180), ky = 110.57;
    var L0 = CONT.left + 40, R0 = 40, T0 = 50, B0 = CONT.bottom + 30;
    var sc = Math.min((vp.w-L0-R0)/((FB.x1-FB.x0)*kx), (vp.h-T0-B0)/((FB.b-FB.a)*ky));
    var cx = L0 + (vp.w-L0-R0)/2, cy = T0 + (vp.h-T0-B0)/2;
    return D.communes.map(function(c){ return {x: cx + (c.lon-lonc)*kx*sc, y: cy - (c.lat-latc)*ky*sc}; });
  }
  function anchorPts(){
    if (!map) return fbAnchors(viewport());
    return D.communes.map(function(c){ var q = map.latLngToLayerPoint([c.lat, c.lon]); return {x: q.x, y: q.y}; });
  }
  function allInside(P, vp){
    return P.every(function(p){ return p.x >= vp.x0 + 10 && p.x <= vp.x0 + vp.w - 10 && p.y >= vp.y0 + 10 && p.y <= vp.y0 + vp.h - 10; });
  }
  // Mode « zoomé » : écarte les cadres qui se chevauchent. L'axe de séparation suit la géographie : si deux communes sont
  // surtout l'une au-dessus de l'autre, leurs cadres s'empilent (Laudun sous Bagnols) ; sinon ils se mettent côte à côte.
  function declutter(P, w, h, bnd){
    var gap = 6, n = P.length, C = P.map(function(p){ return {x: p.x, y: p.y - 8}; });
    for (var it = 0; it < 1500; it++) {
      var moved = false;
      for (var i = 0; i < n; i++) for (var j = i + 1; j < n; j++) {
        var dx = C[j].x - C[i].x, dy = C[j].y - C[i].y;
        var ox = (w + gap) - Math.abs(dx), oy = (h + gap) - Math.abs(dy);
        if (ox > 0 && oy > 0) {
          moved = true;
          var ax = P[j].x - P[i].x, ay = P[j].y - P[i].y;
          if (Math.abs(ay) / (h + gap) > Math.abs(ax) / (w + gap)) { var sy = (ay >= 0 ? 1 : -1) * oy / 2; C[i].y -= sy; C[j].y += sy; }
          else { var sx = (ax >= 0 ? 1 : -1) * ox / 2; C[i].x -= sx; C[j].x += sx; }
        }
      }
      for (i = 0; i < n; i++) {
        C[i].x += (P[i].x - C[i].x) * 0.006; C[i].y += ((P[i].y - 8) - C[i].y) * 0.006;
        if (bnd) {                               // cadre gardé dans la zone visible (sauf commune hors de l'écran)
          var v = bnd.vp, dedans = !v || (P[i].x > v.x0 - 40 && P[i].x < v.x1 + 40 && P[i].y > v.y0 - 40 && P[i].y < v.y1 + 40);
          if (dedans) { C[i].x = Math.min(Math.max(C[i].x, bnd.x0), bnd.x1); C[i].y = Math.min(Math.max(C[i].y, bnd.y0), bnd.y1); }
        }
      }
      if (!moved) break;
    }
    return C;
  }
  function gridPlan(n, vp, w, h){                // grille (colonnes x lignes) donnant les cases les plus spacieuses pour n cadres
    var gap = (w <= 70 ? 10 : 22), cand = [];
    for (var c = 1; c <= n; c++) {
      var r = Math.ceil(n / c), cw = (vp.w - CONT.left - CONT.right) / c, ch = (vp.h - CONT.top - CONT.bottom) / r;
      var ratio = Math.min(cw / (w + gap), ch / (h + gap));
      if (ratio >= 1) cand.push({c: c, r: r, cw: cw, ch: ch, ratio: ratio, vide: r * c - n});
    }
    if (!cand.length) return null;
    var maxR = Math.max.apply(null, cand.map(function(x){ return x.ratio; })), best = null;
    cand.forEach(function(x){
      var ok = isPhone() ? x.ratio >= 0.8 * maxR : x.ratio >= maxR - 0.02;      // smartphone : on tolère des cases un peu plus justes
      if (!ok) return;
      if (!best || (isPhone() ? (x.vide < best.vide || (x.vide === best.vide && x.ratio > best.ratio)) : (x.vide < best.vide))) best = x;
    });
    return best;
  }
  // Vue d'ensemble : les communes sont classées du nord au sud, réparties en rangées de même taille, puis ordonnées d'ouest en est
  // dans chaque rangée. Les cadres sont ainsi régulièrement espacés sur toute la carte et l'ordre géographique est toujours respecté
  // (par exemple Laudun, plus au sud, se retrouve sur la rangée sous Bagnols).
  function gridLayout(P, vp, g, h){
    var n = P.length, r = g.r, base = Math.floor(n / r), extra = n % r, pos = 0, C = new Array(n);
    var ordre = P.map(function(p, i){ return i; }).sort(function(a, b){ return P[a].y - P[b].y || P[a].x - P[b].x; });
    var largeur = vp.w - CONT.left - CONT.right;
    for (var row = 0; row < r; row++) {
      var ids = ordre.slice(pos, pos + base + (row < extra ? 1 : 0)); pos += ids.length;
      ids.sort(function(a, b){ return P[a].x - P[b].x; });
      var pas = largeur / ids.length;
      ids.forEach(function(i, k){
        C[i] = {x: vp.x0 + CONT.left + (k + 0.5) * pas, y: vp.y0 + CONT.top + (row + 0.5) * g.ch + h / 2};
      });
    }
    return C;
  }
  function icon(c){
    var q = dims();
    return L.divIcon({className:'mkw', html:card(c), iconSize:[q.w,q.h], iconAnchor:[q.w/2,q.h]});
  }
  function place(C, P, W, h){                    // positionne cadres et traits de rappel (du bord du cadre à la commune)
    var svg = '';
    D.communes.forEach(function(c, i){
      var ax = Math.min(Math.max(P[i].x, C[i].x - W/2), C[i].x + W/2), ay = Math.min(Math.max(P[i].y, C[i].y - h), C[i].y);
      var dedans = (ax === P[i].x && ay === P[i].y);
      if (map) {
        mk[i].setLatLng(map.layerPointToLatLng(L.point(C[i].x, C[i].y)));
        lines[i].setLatLngs(dedans ? [[c.lat, c.lon], [c.lat, c.lon]] : [[c.lat, c.lon], map.layerPointToLatLng(L.point(ax, ay))]);
      } else {
        mk[i].style.width = W + 'px'; mk[i].style.left = C[i].x + 'px'; mk[i].style.top = C[i].y + 'px';
        if (!dedans) svg += '<line x1="'+ax+'" y1="'+ay+'" x2="'+P[i].x+'" y2="'+P[i].y+'" stroke="#4fc3f7" stroke-opacity=".7"/>';
        svg += '<circle cx="'+P[i].x+'" cy="'+P[i].y+'" r="3.5" fill="#4fc3f7"/>';
      }
    });
    if (!map) { var s = $('.fbl'), b = $('.fbx'); s.setAttribute('width', b.clientWidth); s.setAttribute('height', b.clientHeight); s.innerHTML = svg; }
  }
  function layout(){
    if (!inited) return;
    var vp = viewport(), q = dims(), W = q.w, h = q.h, P = anchorPts(), C = null;
    var g = allInside(P, vp) ? gridPlan(P.length, vp, W, h) : null;
    if (g) C = gridLayout(P, vp, g, h);
    if (!C) C = declutter(P, W, h, {x0: vp.x0 + CONT.left + W/2, x1: vp.x0 + vp.w - CONT.right - W/2, y0: vp.y0 + CONT.top + h,
                                    y1: vp.y0 + vp.h - CONT.bottom, vp: {x0: vp.x0, x1: vp.x0 + vp.w, y0: vp.y0, y1: vp.y0 + vp.h}});
    place(C, P, W, h);
  }
  function fitAll(){                             // vue d'ensemble : toutes les communes à l'écran (les cadres sont répartis sur la grille)
    if (!map || !BOUNDS) return;
    var ph = isPhone();
    map.fitBounds(BOUNDS, {paddingTopLeft: [ph ? 20 : CONT.left + 40, ph ? 24 : 56], paddingBottomRight: [ph ? 20 : 56, CONT.bottom + (ph ? 10 : 24)], animate: false});
  }
  function sizeMap(){                            // carte carrée (ordinateur) ou portrait pleine largeur (smartphone)
    var wrap = $('#mapwrap'); if (!wrap || $('#vue-carte').hidden) return;
    setCont();
    var el = $('#map');
    if (isPhone()) {
      el.style.setProperty('--W', Math.floor(wrap.clientWidth) + 'px');
      el.style.setProperty('--H', Math.floor(Math.max(620, Math.min(window.innerHeight * 0.8, 760))) + 'px');
    } else {
      el.style.removeProperty('--W'); el.style.removeProperty('--H');
      var narrow = window.innerWidth <= 1100, lm = $('.logo-map'), lh = lm ? lm.offsetHeight : 0;
      var bn = $('.banner'), bb = bn.offsetTop + bn.offsetHeight;
      var availH = narrow ? Math.min(window.innerHeight - 170, 900) : window.innerHeight - bb - lh - 8 - 14;
      var availW = narrow ? wrap.clientWidth : wrap.clientWidth - 400 - 18;
      el.style.setProperty('--S', Math.max(narrow ? 380 : 600, Math.floor(Math.min(availH, availW, 1400))) + 'px');
    }
    if (map) { map.invalidateSize(); layout(); } else if (inited) layout();
  }
  var started = false;
  function withLeaflet(cb){                    // Leaflet : cdnjs d'abord, jsDelivr en secours
    if (window.L) return cb();
    var sc = document.createElement('script');
    sc.src = 'https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js';
    sc.onload = cb; sc.onerror = cb; document.head.appendChild(sc);
  }
  function init(){
    if (started) return; started = true; withLeaflet(build);
  }
  function onView(){ var nd = wantDens(); if (nd !== curD) refresh(); else layout(); }
  function build(){
    var el = $('#map');
    sizeMap();
    curD = wantDens();
    if (window.L) {
      map = L.map(el, {minZoom:8, maxZoom:14, zoomSnap:0.25, zoomDelta:0.5, zoomControl:!isPhone()});
      var fonds = {
        'Sombre': L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
          {maxZoom:14, className:'tuiles-sombres', attribution:'© OpenStreetMap'}),
        'Plan': L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
          {maxZoom:14, attribution:'© OpenStreetMap'}),
        'Relief': L.tileLayer('https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png',
          {maxZoom:14, subdomains:'abc', attribution:'© OpenStreetMap, SRTM · © OpenTopoMap'})
      };
      fonds['Sombre'].addTo(map);
      L.control.layers(fonds, null, {position:'bottomleft', collapsed:true}).addTo(map);
      var okT = 0, koT = 0;                    // si le fond sombre ne charge rien, bascule sur « Relief »
      fonds['Sombre'].on('tileload', function(){ okT++; });
      fonds['Sombre'].on('tileerror', function(){
        if (++koT >= 4 && okT === 0 && map.hasLayer(fonds['Sombre'])) { map.removeLayer(fonds['Sombre']); fonds['Relief'].addTo(map); }
      });
      D.communes.forEach(function(c){
        lines.push(L.polyline([[c.lat,c.lon],[c.lat,c.lon]], {color:'#4fc3f7', weight:1, opacity:.75, interactive:false}).addTo(map));
        L.circleMarker([c.lat,c.lon], {radius:3.5, color:'#4fc3f7', weight:1, fillColor:'#4fc3f7', fillOpacity:1, interactive:false}).addTo(map);
      });
      D.communes.forEach(function(c,i){
        var mm = L.marker([c.lat,c.lon], {icon:icon(c), keyboard:false}).addTo(map);
        mm.on('click', function(){ openAtmo(i); });
        mk.push(mm);
      });
      BOUNDS = L.latLngBounds(D.communes.map(function(c){return [c.lat,c.lon];}));
      inited = true;
      fitAll();
      map.on('zoomend', onView); map.on('moveend', onView);
      refresh(); setTimeout(refresh, 400);
    } else {                                  // repli sans fond de carte (Leaflet indisponible)
      el.classList.add('fb');
      var la = D.communes.map(function(c){return c.lat;}), lo = D.communes.map(function(c){return c.lon;});
      FB = {a:Math.min.apply(null,la), b:Math.max.apply(null,la), x0:Math.min.apply(null,lo), x1:Math.max.apply(null,lo)};
      var box = document.createElement('div'); box.className='fbx';
      el.appendChild(box);
      box.insertAdjacentHTML('beforeend', '<svg class="fbl"></svg>');
      D.communes.forEach(function(c,i){
        var d = document.createElement('div'); d.className='fbm'; d.innerHTML = card(c);
        d.onclick = function(){ openAtmo(i); };
        box.appendChild(d); mk.push(d);
      });
      var n = document.createElement('div'); n.className='fbnote';
      n.textContent = 'Carte simplifiée : fond de carte indisponible'; el.appendChild(n);
      inited = true; refresh();
    }
  }
  function refresh(){
    if (!inited) return;
    curD = wantDens();
    mk.forEach(function(m,i){
      if (map) m.setIcon(icon(D.communes[i])); else m.innerHTML = card(D.communes[i]);
    });
    layout();
  }
  function vueDepuis(h){ return h === '#carte' || h === '#bulletin' ? 'carte' : h === '#tendance' ? 'tendance' : 'tableau'; }
  function view(v){
    $('#vue-tableau').hidden = (v !== 'tableau');
    $('#vue-tendance').hidden = (v !== 'tendance');
    $('#vue-carte').hidden = (v !== 'carte');
    document.querySelectorAll('.tabs button[data-v]').forEach(function(b){b.classList.toggle('on', b.dataset.v===v);});
    ['tsep','mapbar','mapctl'].forEach(function(id){ $('#'+id).hidden = (v !== 'carte'); });
    document.body.classList.toggle('vue-carte', v === 'carte');
    if (v === 'carte') { sizeMap(); init(); if (map) { map.invalidateSize(); refresh(); } }
    try { history.replaceState(null, '', v === 'carte' ? '#carte' : v === 'tendance' ? '#tendance' : location.pathname + location.search); } catch(e) {}
  }
  document.querySelectorAll('.tabs button[data-v]').forEach(function(b){b.onclick=function(){view(b.dataset.v);};});
  // ---------- Pictogrammes dessinés (jour : soleil, nuit : lune) pour l'atmogramme
  // m : astre (1 seul, 2 derrière un grand nuage, 3 petit) ; n : nuage (1 petit … 4 couvert, 5-6 nuage de précipitation) ;
  // c : cirrus (1-2) ; h : brume ; b : brouillard ; p : précipitation (r pluie, l faible, R forte, s neige, S forte, t faible, x mêlée) ; o : orage
  var NUIT = {
    1:{m:1}, 2:{m:1,c:1}, 3:{m:1,c:2}, 4:{m:1,n:1}, 5:{m:1,n:1,c:1}, 6:{m:1,n:1,c:2}, 7:{m:1,n:2}, 8:{m:1,n:2,c:1}, 9:{m:1,n:2,c:2},
    10:{m:1,n:2,o:1}, 11:{m:1,n:2,c:1,o:1}, 12:{m:1,n:2,c:2,o:1}, 13:{m:1,h:1}, 14:{m:1,h:1,c:1}, 15:{m:1,h:1,c:2},
    16:{b:1}, 17:{b:1,c:1}, 18:{b:1,c:2}, 19:{m:2,n:3}, 20:{m:2,n:3,c:1}, 21:{m:2,n:3,c:2}, 22:{n:4},
    23:{n:5,p:'r'}, 24:{n:5,p:'s'}, 25:{n:5,p:'R'}, 26:{n:5,p:'S'}, 27:{n:5,p:'r',o:1}, 28:{n:5,p:'l',o:1}, 29:{n:5,p:'S',o:1}, 30:{n:5,p:'R',o:1},
    31:{m:3,n:6,p:'r'}, 32:{m:3,n:6,p:'s'}, 33:{n:5,p:'l'}, 34:{n:5,p:'t'}, 35:{n:5,p:'x'}
  };
  function picSVG(code, nuit){                 // contenu d'un pictogramme, dans un repère 48 x 42
    var s = NUIT[code]; if (!s) return '';
    var MOON = 'M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z', CLOUD = 'M18 10h-1.26A8 8 0 1 0 9 20h9a5 5 0 0 0 0-10z';
    var C = nuit ? {cl:'#cdd7e8', cs:'#f4f7fc', cb:'#8c99b0', ci:'#d6e4ff', fog:'#a9b8cf', drop:'#5cb8ff', tile:'url(#gNuit)', edge:'#2f5aa0'}
                 : {cl:'#f7faff', cs:'#c6d4e6', cb:'#b4c4da', ci:'#ffffff', fog:'#eaf1f9', drop:'#1f78d1', tile:'url(#gJour)', edge:'#3a79b8'};
    var o = ['<rect x=".5" y=".5" width="47" height="41" rx="6" fill="' + C.tile + '" stroke="' + C.edge + '" stroke-opacity=".7"/>'], i;
    function gr(tr, inner){ return '<g transform="' + tr + '">' + inner + '</g>'; }
    function astre(tr){
      if (nuit) return gr(tr, '<path d="' + MOON + '" fill="#f6e7a8"/>');
      var r = '';
      for (var k = 0; k < 8; k++) { var an = k * Math.PI / 4;
        r += '<line x1="' + f1(12 + 7.6 * Math.cos(an)) + '" y1="' + f1(12 + 7.6 * Math.sin(an)) + '" x2="' + f1(12 + 10.8 * Math.cos(an)) + '" y2="' + f1(12 + 10.8 * Math.sin(an)) + '" stroke="#ffd04d" stroke-width="1.9" stroke-linecap="round"/>'; }
      return gr(tr, r + '<circle cx="12" cy="12" r="5.4" fill="#ffd04d"/>');
    }
    function cloud(tr, fill){ return gr(tr, '<path d="' + CLOUD + '" fill="' + (fill || C.cl) + '" stroke="' + C.cs + '" stroke-width="1" stroke-linejoin="round"/>'); }
    function drop(x, y){ return '<path d="M' + x + ' ' + y + ' l-1.8 5.5" stroke="' + C.drop + '" stroke-width="1.9" stroke-linecap="round"/>'; }
    function flake(x, y){ return '<circle cx="' + x + '" cy="' + y + '" r="1.7" fill="#fff"' + (nuit ? '' : ' stroke="#9db8d8" stroke-width=".5"') + '/>'; }
    if (s.b) {                                 // brouillard : barres
      [[8,10,34],[6,17,30],[10,24,34],[8,31,24]].forEach(function(b){ o.push('<rect x="' + b[0] + '" y="' + b[1] + '" width="' + b[2] + '" height="3.6" rx="1.8" fill="' + C.fog + '" opacity=".9"/>'); });
    }
    if (s.c) {                                 // cirrus : fins traits en haut à droite
      o.push('<path d="M21 6 Q31 3 43 6 M25 10.5 Q33 8.5 41 10.5" stroke="' + C.ci + '" stroke-width="1.5" fill="none" stroke-linecap="round" opacity=".9"/>');
      if (s.c > 1) o.push('<path d="M6 9 Q12 7 19 9" stroke="' + C.ci + '" stroke-width="1.5" fill="none" stroke-linecap="round" opacity=".8"/>');
    }
    if (s.m === 1) o.push(s.n || s.h ? astre('translate(4,3) scale(1.0)') : astre('translate(8,6) scale(1.2)'));
    if (s.m === 2) o.push(astre('translate(6,2) scale(1.05)'));
    if (s.m === 3) o.push(astre('translate(0,0) scale(.85)'));
    if (s.h) o.push('<rect x="7" y="31" width="34" height="3" rx="1.5" fill="' + C.fog + '" opacity=".6"/><rect x="11" y="36" width="26" height="3" rx="1.5" fill="' + C.fog + '" opacity=".5"/>');
    if (s.n === 1) o.push(cloud('translate(21,19) scale(.85)'));
    if (s.n === 2) o.push(cloud('translate(14,13) scale(1.05)'));
    if (s.n === 3) o.push(cloud('translate(8,12) scale(1.25)'));
    if (s.n === 4) { o.push(cloud('translate(18,4) scale(1.05)', C.cb)); o.push(cloud('translate(5,12) scale(1.3)')); }
    if (s.n === 5) o.push(cloud('translate(6,3) scale(1.35)'));
    if (s.n === 6) o.push(cloud('translate(15,8) scale(1.08)'));
    if (s.p) {
      var X = {r:[14,22,30], l:[18,26], R:[11,17,23,29,35], s:[14,22,30], S:[11,17,23,29,35], t:[18,26], x:[14,22,30]}[s.p];
      if (s.o) X = X.filter(function(x){ return Math.abs(x - 23) > 5; });          // la place centrale est pour l'éclair
      X.forEach(function(x, k){
        var snow = (s.p === 's' || s.p === 'S' || s.p === 't' || (s.p === 'x' && k === 1));
        o.push(snow ? flake(x, 35 + (k % 2) * 3) : drop(x, 32 + (k % 2) * 1.5));
      });
    }
    if (s.o) o.push('<path d="' + (s.p ? 'M26 23 L19 33 L24 33 L21 41 L31 29 L26 29 Z' : 'M31 25 L25 35 L29.5 35 L27 41 L36 30 L31.5 30 Z') + '" fill="#ffd54f" stroke="#c99a00" stroke-width=".5" stroke-linejoin="round"/>');
    return o.join('');
  }
  // ---------- Atmogramme horaire (24 h) d'une commune ----------
  var DIRS = ['N','NNE','NE','ENE','E','ESE','SE','SSE','S','SSO','SO','OSO','O','ONO','NO','NNO'];
  function comp(d){ return d == null ? '' : DIRS[Math.floor((((d % 360) + 360) % 360) / 22.5 + 0.5) % 16]; }
  function nz(v){ return v != null && !isNaN(v); }
  function r10(v){ return Math.floor(v / 10 + 0.5) * 10; }
  function f1(v){ return Math.round(v * 10) / 10; }
  function wcol(g){ return g == null ? '#7fa6d6' : g > 99 ? '#ff3b3b' : g > 79 ? '#ff9a1f' : g > 59 ? '#ffd21f' : g >= 30 ? '#4fc3f7' : '#7fa6d6'; }
  function nice(lo, hi, maxTicks){
    var span = Math.max(hi - lo, 1), steps = [1, 2, 5, 10, 20, 50, 100], st = 100;
    for (var i = 0; i < steps.length; i++) { if (span / steps[i] <= maxTicks) { st = steps[i]; break; } }
    var a = Math.floor(lo / st) * st, b = Math.ceil(hi / st) * st;
    if (b <= a) b = a + st;
    return {lo: a, hi: b, st: st};
  }
  function curve(P){                           // courbe lissée (Catmull-Rom converti en Bézier)
    if (P.length < 2) return '';
    var d = 'M' + f1(P[0][0]) + ',' + f1(P[0][1]);
    for (var i = 0; i < P.length - 1; i++) {
      var p0 = P[i-1] || P[i], p1 = P[i], p2 = P[i+1], p3 = P[i+2] || p2;
      d += 'C' + f1(p1[0] + (p2[0]-p0[0])/6) + ',' + f1(p1[1] + (p2[1]-p0[1])/6) + ' '
         + f1(p2[0] - (p3[0]-p1[0])/6) + ',' + f1(p2[1] - (p3[1]-p1[1])/6) + ' ' + f1(p2[0]) + ',' + f1(p2[1]);
    }
    return d;
  }
  function garrow(cx, cy, size, dd, col){
    return '<g transform="translate(' + f1(cx) + ',' + cy + ') scale(' + (size/24) + ') rotate(' + Math.round((dd+180)%360) + ')">'
      + '<path d="M0,-11 L9.5,-1 L3.8,-1 L3.8,11 L-3.8,11 L-3.8,-1 L-9.5,-1 Z" fill="' + col
      + '" stroke="#06142b" stroke-width="1.3" stroke-linejoin="round"/></g>';
  }
  function atmoSVG(c){
    var H = c.hr, x0 = 54, x1 = 988, sw = (x1 - x0) / 24, o = [];
    function X(h){ return f1(x0 + (h + 0.5) * sw); }
    function tx(x, y, s, col, size, anchor, extra){
      return '<text x="' + x + '" y="' + f1(y) + '" fill="' + col + '" font-size="' + size + '" text-anchor="' + (anchor || 'start') + '"' + (extra || '') + '>' + s + '</text>';
    }
    var BOLD = ' font-weight="600"';
    o.push('<svg viewBox="0 0 1000 570" width="100%" role="img" aria-label="Atmogramme de ' + esc(c.name) + '" style="display:block">');
    o.push('<defs><linearGradient id="gT" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#4fc3f7" stop-opacity=".5"/>'
         + '<stop offset="1" stop-color="#4fc3f7" stop-opacity="0"/></linearGradient>'
         + '<linearGradient id="gNuit" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#10264d"/><stop offset="1" stop-color="#1d3f76"/></linearGradient>'
         + '<linearGradient id="gJour" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#4f9fe0"/><stop offset="1" stop-color="#7cc1f0"/></linearGradient></defs>');
    // --- Heures (en haut) puis ciel heure par heure (pictogrammes ; nuit : versions « night » si disponibles, sinon jour estompé)
    for (var hq = 0; hq < 24; hq++) {
      var ech = (hq === 8 || hq === 12 || hq === 16);
      o.push(tx(X(hq), 13, hq + ' h', ech ? '#4fc3f7' : '#9db8e6', 11.5, 'middle', ech ? ' font-weight="700"' : ''));
    }
    var IS = D.isrc || {};
    o.push(tx(x0 - 7, 42, 'Ciel', '#9db8e6', 11, 'end'));
    for (var q = 0; q < 24; q++) {
      var code = H.pi ? H.pi[q] : null, inf = code != null ? IS[code] : null;
      if (!inf) continue;
      var nuit = H.nu && H.nu[q], dessin = (D.pictos || 'dessines') === 'dessines', src = dessin ? null : (nuit ? inf.n : inf.d), lab = esc(inf.l + (nuit ? ' (nuit)' : ''));
      if (src) o.push('<image href="' + src + '" x="' + f1(x0 + q * sw + 0.6) + '" y="20" width="' + f1(sw - 1.2) + '" height="40" preserveAspectRatio="xMidYMid meet"><title>' + lab + '</title></image>');
      else if (NUIT[code] && (dessin || nuit)) o.push('<svg x="' + f1(x0 + q * sw + 0.6) + '" y="20" width="' + f1(sw - 1.2) + '" height="40" viewBox="0 0 48 42" preserveAspectRatio="xMidYMid meet"><title>' + lab + '</title>' + picSVG(code, nuit) + '</svg>');
      else o.push(tx(X(q), 52, inf.e, '#fff', 28, 'middle', nuit ? ' opacity=".5"' : ''));
    }
    o.push('<g transform="translate(0,68)">');
    if (H.nu) H.nu.forEach(function(n, q){     // heures de nuit : fond assombri
      if (n) o.push('<rect x="' + f1(x0 + q * sw) + '" y="46" width="' + f1(sw) + '" height="400" fill="#020a1e" fill-opacity=".34"/>');
    });
    for (var h = 0; h < 24; h += 3) {          // grille verticale + heures
      o.push('<line x1="' + X(h) + '" y1="48" x2="' + X(h) + '" y2="446" stroke="#fff" stroke-opacity=".07"/>');
      o.push(tx(X(h), 488, h + ' h', '#9db8e6', 11, 'middle'));
    }
    [8, 12, 16].forEach(function(e){            // échéances du tableau
      o.push('<line x1="' + X(e) + '" y1="44" x2="' + X(e) + '" y2="446" stroke="#4fc3f7" stroke-opacity=".4" stroke-dasharray="3 4"/>');
    });
    // --- Température
    var A0 = 54, A1 = 178, tv = H.t.filter(nz);
    o.push(tx(x0, 20, 'Température (°C)', '#e8f0ff', 12.5, 'start', BOLD));
    if (tv.length) {
      var sc = nice(Math.min.apply(null, tv) - 0.5, Math.max.apply(null, tv) + 0.5, 5);
      var YT = function(v){ return f1(A1 - (v - sc.lo) / (sc.hi - sc.lo) * (A1 - A0)); };
      for (var v = sc.lo; v <= sc.hi + 1e-9; v += sc.st) {
        o.push('<line x1="' + x0 + '" y1="' + YT(v) + '" x2="' + x1 + '" y2="' + YT(v) + '" stroke="#fff" stroke-opacity=".10"/>');
        o.push(tx(x0 - 7, YT(v) + 4, v, '#9db8e6', 11, 'end'));
      }
      var P = []; H.t.forEach(function(t, k){ if (nz(t)) P.push([X(k), YT(t)]); });
      o.push('<path d="' + curve(P) + ' L' + P[P.length-1][0] + ',' + A1 + ' L' + P[0][0] + ',' + A1 + ' Z" fill="url(#gT)"/>');
      o.push('<path d="' + curve(P) + '" fill="none" stroke="#4fc3f7" stroke-width="2.6" stroke-linejoin="round"/>');
      var tmax = Math.max.apply(null, tv), tmin = Math.min.apply(null, tv), imax = H.t.indexOf(tmax), imin = H.t.indexOf(tmin);
      var lab = [8, 12, 16], ext = {};
      [[imax, '#ff7b5c', -9], [imin, '#7fd4ff', 18]].forEach(function(e){
        if (e[0] >= 0 && lab.every(function(l){ return Math.abs(l - e[0]) >= 2; }) && !ext[e[0]]) { ext[e[0]] = e; lab.push(e[0]); }
      });
      H.t.forEach(function(t, k){
        if (!nz(t)) return;
        var big = lab.indexOf(k) >= 0, e = ext[k];
        o.push('<circle cx="' + X(k) + '" cy="' + YT(t) + '" r="' + (big ? 4 : 2) + '" fill="' + (big ? '#fff' : '#4fc3f7') + '" stroke="#06142b" stroke-width="' + (big ? 1.5 : 0) + '"/>');
        if (big) o.push(tx(X(k), YT(t) + (e ? e[2] : -9), Math.round(t) + '°', e ? e[1] : '#fff', 12.5, 'middle', ' font-weight="700"'));
      });
    }
    // --- Nébulosité par altitude
    o.push(tx(x0, 206, 'Nébulosité par altitude', '#e8f0ff', 12.5, 'start', BOLD));
    [['Haute', 'ch'], ['Moyenne', 'cm'], ['Basse', 'cl']].forEach(function(r, k){
      var y = 214 + k * 17;
      o.push(tx(x0 - 7, y + 10.5, r[0], '#9db8e6', 10.5, 'end'));
      o.push('<rect x="' + x0 + '" y="' + y + '" width="' + (x1 - x0) + '" height="14" rx="3" fill="#fff" fill-opacity=".05"/>');
      H[r[1]].forEach(function(v, k2){
        if (nz(v)) o.push('<rect x="' + f1(x0 + k2 * sw + 0.6) + '" y="' + y + '" width="' + f1(sw - 1.2) + '" height="14" rx="2" fill="#dfeaff" fill-opacity="'
          + (0.07 + 0.88 * Math.min(100, Math.max(0, v)) / 100).toFixed(2) + '"/>');
      });
    });
    // --- Précipitations
    var C0 = 292, C1 = 346, pv = H.p.map(function(v){ return nz(v) ? v : 0; }), pm = Math.max.apply(null, pv);
    var topP = pm <= 1 ? 1 : pm <= 2 ? 2 : pm <= 5 ? 5 : pm <= 10 ? 10 : pm <= 20 ? 20 : Math.ceil(pm / 10) * 10;
    o.push(tx(x0, 282, 'Précipitations (mm par heure)', '#e8f0ff', 12.5, 'start', BOLD));
    o.push(tx(x1, 282, 'Cumul de la journée : ' + (H.rc || '–') + ' mm', '#9ad0ff', 11.5, 'end'));
    [0, topP].forEach(function(v){
      var y = f1(C1 - v / topP * (C1 - C0));
      o.push('<line x1="' + x0 + '" y1="' + y + '" x2="' + x1 + '" y2="' + y + '" stroke="#fff" stroke-opacity=".10"/>');
      o.push(tx(x0 - 7, y + 4, v, '#9db8e6', 11, 'end'));
    });
    H.p.forEach(function(v, k){
      if (!nz(v) || v <= 0.02) return;
      var bh = Math.max(1.5, v / topP * (C1 - C0));
      o.push('<rect x="' + f1(X(k) - sw * 0.34) + '" y="' + f1(C1 - bh) + '" width="' + f1(sw * 0.68) + '" height="' + f1(bh) + '" rx="1.5" fill="#5cb8ff" fill-opacity=".92"/>');
    });
    // --- Vent
    var D0 = 376, D1 = 438, gv = H.g.filter(nz), gm = gv.length ? Math.max.apply(null, gv) : 0, topG = Math.max(40, Math.ceil(gm / 20) * 20);
    var YG = function(v){ return f1(D1 - Math.min(v, topG) / topG * (D1 - D0)); };
    o.push(tx(x0, 366, 'Vent à 10 m (km/h)', '#e8f0ff', 12.5, 'start', BOLD));
    o.push(tx(x1, 366, 'barres : rafales · trait blanc : vent moyen · flèches : sens du vent', '#9db8e6', 11, 'end'));
    [0, topG / 2, topG].forEach(function(v){
      o.push('<line x1="' + x0 + '" y1="' + YG(v) + '" x2="' + x1 + '" y2="' + YG(v) + '" stroke="#fff" stroke-opacity=".10"/>');
      o.push(tx(x0 - 7, YG(v) + 4, v, '#9db8e6', 11, 'end'));
    });
    H.g.forEach(function(g, k){
      if (!nz(g)) return;
      o.push('<rect x="' + f1(X(k) - sw * 0.34) + '" y="' + YG(g) + '" width="' + f1(sw * 0.68) + '" height="' + f1(D1 - YG(g)) + '" rx="1.5" fill="' + wcol(g) + '" fill-opacity=".85"/>');
      if (k % 3 === 0) o.push(tx(X(k), Math.max(D0 - 2, YG(g) - 4), r10(g), '#fff', 10.5, 'middle'));
    });
    var PW = []; H.w.forEach(function(w, k){ if (nz(w)) PW.push([X(k), YG(w)]); });
    if (PW.length > 1) o.push('<path d="' + curve(PW) + '" fill="none" stroke="#fff" stroke-width="1.8" stroke-opacity=".9" stroke-linejoin="round"/>');
    H.dd.forEach(function(dd, k){
      if (nz(dd) && nz(H.g[k])) o.push(garrow(X(k), 456, 21, dd, wcol(H.g[k])));
    });
    // --- survol : détail de chaque heure
    for (var k = 0; k < 24; k++) {
      var cl = function(a){ return nz(a) ? Math.round(a) : '–'; };
      var title = k + ' h : ' + (nz(H.t[k]) ? Math.round(H.t[k]) + ' °C' : '–')
        + ' · rafales ' + (nz(H.g[k]) ? r10(H.g[k]) + ' km/h ' + comp(H.dd[k]) : '–')
        + ' · vent moyen ' + (nz(H.w[k]) ? Math.round(H.w[k]) + ' km/h' : '–')
        + ' · pluie ' + (H.pc ? H.pc[k] : '–') + ' mm'
        + ' · nuages haut/moyen/bas ' + cl(H.ch[k]) + '/' + cl(H.cm[k]) + '/' + cl(H.cl[k]) + ' %';
      o.push('<rect x="' + f1(x0 + k * sw) + '" y="44" width="' + f1(sw) + '" height="402" style="fill:transparent;pointer-events:all"><title>' + esc(title) + '</title></rect>');
    }
    o.push('</g></svg>');
    return o.join('');
  }
  function openAtmo(i){
    var c = D.communes[i]; if (!c) return;
    var sun = c.hr && c.hr.sun ? ' · soleil : lever ' + c.hr.sun[0].replace(':', ' h ') + ', coucher ' + c.hr.sun[1].replace(':', ' h ') : '';
    $('#atmo-t').innerHTML = esc(c.name) + ' <span><i class="sp">· </i>atmogramme du ' + esc((D.jour || '').toLowerCase()) + ' (heure locale)' + esc(sun) + '</span>';
    $('#atmo-svg').innerHTML = c.hr ? atmoSVG(c) : '<p style="color:#9db8e6">Données horaires indisponibles.</p>';
    $('#atmo').hidden = false;
    $('.atmo-x').focus();
  }
  function closeAtmo(){ $('#atmo').hidden = true; }
  $('.atmo-x').onclick = closeAtmo;
  $('#atmo').onclick = function(e){ if (e.target === this) closeAtmo(); };
  document.addEventListener('keydown', function(e){
    if (e.key !== 'Escape') return;
    if (!$('#atmo').hidden) closeAtmo();
  });
  document.querySelectorAll('#vue-tableau .clk').forEach(function(th){
    var i = D.communes.findIndex(function(c){ return c.name === th.dataset.n; });
    th.onclick = function(){ if (i >= 0) openAtmo(i); };
    th.onkeydown = function(e){ if ((e.key === 'Enter' || e.key === ' ') && i >= 0) { e.preventDefault(); openAtmo(i); } };
  });
  document.querySelectorAll('.mapbar button').forEach(function(b){
    b.onclick = function(){
      document.querySelectorAll('.mapbar button').forEach(function(x){x.classList.toggle('on', x===b);});
      mode = +b.dataset.m; refresh();
    };
  });
  $('#b-fit').onclick = function(){ fitAll(); refresh(); };
  $('#b-dens').onclick = function(){
    pref = pref === 'auto' ? 'compact' : pref === 'compact' ? 'full' : 'auto';
    this.textContent = 'Cadres : ' + (pref === 'auto' ? 'auto' : pref === 'compact' ? 'compacts' : 'détaillés');
    refresh();
  };
  window.addEventListener('resize', function(){ sizeMap(); if (inited) refresh(); });
  var lgm = $('.logo-map'); if (lgm) lgm.addEventListener('load', sizeMap);
  var h0 = location.hash;
  view(vueDepuis(h0));
  window.addEventListener('hashchange', function(){ view(vueDepuis(location.hash)); });
})();
</script>
"""

def map_payload(rows, d):
    """Données des communes pour la carte (JSON injecté dans la page)."""
    coords = {n: (la, lo) for n, la, lo in STATIONS}
    com = []
    for name, r, _ in rows:
        la, lo = coords[name]
        com.append({
            "name": name, "lat": la, "lon": lo,
            "ech": [{"t": e["t"], "g": e["gust"], "d": compass(e["dir"]) if e["dir"] is not None else "",
                     "dd": round(e["dir"]) if e["dir"] is not None else None,
                     "p": e["picto"]} for e in r["ech"]],
            "tn": r["tn"], "tx": r["tx"], "rr": round(r["rr"], 1), "rc": classe_pluie(r["rr"]), "gmax": r["gmax"],
            "gd": compass(r["gmax_dir"]) if r["gmax_dir"] is not None else "",
            "gdd": round(r["gmax_dir"]) if r["gmax_dir"] is not None else None,
            "hr": r.get("hourly")})
    codes = sorted({e["p"] for c in com for e in c["ech"]} | {k for c in com for k in ((c.get("hr") or {}).get("pi") or [])})
    data = {"jour": f"{JOURS[d.weekday()].capitalize()} {d.day} {MOIS[d.month-1]}", "pictos": PICTOS_ATMOGRAMME[0], "communes": com,
            "icons": {str(k): icon_html(k) for k in codes},
            "isrc": {str(k): {"d": icon_src(k, "day"), "n": icon_src(k, "night"), "l": PICTO_FR.get(k, ""), "e": emoji_pour(k)}
                     for k in codes}}
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")

# ------------------------------------------------------------ RENDU -------
JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]

def icon_src(code, moment="day"):
    """Chemin relatif de l'icône NN_day*.png ou NN_night*.png si elle existe dans le dossier icons, sinon None."""
    f = next(iter(sorted(ICON_DIR.glob(f"{code:02d}_{moment}*.png"))), None) if ICON_DIR.exists() else None
    return f"{ICON_DIR.name}/{f.name}" if f else None

def emoji_pour(code):
    return ("🌫️" if code in FOG else "⛈️" if code in THUNDER else "🌨️" if code in SNOW
            else "🌧️" if code in WET and code != 31 else "🌦️" if code == 31
            else "☀️" if SKY_OF.get(code, 2) == 0 else "⛅" if SKY_OF.get(code, 2) == 2
            else "🌥️" if SKY_OF.get(code) == 3 else "☁️" if code == 22 else "🌤️")

def icon_html(code):
    lab = PICTO_FR.get(code, "")
    src = icon_src(code, "day")
    if src:
        return f'<img src="{src}" alt="{lab}" title="{lab}" class="pic">'
    return f'<span class="emo" title="{lab}">{emoji_pour(code)}</span>'

def wind_color(g):
    """Couleur de la rafale (identique à celle des flèches de la carte)."""
    return ("#ff3b3b" if g >= 100 else "#ff9a1f" if g >= 80 else "#ffd21f" if g >= 60
            else "#4fc3f7" if g >= 30 else "#7fa6d6")

def wind_arrow(d, g, size=18):
    """Flèche orientée vers le sens où souffle le vent (d = direction d'où il vient), colorée selon la rafale."""
    if d is None:
        return ""
    return (f'<svg class="wa" viewBox="-12 -12 24 24" width="{size}" height="{size}" role="img">'
            f'<title>Vent {de_nom(d)}</title>'
            f'<g transform="rotate({round((d + 180) % 360)})">'
            f'<path d="M0,-11 L9.5,-1 L3.8,-1 L3.8,11 L-3.8,11 L-3.8,-1 L-9.5,-1 Z" fill="{wind_color(g)}" '
            f'stroke="#06142b" stroke-width="1.2" stroke-linejoin="round"/></g></svg>')

def wind_cell(g, d):
    if g is None: return "–"
    cls = "g3" if g >= 100 else "g2" if g >= 80 else "g1" if g >= 60 else ""
    return f'<span class="{cls}"><b>{g}</b> <small>km/h</small> {wind_arrow(d, g)}</span>'

def temp_cell(t):
    return "–" if t is None else f'<b>{t}<span class="u">°C</span></b>'

def tendance_html(tend):
    if not tend or all(j["tx"] is None and j["tn"] is None for j in tend):
        return '<p class="tnote">Prévisions des jours suivants momentanément indisponibles.</p>'
    cartes = []
    for j in tend:
        dj = j["date"]
        cartes.append(f'<article class="tc"><div class="td">{cap(JOURS[dj.weekday()])}<b>{dj.day} {MOIS[dj.month-1]}</b></div>'
                      f'<div class="tp">{icon_html(j["picto"]) if j["picto"] else ""}</div>'
                      f'<div class="tt tx">{temp_cell(j["tx"])}</div><div class="tt tn">{temp_cell(j["tn"])}</div>'
                      f'<div class="tl">maximale · minimale</div>'
                      f'<div class="tf"><div class="ti"><span class="a">Pluie sur 24 h</span><span class="v">'
                      f'{classe_pluie(j["rr"]) if j.get("rr") is not None else "–"} <small>mm</small></span></div>'
                      f'<div class="ti"><span class="a">Rafale max</span><span class="v">{wind_cell(j.get("g"), j.get("gd"))}</span></div></div></article>')
    noms = {n for n, _, _ in STATIONS}
    villes = [v for v in TENDANCE_VILLES if v in noms]
    return ('<div class="tgrid">' + "".join(cartes) + "</div>"
            f'<p class="tnote">Températures : moyenne de {len(villes)} villes ({", ".join(villes)}). Pictogramme global de la journée (6 h - 18 h) ; pluie : cumul moyen sur 24 h ; rafale max : moyenne des maxima des villes. '
            "Modèles : ICON-EU, ECMWF IFS et ARPEGE Europe, moyennés. La fiabilité diminue avec l’échéance.</p>")

def mobile_cards(rows):
    """Une fiche par commune, lisible sur smartphone (remplace le tableau sur écran étroit)."""
    out = []
    for name, r, _ in rows:
        ech = "".join(
            f'<div class="mx"><div class="lb">{label}</div><div class="mi">{icon_html(e["picto"])}</div>'
            f'<div class="mt">{temp_cell(e["t"])}</div><div class="mw">{wind_cell(e["gust"], e["dir"])}</div></div>'
            for (label, _, _), e in zip(ECHEANCES, r["ech"]))
        syn = (f'<div class="ms tnn"><span class="a">Tn</span>{temp_cell(r["tn"])}</div>'
               f'<div class="ms txx"><span class="a">Tx</span>{temp_cell(r["tx"])}</div>'
               f'<div class="ms"><span class="a">Pluie</span>{classe_pluie(r["rr"])} <small>mm</small></div>'
               f'<div class="ms"><span class="a">Rafale max</span>{wind_cell(r["gmax"], r["gmax_dir"])}</div>')
        out.append(f'<article class="mc clk" data-n="{hesc(name)}" tabindex="0" role="button"><h3>{hesc(name)}</h3>'
                   f'<div class="me">{ech}</div><div class="msyn">{syn}</div></article>')
    return "".join(out)

EXTRA_CSS = """
/* ---- onglet Tendance ---- */
.tgrid{display:grid;grid-template-columns:repeat(3,minmax(0,270px));gap:18px;justify-content:center;margin:18px 0 10px}
.tc{background:linear-gradient(180deg,#143262,#0f2a55);border:1px solid var(--line);border-radius:14px;padding:16px 12px 14px;text-align:center}
.tc .td{color:var(--mut);font-size:15px;line-height:1.3}.tc .td b{display:block;color:#fff;font-size:20px}
.tc .tp{height:112px;display:flex;align-items:center;justify-content:center;margin:10px 0 6px}
.tc .tp .pic{height:104px}.tc .tp .emo{font-size:76px;line-height:104px}
.tc .tx b{font-size:46px;color:#ff1f1f}.tc .tn b{font-size:32px;color:#4dc3ff}
.tc .tl{color:var(--mut);font-size:12px;margin-top:4px}
.tc .tf{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:12px;padding-top:10px;border-top:1px solid var(--line)}
.tc .ti{display:flex;flex-direction:column;align-items:center;gap:2px}
.tc .ti .a{color:var(--mut);font-size:12px}.tc .ti .v{font-size:17px;font-weight:600;white-space:nowrap}
.tc .ti .v small{font-size:11px;color:var(--mut);font-weight:400}.tc .ti .v b{font-size:19px}
.tnote{text-align:center;color:var(--mut);font-size:12.5px;max-width:880px;margin:10px auto 0;line-height:1.55}
/* ---- fiches pour smartphone ---- */
.mcards{display:none}
.mc{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 10px 8px;cursor:pointer}
.mc h3{margin:0 0 6px;font-size:17px;color:#fff}
.me{display:grid;grid-template-columns:repeat(3,1fr);gap:6px}
.mx{background:rgba(255,255,255,.045);border-radius:10px;padding:5px 2px 6px;text-align:center}
.mx .lb{color:var(--acc);font-size:12px;font-weight:700}
.mx .mi{height:40px;display:flex;align-items:center;justify-content:center}.mx .pic{height:38px}.mx .emo{font-size:30px;line-height:38px}
.mx .mt b{font-size:24px}.mx .mw{font-size:12px;white-space:nowrap}.mx .mw b{font-size:15px}
.msyn{display:grid;grid-template-columns:1fr 1fr;gap:3px 12px;margin-top:8px;padding-top:7px;border-top:1px solid var(--line);font-size:14px}
.ms{white-space:nowrap}.ms .a{color:var(--mut);font-size:12px;margin-right:5px}
.ms.tnn b{color:#4dc3ff}.ms.txx b{color:#ff3b3b}
@media (max-width:760px){
  body{padding:10px 10px 16px}
  h1{font-size:17px}.sub{font-size:12px}
  .banner{display:grid;grid-template-columns:1fr auto;align-items:center;gap:6px 10px;margin-bottom:8px}
  .bl{display:contents}
  .tl{grid-column:1;grid-row:1}
  .logo{grid-column:2;grid-row:1;height:54px;margin:0}
  .tabs{grid-column:1 / -1;grid-row:2}
  .mapctl{grid-column:1 / -1;grid-row:3;margin:0;width:100%;justify-content:flex-end}
  .tabs button,.mapbar button,.mapctl button{padding:8px 11px;font-size:13.5px}
  .tsep{display:none}
  .wrap{display:none}
  .mcards{display:grid;grid-template-columns:1fr;gap:10px}
  .tgrid{grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
  .tc{padding:10px 4px}.tc .td{font-size:12px}.tc .td b{font-size:14px}
  .tc .tp{height:70px;margin:6px 0 4px}.tc .tp .pic{height:64px}.tc .tp .emo{font-size:46px;line-height:64px}
  .tc .tx b{font-size:28px}.tc .tn b{font-size:20px}.tc .tl{font-size:10px}
  .tc .tf{grid-template-columns:1fr;gap:4px;margin-top:8px;padding-top:6px}
  .tc .ti .a{font-size:10px}.tc .ti .v{font-size:13px}.tc .ti .v b{font-size:15px}.tc .ti .v small{font-size:9px}.tc .ti .wa{width:14px;height:14px}
  footer{font-size:11px}
}
"""

def render(rows, d, generated, tend=None):
    head = "".join(f'<th colspan="3" class="grp">{e[0]}</th>' for e in ECHEANCES)
    sub = "".join('<th class="s">Temps</th><th class="s">T°</th><th class="s">Rafales</th>' for _ in ECHEANCES)
    body = []
    for name, r, partial in rows:
        cells = "".join(f'<td class="c">{icon_html(e["picto"])}</td><td class="t">{temp_cell(e["t"])}</td>'
                        f'<td class="g">{wind_cell(e["gust"], e["dir"])}</td>' for e in r["ech"])
        mark = ' <sup title="Un seul modèle disponible">*</sup>' if partial else ""
        rr = classe_pluie(r["rr"])
        body.append(
            f'<tr><th class="n clk" data-n="{hesc(name)}" tabindex="0" role="button" title="Cliquer pour l’atmogramme">{hesc(name)}{mark}</th>{cells}'
            f'<td class="x tn">{temp_cell(r["tn"])}</td><td class="x tx">{temp_cell(r["tx"])}</td>'
            f'<td class="x rr">{rr} <small>mm</small></td>'
            f'<td class="x g">{wind_cell(r["gmax"], r["gmax_dir"])}</td></tr>')
    tabs = TABS
    extra_css = EXTRA_CSS
    mcards = mobile_cards(rows)
    tendance_block = tendance_html(tend)
    mapctl = MAPCTL
    carte = MAP_TEMPLATE.replace("__DATA__", map_payload(rows, d)).replace("__BULLETIN__", bulletin_du_jour(rows, d)).replace("__EDITE__", generated)
    titre = f"{JOURS[d.weekday()].capitalize()} {d.day} {MOIS[d.month-1]} {d.year}"
    return f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Météo-Midi · {titre}</title>
<style>
:root{{--bg:#0b1d3a;--card:#102a52;--row:#143262;--line:#24467d;--txt:#e8f0ff;--mut:#8fa9d6;--acc:#4fc3f7}}
*{{box-sizing:border-box}}
body{{margin:0;background:radial-gradient(circle at 20% 0,#14305e,#081530 70%);color:var(--txt);
font-family:"Segoe UI",Roboto,Helvetica,Arial,sans-serif;padding:14px 18px}}
.banner{{display:flex;align-items:center;gap:18px;margin-bottom:10px}}
.bl{{flex:none;max-width:62%;min-width:0;display:flex;flex-direction:column;gap:8px}}
.logo{{height:128px;flex:none;margin:0 0 0 auto;width:auto;border-radius:8px;display:block;box-shadow:0 2px 12px rgba(0,0,0,.5);border:1px solid var(--line)}}
@media (max-width:900px){{.banner{{flex-wrap:wrap}} .logo{{height:84px}}}}
h1{{font-size:20px;margin:0;letter-spacing:.5px}} h1 span{{color:var(--acc)}}
.sub{{color:var(--mut);font-size:13px;margin-top:3px}}
.wrap{{overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-size:14px;background:var(--card);border-radius:8px;overflow:hidden}}
th,td{{padding:3px 6px;text-align:center;white-space:nowrap;border-bottom:1px solid var(--line)}}
thead th{{background:#0a1b38;color:var(--acc);font-weight:600;font-size:13px}}
thead th.s{{color:var(--mut);font-weight:400;font-size:11px;padding:2px 4px}}
th.grp{{border-left:2px solid var(--line);font-size:15px}}
th.n{{text-align:left;font-weight:600;padding-left:10px;background:var(--row);position:sticky;left:0}}
tbody tr:nth-child(even) td{{background:rgba(255,255,255,.035)}}
tbody tr:hover td{{background:rgba(79,195,247,.12)}}
td.c{{border-left:2px solid var(--line)}}
td.x{{background:rgba(0,0,0,.18)}} td.tn{{border-left:2px solid var(--acc);color:#4dc3ff}} td.tx{{color:#ff2020}}
td.t b{{font-size:22px;font-weight:700}}
td.tn b,td.tx b{{font-size:26px;font-weight:800}}
td.tx b{{color:#ff1f1f;text-shadow:0 0 8px rgba(255,31,31,.45)}}
td.tn b{{color:#4dc3ff}}
.u{{font-size:.55em;font-weight:600;margin-left:1px;opacity:.85}}
td.rr{{color:#9ad0ff}}
.pic{{height:34px;border-radius:6px;vertical-align:middle}} .emo{{font-size:24px;line-height:1;vertical-align:middle}}
td b{{font-size:15px}} small{{color:var(--mut);font-size:10px}} i{{font-style:normal;color:var(--acc);font-size:12px;margin-left:2px}}
.g1 b{{color:#ffd21f}} .g2 b{{color:#ff9a1f}} .g3 b{{color:#ff5a5a}}
.wa{{vertical-align:middle;margin-left:4px}}
td.g{{text-align:left;min-width:92px}}
.bul{{margin-top:12px;background:var(--card);border-left:4px solid var(--acc);border-radius:8px;padding:10px 16px}}.bul h2{{margin:0 0 6px;font-size:14px;color:var(--acc);letter-spacing:.5px;text-transform:uppercase}}.bul p{{margin:3px 0;font-size:14px;line-height:1.45}} .bul b{{color:#fff}}
footer{{color:var(--mut);font-size:11px;margin-top:8px;line-height:1.5}}
@media (max-width:900px){{table{{font-size:12px}} .pic{{height:24px}}}}
{extra_css}
</style></head><body>
<div class="banner"><div class="bl"><div class="tl"><h1>Météo-Midi <span>· Prévisions {titre}</span></h1>
<div class="sub">Édité le {generated}</div></div>
{tabs}</div>
<img class="logo" src="logo.jpg" alt="Météo-Midi · La météo dans le Gard rhodanien" onerror="this.style.display='none'">{mapctl}</div>
<div id="vue-tableau">
<div class="wrap"><table>
<thead>
<tr><th rowspan="2" class="n">Commune</th>{head}
<th colspan="4" class="grp">Synthèse 24 h</th></tr>
<tr>{sub}<th class="s">Tn</th><th class="s">Tx</th><th class="s">Pluie</th><th class="s">Rafale max</th></tr>
</thead>
<tbody>
{chr(10).join(body)}
</tbody></table></div>
<div class="mcards">{mcards}</div>
</div>
<div id="vue-tendance" hidden>{tendance_block}</div>
{carte}
<footer>Échéances en heure locale · Tn : 18 h UTC veille → 18 h UTC · Tx : 6 h → 18 h UTC ·
Pluie et rafale max : 18 h UTC veille → 18 h UTC · Flèche du vent : sens vers lequel il souffle, colorée selon la rafale
<span style="color:#7fa6d6">&lt;30</span> · <span style="color:#4fc3f7">30–59</span> · <span style="color:#ffd21f">60–79</span> ·
<span style="color:#ff9a1f">80–99</span> · <span style="color:#ff3b3b">≥100</span> km/h ·
Fond de carte © OpenStreetMap contributors · © OpenTopoMap · Pictogrammes © <a style="color:var(--acc)" href="https://content.meteoblue.com/en/research-education/specifications/standards/symbols-and-pictograms">meteoblue</a></footer>
</body></html>"""

# ------------------------------------------------------------ MAIN --------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="jour prévu AAAA-MM-JJ (défaut : demain)")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--out", default="previ.html")
    a = ap.parse_args()
    d = date.fromisoformat(a.date) if a.date else jour_cible()
    payloads = demo_data() if a.demo else fetch(d)
    rows = []
    for (name, _, _), p in zip(STATIONS, payloads):
        st = Station(name, p)
        r = compute(st, d)
        rows.append((name, r, r["models"] < len(MODELS)))
    try:                                            # onglet « Tendance » : ne doit jamais empêcher la publication de la page
        if a.demo:
            n = len([v for v in TENDANCE_VILLES if v in {x for x, _, _ in STATIONS}])
            coords = {x: (la, lo) for x, la, lo in STATIONS}
            pts = [(v, *coords[v]) for v in TENDANCE_VILLES if v in coords]
            tend = tendance(d, payloads=demo_data(len(pts), TENDANCE_MODELES, datetime(d.year, d.month, d.day) - timedelta(days=2), 8)) if pts else None
        else:
            tend = tendance(d)
    except Exception as e:
        print(f"Avertissement : tendance indisponible ({type(e).__name__} {e}).", file=sys.stderr)
        tend = None
    html = render(rows, d, datetime.now(PARIS).strftime("%d/%m/%Y %H:%M"), tend)
    Path(a.out).write_text(html, encoding="utf-8")
    logo = Path(__file__).with_name("logo.jpg")
    if logo.exists():
        cible = Path(a.out).resolve().parent / "logo.jpg"
        if cible != logo.resolve():                       # déjà au bon endroit : rien à copier
            shutil.copy(logo, cible)
    else:
        print("Avertissement : logo.jpg introuvable à côté de previ.py (la page s'affichera sans logo).", file=sys.stderr)
    manquants = [n for n, r, partial in rows if partial]
    print(f"OK -> {a.out}" + (f" | un seul modèle pour : {', '.join(manquants)}" if manquants else ""))

if __name__ == "__main__":
    main()
