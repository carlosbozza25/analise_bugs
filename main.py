# app.py
# Streamlit ClickUp — Dashboard de Bugs (UI/UX polida)
# - KPIs com "glass cards" e tema-aware
# - Cabeçalho sticky com contexto do filtro
# - Gráficos Altair (rótulos visíveis + folga) e paleta por categoria
# - Tendências com meses PT-BR em ordem cronológica
# - Lead time (criação -> produção) com SLA visual
# - Tabela com chips rápidos, busca textual e reset de filtros
# - Persistência com st.session_state (não perde aba ativa nem filtros)
#
# Requisitos: pip install streamlit requests pandas altair xlsxwriter

import os
import io
import time
import unicodedata
from datetime import datetime, date, time as dtime, timedelta

import pandas as pd
import requests
import streamlit as st
import altair as alt

# ===================== CONFIG =====================
CLICKUP_TOKEN   = os.getenv("CLICKUP_TOKEN", "")
BACKLOG_LIST_ID = os.getenv("BACKLOG_LIST_ID", "")
BASE_URL = "https://api.clickup.com/api/v2"

def resolve_clickup_token() -> str:
    # prioridade: secrets -> env
    try:
        tok = st.secrets["CLICKUP_TOKEN"]
        if tok:
            return tok
    except Exception:
        pass
    return os.getenv("CLICKUP_TOKEN", "")

# ===================== NORMALIZAÇÃO E CATEGORIAS DE STATUS =====================
def _norm(s: str | None) -> str:
    if not s:
        return ""
    s = s.strip().lower()
    s = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in s if not unicodedata.combining(ch))

OPEN_STATUSES = {_norm(x) for x in [
    "fila novas demandas", "erros com impacto", "erros sem impacto", "pre sprint", "sprint"
]}
IGNORE_STATUSES = {_norm(x) for x in [
    "backlog", "backlog com requisitos", "design", "backlog com estimativa", "impedimentos"
]}
IN_PROGRESS_STATUSES = {_norm(x) for x in [
    "fazendo", "code review", "homologacao", "homologação", "testado"
]}
PROD_STATUSES = {_norm(x) for x in [
    "prod - em acompanhamento", "closed", "produção", "closed - em produção",
    "em produção", "closed - production", "production", "prod"
]}

def categorize_status(raw_status: str | None) -> str | None:
    ns = _norm(raw_status)
    if ns in IGNORE_STATUSES:
        return "ignorado"
    if ns in OPEN_STATUSES:
        return "aberto"
    if ns in IN_PROGRESS_STATUSES:
        return "em andamento"
    if ns in PROD_STATUSES:
        return "produção"
    return None  # fora do escopo das análises principais

# ===================== HELPERS =====================
def ms_from_date(d: date, end_of_day=False) -> int:
    if end_of_day:
        dt = datetime.combine(d, dtime(23, 59, 59, 999000))
    else:
        dt = datetime.combine(d, dtime(0, 0, 0, 0))
    return int(dt.timestamp() * 1000)

def safe_get_priority(task):
    pr = task.get("priority")
    if isinstance(pr, dict):
        return (pr.get("priority") or "").lower()
    return ""

def safe_get_status(task):
    stt = task.get("status")
    if isinstance(stt, dict):
        return (stt.get("status") or "").lower()
    return ""

def formatar_data(ms_str):
    if not ms_str:
        return "Não informada"
    try:
        dt = datetime.fromtimestamp(int(ms_str) / 1000)
        return dt.strftime("%d/%m/%Y %H:%M")
    except Exception:
        return "Data inválida"

def count_by_category(tasks):
    acc = {"aberto": 0, "em andamento": 0, "produção": 0, "ignorado": 0}
    for t in tasks:
        cat = categorize_status(safe_get_status(t))
        acc[cat] = acc.get(cat, 0) + 1
    return acc

def count_by_status(tasks):
    acc = {}
    for t in tasks:
        s = safe_get_status(t) or "sem status"
        acc[s] = acc.get(s, 0) + 1
    return acc

def analyze_priority_distribution(tasks):
    dist = {"ALTA": 0, "MÉDIA": 0, "BAIXA": 0, "NÃO DEFINIDA": 0}
    for t in tasks:
        p = safe_get_priority(t)
        if p in {"high", "urgent", "alta"}:
            dist["ALTA"] += 1
        elif p in {"medium", "normal", "média", "medium-high"}:
            dist["MÉDIA"] += 1
        elif p in {"low", "baixa"}:
            dist["BAIXA"] += 1
        else:
            dist["NÃO DEFINIDA"] += 1
    return dist

