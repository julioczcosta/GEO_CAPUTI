import streamlit as st
import ee
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import plotly.express as px
import io
import utils
import ui
import estacao_chuvosa as ec

# ==========================================
# 0. CONFIGURAÇÕES E UTILITÁRIOS
# ==========================================

MESES_PT = {
    1: "Jan", 2: "Fev", 3: "Mar", 4: "Abr", 5: "Mai", 6: "Jun",
    7: "Jul", 8: "Ago", 9: "Set", 10: "Out", 11: "Nov", 12: "Dez"
}

PERIODO_CLIMATOLOGIA = "1981-2025"


def to_excel_horizontal(df, index_col="Mês"):
    output = io.BytesIO()

    if "Mês_Num" in df.columns:
        df = df.drop(columns=["Mês_Num"])

    df_t = df.set_index(index_col).T

    with pd.ExcelWriter(output, engine="xlsxwriter") as writer:
        df_t.to_excel(writer, sheet_name="Dados")
        worksheet = writer.sheets["Dados"]
        worksheet.set_column(0, 12, 15)

    return output.getvalue()


def formatar_decimal_br(valor, casas=1):
    """Formata número decimal no padrão brasileiro."""
    try:
        return f"{float(valor):.{casas}f}".replace(".", ",")
    except Exception:
        return "--"


def formatar_inteiro_br(valor):
    """Formata número inteiro no padrão brasileiro."""
    try:
        return f"{float(valor):,.0f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return "--"


# ==========================================
# 1. FUNÇÕES DE DADOS CLIMÁTICOS
# ==========================================


def get_worldclim_data(geometry_gee):
    """Calcula climatologia mensal de temperatura com ERA5/ECMWF."""
    try:
        geo_simple = geometry_gee.simplify(maxError=100)

        dataset = (
            ee.ImageCollection("ECMWF/ERA5/MONTHLY")
            .filterDate("1981-01-01", "2025-12-31")
            .select([
                "mean_2m_air_temperature",
                "maximum_2m_air_temperature",
                "minimum_2m_air_temperature"
            ])
        )

        def calc_monthly_temp(m):
            m = ee.Number(m)
            mean_month = dataset.filter(ee.Filter.calendarRange(m, m, "month")).mean()

            stats = mean_month.reduceRegion(
                reducer=ee.Reducer.mean(),
                geometry=geo_simple,
                scale=11000,
                maxPixels=1e13,
                bestEffort=True,
                tileScale=16
            )

            return ee.Feature(None, {
                "month": m,
                "avg": ee.Number(stats.get("mean_2m_air_temperature")).subtract(273.15),
                "max": ee.Number(stats.get("maximum_2m_air_temperature")).subtract(273.15),
                "min": ee.Number(stats.get("minimum_2m_air_temperature")).subtract(273.15)
            })

        months = ee.List.sequence(1, 12)
        features = ee.FeatureCollection(months.map(calc_monthly_temp)).getInfo()["features"]

        data = []
        for f in features:
            p = f["properties"]
            m_num = int(p["month"])

            if p.get("avg") is not None:
                data.append({
                    "Mês_Num": m_num,
                    "Mês": MESES_PT[m_num],
                    "Média (°C)": round(float(p["avg"]), 2),
                    "Mínima (°C)": round(float(p["min"]), 2),
                    "Máxima (°C)": round(float(p["max"]), 2)
                })

        return pd.DataFrame(data).sort_values("Mês_Num")

    except Exception as e:
        st.session_state["erro_clima_temp"] = str(e)
        return pd.DataFrame()


@st.cache_data(show_spinner=False, ttl=7 * 24 * 3600)
def _chirps_pentadas_cached(_geometry_gee, cache_key):
    """Série de pentadas CHIRPS (média da área), de 1981 até a última disponível.

    Uma só chamada ao GEE: empilha as ~3.300 pentadas como bandas e faz um único
    reduceRegion. Falha levanta exceção, e o st.cache_data não guarda exceções
    (falha transitória não fica presa no cache).
    """
    geo_simple = _geometry_gee.simplify(maxError=100)
    colecao = (
        ee.ImageCollection("UCSB-CHG/CHIRPS/PENTAD")
        .filterDate("1981-01-01", "2100-01-01")
        .select("precipitation")
    )
    vals = colecao.toBands().reduceRegion(
        reducer=ee.Reducer.mean(),
        geometry=geo_simple,
        scale=5500,
        maxPixels=1e13,
        bestEffort=True,
        tileScale=16
    ).getInfo() or {}

    linhas = [
        {"data": pd.to_datetime(k.split("_")[0], format="%Y%m%d"), "chuva": float(v)}
        for k, v in vals.items() if v is not None
    ]
    if len(linhas) < 72 * 30:
        raise RuntimeError(f"série CHIRPS incompleta ({len(linhas)} pentadas)")
    return pd.DataFrame(linhas).sort_values("data").reset_index(drop=True)


