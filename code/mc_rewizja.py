# -*- coding: utf-8 -*-
"""
MC_REWIZJA - przeliczenia do rewizji BPASTS (luki [P] i [W] manuskryptu).

Uruchamiac z folderu Laboratorium (tam, gdzie lezy kontrola_rewizji.py):

    python mc_rewizja.py --test          sprawdzenie (okolo 5 min)
    python mc_rewizja.py --zadanie P     poprawiony EWNS, regula losowej chwili,
                                         N-1 z poprawka (okolo 1-1,5 h na 7 procesach)
    python mc_rewizja.py --zadanie W     wrazliwosc i dodatkowe ziarna (okolo 1,5 h)

Serie kontrolne (sigma = 0) licza sie szybko: identyczne migawki (np. wszystkie
migawki bez awarii) sa liczone raz. Najdluzej trwaja serie podstawowe D-Town.

Opcje:
    --siec net3,hanoi,dtown   tylko wybrane sieci
    --procesy N               liczba procesow (domyslnie rdzenie - 1)
    --od-nowa                 liczy od nowa serie, ktore juz sa policzone
    --wyniki KATALOG          gdzie szukac oryginalnych serii MC2 i plikow .inp

Skrypt niczego nie nadpisuje w istniejacych folderach serii. Wszystko trafia
do folderu wyniki_rewizji/ i do archiwum wyniki_rewizji.zip. Przerwany
przebieg mozna wznowic tym samym poleceniem: policzone serie sa pomijane.

Co liczy (zgodnie z MC2.py, z trzema zmianami opisanymi w manuskrypcie):
  1. Scenariusze (awarie, mnoznik) losowane DOKLADNIE jak w MC2.py
     (te same ziarno i kolejnosc losowan), wiec serie P odtwarzaja serie
     z artykulu migawka po migawce; skrypt to sprawdza.
  2. Poprawiony bilans: pobor rzeczywisty ograniczony do [0, pobor
     oczekiwany], a w wezle o wysokosci niefizycznej (cisnienie <= 0 albo
     wyzsze niz najwyzsza wysokosc mozliwa w systemie) pobor = 0 i deficyt.
  3. Regula losowej chwili: chwila t_k losowana jednostajnie w oknie,
     awaria od t_k - a_k, a_k ~ U(0, MTTR); t_k i a_k z osobnego
     generatora (ziarno + 1), wiec awarie i mnozniki sa takie same.
"""
import argparse
import glob
import hashlib
import json
import multiprocessing as mp
import os
import pickle
import platform
import shutil
import sys
import time
import traceback

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# KONFIGURACJA (jak w MC2.py i w artykule)
# ---------------------------------------------------------------------------
SIECI = {
    "net3": dict(plik="Net3.inp", prog=21.09, czas_h=24, okno_od_h=0,
                 md5="9c77037a2cda2ed5a79eec880a64dcb9"),
    "hanoi": dict(plik="hanoi.inp", prog=30.00, czas_h=24, okno_od_h=0,
                  md5="8066866c9dc99e485c833ea9c66ad519"),
    "dtown": dict(plik="d-town.inp", prog=25.00, czas_h=48, okno_od_h=24,
                  md5="abdc05d09b2ced0f1db968f5bd9a1bc7"),
}
N_ITERACJI = 10000
ZIARNO = 42
LAMBDA = 0.5
MTTR_H = 8.0
SIGMA_PODST = 0.10
HMIN = 0.0
ZIARNA_STABILNOSCI = [101, 202, 303, 404]

WYJ = os.path.abspath("wyniki_rewizji")
POMIJANE = {"wyniki_rewizji", "raport_rewizji", "tmp_mc_procesy", "tmp_mc3",
            ".git", "venv", ".venv", "__pycache__", "env", "site-packages"}


# ---------------------------------------------------------------------------
# NARZEDZIA
# ---------------------------------------------------------------------------
class Tee:
    def __init__(self, sciezka):
        self.ekran = sys.stdout
        self.plik = open(sciezka, "a", encoding="utf-8")

    def write(self, s):
        self.ekran.write(s)
        self.plik.write(s)

    def flush(self):
        self.ekran.flush()
        self.plik.flush()


def md5(sciezka):
    h = hashlib.md5()
    with open(sciezka, "rb") as f:
        for blok in iter(lambda: f.read(1 << 20), b""):
            h.update(blok)
    return h.hexdigest()


def naglowek(t):
    print("\n" + "=" * 78 + f"\n{t}\n" + "=" * 78, flush=True)


def znajdz_pliki(korzen, nazwa):
    wynik = []
    for katalog, pod, pliki in os.walk(korzen):
        pod[:] = [d for d in pod if d not in POMIJANE]
        for f in pliki:
            if f.lower() == nazwa.lower():
                wynik.append(os.path.join(katalog, f))
    return sorted(wynik)


def plik_sieci(korzen, siec):
    """Kopia .inp o sumie kontrolnej z serii artykulu (K4)."""
    cfg = SIECI[siec]
    kopie = znajdz_pliki(korzen, cfg["plik"])
    for k in kopie:
        if md5(k) == cfg["md5"]:
            return k
    if kopie:
        print(f"UWAGA: zadna kopia {cfg['plik']} nie ma sumy z serii artykulu;"
              f" uzywam {kopie[0]}")
        return kopie[0]
    raise FileNotFoundError(f"Nie znaleziono pliku {cfg['plik']}")


def zapisz_bezpiecznie(df, sciezka, **kw):
    """Zapis CSV przez plik tymczasowy i fsync: twardy restart komputera
    nie zostawi pliku pelnego zer, ktory wygladalby na gotowy."""
    tmp = sciezka + ".tmp"
    df.to_csv(tmp, encoding="utf-8-sig", **kw)
    with open(tmp, "rb+") as f:
        os.fsync(f.fileno())
    os.replace(tmp, sciezka)


def zapisz_json_bezpiecznie(obj, sciezka):
    tmp = sciezka + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, sciezka)


