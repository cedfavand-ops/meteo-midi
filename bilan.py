#!/usr/bin/env python3
"""
Météo-Midi : bilan de fiabilité des prévisions.

Compare, jour par jour et station par station, les prévisions archivées (data/forecasts)
aux observations Infoclimat (data/obs), puis écrit un rapport lisible.

Usage (dans le dossier qui contient « data ») :
    python3 bilan.py                      # tout l'historique disponible
    python3 bilan.py --jours 30           # seulement les 30 derniers jours
    python3 bilan.py --dossier autre/data # autre emplacement des données

Sorties : affichage à l'écran + data/bilan.md + data/bilan.json
Deux comparaisons :
  A. « modèle à l'emplacement de la station » : erreur propre au modèle (prévision calculée aux coordonnées de la station) ;
  B. « valeurs de la page » : prévision de la commune (celle qui est affichée) comparée à la station qui lui sert de référence ;
     elle inclut la différence d'emplacement entre la commune et la station.
"""
import argparse, json, math, sys
from datetime import date, datetime, timedelta
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

CLASSES = [0.1, 1, 2, 5, 10, 20, 50, 100, 150, 200]   # mêmes tranches de pluie que la page (bornes hautes incluses)
NOMS_CLASSES = ["0", "0,1 à 1", "1 à 2", "2 à 5", "5 à 10", "10 à 20", "20 à 50", "50 à 100", "100 à 150", "150 à 200", "> 200"]
VARS_T = [("tn", "Tn (minimale)"), ("tx", "Tx (maximale)"), ("t8h", "Température à 8 h"), ("t12h", "Température à 12 h"), ("t16h", "Température à 16 h")]
VARS_G = [("gmax", "Rafale maximale"), ("g8h", "Rafale à 8 h"), ("g12h", "Rafale à 12 h"), ("g16h", "Rafale à 16 h")]
N_MINI = 20           # en dessous, l'échantillon est trop petit pour conclure


def classe(v):
    if v < 0.1:
        return 0
    v = round(v, 1)
    for i, b in enumerate(CLASSES[1:], 1):
        if v <= b:
            return i
    return len(CLASSES)


def num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and not math.isnan(x)


def fr(x, nd=1, signe=False):
    if round(x, nd) == 0:                        # pas de « -0,0 »
        x = 0.0
    s = f"{x:+.{nd}f}" if (signe and x != 0) else f"{x:.{nd}f}"
    return s.replace(".", ",")


def pct(x):
    return f"{round(100 * x)} %"


# ------------------------------------------------------------------ chargement
def charger(dossier, jours=None):
    def lire(sous):
        out = {}
        for f in sorted((dossier / sous).glob("*.json")):
            try:
                out[f.stem] = json.loads(f.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"Avertissement : {f} illisible ({e})", file=sys.stderr)
        return out
    fc, ob = lire("forecasts"), lire("obs")
    try:
        meta = json.loads((dossier / "stations.json").read_text(encoding="utf-8"))
    except Exception:
        meta = {}
    if jours:
        limite = (date.today() - timedelta(days=jours)).isoformat()
        fc = {k: v for k, v in fc.items() if k >= limite}
    return fc, ob, meta


def paires(fc, ob, mode):
    """Liste de (jour, station, commune, prévu, observé)."""
    out = []
    for jour, F in fc.items():
        O = ob.get(jour)
        if not O:
            continue
        if mode == "points":
            for sid, fm in (F.get("points") or {}).items():
                om = O.get(sid)
                if om:
                    out.append((jour, sid, None, fm, om))
        else:
            for nom, fm in (F.get("communes") or {}).items():
                sid = fm.get("station")
                om = O.get(sid) if sid else None
                if om:
                    out.append((jour, sid, nom, fm, om))
    return out


# ------------------------------------------------------------------ statistiques
def stats_cont(P, var, tolerances):
    e = [fm[var] - om[var] for (_, _, _, fm, om) in P if num(fm.get(var)) and num(om.get(var))]
    n = len(e)
    if not n:
        return None
    r = {"n": n, "biais": sum(e) / n, "mae": sum(abs(x) for x in e) / n, "rmse": math.sqrt(sum(x * x for x in e) / n)}
    for t in tolerances:
        r[f"dans_{t}"] = sum(abs(x) <= t for x in e) / n
    pf = [fm[var] for (_, _, _, fm, om) in P if num(fm.get(var)) and num(om.get(var))]
    po = [om[var] for (_, _, _, fm, om) in P if num(fm.get(var)) and num(om.get(var))]
    r["moy_prevu"], r["moy_obs"] = sum(pf) / n, sum(po) / n
    return r