def get_chirps_pentadas(geometry_gee, cache_key):
    """Série de pentadas CHIRPS da área; DataFrame vazio em caso de erro."""
    try:
        return _chirps_pentadas_cached(geometry_gee, cache_key)
    except Exception as e:
        st.session_state["erro_clima_rain"] = str(e)
        return pd.DataFrame()


def pentadas_para_mensal(df_pent):
    """Climatologia mensal de precipitação (mm) a partir das pentadas: média, nos
    anos completos do período climatológico, do total de cada mês."""
    ano_fim = int(PERIODO_CLIMATOLOGIA[-4:])
    df = ec.preparar_serie(df_pent)
    completos = [a for a in ec.anos_completos(df) if a <= ano_fim]
    dfc = df[df["ano"].isin(completos)]
    mensal = dfc.groupby([dfc["ano"], dfc["data"].dt.month])["chuva"].sum()
    clim = mensal.groupby(level=1).mean()
    return pd.DataFrame({
        "Mês_Num": clim.index.astype(int),
        "Mês": [MESES_PT[int(m)] for m in clim.index],
        "Chuva (mm)": clim.round(2).to_numpy(),
    }).sort_values("Mês_Num")


# ==========================================
# 2. TEXTO AUTOMÁTICO PARA LAUDO
# ==========================================


def gerar_resumo_climatologico(area_label, sigla, desc, df_temp, df_rain):
    """Gera parágrafo técnico no padrão de laudo."""
    if df_temp is None or df_temp.empty or df_rain is None or df_rain.empty:
        return (
            "Gere a climatologia completa para visualizar o resumo climatológico "
            "no padrão de laudo técnico."
        )

    med = df_temp["Média (°C)"].mean()
    mini = df_temp["Mínima (°C)"].mean()
    maxi = df_temp["Máxima (°C)"].mean()
    total_anual = df_rain["Chuva (mm)"].sum()

    med_txt = formatar_decimal_br(med, 1)
    mini_txt = formatar_decimal_br(mini, 1)
    maxi_txt = formatar_decimal_br(maxi, 1)
    total_txt = formatar_inteiro_br(total_anual)

    sigla_txt = sigla if sigla else "N/A"
    desc_txt = desc if desc else "sem descrição disponível"

    return (
        f"O clima da região de {area_label} é classificado como {sigla_txt} — {desc_txt}, "
        f"segundo a classificação climática de Köppen-Geiger. "
        f"A temperatura média anual estimada é de {med_txt} °C, "
        f"com média das mínimas de {mini_txt} °C e média das máximas de {maxi_txt} °C. "
        f"A pluviosidade média anual é de aproximadamente {total_txt} mm. "
        f"Os dados de temperatura foram obtidos da base ERA5/ECMWF, "
        f"enquanto os dados de precipitação foram extraídos da base CHIRPS."
    )


# ==========================================
# 3. GRÁFICOS
# ==========================================


def plotar_temperatura(df):
    fig = go.Figure()

    fig.add_trace(go.Scatter(
        x=df["Mês"],
        y=df["Máxima (°C)"],
        mode="lines",
        line=dict(width=0),
        showlegend=False,
        hoverinfo="skip"
    ))

    fig.add_trace(go.Scatter(
        x=df["Mês"],
        y=df["Mínima (°C)"],
        mode="lines",
        line=dict(width=0),
        fill="tonexty",
        fillcolor="rgba(230, 126, 34, 0.2)",
        showlegend=False,
        hoverinfo="skip"
    ))

    fig.add_trace(go.Scatter(
        x=df["Mês"],
        y=df["Máxima (°C)"],
        mode="lines+markers",
        name="Máxima",
        line=dict(color="#e74c3c", width=1, dash="dot"),
        hovertemplate="%{y:.2f} °C"
    ))

    fig.add_trace(go.Scatter(
        x=df["Mês"],
        y=df["Mínima (°C)"],
        mode="lines+markers",
        name="Mínima",
        line=dict(color="#3498db", width=1, dash="dot"),
        hovertemplate="%{y:.2f} °C"
    ))

    fig.add_trace(go.Scatter(
        x=df["Mês"],
        y=df["Média (°C)"],
        mode="lines+markers",
        name="Média",
        line=dict(color="#e67e22", width=3),
        hovertemplate="%{y:.2f} °C"
    ))

    fig.update_layout(
        height=355,
        margin=dict(l=20, r=20, t=20, b=20),
        yaxis_title="Temperatura (°C)",
        hovermode="x unified",
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.02,
            xanchor="right",
            x=1
        )
    )

    return fig