def plik_poprawny(sciezka, csv=True):
    """Czy plik istnieje, nie zawiera bajtow zerowych i daje sie wczytac."""
    if not os.path.exists(sciezka) or os.path.getsize(sciezka) == 0:
        return False
    try:
        with open(sciezka, "rb") as f:
            if b"\x00" in f.read():
                return False
        if csv:
            return len(pd.read_csv(sciezka)) > 0
        json.load(open(sciezka, encoding="utf-8"))
        return True
    except Exception:  # noqa: BLE001
        return False


def indeks_int(df):
    df = df.copy()
    df.index = np.round(np.asarray(df.index, dtype=float)).astype(np.int64)
    return df


# ---------------------------------------------------------------------------
# MODEL I SYMULACJA BAZOWA
# ---------------------------------------------------------------------------
def gorna_granica_wysokosci(wn):
    """Najwyzsza wysokosc fizycznie mozliwa w systemie [m]: najwyzsze
    zwierciadlo zbiornika (rezerwuar lub zbiornik przy max. napelnieniu)
    plus suma wysokosci zamkniecia wszystkich pomp."""
    H = []
    for r in wn.reservoir_name_list:
        rez = wn.get_node(r)
        h = float(rez.base_head)
        try:
            pat = rez.head_timeseries.pattern
            if pat is not None:
                h *= float(max(pat.multipliers))
        except Exception:  # noqa: BLE001
            pass
        H.append(h)
    for t in wn.tank_name_list:
        zb = wn.get_node(t)
        H.append(float(zb.elevation) + float(zb.max_level))
    zamkniecie = 0.0
    for p in wn.pump_name_list:
        pompa = wn.get_link(p)
        try:
            pkt = list(pompa.get_pump_curve().points)
            h = max(float(q[1]) for q in pkt)
            zamkniecie += h * (4.0 / 3.0 if len(pkt) == 1 else 1.0)
        except Exception:  # noqa: BLE001
            zamkniecie += 200.0     # pompa mocy: hojny zapas
    return max(H) + zamkniecie


def przygotuj(siec, korzen, prog_mnoznik=1.0, tylko_model=False):
    import wntr
    cfg = SIECI[siec]
    sciezka = plik_sieci(korzen, siec)
    prog = cfg["prog"] * prog_mnoznik
    wn = wntr.network.WaterNetworkModel(sciezka)
    wn.options.hydraulic.demand_model = "PDD"
    wn.options.hydraulic.required_pressure = prog
    wn.options.hydraulic.minimum_pressure = HMIN
    wn.options.time.duration = int(cfg["czas_h"] * 3600)
    okno_od = int(cfg["okno_od_h"] * 3600)
    info = {"siec": siec, "plik": sciezka, "md5": md5(sciezka), "prog": prog,
            "okno_od_s": okno_od, "czas_s": int(cfg["czas_h"] * 3600)}
    if tylko_model:
        return wn, None, info
    katalog = os.path.join(WYJ, "tmp_mc3", f"baza_{os.getpid()}")
    os.makedirs(katalog, exist_ok=True)
    stary = os.getcwd()
    os.chdir(katalog)
    try:
        res = wntr.sim.EpanetSimulator(wn).run_sim(
            file_prefix="baza", convergence_error=True)
    finally:
        os.chdir(stary)
    P = indeks_int(res.node["pressure"].loc[:, wn.junction_name_list])
    P = P.loc[P.index >= okno_od]
    pmin = P.min(axis=0)
    wykluczone = sorted(pmin[pmin < prog].index)
    J = [j for j in wn.junction_name_list if j not in wykluczone]
    Hmax = gorna_granica_wysokosci(wn)
    pmax = np.array([Hmax - float(wn.get_node(j).elevation) + 1.0 for j in J])
    zbyt_wysokie = int((P.loc[:, J].values > pmax[None, :]).sum())
    info.update({"wykluczone": wykluczone, "J": J, "H_max": Hmax,
                 "p_bazowe_max": float(P.loc[:, J].values.max()),
                 "bazowe_ponad_granica": zbyt_wysokie,
                 "zapas_min": float((pmin[J] - prog).min()),
                 "report_step": int(wn.options.time.report_timestep),
                 "pmax": pmax.tolist()})
    return wn, J, info


def niedostepnosc(wn, lam, mttr_h):
    U = {}
    dl = wn.query_link_attribute("length")
    for p in wn.pipe_name_list:
        r = lam * (dl[p] / 1000.0) * (mttr_h / 8760.0)
        U[p] = r / (1.0 + r)
    return U


def scenariusze(U, n, ziarno, sigma, chwila=None):
    """Losowanie identyczne z MC2.losuj_migawke; opcjonalnie chwila oceny."""
    rng = np.random.default_rng(ziarno)
    rng2 = np.random.default_rng(ziarno + 1) if chwila else None
    wynik = []
    for i in range(n):
        awarie = [p for p, u in U.items() if rng.random() < u]
        m = max(0.0, rng.normal(1.0, sigma))
        if chwila:
            siatka, mttr_s = chwila
            t_k = int(siatka[rng2.integers(len(siatka))])
            a = rng2.uniform(0.0, mttr_s, size=len(awarie))
            starty = [int(np.floor((t_k - ai) / 60.0) * 60) for ai in a]
            wynik.append((i, awarie, m, t_k, starty))
        else:
            wynik.append((i, awarie, m, None, None))
    return wynik


# ---------------------------------------------------------------------------
# PROCES ROBOCZY
# ---------------------------------------------------------------------------
_G = {}


def _init(bufor, J, okno_od, prog, pmax, katalog):
    global _G
    _G = {"bufor": bufor, "J": list(J), "okno": int(okno_od),
          "prog": float(prog), "pmax": np.asarray(pmax, dtype=float)}
    moj = os.path.join(katalog, f"pid_{os.getpid()}")
    os.makedirs(moj, exist_ok=True)
    for z in ("TMP", "TEMP", "TMPDIR"):
        os.environ[z] = moj
    os.chdir(moj)


