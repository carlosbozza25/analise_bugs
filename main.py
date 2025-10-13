# app.py
# Streamlit ClickUp — Dashboard de Bugs (UI/UX polida, tema-aware) — versão otimizada
# - DataFrame único para todo o app (menos loops, mais Pandas)
# - Normalização cacheada + mapeamento direto de status
# - Lead time vetorizado e % SLA
# - Tabelas unificadas + export CSV + totalizador filtrado
# - Gráficos Altair tema-aware com rótulos visíveis
# - Tendências com meses PT-BR (ordem cronológica)
# - Abas: Visão geral, Tendências, Lead time, 🐞 Com impacto, 🐞 Sem impacto, 📋 Tabela (com filtro de etiqueta)
# - Persistência com st.session_state (aba ativa e filtros)

import os
import io
import time
import unicodedata
from datetime import datetime, date, time as dtime, timedelta
from functools import lru_cache

import pandas as pd
import requests
import streamlit as st
import altair as alt

# ===================== CONFIG =====================
CLICKUP_TOKEN   = os.getenv("CLICKUP_TOKEN", "")
BACKLOG_LIST_ID = os.getenv("BACKLOG_LIST_ID", "")
BASE_URL = "https://api.clickup.com/api/v2"

def resolve_clickup_token() -> str:
    try:
        tok = st.secrets["CLICKUP_TOKEN"]
        if tok:
            return tok
    except Exception:
        pass
    return os.getenv("CLICKUP_TOKEN", "")

# ===================== NORMALIZAÇÃO E CATEGORIAS =====================
@lru_cache(maxsize=4096)
def _norm_cached(s: str | None) -> str:
    if not s:
        return ""
    s = s.strip().lower()
    s = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in s if not unicodedata.combining(ch))

STATUS_MAP = {}
for x in ["fila novas demandas", "erros com impacto", "erros sem impacto", "pre sprint", "sprint"]:
    STATUS_MAP[_norm_cached(x)] = "aberto"
for x in ["backlog", "backlog com requisitos", "design", "backlog com estimativa", "impedimentos"]:
    STATUS_MAP[_norm_cached(x)] = "ignorado"
for x in ["fazendo", "code review", "homologacao", "homologação", "testado"]:
    STATUS_MAP[_norm_cached(x)] = "em andamento"
for x in ["prod - em acompanhamento", "closed", "produção", "closed - em produção",
          "em produção", "closed - production", "production", "prod"]:
    STATUS_MAP[_norm_cached(x)] = "produção"

def categorize_status(raw_status: str | None) -> str | None:
    ns = _norm_cached(raw_status)
    return STATUS_MAP.get(ns)

# ===================== HELPERS =====================
def ms_from_date(d: date, end_of_day=False) -> int:
    if end_of_day:
        dt = datetime.combine(d, dtime(23, 59, 59, 999000))
    else:
        dt = datetime.combine(d, dtime(0, 0, 0, 0))
    return int(dt.timestamp() * 1000)

def _i(x):
    try:
        return int(x) if x is not None else None
    except Exception:
        return None

def _fmt(ms):
    if not ms: return "Não informada"
    try:
        return datetime.fromtimestamp(int(ms)/1000).strftime("%d/%m/%Y %H:%M")
    except Exception:
        return "Data inválida"

PRIOR_MAP = {
    "urgent":"ALTA", "high":"ALTA", "alta":"ALTA",
    "medium":"MÉDIA", "normal":"MÉDIA", "média":"MÉDIA", "medium-high":"MÉDIA",
    "low":"BAIXA", "baixa":"BAIXA"
}

def _get_priority_label(task) -> str:
    pr = task.get("priority")
    raw = (pr.get("priority") or "").lower() if isinstance(pr, dict) else ""
    return PRIOR_MAP.get(raw, "NÃO DEFINIDA")

def _get_status_raw(task) -> str:
    stt = task.get("status")
    return (stt.get("status") or "").lower() if isinstance(stt, dict) else ""

def _has_tag(task, tag_name: str) -> bool:
    tn = (tag_name or "").lower()
    return any((t.get("name") or "").lower() == tn for t in task.get("tags", []))

def _infer_prod_ts(task) -> int | None:
    if categorize_status(_get_status_raw(task)) != "produção":
        return None
    dc = _i(task.get("date_closed"))
    if dc: return dc
    return _i(task.get("date_updated"))

def build_tasks_df(tasks: list[dict]) -> pd.DataFrame:
    if not tasks:
        return pd.DataFrame(columns=[
            "id","name","status_raw","categoria","prioridade",
            "date_created","date_updated","date_closed","prod_ms",
            "created_dt","updated_dt","closed_dt",
            "is_bug","is_noimp","url"
        ])
    rows = []
    for t in tasks:
        sraw = _get_status_raw(t)
        cat  = categorize_status(sraw)
        created = _i(t.get("date_created"))
        updated = _i(t.get("date_updated"))
        closed  = _i(t.get("date_closed"))
        prod_ms = _infer_prod_ts(t)
        rows.append({
            "id": t.get("id",""),
            "name": t.get("name",""),
            "status_raw": sraw or "sem status",
            "categoria": cat,
            "prioridade": _get_priority_label(t),
            "date_created": created,
            "date_updated": updated,
            "date_closed": closed,
            "prod_ms": prod_ms,
            "created_dt": pd.to_datetime(created, unit="ms", errors="coerce"),
            "updated_dt": pd.to_datetime(updated, unit="ms", errors="coerce"),
            "closed_dt":  pd.to_datetime(closed,  unit="ms", errors="coerce"),
            "is_bug": _has_tag(t,"bug"),
            "is_noimp": _has_tag(t,"bug sem impacto"),
            "url": f"https://app.clickup.com/t/{t.get('id','')}",
        })
    df = pd.DataFrame(rows)
    return df

def build_lead_time_df_from_df(base_df: pd.DataFrame) -> pd.DataFrame:
    df = base_df.copy()
    df = df[(df["prod_ms"].notna()) & (df["date_created"].notna()) & (df["prod_ms"] >= df["date_created"])]
    if df.empty:
        return pd.DataFrame(columns=["ID","Nome","Criado em","Produção em","Lead time (dias)","URL","ProducaoMes"])
    delta_days = (df["prod_ms"] - df["date_created"]) / (1000*86400)
    out = pd.DataFrame({
        "ID": df["id"],
        "Nome": df["name"],
        "Criado em": df["date_created"].map(_fmt),
        "Produção em": df["prod_ms"].map(_fmt),
        "Lead time (dias)": delta_days.round(2),
        "URL": df["url"],
    })
    out["ProducaoMes"] = pd.to_datetime(df["prod_ms"], unit="ms", errors="coerce").dt.to_period("M").astype(str)
    return out