def plotar_precipitacao(df):
    fig = px.bar(
        df,
        x="Mês",
        y="Chuva (mm)",
        text_auto=".2f",
        color="Chuva (mm)",
        color_continuous_scale="Blues"
    )

    fig.update_traces(
        textangle=0,
        textposition="outside",
        cliponaxis=False
    )

    fig.update_layout(
        height=355,
        margin=dict(l=20, r=20, t=20, b=20),
        yaxis_title="Precipitação (mm)",
        coloraxis_showscale=False
    )

    return fig


# ==========================================
# 3b. ESTAÇÃO CHUVOSA E SECA
# ==========================================

COR_INICIO = ui.VERDE
COR_FIM = "#c0392b"
COR_CHUVA = "#3498db"


def _eixo_meses(t0):
    """Marcas do eixo x (pentadas desde t0) no início de cada mês."""
    vals, textos = [], []
    for m in range(1, 13):
        vals.append(((m - 1) * 6 - t0) % ec.NP - 0.5)
        textos.append(MESES_PT[m])
    return dict(tickmode="array", tickvals=vals, ticktext=textos, range=[-0.5, ec.NP - 0.5])


def _marcar_datas(fig, r):
    """Faixa interquartil e mediana do início (verde) e do fim (vermelho)."""
    if "inicio_off_p50" not in r:
        return
    for nome, cor, rotulo in (("inicio", COR_INICIO, "início"), ("fim", COR_FIM, "fim")):
        fig.add_vrect(x0=r[f"{nome}_off_p25"] - 0.5, x1=r[f"{nome}_off_p75"] - 0.5,
                      fillcolor=cor, opacity=0.15, line_width=0)
        fig.add_vline(x=r[f"{nome}_off_p50"] - 0.5, line_color=cor, line_width=2,
                      annotation_text=rotulo, annotation_position="top",
                      annotation_font_color=cor)


def plotar_ciclo_pentadas(r):
    """Ciclo anual médio em pentadas, começando no meio da estação seca (t0)."""
    t0, ciclo = r["t0_idx"], r["ciclo"]
    x = list(range(ec.NP))
    y = [float(ciclo[(t0 + i) % ec.NP]) for i in x]
    hover = [f"{ec.data_curta(ec.offset_para_data(t0, i))}: {ec.br(v, 1)} mm/dia"
             for i, v in zip(x, y)]

    fig = go.Figure(go.Bar(
        x=x, y=y, marker_color=COR_CHUVA, customdata=hover,
        hovertemplate="%{customdata}<extra></extra>"
    ))
    fig.add_hline(y=float(np.mean(ciclo)), line_dash="dash", line_color=ui.CHUMBO,
                  annotation_text="média anual", annotation_position="top left")
    _marcar_datas(fig, r)
    fig.update_layout(
        height=380, margin=dict(l=20, r=20, t=30, b=20), bargap=0.1,
        yaxis_title="Precipitação (mm/dia)", xaxis=_eixo_meses(t0), showlegend=False
    )
    return fig


def plotar_temporadas(r, anos):
    """Uma barra por temporada, do início ao fim da estação chuvosa."""
    t0 = r["t0_idx"]
    ok = anos[anos["valido"]]
    fig = go.Figure(go.Bar(
        y=ok["temporada"], x=ok["off_fim"] + 1 - ok["off_ini"], base=ok["off_ini"] - 0.5,
        orientation="h", marker_color=COR_CHUVA,
        customdata=np.stack([
            ok["inicio"].dt.strftime("%d/%m/%Y"),
            ok["fim"].dt.strftime("%d/%m/%Y"),
            ok["dur_chuvosa"].astype(int).astype(str),
            ok["chuva_chuvosa"].map(lambda v: ec.br(v)),
        ], axis=-1),
        hovertemplate=("<b>%{y}</b><br>Início: %{customdata[0]}<br>Fim: %{customdata[1]}"
                       "<br>Duração: %{customdata[2]} dias<br>Precipitação: %{customdata[3]} mm"
                       "<extra></extra>")
    ))
    falhas = anos[~anos["valido"]]
    if not falhas.empty:
        fig.add_trace(go.Scatter(
            y=falhas["temporada"], x=[0] * len(falhas), mode="markers",
            marker=dict(symbol="x", color="gray", size=8),
            hovertemplate="<b>%{y}</b><br>início/fim não identificado<extra></extra>"
        ))
    _marcar_datas(fig, r)
    ordem = list(anos["temporada"])
    fig.update_layout(
        height=380, margin=dict(l=20, r=20, t=30, b=20), bargap=0.25, showlegend=False,
        xaxis=_eixo_meses(t0),
        yaxis=dict(categoryorder="array", categoryarray=ordem,
                   tickmode="array", tickvals=ordem[::5], tickfont=dict(size=10))
    )
    return fig


