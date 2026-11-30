# -*- coding: utf-8 -*-
"""
KONTROLA REWIZJI BPASTS - komplet sprawdzen K1-K8 w jednym skrypcie.

Uruchomienie z katalogu nadrzednego (np. Laboratorium), w ktorym kazdy
podfolder przebiegu ma wlasny MC2.py, wlasny folder sieci/ i wyniki:

    python kontrola_rewizji.py --wyniki .

Skrypt czyta ustawienia z MC2.py kazdego folderu, porownuje je z metadanymi
i do ponownych symulacji uzywa pliku .inp z folderu sieci/ danej serii.

Opcje:
    --wyniki KATALOG   gdzie szukac przebiegow (mc_metadane.json + pickle);
                       przeszukiwane rekurencyjnie, domyslnie biezacy katalog
    --tylko K1,K2,...  uruchom tylko wybrane kontrole
    --procesy N        liczba procesow dla K8 (domyslnie liczba rdzeni - 1)
    --wyjscie KATALOG  folder raportu (domyslnie raport_rewizji)

Skrypt niczego nie nadpisuje w istniejacych wynikach. Wszystko trafia do
folderu raport_rewizji/ oraz do archiwum raport_rewizji.zip, ktore nalezy
odeslac w calosci.

Kontrole:
    K1  inwentaryzacja serii, iteracje niezbiezne, zgodnosc z artykulem
    K2  diagnoza EWNS na istniejacych wynikach (bez nowych obliczen)
    K3  odtworzenie migawki D-Town z najwiekszym EWNS krok po kroku
    K4  srodowisko i wersje bibliotek
    K5  liczba obserwacji n_p, szansa wylosowania, suma ryzyka
    K6  wezly wykluczone w symulacji bazowej (oba okna)
    K7  reguly sterowania [CONTROLS] i [RULES]
    K8  analiza N-1 wszystkich przewodow + topologia + zgodnosc z seria
        kontrolna
"""
import argparse
import ast
import hashlib
import re
import glob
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
# KONFIGURACJA SIECI - jak w MC2.py i w artykule
# ---------------------------------------------------------------------------
SIECI = {
    "net3": {"plik": "sieci/Net3.inp", "prog": 21.09,
             "okno_glowne": (24, 0)},        # (czas symulacji h, okno od h)
    "hanoi": {"plik": "sieci/hanoi.inp", "prog": 30.00,
              "okno_glowne": (24, 0)},
    "dtown": {"plik": "sieci/d-town.inp", "prog": 25.00,
              "okno_glowne": (48, 24)},
}
DRUGIE_OKNO = {"net3": (48, 24), "hanoi": (48, 24), "dtown": (24, 0)}
LAMBDA = 0.5
MTTR_H = 8.0

# Wartosci z artykulu (Tabela 3 i rozdz. 4.3) do automatycznej identyfikacji
# serii: klucz (siec, sigma, okno_od_h)
ARTYKUL = {
    ("net3", 0.1, 0): dict(awarie=286, deficyt=132, lolp=0.0570,
                           dost=0.99992, ewns=0.000035),
    ("net3", 0.0, 0): dict(awarie=286, deficyt=130, lolp=0.0544,
                           dost=0.99992, ewns=0.000033),
    ("hanoi", 0.1, 0): dict(awarie=190, deficyt=4997, lolp=18.8774,
                            dost=0.98344, ewns=0.080914),
    ("hanoi", 0.0, 0): dict(awarie=190, deficyt=188, lolp=0.4658,
                            dost=0.99704, ewns=0.015705),
    ("dtown", 0.1, 24): dict(awarie=248, deficyt=8166, lolp=5.3803,
                             dost=0.99695, ewns=0.017623),
    ("dtown", 0.0, 24): dict(awarie=248, deficyt=178, lolp=0.2618,
                             dost=0.99848, ewns=0.013474),
    ("dtown", 0.1, 0): dict(awarie=248, deficyt=5706),
    ("dtown", 0.0, 0): dict(awarie=248, deficyt=193),
}

POMIJANE_KATALOGI = {"raport_rewizji", "tmp_mc_procesy", ".git", "venv",
                     ".venv", "__pycache__", "env", "site-packages"}

WYJ = "raport_rewizji"
KORZEN = "."


# ---------------------------------------------------------------------------
# NARZEDZIA
# ---------------------------------------------------------------------------
class Tee:
    """Wypisuje jednoczesnie na ekran i do pliku dziennika."""

    def __init__(self, sciezka):
        self.plik = open(sciezka, "w", encoding="utf-8")
        self.ekran = sys.stdout

    def write(self, s):
        self.ekran.write(s)
        self.plik.write(s)
        self.plik.flush()

    def flush(self):
        self.ekran.flush()
        self.plik.flush()


def naglowek(tekst):
    print("\n" + "=" * 78)
    print(tekst)
    print("=" * 78)


def zapisz_csv(df, nazwa, index=False):
    sciezka = os.path.join(WYJ, nazwa)
    df.to_csv(sciezka, index=index, encoding="utf-8-sig")
    print(f"  -> zapisano {sciezka}")


def zapisz_txt(tekst, nazwa):
    sciezka = os.path.join(WYJ, nazwa)
    with open(sciezka, "w", encoding="utf-8") as f:
        f.write(tekst)
    print(f"  -> zapisano {sciezka}")


def zgadnij_siec(wezly):
    """Rozpoznanie sieci po nazwach wezlow, gdy brak metadanych."""
    wezly = [str(w) for w in wezly]
    if any(w.startswith("J") for w in wezly):
        return "dtown"
    if len(wezly) <= 40:
        return "hanoi"
    return "net3"


def md5(sciezka):
    h = hashlib.md5()
    with open(sciezka, "rb") as f:
        for blok in iter(lambda: f.read(1 << 20), b""):
            h.update(blok)
    return h.hexdigest()


def ustawienia_mc2(sciezka):
    """Odczytuje ustawienia z MC2.py bez jego uruchamiania."""
    wyn = {"MC2_plik": sciezka}
    try:
        kod = open(sciezka, encoding="utf-8", errors="replace").read()
        wyn["MC2_md5"] = md5(sciezka)
        stale = {}
        for wezel in ast.parse(kod).body:
            if isinstance(wezel, ast.Assign) and len(wezel.targets) == 1 \
                    and isinstance(wezel.targets[0], ast.Name):
                try:
                    stale[wezel.targets[0].id] = ast.literal_eval(wezel.value)
                except Exception:  # noqa: BLE001
                    pass
        siec = stale.get("SIEC")
        cfg = (stale.get("SIECI") or {}).get(siec, {})
        wyn.update({
            "MC2_SIEC": siec,
            "MC2_sigma": stale.get("ZAPOTRZ_ODCH_STD"),
            "MC2_czas_h": cfg.get("czas_symulacji_h"),
            "MC2_okno_od_h": cfg.get("okno_oceny_od_h"),
            "MC2_prog": cfg.get("prog_deficytu"),
            "MC2_inp": cfg.get("sciezka"),
            "MC2_iteracji": stale.get("N_ITERACJI"),
            "MC2_ziarno": stale.get("ZIARNO"),
            "MC2_lambda": stale.get("LAMBDA"),
            "MC2_mttr_h": stale.get("MTTR_GODZINY"),
        })
        lin = [l.strip() for l in kod.splitlines() if "niedobor" in l
               and "clip" in l]
        wyn["MC2_linia_niedoboru"] = " | ".join(lin)[:200]
    except Exception as e:  # noqa: BLE001
        wyn["MC2_blad"] = str(e)
    return wyn


