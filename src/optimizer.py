"""Moduł optymalizacji i analiz parametrycznych wykorzystujący bibliotekę SciPy."""

from dataclasses import replace     #funkcja tworzy kopię @dataclass z nadpisanymi wybranymi polami bez modyfikacji oryginału
#@dataclass przydaje się do skróconej inicjalizacji klasy. Nie trzeba pisać tych wszyskich metod bazowych. Starczą parametry. <--- wygoda
from typing import Dict, Any, Tuple     
import numpy as np  
import pandas as pd
from scipy.optimize import root_scalar, minimize_scalar #solvery - root_scalar szuka miejsca zerowego, minimize_scalar szuka minimum jednej funkcji zmiennej
from scipy.interpolate import RegularGridInterpolator   #Interpolator - działa na siatce 2D t_evap x t_cond
#pozwala zagęścić mapę COP bez wielokrotnego wywoływania HeatPumpCycle.solve() <-- to by nam zabiło wydajność T-T
from src.cycle_model import CycleInput, HeatPumpCycle
from src.i18n import t      #tłumaczenia
from src.utils import get_fluid_limits  #fizyczne granice pracy czynnika chłodniczego (temperatura, temp. krytyczna i takie tam stożki)


def find_evap_temp_for_target_cop(  #definicja i wyznaczenie przedziału
    base_input: CycleInput, #punkt bazowy
    target_cop: float,      #docelowe COP
    t_evap_bounds: Tuple[float, float] = (-25.0, 25.0), #domyślny zakres poszukiwań temperatury parowania
    lang: str = "pl",
) -> Dict[str, Any]:
    """
    Wyznacza za pomocą `scipy.optimize.root_scalar` (metoda Brenta) wymaganą temperaturę
    parowania T_evap [°C], aby osiągnąć zadany współczynnik COP_grzewcze.
    """
    limits = get_fluid_limits(base_input.fluid) #pobiera limity termodynamiczne wybranego czynnika, żeby solver nie wyszedł poza zakres równania stani <--- error
    low = max(t_evap_bounds[0], limits["T_min_C"] + 2.0)    #dolna granica poszukiwań; przycina dolny limit użytkownika do minimalnej temperatury czynnika  <--- to 2.0 to taki margines
    high = min(
        t_evap_bounds[1],
        base_input.t_cond_c - max(base_input.subcooling_k + 1.0, 3.0),
    )   # górna granica poszukiwań temperatury parowania. Ważne żeby Tevap nie zbliżyła się zbytnio do Tcond, bo to inaczej nie ma sensu

    #JAKIM CUDEM dla max jest low a dla min jest high? Już tłumaczę:
    """
        bo szukamy low w zakresie od najniższej temperatury (dolnej granicy) do temperatury zamarzania.
        Więc wybieramy wyższą granicę żeby nie wyjść poza bezpieczny zakres
        A jak z tym min? Niższy sufit. Nie daj boże zbliżylibyśmy się do temperatury skraplania. Znowu bezpieczny zakres 
    """

    if low >= high:
        raise ValueError(t("opt_empty_bracket", lang))  #jeśli podłoga jest ponad sufitem to ewidentnie coś poszło nie tak XD

    def objective(t_evap: float) -> float:      #zagnieżdżamy tzw domknięcie
        #Zapamiętuje (no powiedzmy) zmienne otaczającej funkcji dzięki czemu solver SciPy może ją wywołać jednym argumentem t_evap
        trial_input = replace(base_input, t_evap_c=float(t_evap))   #Tworzymy kopię parametrów wejściowych z nową temperaturą parowania
        res = HeatPumpCycle(trial_input, lang=lang).solve(lang=lang)    #Odpalamy pełne obliczenie obiegu termodynamicznego dla temperatury
        return res.cop_heating - target_cop #Zamienia równanie COP(t_evap) = COP_docelowe na szukanie miejsca zerowego
        #bingo jeśli return wyniesie 0
        
    #wyliczamy funkcję na granicach przedziału
    f_low = objective(low)
    f_high = objective(high)

    if f_low * f_high > 0:  #Na jednym końcu przedziału funkcja musi być ujemna, a na drugim dodatnia  - Brent tego wymaga
        #Tylko wtedy wiadomo, że gdzieś pomiędzy przecina 0
        cop_min = f_low + target_cop    #Odzyskujemy rzeczywiste wartości COP na krańcach przedziału
        cop_max = f_high + target_cop   #Całkiem zmyślne, bo nie trzeba znow odpalać HeatpumpCycle.solve()
        raise ValueError(
            t(
                "opt_out_of_range",
                lang,
                target=target_cop,
                cmin=cop_min,
                cmax=cop_max,
                low=low,
                high=high,
            )
        )

    sol = root_scalar(objective, bracket=[low, high], method="brentq", xtol=1e-3)   #methon="brentq" - metoda Brenta. Łączy niezawodność bisekcji z szybkością interpolacji siecznych/kwadratowej
    #xtol = 1e-3 to warunek stopu. Przerywamy jeśli dokładność wyznaczenia t_evap osiągnie 0.001 ^C
    optimal_input = replace(base_input, t_evap_c=float(sol.root))   #podstawiamy znaleziony pierwiastek sol.root i jeszcze raz przelicza cały obieg żeby wyciągnąć cały obiekt wyniku
    optimal_result = HeatPumpCycle(optimal_input).solve()

    return {    #słownik z wynikami
        "converged": bool(sol.converged),
        "iterations": int(sol.iterations),
        "t_evap_c": float(sol.root),    #znaleziona temperatura
        "achieved_cop": optimal_result.cop_heating, #osiągnięte COP
        "p_comp_kw": optimal_result.p_comp_kw,      #moc sprężarki
    }