def _ref_markdown(ref):
    """Referência ABNT com o DOI como link explícito. O DOI do Liebmann & Marengo
    tem '<...>', que o markdown leria como tag HTML: escapa no texto e codifica
    no endereço."""
    prefixo = "DOI: "
    if prefixo not in ref:
        return ref
    antes, url = ref.split(prefixo, 1)
    url = url.rstrip(".")
    texto = url.replace("<", "\\<").replace(">", "\\>")
    href = url.replace("<", "%3C").replace(">", "%3E")
    return f"{antes}{prefixo}[{texto}]({href})."


def _tabela_tendencias(tdf):
    linhas = []
    for _, l in tdf.iterrows():
        resultado = (f"Significativa: {l['sentido']}" if l["significativa"]
                     else "Não significativa")
        linhas.append({
            "Variável": l["variavel"],
            "Tendência (Sen)": f"{'+' if l['sen_decada'] > 0 else ''}{ec.br(l['sen_decada'], 1)} {l['unidade']}",
            "p-valor": ec.br(l["p"], 3),
            "Resultado (α = 5%)": resultado,
        })
    return pd.DataFrame(linhas)


def excel_estacao(r, anos, tdf, df_pent):
    """Excel com resumo, temporadas, tendências, pentadas e referências."""
    def d(k):
        return ec.data_curta(r[k]) if k in r else "--"

    resumo = [
        ("Diagnóstico", r["diagnostico"]),
        ("Ressalvas", r.get("motivo") or "—"),
        ("Índice de sazonalidade (Walsh & Lawler)", round(r["SI"], 2)),
        ("Classe de sazonalidade", r["classe_SI"]),
        ("Variância explicada 1º/2º/3º harmônico (%)",
         f"{100 * r['H1']:.0f} / {100 * r['H2']:.0f} / {100 * r['H3']:.0f}"),
        ("Temporadas", r.get("periodo", "--")),
        ("Temporadas válidas", f"{r.get('n_validas', '--')} de {r.get('n_temporadas', '--')}"),
        ("Início — mediana", d("inicio_mediana")),
        ("Início — 25% a 75% dos anos", f"{d('inicio_p25')} a {d('inicio_p75')}"),
        ("Início — até esta data em 80% dos anos", d("inicio_p80")),
        ("Fim — mediana", d("fim_mediana")),
        ("Fim — 25% a 75% dos anos", f"{d('fim_p25')} a {d('fim_p75')}"),
    ]
    for col, rot, un in (("dur_chuvosa", "Duração da estação chuvosa", "dias"),
                         ("dur_seca", "Duração da estação seca", "dias"),
                         ("chuva_chuvosa", "Precipitação na estação chuvosa", "mm"),
                         ("chuva_seca", "Precipitação na estação seca", "mm"),
                         ("perc_chuvosa", "Precipitação na estação chuvosa", "% da temporada")):
        if f"{col}_mediana" in r:
            resumo.append((f"{rot} — mediana ({un})", round(r[f"{col}_mediana"], 1)))
            resumo.append((f"{rot} — P25 a P75 ({un})",
                           f"{r[f'{col}_p25']:.0f} a {r[f'{col}_p75']:.0f}"))
    df_resumo = pd.DataFrame(resumo, columns=["Indicador", "Valor"])

    df_temp = anos.rename(columns={
        "temporada": "Temporada", "inicio": "Início", "fim": "Fim",
        "dur_chuvosa": "Duração da estação chuvosa (dias)", "chuva_chuvosa": "Precipitação na estação chuvosa (mm)",
        "dur_seca": "Duração da estação seca (dias)", "chuva_seca": "Precipitação na estação seca (mm)",
        "perc_chuvosa": "% da precipitação na estação chuvosa", "chuva_janela": "Precipitação da temporada (mm)",
        "metodo_ini": "Método início", "metodo_fim": "Método fim",
    })[["Temporada", "Início", "Fim", "Duração da estação chuvosa (dias)",
        "Precipitação na estação chuvosa (mm)", "Duração da estação seca (dias)",
        "Precipitação na estação seca (mm)", "% da precipitação na estação chuvosa",
        "Precipitação da temporada (mm)", "Método início", "Método fim"]].round(1)

    df_tend = tdf.rename(columns={
        "variavel": "Variável", "n": "N", "tau": "Tau de Kendall", "Z": "Z", "p": "p-valor",
        "sen_decada": "Sen (por década)", "unidade": "Unidade",
        "significativa": "Significativa (5%)", "sentido": "Sentido",
    }) if not tdf.empty else pd.DataFrame()

    df_p = df_pent.rename(columns={"data": "Início da pentada", "chuva": "Chuva (mm)"})
    df_refs = pd.DataFrame({"Referências (ABNT)": [x.replace("**", "") for x in ec.REFERENCIAS_ABNT]})

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="xlsxwriter", date_format="dd/mm/yyyy",
                        datetime_format="dd/mm/yyyy") as writer:
        df_resumo.to_excel(writer, sheet_name="Resumo", index=False)
        writer.sheets["Resumo"].set_column(0, 0, 48)
        writer.sheets["Resumo"].set_column(1, 1, 40)
        df_temp.to_excel(writer, sheet_name="Temporadas", index=False)
        writer.sheets["Temporadas"].set_column(0, 10, 22)
        if not df_tend.empty:
            df_tend.to_excel(writer, sheet_name="Tendências", index=False)
            writer.sheets["Tendências"].set_column(0, 0, 30)
        df_p.to_excel(writer, sheet_name="Pentadas", index=False)
        writer.sheets["Pentadas"].set_column(0, 1, 18)
        df_refs.to_excel(writer, sheet_name="Referências", index=False)
        writer.sheets["Referências"].set_column(0, 0, 150)
    return output.getvalue()