def plik_inp(siec, seria=None):
    """Plik .inp z folderu sieci/ danej serii, a gdy go brak - wspolny."""
    nazwa = os.path.basename(SIECI[siec]["plik"])
    if seria is not None:
        kand = os.path.join(seria["katalog"], "sieci", nazwa)
        if os.path.exists(kand):
            return kand
    return SIECI[siec]["plik"]


def znajdz_inp_w_drzewie(korzen, nazwa):
    """Wszystkie kopie pliku .inp (bez rozrozniania wielkosci liter)."""
    kopie = []
    for katalog, podkatalogi, pliki in os.walk(korzen):
        podkatalogi[:] = [d for d in podkatalogi
                          if d not in POMIJANE_KATALOGI]
        for f in pliki:
            if f.lower() == nazwa.lower():
                kopie.append(os.path.join(katalog, f))
    return sorted(kopie)


# ---------------------------------------------------------------------------
# WYSZUKIWANIE SERII
# ---------------------------------------------------------------------------
def znajdz_serie(korzen):
    """Zwraca liste slownikow opisujacych znalezione przebiegi."""
    serie = []
    widziane = set()
    for katalog, podkatalogi, pliki in os.walk(korzen):
        podkatalogi[:] = [d for d in podkatalogi
                          if d not in POMIJANE_KATALOGI]
        meta = None
        if "mc_metadane.json" in pliki:
            try:
                with open(os.path.join(katalog, "mc_metadane.json"),
                          encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception as e:  # noqa: BLE001
                print(f"UWAGA: nie da sie odczytac metadanych w {katalog}: {e}")
        for plik in sorted(glob.glob(os.path.join(katalog,
                                                  "etap3_wyniki_mc*.pickle"))):
            sciezka = os.path.abspath(plik)
            if sciezka in widziane:
                continue
            widziane.add(sciezka)
            mc2 = os.path.join(katalog, "MC2.py")
            serie.append({"katalog": katalog, "pickle": sciezka,
                          "meta": meta,
                          "mc2": ustawienia_mc2(mc2)
                          if os.path.exists(mc2) else {}})
    return serie


def wczytaj_serie(opis):
    """Wczytuje pickle i uzupelnia opis o siec, sigme i okno."""
    df = pd.read_pickle(opis["pickle"])
    df = df.sort_values("iteracja").reset_index(drop=True)
    meta = opis["meta"] or {}
    ok = df[df["zbiegla"]]
    wezly = list(ok.iloc[0]["pobor_oczek"].keys()) if len(ok) else []
    nazwa_pliku = os.path.basename(opis["pickle"])
    siec = meta.get("nazwa")
    # metadane w katalogu moga dotyczyc innego pliku niz ten pickle
    if siec and f"_{siec}" not in nazwa_pliku and "mc_" + siec not in nazwa_pliku:
        siec = None
    if not siec:
        for s in SIECI:
            if nazwa_pliku.endswith(f"_{s}.pickle"):
                siec = s
        if not siec:
            siec = zgadnij_siec(wezly)
    if "sigma_popytu" in meta and meta.get("nazwa") == siec:
        sigma = float(meta["sigma_popytu"])
    else:
        sigma = 0.0 if np.allclose(df["mnoznik"].astype(float), 1.0) else 0.1
    sigma = round(sigma, 3)
    okno_od = int(meta.get("okno_oceny_od_h", 0)) if meta.get("nazwa") == siec else None
    czas = meta.get("czas_symulacji_h") if meta.get("nazwa") == siec else None
    opis.update({"df": df, "siec": siec, "sigma": sigma, "okno_od": okno_od,
                 "czas": czas, "wezly": wezly,
                 "etykieta": f"{siec}_s{sigma:g}_okno"
                             f"{'?' if okno_od is None else okno_od}"})
    return opis


def dopasuj_do_artykulu(opis, n_awarii, n_def):
    """Szuka serii z artykulu o tych samych licznosciach."""
    trafienia = [k for k, v in ARTYKUL.items()
                 if k[0] == opis["siec"] and v["awarie"] == n_awarii
                 and v["deficyt"] == n_def]
    return trafienia[0] if trafienia else None


# ---------------------------------------------------------------------------
# WSKAZNIKI Z PICKLE (bez WNTR)
# ---------------------------------------------------------------------------
def ramki_poborow(df_ok):
    O = pd.DataFrame(df_ok["pobor_oczek"].tolist(), index=df_ok.index)
    R = pd.DataFrame(df_ok["pobor_rzecz"].tolist(), index=df_ok.index)
    R = R[O.columns]
    return O.astype(float), R.astype(float)


def wskazniki_serii(df):
    ok = df[df["zbiegla"]]
    N = len(ok)
    d = ok["deficytowe"].apply(len)
    O, R = ramki_poborow(ok)
    wezly = list(O.columns)
    # LOLP wezlowe sredni [%] i odsetek migawek z deficytem
    lolp_sr = 100.0 * d.sum() / (N * len(wezly))
    # dostepnosc jak w MC2: min(max(r/o,0),1), wezel bez poboru = 1
    iloraz = (R / O.where(O.abs() > 1e-12)).clip(0, 1).fillna(1.0)
    dost_wezly = iloraz.mean(axis=0)
    return {"N": N, "d": d, "O": O, "R": R, "lolp_sr": lolp_sr,
            "dost_sr": float(dost_wezly.mean()), "dost_wezly": dost_wezly}


# ---------------------------------------------------------------------------
# K1 - INWENTARYZACJA
# ---------------------------------------------------------------------------
def k1(serie):
    naglowek("K1  INWENTARYZACJA SERII I ITERACJE NIEZBIEZNE")
    wiersze = []
    for s in serie:
      try:
        df = s["df"]
        ok = df[df["zbiegla"]]
        niezb = df[~df["zbiegla"]]
        n_aw = int((ok["awarie"].apply(len) > 0).sum())
        n_def = int((ok["deficytowe"].apply(len) > 0).sum())
        w = wskazniki_serii(df)
        trafienie = dopasuj_do_artykulu(s, n_aw, n_def)
        meta = s["meta"] or {}
        bledy = niezb["blad"].astype(str).value_counts().to_dict() if len(niezb) else {}
        wiersz = {
            "plik": os.path.relpath(s["pickle"]),
            "siec": s["siec"], "sigma": s["sigma"],
            "okno_od_h (metadane)": s["okno_od"],
            "czas_symulacji_h (metadane)": s["czas"],
            "iteracji": len(df), "zbieznych": len(ok),
            "niezbieznych": len(niezb),
            "niezbieznych (metadane)": meta.get("niezbieznych"),
            "migawek_z_awaria": n_aw, "migawek_z_deficytem": n_def,
            "wezlow_ocenianych": len(s["wezly"]),
            "wezlow_wykluczonych (metadane)": len(meta.get("wezly_wykluczone", []))
            if meta.get("nazwa") == s["siec"] else None,
            "srednie_LOLP_proc": round(w["lolp_sr"], 4),
            "srednia_dostepnosc": round(w["dost_sr"], 5),
            "EWNS_sredni (zapisany)": round(float(ok["niedobor_calk"].mean()), 6),
            "EWNS_max (zapisany)": round(float(ok["niedobor_calk"].max()), 6),
            "seria_z_artykulu": "" if trafienie is None else
            f"{trafienie[0]} sigma={trafienie[1]} okno od {trafienie[2]} h",
            "bledy_niezbieznych": json.dumps(bledy, ensure_ascii=False)[:300],
            "folder": os.path.basename(os.path.normpath(s["katalog"])),
            "inp_uzyty": os.path.relpath(plik_inp(s["siec"], s))
            if s["siec"] in SIECI else None,
        }
        mc2 = s.get("mc2") or {}
        for kl in ("MC2_SIEC", "MC2_sigma", "MC2_czas_h", "MC2_okno_od_h",
                   "MC2_prog", "MC2_iteracji", "MC2_ziarno", "MC2_md5",
                   "MC2_linia_niedoboru"):
            wiersz[kl] = mc2.get(kl)
        rozb = []
        if mc2:
            if mc2.get("MC2_SIEC") not in (None, s["siec"]):
                rozb.append("siec")
            if mc2.get("MC2_sigma") is not None and \
                    abs(float(mc2["MC2_sigma"]) - s["sigma"]) > 1e-9:
                rozb.append("sigma")
            if s["okno_od"] is not None and mc2.get("MC2_okno_od_h") is not None \
                    and int(mc2["MC2_okno_od_h"]) != int(s["okno_od"]):
                rozb.append("okno")
            if s["czas"] is not None and mc2.get("MC2_czas_h") is not None \
                    and float(mc2["MC2_czas_h"]) != float(s["czas"]):
                rozb.append("czas")
        else:
            rozb.append("brak MC2.py w folderze")
        wiersz["MC2_vs_metadane"] = "zgodne" if not rozb else \
            "ROZBIEZNE: " + ", ".join(rozb)
        if trafienie is not None:
            ref = ARTYKUL[trafienie]
            if "lolp" in ref:
                wiersz["zgodnosc_LOLP"] = abs(w["lolp_sr"] - ref["lolp"]) < 5e-4
                wiersz["zgodnosc_EWNS"] = abs(
                    float(ok["niedobor_calk"].mean()) - ref["ewns"]) < 5e-7
            s["artykul"] = trafienie
            if s["okno_od"] is None:
                s["okno_od"] = trafienie[2]
                s["etykieta"] = f"{s['siec']}_s{s['sigma']:g}_okno{trafienie[2]}"
        else:
            s["artykul"] = None
        wiersze.append(wiersz)
        print(f"\n{wiersz['plik']}")
        for k, v in wiersz.items():
            if k != "plik":
                print(f"    {k:32s} {v}")
      except Exception:  # noqa: BLE001
        s["artykul"] = None
        print(f"K1: blad dla {s['pickle']}:\n{traceback.format_exc()}")
    tab = pd.DataFrame(wiersze)
    zapisz_csv(tab, "K1_serie.csv")
    brak = [k for k in ARTYKUL if not any(s.get("artykul") == k for s in serie)]
    if brak:
        print("\nSerie z artykulu, ktorych NIE znaleziono w plikach:")
        for k in brak:
            print(f"    {k}")
    return tab


# ---------------------------------------------------------------------------
# K2 - DIAGNOZA EWNS
# ---------------------------------------------------------------------------
def k2(serie):
    naglowek("K2  DIAGNOZA EWNS NA ISTNIEJACYCH WYNIKACH")
    print("A = EWNS zapisany (MC2: srednia po czasie z max(o_t - r_t, 0))")
    print("B = suma max(o - r, 0) na srednich z okna (bez obciecia r)")
    print("C = jak B, ale r obciete do >= 0 i tylko wezly z poborem (poprawny)")
    print("O = suma oczekiwanego poboru ocenianych wezlow")
    wiersze = []
    for s in serie:
      try:
        ok = s["df"][s["df"]["zbiegla"]]
        if not len(ok):
            continue
        O, R = ramki_poborow(ok)
        A = ok["niedobor_calk"].astype(float)
        sumO = O.sum(axis=1)
        B = (O - R).clip(lower=0).sum(axis=1)
        maska_pob = O > 1e-12
        C = (O - R.clip(lower=0)).clip(lower=0).where(maska_pob, 0).sum(axis=1)
        neg_cnt = (R < -1e-9).sum(axis=1)
        neg_sum = R.clip(upper=0).sum(axis=1)
        bez_aw = ok["awarie"].apply(len) == 0
        zero_wezly = list(O.columns[(O.abs().max(axis=0) <= 1e-12)])
        ujemne_oczek = list(O.columns[(O.min(axis=0) < -1e-12)])
        w = wskazniki_serii(s["df"])
        dost_bez_zer = float(w["dost_wezly"].drop(zero_wezly, errors="ignore").mean())
        mA, mB, mC, mO = A.mean(), B.mean(), C.mean(), sumO.mean()
        if mA <= 1.05 * mC + 1e-12:
            werdykt = "EWNS spojny (A = C)"
        elif mB >= 0.9 * mA and mC < 0.5 * mB:
            werdykt = "H1: ujemne pobory rzeczywiste zawyzaja EWNS"
        elif mB < 0.5 * mA:
            werdykt = "H2: efekt wewnatrz okna (chwilowe roznice) - patrz K3"
        else:
            werdykt = "mieszane - patrz K3"
        wiersz = {
            "seria": s["etykieta"], "N": len(ok),
            "O_sredni": mO, "A_sredni": mA, "B_sredni": mB, "C_sredni": mC,
            "A_proc_O": 100 * mA / mO if mO else np.nan,
            "C_proc_O": 100 * mC / mO if mO else np.nan,
            "1-dostepnosc_proc": 100 * (1 - w["dost_sr"]),
            "A_max": A.max(), "A_max/O": (A / sumO).max(),
            "C_max": C.max(), "C_max/O": (C / sumO).max(),
            "migawek_A>O": int((A > sumO * 1.0001).sum()),
            "migawek_z_ujemnym_r": int((neg_cnt > 0).sum()),
            "min_r": float(R.min().min()),
            "suma_ujemnych_r_srednio": float(neg_sum.mean()),
            "A_sredni_bez_awarii": float(A[bez_aw].mean()) if bez_aw.any() else np.nan,
            "A_sredni_z_awaria": float(A[~bez_aw].mean()) if (~bez_aw).any() else np.nan,
            "wezlow_bez_poboru": len(zero_wezly),
            "wezlow_z_ujemnym_oczekiwanym": len(ujemne_oczek),
            "dostepnosc_srednia (jak w artykule)": w["dost_sr"],
            "dostepnosc_bez_wezlow_bez_poboru": dost_bez_zer,
            "dostepnosc_wazona_poborem": 1 - mC / mO if mO else np.nan,
            "werdykt": werdykt,
        }
        wiersze.append(wiersz)
        print(f"\n{s['etykieta']}  ({os.path.relpath(s['pickle'])})")
        for k, v in wiersz.items():
            if k != "seria":
                print(f"    {k:38s} {v}")
        # najgorsze migawki i wezly w najgorszej migawce
        naj = pd.DataFrame({"iteracja": ok["iteracja"], "awarie": ok["awarie"],
                            "mnoznik": ok["mnoznik"], "A": A, "B": B, "C": C,
                            "O": sumO, "wezlow_z_ujemnym_r": neg_cnt,
                            "deficytowych": ok["deficytowe"].apply(len)})
        naj = naj.sort_values("A", ascending=False).head(25)
        zapisz_csv(naj, f"K2_najgorsze_migawki_{s['etykieta']}.csv")
        k_max = A.idxmax()
        wez = pd.DataFrame({"oczekiwany": O.loc[k_max], "rzeczywisty": R.loc[k_max]})
        wez["wklad_A_przyblizony"] = (wez["oczekiwany"] - wez["rzeczywisty"]).clip(lower=0)
        wez = wez.sort_values("wklad_A_przyblizony", ascending=False).head(25)
        zapisz_csv(wez, f"K2_wezly_najgorszej_migawki_{s['etykieta']}.csv", index=True)
        if zero_wezly:
            zapisz_txt("\n".join(map(str, zero_wezly)),
                       f"K2_wezly_bez_poboru_{s['etykieta']}.txt")
      except Exception:  # noqa: BLE001
        print(f"K2: blad dla {s['pickle']}:\n{traceback.format_exc()}")
    tab = pd.DataFrame(wiersze)
    zapisz_csv(tab, "K2_ewns.csv")
    return tab


# ---------------------------------------------------------------------------
# K4 - SRODOWISKO
# ---------------------------------------------------------------------------
def k4():
    naglowek("K4  SRODOWISKO")
    linie = [f"Python: {sys.version}", f"System: {platform.platform()}",
             f"Procesor: {platform.processor()}",
             f"Rdzenie logiczne: {os.cpu_count()}"]
    for modul in ["wntr", "numpy", "pandas", "networkx", "scipy",
                  "matplotlib", "tqdm"]:
        try:
            m = __import__(modul)
            linie.append(f"{modul}: {getattr(m, '__version__', '?')}")
        except Exception as e:  # noqa: BLE001
            linie.append(f"{modul}: BRAK ({e})")
    for siec in SIECI:
        p = SIECI[siec]["plik"]
        linie.append(f"plik wspolny {siec}: {p} "
                     f"({'jest' if os.path.exists(p) else 'BRAK'})")
    # wszystkie MC2.py w drzewie i ich ustawienia
    mc2 = []
    for katalog, podkatalogi, pliki in os.walk(KORZEN):
        podkatalogi[:] = [d for d in podkatalogi
                          if d not in POMIJANE_KATALOGI]
        if "MC2.py" in pliki:
            u = ustawienia_mc2(os.path.join(katalog, "MC2.py"))
            u["MC2_plik"] = os.path.relpath(u["MC2_plik"])
            mc2.append(u)
    if mc2:
        tab = pd.DataFrame(mc2)
        zapisz_csv(tab, "K4_MC2_ustawienia.csv")
        linie.append(f"\nZnaleziono MC2.py: {len(mc2)}, roznych wersji kodu "
                     f"(md5): {tab['MC2_md5'].nunique()}")
        kol = [k for k in ("MC2_plik", "MC2_SIEC", "MC2_sigma", "MC2_czas_h",
                           "MC2_okno_od_h", "MC2_iteracji", "MC2_ziarno")
               if k in tab]
        linie.append(tab[kol].to_string(index=False))
    # wszystkie kopie plikow sieci - czy sa identyczne
    kopie = []
    for siec in SIECI:
        for p in znajdz_inp_w_drzewie(KORZEN, os.path.basename(SIECI[siec]["plik"])):
            kopie.append({"siec": siec, "plik": os.path.relpath(p),
                          "md5": md5(p), "bajty": os.path.getsize(p)})
    if kopie:
        tk = pd.DataFrame(kopie)
        zapisz_csv(tk, "K4_kopie_inp.csv")
        for siec, g in tk.groupby("siec"):
            linie.append(f"kopie {siec}: {len(g)}, roznych wersji: "
                         f"{g['md5'].nunique()}"
                         + ("" if g['md5'].nunique() == 1 else
                            "  <-- UWAGA: kopie sie roznia, patrz K4_kopie_inp.csv"))
    tekst = "\n".join(linie)
    print(tekst)
    zapisz_txt(tekst, "K4_srodowisko.txt")


# ---------------------------------------------------------------------------
# WNTR - wspolne funkcje
# ---------------------------------------------------------------------------
def przygotuj_model(siec, czas_h, prog=None, plik=None):
    import wntr
    cfg = SIECI[siec]
    wn = wntr.network.WaterNetworkModel(plik or cfg["plik"])
    wn.options.hydraulic.demand_model = "PDD"
    wn.options.hydraulic.required_pressure = cfg["prog"] if prog is None else prog
    wn.options.hydraulic.minimum_pressure = 0.0
    if czas_h is not None:
        wn.options.time.duration = int(czas_h * 3600)
    return wn


def uruchom(wn, prefiks):
    """Symulacja EPANET z plikami roboczymi w raport_rewizji/tmp_sym."""
    import wntr
    tmp = os.path.abspath(os.path.join(WYJ, "tmp_sym"))
    os.makedirs(tmp, exist_ok=True)
    stary = os.getcwd()
    os.chdir(tmp)
    try:
        sim = wntr.sim.EpanetSimulator(wn)
        return sim.run_sim(file_prefix=prefiks, convergence_error=True)
    finally:
        os.chdir(stary)


def okno(df, od_h):
    return df.loc[df.index >= od_h * 3600]


def niedostepnosc(wn, lam=LAMBDA, mttr_h=MTTR_H):
    dl = wn.query_link_attribute("length")
    U = {}
    for p in wn.pipe_name_list:
        r = lam * (dl[p] / 1000.0) * (mttr_h / 8760.0)
        U[p] = r / (1.0 + r)
    return pd.Series(U), dl


def seria_glowna(serie, siec, sigma):
    """Wybiera serie z glownego okna artykulu dla danej sieci i sigmy."""
    od = SIECI[siec]["okno_glowne"][1]
    kandydaci = [s for s in serie if s["siec"] == siec
                 and abs(s["sigma"] - sigma) < 1e-9
                 and (s["okno_od"] == od or s.get("artykul") == (siec, sigma, od))]
    if not kandydaci:
        kandydaci = [s for s in serie if s["siec"] == siec
                     and abs(s["sigma"] - sigma) < 1e-9]
    return kandydaci[0] if kandydaci else None


# ---------------------------------------------------------------------------
# K5 - OBSERWACJE n_p
# ---------------------------------------------------------------------------
def k5(serie):
    naglowek("K5  LICZBA OBSERWACJI n_p I SUMA RYZYKA")
    podsum = []
    for siec in SIECI:
        sk = seria_glowna(serie, siec, 0.0)
        sp = seria_glowna(serie, siec, 0.1)
        if sk is None:
            print(f"{siec}: brak serii kontrolnej - pomijam")
            continue
        ok = sk["df"][sk["df"]["zbiegla"]]
        N = len(ok)
        d = ok["deficytowe"].apply(len)
        try:
            wn = przygotuj_model(siec, None, plik=plik_inp(siec, sk))
            meta = sk["meta"] or {}
            U, dl = niedostepnosc(wn, float(meta.get("lambda", LAMBDA)),
                                  float(meta.get("mttr_godziny", MTTR_H)))
            przewody = list(wn.pipe_name_list)
        except Exception as e:  # noqa: BLE001
            print(f"{siec}: brak WNTR lub modelu ({e}); licze bez U_p")
            U, dl = pd.Series(dtype=float), {}
            przewody = sorted({p for a in ok["awarie"] for p in a})
        wiersze = []
        for p in przewody:
            maska = ok["awarie"].apply(lambda a, p=p: p in a)
            poj = ok["awarie"].apply(lambda a, p=p: len(a) == 1 and a[0] == p)
            n = int(maska.sum())
            wiersz = {"przewod": p, "dlugosc_m": dl[p] if p in dl else np.nan,
                      "U_p": U.get(p, np.nan), "n_p": n,
                      "n_pojedynczych": int(poj.sum()),
                      "E_n_p": N * U.get(p, np.nan),
                      "P_wylosowania": 1 - (1 - U.get(p, np.nan)) ** N,
                      "C_p_kontrolna": d[maska].mean() if n else np.nan,
                      "C_p_pojedyncze": d[poj].mean() if poj.any() else np.nan,
                      "d_min": d[maska].min() if n else np.nan,
                      "d_max": d[maska].max() if n else np.nan}
            if sp is not None:
                okp = sp["df"][sp["df"]["zbiegla"]]
                dp = okp["deficytowe"].apply(len)
                mp_ = okp["awarie"].apply(lambda a, p=p: p in a)
                n2 = int(mp_.sum())
                wiersz["n_p_podstawowa"] = n2
                wiersz["C_p_podstawowa"] = dp[mp_].mean() if n2 else np.nan
                wiersz["C_p_podst_odch"] = dp[mp_].std(ddof=1) if n2 > 1 else np.nan
                wiersz["C_p_podst_pol95"] = (1.96 * wiersz["C_p_podst_odch"]
                                             / np.sqrt(n2)) if n2 > 1 else np.nan
            wiersze.append(wiersz)
        tab = pd.DataFrame(wiersze)
        tab["R_p"] = tab["U_p"] * tab["C_p_kontrolna"]
        tab = tab.sort_values(["C_p_kontrolna", "n_p"], ascending=False)
        zapisz_csv(tab, f"K5_obserwacje_{siec}.csv")
        wylos = int((tab["n_p"] > 0).sum())
        suma_R = float(tab["R_p"].fillna(0).sum())
        Ed = float(d.mean())
        wiele = int((ok["awarie"].apply(len) > 1).sum())
        roznica_pb = ""
        if sp is not None:
            same = (sp["df"]["awarie"].apply(tuple).values ==
                    sk["df"]["awarie"].apply(tuple).values).all() \
                if len(sp["df"]) == len(sk["df"]) else False
            roznica_pb = "TAK" if same else "NIE"
        p = {"siec": siec, "N_zbieznych": N, "przewodow": len(tab),
             "wylosowanych": wylos,
             "odsetek_wylosowanych": round(100 * wylos / len(tab), 1),
             "oczekiwany_odsetek_z_U_p": round(100 * tab["P_wylosowania"].mean(), 1)
             if tab["P_wylosowania"].notna().any() else None,
             "migawek_z_>1_awaria": wiele,
             "suma_R_p": round(suma_R, 5), "E[d_k]_kontrolna": round(Ed, 5),
             "strumien_awarii_identyczny_w_obu_seriach": roznica_pb,
             "przewodow_z_n_p<3": int(((tab["n_p"] > 0) & (tab["n_p"] < 3)).sum())}
        podsum.append(p)
        print(f"\n{siec}:")
        for k, v in p.items():
            print(f"    {k:42s} {v}")
        print("  10 najkrytyczniejszych (seria kontrolna):")
        print(tab.head(10)[["przewod", "n_p", "n_pojedynczych", "E_n_p",
                            "C_p_kontrolna", "d_min", "d_max", "R_p"]]
              .to_string(index=False))
    if podsum:
        zapisz_csv(pd.DataFrame(podsum), "K5_podsumowanie.csv")


# ---------------------------------------------------------------------------
# K6 - WEZLY WYKLUCZONE
# ---------------------------------------------------------------------------
def odleglosci(wn, cele):
    import networkx as nx
    G = nx.Graph(wn.to_graph().to_undirected())
    cele = [c for c in cele if c in G]
    if not cele:
        return {}
    return nx.multi_source_dijkstra_path_length(G, set(cele))


def k6():
    naglowek("K6  WEZLY WYKLUCZONE W SYMULACJI BAZOWEJ")
    podsum = []
    for siec, cfg in SIECI.items():
        if not os.path.exists(cfg["plik"]):
            print(f"{siec}: brak pliku {cfg['plik']}")
            continue
        for czas_h, od_h in [cfg["okno_glowne"], DRUGIE_OKNO[siec]]:
            wn = przygotuj_model(siec, czas_h)
            res = uruchom(wn, f"k6_{siec}_{od_h}")
            J = wn.junction_name_list
            P = okno(res.node["pressure"].loc[:, J], od_h)
            pmin = P.min(axis=0)
            wykl = pmin[pmin < cfg["prog"]].index
            pompy_wezly = set()
            for pn in wn.pump_name_list:
                pmp = wn.get_link(pn)
                pompy_wezly |= {pmp.start_node_name, pmp.end_node_name}
            d_zb = odleglosci(wn, wn.tank_name_list)
            d_pm = odleglosci(wn, pompy_wezly)
            d_zr = odleglosci(wn, wn.reservoir_name_list)
            wiersze = []
            for j in wykl:
                wz = wn.get_node(j)
                baza = sum(d.base_value for d in wz.demand_timeseries_list)
                wiersze.append({
                    "wezel": j, "cisnienie_min": pmin[j],
                    "cisnienie_srednie": P[j].mean(),
                    "krokow_ponizej_progu": int((P[j] < cfg["prog"]).sum()),
                    "krokow_w_oknie": len(P),
                    "rzedna": wz.elevation, "pobor_bazowy": baza,
                    "kroki_do_zbiornika": d_zb.get(j),
                    "kroki_do_pompy": d_pm.get(j),
                    "kroki_do_zrodla": d_zr.get(j)})
            tab = pd.DataFrame(wiersze)
            if len(tab):
                tab = tab.sort_values("cisnienie_min")
            zapisz_csv(tab, f"K6_wykluczone_{siec}_okno{od_h}.csv")
            margines = (pmin.drop(wykl) - cfg["prog"]).sort_values().head(10)
            bez_poboru = sum(1 for j in J if abs(sum(
                d.base_value for d in wn.get_node(j).demand_timeseries_list)) <= 1e-12)
            p = {"siec": siec, "okno_od_h": od_h, "czas_h": czas_h,
                 "wezlow": len(J), "wykluczonych": len(wykl),
                 "ocenianych": len(J) - len(wykl),
                 "wezlow_bez_poboru_bazowego (wszystkie)": bez_poboru,
                 "najmniejszy_zapas_m": round(float(margines.iloc[0]), 2)
                 if len(margines) else None,
                 "wykluczonych_przy_zbiorniku (<=2 kroki)":
                     int((tab["kroki_do_zbiornika"] <= 2).sum()) if len(tab) else 0,
                 "wykluczonych_przy_pompie (<=2 kroki)":
                     int((tab["kroki_do_pompy"] <= 2).sum()) if len(tab) else 0,
                 "wykluczonych_ponizej_progu_caly_czas":
                     int((tab["krokow_ponizej_progu"] == tab["krokow_w_oknie"]).sum())
                     if len(tab) else 0}
            podsum.append(p)
            print(f"\n{siec}, okno od {od_h} h:")
            for k, v in p.items():
                print(f"    {k:44s} {v}")
            print("    10 najmniejszych zapasow wsrod ocenianych [m]:")
            print("    " + margines.round(2).to_string().replace("\n", "\n    "))
    zapisz_csv(pd.DataFrame(podsum), "K6_podsumowanie.csv")


# ---------------------------------------------------------------------------
# K7 - STEROWANIE
# ---------------------------------------------------------------------------
def sekcje_inp(sciezka, nazwy):
    wynik = {n: [] for n in nazwy}
    biezaca = None
    with open(sciezka, encoding="utf-8", errors="replace") as f:
        for linia in f:
            l = linia.strip()
            if l.startswith("["):
                biezaca = l.upper() if l.upper() in nazwy else None
                continue
            if biezaca and l and not l.startswith(";"):
                wynik[biezaca].append(l)
    return wynik


def k7():
    naglowek("K7  REGULY STEROWANIA ([CONTROLS], [RULES], [STATUS])")
    import wntr
    for siec, cfg in SIECI.items():
        if not os.path.exists(cfg["plik"]):
            continue
        wn = wntr.network.WaterNetworkModel(cfg["plik"])
        rury = set(wn.pipe_name_list)
        pompy = set(wn.pump_name_list)
        zawory = set(wn.valve_name_list)
        sek = sekcje_inp(cfg["plik"], ["[CONTROLS]", "[RULES]", "[STATUS]"])
        linie = [f"SIEC {siec}: {len(rury)} przewodow, {len(pompy)} pomp, "
                 f"{len(zawory)} zaworow"]
        dotyczy_rur = []
        for nazwa in ["[CONTROLS]", "[RULES]", "[STATUS]"]:
            linie.append(f"\n{nazwa}: {len(sek[nazwa])} linii")
            for l in sek[nazwa]:
                tokeny = l.replace("\t", " ").split()
                cele = []
                for i, t in enumerate(tokeny):
                    if t.upper() in ("LINK", "PIPE", "PUMP", "VALVE") and i + 1 < len(tokeny):
                        cele.append(tokeny[i + 1])
                if nazwa == "[STATUS]" and tokeny:
                    cele.append(tokeny[0])
                typy = ["RURA" if c in rury else "POMPA" if c in pompy
                        else "ZAWOR" if c in zawory else "?" for c in cele]
                if "RURA" in typy:
                    dotyczy_rur.append((nazwa, l))
                linie.append(f"    {l}    -> {list(zip(cele, typy))}")
        linie.append("\nWNTR - lista sterowan:")
        try:
            for nazwa, ctrl in wn.controls():
                cele = []
                try:
                    for a in ctrl.actions():
                        obj, attr = a.target()
                        cele.append(f"{type(obj).__name__}:{obj.name}.{attr}")
                except Exception:  # noqa: BLE001
                    pass
                linie.append(f"    {nazwa}: {ctrl}  ->  {cele}")
        except Exception as e:  # noqa: BLE001
            linie.append(f"    nie udalo sie odczytac: {e}")
        linie.append("\nREGULY/STATUSY DOTYCZACE PRZEWODOW (RUR):")
        if dotyczy_rur:
            for n, l in dotyczy_rur:
                linie.append(f"    {n}: {l}")
        else:
            linie.append("    BRAK - sterowanie dziala wylacznie na pompy/zawory")
        tekst = "\n".join(linie)
        print(tekst)
        zapisz_txt(tekst, f"K7_sterowanie_{siec}.txt")


# ---------------------------------------------------------------------------
# K3 - MIGAWKA D-TOWN KROK PO KROKU
# ---------------------------------------------------------------------------
def k3(serie):
    naglowek("K3  ODTWORZENIE MIGAWKI Z NAJWIEKSZYM EWNS (D-Town)")
    import wntr
    kand = [s for s in serie if s["siec"] == "dtown"]
    if not kand:
        print("Brak serii D-Town - pomijam.")
        return
    kand.sort(key=lambda s: (s["sigma"] != 0.0, s["okno_od"] != 24))
    s = kand[0]
    ok = s["df"][s["df"]["zbiegla"]]
    k = ok["niedobor_calk"].astype(float).idxmax()
    wiersz = ok.loc[k]
    czas_h = s["czas"] or (48 if s["okno_od"] == 24 else 24)
    od_h = s["okno_od"] if s["okno_od"] is not None else 24
    print(f"Seria: {s['etykieta']}, iteracja {wiersz['iteracja']}, "
          f"awarie {wiersz['awarie']}, mnoznik {wiersz['mnoznik']:.4f}, "
          f"EWNS zapisany {wiersz['niedobor_calk']:.6f}")
    print(f"Plik sieci: {plik_inp('dtown', s)}")
    wn = przygotuj_model("dtown", czas_h, plik=plik_inp("dtown", s))
    for p in wiersz["awarie"]:
        wn.get_link(p).initial_status = wntr.network.LinkStatus.Closed
    wn.options.hydraulic.demand_multiplier = float(wiersz["mnoznik"])
    t = wn.options.time
    linie = [f"duration={t.duration} hydraulic_timestep={t.hydraulic_timestep} "
             f"report_timestep={t.report_timestep} pattern_timestep="
             f"{t.pattern_timestep} report_start={t.report_start} "
             f"pattern_start={t.pattern_start}",
             f"jednostki pliku: {wn.options.hydraulic.inpfile_units}"]
    res = uruchom(wn, "k3_dtown")
    J = s["wezly"]
    Dr_all = res.node["demand"].loc[:, J]
    De_all = wntr.metrics.expected_demand(wn).loc[:, J]
    linie.append(f"indeks wynikow: {len(Dr_all)} krokow, od {Dr_all.index.min()} "
                 f"do {Dr_all.index.max()}")
    linie.append(f"indeks expected_demand: {len(De_all)} krokow, od "
                 f"{De_all.index.min()} do {De_all.index.max()}")
    linie.append("indeksy identyczne: " + str(Dr_all.index.equals(De_all.index)))
    linie.append("krokow tylko w wynikach: "
                 f"{sorted(set(Dr_all.index) - set(De_all.index))[:10]}")
    linie.append("krokow tylko w expected_demand: "
                 f"{sorted(set(De_all.index) - set(Dr_all.index))[:10]}")
    Dr, De = okno(Dr_all, od_h), okno(De_all, od_h)
    P = okno(res.node["pressure"].loc[:, J], od_h)
    # dokladnie jak MC2 (z wyrownaniem indeksow przez pandas)
    niedob_mc2 = (De - Dr).clip(lower=0)
    ewns_mc2 = float(niedob_mc2.mean(axis=0).sum())
    wspolne = Dr.index.intersection(De.index)
    Drw, Dew = Dr.loc[wspolne], De.loc[wspolne]
    niedob_pop = (Dew.clip(lower=0) - Drw.clip(lower=0)).clip(lower=0)
    ewns_pop = float(niedob_pop.mean(axis=0).sum())
    linie.append(f"EWNS wg MC2 (odtworzony): {ewns_mc2:.6f}  "
                 f"(zapisany {wiersz['niedobor_calk']:.6f})")
    linie.append(f"EWNS poprawiony (r>=0, wspolne kroki): {ewns_pop:.6f}")
    linie.append(f"zapotrzebowanie oczekiwane srednio w oknie: "
                 f"{float(Dew.sum(axis=1).mean()):.6f}")
    kroki = pd.DataFrame({
        "suma_oczekiwany": Dew.sum(axis=1), "suma_rzeczywisty": Drw.sum(axis=1),
        "suma_ujemnych_rzeczywistych": Drw.clip(upper=0).sum(axis=1),
        "wezlow_z_ujemnym_poborem": (Drw < -1e-9).sum(axis=1),
        "niedobor_MC2": (Dew - Drw).clip(lower=0).sum(axis=1),
        "niedobor_poprawiony": niedob_pop.sum(axis=1),
        "wezlow_cisnienie<0": (P.loc[wspolne] < 0).sum(axis=1),
        "cisnienie_min": P.loc[wspolne].min(axis=1)})
    zapisz_csv(kroki, "K3_migawka_kroki.csv", index=True)
    wez = pd.DataFrame({"pobor_rzecz_min": Drw.min(), "pobor_rzecz_sredni": Drw.mean(),
                        "pobor_oczek_sredni": Dew.mean(), "cisnienie_min": P.min(),
                        "cisnienie_srednie": P.mean()})
    wez = wez.sort_values("pobor_rzecz_min").head(30)
    zapisz_csv(wez, "K3_migawka_wezly_ujemne.csv", index=True)
    tekst = "\n".join(linie)
    print(tekst)
    zapisz_txt(tekst, "K3_migawka.txt")


# ---------------------------------------------------------------------------
# K8 - ANALIZA N-1
# ---------------------------------------------------------------------------
_BUF = None
_OC = None
_ALL = None
_OD = None
_PROG = None


def _init_n1(buf, oceniane, wszystkie, od_h, prog, katalog):
    global _BUF, _OC, _ALL, _OD, _PROG
    _BUF, _OC, _ALL, _OD, _PROG = buf, oceniane, wszystkie, od_h, prog
    moj = os.path.join(katalog, f"pid_{os.getpid()}")
    os.makedirs(moj, exist_ok=True)
    for zm in ("TMP", "TEMP", "TMPDIR"):
        os.environ[zm] = moj
    os.chdir(moj)


def _n1(przewod):
    import wntr
    wn = pickle.loads(_BUF)
    if przewod is not None:
        wn.get_link(przewod).initial_status = wntr.network.LinkStatus.Closed
    wn.options.hydraulic.demand_multiplier = 1.0
    wynik = {"przewod": przewod, "zbiegla": False}
    try:
        res = wntr.sim.EpanetSimulator(wn).run_sim(file_prefix="n1",
                                                   convergence_error=True)
    except Exception as e:  # noqa: BLE001
        wynik["blad"] = str(e)[:200]
        return wynik
    P = okno(res.node["pressure"], _OD)
    pmin = P.min(axis=0)
    Dr = okno(res.node["demand"].loc[:, _OC], _OD)
    De = okno(wntr.metrics.expected_demand(wn).loc[:, _OC], _OD)
    wsp = Dr.index.intersection(De.index)
    Q = res.link["flowrate"]
    wynik.update({
        "zbiegla": True,
        "d_oceniane": int((pmin[_OC] < _PROG).sum()),
        "d_wszystkie": int((pmin[_ALL] < _PROG).sum()),
        "ewns_mc2": float((De - Dr).clip(lower=0).mean(axis=0).sum()),
        "ewns_poprawiony": float((De.loc[wsp].clip(lower=0)
                                  - Dr.loc[wsp].clip(lower=0)).clip(lower=0)
                                 .mean(axis=0).sum()),
        "zapotrzebowanie": float(De.loc[wsp].sum(axis=1).mean()),
        "pobor_rzecz_min": float(Dr.min().min()),
        "max_Q_w_zamknietym": float(Q[przewod].abs().max()) if przewod else np.nan,
        "Q_srednie_okno": okno(Q, _OD).abs().mean().to_dict() if przewod is None else None,
    })
    return wynik


def topologia(wn, oceniane=None):
    """Mosty i liczba OCENIANYCH wezlow odcietych topologicznie."""
    import networkx as nx
    Gm = wn.to_graph().to_undirected()
    zrodla = set(wn.reservoir_name_list) | set(wn.tank_name_list)
    J = set(oceniane) if oceniane else set(wn.junction_name_list)

    rezerwuary = set(wn.reservoir_name_list)

    def odciete(G, zr=zrodla):
        n = 0
        for komp in nx.connected_components(G):
            if not komp & zr:
                n += len(komp & J)
        return n

    baza_k = nx.number_connected_components(Gm)
    baza_o = odciete(Gm)
    baza_r = odciete(Gm, rezerwuary)
    G1 = nx.Graph(Gm)
    dz = nx.multi_source_dijkstra_path_length(G1, set(wn.reservoir_name_list))
    wynik = {}
    for p in wn.pipe_name_list:
        rura = wn.get_link(p)
        u, v = rura.start_node_name, rura.end_node_name
        H = Gm.copy()
        try:
            H.remove_edge(u, v, key=p)
        except Exception:  # noqa: BLE001
            klucze = [k for (a, b, k) in H.edges(keys=True)
                      if {a, b} == {u, v}]
            if klucze:
                H.remove_edge(u, v, key=klucze[0])
        wynik[p] = {"most": nx.number_connected_components(H) > baza_k,
                    "odciete_topologicznie": odciete(H) - baza_o,
                    "odciete_od_zrodel_bez_zbiornikow":
                        odciete(H, rezerwuary) - baza_r,
                    "kroki_od_zrodla": min(dz.get(u, np.inf), dz.get(v, np.inf))}
    return pd.DataFrame(wynik).T


def k8(serie, procesy):
    naglowek("K8  ANALIZA N-1 WSZYSTKICH PRZEWODOW")
    podsum = []
    for siec, cfg in SIECI.items():
        if not os.path.exists(cfg["plik"]):
            print(f"{siec}: brak pliku {cfg['plik']}")
            continue
        sk = seria_glowna(serie, siec, 0.0)
        czas_h, od_h = cfg["okno_glowne"]
        if sk is not None and sk["okno_od"] is not None:
            od_h = sk["okno_od"]
            czas_h = sk["czas"] or (48 if od_h == 24 else 24)
        print(f"{siec}: plik {plik_inp(siec, sk)}, horyzont {czas_h} h, "
              f"okno od {od_h} h")
        wn = przygotuj_model(siec, czas_h, plik=plik_inp(siec, sk))
        res = uruchom(wn, f"k8_baza_{siec}")
        J = wn.junction_name_list
        pmin = okno(res.node["pressure"].loc[:, J], od_h).min(axis=0)
        oceniane = [j for j in J if pmin[j] >= cfg["prog"]]
        if sk is not None:
            z_serii = [str(w) for w in sk["wezly"]]
            zgodne = set(z_serii) == set(oceniane)
            print(f"{siec}: zbior wezlow ocenianych zgodny z seria kontrolna: "
                  f"{zgodne} ({len(oceniane)} vs {len(z_serii)})")
            oceniane = z_serii
        bufor = pickle.dumps(wn)
        katalog = os.path.abspath(os.path.join(WYJ, "tmp_n1"))
        os.makedirs(katalog, exist_ok=True)
        start = time.time()
        zadania = [None] + list(wn.pipe_name_list)
        with mp.Pool(processes=procesy, initializer=_init_n1,
                     initargs=(bufor, oceniane, J, od_h, cfg["prog"],
                               katalog)) as pula:
            wyniki = pula.map(_n1, zadania, chunksize=4)
        shutil.rmtree(katalog, ignore_errors=True)
        baza = wyniki[0]
        tab = pd.DataFrame([w for w in wyniki[1:]]).set_index("przewod")
        tab = tab.drop(columns=["Q_srednie_okno"], errors="ignore")
        Qb = pd.Series(baza.get("Q_srednie_okno") or {})
        Qb = Qb.reindex(wn.pipe_name_list)
        tab["Q_bazowy_sredni"] = Qb
        tab["ranga_Q"] = Qb.rank(ascending=False, method="min")
        tab = tab.join(topologia(wn, oceniane))
        U, _ = niedostepnosc(wn)
        tab["U_p"] = U
        nJ = len(oceniane)
        tab["udzial_proc"] = 100 * tab["d_oceniane"] / nJ
        tab["R_p"] = tab["U_p"] * tab["d_oceniane"]
        tab = tab.sort_values(["d_oceniane", "Q_bazowy_sredni"], ascending=False)
        zapisz_csv(tab, f"K8_n1_{siec}.csv", index=True)
        t = tab[tab["zbiegla"]].copy()
        t["minus_kroki"] = -t["kroki_od_zrodla"].astype(float)
        sp = lambda a, b: round(float(t[a].astype(float).corr(  # noqa: E731
            t[b].astype(float), method="spearman")), 3)
        top_d = list(t.head(10).index)
        top_q = list(t.sort_values("Q_bazowy_sredni", ascending=False).head(10).index)
        top_r = list(t.sort_values("R_p", ascending=False).head(10).index)
        roznica_wykl = (t["d_wszystkie"] - t["d_oceniane"]).value_counts().to_dict()
        p = {"siec": siec, "okno_od_h": od_h, "przewodow": len(tab),
             "zbieznych": int(tab["zbiegla"].sum()),
             "wezlow_ocenianych": nJ,
             "czas_s": round(time.time() - start, 1),
             "spearman_d_vs_odciete_topologicznie": sp("d_oceniane", "odciete_topologicznie"),
             "spearman_d_vs_przeplyw_bazowy": sp("d_oceniane", "Q_bazowy_sredni"),
             "spearman_d_vs_bliskosc_zrodla": sp("d_oceniane", "minus_kroki"),
             "top10_d_ktore_sa_mostami": int(t.loc[top_d, "most"].astype(bool).sum()),
             "top10_d_w_top10_przeplywu": len(set(top_d) & set(top_q)),
             "top10_d_w_top10_ryzyka": len(set(top_d) & set(top_r)),
             "niemosty_ze_skutkiem>25proc": int(((~t["most"].astype(bool))
                                                 & (t["udzial_proc"] > 25)).sum()),
             "mosty_gdzie_d=odciete_topo": int((t["most"].astype(bool)
                                               & (t["d_oceniane"] == t["odciete_topologicznie"])).sum()),
             "mosty_gdzie_d=odciete_od_zrodel": int((t["most"].astype(bool)
                                                    & (t["d_oceniane"] == t["odciete_od_zrodel_bez_zbiornikow"])).sum()),
             "mostow": int(t["most"].astype(bool).sum()),
             "przewodow_ze_skutkiem>0": int((t["d_oceniane"] > 0).sum()),
             "d_wszystkie-d_oceniane (wartosc: liczba przewodow)": roznica_wykl,
             "max_przeplyw_w_zamknietym_przewodzie": float(t["max_Q_w_zamknietym"].max()),
             "przewodow_z_przeplywem>1e-6": int((t["max_Q_w_zamknietym"] > 1e-6).sum()),
             "przewodow_z_ujemnym_poborem": int((t["pobor_rzecz_min"] < -1e-9).sum()),
             "przewodow_ewns_mc2>zapotrzebowania": int((t["ewns_mc2"]
                                                       > 1.0001 * t["zapotrzebowanie"]).sum())}
        # zgodnosc z seria kontrolna
        if sk is not None:
            ok = sk["df"][sk["df"]["zbiegla"]]
            poj = ok[ok["awarie"].apply(len) == 1]
            por = pd.DataFrame({"iteracja": poj["iteracja"].values,
                                "przewod": poj["awarie"].apply(lambda a: a[0]).values,
                                "d_MC": poj["deficytowe"].apply(len).values})
            por["d_N1"] = por["przewod"].map(tab["d_oceniane"])
            por["zgodne"] = por["d_MC"] == por["d_N1"]
            zapisz_csv(por, f"K8_zgodnosc_MC_N1_{siec}.csv")
            p["migawek_z_jedna_awaria"] = len(por)
            p["zgodnych_z_N1"] = int(por["zgodne"].sum())
        podsum.append(p)
        print(f"\n{siec}:")
        for k, v in p.items():
            print(f"    {k:52s} {v}")
        print("  10 najkrytyczniejszych wg N-1:")
        print(t.head(10)[["d_oceniane", "udzial_proc", "most", "odciete_topologicznie",
                          "kroki_od_zrodla", "ranga_Q", "R_p"]].to_string())
    zapisz_csv(pd.DataFrame(podsum), "K8_podsumowanie.csv")


# ---------------------------------------------------------------------------
# GLOWNA
# ---------------------------------------------------------------------------
def main():
    global WYJ, KORZEN
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--wyniki", default=".")
    ap.add_argument("--tylko", default="K1,K2,K3,K4,K5,K6,K7,K8")
    ap.add_argument("--procesy", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--wyjscie", default="raport_rewizji")
    ap.add_argument("--sieci", default="sieci",
                    help="folder z plikami Net3.inp, hanoi.inp, d-town.inp")
    arg = ap.parse_args()
    WYJ = os.path.abspath(arg.wyjscie)
    os.makedirs(WYJ, exist_ok=True)
    KORZEN = arg.wyniki
    sys.stdout = Tee(os.path.join(WYJ, "00_dziennik.txt"))
    # plik wspolny: najpierw --sieci, a gdy go tam brak - pierwsza kopia
    # znaleziona w podfolderach (kazdy folder przebiegu ma wlasne sieci/)
    for siec, cfg in SIECI.items():
        nazwa = os.path.basename(cfg["plik"])
        p = os.path.join(arg.sieci, nazwa)
        if not os.path.exists(p):
            kopie = znajdz_inp_w_drzewie(arg.wyniki, nazwa)
            # najpierw kopia z folderu, ktorego MC2.py liczy te siec
            def wlasna(k):
                mc2 = os.path.join(os.path.dirname(os.path.dirname(k)), "MC2.py")
                return os.path.exists(mc2) and \
                    ustawienia_mc2(mc2).get("MC2_SIEC") == siec
            kopie.sort(key=lambda k: not wlasna(k))
            if kopie:
                p = kopie[0]
        cfg["plik"] = p
        print(f"Plik sieci {siec}: {p}")
    tylko = {k.strip().upper() for k in arg.tylko.split(",")}
    print(f"Start: {time.strftime('%Y-%m-%d %H:%M:%S')}, katalog: {os.getcwd()}")
    print(f"Kontrole: {sorted(tylko)}")

    def bezpiecznie(nazwa, funkcja, *a):
        if nazwa not in tylko:
            return None
        t0 = time.time()
        try:
            wynik = funkcja(*a)
            print(f"[{nazwa}] gotowe w {time.time() - t0:.1f} s")
            return wynik
        except Exception:  # noqa: BLE001
            print(f"[{nazwa}] BLAD:\n{traceback.format_exc()}")
            return None

    bezpiecznie("K4", k4)
    serie = []
    if tylko & {"K1", "K2", "K3", "K5", "K8"}:
        for opis in znajdz_serie(arg.wyniki):
            try:
                serie.append(wczytaj_serie(opis))
            except Exception:  # noqa: BLE001
                print(f"Nie da sie wczytac {opis['pickle']}:\n{traceback.format_exc()}")
        print(f"\nZnaleziono serii: {len(serie)}")
    # K1 zawsze przed innymi, bo uzupelnia okno na podstawie artykulu
    if serie:
        tylko_k1 = "K1" in tylko
        tylko.add("K1")
        bezpiecznie("K1", k1, serie)
        if not tylko_k1:
            tylko.discard("K1")
    bezpiecznie("K2", k2, serie)
    bezpiecznie("K5", k5, serie)
    bezpiecznie("K7", k7)
    bezpiecznie("K6", k6)
    bezpiecznie("K3", k3, serie)
    bezpiecznie("K8", k8, serie, arg.procesy)
    print(f"\nKoniec: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    sys.stdout.flush()
    sys.stdout = sys.stdout.ekran
    for tmp in ("tmp_sym", "tmp_n1"):
        shutil.rmtree(os.path.join(WYJ, tmp), ignore_errors=True)
    archiwum = shutil.make_archive(WYJ, "zip", WYJ)
    print(f"Archiwum do odeslania: {archiwum}")


if __name__ == "__main__":
    mp.freeze_support()
    main()