def stats_pluie(P):
    X = [(fm["rr"], om["rr"]) for (_, _, _, fm, om) in P if num(fm.get("rr")) and num(om.get("rr"))]
    n = len(X)
    if not n:
        return None
    ch = [(classe(f), classe(o)) for f, o in X]
    hits = sum(f >= 1 and o >= 1 for f, o in X)
    miss = sum(f < 1 and o >= 1 for f, o in X)
    fa = sum(f >= 1 and o < 1 for f, o in X)
    cn = n - hits - miss - fa
    return {"n": n, "biais_mm": sum(f - o for f, o in X) / n, "mae_mm": sum(abs(f - o) for f, o in X) / n,
            "tranche_exacte": sum(a == b for a, b in ch) / n, "a_une_tranche": sum(abs(a - b) <= 1 for a, b in ch) / n,
            "evenements_observes": hits + miss, "pod": hits / (hits + miss) if hits + miss else None,
            "far": fa / (hits + fa) if hits + fa else None, "bonnes_reponses": (hits + cn) / n,
            "hits": hits, "miss": miss, "fausses_alertes": fa, "pluie_totale_prevue": sum(f for f, _ in X), "pluie_totale_obs": sum(o for _, o in X)}


def par_station(P, vars_, tol):
    groupes = {}
    for p in P:
        groupes.setdefault(p[1] if p[2] is None else (p[2], p[1]), []).append(p)
    return {k: {v: stats_cont(g, v, tol) for v in vars_} for k, g in groupes.items()}


def calcule(P):
    return {"temperature": {v: stats_cont(P, v, (1, 2)) for v, _ in VARS_T},
            "rafales": {v: stats_cont(P, v, (10, 20)) for v, _ in VARS_G},
            "pluie": stats_pluie(P),
            "par_station": par_station(P, ("tn", "tx", "gmax"), (1, 2)),
            "jours": sorted({p[0] for p in P}), "n_paires": len(P)}


# ------------------------------------------------------------------ rédaction
def qualite_t(mae):
    return "très bon" if mae <= 1.0 else "bon" if mae <= 1.5 else "correct" if mae <= 2.5 else "à surveiller"


def tableau(lignes, entetes):
    s = "| " + " | ".join(entetes) + " |\n|" + "|".join("---" for _ in entetes) + "|\n"
    return s + "".join("| " + " | ".join(l) + " |\n" for l in lignes)


def verdicts(R, libelle):
    L = []
    for v, nom in VARS_T[:2]:
        s = R["temperature"][v]
        if not s:
            continue
        sens = "trop chaudes" if s["biais"] > 0.3 else "trop froides" if s["biais"] < -0.3 else "bien centrées"
        L.append(f"{nom} : prévisions {sens} (biais {fr(s['biais'], 1, True)} °C), erreur moyenne {fr(s['mae'])} °C ({qualite_t(s['mae'])}), "
                 f"{pct(s['dans_1'])} des jours à ±1 °C et {pct(s['dans_2'])} à ±2 °C.")
    g = R["rafales"]["gmax"]
    if g:
        sens = "surestimées" if g["biais"] > 5 else "sous-estimées" if g["biais"] < -5 else "globalement justes"
        L.append(f"Rafale maximale : {sens} (biais {fr(g['biais'], 0, True)} km/h, erreur moyenne {fr(g['mae'], 0)} km/h ; "
                 f"moyenne prévue {fr(g['moy_prevu'], 0)} km/h contre {fr(g['moy_obs'], 0)} km/h observés). "
                 "Une station au sol et un modèle à 10 m ne mesurent pas tout à fait la même chose : l'écart dépend beaucoup de l'exposition de la station.")
    p = R["pluie"]
    if p and p["evenements_observes"]:
        L.append(f"Pluie : sur {p['evenements_observes']} jour(s) de pluie observée (≥ 1 mm), {pct(p['pod'])} ont été prévus"
                 + (f" ; {pct(p['far'])} des alertes de pluie prévues ne se sont pas confirmées" if p["far"] is not None else "") + ".")
    elif p:
        L.append(f"Pluie : aucun jour de pluie ≥ 1 mm observé sur la période ({p['n']} comparaisons) ; "
                 f"{p['fausses_alertes']} fausse(s) alerte(s) de pluie.")
    return L