def _ocen(P, R, O):
    """P, R, O: tablice (kroki x wezly). Zwraca slownik wskaznikow."""
    prog, pmax = _G["prog"], _G["pmax"]
    hi = P > pmax[None, :]
    zero = (P <= HMIN) | hi
    Rt = np.where(zero, 0.0, np.minimum(np.maximum(R, 0.0), O))
    def_orig = P.min(axis=0) < prog
    def_corr = def_orig | hi.any(axis=0)
    Om, Rm = O.mean(axis=0), Rt.mean(axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(Om > 1e-12, Rm / Om, np.nan)
    return {"zbiegla": True,
            "d_orig": np.flatnonzero(def_orig).astype(np.int32),
            "d_corr": np.flatnonzero(def_corr).astype(np.int32),
            "ewns_orig": float(np.clip(O - R, 0, None).mean(axis=0).sum()),
            "ewns_clip0": float(np.clip(O - np.maximum(R, 0.0), 0, None)
                                .mean(axis=0).sum()),
            "ewns_corr": float((O - Rt).mean(axis=0).sum()),
            "O_sum": float(Om.sum()),
            "ratio": ratio.astype(np.float32),
            "n_hi": int(hi.sum()), "n_wezlow_hi": int(hi.any(axis=0).sum()),
            "n_ujemnych_r": int((R < -1e-9).sum()),
            "n_r_ponad_O": int((R > O * 1.0001 + 1e-9).sum())}


def _symuluj(zad):
    """zad = (klucz, awarie, mnoznik, t_k, starty); t_k None = regula glowna."""
    import wntr
    from wntr.network.controls import Control, ControlAction, SimTimeCondition
    klucz, awarie, m, t_k, starty = zad
    wn = pickle.loads(_G["bufor"])
    wn.options.hydraulic.demand_multiplier = m
    if t_k is None:
        for p in awarie:
            wn.get_link(p).initial_status = wntr.network.LinkStatus.Closed
    else:
        wn.options.time.duration = int(t_k)
        for p, s in zip(awarie, starty):
            rura = wn.get_link(p)
            if s <= 0:
                rura.initial_status = wntr.network.LinkStatus.Closed
            else:
                warunek = SimTimeCondition(wn, "=", int(s))
                akcja = ControlAction(rura, "status",
                                      wntr.network.LinkStatus.Closed)
                wn.add_control(f"awaria_{p}", Control(warunek, akcja))
    try:
        res = wntr.sim.EpanetSimulator(wn).run_sim(file_prefix="tmp_mc3",
                                                   convergence_error=True)
        if res.node["pressure"].empty:
            raise RuntimeError("puste wyniki")
    except Exception as e:  # noqa: BLE001
        return klucz, {"zbiegla": False, "blad": str(e)[:300]}
    J = _G["J"]
    P = indeks_int(res.node["pressure"].loc[:, J])
    R = indeks_int(res.node["demand"].loc[:, J])
    O = indeks_int(wntr.metrics.expected_demand(wn).loc[:, J])
    if t_k is None:
        idx = P.index[P.index >= _G["okno"]]
    else:
        dost = P.index[P.index <= int(t_k)]
        idx = dost[-1:] if len(dost) else P.index[-1:]
    O = O.reindex(idx)
    if O.isna().any().any():
        return klucz, {"zbiegla": False, "blad": "brak zapotrzebowania "
                       "oczekiwanego w krokach okna"}
    wynik = _ocen(P.loc[idx].values.astype(float),
                  R.loc[idx].values.astype(float), O.values.astype(float))
    wynik["t_ocena"] = int(idx[-1])
    return klucz, wynik


def policz(zadania, wn, J, info, procesy, opis):
    """Liczy unikalne zadania w puli; zwraca slownik klucz -> wynik."""
    katalog = os.path.join(WYJ, "tmp_mc3", "procesy")
    os.makedirs(katalog, exist_ok=True)
    bufor = pickle.dumps(wn)
    wyniki = {}
    start = time.time()
    try:
        from tqdm import tqdm
    except ImportError:  # noqa: BLE001
        tqdm = None
    porcja = max(1, len(zadania) // (procesy * 40))
    with mp.Pool(processes=procesy, initializer=_init,
                 initargs=(bufor, J, info["okno_od_s"], info["prog"],
                           info["pmax"], katalog)) as pula:
        it = pula.imap_unordered(_symuluj, zadania, chunksize=porcja)
        if tqdm:
            it = tqdm(it, total=len(zadania), desc=opis)
        for k, w in it:
            wyniki[k] = w
    shutil.rmtree(katalog, ignore_errors=True)
    return wyniki, time.time() - start


# ---------------------------------------------------------------------------
# SERIA MONTE CARLO
# ---------------------------------------------------------------------------
def klucz_glowny(awarie, m):
    return ("G", tuple(awarie), float(m))


def klucz_chwili(awarie, m, t_k, starty):
    st = tuple(max(0, s) for s in starty)
    return ("C", tuple(awarie), float(m), int(t_k), st)


def agreguj(scen, wyniki, J, U, regula):
    """Wskazniki serii z wynikow migawek (regula 'G' albo 'C')."""
    nJ = len(J)
    wiersze = []
    lolp_o = np.zeros(nJ)
    lolp_c = np.zeros(nJ)
    suma_r = np.zeros(nJ)
    licz_r = np.zeros(nJ)
    for (i, awarie, m, t_k, starty) in scen:
        k = (klucz_glowny(awarie, m) if regula == "G"
             else klucz_chwili(awarie, m, t_k, starty))
        w = wyniki[k]
        r = {"iteracja": i, "awarie": ";".join(awarie),
             "n_awarii": len(awarie), "mnoznik": m,
             "t_k_h": None if t_k is None else t_k / 3600.0,
             "zbiegla": w["zbiegla"]}
        if w["zbiegla"]:
            lolp_o[w["d_orig"]] += 1
            lolp_c[w["d_corr"]] += 1
            ok = np.isfinite(w["ratio"])
            suma_r[ok] += w["ratio"][ok]
            licz_r[ok] += 1
            r.update({"d_orig": len(w["d_orig"]), "d_corr": len(w["d_corr"]),
                      "ewns_orig": w["ewns_orig"], "ewns_clip0": w["ewns_clip0"],
                      "ewns_corr": w["ewns_corr"], "O_sum": w["O_sum"],
                      "n_wezlow_hi": w["n_wezlow_hi"],
                      "n_ujemnych_r": w["n_ujemnych_r"],
                      "n_r_ponad_O": w["n_r_ponad_O"]})
        else:
            r["blad"] = w.get("blad")
        wiersze.append(r)
    df = pd.DataFrame(wiersze)
    ok = df[df["zbiegla"]]
    N = len(ok)
    A = np.where(licz_r > 0, suma_r / np.maximum(licz_r, 1), np.nan)
    wezly = pd.DataFrame({"wezel": J, "LOLP_orig_proc": 100 * lolp_o / N,
                          "LOLP_corr_proc": 100 * lolp_c / N,
                          "dostepnosc": A,
                          "ma_pobor": licz_r > 0})
    Osr = ok["O_sum"].mean()
    s = {
        "N_zbieznych": N, "niezbieznych": int((~df["zbiegla"]).sum()),
        "migawek_z_awaria": int((ok["n_awarii"] > 0).sum()),
        "migawek_z_>1_awaria": int((ok["n_awarii"] > 1).sum()),
        "LOLP_sys_orig_proc": 100 * (ok["d_orig"] > 0).mean(),
        "LOLP_sys_corr_proc": 100 * (ok["d_corr"] > 0).mean(),
        "migawek_z_deficytem_corr": int((ok["d_corr"] > 0).sum()),
        "LOLP_sr_orig_proc": 100 * ok["d_orig"].sum() / (N * len(J)),
        "LOLP_sr_corr_proc": 100 * ok["d_corr"].sum() / (N * len(J)),
        "LOLP_max_wezlowe_corr_proc": float(wezly["LOLP_corr_proc"].max()),
        "dostepnosc_sr_Jplus": float(np.nanmean(A[licz_r > 0])),
        "dostepnosc_min": float(np.nanmin(A[licz_r > 0])),
        "wezlow_Jplus": int((licz_r > 0).sum()), "wezlow_J": len(J),
        "O_sr_m3s": Osr,
        "EWNS_orig_m3s": ok["ewns_orig"].mean(),
        "EWNS_clip0_m3s": ok["ewns_clip0"].mean(),
        "EWNS_corr_m3s": ok["ewns_corr"].mean(),
        "EWNS_corr_m3d": 86400 * ok["ewns_corr"].mean(),
        "EWNS_corr_proc_O": 100 * ok["ewns_corr"].mean() / Osr,
        "EWNS_corr_max_m3d": 86400 * ok["ewns_corr"].max(),
        "EWNS_corr_max_do_O": float((ok["ewns_corr"] / ok["O_sum"]).max()),
        "EWNS_orig_max_m3d": 86400 * ok["ewns_orig"].max(),
        "migawek_EWNS_orig>O": int((ok["ewns_orig"] > 1.0001 * ok["O_sum"]).sum()),
        "migawek_EWNS_corr>O": int((ok["ewns_corr"] > 1.0001 * ok["O_sum"]).sum()),
        "migawek_z_wezlem_niefizycznym": int((ok["n_wezlow_hi"] > 0).sum()),
        "migawek_z_ujemnym_r": int((ok["n_ujemnych_r"] > 0).sum()),
        "E_d_corr": ok["d_corr"].mean(), "E_d_orig": ok["d_orig"].mean(),
    }
    # przewody (krytycznosc wg reguly)
    przew = {}
    for _, r in ok.iterrows():
        if not r["awarie"]:
            continue
        lst = r["awarie"].split(";")
        for p in lst:
            e = przew.setdefault(p, {"n_p": 0, "n_poj": 0, "s_corr": 0.0,
                                     "s_orig": 0.0})
            e["n_p"] += 1
            e["n_poj"] += int(len(lst) == 1)
            e["s_corr"] += r["d_corr"]
            e["s_orig"] += r["d_orig"]
    pr = pd.DataFrame([{"przewod": p, "U_p": U[p], "n_p": e["n_p"],
                        "n_pojedynczych": e["n_poj"],
                        "C_p_corr": e["s_corr"] / e["n_p"],
                        "C_p_orig": e["s_orig"] / e["n_p"]}
                       for p, e in przew.items()])
    if len(pr):
        pr["R_p"] = pr["U_p"] * pr["C_p_corr"]
        pr = pr.sort_values(["C_p_corr", "U_p", "przewod"],
                            ascending=[False, False, True])
        s["suma_U_C"] = float(pr["R_p"].sum())
        s["przewodow_wylosowanych"] = len(pr)
        s["przewodow_C>0"] = int((pr["C_p_corr"] > 0).sum())
        s["top10_C"] = ";".join(pr.head(10)["przewod"])
    return df, wezly, pr, s


def porownaj_z_mc2(df, korzen, siec, sigma, okno_od_h):
    """Porownanie z oryginalnym pickle MC2 (jesli istnieje)."""
    for pk in glob.glob(os.path.join(korzen, "**", f"etap3_wyniki_mc_{siec}.pickle"),
                        recursive=True):
        czesci = set(os.path.normpath(pk).split(os.sep))
        if czesci & (POMIJANE | {"Wszytko"}):
            continue
        meta_p = os.path.join(os.path.dirname(pk), "mc_metadane.json")
        if not os.path.exists(meta_p):
            continue
        meta = json.load(open(meta_p, encoding="utf-8"))
        if (meta.get("nazwa") != siec or abs(float(meta.get("sigma_popytu", -1)) - sigma) > 1e-9
                or int(meta.get("okno_oceny_od_h", -1)) != int(okno_od_h)):
            continue
        org = pd.read_pickle(pk).sort_values("iteracja").set_index("iteracja")
        nowe = df.set_index("iteracja")
        wsp = nowe.index.intersection(org.index)
        aw = sum(";".join(org.loc[i, "awarie"]) != nowe.loc[i, "awarie"] for i in wsp)
        mn = int((np.abs(org.loc[wsp, "mnoznik"].astype(float)
                         - nowe.loc[wsp, "mnoznik"].astype(float)) > 1e-12).sum())
        okk = [i for i in wsp if org.loc[i, "zbiegla"] and nowe.loc[i, "zbiegla"]]
        dd = sum(len(org.loc[i, "deficytowe"]) != nowe.loc[i, "d_orig"] for i in okk)
        ew = sum(abs(float(org.loc[i, "niedobor_calk"]) - nowe.loc[i, "ewns_orig"])
                 > 1e-6 * max(1.0, abs(float(org.loc[i, "niedobor_calk"]))) for i in okk)
        return {"oryginal": os.path.relpath(pk), "porownanych": len(wsp),
                "rozne_awarie": int(aw), "rozne_mnozniki": mn,
                "rozne_d": int(dd), "rozne_EWNS_MC2": int(ew),
                "werdykt": "ZGODNE" if aw + mn + dd + ew == 0 else "ROZNICE"}
    return {"oryginal": None, "werdykt": "brak oryginalu"}


def seria(defn, korzen, procesy, od_nowa=False):
    """defn: slownik z kluczami etykieta, siec, sigma, lam, mttr_h, prog_mn,
    ziarno, chwila (bool), n."""
    kat = os.path.join(WYJ, defn["zadanie"], defn["etykieta"])
    plik_s = os.path.join(kat, "podsumowanie.json")
    if not od_nowa and plik_poprawny(plik_s, csv=False):
        potrzebne = [os.path.join(kat, f"{r}_{suf}.csv")
                     for r in (("wezly", "przewody", "migawki")
                               if defn["zadanie"] == "P" else ("wezly", "przewody"))
                     for suf in (["glowna", "chwila"] if defn.get("chwila")
                                 else ["glowna"])]
        if all(plik_poprawny(f) for f in potrzebne):
            print(f"{defn['etykieta']}: juz policzona - pomijam")
            return json.load(open(plik_s, encoding="utf-8"))
        print(f"{defn['etykieta']}: pliki uszkodzone - licze od nowa")
    elif os.path.exists(plik_s) and not od_nowa:
        print(f"{defn['etykieta']}: pliki uszkodzone - licze od nowa")
    os.makedirs(kat, exist_ok=True)
    naglowek(f"SERIA {defn['etykieta']}")
    t0 = time.time()
    wn, J, info = przygotuj(defn["siec"], korzen, defn.get("prog_mn", 1.0))
    print(f"plik {info['plik']} (md5 {info['md5']}), prog {info['prog']:.2f} m,"
          f" wykluczonych {len(info['wykluczone'])}, ocenianych {len(J)},"
          f" H_max {info['H_max']:.1f} m")
    U = niedostepnosc(wn, defn["lam"], defn["mttr_h"])
    chwila = None
    if defn.get("chwila"):
        krok = info["report_step"]
        siatka = np.arange(info["okno_od_s"], info["czas_s"], krok)
        chwila = (siatka, defn["mttr_h"] * 3600.0)
    scen = scenariusze(U, defn["n"], defn["ziarno"], defn["sigma"], chwila)
    zad = {}
    for (i, aw, m, t_k, st) in scen:
        k = klucz_glowny(aw, m)
        zad.setdefault(k, (k, aw, m, None, None))
        if chwila:
            k2 = klucz_chwili(aw, m, t_k, st)
            zad.setdefault(k2, (k2, aw, m, t_k, st))
    print(f"migawek {len(scen)}, unikalnych obliczen {len(zad)}")
    wyniki, czas = policz(list(zad.values()), wn, J, info, procesy,
                          defn["etykieta"])
    podsum = {"etykieta": defn["etykieta"], "siec": defn["siec"],
              "sigma": defn["sigma"], "lambda": defn["lam"],
              "mttr_h": defn["mttr_h"], "prog_m": info["prog"],
              "ziarno": defn["ziarno"], "okno_od_h": info["okno_od_s"] / 3600,
              "wykluczonych": len(info["wykluczone"]), "H_max": info["H_max"],
              "czas_min": round((time.time() - t0) / 60, 2),
              "obliczen": len(zad)}
    for regula in (["G", "C"] if chwila else ["G"]):
        df, wezly, pr, s = agreguj(scen, wyniki, J, U, regula)
        suf = "glowna" if regula == "G" else "chwila"
        if defn["zadanie"] == "P":
            zapisz_bezpiecznie(df, os.path.join(kat, f"migawki_{suf}.csv"),
                               index=False)
        zapisz_bezpiecznie(wezly, os.path.join(kat, f"wezly_{suf}.csv"),
                           index=False)
        zapisz_bezpiecznie(pr, os.path.join(kat, f"przewody_{suf}.csv"),
                           index=False)
        for k, v in s.items():
            podsum[f"{suf}:{k}"] = v
        if regula == "G" and defn["ziarno"] == ZIARNO and defn["lam"] == LAMBDA \
                and defn["mttr_h"] == MTTR_H and defn.get("prog_mn", 1.0) == 1.0:
            por = porownaj_z_mc2(df, korzen, defn["siec"], defn["sigma"],
                                 info["okno_od_s"] / 3600)
            for k, v in por.items():
                podsum[f"zgodnosc_MC2:{k}"] = v
    zapisz_json_bezpiecznie(podsum, plik_s)
    for k, v in podsum.items():
        print(f"    {k:42s} {v}")
    return podsum


# ---------------------------------------------------------------------------
# N-1 Z POPRAWKA I TOPOLOGIA
# ---------------------------------------------------------------------------
def topologia(wn, J):
    import networkx as nx
    Gm = wn.to_graph().to_undirected()
    zrodla = set(wn.reservoir_name_list) | set(wn.tank_name_list)
    rez = set(wn.reservoir_name_list)
    Jset = set(J)

    def odciete(G, zr):
        return sum(len(k & Jset) for k in nx.connected_components(G) if not k & zr)

    baza_k = nx.number_connected_components(Gm)
    b_o, b_r = odciete(Gm, zrodla), odciete(Gm, rez)
    dz = nx.multi_source_dijkstra_path_length(nx.Graph(Gm), rez)
    wynik = {}
    for p in wn.link_name_list:
        l = wn.get_link(p)
        u, v = l.start_node_name, l.end_node_name
        H = Gm.copy()
        try:
            H.remove_edge(u, v, key=p)
        except Exception:  # noqa: BLE001
            kl = [k for (a, b, k) in H.edges(keys=True) if {a, b} == {u, v}]
            if kl:
                H.remove_edge(u, v, key=kl[0])
        wynik[p] = {"rodzaj": type(l).__name__,
                    "most": nx.number_connected_components(H) > baza_k,
                    "odciete_od_zrodel_i_zbiornikow": odciete(H, zrodla) - b_o,
                    "odciete_od_rezerwuarow": odciete(H, rez) - b_r,
                    "kroki_od_zrodla": min(dz.get(u, np.inf), dz.get(v, np.inf))}
    return pd.DataFrame(wynik).T


def n1(siec, korzen, procesy, od_nowa=False):
    os.makedirs(os.path.join(WYJ, "P"), exist_ok=True)
    plik = os.path.join(WYJ, "P", f"N1_{siec}.csv")
    plik_t = os.path.join(WYJ, "P", f"topologia_{siec}.csv")
    if not od_nowa and plik_poprawny(plik) and plik_poprawny(plik_t):
        print(f"N-1 {siec}: juz policzone - pomijam")
        return pd.read_csv(plik, dtype={"przewod": str})
    if os.path.exists(plik) and not od_nowa:
        print(f"N-1 {siec}: plik uszkodzony - licze od nowa")
    naglowek(f"N-1 Z POPRAWKA: {siec}")
    wn, J, info = przygotuj(siec, korzen)
    zad = [(("N", p), [p], 1.0, None, None) for p in wn.pipe_name_list]
    zad.append((("N", None), [], 1.0, None, None))
    wyniki, czas = policz(zad, wn, J, info, procesy, f"N-1 {siec}")
    U = niedostepnosc(wn, LAMBDA, MTTR_H)
    wiersze = []
    for p in wn.pipe_name_list:
        w = wyniki[("N", p)]
        r = {"przewod": p, "U_p": U[p], "zbiegla": w["zbiegla"]}
        if w["zbiegla"]:
            r.update({"d_orig": len(w["d_orig"]), "d_corr": len(w["d_corr"]),
                      "ewns_orig": w["ewns_orig"], "ewns_corr": w["ewns_corr"],
                      "O_sum": w["O_sum"], "n_wezlow_hi": w["n_wezlow_hi"],
                      "n_ujemnych_r": w["n_ujemnych_r"]})
        wiersze.append(r)
    t = pd.DataFrame(wiersze).set_index("przewod")
    topo = topologia(wn, J)
    t = t.join(topo, how="left")
    t["udzial_corr_proc"] = 100 * t["d_corr"] / len(J)
    t["R_p"] = t["U_p"] * t["d_corr"]
    t = t.sort_values(["d_corr", "U_p"], ascending=False)
    zapisz_bezpiecznie(topo, plik_t)
    zapisz_bezpiecznie(t, plik)
    mosty_rury = int(topo.loc[wn.pipe_name_list, "most"].astype(bool).sum())
    mosty_wszystkie = int(topo["most"].astype(bool).sum())
    print(f"{siec}: mostow wsrod przewodow {mosty_rury}, wsrod wszystkich "
          f"polaczen {mosty_wszystkie} (rodzaje: "
          f"{topo[topo['most'].astype(bool)]['rodzaj'].value_counts().to_dict()})")
    print(f"czas {czas:.1f} s; przewodow z d_corr != d_orig: "
          f"{int((t['d_corr'] != t['d_orig']).sum())}")
    roz = t[t["d_corr"] != t["d_orig"]][["d_orig", "d_corr", "n_wezlow_hi"]]
    if len(roz):
        print(roz.head(30).to_string())
    return t.reset_index()


# ---------------------------------------------------------------------------
# DEFINICJE ZADAN
# ---------------------------------------------------------------------------
def def_serii(zadanie, siec, etykieta, **kw):
    d = {"zadanie": zadanie, "siec": siec, "etykieta": f"{siec}_{etykieta}",
         "sigma": 0.0, "lam": LAMBDA, "mttr_h": MTTR_H, "prog_mn": 1.0,
         "ziarno": ZIARNO, "chwila": False, "n": N_ITERACJI}
    d.update(kw)
    return d


def zadania_P(sieci):
    out = []
    for s in sieci:
        out.append(def_serii("P", s, "kontrolna", sigma=0.0, chwila=True))
        out.append(def_serii("P", s, "podstawowa", sigma=SIGMA_PODST, chwila=True))
    return out


def zadania_W(sieci):
    out = []
    for s in sieci:
        out += [def_serii("W", s, "lam0.3", lam=0.3),
                def_serii("W", s, "lam1.0", lam=1.0),
                def_serii("W", s, "mttr4", mttr_h=4.0),
                def_serii("W", s, "mttr24", mttr_h=24.0),
                def_serii("W", s, "sigma0.05", sigma=0.05),
                def_serii("W", s, "sigma0.15", sigma=0.15),
                def_serii("W", s, "prog-10", prog_mn=0.9),
                def_serii("W", s, "prog+10", prog_mn=1.1)]
        out += [def_serii("W", s, f"ziarno{z}", ziarno=z) for z in ZIARNA_STABILNOSCI]
    return out


def podsumuj_W(sieci):
    """Tabela 9 i stabilnosc rankingu z zapisanych serii."""
    wiersze = []
    for s in sieci:
        ref_k = os.path.join(WYJ, "P", f"{s}_kontrolna", "przewody_glowna.csv")
        ref_p = os.path.join(WYJ, "P", f"{s}_podstawowa", "przewody_glowna.csv")
        if not os.path.exists(ref_k):
            print(f"{s}: brak serii odniesienia z zadania P")
            continue
        top = lambda f: list(pd.read_csv(f, dtype={"przewod": str})  # noqa: E731
                             .head(10)["przewod"])
        n1p = os.path.join(WYJ, "P", f"N1_{s}.csv")
        n1t = pd.read_csv(n1p, dtype={"przewod": str}) if os.path.exists(n1p) else None
        mosty = (set(n1t[n1t["most"].astype(bool)]["przewod"]) if n1t is not None
                 else set())
        top_n1 = list(n1t.head(10)["przewod"]) if n1t is not None else []
        for kat in sorted(glob.glob(os.path.join(WYJ, "W", f"{s}_*"))):
            fp = os.path.join(kat, "przewody_glowna.csv")
            fs = os.path.join(kat, "podsumowanie.json")
            if not (os.path.exists(fp) and os.path.exists(fs)):
                continue
            ps = json.load(open(fs, encoding="utf-8"))
            ref = ref_p if ps["sigma"] > 0 else ref_k
            t = top(fp)
            wiersze.append({
                "siec": s, "wariant": os.path.basename(kat),
                "sigma": ps["sigma"], "LOLP_sys_proc": ps["glowna:LOLP_sys_corr_proc"],
                "LOLP_sr_proc": ps["glowna:LOLP_sr_corr_proc"],
                "migawek_z_awaria": ps["glowna:migawek_z_awaria"],
                "wykluczonych": ps["wykluczonych"],
                "wspolne_top10_z_odniesieniem": len(set(t) & set(top(ref))),
                "niemosty_w_top10": sum(p not in mosty for p in t) if mosty else None,
                "top10_N1_zaobserwowane": len(set(t) & set(top_n1)) if top_n1 else None,
                "top10": ";".join(t)})
    tab = pd.DataFrame(wiersze)
    zapisz_bezpiecznie(tab, os.path.join(WYJ, "W_tabela9.csv"), index=False)
    # stabilnosc: Jaccard miedzy ziarnami (42 + dodatkowe)
    st = []
    for s in sieci:
        zb = {}
        f42 = os.path.join(WYJ, "P", f"{s}_kontrolna", "przewody_glowna.csv")
        if os.path.exists(f42):
            zb[42] = set(pd.read_csv(f42, dtype={"przewod": str}).head(10)["przewod"])
        for z in ZIARNA_STABILNOSCI:
            f = os.path.join(WYJ, "W", f"{s}_ziarno{z}", "przewody_glowna.csv")
            if os.path.exists(f):
                zb[z] = set(pd.read_csv(f, dtype={"przewod": str}).head(10)["przewod"])
        kl = sorted(zb)
        jac = [len(zb[a] & zb[b]) / len(zb[a] | zb[b])
               for i, a in enumerate(kl) for b in kl[i + 1:] if zb[a] | zb[b]]
        if jac:
            st.append({"siec": s, "ziarna": ",".join(map(str, kl)),
                       "Jaccard_sredni": float(np.mean(jac)),
                       "Jaccard_min": float(np.min(jac)),
                       "Jaccard_max": float(np.max(jac))})
    pd.DataFrame(st).to_csv(os.path.join(WYJ, "W_stabilnosc.csv"), index=False,
                            encoding="utf-8-sig")
    print(tab.to_string())
    print(pd.DataFrame(st).to_string())


# ---------------------------------------------------------------------------
# TEST
# ---------------------------------------------------------------------------
def test(sieci, korzen, procesy):
    """Krotkie sprawdzenie przed dlugimi obliczeniami."""
    import wntr
    naglowek("TEST")
    wszystko_ok = True
    for s in sieci:
        wn, J, info = przygotuj(s, korzen)
        print(f"\n{s}: plik {info['plik']}, md5 zgodne z seriami artykulu: "
              f"{info['md5'] == SIECI[s]['md5']}")
        print(f"  ocenianych {len(J)}, H_max {info['H_max']:.1f} m, najwyzsze "
              f"cisnienie bazowe {info['p_bazowe_max']:.1f} m, krokow ponad "
              f"granica w symulacji bazowej {info['bazowe_ponad_granica']}")
        if info["bazowe_ponad_granica"]:
            print("  BLAD: granica wysokosci za niska")
            wszystko_ok = False
        U = niedostepnosc(wn, LAMBDA, MTTR_H)
        krok = info["report_step"]
        siatka = np.arange(info["okno_od_s"], info["czas_s"], krok)
        sc = scenariusze(U, N_ITERACJI, ZIARNO, SIGMA_PODST,
                         (siatka, MTTR_H * 3600.0))
        wybor = sc[:60] + [x for x in sc[60:] if x[1]][:25]
        zad = {}
        for (i, aw, m, t_k, st) in wybor:
            k = klucz_glowny(aw, m)
            zad.setdefault(k, (k, aw, m, None, None))
        wyniki, _ = policz(list(zad.values()), wn, J, info, procesy, f"test {s}")
        # (a) regula chwili z awaria od poczatku = regula glowna w t_k;
        # wybierana migawka z awaria o najwiekszym skutku
        z_aw = [x for x in wybor if x[1] and wyniki[klucz_glowny(x[1], x[2])]["zbiegla"]]
        i, aw, m, t_k, st = max(z_aw, key=lambda x: len(
            wyniki[klucz_glowny(x[1], x[2])]["d_orig"]))
        kA = ("TA", tuple(aw), m, t_k)
        wA_slow, _ = policz([(kA, aw, m, t_k, [-1] * len(aw))], wn, J, info,
                            1, f"test {s} (chwila)")
        wyniki.update(wA_slow)
        df = pd.DataFrame([{"iteracja": i2, "awarie": ";".join(aw2),
                            "mnoznik": m2, "zbiegla": wyniki[klucz_glowny(aw2, m2)]["zbiegla"],
                            "d_orig": len(wyniki[klucz_glowny(aw2, m2)].get("d_orig", [])),
                            "ewns_orig": wyniki[klucz_glowny(aw2, m2)].get("ewns_orig", np.nan)}
                           for (i2, aw2, m2, _, _) in wybor])
        por = porownaj_z_mc2(df, korzen, s, SIGMA_PODST, info["okno_od_s"] / 3600)
        print(f"  odtworzenie serii podstawowej MC2 ({len(wybor)} migawek, w tym "
              f"25 z awaria): {por}")
        if por["werdykt"] == "ROZNICE":
            wszystko_ok = False
        # (a) porownanie cisnien w t_k
        wn2 = pickle.loads(pickle.dumps(wn))
        for p in aw:
            wn2.get_link(p).initial_status = wntr.network.LinkStatus.Closed
        wn2.options.hydraulic.demand_multiplier = m
        katalog = os.path.join(WYJ, "tmp_mc3", "test")
        os.makedirs(katalog, exist_ok=True)
        stary = os.getcwd()
        os.chdir(katalog)
        try:
            res = wntr.sim.EpanetSimulator(wn2).run_sim(file_prefix="t1",
                                                        convergence_error=True)
            P_g = indeks_int(res.node["pressure"].loc[:, J])
            # (b) zamkniecie w polowie przebiegu
            wn3 = pickle.loads(pickle.dumps(wn))
            p0 = aw[0]
            from wntr.network.controls import (Control, ControlAction,
                                               SimTimeCondition)
            t_start = int(siatka[len(siatka) // 2])
            wn3.options.time.duration = int(siatka[-1])
            wn3.add_control("awaria_test", Control(
                SimTimeCondition(wn3, "=", t_start),
                ControlAction(wn3.get_link(p0), "status",
                              wntr.network.LinkStatus.Closed)))
            res3 = wntr.sim.EpanetSimulator(wn3).run_sim(file_prefix="t2",
                                                         convergence_error=True)
            q3 = indeks_int(res3.link["flowrate"])[p0]
        finally:
            os.chdir(stary)
        wA = wyniki[kA]
        d_g = int((P_g.loc[t_k].values < info["prog"]).sum())
        zg_a = wA["zbiegla"] and len(wA["d_orig"]) == d_g
        print(f"  regula chwili, awaria {aw} od poczatku, t_k = {t_k/3600:.2f} h: "
              f"wezlow w deficycie {len(wA.get('d_orig', []))} wobec {d_g} z "
              f"przebiegu glownego w t_k -> {'OK' if zg_a else 'BLAD'}")
        przed = q3[q3.index < t_start].abs()
        po = q3[q3.index > t_start].abs()
        zg_b = (len(po) > 0) and (po.max() < 1e-6)
        print(f"  zamkniecie {p0} w chwili {t_start/3600:.2f} h: przeplyw przed "
              f"max {przed.max() if len(przed) else float('nan'):.5f} m3/s, po "
              f"max {po.max() if len(po) else float('nan'):.2e} m3/s -> "
              f"{'OK' if zg_b else 'BLAD'}")
        wszystko_ok = wszystko_ok and zg_a and zg_b
    print("\nTEST: " + ("WSZYSTKO OK - mozna uruchomic --zadanie P"
                        if wszystko_ok else "SA BLEDY - wyslij dziennik"))
    return wszystko_ok


# ---------------------------------------------------------------------------
# GLOWNA
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zadanie", default=None, help="P albo W")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--siec", default="net3,hanoi,dtown")
    ap.add_argument("--procesy", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--wyniki", default=".")
    ap.add_argument("--od-nowa", action="store_true")
    ap.add_argument("--n", type=int, default=None, help=argparse.SUPPRESS)
    arg = ap.parse_args()
    global N_ITERACJI
    if arg.n:
        N_ITERACJI = arg.n
    os.makedirs(WYJ, exist_ok=True)
    sys.stdout = Tee(os.path.join(WYJ, "dziennik.txt"))
    sieci = [s.strip() for s in arg.siec.split(",") if s.strip()]
    print(f"\nStart {time.strftime('%Y-%m-%d %H:%M:%S')}, katalog {os.getcwd()}, "
          f"procesow {arg.procesy}, Python {platform.python_version()}")
    try:
        import wntr
        print(f"wntr {wntr.__version__}, numpy {np.__version__}, pandas {pd.__version__}")
    except Exception as e:  # noqa: BLE001
        print(f"BLAD importu wntr: {e}")
        return
    try:
        if arg.test:
            test(sieci, arg.wyniki, arg.procesy)
        elif (arg.zadanie or "").upper() == "P":
            wszystkie = []
            for s in sieci:
                n1(s, arg.wyniki, arg.procesy, arg.od_nowa)
            for d in zadania_P(sieci):
                wszystkie.append(seria(d, arg.wyniki, arg.procesy, arg.od_nowa))
            pd.DataFrame(wszystkie).to_csv(os.path.join(WYJ, "P_podsumowanie.csv"),
                                           index=False, encoding="utf-8-sig")
        elif (arg.zadanie or "").upper() == "W":
            for d in zadania_W(sieci):
                seria(d, arg.wyniki, arg.procesy, arg.od_nowa)
            podsumuj_W(sieci)
        else:
            print("Podaj --test, --zadanie P albo --zadanie W")
            return
    except Exception:  # noqa: BLE001
        print(f"BLAD:\n{traceback.format_exc()}")
    finally:
        print(f"\nKoniec {time.strftime('%Y-%m-%d %H:%M:%S')}")
        sys.stdout.flush()
        sys.stdout = sys.stdout.ekran
        shutil.rmtree(os.path.join(WYJ, "tmp_mc3"), ignore_errors=True)
        arch = shutil.make_archive(WYJ, "zip", WYJ)
        print(f"Archiwum do odeslania: {arch}")


if __name__ == "__main__":
    mp.freeze_support()
    main()