def render_estacao_chuvosa(df_pent, area_label, escopo_id):
    """Seção de estação chuvosa/seca. Retorna True quando as datas foram
    calculadas pelo método (estação definida ou ambígua), para listar as
    referências no fim da página. O texto da estação só aparece se 'definida'."""
    ui.secao("🌦️ Estação Chuvosa e Seca")

    try:
        r, anos = ec.resumir(df_pent)
    except Exception as e:
        ui.erro("Não foi possível calcular a estação chuvosa.", str(e))
        return None

    diag = r["diagnostico"]
    si_txt = (f"índice de sazonalidade de Walsh & Lawler = {ec.br(r['SI'], 2)} "
              f"({r['classe_SI']})")

    if diag == "definida":
        st.success(
            f"**Estação chuvosa bem definida**: identificada em {r['n_validas']} de "
            f"{r['n_temporadas']} temporadas ({r['periodo']}); {si_txt}.", icon="✅")
    elif diag == "ambiguo":
        st.warning(
            f"**Estação chuvosa com ressalvas**: {r['motivo']}. As datas aparecem abaixo "
            "para consulta, mas **não entram no texto do laudo**.", icon="⚠️")
    elif diag == "multimodal":
        st.warning(
            f"**Mais de uma estação chuvosa no ano**: {r['motivo']}. Um único início e "
            "fim não representa esse regime, por isso as datas não são reportadas.",
            icon="⚠️")
    else:
        st.warning(
            f"**Sem estação chuvosa detectável**: {r['motivo']}. As datas não são "
            "reportadas.", icon="⚠️")

    if diag not in ("definida", "ambiguo"):
        st.plotly_chart(plotar_ciclo_pentadas(r), use_container_width=True)
        st.caption(f"Ciclo anual médio de precipitação em pentadas — CHIRPS "
                   f"({r['anos_ciclo'][0]}–{r['anos_ciclo'][1]}) | {si_txt}.")
        return None

    tdf = ec.tendencias(anos)

    # Linha 1: datas | Linha 2: duração e precipitação (medianas)
    c1, c2, c3 = st.columns(3)
    c1.metric("Início da estação chuvosa (mediana)", ec.data_curta(r["inicio_mediana"]))
    c1.caption(f"50% dos anos: {ec.data_curta(r['inicio_p25'])} a "
               f"{ec.data_curta(r['inicio_p75'])}")
    c2.metric("Fim da estação chuvosa (mediana)", ec.data_curta(r["fim_mediana"]))
    c2.caption(f"50% dos anos: {ec.data_curta(r['fim_p25'])} a {ec.data_curta(r['fim_p75'])}")
    c3.metric("Início em 80% dos anos até", ec.data_curta(r["inicio_p80"]))
    c3.caption("Referência de risco para o plantio")

    c4, c5, c6 = st.columns(3)
    c4.metric("Duração da estação chuvosa", f"{ec.br(r['dur_chuvosa_mediana'])} dias")
    c4.caption(f"50% dos anos: {ec.br(r['dur_chuvosa_p25'])} a "
               f"{ec.br(r['dur_chuvosa_p75'])} dias")
    c5.metric("Precipitação na estação chuvosa", f"{ec.br(r['chuva_chuvosa_mediana'])} mm")
    c5.caption(f"{ec.br(r['perc_chuvosa_mediana'])}% da precipitação da temporada")
    c6.metric("Duração da estação seca", f"{ec.br(r['dur_seca_mediana'])} dias")
    c6.caption(f"Precipitação na estação seca: {ec.br(r['chuva_seca_mediana'])} mm")

    g1, g2 = st.columns(2, gap="medium")
    with g1:
        st.markdown("**Ciclo anual médio (pentadas)**")
        st.plotly_chart(plotar_ciclo_pentadas(r), use_container_width=True)
    with g2:
        st.markdown("**Estação chuvosa em cada temporada**")
        st.plotly_chart(plotar_temporadas(r, anos), use_container_width=True)
    st.caption("Faixas: 50% dos anos (entre os percentis 25 e 75); linhas: mediana. "
               "Temporadas marcadas com × não tiveram início ou fim identificado.")

    if not tdf.empty:
        st.markdown("**Tendências (teste de Mann-Kendall e inclinação de Sen)**")
        st.dataframe(_tabela_tendencias(tdf), hide_index=True, use_container_width=True)
        st.caption(
            "Mann-Kendall bicaudal com correção de empates. As datas têm resolução de "
            "pentada (5 dias), por isso a inclinação de Sen das datas tende a zero. "
            "Tendências do CHIRPS são indicativas: o número de estações usadas na "
            "estimativa varia ao longo do tempo.")

    st.download_button(
        label="📥 Baixar Estação Chuvosa (Excel)",
        data=excel_estacao(r, anos, tdf, df_pent),
        file_name="estacao_chuvosa_municipio.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"dl_estacao_{escopo_id}"
    )
    st.caption(
        "Método: anomalia acumulada de precipitação (Liebmann & Marengo, 2001; "
        "Liebmann et al., 2007) com as adaptações do RADS (Bombardi et al., 2019), "
        "aplicado às pentadas CHIRPS da média municipal.")

    texto = ec.texto_laudo(area_label, r, tdf)
    if texto:
        st.markdown("**Texto da estação chuvosa**")
        st.info(texto)

    return True