# ===================== CLICKUP API =====================
def _build_date_filter_params(field, start_ms, end_ms):
    params = {}
    if field == "created":
        if start_ms is not None:
            params["date_created_gt"] = start_ms
        if end_ms is not None:
            params["date_created_lt"] = end_ms
    else:
        if start_ms is not None:
            params["date_updated_gt"] = start_ms
        if end_ms is not None:
            params["date_updated_lt"] = end_ms
    return params

@st.cache_data(show_spinner=False, ttl=300)
def fetch_tasks_with_paging(
    list_id,
    field,           # 'created' | 'updated'
    start_ms,
    end_ms,
    token_snapshot,
    _page_limit=200
):
    if not list_id or not token_snapshot:
        return []

    include_closed = True
    include_subtasks = True

    def do_paged_request(use_filters: bool) -> list:
        tasks = []
        page = 0
        retries = 0
        max_retries = 3
        while True:
            params = {
                "include_closed": str(include_closed).lower(),
                "subtasks": str(include_subtasks).lower(),
                "archived": "false",
                "page": page,
                "page_size": 100,
            }
            if use_filters and (start_ms is not None or end_ms is not None):
                params.update(_build_date_filter_params(field, start_ms, end_ms))

            try:
                r = requests.get(
                    f"{BASE_URL}/list/{list_id}/task",
                    headers={
                        "Authorization": token_snapshot,
                        "Accept-Encoding": "gzip, deflate",
                        "Connection": "keep-alive",
                    },
                    params=params,
                    timeout=15,
                )
            except requests.exceptions.RequestException as e:
                raise RuntimeError(f"Conexão com ClickUp falhou: {e}")

            if r.status_code in (429, 500, 502, 503, 504):
                if retries < max_retries:
                    time.sleep(2 ** retries)
                    retries += 1
                    continue
                raise RuntimeError(f"API ClickUp instável (status {r.status_code}). Tente novamente.")
            if r.status_code == 401:
                raise PermissionError("Token inválido ou expirado (401).")
            if r.status_code == 403:
                raise PermissionError("Acesso negado ao List (403). Verifique permissões e List ID.")
            if r.status_code != 200:
                return {"__error_status__": r.status_code, "__error_text__": r.text}

            data = r.json()
            batch = data.get("tasks", []) or []
            tasks.extend(batch)
            if len(batch) < 100:
                break
            page += 1
            if page > _page_limit:
                break
        return tasks

    use_filters = (start_ms is not None or end_ms is not None)
    if use_filters:
        first_try = do_paged_request(use_filters=True)
        if isinstance(first_try, dict) and "__error_status__" in first_try:
            second_try = do_paged_request(use_filters=False)
            if isinstance(second_try, dict) and "__error_status__" in second_try:
                raise RuntimeError(f"Erro da API ClickUp {second_try['__error_status__']}: {second_try['__error_text__']}")
            tasks = second_try
        else:
            tasks = first_try
    else:
        tasks = do_paged_request(use_filters=False)
        if isinstance(tasks, dict) and "__error_status__" in tasks:
            raise RuntimeError(f"Erro da API ClickUp {tasks['__error_status__']}: {tasks['__error_text__']}")

    key = "date_created" if field == "created" else "date_updated"
    if start_ms is None and end_ms is None:
        return tasks
    out = []
    for t in tasks:
        raw = t.get(key)
        try:
            ts = int(raw) if raw is not None else None
        except Exception:
            ts = None
        if ts is None:
            continue
        if start_ms is not None and ts < start_ms:
            continue
        if end_ms is not None and ts > end_ms:
            continue
        out.append(t)
    return out

# ===================== UI: ESTILO =====================
st.set_page_config(page_title="ClickUp Bugs Dashboard", page_icon="🐛", layout="wide")

def _hex2rgb(h: str):
    h = (h or "#ffffff").lstrip("#")
    if len(h) == 3:
        h = "".join(c*2 for c in h)
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))

def _rel_luma(hex_color: str) -> float:
    r, g, b = [c / 255.0 for c in _hex2rgb(hex_color)]
    def _lin(x): return x/12.92 if x <= 0.04045 else ((x+0.055)/1.055)**2.4
    R, G, B = _lin(r), _lin(g), _lin(b)
    return 0.2126*R + 0.7152*G + 0.0722*B

BG = st.get_option("theme.backgroundColor") or (
    "#0E1117" if (st.get_option("theme.base") or "").lower() == "dark" else "#FFFFFF"
)
IS_DARK = _rel_luma(BG) < 0.5

PRIMARY    = st.get_option("theme.primaryColor") or "#3B82F6"
TEXT_COLOR = st.get_option("theme.textColor") or ("#E5E7EB" if IS_DARK else "#111827")

LABEL_COLOR    = "#FAFAFA"
LABEL_STROKE   = "rgba(0,0,0,0.95)"
LABEL_STROKE_W = 1
LABEL_SIZE     = 25
LABEL_WEIGHT   = 700

AXIS_COLOR = TEXT_COLOR
GRID_COLOR = "rgba(148,163,184,0.28)" if IS_DARK else "rgba(17,24,39,0.12)"
CHART_BG   = "transparent"

def _st_altair_theme():
    return {
        "config": {
            "view": {"stroke": None, "fill": CHART_BG},
            "axis": {
                "labelColor": AXIS_COLOR, "titleColor": AXIS_COLOR,
                "gridColor": GRID_COLOR,  "domainColor": AXIS_COLOR, "tickColor": AXIS_COLOR,
            },
            "legend": {"labelColor": AXIS_COLOR, "titleColor": AXIS_COLOR},
        }
    }
alt.themes.register("st_theme", _st_altair_theme)
alt.themes.enable("st_theme")

kpi_value_color = "#F8FAFC" if IS_DARK else "#0F172A"
kpi_label_color = "#CBD5E1" if IS_DARK else "#475569"
section_border  = "rgba(71,85,105,.35)" if IS_DARK else "rgba(71,85,105,.25)"

BG_MIX = ("linear-gradient(180deg, rgba(255,255,255,0.06), rgba(255,255,255,0.03))"
          if IS_DARK else
          "linear-gradient(180deg, rgba(15,18,32,0.04), rgba(15,18,32,0.02))")

