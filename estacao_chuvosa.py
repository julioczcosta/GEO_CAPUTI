"""Início e fim da estação chuvosa a partir de pentadas do CHIRPS (média municipal).

Replica a metodologia do RADS (Bombardi, Kinter III & Frauenfeld, 2019, BAMS),
adaptada para uma única série de pentadas por município:

  1. t0 = mínimo do 1º harmônico do ciclo anual médio (meio da estação seca).
  2. Início: mínimo da anomalia acumulada S = sum(P - Pbar) a partir de t0
     (Liebmann & Marengo, 2001). Fim: idem, acumulando de trás para frente a
     partir do t0 seguinte (retrospectivo, como no RADS).
  3. Datas na borda da janela ou fora de 1,5*IQR são recalculadas pela derivada
     de S suavizada (Bombardi et al., 2017). Fora de 3*IQR -> sem data.
  4. Diagnóstico: sem estação (sazonalidade fraca pelo índice de Walsh & Lawler
     ou falha > 33% das temporadas), multimodal (H2 ou H3 >= H1) ou ambíguo
     (ressalva; não vai para o laudo).

Pentadas do CHIRPS: 6 por mês; as cinco primeiras têm 5 dias e a 6ª o resto do
mês (3 a 6 dias). O valor é o TOTAL da pentada (mm), por isso a anomalia usa
P_k - Pbar_diaria * n_k.

Módulo sem Streamlit/GEE: só numpy/pandas, para poder ser testado isolado.
"""
import calendar
import datetime as dt
import math

import numpy as np
import pandas as pd

NP = 72  # pentadas por ano
DIAS_POR_PENTADA = 365.25 / NP

# Parâmetros (adaptados de dias para pentadas)
N_PASSES = 2          # 1-2-1 x50 no diário ~ sigma de 5 dias ~ 1 pentada ~ 2 passadas
PERSIST = 1           # "3 dias" de persistência da derivada -> 1 pentada
IQR_K1, IQR_K2 = 1.5, 3.0
MAX_FALHA = 1 / 3     # RADS: sem estação se falha > 33% das temporadas
SI_MIN = 0.20         # Walsh & Lawler: < 0,20 = chuva muito bem distribuída (sem estação)
SI_RESSALVA = 0.40    # 0,20-0,39 = distribuída, mas com estação mais chuvosa definida
H2_RESSALVA = 0.5     # H2/H1 >= 0,5 -> tendência bimodal (ressalva)
IQR_RESSALVA = 45     # dias; início ou fim muito variável entre anos -> ressalva
ALFA = 0.05           # nível de significância do Mann-Kendall

MESES_ABREV = ["jan", "fev", "mar", "abr", "mai", "jun",
               "jul", "ago", "set", "out", "nov", "dez"]
MESES_EXT = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
             "agosto", "setembro", "outubro", "novembro", "dezembro"]


def br(valor, casas=0):
    """Número no padrão brasileiro (1.234,5)."""
    s = f"{float(valor):,.{casas}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def data_curta(d):
    return f"{d.day:02d}/{MESES_ABREV[d.month - 1]}"


def data_ext(d):
    return f"{d.day} de {MESES_EXT[d.month - 1]}"