# ==========================================
# 4. RENDERIZAÇÃO DA PÁGINA
# ==========================================


def render_tab():
    geometry = st.session_state.get("current_geometry")
    source_name = st.session_state.get("source_name", "Desconhecido")

    if not geometry:
        ui.vazio()
        return

    ui.barra_imovel(nome=source_name)

    centroide = geometry.centroid(1).coordinates().getInfo()
    lon_dec, lat_dec = centroide[0], centroide[1]

    identificador_imovel = f"{source_name}_{lat_dec:.5f}_{lon_dec:.5f}"

    if st.session_state.get("last_clim_source") != identificador_imovel:
        chaves_para_deletar = [
            k for k in st.session_state.keys()
            if k.startswith("clim_") or k.startswith("erro_clima")
        ]

        for k in chaves_para_deletar:
            del st.session_state[k]

        st.session_state["last_clim_source"] = identificador_imovel

    # ----------------------------------------------------------
    # Classificação Köppen-Geiger
    # ----------------------------------------------------------
    sigla = "N/A"
    desc = "Sem descrição"

    dados_koppen = utils.get_koppen_class(lat_dec, lon_dec)
    if dados_koppen and "erro" not in dados_koppen:
        sigla = dados_koppen.get("Classificacao", "N/A")
        desc = dados_koppen.get("Descricao", "Sem descrição")
        st.success(
            f"**Classificação Climática (Köppen-Geiger):** {sigla} — {desc}",
            icon="🌡️"
        )

    # ----------------------------------------------------------
    # Área de análise: município (com seleção quando há vários)
    # ----------------------------------------------------------
    with st.spinner("Mapeando limites climáticos do município..."):
        dados_muns = utils.obter_municipios_interseccao(geometry, identificador_imovel)

    mun_validos = [m for m in dados_muns if "erro" not in m] if dados_muns else []

    target_geometry = None
    area_label = None
    cod_sel = None
    metodo = None

    if mun_validos:
        if len(mun_validos) >= 2:
            # Imóvel cruza mais de um município: deixa o usuário escolher a base
            # (mesma lógica da aba Contexto). Default = maior interseção.
            st.warning(
                f"O imóvel intercepta **{len(mun_validos)} municípios**. "
                "Selecione a base climatológica:"
            )
            nomes = [m["municipio"] for m in mun_validos]
            escolha = st.selectbox(
                "Município base para a climatologia:",
                nomes,
                key="clima_mun_escolha"
            )
            mun_sel = next(m for m in mun_validos if m["municipio"] == escolha)
            metodo = "seleção do usuário (MapBiomas municípios-2020)"
        else:
            mun_sel = mun_validos[0]
            metodo = "interseção do perímetro (MapBiomas municípios-2020)"

        cod_sel = mun_sel.get("cod_ibge")
        geojson_mun = mun_sel.get("geojson")
        if geojson_mun is not None:
            target_geometry = ee.Geometry(geojson_mun)
            area_label = mun_sel["municipio"]
        elif len(mun_validos) >= 2:
            st.info(
                f"Não foi possível carregar o limite de **{mun_sel['municipio']}**; "
                "usando o município de maior interseção como base."
            )

    # Fallback robusto: lista indisponível ou geometria do município não carregou.
    if target_geometry is None:
        mun_dados = utils.get_limites_municipio_clima(
            lon_dec,
            lat_dec,
            _geometry_gee=geometry,
            cache_id=identificador_imovel
        )

        if not mun_dados or "erro" in mun_dados:
            erro_real = mun_dados.get("erro", "sem retorno") if mun_dados else "sem retorno"
            st.error(
                "Não foi possível localizar o município para a análise climatológica. "
                "A tentativa foi feita por interseção do perímetro, centroide e WFS do IBGE. "
                "Verifique se o perímetro do imóvel foi carregado corretamente.\n\n"
                f"**Detalhe técnico:** `{erro_real}`"
            )
            return

        target_geometry = ee.Geometry(mun_dados["geojson"])
        area_label = f"{mun_dados['nome']} - {mun_dados['uf']}".strip(" -")
        cod_sel = mun_dados.get("cod_ibge") or "default"
        metodo = mun_dados.get("metodo")

    # A climatologia é guardada por município, para que trocar a seleção mostre
    # o dado correto (ou peça para gerar) em vez de um cache de outro município.
    escopo_id = f"mun_{cod_sel}"
    key_temp = f"clim_temp_{escopo_id}"
    key_rain = f"clim_rain_{escopo_id}"
    key_pent = f"clim_pent_{escopo_id}"

    st.info(f"Área de análise climatológica: **{area_label}**")
    if metodo:
        st.caption(f"Município localizado por: {metodo}")

    # ----------------------------------------------------------
    # Botão único de processamento
    # ----------------------------------------------------------
    col_btn, col_hint = st.columns([0.32, 0.68], vertical_alignment="center")

    with col_btn:
        gerar = st.button(
            "🚀 Gerar Climatologia",
            type="primary",
            use_container_width=True
        )

    with col_hint:
        st.caption(
            f"Processamento municipal com ERA5/ECMWF e CHIRPS | Série climatológica: {PERIODO_CLIMATOLOGIA}"
        )

    if gerar:
        st.session_state.pop(key_temp, None)
        st.session_state.pop(key_rain, None)
        st.session_state.pop(key_pent, None)
        st.session_state.pop("erro_clima_temp", None)
        st.session_state.pop("erro_clima_rain", None)

        with st.spinner("Processando temperatura e precipitação para o município..."):
            df_temp = get_worldclim_data(target_geometry)
            # Uma só série de pentadas alimenta o ciclo mensal e a estação chuvosa
            df_pent = get_chirps_pentadas(target_geometry, f"{escopo_id}|{area_label}")
            df_rain = pentadas_para_mensal(df_pent) if not df_pent.empty else pd.DataFrame()
            if not df_pent.empty:
                st.session_state[key_pent] = df_pent

            if not df_temp.empty:
                st.session_state[key_temp] = df_temp
            else:
                msg = st.session_state.get("erro_clima_temp", "Erro desconhecido.")
                st.error(f"Erro ao processar temperatura: {msg}")

            if not df_rain.empty:
                st.session_state[key_rain] = df_rain
            else:
                msg = st.session_state.get("erro_clima_rain", "Erro desconhecido.")
                st.error(f"Erro ao processar precipitação: {msg}")

        if key_temp in st.session_state or key_rain in st.session_state:
            st.rerun()

    st.write("")

    df_temp_resumo = st.session_state.get(key_temp)
    df_rain_resumo = st.session_state.get(key_rain)

    col_temp, col_rain = st.columns(2, gap="medium")

    # ----------------------------------------------------------
    # Coluna 1: temperatura
    # ----------------------------------------------------------
    with col_temp:
        with st.container(border=True, height=585):
            ui.secao("🌡️ Temperatura")
            st.markdown("**Médias históricas mensais — ERA5/ECMWF**")

            if df_temp_resumo is not None and not df_temp_resumo.empty:
                med = df_temp_resumo["Média (°C)"].mean()
                mini = df_temp_resumo["Mínima (°C)"].mean()
                maxi = df_temp_resumo["Máxima (°C)"].mean()

                c1, c2, c3 = st.columns(3)
                c1.metric("Média Anual", f"{formatar_decimal_br(med, 1)} °C")
                c2.metric("Mínima Média", f"{formatar_decimal_br(mini, 1)} °C")
                c3.metric("Máxima Média", f"{formatar_decimal_br(maxi, 1)} °C")

                fig_temp = plotar_temperatura(df_temp_resumo)
                st.plotly_chart(fig_temp, use_container_width=True)

                st.caption(f"Fonte: ERA5/ECMWF ({PERIODO_CLIMATOLOGIA}) | Escopo: Município")

                excel_temp = to_excel_horizontal(df_temp_resumo)
                st.download_button(
                    label="📥 Baixar Dados de Temperatura",
                    data=excel_temp,
                    file_name="temperatura_municipio.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                    key=f"dl_temp_{escopo_id}"
                )
            else:
                st.info("Clique em **Gerar Climatologia** para calcular a temperatura municipal.")

    # ----------------------------------------------------------
    # Coluna 2: precipitação
    # ----------------------------------------------------------
    with col_rain:
        with st.container(border=True, height=585):
            ui.secao("☔ Precipitação")
            st.markdown("**Médias históricas mensais — CHIRPS 0,05°**")

            if df_rain_resumo is not None and not df_rain_resumo.empty:
                total_anual = df_rain_resumo["Chuva (mm)"].sum()

                st.metric(
                    "Pluviosidade Média Anual",
                    f"{formatar_inteiro_br(total_anual)} mm"
                )

                fig_rain = plotar_precipitacao(df_rain_resumo)
                st.plotly_chart(fig_rain, use_container_width=True)

                st.caption(f"Fonte: CHIRPS ({PERIODO_CLIMATOLOGIA}) | Escopo: Município")

                excel_rain = to_excel_horizontal(df_rain_resumo)
                st.download_button(
                    label="📥 Baixar Dados de Precipitação",
                    data=excel_rain,
                    file_name="precipitacao_municipio.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                    key=f"dl_rain_{escopo_id}"
                )
            else:
                st.info("Clique em **Gerar Climatologia** para calcular a precipitação municipal.")

    # ----------------------------------------------------------
    # Resumo para laudo técnico
    # ----------------------------------------------------------
    st.divider()
    ui.secao("📝 Resumo Climatológico")

    texto_laudo = gerar_resumo_climatologico(
        area_label=area_label,
        sigla=sigla,
        desc=desc,
        df_temp=df_temp_resumo,
        df_rain=df_rain_resumo
    )

    st.info(texto_laudo)

    # ----------------------------------------------------------
    # Estação chuvosa e seca (início, fim, estatísticas, tendência).
    # Fica fora do resumo do laudo até definirmos como será usada.
    # ----------------------------------------------------------
    usou_metodo = False
    df_pent = st.session_state.get(key_pent)
    if df_pent is not None and not df_pent.empty:
        st.divider()
        usou_metodo = render_estacao_chuvosa(df_pent, area_label, escopo_id)

    # ----------------------------------------------------------
    # Referências (ABNT NBR 6023) do método da estação chuvosa
    # ----------------------------------------------------------
    if usou_metodo:
        st.divider()
        ui.secao("📚 Referências")
        for ref in ec.REFERENCIAS_ABNT:
            st.markdown(_ref_markdown(ref))