st.markdown(f"""
<style>
.kpi-value {{ color: {kpi_value_color}; }}
.kpi-label {{ color: {kpi_label_color}; }}
.section {{ border: 1px dashed {section_border}; }}
</style>
""", unsafe_allow_html=True)

st.markdown(f"""
<style>
.block-container {{ padding-top: 0.8rem; }}

/* === KPI cards =========================================== */
.kpi-grid{{
  display:grid;
  grid-auto-rows:1fr;
  grid-template-columns: repeat(4, minmax(200px, 1fr));
  gap:14px;
  margin:10px 0 18px;
}}
@media (max-width: 1200px){{
  .kpi-grid{{ grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); }}
}}
.kpi-card{{
  position:relative;
  border:1px solid rgba(148,163,184,.35);
  border-radius:16px;
  padding:16px 16px 14px;
  background: {BG_MIX};
  overflow:hidden;
  box-shadow: 0 6px 22px rgba(2,6,23,.18);
  transition: transform .12s ease, box-shadow .12s ease;
}}
.kpi-card:hover{{
  transform: translateY(-2px);
  box-shadow: 0 10px 28px rgba(2,6,23,.28);
}}
.kpi-card:before{{
  content:"";
  position:absolute; inset:0 0 auto 0; height:4px;
  background:{PRIMARY};
}}
.kpi-icon{{ font-size:18px; opacity:.9; position:absolute; right:12px; top:10px; }}
.kpi-value{{ font-size:30px; font-weight:800; line-height:1.1; margin-top:8px; }}
.kpi-label{{ font-size:12px; color:#94a3b8; margin-top:2px; }}

/* === Seções e tabelas ==================================== */
.section {{
  border-radius:14px;
  padding:14px;
  margin-bottom: 14px;
}}
.section h3 {{ margin-top:0; }}

/* Altura fixa para evitar jitter ao interagir */
.section .stDataFrame {{ height: 420px !important; }}
</style>
""", unsafe_allow_html=True)

# ===================== SIDEBAR =====================
with st.sidebar:
    st.subheader("Configuração & Filtros")

    token_ui = resolve_clickup_token()
    if not token_ui:
        token_ui = st.text_input(
            "CLICKUP_TOKEN",
            type="password",
            value="",
            help="Recomendado: configure em .streamlit/secrets.toml ou variável de ambiente.",
        )
    else:
        st.caption("🔒 Token carregado de secrets/ambiente")

    list_id_ui = st.text_input("BACKLOG_LIST_ID", value=BACKLOG_LIST_ID)

    history_all = st.checkbox("Histórico completo (ignorar período)", value=False)

    date_field = st.radio("Filtrar por", options=("Criação", "Alteração"), index=0, horizontal=True)
    field_key = "created" if date_field == "Criação" else "updated"

    today = datetime.now().date()
    default_start = today - timedelta(days=30)
    if not history_all:
        colA, colB = st.columns(2)
        with colA:
            start_date = st.date_input("Data inicial", value=default_start, max_value=today)
        with colB:
            end_date = st.date_input("Data final", value=today, min_value=start_date, max_value=today)
    else:
        start_date = None
        end_date = None
        st.caption("Período desativado — histórico completo.")

    base_choice = st.radio(
        "Base para tendências (mês)",
        options=("Bugs (com filtros acima)", "Todas as tarefas"),
        index=0,
        help="Se os gráficos de tendências usam apenas bugs filtrados ou todas as tarefas."
    )

    SLA_DIAS = st.number_input("SLA (dias) p/ Lead time", min_value=1, max_value=120, value=7, step=1)

    btn = st.button("🔎 Buscar", type="primary", use_container_width=True)

# ===================== CABEÇALHO & GUARDAS =====================
st.title("ClickUp — Dashboard de Bugs")

if not token_ui or not list_id_ui:
    st.info("Use os filtros à esquerda e clique em **🔎 Buscar**.")
    st.stop()

if not history_all and end_date < start_date:
    st.error("A data final não pode ser menor que a inicial.")
    st.stop()

# ===================== BUSCA + Persistência =====================
if btn:
    if history_all:
        start_ms = None
        end_ms   = None
        periodo_txt = "Histórico completo"
    else:
        start_ms = ms_from_date(start_date, end_of_day=False)
        end_ms   = ms_from_date(end_date,   end_of_day=True)
        periodo_txt = f"{start_date.strftime('%d/%m/%Y')} → {end_date.strftime('%d/%m/%Y')}"

    with st.spinner("Consultando ClickUp…"):
        try:
            all_tasks = fetch_tasks_with_paging(
                list_id=list_id_ui,
                field=field_key,
                start_ms=start_ms,
                end_ms=end_ms,
                token_snapshot=token_ui.strip(),
            )
        except (PermissionError, RuntimeError) as err:
            st.error(str(err))
            st.stop()

    # DataFrame único + vistas filtradas
    df_all = build_tasks_df(all_tasks)
    df_bug   = df_all[(df_all["is_bug"]) & (df_all["categoria"].ne("ignorado"))].copy()
    df_noimp = df_all[(df_all["is_noimp"]) & (df_all["categoria"].ne("ignorado"))].copy()

    # guarda os dados na sessão
    st.session_state["df_all"]   = df_all
    st.session_state["df_bug"]   = df_bug
    st.session_state["df_noimp"] = df_noimp
    st.session_state["periodo_txt"] = periodo_txt
    st.session_state["base_choice"] = base_choice
    st.session_state["sla_dias"]    = SLA_DIAS

    # reset de filtros de tabelas
    for k in list(st.session_state.keys()):
        if k.endswith(("_cat","_status","_prio","_search","_ab","_and","_prod","_tag")) or k in ("active_tab",):
            st.session_state.pop(k, None)

    st.toast(f"Consulta concluída: {len(df_bug)} com impacto • {len(df_noimp)} sem impacto.", icon="✅")

# usa os dados guardados (se existirem)
df_all   = st.session_state.get("df_all")
df_bug   = st.session_state.get("df_bug")
df_noimp = st.session_state.get("df_noimp", pd.DataFrame())
periodo_txt = st.session_state.get("periodo_txt", "—")
base_choice = st.session_state.get("base_choice", base_choice)
SLA_DIAS    = st.session_state.get("sla_dias", SLA_DIAS)