def section(titre, R, noms):
    if not R["n_paires"]:
        return f"## {titre}\n\nAucune comparaison possible pour l'instant.\n\n"
    jours = R["jours"]
    out = [f"## {titre}\n", f"{R['n_paires']} comparaisons station-jour, du {jours[0]} au {jours[-1]} ({len(jours)} jour(s)).\n"]
    if len(jours) < N_MINI:
        out.append(f"> Échantillon encore faible ({len(jours)} jour(s)) : ces chiffres donnent une première idée, "
                   f"mais il faut au moins {N_MINI} jours pour des conclusions solides.\n")
    out.append("\n**En clair**\n\n" + "".join(f"- {l}\n" for l in verdicts(R, titre)) + "\n")
    lignes = []
    for v, nom in VARS_T:
        s = R["temperature"][v]
        if s:
            lignes.append([nom, str(s["n"]), fr(s["biais"], 1, True), fr(s["mae"]), fr(s["rmse"]), pct(s["dans_1"]), pct(s["dans_2"])])
    out.append("**Températures (°C)**\n\n" + tableau(lignes, ["Grandeur", "n", "Biais", "Erreur moy.", "RMSE", "à ±1 °C", "à ±2 °C"]) + "\n")
    lignes = []
    for v, nom in VARS_G:
        s = R["rafales"][v]
        if s:
            lignes.append([nom, str(s["n"]), fr(s["biais"], 0, True), fr(s["mae"], 0), pct(s["dans_10"]), pct(s["dans_20"])])
    if lignes:
        out.append("**Rafales (km/h)**\n\n" + tableau(lignes, ["Grandeur", "n", "Biais", "Erreur moy.", "à ±10 km/h", "à ±20 km/h"]) + "\n")
    p = R["pluie"]
    if p:
        out.append("**Pluie sur 24 h**\n\n" + tableau([[str(p["n"]), pct(p["tranche_exacte"]), pct(p["a_une_tranche"]),
                   fr(p["biais_mm"], 1, True) + " mm", str(p["evenements_observes"]), "–" if p["pod"] is None else pct(p["pod"]),
                   str(p["fausses_alertes"])]], ["n", "Bonne tranche", "À une tranche près", "Biais", "Jours de pluie ≥ 1 mm", "Détectés", "Fausses alertes"]) + "\n")
    lignes = []
    for k, st in sorted(R["par_station"].items(), key=lambda kv: str(kv[0])):
        nom = (k if isinstance(k, str) else f"{k[0]} ({k[1]})")
        nom = noms.get(k, nom) if isinstance(k, str) else nom
        c = lambda v, nd=1, sg=True: "–" if not st[v] else fr(st[v]["biais"], nd, sg)
        m = lambda v, nd=1: "–" if not st[v] else fr(st[v]["mae"], nd)
        n = max([st[v]["n"] for v in st if st[v]] or [0])
        lignes.append([nom, str(n), c("tn"), m("tn"), c("tx"), m("tx"), c("gmax", 0), m("gmax", 0)])
    out.append("**Par station**\n\n" + tableau(lignes, ["Station", "jours", "Tn biais", "Tn err.", "Tx biais", "Tx err.", "Rafale biais", "Rafale err."]) + "\n")
    return "".join(out)


def jsonable(o):
    """Clés composées (commune, station) -> texte, pour pouvoir écrire le fichier JSON."""
    if isinstance(o, dict):
        return {(" / ".join(map(str, k)) if isinstance(k, tuple) else str(k)): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(x) for x in o]
    return o


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dossier", default="data", help="dossier des données (défaut : data)")
    ap.add_argument("--jours", type=int, help="ne garder que les N derniers jours")
    a = ap.parse_args()
    dossier = Path(a.dossier)
    fc, ob, meta = charger(dossier, a.jours)
    if not fc or not ob:
        sys.exit(f"Rien à comparer : il faut des fichiers dans {dossier}/forecasts ET {dossier}/obs "
                 f"(prévisions : {len(fc)} jour(s), observations : {len(ob)} jour(s)).")
    noms = {sid: (m or {}).get("name", sid) for sid, m in meta.items()}
    A = calcule(paires(fc, ob, "points"))
    B = calcule(paires(fc, ob, "communes"))
    communs = sorted(set(fc) & set(ob))
    rapport = (f"# Bilan de fiabilité des prévisions Météo-Midi\n\n_Édité le {datetime.now().strftime('%d/%m/%Y %H:%M')}._\n\n"
               f"Données disponibles : prévisions archivées pour {len(fc)} jour(s), observations pour {len(ob)} jour(s), "
               f"dont {len(communs)} jour(s) communs{' (du ' + communs[0] + ' au ' + communs[-1] + ')' if communs else ''}.\n\n"
               "Les prévisions sont celles de la veille au soir (échéance de 12 à 36 h). Erreur = prévu − observé : "
               "un biais positif signifie des prévisions trop élevées.\n\n"
               + section("A. Le modèle à l'emplacement de la station", A, noms)
               + section("B. Les valeurs affichées sur la page (commune comparée à sa station de référence)", B, noms)
               + "## Limites\n\n- Seules les stations Infoclimat de type StatIC sont disponibles ; certaines ne mesurent que la température.\n"
               "- Les observations sont ponctuelles : une rafale ou une pluie locale peut échapper à la station tout en étant bien prévue à quelques kilomètres.\n"
               "- Un biais n'est exploitable pour corriger les prévisions qu'une fois confirmé sur plusieurs semaines.\n")
    print(rapport)
    dossier.mkdir(parents=True, exist_ok=True)
    (dossier / "bilan.md").write_text(rapport, encoding="utf-8")
    (dossier / "bilan.json").write_text(json.dumps(jsonable({"modele_a_la_station": A, "valeurs_de_la_page": B}), ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"\nRapport écrit dans {dossier / 'bilan.md'} et {dossier / 'bilan.json'}")


if __name__ == "__main__":
    main()