def optimize_subcooling(
    base_input: CycleInput,
    pinch_sink_temp_c: float,
    max_subcooling_k: float = 20.0,
) -> Dict[str, Any]:
    """
    Optymalizuje stopień dochłodzenia cieczy za pomocą `scipy.optimize.minimize_scalar` (metoda bounded)
    w celu maksymalizacji efektywnego COP przy uwzględnieniu temperatury wody powrotnej górnego źródła.
    """
    upper_bound = min(
        max_subcooling_k,
        max(1.0, base_input.t_cond_c - base_input.t_evap_c - 3.0),
        max(1.0, base_input.t_cond_c - pinch_sink_temp_c + 5.0),
    )   #bezpieczny sufit dla dochłodzenia

    def eval_cop(sc_k: float) -> float:     #Znowu domknięcie. Obliczamy COP dla testowanego chłodzenia sc_k
        # Gdy dochłodzenie próbuje zejść poniżej (T_powrotu + 2 K pinch),
        # konieczne jest podniesienie temperatury skraplania, co obniża COP.
        effective_t_cond = max(base_input.t_cond_c, pinch_sink_temp_c + sc_k + 2.0) #Ciecz po dochłodzeniu ma temperaturę Tcond - ^Tsc i nie może być zimniejsza niż woda powrotna + min. różnica temperatur na wymienniku
        trial = replace(
            base_input,
            subcooling_k=float(sc_k),
            t_cond_c=float(effective_t_cond),
        )
        res = HeatPumpCycle(trial).solve()
        return res.cop_heating

    opt = minimize_scalar(
        lambda sc: -eval_cop(sc), bounds=(0.0, upper_bound), method="bounded"   #<-- Brent z twardymi granicami - solver nigy nie wyjdzie poza (0.0, upper_bound)
    )   #Minimalizujemy ujemne COP, żeby zmaksymalizować COP <---- BIG BRAIN 
    best_sc = float(opt.x)  #wyciąga znaleziony optymalny argument x (najlepsze dochłodzenie)
    best_cop = float(-opt.fun)  #wyciąga wartość funkcji w minimum i odwraca znak z powrotem na dodatnie COP

    # Krzywa poglądowa COP(ΔT_sc) dla wykresu edukacyjnego
    sc_samples = np.linspace(0.0, upper_bound, 15)
    cop_samples = [eval_cop(float(sc)) for sc in sc_samples]

    return {
        "optimal_subcooling_k": best_sc,
        "max_cop": best_cop,
        "iterations": int(opt.nfev),
        "curve_sc_k": sc_samples.tolist(),
        "curve_cop": cop_samples,
    }