if df_all is None or df_bug is None:
    st.info("Use os filtros à esquerda e clique em **🔎 Buscar**.")
    st.stop()

# ===================== CABEÇALHO STICKY COM CONTEXTO =====================
with st.container():
    st.markdown(f"""
    <div style="position:sticky;top:0;z-index:50;padding:.6rem 0 .4rem;
                background:linear-gradient(180deg, rgba(2,6,23,.55), rgba(2,6,23,0));
                backdrop-filter:saturate(1.2) blur(2px);">
      <span style="font-size:13px;opacity:.9;">Período:
        <b>{periodo_txt}</b>
        &nbsp;•&nbsp; Tendências: <b>{base_choice}</b>
        &nbsp;•&nbsp; Tarefas: <b>{len(df_all)}</b>
        &nbsp;•&nbsp; Com impacto: <b>{len(df_bug)}</b>
        &nbsp;•&nbsp; Sem impacto: <b>{len(df_noimp)}</b>
      </span>
    </div>
    """, unsafe_allow_html=True)

# ============== Gráficos helpers (Altair) ==============
def bar_chart_with_labels(df: pd.DataFrame, x_col: str, y_col: str, x_title: str, y_title: str, height: int = 320, sort="-y"):
    if df.empty:
        return alt.Chart(pd.DataFrame({"v":[]})).mark_text()
    y_max = float(df[y_col].max()) if not df.empty else 0.0
    y_top = (y_max if y_max > 0 else 1.0) * 1.15
    base = alt.Chart(df).encode(
        x=alt.X(f"{x_col}:N", title=x_title, sort=sort),
        y=alt.Y(f"{y_col}:Q", title=y_title, scale=alt.Scale(domain=[0, y_top])),
    )
    bars = base.mark_bar()
    text = base.mark_text(
        dy=-8, fontSize=LABEL_SIZE, fontWeight=LABEL_WEIGHT,
        stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W
    ).encode(
        text=alt.Text(f"{y_col}:Q", format=",.0f"),
        color=alt.value(LABEL_COLOR)
    )
    return (bars + text).properties(height=height, padding={"top": 12})\
        .configure_view(stroke=None)\
        .configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def hbar_chart_with_labels(df: pd.DataFrame, cat_col: str, val_col: str, cat_title: str, val_title: str, height: int = 360):
    if df.empty:
        return alt.Chart(pd.DataFrame({"v":[]})).mark_text()
    x_max = float(df[val_col].max()) if not df.empty else 0.0
    x_top = (x_max if x_max > 0 else 1.0) * 1.15
    base = alt.Chart(df).encode(
        y=alt.Y(f"{cat_col}:N", sort='-x', title=cat_title),
        x=alt.X(f"{val_col}:Q", title=val_title, scale=alt.Scale(domain=[0, x_top])),
    )
    bars = base.mark_bar()
    text = base.mark_text(
        align='left', dx=6, fontSize=LABEL_SIZE, fontWeight=LABEL_WEIGHT,
        stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W
    ).encode(
        text=alt.Text(f"{val_col}:Q", format=",.0f"),
        color=alt.value(LABEL_COLOR)
    )
    return (bars + text).properties(height=height, padding={"right": 12})\
        .configure_view(stroke=None)\
        .configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def line_chart_months_with_labels_pt(df_month_ts: pd.DataFrame, x_cat: str, order_col: str, y_col: str,
                                     x_title: str, y_title: str, height: int = 340):
    if df_month_ts.empty:
        return alt.Chart(pd.DataFrame({"v":[]})).mark_text()
    y_max = float(df_month_ts[y_col].max()) if not df_month_ts.empty else 0.0
    y_top = (y_max if y_max > 0 else 1.0) * 1.15
    base = alt.Chart(df_month_ts).encode(
        x=alt.X(f"{x_cat}:N", sort=alt.SortField(field=order_col, order="ascending"), title=x_title),
        y=alt.Y(f"{y_col}:Q", title=y_title, scale=alt.Scale(domain=[0, y_top])),
    )
    line = base.mark_line(point=True)
    text = base.mark_text(
        dy=-10, fontSize=25, fontWeight=LABEL_WEIGHT,
        stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W
    ).encode(
        text=alt.Text(f"{y_col}:Q", format=",.0f"),
        color=alt.value(LABEL_COLOR)
    )
    return (line + text).properties(height=height, padding={"top": 16})\
        .configure_view(stroke=None)\
        .configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def lead_histogram_chart(df: pd.DataFrame, value_col: str = "Lead time (dias)", maxbins: int = 20, height: int = 320):
    if df.empty:
        return alt.Chart(pd.DataFrame({"v":[]})).mark_text()
    s = pd.to_numeric(df[value_col], errors="coerce").dropna()
    counts = pd.cut(s, bins=maxbins).value_counts()
    ymax = int(counts.max()) if not counts.empty else 1
    y_top = ymax * 1.15

    base = (
        alt.Chart(df)
        .transform_bin(as_="bin", field=value_col, bin=alt.Bin(maxbins=maxbins))
        .transform_aggregate(count="count()", groupby=["bin", "bin_end"])
        .transform_calculate(mid="(datum.bin + datum.bin_end) / 2")
    )
    bars = base.mark_bar().encode(
        x=alt.X("bin:Q", bin="binned", title="Lead time (dias)"),
        x2="bin_end:Q",
        y=alt.Y("count:Q", title="Quantidade", scale=alt.Scale(domain=[0, y_top])),
    )
    text = base.mark_text(
        dy=-8, fontSize=LABEL_SIZE, fontWeight=LABEL_WEIGHT,
        stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W
    ).encode(
        x=alt.X("mid:Q"),
        y=alt.Y("count:Q"),
        text=alt.Text("count:Q"),
        color=alt.value(LABEL_COLOR)
    )
    return (bars + text).properties(height=height, padding={"top": 12})\
        .configure_view(stroke=None)\
        .configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def lead_histogram_with_sla(df, value_col="Lead time (dias)", sla=7, maxbins=20, height=320):
    base = lead_histogram_chart(df, value_col, maxbins, height)
    rule = alt.Chart(pd.DataFrame({"x": [sla]})).mark_rule(strokeDash=[4,4]).encode(x="x:Q")
    label = alt.Chart(pd.DataFrame({"x": [sla], "t": [f"SLA {sla}d"]}))\
             .mark_text(align="left", dx=6, dy=-6,
                        stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W)\
             .encode(
                 x="x:Q", y=alt.value(10), text="t:N",
                 color=alt.value(LABEL_COLOR)
             )
    return base + rule + label

