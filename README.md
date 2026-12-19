# Monte Carlo reliability assessment of water distribution networks

Code, network files and processed results for the paper
*A probabilistic framework for water distribution network reliability assessment using Monte Carlo simulation and pressure-driven hydraulic analysis*
(submitted to the Bulletin of the Polish Academy of Sciences: Technical Sciences).
This copy is anonymized for double-blind peer review.

## Contents

| Path | Content |
| --- | --- |
| `code/mc_rewizja.py` | Snapshot Monte Carlo simulation with pressure-driven analysis (WNTR 1.4.0, EPANET 2.2): main and instantaneous evaluation rules, N-1 analysis of all pipes, sensitivity and stability series |
| `code/kontrola_rewizji.py` | Verification checks of the original runs (baseline exclusion, control rules, N-1 agreement); it needs the original run folders, which are not part of this repository, and is included for transparency; its outputs are in `results/excluded_nodes/` and `results/checks/` |
| `networks/` | Net3, Hanoi and D-Town input files (third-party benchmark models, see *Sources*) |
| `results/P/` | Six main series (basic and control series of each network, both evaluation rules), N-1 analysis and graph indicators |
| `results/W/` | 36 sensitivity and stability series |
| `results/excluded_nodes/` | Nodes excluded in the baseline simulation |
| `results/checks/` | Control rules of the models and the agreement of single-failure snapshots with the N-1 analysis |
| `environment.yml` | Conda environment used for the computations |

## Reproducing the results

```
conda env create -f environment.yml
conda activate wds-mc-reliability
python code/mc_rewizja.py --test          # short check (a few minutes)
python code/mc_rewizja.py --zadanie P     # main series and N-1 analysis
python code/mc_rewizja.py --zadanie W     # sensitivity and stability series
```

Run the commands from the repository root: the script looks for the `.inp` files below the
working directory and writes its output to `./wyniki_rewizji/`. On seven worker processes,
each of the last two commands takes about 1-1.5 h. Comments in the code and the names of
output files and columns are in Polish; a glossary is given below. The docstrings mention the
authors' working folder and an earlier version of the script (`MC2.py`); neither is needed: the
script draws the same scenarios itself and only compares them with `MC2.py` results if it finds them.

## Parameters (Tables 1 and 2 and Section 2.7 of the paper)

| Parameter | Value |
| --- | --- |
| Unit failure intensity | 0.5 failures/(km·year) |
| Mean time to repair | 8 h |
| Demand multiplier | N(1.0, sigma²), sigma = 0.10 (basic series) or 0 (control series) |
| Snapshots per series, seed | 10 000, seed 42 |
| Evaluation window | 24 h (D-Town: second day of a 48-h run) |
| Service head | 21.09 m (Net3), 30 m (Hanoi), 25 m (D-Town); minimum pressure 0 m |
| Sensitivity variants | lambda = 0.3 and 1.0; MTTR = 4 and 24 h; sigma = 0.05 and 0.15; service head ±10% |
| Stability seeds | 101, 202, 303, 404 (in addition to the reference seed 42) |

## Where the numbers of the paper come from

| Paper | File |
| --- | --- |
| Table 3 | `results/P/<network>_<podstawowa or kontrolna>/podsumowanie.json` (keys `glowna:` = main rule, `chwila:` = instantaneous rule) |
| Nodal LOLP (Fig. 3) | `wezly_glowna.csv` of each series |
| Pipe criticality and n_p (Table 5) | `przewody_glowna.csv` of the control series |
| Snapshot-level results | `migawki_glowna.csv`, `migawki_chwila.csv` |
| N-1 analysis (Section 4.6, last six rows of Table 6) | `results/P/N1_<network>.csv`, `results/P/topologia_<network>.csv` |
| Sensitivity and stability (Section 4.8, Table 7) | `results/W/*/podsumowanie.json`, `results/W_tabela9.csv` (the name follows an earlier table numbering), `results/W_stabilnosc.csv` |
| Summary of the main series | `results/P_podsumowanie.csv` |
| Excluded nodes (Section 2.5) | `results/excluded_nodes/K6_wykluczone_<network>_okno<0 or 24>.csv` (D-Town: `okno24`) |

## Glossary (Polish names in files)

| Name | Meaning |
| --- | --- |
| `siec`, `wezel`, `przewod` | network, node, pipe |
| `podstawowa`, `kontrolna` | basic series (sigma = 0.10), control series (sigma = 0) |
| `glowna`, `chwila` | main evaluation rule, instantaneous rule |
| `migawki`, `iteracja` | snapshots, snapshot number |
| `awarie`, `n_awarii`, `mnoznik` | failed pipes, number of failed pipes, demand multiplier |
| `zbiegla`, `niezbieznych` | converged, number of non-convergent snapshots |
| `d_corr` | number of evaluated nodes in deficit |
| `ewns_corr`, `EWNS_corr_m3s`, `EWNS_corr_m3d` | shortfall with the withdrawal bounded as in Eqs. (6)-(7), in m³/s or m³/d |
| `*_orig` | the same quantity without bounding the withdrawal (Section 4.1) |
| `O_sum`, `O_sr_m3s` | expected demand of the evaluated nodes [m³/s] |
| `LOLP_sys_corr_proc`, `LOLP_sr_corr_proc` | LOLP_sys and mean nodal LOLP [%] |
| `dostepnosc`, `ma_pobor` | nodal availability, node has demand |
| `U_p`, `n_p`, `C_p_corr`, `R_p` | unavailability, number of snapshots with the pipe out of service, criticality, risk index |
| `d_corr` in `N1_*.csv` | N-1 consequence d_p |
| `most`, `odciete_od_zrodel_i_zbiornikow`, `kroki_od_zrodla` | graph bridge, nodes disconnected from all sources and tanks, graph distance from the source |
| `ziarno`, `prog_m`, `okno_od_h`, `wykluczonych` | seed, service head [m], start of the evaluation window [h], number of excluded nodes |
| `wspolne_top10_z_odniesieniem`, `Jaccard_sredni` | pipes shared with the reference top ten, mean pairwise Jaccard index |

## Sources of the network models

- Net3: example network distributed with EPANET (U.S. Environmental Protection Agency).
- Hanoi: Fujiwara and Khang (1990), Water Resources Research 26(4), 539-549.
- D-Town: Battle of the Water Networks II, Marchi et al. (2014), J. Water Resour. Plann. Manage. 140(7), 04014009.

The network files are redistributed unchanged for reproducibility and remain subject to the
terms of their original sources.

## Licences

Code (`code/`): MIT licence, see `LICENSE`.
Processed results (`results/`): CC BY 4.0, see `LICENSE-DATA.md`.