# ----------------------------------------------------------------------------
# Série
# ----------------------------------------------------------------------------
def preparar_serie(df):
    """df com colunas 'data' (início da pentada) e 'chuva' (mm na pentada)."""
    df = df[["data", "chuva"]].copy()
    df["data"] = pd.to_datetime(df["data"])
    df = df.dropna(subset=["chuva"]).sort_values("data").reset_index(drop=True)
    d = df["data"]
    df["p_mes"] = ((d.dt.day - 1) // 5).clip(upper=5)          # 0..5
    df["pentada"] = (d.dt.month - 1) * 6 + df["p_mes"]          # 0..71
    df["n_dias"] = np.where(df["p_mes"] == 5, d.dt.days_in_month - 25, 5)
    df["ano"] = d.dt.year
    return df


def anos_completos(df):
    cont = df.groupby("ano")["pentada"].nunique()
    return cont[cont == NP].index.tolist()


# ----------------------------------------------------------------------------
# Ciclo anual, harmônicos e sazonalidade
# ----------------------------------------------------------------------------
def ciclo_anual(df):
    """Taxa média (mm/dia) de cada pentada do ano, só anos completos."""
    dfc = df[df["ano"].isin(anos_completos(df))]
    taxa = dfc["chuva"] / dfc["n_dias"]
    return taxa.groupby(dfc["pentada"]).mean().reindex(range(NP)).to_numpy()


def harmonicos(ciclo, kmax=3):
    """Fração da variância do ciclo explicada pelos harmônicos 1..kmax e o 1º harmônico."""
    c = ciclo - ciclo.mean()
    F = np.fft.rfft(c)
    var_tot = np.mean(c ** 2)
    amp = 2 * np.abs(F) / NP
    frac = {k: (amp[k] ** 2 / 2) / var_tot for k in range(1, kmax + 1)}
    p = np.arange(NP)
    h1 = amp[1] * np.cos(2 * np.pi * p / NP + np.angle(F[1]))
    return frac, h1


def indice_walsh_lawler(df):
    """SI = (1/R) * sum |x_m - R/12| sobre a climatologia mensal (Walsh & Lawler, 1981)."""
    dfc = df[df["ano"].isin(anos_completos(df))]
    mensal = dfc.groupby([dfc["ano"], dfc["data"].dt.month])["chuva"].sum()
    clim = mensal.groupby(level=1).mean()
    R = clim.sum()
    return float(np.abs(clim - R / 12).sum() / R), clim


def classe_walsh_lawler(si):
    if si < 0.20:
        return "chuva muito bem distribuída no ano"
    if si < 0.40:
        return "chuva distribuída, com estação mais chuvosa definida"
    if si < 0.60:
        return "moderadamente sazonal, com estação seca curta"
    if si < 0.80:
        return "sazonal"
    if si < 1.00:
        return "marcadamente sazonal, com estação seca longa"
    if si < 1.20:
        return "maior parte da chuva em 3 meses ou menos"
    return "extremamente sazonal"


# ----------------------------------------------------------------------------
# Detecção ano a ano
# ----------------------------------------------------------------------------
def suavizar_121(x, n):
    """Filtro 1-2-1 com contorno de 'mínima rugosidade' (Mann, 2004): espelha
    a série nos eixos x e y nas duas pontas."""
    pad = max(2, n + 1)
    esq = 2 * x[0] - x[1:pad + 1][::-1]
    dir_ = 2 * x[-1] - x[-pad - 1:-1][::-1]
    y = np.concatenate([esq, x, dir_])
    for _ in range(n):
        y[1:-1] = 0.25 * y[:-2] + 0.5 * y[1:-1] + 0.25 * y[2:]
    return y[pad:-pad]


def _lm01(S):
    """Índice do mínimo de S; None se cair na borda (método não define)."""
    i = int(np.argmin(S))
    if i == 0 or i >= len(S) - 1:
        return None
    return i


def _b017(S):
    """Primeira troca de sinal (- para +) da derivada de S suavizada que persiste."""
    Ss = suavizar_121(S, N_PASSES)
    d = np.diff(Ss)
    for i in range(1, len(d) - PERSIST + 1):
        if d[i - 1] < 0 and np.all(d[i:i + PERSIST] > 0):
            return i
    return None


def detectar(df, t0):
    """Para cada janela [t0 do ano y, t0 do ano y+1): início, fim e totais.

    Offsets em pentadas desde t0. 'off_ini' = 1ª pentada chuvosa;
    'off_fim' = última pentada chuvosa.
    """
    dfc = df[df["ano"].isin(anos_completos(df))]
    pbar = dfc["chuva"].sum() / dfc["n_dias"].sum()
    anom = (df["chuva"] - pbar * df["n_dias"]).to_numpy()
    idx_t0 = df.index[df["pentada"] == t0].to_numpy()
    janelas = [(a, b) for a, b in zip(idx_t0[:-1], idx_t0[1:]) if b - a == NP]

    res = []
    for a, b in janelas:
        x = anom[a:b]
        S_f = np.cumsum(x)            # para frente, a partir de t0
        S_b = np.cumsum(x[::-1])      # para trás, a partir do t0 seguinte
        res.append({"a": a, "b": b, "S_f": S_f, "S_b": S_b,
                    "on": _lm01(S_f), "fim_b": _lm01(S_b),
                    "metodo_on": "LM01", "metodo_fim": "LM01"})

    def offsets(chave):
        return np.array([r[chave] if r[chave] is not None else np.nan for r in res], float)

    for chave, Skey, met in (("on", "S_f", "metodo_on"), ("fim_b", "S_b", "metodo_fim")):
        # Passo 2: borda ou fora de 1,5*IQR -> recalcula pela derivada (B017)
        v = offsets(chave)
        if np.isfinite(v).sum() >= 4:
            q1, q3 = np.nanpercentile(v, [25, 75])
            lo, hi = q1 - IQR_K1 * (q3 - q1), q3 + IQR_K1 * (q3 - q1)
            for r, val in zip(res, v):
                if np.isnan(val) or val < lo or val > hi:
                    r[chave] = _b017(r[Skey])
                    r[met] = "B017"
        # Passo 3: fora de 3*IQR -> sem data
        v = offsets(chave)
        if np.isfinite(v).sum() >= 4:
            q1, q3 = np.nanpercentile(v, [25, 75])
            lo, hi = q1 - IQR_K2 * (q3 - q1), q3 + IQR_K2 * (q3 - q1)
            for r, val in zip(res, v):
                if not np.isnan(val) and (val < lo or val > hi):
                    r[chave] = None
                    r[met] = "falhou"
        for r in res:
            if r[chave] is None:
                r[met] = "falhou"

    datas = df["data"].to_numpy()
    nd = df["n_dias"].to_numpy()
    chuva = df["chuva"].to_numpy()
    linhas = []
    for r in res:
        a, b = r["a"], r["b"]
        ini = a + r["on"] + 1 if r["on"] is not None else None        # 1ª pentada chuvosa
        fim = b - 2 - r["fim_b"] if r["fim_b"] is not None else None  # última pentada chuvosa
        ok = ini is not None and fim is not None and fim >= ini
        lin = {
            "ano": pd.Timestamp(datas[a]).year,
            "temporada": f"{pd.Timestamp(datas[a]).year}/{pd.Timestamp(datas[b]).year % 100:02d}",
            "inicio": pd.Timestamp(datas[ini]) if ini is not None else pd.NaT,
            "fim": (pd.Timestamp(datas[fim]) + pd.Timedelta(days=int(nd[fim]) - 1))
                   if fim is not None else pd.NaT,
            "off_ini": (ini - a) if ini is not None else np.nan,
            "off_fim": (fim - a) if fim is not None else np.nan,
            "metodo_ini": r["metodo_on"], "metodo_fim": r["metodo_fim"],
            "valido": ok,
            "chuva_janela": float(chuva[a:b].sum()),
            "dur_chuvosa": np.nan, "chuva_chuvosa": np.nan,
            "dur_seca": np.nan, "chuva_seca": np.nan, "perc_chuvosa": np.nan,
        }
        if ok:
            lin["dur_chuvosa"] = int(nd[ini:fim + 1].sum())
            lin["chuva_chuvosa"] = float(chuva[ini:fim + 1].sum())
            lin["dur_seca"] = int(nd[a:b].sum()) - lin["dur_chuvosa"]
            lin["chuva_seca"] = lin["chuva_janela"] - lin["chuva_chuvosa"]
            lin["perc_chuvosa"] = 100 * lin["chuva_chuvosa"] / lin["chuva_janela"]
        linhas.append(lin)
    return pd.DataFrame(linhas)


# ----------------------------------------------------------------------------
# Estatísticas e diagnóstico
# ----------------------------------------------------------------------------
def offset_para_data(t0, off):
    """Data (ano fictício não bissexto) do início da pentada t0+off; aceita
    offsets fracionários (interpola dentro da pentada)."""
    p = (t0 + off) % NP
    pi = int(np.floor(p))
    frac = p - pi
    mes = pi // 6 + 1
    pm = pi % 6
    dur = (calendar.monthrange(2001, mes)[1] - 25) if pm == 5 else 5
    dia = pm * 5 + 1 + frac * dur
    return dt.date(2001, mes, 1) + dt.timedelta(days=float(dia) - 1)


def _rotular_temporadas(anos, t0, off_ini_med, off_fim_med):
    """Rótulo pelo ano do início (convenção do RADS): '1981/82' se a estação
    mediana atravessa o ano, '1982' se cabe num ano só."""
    p_ini = (t0 + off_ini_med) % NP
    p_fim = (t0 + off_fim_med) % NP
    cruza = p_fim < p_ini
    a0 = anos["ano"] + int((t0 + off_ini_med) >= NP)  # ano em que cai o início
    anos = anos.copy()
    anos["ano"] = a0
    anos["temporada"] = [f"{a}/{(a + 1) % 100:02d}" if cruza else f"{a}" for a in a0]
    return anos


def resumir(df_pent):
    """Diagnóstico + estatísticas. Retorna (resumo: dict, temporadas: DataFrame|None)."""
    df = preparar_serie(df_pent)
    ciclo = ciclo_anual(df)
    frac, h1 = harmonicos(ciclo)
    t0 = int(np.argmin(h1))
    si, clim_mensal = indice_walsh_lawler(df)

    out = {
        "chuva_anual": float(clim_mensal.sum()), "SI": si,
        "classe_SI": classe_walsh_lawler(si),
        "H1": frac[1], "H2": frac[2], "H3": frac[3],
        "t0_idx": t0, "ciclo": ciclo,
        "anos_ciclo": (min(anos_completos(df)), max(anos_completos(df))),
    }

    # Sazonalidade antes da multimodalidade: sem ciclo anual, os harmônicos são
    # ruído e o teste H2/H3 >= H1 não tem sentido.
    if si < SI_MIN:
        out["diagnostico"] = "sem_estacao"
        out["motivo"] = (f"a chuva é bem distribuída ao longo do ano (índice de "
                         f"sazonalidade de Walsh & Lawler = {br(si, 2)}, abaixo de "
                         f"{br(SI_MIN, 2)})")
        return out, None
    if frac[2] >= frac[1] or frac[3] >= frac[1]:
        out["diagnostico"] = "multimodal"
        out["motivo"] = (f"o ciclo anual tem mais de um pico (variância explicada: "
                         f"1º harmônico {br(100 * frac[1])}%, 2º {br(100 * frac[2])}%, "
                         f"3º {br(100 * frac[3])}%)")
        return out, None

    anos = detectar(df, t0)
    n = len(anos)
    val = anos[anos["valido"]]
    falha = 1 - len(val) / n if n else 1.0
    out.update({"n_temporadas": n, "n_validas": len(val), "falha": falha})
    if falha > MAX_FALHA or len(val) < 10:
        out["diagnostico"] = "sem_estacao"
        out["motivo"] = (f"o método não identifica início e fim em {br(100 * falha)}% "
                         "das temporadas")
        return out, anos

    for nome, col, extra in (("inicio", "off_ini", 0), ("fim", "off_fim", 1)):
        # 'fim' marca o fim da última pentada chuvosa = início da seguinte - 1 dia
        q = dict(zip((10, 25, 50, 75, 80, 90),
                     np.percentile(val[col], [10, 25, 50, 75, 80, 90])))
        for k, o in q.items():
            d = offset_para_data(t0, o + extra)
            if extra:
                d -= dt.timedelta(days=1)
            out[f"{nome}_p{k}"] = d
            out[f"{nome}_off_p{k}"] = o + extra       # fronteira em pentadas desde t0
        out[f"{nome}_mediana"] = out[f"{nome}_p50"]
        out[f"{nome}_iqr_dias"] = (q[75] - q[25]) * DIAS_POR_PENTADA
    for col in ("dur_chuvosa", "dur_seca", "chuva_chuvosa", "chuva_seca", "perc_chuvosa"):
        out[f"{col}_mediana"] = float(val[col].median())
        out[f"{col}_p25"] = float(val[col].quantile(.25))
        out[f"{col}_p75"] = float(val[col].quantile(.75))
    out["n_b017"] = int(((anos["metodo_ini"] == "B017") | (anos["metodo_fim"] == "B017")).sum())

    anos = _rotular_temporadas(anos, t0, float(val["off_ini"].median()),
                               float(val["off_fim"].median()))
    out["periodo"] = f"{anos['temporada'].iloc[0]} a {anos['temporada'].iloc[-1]}"

    ressalvas = []
    if si < SI_RESSALVA:
        ressalvas.append(f"sazonalidade moderada (índice de Walsh & Lawler = {br(si, 2)}): "
                         "a estação seca também recebe chuva relevante")
    if frac[2] >= H2_RESSALVA * frac[1]:
        ressalvas.append(f"tendência a dois picos de chuva (2º harmônico = "
                         f"{br(100 * frac[2] / frac[1])}% do 1º)")
    if out["inicio_iqr_dias"] > IQR_RESSALVA or out["fim_iqr_dias"] > IQR_RESSALVA:
        ressalvas.append(f"datas muito variáveis entre os anos (faixa interquartil acima "
                         f"de {IQR_RESSALVA} dias)")
    out["diagnostico"] = "ambiguo" if ressalvas else "definida"
    out["motivo"] = "; ".join(ressalvas)
    return out, anos


# ----------------------------------------------------------------------------
# Tendência: Mann-Kendall (com correção de empates) + inclinação de Sen
# ----------------------------------------------------------------------------
def mann_kendall(t, x):
    """Teste de Mann-Kendall bicaudal e inclinação de Sen (unidade de x por unidade de t).

    A correção de empates na variância importa aqui: datas em pentadas repetem
    muito valor.
    """
    t = np.asarray(t, float)
    x = np.asarray(x, float)
    ok = np.isfinite(t) & np.isfinite(x)
    t, x = t[ok], x[ok]
    n = len(x)
    if n < 10:
        return None
    i, j = np.triu_indices(n, k=1)
    s = float(np.sign(x[j] - x[i]).sum())
    _, cont = np.unique(x, return_counts=True)
    var = (n * (n - 1) * (2 * n + 5) - np.sum(cont * (cont - 1) * (2 * cont + 5))) / 18.0
    z = 0.0 if s == 0 or var <= 0 else (s - np.sign(s)) / math.sqrt(var)
    p = math.erfc(abs(z) / math.sqrt(2))
    dt_ = t[j] - t[i]
    m = dt_ != 0
    sen = float(np.median((x[j] - x[i])[m] / dt_[m]))
    return {"n": n, "S": s, "Z": z, "p": p, "tau": s / (n * (n - 1) / 2), "sen": sen}


VARIAVEIS_TENDENCIA = [
    # coluna, rótulo, unidade da inclinação, fator de conversão da coluna
    ("off_ini", "Início da estação chuvosa", "dias/década", DIAS_POR_PENTADA),
    ("off_fim", "Fim da estação chuvosa", "dias/década", DIAS_POR_PENTADA),
    ("dur_chuvosa", "Duração da estação chuvosa", "dias/década", 1.0),
    ("chuva_chuvosa", "Precipitação na estação chuvosa", "mm/década", 1.0),
    ("chuva_seca", "Precipitação na estação seca", "mm/década", 1.0),
    ("chuva_janela", "Precipitação total da temporada", "mm/década", 1.0),
]


def tendencias(anos):
    """Mann-Kendall + Sen das variáveis da estação. Só temporadas válidas, exceto
    a chuva total da temporada, que existe em todas."""
    if anos is None or anos.empty:
        return pd.DataFrame()
    linhas = []
    for col, rotulo, unid, fator in VARIAVEIS_TENDENCIA:
        m = anos["valido"] if col != "chuva_janela" else pd.Series(True, index=anos.index)
        r = mann_kendall(anos.loc[m, "ano"], anos.loc[m, col] * fator)
        if r is None:
            continue
        sig = r["p"] < ALFA
        sentido = ""
        if sig:
            if col == "off_ini":
                sentido = "início mais tardio" if r["sen"] > 0 else "início mais cedo"
            elif col == "off_fim":
                sentido = "fim mais tardio" if r["sen"] > 0 else "fim mais cedo"
            else:
                sentido = "aumento" if r["sen"] > 0 else "redução"
        linhas.append({"variavel": rotulo, "n": r["n"], "tau": r["tau"], "Z": r["Z"],
                       "p": r["p"], "sen_decada": r["sen"] * 10, "unidade": unid,
                       "significativa": sig, "sentido": sentido})
    return pd.DataFrame(linhas)


# ----------------------------------------------------------------------------
# Texto do laudo e referências (ABNT NBR 6023:2018)
# ----------------------------------------------------------------------------
CITACAO_METODO = ("(LIEBMANN; MARENGO, 2001; LIEBMANN et al., 2007), com as adaptações "
                  "de Bombardi, Kinter III e Frauenfeld (2019)")

REFERENCIAS_ABNT = [
    "BOMBARDI, R. J.; KINTER III, J. L.; FRAUENFELD, O. W. A global gridded dataset of the "
    "characteristics of the rainy and dry seasons. **Bulletin of the American Meteorological "
    "Society**, Boston, v. 100, n. 7, p. 1315-1328, jul. 2019. DOI: "
    "https://doi.org/10.1175/BAMS-D-18-0177.1.",
    "LIEBMANN, B.; CAMARGO, S. J.; SETH, A.; MARENGO, J. A.; CARVALHO, L. M. V.; ALLURED, D.; "
    "FU, R.; VERA, C. S. Onset and end of the rainy season in South America in observations "
    "and the ECHAM 4.5 atmospheric general circulation model. **Journal of Climate**, Boston, "
    "v. 20, n. 10, p. 2037-2050, maio 2007. DOI: https://doi.org/10.1175/JCLI4122.1.",
    "LIEBMANN, B.; MARENGO, J. A. Interannual variability of the rainy season and rainfall in "
    "the Brazilian Amazon basin. **Journal of Climate**, Boston, v. 14, n. 22, p. 4308-4318, "
    "nov. 2001. DOI: https://doi.org/10.1175/1520-0442(2001)014<4308:IVOTRS>2.0.CO;2.",
]


def _sinal(v, casas=1):
    return ("+" if v > 0 else "−" if v < 0 else "") + br(abs(v), casas)


def texto_laudo(area, r, tdf):
    """Parágrafo da estação chuvosa para o laudo; None se não deve ir ao laudo
    (só estação 'definida' entra)."""
    if r.get("diagnostico") != "definida":
        return None
    txt = (
        f"A estação chuvosa em {area} tem início mediano em {data_ext(r['inicio_mediana'])} "
        f"(em metade dos anos, entre {data_ext(r['inicio_p25'])} e {data_ext(r['inicio_p75'])}) "
        f"e término mediano em {data_ext(r['fim_mediana'])} (entre {data_ext(r['fim_p25'])} "
        f"e {data_ext(r['fim_p75'])}), com duração mediana de {br(r['dur_chuvosa_mediana'])} "
        f"dias e cerca de {br(r['chuva_chuvosa_mediana'])} mm acumulados, o que corresponde a "
        f"{br(r['perc_chuvosa_mediana'])}% da precipitação da temporada. Em 80% dos anos, a "
        f"estação chuvosa já havia se iniciado até {data_ext(r['inicio_p80'])}. "
        f"A estação seca dura em mediana {br(r['dur_seca_mediana'])} dias, com cerca de "
        f"{br(r['chuva_seca_mediana'])} mm. "
    )
    if tdf is not None and not tdf.empty:
        sig = tdf[tdf["significativa"]]
        if sig.empty:
            txt += ("Não foram identificadas tendências estatisticamente significativas "
                    "(teste de Mann-Kendall, α = 5%) no início, no fim, na duração ou na "
                    "precipitação da estação chuvosa no período analisado. ")
        else:
            partes = [f"{l['variavel'].lower()} ({_sinal(l['sen_decada'])} {l['unidade']}; "
                      f"p = {br(l['p'], 3)})" for _, l in sig.iterrows()]
            txt += ("O teste de Mann-Kendall (α = 5%), com inclinação de Sen, indicou "
                    "tendência significativa em: " + "; ".join(partes) + ". ")
    txt += (f"As datas foram determinadas a partir de pentadas de precipitação do CHIRPS "
            f"(temporadas {r['periodo']}), pelo método da anomalia acumulada de precipitação "
            f"{CITACAO_METODO}.")
    return txt