# ===================== Paleta =====================
TYPES_ACCENTS = {
    "Com impacto": "#ef4444",
    "Sem impacto": "#10b981",
}

def grouped_bar_chart_with_labels(
    df: pd.DataFrame,
    x_col: str,
    y_col: str,
    group_col: str,
    x_title: str,
    y_title: str,
    sort="-y",
    height: int = 320,
):
    if df.empty:
        return alt.Chart(pd.DataFrame({"v": []})).mark_text()
    dom = list(TYPES_ACCENTS.keys())
    rng = [TYPES_ACCENTS[k] for k in dom]
    y_max = float(df[y_col].max()) if not df.empty else 0.0
    y_top = (y_max if y_max > 0 else 1.0) * 1.15
    base = alt.Chart(df).encode(
        x=alt.X(f"{x_col}:N", title=x_title, sort=sort),
        y=alt.Y(f"{y_col}:Q", title=y_title, scale=alt.Scale(domain=[0, y_top])),
        color=alt.Color(f"{group_col}:N", legend=alt.Legend(title="Tipo"), scale=alt.Scale(domain=dom, range=rng)),
        xOffset=alt.XOffset(f"{group_col}:N"),
    )
    bars = base.mark_bar()
    text = base.mark_text(
        dy=-8,
        fontSize=LABEL_SIZE,
        fontWeight=LABEL_WEIGHT,
        stroke=LABEL_STROKE,
        strokeWidth=LABEL_STROKE_W,
    ).encode(
        text=alt.Text(f"{y_col}:Q", format=",.0f"),
        color=alt.value(LABEL_COLOR),
    )
    return (bars + text).properties(height=height, padding={"top": 12})\
        .configure_view(stroke=None)\
        .configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

# ===================== Cards KPI (Visão geral) =====================
def render_kpi_cards_df(df: pd.DataFrame, total_label: str = "Total de bugs"):
    if df is None or df.empty:
        return
    cat = df["categoria"].value_counts()
    cards = [
        ("🐛", total_label, len(df)),
        ("🟡", "Abertos",       int(cat.get("aberto", 0))),
        ("🔧", "Em andamento",  int(cat.get("em andamento", 0))),
        ("🚀", "Produção",      int(cat.get("produção", 0))),
    ]
    cards_html = '<div class="kpi-grid">' + ''.join(
        f'<div class="kpi-card"><div class="kpi-icon">{ic}</div>'
        f'<div class="kpi-value">{val}</div><div class="kpi-label">{lb}</div></div>'
        for ic, lb, val in cards
    ) + '</div>'
    st.markdown(cards_html, unsafe_allow_html=True)

def render_impact_totals(df_bug: pd.DataFrame, df_noimp: pd.DataFrame):
    cards = [
        ("🐞", "Bugs com impacto", len(df_bug)),
        ("🪲", "Bugs sem impacto", len(df_noimp)),
    ]
    html = '<div class="kpi-grid" style="grid-template-columns: repeat(2, minmax(200px, 1fr));">' + ''.join(
        f'<div class="kpi-card"><div class="kpi-icon">{ic}</div>'
        f'<div class="kpi-value">{val}</div><div class="kpi-label">{lb}</div></div>'
        for ic, lb, val in cards
    ) + '</div>'
    st.markdown(html, unsafe_allow_html=True)

# ===================== Tabela reutilizável =====================
def render_task_table(df_base: pd.DataFrame, key_prefix: str, titulo: str):
    st.markdown(f'<div class="section"><h3>{titulo}</h3>', unsafe_allow_html=True)
    if df_base.empty:
        st.info("Sem dados para os filtros atuais.")
        st.markdown('</div>', unsafe_allow_html=True)
        return

    df = pd.DataFrame({
        "ID": df_base["id"],
        "Nome": df_base["name"],
        "Status": df_base["status_raw"],
        "Categoria": df_base["categoria"],
        "Prioridade": df_base["prioridade"],
        "Criado em": df_base["date_created"].map(_fmt),
        "Atualizado em": df_base["date_updated"].map(_fmt),
        "URL": df_base["url"],
    })

    cat_opts    = sorted([x for x in df["Categoria"].dropna().unique().tolist() if pd.notna(x)])
    status_opts = sorted(df["Status"].unique().tolist())
    prio_opts   = ["ALTA","MÉDIA","BAIXA","NÃO DEFINIDA"]

    st.session_state.setdefault(f"{key_prefix}_cat",   [x for x in ["aberto","em andamento","produção"] if x in cat_opts] or cat_opts)
    st.session_state.setdefault(f"{key_prefix}_status",status_opts)
    st.session_state.setdefault(f"{key_prefix}_prio",  prio_opts)

    cc1, cc2 = st.columns([1,3])
    with cc1:
        if st.button("↺ Resetar filtros", use_container_width=True, key=f"{key_prefix}_reset"):
            for k in [f"{key_prefix}_cat", f"{key_prefix}_status", f"{key_prefix}_prio", f"{key_prefix}_search",
                      f"{key_prefix}_ab", f"{key_prefix}_and", f"{key_prefix}_prod"]:
                st.session_state.pop(k, None)
            st.rerun()
    with cc2:
        search = st.text_input("🔎 Buscar por título/ID...", key=f"{key_prefix}_search", placeholder="Digite parte do nome ou ID")

    chip_cols = st.columns(3)
    def _toggle(label, key, default=True):
        if hasattr(st, "toggle"):
            return st.toggle(label, value=st.session_state.get(key, default), key=key)
        return st.checkbox(label, value=st.session_state.get(key, default), key=key)
    with chip_cols[0]:
        _toggle("🟡 Abertos", f"{key_prefix}_ab", True)
    with chip_cols[1]:
        _toggle("🔧 Em andamento", f"{key_prefix}_and", True)
    with chip_cols[2]:
        _toggle("🚀 Produção", f"{key_prefix}_prod", True)

    desired = []
    if st.session_state.get(f"{key_prefix}_ab", True):   desired.append("aberto")
    if st.session_state.get(f"{key_prefix}_and", True):  desired.append("em andamento")
    if st.session_state.get(f"{key_prefix}_prod", True): desired.append("produção")
    if desired: st.session_state[f"{key_prefix}_cat"] = [x for x in desired if x in cat_opts]

    c1, c2, c3 = st.columns(3)
    with c1:
        st.multiselect("Categoria", cat_opts, key=f"{key_prefix}_cat")
    with c2:
        st.multiselect("Status (bruto)", status_opts, key=f"{key_prefix}_status")
    with c3:
        st.multiselect("Prioridade", prio_opts, key=f"{key_prefix}_prio")

    sel_cat    = st.session_state[f"{key_prefix}_cat"]
    sel_status = st.session_state[f"{key_prefix}_status"]
    sel_prio   = st.session_state[f"{key_prefix}_prio"]

    mask = (
        df["Categoria"].isin(sel_cat) &
        df["Status"].isin(sel_status) &
        df["Prioridade"].isin(sel_prio)
    )
    fdf = df[mask].copy()
    if search and search.strip():
        s = search.strip()
        fdf = fdf[fdf["Nome"].str.contains(s, case=False, na=False) | fdf["ID"].str.contains(s, case=False, na=False)]

    # Total filtrado + export CSV
    tcol, dcol = st.columns([1, 2])
    with tcol:
        st.metric("Total filtrado", len(fdf))
    with dcol:
        csv = fdf.to_csv(index=False).encode("utf-8")
        st.download_button("⬇️ Exportar CSV filtrado", data=csv, file_name=f"{key_prefix}_bugs.csv",
                           mime="text/csv", use_container_width=True, key=f"{key_prefix}_download")

    st.dataframe(
        fdf, use_container_width=True, hide_index=True, height=460,
        column_config={"URL": st.column_config.LinkColumn("Link para Tarefa")},
    )
    st.markdown('</div>', unsafe_allow_html=True)