def has_bug_tag(task):
    for tag in task.get("tags", []):
        if (tag.get("name") or "").lower() == "bug":
            return True
    return False

def local_filter_by_ms(tasks, field, start_ms=None, end_ms=None):
    if start_ms is None and end_ms is None:
        return tasks
    key = "date_created" if field == "created" else "date_updated"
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

# Séries para tendências (criação)
def _series_created(tasks):
    s = pd.Series([t.get("date_created") for t in tasks], dtype="object")
    s_num = pd.to_numeric(s, errors="coerce")
    dt = pd.to_datetime(s_num, unit="ms", errors="coerce")
    return dt

def monthly_creation_counts(tasks):
    dt = _series_created(tasks).dropna()
    if dt.empty:
        return pd.Series(dtype="int64")
    months = dt.dt.to_period("M").astype(str)
    return months.value_counts().sort_index()

# ====== Lead time helpers ======
def _int_or_none(x):
    try:
        return int(x) if x is not None else None
    except Exception:
        return None

def infer_production_timestamp(task) -> int | None:
    """
    Se a task estiver em PRODUÇÃO:
      - prioriza date_closed (quando existir)
      - senão usa date_updated como aproximação da chegada em produção
    Caso contrário, retorna None.
    """
    if categorize_status(safe_get_status(task)) != "produção":
        return None
    dc = _int_or_none(task.get("date_closed"))
    if dc:
        return dc
    du = _int_or_none(task.get("date_updated"))
    return du