def run_sensitivity_grid(   #siatka i macierze
    base_input: CycleInput,
    t_evap_range: Tuple[float, float] = (-15.0, 15.0),
    t_cond_range: Tuple[float, float] = (30.0, 60.0),
    n_points: int = 7,
    lang: str = "pl",
) -> Dict[str, Any]:
    """
    Generuje siatkę charakterystyk COP i mocy sprężarki dla zakresu (T_evap, T_cond)
    oraz buduje interpolator `scipy.interpolate.RegularGridInterpolator` do szybkiego
    zagęszczenia mapy sprawności.
    """
    limits = get_fluid_limits(base_input.fluid)     #LIMITY ZNOWU
    safe_evap_min = max(t_evap_range[0], limits["T_min_C"] + 2.0)
    safe_cond_max = min(t_cond_range[1], limits["T_crit_C"] - 3.0)
    safe_cond_min = max(t_cond_range[0], safe_evap_min + 5.0)
    safe_evap_max = min(t_evap_range[1], safe_cond_min - 3.0)

    t_evap_vals = np.linspace(safe_evap_min, safe_evap_max, n_points)   #Dwa jednowymiarowe wektory po n_points
    t_cond_vals = np.linspace(safe_cond_min, safe_cond_max, n_points)   #równomiernie rozłożonych temperatur

    cop_grid = np.zeros((n_points, n_points))   #Przygotowanie dwóch macierzy
    p_comp_grid = np.zeros((n_points, n_points))

    records = []
    for i, t_ev in enumerate(t_evap_vals):
        for j, t_cd in enumerate(t_cond_vals):
            sc = min(base_input.subcooling_k, max(0.0, t_cd - t_ev - 3.0))  #Lokalne przycięcie dochłodzenia dla danego punktu siatki. Jeśli w konkretnym rogu siatki różnica Tcond - Tevap jest mała, to nie pozwala,
                                                                            #by dochłodzenie było większe niż Tcond - Tevap -
            trial = replace(
                base_input,
                t_evap_c=float(t_ev),
                t_cond_c=float(t_cd),
                subcooling_k=float(sc),
            )
            res = HeatPumpCycle(trial).solve()
            cop_grid[i, j] = res.cop_heating
            p_comp_grid[i, j] = res.p_comp_kw
            records.append(
                {
                    t("opt_col_tevap", lang): float(t_ev),
                    t("opt_col_tcond", lang): float(t_cd),
                    t("opt_col_cop", lang): round(res.cop_heating, 3),
                    t("opt_col_pcomp", lang): round(res.p_comp_kw, 3),
                    t("opt_col_qevap", lang): round(res.q_evap_kw, 3),
                }
            )

    interp_cop = RegularGridInterpolator(
        (t_evap_vals, t_cond_vals), cop_grid, method="cubic"
    )

    fine_evap = np.linspace(safe_evap_min, safe_evap_max, 35)
    fine_cond = np.linspace(safe_cond_min, safe_cond_max, 35)
    ee, cc = np.meshgrid(fine_evap, fine_cond, indexing="ij")
    fine_cop = interp_cop((ee, cc))

    return {
        "t_evap_vals": t_evap_vals,
        "t_cond_vals": t_cond_vals,
        "cop_grid": cop_grid,
        "p_comp_grid": p_comp_grid,
        "fine_evap": fine_evap,
        "fine_cond": fine_cond,
        "fine_cop": fine_cop,
        "dataframe": pd.DataFrame(records),
    }