# ===================== Navegação =====================
nav_options = ["📊 Visão geral", "📅 Tendências", "⏱️ Lead time", "🐞 Com impacto", "🪲 Sem impacto", "📋 Tabela"]
_active_default = st.session_state.get("active_tab", nav_options[0])
active_tab = st.radio(
    "Seção",
    nav_options,
    index=nav_options.index(_active_default),
    horizontal=True,
    key="active_tab",
    label_visibility="collapsed",
)

# -------- Visão geral --------
if active_tab == "📊 Visão geral":
    render_impact_totals(df_bug, df_noimp)
    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    render_kpi_cards_df(df_all_bugs, total_label="Total de bugs")

    # Categoria
    df_cat_imp = df_bug["categoria"].value_counts().rename_axis("Categoria").reset_index(name="Quantidade")
    df_cat_ni  = df_noimp["categoria"].value_counts().rename_axis("Categoria").reset_index(name="Quantidade")
    df_cat_imp = df_cat_imp[df_cat_imp["Categoria"].isin(["aberto","em andamento","produção"])]
    df_cat_ni  = df_cat_ni[df_cat_ni["Categoria"].isin(["aberto","em andamento","produção"])]
    df_cat_imp["Tipo"] = "Com impacto"; df_cat_ni["Tipo"] = "Sem impacto"
    df_cat_all = pd.concat([df_cat_imp, df_cat_ni], ignore_index=True)

    # Status (bruto)
    df_st_imp = df_bug["status_raw"].value_counts().rename_axis("Status").reset_index(name="Quantidade"); df_st_imp["Tipo"]="Com impacto"
    df_st_ni  = df_noimp["status_raw"].value_counts().rename_axis("Status").reset_index(name="Quantidade"); df_st_ni["Tipo"]="Sem impacto"
    df_st_all = pd.concat([df_st_imp, df_st_ni], ignore_index=True)

    # Prioridade
    ordem_prio = ["ALTA","MÉDIA","BAIXA","NÃO DEFINIDA"]
    df_pr_imp = df_bug["prioridade"].value_counts().reindex(ordem_prio, fill_value=0).rename_axis("Prioridade").reset_index(name="Quantidade"); df_pr_imp["Tipo"]="Com impacto"
    df_pr_ni  = df_noimp["prioridade"].value_counts().reindex(ordem_prio, fill_value=0).rename_axis("Prioridade").reset_index(name="Quantidade"); df_pr_ni["Tipo"]="Sem impacto"
    df_pr_all = pd.concat([df_pr_imp, df_pr_ni], ignore_index=True)

    col1, col2 = st.columns(2)
    with col1:
        st.markdown('<div class="section"><h3>Categoria — Com x Sem impacto</h3>', unsafe_allow_html=True)
        if not df_cat_all.empty and df_cat_all["Quantidade"].sum() > 0:
            ordem_cat = ["aberto", "em andamento", "produção"]
            df_cat_all["Categoria"] = pd.Categorical(df_cat_all["Categoria"], categories=ordem_cat, ordered=True)
            df_cat_all = df_cat_all.sort_values(["Categoria", "Tipo"])
            st.altair_chart(
                grouped_bar_chart_with_labels(df_cat_all, "Categoria", "Quantidade", "Tipo", "Categoria", "Quantidade", sort=ordem_cat),
                use_container_width=True,
            )
        else:
            st.info("Sem dados para o gráfico de categorias.")
        st.markdown("</div>", unsafe_allow_html=True)

    with col2:
        st.markdown('<div class="section"><h3>Status — Com x Sem impacto</h3>', unsafe_allow_html=True)
        if not df_st_all.empty and df_st_all["Quantidade"].sum() > 0:
            st.altair_chart(
                grouped_bar_chart_with_labels(df_st_all, "Status", "Quantidade", "Tipo", "Status", "Quantidade", sort="-y"),
                use_container_width=True,
            )
        else:
            st.info("Sem dados para o gráfico de status.")
        st.markdown("</div>", unsafe_allow_html=True)

    st.markdown('<div class="section"><h3>Prioridade — Com x Sem impacto</h3>', unsafe_allow_html=True)
    if not df_pr_all.empty and df_pr_all["Quantidade"].sum() > 0:
        st.altair_chart(
            grouped_bar_chart_with_labels(df_pr_all, "Prioridade", "Quantidade", "Tipo", "Prioridade", "Quantidade", sort=ordem_prio),
            use_container_width=True,
        )
    else:
        st.info("Sem dados de prioridade.")
    st.markdown("</div>", unsafe_allow_html=True)