def build_lead_time_df(tasks) -> pd.DataFrame:
    rows = []
    for t in tasks:
        created = _int_or_none(t.get("date_created"))
        prod_ts = infer_production_timestamp(t)
        if created and prod_ts and prod_ts >= created:
            delta_sec = (prod_ts - created) / 1000.0
            days = delta_sec / 86400.0
            rows.append({
                "ID": t.get("id", ""),
                "Nome": t.get("name", ""),
                "CriadoEm_ms": created,
                "ProducaoEm_ms": prod_ts,
                "Criado em": formatar_data(created),
                "Produção em": formatar_data(prod_ts),
                "Lead time (dias)": round(days, 2),
                "URL": f"https://app.clickup.com/t/{t.get('id','')}",
            })
    df = pd.DataFrame(rows)
    if not df.empty:
        df["ProducaoMes"] = pd.to_datetime(df["ProducaoEm_ms"], unit="ms", errors="coerce").dt.to_period("M").astype(str)
    return df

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
            }
            if use_filters and (start_ms is not None or end_ms is not None):
                params.update(_build_date_filter_params(field, start_ms, end_ms))

            try:
                r = requests.get(
                    f"{BASE_URL}/list/{list_id}/task",
                    headers={"Authorization": token_snapshot},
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

    return local_filter_by_ms(tasks, field, start_ms, end_ms)

def get_bug_tasks(all_tasks):
    return [t for t in all_tasks if has_bug_tag(t)]

# ===================== UI: ESTILO =====================
st.set_page_config(page_title="ClickUp Bugs Dashboard", page_icon="🐛", layout="wide")

THEME_BASE = (st.get_option("theme.base") or "light").lower()
PRIMARY = st.get_option("theme.primaryColor") or "#3B82F6"

if THEME_BASE == "dark":
    LABEL_COLOR = "#F9FAFB"   # quase branco
    LABEL_STROKE = "#000000"  # contorno escuro
    BG_MIX = "rgba(255,255,255,.08)"
else:
    LABEL_COLOR = "#111827"   # cinza bem escuro
    LABEL_STROKE = "#FFFFFF"  # contorno claro
    BG_MIX = "rgba(2,6,23,.03)"

LABEL_STROKE_W = 1.2
LABEL_SIZE     = 16
LABEL_WEIGHT   = "normal"

# CSS principal (cards KPI, seções, altura fixa de tabelas)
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
  border:1px dashed rgba(71,85,105,.25);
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

    bug_candidates = get_bug_tasks(all_tasks)
    bug_tasks = [t for t in bug_candidates if categorize_status(safe_get_status(t)) != "ignorado"]

    # guarda os dados na sessão
    st.session_state["all_tasks"] = all_tasks
    st.session_state["bug_tasks"] = bug_tasks
    st.session_state["periodo_txt"] = periodo_txt
    st.session_state["base_choice"] = base_choice

    # reset dos filtros da Tabela ao fazer nova busca
    for k in ["table_sel_cat", "table_sel_status", "table_sel_prio", "chip_abertos", "chip_andamento", "chip_prod"]:
        st.session_state.pop(k, None)

    st.toast(f"Consulta concluída: {len(bug_tasks)} bugs encontrados.", icon="✅")

# usa os dados guardados (se existirem)
all_tasks = st.session_state.get("all_tasks")
bug_tasks = st.session_state.get("bug_tasks")
periodo_txt = st.session_state.get("periodo_txt", "—")
base_choice = st.session_state.get("base_choice", base_choice)

if all_tasks is None or bug_tasks is None:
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
        &nbsp;•&nbsp; Itens consultados: <b>{len(all_tasks)}</b>
      </span>
    </div>
    """, unsafe_allow_html=True)

# ============== Gráficos com rótulos (Altair) com folga no eixo ==============
def bar_chart_with_labels(df: pd.DataFrame, x_col: str, y_col: str, x_title: str, y_title: str, height: int = 320, sort="-y"):
    y_max = float(df[y_col].max()) if not df.empty else 0.0
    y_top = (y_max if y_max > 0 else 1.0) * 1.15  # 15% de folga
    base = alt.Chart(df).encode(
        x=alt.X(f"{x_col}:N", title=x_title, sort=sort),
        y=alt.Y(f"{y_col}:Q", title=y_title, scale=alt.Scale(domain=[0, y_top])),
    )
    bars = base.mark_bar()
    text = base.mark_text(
        dy=-8, color=LABEL_COLOR, fontSize=LABEL_SIZE, fontWeight=LABEL_WEIGHT,
        stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W
    ).encode(text=alt.Text(f"{y_col}:Q", format=",.0f"))
    return (bars + text).properties(height=height, padding={"top": 12})\
        .configure_view(stroke=None)\
        .configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def hbar_chart_with_labels(df: pd.DataFrame, cat_col: str, val_col: str, cat_title: str, val_title: str, height: int = 360):
    x_max = float(df[val_col].max()) if not df.empty else 0.0
    x_top = (x_max if x_max > 0 else 1.0) * 1.15
    base = alt.Chart(df).encode(
        y=alt.Y(f"{cat_col}:N", sort='-x', title=cat_title),
        x=alt.X(f"{val_col}:Q", title=val_title, scale=alt.Scale(domain=[0, x_top])),
    )
    bars = base.mark_bar()
    text = base.mark_text(
        align='left', dx=6, color=LABEL_COLOR, fontSize=LABEL_SIZE, fontWeight=LABEL_WEIGHT,
        stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W
    ).encode(text=alt.Text(f"{val_col}:Q", format=",.0f"))
    return (bars + text).properties(height=height, padding={"right": 12})\
        .configure_view(stroke=None)\
        .configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def line_chart_months_with_labels_pt(df_month_ts: pd.DataFrame, x_cat: str, order_col: str, y_col: str,
                                     x_title: str, y_title: str, height: int = 340):
    y_max = float(df_month_ts[y_col].max()) if not df_month_ts.empty else 0.0
    y_top = (y_max if y_max > 0 else 1.0) * 1.15
    base = alt.Chart(df_month_ts).encode(
        x=alt.X(f"{x_cat}:N", sort=alt.SortField(field=order_col, order="ascending"), title=x_title),
        y=alt.Y(f"{y_col}:Q", title=y_title, scale=alt.Scale(domain=[0, y_top])),
    )
    line = base.mark_line(point=True)
    text = base.mark_text(
        dy=-10, color=LABEL_COLOR, fontSize=12, fontWeight=LABEL_WEIGHT,
        stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W
    ).encode(text=alt.Text(f"{y_col}:Q", format=",.0f"))
    return (line + text).properties(height=height, padding={"top": 16})\
        .configure_view(stroke=None)\
        .configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

# ===== Histograma com rótulos (para lead time) =====
def lead_histogram_chart(df: pd.DataFrame, value_col: str = "Lead time (dias)", maxbins: int = 20, height: int = 320):
    # pico de frequência para dar folga no eixo Y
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
        dy=-8, color=LABEL_COLOR, fontSize=LABEL_SIZE, fontWeight=LABEL_WEIGHT,
        stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W
    ).encode(x="mid:Q", y="count:Q", text="count:Q")
    return (bars + text).properties(height=height, padding={"top": 12})\
        .configure_view(stroke=None)\
        .configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def lead_histogram_with_sla(df, value_col="Lead time (dias)", sla=7, maxbins=20, height=320):
    base = lead_histogram_chart(df, value_col, maxbins, height)
    rule = alt.Chart(pd.DataFrame({"x": [sla]})).mark_rule(strokeDash=[4,4]).encode(x="x:Q")
    label = alt.Chart(pd.DataFrame({"x": [sla], "t": [f"SLA {sla}d"]}))\
             .mark_text(align="left", dx=6, dy=-6, color=LABEL_COLOR, stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W)\
             .encode(x="x:Q", y=alt.value(10), text="t:N")
    return base + rule + label

# ===== Paleta por categoria & gráfico de proporção =====
ACCENTS = {
    "aberto": "#f59e0b",        # amber
    "em andamento": "#0ea5e9",  # sky
    "produção": "#22c55e",      # green
}
def bar_chart_palette(df, x_col, y_col, title_x, title_y, height=320, sort="-y"):
    if df.empty:
        return alt.Chart(pd.DataFrame({"v":[]}))
    dom = list(ACCENTS.keys())
    rng = [ACCENTS[k] for k in dom]
    y_top = (float(df[y_col].max()) if df[y_col].max() > 0 else 1.0) * 1.15
    base = alt.Chart(df).encode(
        x=alt.X(f"{x_col}:N", title=title_x, sort=sort),
        y=alt.Y(f"{y_col}:Q", title=title_y, scale=alt.Scale(domain=[0, y_top])),
        color=alt.Color(f"{x_col}:N", scale=alt.Scale(domain=dom, range=rng), legend=None),
    )
    bars = base.mark_bar()
    text = base.mark_text(dy=-8, color=LABEL_COLOR, stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W)\
               .encode(text=alt.Text(f"{y_col}:Q", format=",.0f"))
    return (bars + text).properties(height=height, padding={"top": 12}).configure_view(stroke=None)

def percent_stack(df, x, y_count, x_title, y_title, height=320):
    if df.empty:
        return alt.Chart(pd.DataFrame({"v":[]}))
    data = df.copy()
    tot = data[y_count].sum()
    if tot == 0:
        data["Percent"] = 0.0
    else:
        data["Percent"] = (data[y_count] / tot * 100).round(1)
    base = alt.Chart(data).encode(
        x=alt.X(f"{x}:N", title=x_title, sort="-y"),
        y=alt.Y("Percent:Q", title=y_title, scale=alt.Scale(domain=[0, 100])),
        color=alt.Color(f"{x}:N", legend=None),
        tooltip=[x, alt.Tooltip("Percent:Q", format=".1f")],
    )
    bars = base.mark_bar()
    text = base.mark_text(dy=-8, color=LABEL_COLOR, stroke=LABEL_STROKE, strokeWidth=LABEL_STROKE_W)\
               .encode(text=alt.Text("Percent:Q", format=".0f"))
    return (bars + text).properties(height=height, padding={"top": 12}).configure_view(stroke=None)

# ===================== KPIs em cards =====================
def render_kpi_cards(bug_tasks):
    kpis = [
        {"label": "Total de bugs", "value": len(bug_tasks), "icon": "🐛", "cls": "kpi--primary"},
        {"label": "Abertos", "value": sum(1 for t in bug_tasks if categorize_status(safe_get_status(t)) == "aberto"), "icon": "🟡", "cls": "kpi--warning"},
        {"label": "Em andamento", "value": sum(1 for t in bug_tasks if categorize_status(safe_get_status(t)) == "em andamento"), "icon": "🔧", "cls": "kpi--info"},
        {"label": "Produção", "value": sum(1 for t in bug_tasks if categorize_status(safe_get_status(t)) == "produção"), "icon": "🚀", "cls": "kpi--success"},
    ]
    cards_html = '<div class="kpi-grid">' + ''.join(
        [f'<div class="kpi-card {k["cls"]}"><div class="kpi-icon">{k["icon"]}</div><div class="kpi-value">{k["value"]}</div><div class="kpi-label">{k["label"]}</div></div>'
         for k in kpis]
    ) + '</div>'
    st.markdown(cards_html, unsafe_allow_html=True)

# ===================== Conteúdo (nav persistente) =====================
render_kpi_cards(bug_tasks)

nav_options = ["📊 Visão geral", "📅 Tendências", "⏱️ Lead time", "📋 Tabela"]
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
    col1, col2 = st.columns(2)

    with col1:
        st.markdown('<div class="section"><h3>Distribuição por Categoria</h3>', unsafe_allow_html=True)
        cat_counts = count_by_category(bug_tasks)
        cat_counts.pop("ignorado", None)
        cat_counts.pop(None, None)
        df_cat = pd.DataFrame({"Categoria": list(cat_counts.keys()), "Quantidade": list(cat_counts.values())})
        if not df_cat.empty and df_cat["Quantidade"].sum() > 0:
            st.altair_chart(
                bar_chart_palette(df_cat, "Categoria", "Quantidade", "Categoria", "Quantidade"),
                use_container_width=True,
            )
        else:
            st.info("Sem dados para o gráfico de categorias.")
        st.markdown("</div>", unsafe_allow_html=True)

        # Proporção (100%)
        st.markdown('<div class="section"><h3>Proporção por Categoria (100%)</h3>', unsafe_allow_html=True)
        if not df_cat.empty and df_cat["Quantidade"].sum() > 0:
            st.altair_chart(
                percent_stack(df_cat, "Categoria", "Quantidade", "Categoria", "Percentual (%)"),
                use_container_width=True,
            )
        else:
            st.info("Sem dados para proporção.")
        st.markdown("</div>", unsafe_allow_html=True)

    with col2:
        st.markdown('<div class="section"><h3>Distribuição por Status</h3>', unsafe_allow_html=True)
        raw = count_by_status(bug_tasks)
        df_st = (
            pd.DataFrame({"Status": list(raw.keys()), "Quantidade": list(raw.values())})
            .sort_values("Quantidade", ascending=False)
        )
        if not df_st.empty:
            st.altair_chart(
                bar_chart_with_labels(df_st, "Status", "Quantidade", "Status", "Quantidade"),
                use_container_width=True,
            )
        else:
            st.info("Sem dados para o gráfico de status.")
        st.markdown("</div>", unsafe_allow_html=True)

    st.markdown('<div class="section"><h3>Distribuição por Prioridade</h3>', unsafe_allow_html=True)
    pr_dist = analyze_priority_distribution(bug_tasks)
    df_pr = pd.DataFrame({"Prioridade": list(pr_dist.keys()), "Quantidade": list(pr_dist.values())})
    if not df_pr.empty:
        st.altair_chart(
            bar_chart_with_labels(df_pr, "Prioridade", "Quantidade", "Prioridade", "Quantidade"),
            use_container_width=True,
        )
    else:
        st.info("Sem dados de prioridade.")
    st.markdown("</div>", unsafe_allow_html=True)

# -------- Tendências --------
elif active_tab == "📅 Tendências":
    st.markdown('<div class="section"><h3>Criações por Mês — Linha Temporal</h3>', unsafe_allow_html=True)
    analysis_tasks = bug_tasks if base_choice.startswith("Bugs") else all_tasks
    month_counts = monthly_creation_counts(analysis_tasks)
    if not month_counts.empty:
        df_month = (
            month_counts.rename("Quantidade").to_frame().reset_index().rename(columns={"index": "Mes"})
        )
        df_month["MesTS"] = pd.to_datetime(df_month["Mes"] + "-01", format="%Y-%m-%d", errors="coerce")

        PT = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]
        df_month["MesPT"] = (
            df_month["MesTS"].dt.month.apply(lambda m: PT[m - 1]) + "/" + df_month["MesTS"].dt.year.astype(str)
        )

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
    st.markdown('<div class="section"><h3>Lead time — da criação até produção</h3>', unsafe_allow_html=True)
    df_lead = build_lead_time_df(bug_tasks)
    if df_lead.empty:
        st.info("Nenhuma tarefa com data de chegada em produção encontrada (verifique se há itens em Produção).")
    else:
        lt_days = df_lead["Lead time (dias)"]
        col1, col2, col3 = st.columns(3)
        col1.metric("Itens em produção", len(df_lead))
        col2.metric("Média (dias)", f"{lt_days.mean():.2f}")
        col3.metric("Máximo (dias)", f"{lt_days.max():.2f}")

        st.markdown('<div class="section"><h3>Distribuição do lead time</h3>', unsafe_allow_html=True)
        st.altair_chart(lead_histogram_with_sla(df_lead, "Lead time (dias)", sla=SLA_DIAS, maxbins=20), use_container_width=True)
        st.caption(
            "Obs.: se a tarefa estiver em Produção sem `date_closed`, usamos `date_updated` como aproximação da chegada em produção."
        )

        st.markdown('<div class="section"><h3>Média por mês de chegada em produção</h3>', unsafe_allow_html=True)
        by_month = (
            df_lead.groupby("ProducaoMes", as_index=False)["Lead time (dias)"]
            .mean()
            .rename(columns={"Lead time (dias)": "Média (dias)"})
        )
        if not by_month.empty:
            by_month["MesTS"] = pd.to_datetime(by_month["ProducaoMes"] + "-01", errors="coerce")
            PT = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]
            by_month["MesPT"] = by_month["MesTS"].dt.month.apply(lambda m: PT[m - 1]) + "/" + by_month["MesTS"].dt.year.astype(str)
            st.altair_chart(
                bar_chart_with_labels(by_month, "MesPT", "Média (dias)", "Mês (produção)", "Média (dias)"),
                use_container_width=True,
            )
        else:
            st.info("Sem dados agregados por mês.")

        st.markdown('<div class="section"><h3>Itens com maior lead time</h3>', unsafe_allow_html=True)
        top = df_lead.sort_values("Lead time (dias)", ascending=False).head(30)
        try:
            st.dataframe(
                top[["ID", "Nome", "Criado em", "Produção em", "Lead time (dias)", "URL"]],
                use_container_width=True,
                hide_index=True,
                height=420,
                column_config={"URL": st.column_config.LinkColumn("Link para Tarefa")},
            )
        except Exception:
            st.dataframe(
                top[["ID", "Nome", "Criado em", "Produção em", "Lead time (dias)", "URL"]],
                use_container_width=True,
                hide_index=True,
                height=420,
            )

        # Export (Excel + fallback CSV)
        def download_excel(df: pd.DataFrame, filename: str, sheet_name="dados"):
            buf = io.BytesIO()
            try:
                with pd.ExcelWriter(buf, engine="xlsxwriter") as writer:
                    df.to_excel(writer, index=False, sheet_name=sheet_name)
                    ws = writer.sheets[sheet_name]
                    for i, col in enumerate(df.columns, 1):
                        width = max(12, int(df[col].astype(str).map(len).max()) + 2)
                        ws.set_column(i-1, i-1, min(width, 40))
                st.download_button("📥 Exportar Excel (Lead time)", buf.getvalue(),
                                   file_name=filename, mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                   use_container_width=True)
            except Exception:
                st.download_button("📥 Exportar CSV (Lead time)", df.to_csv(index=False),
                                   file_name=filename.replace(".xlsx",".csv"),
                                   mime="text/csv", use_container_width=True)

        download_excel(df_lead, f"leadtime_clickup_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx")

# -------- Tabela --------
elif active_tab == "📋 Tabela":
    st.markdown('<div class="section"><h3>Lista de Bugs</h3>', unsafe_allow_html=True)
    if bug_tasks:
        rows = []
        for t in bug_tasks:
            rows.append({
                "ID": t.get("id", ""),
                "Nome": t.get("name", ""),
                "Status": safe_get_status(t) or "sem status",
                "Categoria": categorize_status(safe_get_status(t)),
                "Prioridade": safe_get_priority(t) or "não definida",
                "Criado em": formatar_data(t.get("date_created")),
                "Atualizado em": formatar_data(t.get("date_updated")),
                "URL": f"https://app.clickup.com/t/{t.get('id','')}",
            })
        df = pd.DataFrame(rows)

        # Opções atuais
        cat_opts    = sorted(df["Categoria"].dropna().unique().tolist())
        status_opts = sorted(df["Status"].unique().tolist())
        prio_opts   = sorted(df["Prioridade"].unique().tolist())

        # Inicializa / saneia session_state
        if "table_sel_cat" not in st.session_state:
            st.session_state["table_sel_cat"] = [x for x in ["aberto","em andamento","produção"] if x in cat_opts] or cat_opts
        else:
            st.session_state["table_sel_cat"] = [x for x in st.session_state["table_sel_cat"] if x in cat_opts] or cat_opts

        if "table_sel_status" not in st.session_state:
            st.session_state["table_sel_status"] = status_opts
        else:
            st.session_state["table_sel_status"] = [x for x in st.session_state["table_sel_status"] if x in status_opts] or status_opts

        if "table_sel_prio" not in st.session_state:
            st.session_state["table_sel_prio"] = prio_opts
        else:
            st.session_state["table_sel_prio"] = [x for x in st.session_state["table_sel_prio"] if x in prio_opts] or prio_opts

        # Barra de ações: Reset + Busca textual
        cc1, cc2 = st.columns([1,3])
        with cc1:
            if st.button("↺ Resetar filtros", use_container_width=True):
                for k in ["table_sel_cat","table_sel_status","table_sel_prio"]:
                    st.session_state.pop(k, None)
                st.rerun()
        with cc2:
            search = st.text_input("🔎 Buscar por título/ID...", placeholder="Digite parte do nome ou ID")

        # Chips rápidos (toggles) de Categoria
        chip_cols = st.columns(3)
        def _toggle(label, key, default=True):
            # fallback para versões antigas do Streamlit sem toggle
            if hasattr(st, "toggle"):
                return st.toggle(label, value=st.session_state.get(key, default), key=key)
            return st.checkbox(label, value=st.session_state.get(key, default), key=key)
        with chip_cols[0]:
            _toggle("🟡 Abertos", "chip_abertos", True)
        with chip_cols[1]:
            _toggle("🔧 Em andamento", "chip_andamento", True)
        with chip_cols[2]:
            _toggle("🚀 Produção", "chip_prod", True)

        desired = []
        if st.session_state.get("chip_abertos", True):    desired.append("aberto")
        if st.session_state.get("chip_andamento", True):  desired.append("em andamento")
        if st.session_state.get("chip_prod", True):       desired.append("produção")
        if desired:
            st.session_state["table_sel_cat"] = [x for x in desired if x in cat_opts]

        # Widgets (sem default=; quem manda é o session_state)
        c1, c2, c3 = st.columns(3)
        with c1:
            st.multiselect("Categoria", cat_opts, key="table_sel_cat")
        with c2:
            st.multiselect("Status (bruto)", status_opts, key="table_sel_status")
        with c3:
            st.multiselect("Prioridade", prio_opts, key="table_sel_prio")

        sel_cat    = st.session_state["table_sel_cat"]
        sel_status = st.session_state["table_sel_status"]
        sel_prio   = st.session_state["table_sel_prio"]

        mask = (
            df["Categoria"].isin(sel_cat) &
            df["Status"].isin(sel_status) &
            df["Prioridade"].isin(sel_prio)
        )
        fdf = df[mask].copy()

        # Busca textual
        if search:
            s = search.strip()
            if s:
                fdf = fdf[
                    fdf["Nome"].str.contains(s, case=False, na=False) |
                    fdf["ID"].str.contains(s, case=False, na=False)
                ]

        try:
            st.dataframe(
                fdf,
                use_container_width=True,
                hide_index=True,
                height=460,
                column_config={"URL": st.column_config.LinkColumn("Link para Tarefa")},
            )
        except Exception:
            st.dataframe(fdf, use_container_width=True, hide_index=True, height=460)

        # Export (Excel + fallback CSV)
        def download_excel(df: pd.DataFrame, filename: str, sheet_name="dados"):
            buf = io.BytesIO()
            try:
                with pd.ExcelWriter(buf, engine="xlsxwriter") as writer:
                    df.to_excel(writer, index=False, sheet_name=sheet_name)
                    ws = writer.sheets[sheet_name]
                    for i, col in enumerate(df.columns, 1):
                        width = max(12, int(df[col].astype(str).map(len).max()) + 2)
                        ws.set_column(i-1, i-1, min(width, 40))
                st.download_button("📥 Exportar Excel", buf.getvalue(),
                                   file_name=filename, mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                   use_container_width=True)
            except Exception:
                st.download_button("📥 Exportar CSV", df.to_csv(index=False),
                                   file_name=filename.replace(".xlsx",".csv"),
                                   mime="text/csv", use_container_width=True)

        download_excel(fdf, f"bugs_clickup_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx")
    else:
        st.info("Nenhum bug encontrado com os filtros atuais.")