# -------- Tendências --------
elif active_tab == "📅 Tendências":
    st.markdown('<div class="section"><h3>Criações por Mês — Linha Temporal</h3>', unsafe_allow_html=True)
    analysis_df = df_bug if base_choice.startswith("Bugs") else df_all
    df_month = (
        analysis_df.assign(Mes=analysis_df["created_dt"].dt.to_period("M").astype(str))
        .groupby("Mes", as_index=False).size().rename(columns={"size":"Quantidade"})
    )
    if not df_month.empty:
        df_month["MesTS"] = pd.to_datetime(df_month["Mes"]+"-01", errors="coerce")
        PT = ["jan","fev","mar","abr","mai","jun","jul","ago","set","out","nov","dez"]
        df_month["MesPT"] = df_month["MesTS"].dt.month.apply(lambda m: PT[m-1]) + "/" + df_month["MesTS"].dt.year.astype(str)

        st.altair_chart(
            line_chart_months_with_labels_pt(df_month, "MesPT", "MesTS", "Quantidade", "Mês", "Quantidade"),
            use_container_width=True,
        )

        st.markdown('<div class="section"><h3>Top 10 Meses</h3>', unsafe_allow_html=True)
        top10 = df_month.sort_values("Quantidade", ascending=False).head(10)
        st.altair_chart(
            hbar_chart_with_labels(top10, "MesPT", "Quantidade", "Mês", "Quantidade"),
            use_container_width=True,
        )
    else:
        st.info("Sem dados de criação por mês.")

# -------- Lead time --------
elif active_tab == "⏱️ Lead time":
    st.markdown('<div class="section"><h3>Lead time — comparação por impacto</h3>', unsafe_allow_html=True)
    bins = st.slider("Bins do histograma (lead time)", min_value=8, max_value=60, value=20, step=1, key="lead_bins")

    def _sla_ok_pct(df, col="Lead time (dias)", sla=SLA_DIAS):
        s = pd.to_numeric(df[col], errors="coerce").dropna()
        return 0.0 if s.empty else (s.le(sla).mean()*100)

    colL, colR = st.columns(2)

    with colL:
        st.subheader("Com impacto")
        df_lead_imp = build_lead_time_df_from_df(df_bug)
        if df_lead_imp.empty:
            st.info("Nenhum item (com impacto) com produção encontrada.")
        else:
            lt_days = df_lead_imp["Lead time (dias)"]
            c1, c2, c3 = st.columns(3)
            c1.metric("Itens em produção", len(df_lead_imp))
            c2.metric("Média (dias)", f"{lt_days.mean():.2f}", help=f"{_sla_ok_pct(df_lead_imp, sla=SLA_DIAS):.1f}% ≤ SLA")
            c3.metric("Máximo (dias)", f"{lt_days.max():.2f}")
            st.altair_chart(lead_histogram_with_sla(df_lead_imp, "Lead time (dias)", sla=SLA_DIAS, maxbins=bins), use_container_width=True)

            st.markdown("##### Média por mês (produção)")
            by_month = (
                df_lead_imp.groupby("ProducaoMes", as_index=False)["Lead time (dias)"]
                .mean().rename(columns={"Lead time (dias)": "Média (dias)"})
            )
            if not by_month.empty:
                by_month["MesTS"] = pd.to_datetime(by_month["ProducaoMes"] + "-01", errors="coerce")
                PT = ["jan","fev","mar","abr","mai","jun","jul","ago","set","out","nov","dez"]
                by_month["MesPT"] = by_month["MesTS"].dt.month.apply(lambda m: PT[m - 1]) + "/" + by_month["MesTS"].dt.year.astype(str)
                st.altair_chart(
                    bar_chart_with_labels(by_month, "MesPT", "Média (dias)", "Mês (produção)", "Média (dias)"),
                    use_container_width=True,
                )
            top_imp = df_lead_imp.sort_values("Lead time (dias)", ascending=False).head(20)
            st.dataframe(
                top_imp[["ID", "Nome", "Criado em", "Produção em", "Lead time (dias)", "URL"]],
                use_container_width=True, hide_index=True, height=360,
                column_config={"URL": st.column_config.LinkColumn("Link para Tarefa")},
            )

    with colR:
        st.subheader("Sem impacto")
        df_lead_ni = build_lead_time_df_from_df(df_noimp)
        if df_lead_ni.empty:
            st.info("Nenhum item (sem impacto) com produção encontrada.")
        else:
            lt_days = df_lead_ni["Lead time (dias)"]
            c1, c2, c3 = st.columns(3)
            c1.metric("Itens em produção", len(df_lead_ni))
            c2.metric("Média (dias)", f"{lt_days.mean():.2f}", help=f"{_sla_ok_pct(df_lead_ni, sla=SLA_DIAS):.1f}% ≤ SLA")
            c3.metric("Máximo (dias)", f"{lt_days.max():.2f}")
            st.altair_chart(lead_histogram_with_sla(df_lead_ni, "Lead time (dias)", sla=SLA_DIAS, maxbins=bins), use_container_width=True)

            st.markdown("##### Média por mês (produção)")
            by_month = (
                df_lead_ni.groupby("ProducaoMes", as_index=False)["Lead time (dias)"]
                .mean().rename(columns={"Lead time (dias)": "Média (dias)"})
            )
            if not by_month.empty:
                by_month["MesTS"] = pd.to_datetime(by_month["ProducaoMes"] + "-01", errors="coerce")
                PT = ["jan","fev","mar","abr","mai","jun","jul","ago","set","out","nov","dez"]
                by_month["MesPT"] = (
                        by_month["MesTS"].dt.month.apply(lambda m: PT[m - 1])
                        + "/"
                        + by_month["MesTS"].dt.year.astype(str)
                )
                st.altair_chart(
                    bar_chart_with_labels(by_month, "MesPT", "Média (dias)", "Mês (produção)", "Média (dias)"),
                    use_container_width=True,
                )
            top_ni = df_lead_ni.sort_values("Lead time (dias)", ascending=False).head(20)
            st.dataframe(
                top_ni[["ID", "Nome", "Criado em", "Produção em", "Lead time (dias)", "URL"]],
                use_container_width=True, hide_index=True, height=360,
                column_config={"URL": st.column_config.LinkColumn("Link para Tarefa")},
            )

    st.caption("Obs.: se a tarefa estiver em Produção sem `date_closed`, usamos `date_updated` como aproximação da chegada em produção.")

# -------- 🐞 Com impacto --------
elif active_tab == "🐞 Com impacto":
    st.markdown('<div class="section"><h3>KPIs — Bugs com impacto</h3>', unsafe_allow_html=True)
    kpi_cols = st.columns(4)
    cat_cnt = df_bug["categoria"].value_counts()
    kpi_cols[0].metric("Total", len(df_bug))
    kpi_cols[1].metric("Abertos", int(cat_cnt.get("aberto",0)))
    kpi_cols[2].metric("Em andamento", int(cat_cnt.get("em andamento",0)))
    kpi_cols[3].metric("Produção", int(cat_cnt.get("produção",0)))
    st.markdown('</div>', unsafe_allow_html=True)

    col1, col2 = st.columns(2)
    with col1:
        st.markdown('<div class="section"><h3>Distribuição por Categoria</h3>', unsafe_allow_html=True)
        df_cat = df_bug["categoria"].value_counts().rename_axis("Categoria").reset_index(name="Quantidade")
        df_cat = df_cat[df_cat["Categoria"].isin(["aberto","em andamento","produção"])]
        if not df_cat.empty and df_cat["Quantidade"].sum() > 0:
            st.altair_chart(bar_chart_with_labels(df_cat, "Categoria", "Quantidade", "Categoria", "Quantidade"), use_container_width=True)
        else:
            st.info("Sem dados para categorias.")
        st.markdown('</div>', unsafe_allow_html=True)

    with col2:
        st.markdown('<div class="section"><h3>Distribuição por Status</h3>', unsafe_allow_html=True)
        df_st = df_bug["status_raw"].value_counts().rename_axis("Status").reset_index(name="Quantidade").sort_values("Quantidade", ascending=False)
        if not df_st.empty:
            st.altair_chart(bar_chart_with_labels(df_st, "Status", "Quantidade", "Status", "Quantidade"), use_container_width=True)
        else:
            st.info("Sem dados para status.")
        st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="section"><h3>Distribuição por Prioridade</h3>', unsafe_allow_html=True)
    ordem_prio = ["ALTA","MÉDIA","BAIXA","NÃO DEFINIDA"]
    df_pr = df_bug["prioridade"].value_counts().reindex(ordem_prio, fill_value=0).rename_axis("Prioridade").reset_index(name="Quantidade")
    if not df_pr.empty:
        st.altair_chart(bar_chart_with_labels(df_pr, "Prioridade", "Quantidade", "Prioridade", "Quantidade"), use_container_width=True)
    else:
        st.info("Sem dados de prioridade.")
    st.markdown('</div>', unsafe_allow_html=True)

    render_task_table(df_bug, "imp", "Lista — Bugs com impacto")

# -------- 🐞 Sem impacto --------
elif active_tab == "🪲 Sem impacto":
    st.markdown('<div class="section"><h3>KPIs — Bugs sem impacto</h3>', unsafe_allow_html=True)
    kpi_cols = st.columns(4)
    cat_cnt = df_noimp["categoria"].value_counts()
    kpi_cols[0].metric("Total", len(df_noimp))
    kpi_cols[1].metric("Abertos", int(cat_cnt.get("aberto",0)))
    kpi_cols[2].metric("Em andamento", int(cat_cnt.get("em andamento",0)))
    kpi_cols[3].metric("Produção", int(cat_cnt.get("produção",0)))
    st.markdown('</div>', unsafe_allow_html=True)

    col1, col2 = st.columns(2)
    with col1:
        st.markdown('<div class="section"><h3>Distribuição por Categoria</h3>', unsafe_allow_html=True)
        df_cat = df_noimp["categoria"].value_counts().rename_axis("Categoria").reset_index(name="Quantidade")
        df_cat = df_cat[df_cat["Categoria"].isin(["aberto","em andamento","produção"])]
        if not df_cat.empty and df_cat["Quantidade"].sum() > 0:
            st.altair_chart(bar_chart_with_labels(df_cat, "Categoria", "Quantidade", "Categoria", "Quantidade"), use_container_width=True)
        else:
            st.info("Sem dados para categorias.")
        st.markdown('</div>', unsafe_allow_html=True)

    with col2:
        st.markdown('<div class="section"><h3>Distribuição por Status</h3>', unsafe_allow_html=True)
        df_st = df_noimp["status_raw"].value_counts().rename_axis("Status").reset_index(name="Quantidade").sort_values("Quantidade", ascending=False)
        if not df_st.empty:
            st.altair_chart(bar_chart_with_labels(df_st, "Status", "Quantidade", "Status", "Quantidade"), use_container_width=True)
        else:
            st.info("Sem dados para status.")
        st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="section"><h3>Distribuição por Prioridade</h3>', unsafe_allow_html=True)
    ordem_prio = ["ALTA","MÉDIA","BAIXA","NÃO DEFINIDA"]
    df_pr = df_noimp["prioridade"].value_counts().reindex(ordem_prio, fill_value=0).rename_axis("Prioridade").reset_index(name="Quantidade")
    if not df_pr.empty:
        st.altair_chart(bar_chart_with_labels(df_pr, "Prioridade", "Quantidade", "Prioridade", "Quantidade"), use_container_width=True)
    else:
        st.info("Sem dados de prioridade.")
    st.markdown('</div>', unsafe_allow_html=True)

    render_task_table(df_noimp, "ni", "Lista — Bugs sem impacto")

# -------- 📋 Tabela (com filtro de etiqueta) --------
elif active_tab == "📋 Tabela":
    # Monta base com ambas etiquetas e coluna "Etiqueta" para filtro
    df_union = pd.concat(
        [
            df_bug.assign(Etiqueta="bug"),
            df_noimp.assign(Etiqueta="bug sem impacto"),
        ],
        ignore_index=True
    )
    st.markdown('<div class="section"><h3>Filtro de etiqueta</h3>', unsafe_allow_html=True)
    tag_opts = ["bug", "bug sem impacto"]
    st.session_state.setdefault("tbl_tag", tag_opts)
    selected_tags = st.multiselect("Etiquetas", tag_opts, key="tbl_tag")
    if not selected_tags:
        st.info("Selecione ao menos uma etiqueta para exibir a tabela.")
    else:
        df_tagged = df_union[df_union["Etiqueta"].isin(selected_tags)].copy()
        # Exibir um badge de quantidades por etiqueta
        c1, c2 = st.columns(2)
        with c1:
            st.metric("Total (bug)", int((df_tagged["Etiqueta"]=="bug").sum()))
        with c2:
            st.metric("Total (bug sem impacto)", int((df_tagged["Etiqueta"]=="bug sem impacto").sum()))

        # Tabela principal reutilizando o renderer
        render_task_table(df_tagged, "tbl", "Lista de Bugs (filtrada por etiqueta)")