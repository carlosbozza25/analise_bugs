# main.py
# Streamlit ClickUp — Dashboard de Bugs (tema-aware) usando o DB do poller
# - Lê transições e snapshot do SQLite (.data/app.db) via storage.py
# - Agora com identificação de PRODUTO via etiquetas e filtro global por produto
# - Abas: Visão geral, Tendências, Lead time, 📸 Snapshot, 📋 Tabela

import os
import time
import unicodedata
import logging
from dataclasses import dataclass
from typing import Optional, List, Dict, Any

from datetime import datetime, date, time as dtime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st
import altair as alt

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ==== Compat: aceita width="stretch" em versões antigas do Streamlit ====
try:
    import inspect
    _orig_altair_chart = st.altair_chart

    def _altair_chart_compat(chart, *args, **kwargs):
        if kwargs.pop("width", None) == "stretch":
            kwargs["use_container_width"] = True
        return _orig_altair_chart(chart, *args, **kwargs)

    if "width" not in inspect.signature(st.altair_chart).parameters:
        st.altair_chart = _altair_chart_compat
except Exception:
    pass

# ==== LOGGING ====
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ==== CONFIG ====
CLICKUP_TOKEN   = os.getenv("CLICKUP_TOKEN", "")
BACKLOG_LIST_ID = os.getenv("BACKLOG_LIST_ID", "")
BASE_URL = "https://api.clickup.com/api/v2"

APP_DATA_DIR = os.getenv("APP_DATA_DIR", ".data")
os.makedirs(APP_DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(APP_DATA_DIR, "app.db")

# ==== Integração com o armazenamento do poller (SQLite) ====
import storage  # seu storage.py

# Timezone do app
TZ = ZoneInfo("America/Sao_Paulo")

def to_month_str(dt_series: pd.Series) -> pd.Series:
    s = pd.to_datetime(dt_series, utc=True, errors="coerce")
    s = s.dt.tz_convert(TZ).dt.tz_localize(None)
    return s.dt.to_period("M").astype(str)

def resolve_clickup_token() -> str:
    try:
        tok = st.secrets["CLICKUP_TOKEN"]
        if tok:
            return tok
    except Exception:
        pass
    return os.getenv("CLICKUP_TOKEN", "")

# ===================== NORMALIZAÇÃO / CATEGORIAS =====================
@lru_cache(maxsize=4096)
def _norm_cached(s: Optional[str]) -> str:
    if not s:
        return ""
    s = s.strip().lower()
    s = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in s if not unicodedata.combining(ch))

STATUS_MAP: Dict[str, str] = {}
for x in ["fila novas demandas", "erros com impacto", "erros sem impacto", "pre sprint", "sprint"]:
    STATUS_MAP[_norm_cached(x)] = "aberto"
for x in ["backlog", "backlog com requisitos", "design", "backlog com estimativa", "impedimentos"]:
    STATUS_MAP[_norm_cached(x)] = "ignorado"
for x in ["fazendo", "code review", "homologacao", "homologação", "testado"]:
    STATUS_MAP[_norm_cached(x)] = "em andamento"
for x in ["prod - em acompanhamento", "closed", "produção", "closed - em produção",
          "em produção", "closed - production", "production", "prod"]:
    STATUS_MAP[_norm_cached(x)] = "produção"

def categorize_status(raw_status: Optional[str]) -> Optional[str]:
    ns = _norm_cached(raw_status)
    return STATUS_MAP.get(ns)

# ===================== PRODUTOS (via etiquetas) =====================
# Produtos válidos (match pelo nome exato da etiqueta, ignorando acentos/caixa)
PRODUCTS = [
    "azul controle",
    "financeiro completo",
    "app health web",
    "app health mobile",
    "comercial",
    "vizi",
]
_PRODUCT_KEYS = {_norm_cached(p): p for p in PRODUCTS}  # normalizado -> label original

def _match_product_tag(task: Dict[str, Any]) -> str:
    """Retorna o nome do produto com base nas tags. Se não houver, 'não definido'."""
    tags = task.get("tags") or []
    for t in tags:
        name = _norm_cached((t.get("name") or ""))
        if name in _PRODUCT_KEYS:
            return _PRODUCT_KEYS[name]
    return "não definido"

# ===================== HELPERS DE DATA =====================
def ms_from_date(d: date, end_of_day=False) -> int:
    if end_of_day:
        dt = datetime.combine(d, dtime(23, 59, 59, 999000)).replace(tzinfo=TZ)
    else:
        dt = datetime.combine(d, dtime(0, 0, 0, 0)).replace(tzinfo=TZ)
    return int(dt.timestamp() * 1000)

def _eod_ms(d: date) -> int:
    return ms_from_date(d, end_of_day=True)

def _i(x: Any) -> Optional[int]:
    try:
        return int(x) if x is not None and str(x).strip() != "" else None
    except Exception:
        return None

def _fmt(ms: Optional[int]) -> str:
    if not ms:
        return "Não informada"
    try:
        return datetime.fromtimestamp(int(ms)/1000, tz=TZ).strftime("%d/%m/%Y %H:%M")
    except Exception:
        return "Data inválida"

def _normalize_epoch_to_ms(s: pd.Series) -> pd.Series:
    s = pd.to_numeric(s, errors="coerce")
    mask_ns = s > 1e16
    s = s.where(~mask_ns, (s / 1_000_000.0).round())
    mask_us = (s > 1e13) & (s <= 1e16)
    s = s.where(~mask_us, (s / 1_000.0).round())
    mask_s = (s >= 1e9) & (s < 1e11)
    s = s.where(~mask_s, (s * 1_000.0).round())
    LO, HI = 946_684_800_000, 4_102_444_800_000
    s = s.mask((s < LO) | (s > HI))
    return s.astype("Int64")

# ===================== PRIORIDADE =====================
PRIOR_MAP = {
    "urgent":"ALTA", "high":"ALTA", "alta":"ALTA",
    "medium":"MÉDIA", "normal":"MÉDIA", "média":"MÉDIA", "medium-high":"MÉDIA",
    "low":"BAIXA", "baixa":"BAIXA"
}
def _priority_label(raw: Optional[str]) -> str:
    return PRIOR_MAP.get((raw or "").lower(), "NÃO DEFINIDA")

# ===================== DATACLASS DE NORMALIZAÇÃO =====================
@dataclass
class TaskNorm:
    id: str
    name: str
    status_raw: str
    categoria: Optional[str]
    prioridade: str
    date_created: Optional[int]
    date_updated: Optional[int]
    date_closed: Optional[int]
    prod_ms: Optional[int]
    url: str
    is_bug: bool
    is_noimp: bool
    produto: str  # <<< NOVO

    @staticmethod
    def _has_tag(task: Dict[str, Any], tag_name: str) -> bool:
        tn = (tag_name or "").lower()
        return any((t.get("name") or "").lower() == tn for t in task.get("tags", []))

    @staticmethod
    def _status_raw(task: Dict[str, Any]) -> str:
        stt = task.get("status")
        return (stt.get("status") or "").lower() if isinstance(stt, dict) else ""

    @staticmethod
    def _priority_raw(task: Dict[str, Any]) -> str:
        pr = task.get("priority")
        return (pr.get("priority") or "").lower() if isinstance(pr, dict) else ""

    @classmethod
    def from_raw(cls, t: Dict[str, Any]) -> "TaskNorm":
        sraw = cls._status_raw(t)
        cat  = categorize_status(sraw)
        created = _i(t.get("date_created"))
        updated = _i(t.get("date_updated"))
        closed  = _i(t.get("date_closed"))
        prod = None
        if cat == "produção":
            prod = closed if closed else updated

        return cls(
            id=t.get("id",""),
            name=t.get("name",""),
            status_raw=sraw or "sem status",
            categoria=cat,
            prioridade=_priority_label(cls._priority_raw(t)),
            date_created=created,
            date_updated=updated,
            date_closed=closed,
            prod_ms=prod,
            url=f"https://app.clickup.com/t/{t.get('id','')}",
            is_bug=cls._has_tag(t, "bug"),
            is_noimp=cls._has_tag(t, "bug sem impacto"),
            produto=_match_product_tag(t),  # <<< NOVO
        )

# ===================== BUILD DF =====================
def build_tasks_df(tasks: List[Dict[str, Any]]) -> pd.DataFrame:
    if not tasks:
        return pd.DataFrame(columns=[
            "id","name","status_raw","categoria","prioridade",
            "date_created","date_updated","date_closed","prod_ms",
            "created_dt","updated_dt","closed_dt",
            "is_bug","is_noimp","produto","url"
        ])
    items = [TaskNorm.from_raw(t) for t in tasks]
    df = pd.DataFrame([{
        "id": x.id,
        "name": x.name,
        "status_raw": x.status_raw,
        "categoria": x.categoria,
        "prioridade": x.prioridade,
        "date_created": x.date_created,
        "date_updated": x.date_updated,
        "date_closed":  x.date_closed,
        "prod_ms": x.prod_ms,
        "is_bug": x.is_bug,
        "is_noimp": x.is_noimp,
        "produto": x.produto,  # <<< NOVO
        "url": x.url,
    } for x in items])

    for col in ("date_created", "date_updated", "date_closed", "prod_ms"):
        if col in df.columns:
            df[col] = _normalize_epoch_to_ms(df[col])

    for src, dst in (("date_created", "created_dt"),
                     ("date_updated", "updated_dt"),
                     ("date_closed", "closed_dt")):
        s = pd.to_datetime(df[src], unit="ms", errors="coerce", utc=True)
        df[dst] = s.dt.tz_convert(TZ)

    return df

# ===================== SNAPSHOT / LEAD TIME =====================
def build_lead_time_df_from_df(base_df: pd.DataFrame) -> pd.DataFrame:
    df = base_df.copy()
    df = df[(df["prod_ms"].notna()) & (df["date_created"].notna()) & (df["prod_ms"] >= df["date_created"])]
    if df.empty:
        return pd.DataFrame(columns=["ID","Nome","Criado em","Produção em","Lead time (dias)","URL","ProducaoMes","Produto"])
    delta_days = (df["prod_ms"] - df["date_created"]) / (1000*86400)
    out = pd.DataFrame({
        "ID": df["id"],
        "Nome": df["name"],
        "Criado em": df["date_created"].map(_fmt),
        "Produção em": df["prod_ms"].map(_fmt),
        "Lead time (dias)": delta_days.round(2),
        "URL": df["url"],
        "Produto": df["produto"],  # <<< NOVO
    })
    out["ProducaoMes"] = to_month_str(pd.to_datetime(df["prod_ms"], unit="ms", utc=True, errors="coerce"))
    return out

def snapshot_subset(df_base: pd.DataFrame, end_ms: int) -> pd.DataFrame:
    if df_base.empty:
        return df_base.copy()
    return df_base[df_base["date_created"].fillna(-1).le(end_ms)].copy()

# ===================== CLICKUP API =====================
def _build_date_filter_params(field, start_ms, end_ms):
    params = {}
    if field == "created":
        if start_ms is not None: params["date_created_gt"] = start_ms
        if end_ms is not None:   params["date_created_lt"] = end_ms
    else:
        if start_ms is not None: params["date_updated_gt"] = start_ms
        if end_ms is not None:   params["date_updated_lt"] = end_ms
    return params

def _session(token: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Authorization": token,
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
    })
    retry = Retry(
        total=5, backoff_factor=0.5,
        status_forcelist=[408, 425, 429, 500, 502, 503, 504],
        allowed_methods={"GET"},
        raise_on_status=False,
    )
    s.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=32))
    return s

@st.cache_data(show_spinner=False, ttl=300)
def fetch_tasks_with_paging(
    list_id, field, start_ms, end_ms, token_snapshot, _page_limit=200
):
    if not list_id or not token_snapshot:
        return []

    def do_paged_request(use_filters: bool) -> list:
        tasks = []
        page = 0
        with _session(token_snapshot) as sess:
            while True:
                params = {
                    "include_closed": "true",
                    "subtasks": "true",
                    "archived": "false",
                    "page": page,
                    "page_size": 100,
                }
                if use_filters and (start_ms is not None or end_ms is not None):
                    params.update(_build_date_filter_params(field, start_ms, end_ms))

                r = sess.get(f"{BASE_URL}/list/{list_id}/task", params=params, timeout=(5, 20))

                if r.status_code == 401:
                    raise PermissionError("Token inválido ou expirado (401).")
                if r.status_code == 403:
                    raise PermissionError("Acesso negado ao List (403). Verifique permissões e List ID.")
                try:
                    r.raise_for_status()
                except requests.HTTPError:
                    raise RuntimeError(f"Erro da API ClickUp {r.status_code}: {r.text[:200]}")

                data = r.json()
                batch = data.get("tasks", []) or []
                tasks.extend(batch)
                logging.info("clickup_page list=%s field=%s page=%s batch=%s elapsed=%.3fs",
                             list_id, field, page, len(batch), r.elapsed.total_seconds())
                if len(batch) < 100 or page >= _page_limit:
                    break
                page += 1
        return tasks

    use_filters = (start_ms is not None or end_ms is not None)
    t0 = time.perf_counter()
    tasks = do_paged_request(use_filters=use_filters)

    if tasks:
        tasks = list({t.get("id"): t for t in tasks}.values())

    logging.info(f"clickup_fetch list={list_id} field={field} tasks={len(tasks)} in {(time.perf_counter()-t0):.2f}s")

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

# ===================== Persistência local (via DB do poller) =====================
IN_PROGRESS_CATS = {"em andamento"}

def load_last_status_df() -> pd.DataFrame:
    """Snapshot atual (tabela last_status do DB)."""
    try:
        return storage.load_last_status_df(DB_PATH)
    except Exception:
        return pd.DataFrame(columns=["id", "status_raw", "date_updated"])

def load_transitions_log() -> pd.DataFrame:
    """Histórico de transições (tabela transitions do DB)."""
    try:
        return storage.load_transitions_df(DB_PATH)
    except Exception:
        return pd.DataFrame(columns=["id","ts_ms","from_status","to_status"])

def collect_category_entries_df(task_ids: List[str] | None, start_ms: int, end_ms: int, target_cat: str) -> pd.DataFrame:
    log = load_transitions_log()
    if log.empty:
        return pd.DataFrame(columns=["id","ts_ms","from_status","to_status","to_cat"])

    if task_ids:
        ids = pd.Series(task_ids, dtype="string").dropna().unique()
        log = log[log["id"].astype("string").isin(ids)]

    from_cat = log["from_status"].astype("string").map(lambda s: categorize_status(str(s)) if pd.notna(s) else None)
    to_cat   = log["to_status"].astype("string").map(lambda s: categorize_status(str(s)) if pd.notna(s) else None)

    log = log.assign(from_cat=from_cat, to_cat=to_cat)
    log = log[(log["to_cat"] == target_cat) & (log["from_cat"] != target_cat)].copy()

    s = pd.to_numeric(log["ts_ms"], errors="coerce").dropna().astype("int64")
    mask = (s >= int(start_ms)) & (s <= int(end_ms))
    log = log.loc[mask]

    out = log[["id","ts_ms","from_status","to_status","to_cat"]].copy()
    out["id"] = out["id"].astype("string")
    out["ts_ms"] = pd.to_numeric(out["ts_ms"], errors="coerce").astype("Int64")
    return out

# ===================== UI: ESTILO / THEME =====================
st.set_page_config(page_title="ClickUp Bugs Dashboard", page_icon="🐛", layout="wide")

def _hex2rgb(h: str):
    h = (h or "#ffffff").lstrip("#")
    if len(h) == 3: h = "".join(c*2 for c in h)
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))

def _rel_luma(hex_color: str) -> float:
    r, g, b = [c / 255.0 for c in _hex2rgb(hex_color)]
    def _lin(x): return x/12.92 if x <= 0.04045 else ((x+0.055)/1.055)**2.4
    R, G, B = _lin(r), _lin(g), _lin(b)
    return 0.2126*R + 0.7152*G + 0.0722*B

BG = st.get_option("theme.backgroundColor") or ("#0E1117" if (st.get_option("theme.base") or "").lower() == "dark" else "#FFFFFF")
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

@alt.theme.register("st_theme", enable=True)
def st_theme():
    return alt.theme.ThemeConfig({
        "config": {
            "view": {"stroke": None, "fill": CHART_BG},
            "axis": {
                "labelColor": AXIS_COLOR, "titleColor": AXIS_COLOR,
                "gridColor": GRID_COLOR,  "domainColor": AXIS_COLOR, "tickColor": AXIS_COLOR,
            },
            "legend": {"labelColor": AXIS_COLOR, "titleColor": AXIS_COLOR},
        }
    })

kpi_value_color = "#F8FAFC" if IS_DARK else "#0F172A"
kpi_label_color = "#CBD5E1" if IS_DARK else "#475569"
section_border  = "rgba(71,85,105,.35)" if IS_DARK else "rgba(71,85,105,.25)"
BG_MIX = ("linear-gradient(180deg, rgba(255,255,255,0.06), rgba(255,255,255,0.03))"
          if IS_DARK else "linear-gradient(180deg, rgba(15,18,32,0.04), rgba(15,18,32,0.02))")

st.markdown(f"""
<style>
.block-container {{ padding-top: 0.8rem; }}
.kpi-grid{{ display:grid; grid-auto-rows:1fr; grid-template-columns: repeat(4, minmax(200px, 1fr)); gap:14px; margin:10px 0 18px; }}
@media (max-width: 1200px){{ .kpi-grid{{ grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); }} }}
.kpi-card{{ position:relative; border:1px solid rgba(148,163,184,.28); border-radius:16px; padding:16px 16px 14px; background:{BG_MIX};
           overflow:hidden; box-shadow:0 6px 20px rgba(2,6,23,.16); transition: transform .12s ease, box-shadow .12s ease; }}
.kpi-card:hover{{ transform: translateY(-2px); box-shadow: 0 10px 26px rgba(2,6,23,.24); }}
.kpi-card:before{{ content:""; position:absolute; inset:0 0 auto 0; height:4px; background:{PRIMARY}; }}
.kpi-icon{{ font-size:18px; opacity:.9; position:absolute; right:12px; top:10px; }}
.kpi-value{{ font-size:30px; font-weight:800; line-height:1.1; margin-top:8px; color:{kpi_value_color}; }}
.kpi-label{{ font-size:12px; color:{kpi_label_color}; margin-top:2px; }}
.section {{ border: 1px dashed {section_border}; border-radius:14px; padding:14px; margin-bottom:14px; }}
.section h3 {{ margin-top:0; }}
.section .stDataFrame {{ height: 420px !important; }}
</style>
""", unsafe_allow_html=True)

# ===================== SIDEBAR =====================
with st.sidebar:
    st.subheader("Configuração & Filtros")
    with st.form("busca_clickup"):
        token_pre = resolve_clickup_token()
        if not token_pre:
            token_ui = st.text_input(
                "CLICKUP_TOKEN",
                type="password",
                value="",
                help="Recomendado: configure em .streamlit/secrets.toml ou env var."
            )
        else:
            token_ui = token_pre
            st.caption("🔒 Token carregado de secrets/ambiente")

        list_id_ui = st.text_input("BACKLOG_LIST_ID", value=BACKLOG_LIST_ID)

        field_key = "created"
        st.caption("📅 Campo base: **Criação** (fixo)")
        st.caption("🗓️ Período: **Histórico completo** (sem filtro de datas)")

        btn = st.form_submit_button("🔎 Buscar", width="stretch")

# ===================== CABEÇALHO & GUARDAS =====================
st.title("ClickUp — Dashboard de Bugs")
if not token_ui or not list_id_ui:
    st.info("Preencha o token e o BACKLOG_LIST_ID e clique em **🔎 Buscar**.")
    st.stop()

# ===================== BUSCA (sem gravar transições aqui) =====================
if btn:
    start_ms = None
    end_ms = None
    periodo_txt = "Histórico completo"

    with st.spinner("Consultando ClickUp…"):
        try:
            fetch_field = "updated" if field_key == "producao" else field_key
            all_tasks = fetch_tasks_with_paging(
                list_id=list_id_ui,
                field=fetch_field,
                start_ms=start_ms,
                end_ms=end_ms,
                token_snapshot=token_ui.strip(),
            )
        except (PermissionError, RuntimeError) as err:
            st.error(str(err))
            st.stop()

    df_all = build_tasks_df(all_tasks)
    df_bug = df_all[(df_all["is_bug"]) & (df_all["categoria"].ne("ignorado"))].copy()
    df_noimp = df_all[(df_all["is_noimp"]) & (df_all["categoria"].ne("ignorado"))].copy()

    st.session_state.pop("df_delivered", None)
    st.session_state.pop("delivered_period_txt", None)
    st.session_state.pop("delivered_count", None)

    st.session_state["df_all"]   = df_all
    st.session_state["df_bug"]   = df_bug
    st.session_state["df_noimp"] = df_noimp
    st.session_state["periodo_txt"] = periodo_txt
    st.session_state["base_choice"] = st.session_state.get("base_choice", "Bugs (com filtros acima)")
    st.session_state["token_ui"]    = token_ui.strip()
    if "snap_tags" not in st.session_state:
        st.session_state["snap_tags"] = ["bug", "bug sem impacto"]

    # reset de filtros (mantém aba ativa)
    for k in list(st.session_state.keys()):
        if k.endswith(("_cat", "_status", "_prio", "_search", "_ab", "_and", "_prod", "_tag")) or k in ("tbl_tag","prod_filter"):
            st.session_state.pop(k, None)

    st.toast(f"Consulta concluída: {len(df_bug)} com impacto • {len(df_noimp)} sem impacto.", icon="✅")

# usa os dados guardados (se existirem)
df_all   = st.session_state.get("df_all")
df_bug   = st.session_state.get("df_bug")
df_noimp = st.session_state.get("df_noimp", pd.DataFrame())
periodo_txt = st.session_state.get("periodo_txt", "—")
base_choice = st.session_state.get("base_choice", "Bugs (com filtros acima)")

if df_all is None or df_bug is None:
    st.info("Use os filtros à esquerda e clique em **🔎 Buscar**.")
    st.stop()

# ===================== FILTRO GLOBAL POR PRODUTO =====================
prod_opts = ["não definido"] + [p for p in PRODUCTS]
sel_products = st.multiselect(
    "Filtrar por produto (global)",
    options=prod_opts,
    default=prod_opts,
    key="prod_filter",
    help="O filtro afeta todas as abas."
)

def _by_prod(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return df
    return df[df["produto"].isin(sel_products)].copy()

df_all = _by_prod(df_all)
df_bug = _by_prod(df_bug)
df_noimp = _by_prod(df_noimp)

# ===================== Gráficos helpers (Altair) =====================
def bar_chart_with_labels(df: pd.DataFrame, x_col: str, y_col: str, x_title: str, y_title: str, height: int = 320, sort="-y"):
    if df.empty: return alt.Chart(pd.DataFrame({"v":[]})).mark_text()
    y_max = float(df[y_col].max()) if not df.empty else 0.0
    y_top = (y_max if y_max > 0 else 1.0) * 1.15
    base = alt.Chart(df).encode(
        x=alt.X(f"{x_col}:N", title=x_title, sort=sort),
        y=alt.Y(f"{y_col}:Q", title=y_title, scale=alt.Scale(domain=[0, y_top])),
        tooltip=[x_col, alt.Tooltip(y_col, format=",.0f")]
    )
    bars = base.mark_bar()
    text = base.mark_text(dy=-8, fontSize=25, fontWeight=700,
                          stroke="rgba(0,0,0,0.95)", strokeWidth=1)\
             .encode(text=alt.Text(f"{y_col}:Q", format=",.0f"), color=alt.value("#FAFAFA"))\
             .transform_filter(f"datum['{y_col}'] > 0")
    return (bars + text).properties(height=height, padding={"top": 12}).configure_view(stroke=None).configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def hbar_chart_with_labels(df: pd.DataFrame, cat_col: str, val_col: str, cat_title: str, val_title: str, height: int = 360):
    if df.empty: return alt.Chart(pd.DataFrame({"v":[]})).mark_text()
    df = df.copy(); df[val_col] = pd.to_numeric(df[val_col], errors="coerce").fillna(0)
    order = df.sort_values(val_col, ascending=False)[cat_col].tolist()
    x_max = float(df[val_col].max()) if not df.empty else 0.0
    x_top = (x_max if x_max > 0 else 1.0) * 1.15
    base = alt.Chart(df).encode(
        y=alt.Y(f"{cat_col}:N", sort=order, title=cat_title),
        x=alt.X(f"{val_col}:Q", title=val_title, scale=alt.Scale(domain=[0, x_top])),
        tooltip=[cat_col, alt.Tooltip(val_col, format=",.0f")]
    )
    bars = base.mark_bar()
    text = base.mark_text(align='left', dx=6, fontSize=25, fontWeight=700,
                          stroke="rgba(0,0,0,0.95)", strokeWidth=1)\
             .encode(text=alt.Text(f"{val_col}:Q", format=",.0f"), color=alt.value("#FAFAFA"))\
             .transform_filter(f"datum['{val_col}'] > 0")
    return (bars + text).properties(height=height, padding={"right": 12}).configure_view(stroke=None).configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def line_chart_months_with_labels_pt(df_month_ts: pd.DataFrame, x_cat: str, order_col: str, y_col: str,
                                     x_title: str, y_title: str, height: int = 340):
    if df_month_ts.empty: return alt.Chart(pd.DataFrame({"v":[]})).mark_text()
    y_max = float(df_month_ts[y_col].max()) if not df_month_ts.empty else 0.0
    y_top = (y_max if y_max > 0 else 1.0) * 1.15
    base = alt.Chart(df_month_ts).encode(
        x=alt.X(f"{x_cat}:N", sort=alt.SortField(field=order_col, order="ascending"), title=x_title),
        y=alt.Y(f"{y_col}:Q", title=y_title, scale=alt.Scale(domain=[0, y_top])),
        tooltip=[x_cat, alt.Tooltip(y_col, format=",.0f")]
    )
    line = base.mark_line(point=True)
    text = base.mark_text(dy=-10, fontSize=25, fontWeight=700,
                          stroke="rgba(0,0,0,0.95)", strokeWidth=1)\
             .encode(text=alt.Text(f"{y_col}:Q", format=",.0f"), color=alt.value("#FAFAFA"))\
             .transform_filter(f"datum['{y_col}'] > 0")
    return (line + text).properties(height=height, padding={"top": 16}).configure_view(stroke=None).configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

def lead_histogram_chart(df: pd.DataFrame, value_col: str = "Lead time (dias)", maxbins: int = 20, height: int = 320):
    if df.empty: return alt.Chart(pd.DataFrame({"v":[]})).mark_text()
    s = pd.to_numeric(df[value_col], errors="coerce").dropna()
    counts = pd.cut(s, bins=maxbins).value_counts()
    ymax = int(counts.max()) if not counts.empty else 1
    y_top = ymax * 1.15
    base = (alt.Chart(df)
        .transform_bin(as_="bin", field=value_col, bin=alt.Bin(maxbins=maxbins))
        .transform_aggregate(count="count()", groupby=["bin", "bin_end"])
        .transform_calculate(mid="(datum.bin + datum.bin_end) / 2")
        .encode(tooltip=[alt.Tooltip("count:Q", title="Quantidade"),
                         alt.Tooltip("bin:Q", title="Início bin"),
                         alt.Tooltip("bin_end:Q", title="Fim bin")]))
    bars = base.mark_bar().encode(
        x=alt.X("bin:Q", bin="binned", title="Lead time (dias)"),
        x2="bin_end:Q",
        y=alt.Y("count:Q", title="Quantidade", scale=alt.Scale(domain=[0, y_top])),
    )
    text = (alt.Chart(df)
        .transform_bin(as_="bin", field=value_col, bin=alt.Bin(maxbins=maxbins))
        .transform_aggregate(count="count()", groupby=["bin", "bin_end"])
        .transform_calculate(mid="(datum.bin + datum.bin_end) / 2")
        .mark_text(dy=-8, fontSize=25, fontWeight=700,
                   stroke="rgba(0,0,0,0.95)", strokeWidth=1)
        .encode(x=alt.X("mid:Q"), y=alt.Y("count:Q"),
                text=alt.Text("count:Q"), color=alt.value("#FAFAFA"))
        .transform_filter("datum['count'] > 0"))
    return (bars + text).properties(height=height, padding={"top": 12}).configure_view(stroke=None).configure_axis(labelFontSize=12, titleFontSize=12, grid=True)

# ===================== Tabela reutilizável =====================
def render_task_table(df_base: pd.DataFrame, key_prefix: str, titulo: str):
    st.markdown(f'<div class="section"><h3>{titulo}</h3>', unsafe_allow_html=True)
    if df_base.empty:
        st.info("Sem dados para os filtros atuais."); st.markdown('</div>', unsafe_allow_html=True); return

    df = pd.DataFrame({
        "ID": df_base["id"], "Nome": df_base["name"], "Produto": df_base["produto"],
        "Status": df_base["status_raw"], "Categoria": df_base["categoria"], "Prioridade": df_base["prioridade"],
        "Criado em": df_base["date_created"].map(_fmt), "Atualizado em": df_base["date_updated"].map(_fmt),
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
        if st.button("↺ Resetar filtros", width="stretch", key=f"{key_prefix}_reset"):
            for k in [f"{key_prefix}_cat", f"{key_prefix}_status", f"{key_prefix}_prio", f"{key_prefix}_search",
                      f"{key_prefix}_ab", f"{key_prefix}_and", f"{key_prefix}_prod"]:
                st.session_state.pop(k, None)
            st.rerun()
    with cc2:
        search = st.text_input("🔎 Buscar por título/ID...", key=f"{key_prefix}_search", placeholder="Digite parte do nome ou ID")

    chip_cols = st.columns(3)
    def _toggle(label, key, default=True):
        if hasattr(st, "toggle"): return st.toggle(label, value=st.session_state.get(key, default), key=key)
        return st.checkbox(label, value=st.session_state.get(key, default), key=key)
    with chip_cols[0]: _toggle("🟡 Abertos", f"{key_prefix}_ab", True)
    with chip_cols[1]: _toggle("🔧 Em andamento", f"{key_prefix}_and", True)
    with chip_cols[2]: _toggle("🚀 Produção", f"{key_prefix}_prod", True)

    desired = []
    if st.session_state.get(f"{key_prefix}_ab", True):   desired.append("aberto")
    if st.session_state.get(f"{key_prefix}_and", True):  desired.append("em andamento")
    if st.session_state.get(f"{key_prefix}_prod", True): desired.append("produção")
    if desired: st.session_state[f"{key_prefix}_cat"] = [x for x in desired if x in cat_opts]

    c1, c2, c3 = st.columns(3)
    with c1: st.multiselect("Categoria", cat_opts, key=f"{key_prefix}_cat")
    with c2: st.multiselect("Status (bruto)", status_opts, key=f"{key_prefix}_status")
    with c3: st.multiselect("Prioridade", prio_opts, key=f"{key_prefix}_prio")

    sel_cat    = st.session_state[f"{key_prefix}_cat"]
    sel_status = st.session_state[f"{key_prefix}_status"]
    sel_prio   = st.session_state[f"{key_prefix}_prio"]

    mask = (df["Categoria"].isin(sel_cat) & df["Status"].isin(sel_status) & df["Prioridade"].isin(sel_prio))
    fdf = df[mask].copy()
    if search and search.strip():
        s = search.strip()
        fdf = fdf[fdf["Nome"].str.contains(s, case=False, na=False) | fdf["ID"].str.contains(s, case=False, na=False)]

    tcol, dcol = st.columns([1, 2])
    with tcol: st.metric("Total filtrado", len(fdf))
    with dcol:
        csv = fdf.to_csv(index=False).encode("utf-8-sig")
        st.download_button("⬇️ Exportar CSV filtrado", data=csv, file_name=f"{key_prefix}_bugs.csv",
                           mime="text/csv", width="stretch", key=f"{key_prefix}_download")

    st.dataframe(
        fdf, width="stretch", hide_index=True, height=460,
        column_config={
            "Nome": st.column_config.TextColumn("Nome", width="medium"),
            "URL": st.column_config.LinkColumn("Link para Tarefa"),
            "Produto": st.column_config.TextColumn("Produto", width="small"),
        }
    )
    st.markdown('</div>', unsafe_allow_html=True)

# ===================== Navegação =====================
nav_options = ["📊 Visão geral", "📅 Tendências", "⏱️ Lead time", "📸 Snapshot", "📋 Tabela"]
_active_default = st.session_state.get("active_tab", nav_options[0])
if _active_default not in nav_options:
    _active_default = nav_options[0]

active_tab = st.radio("Seção", nav_options, index=nav_options.index(_active_default),
                      horizontal=True, key="active_tab", label_visibility="collapsed")

# -------- Visão geral --------
if active_tab == "📊 Visão geral":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()
    
    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    def _sumarizar_grupo(df_group: pd.DataFrame):
        if df_group is None or df_group.empty:
            return dict(aberto=0, fazendo=0, code=0, homolog=0, testado=0)
        sraw = df_group["status_raw"].astype(str).str.lower()
        cat  = (df_group["categoria"] if "categoria" in df_group else pd.Series([], dtype="string"))
        aberto  = int((cat == "aberto").sum())
        fazendo = int((sraw == "fazendo").sum())
        code    = int((sraw == "code review").sum())
        homolog = int(sraw.isin(["homologacao", "homologação"]).sum())
        testado = int((sraw == "testado").sum())
        return dict(aberto=aberto, fazendo=fazendo, code=code, homolog=homolog, testado=testado)

    def _cards_html_row(metrics, title=None):
        title_html = f"<h3 style='margin-bottom: 10px;'>{title}</h3>" if title else ""
        return f'''
        <div class="section" style="margin-bottom: 30px;">
          {title_html}
          <div class="kpi-grid" style="grid-template-columns: repeat(5, minmax(160px, 1fr)); gap: 20px;">
            <div class="kpi-card"><div class="kpi-icon">🟡</div>
              <div class="kpi-value">{metrics["aberto"]}</div><div class="kpi-label">Abertos</div>
            </div>
            <div class="kpi-card"><div class="kpi-icon">🔧</div>
              <div class="kpi-value">{metrics["fazendo"]}</div><div class="kpi-label">Fazendo</div>
            </div>
            <div class="kpi-card"><div class="kpi-icon">🔍</div>
              <div class="kpi-value">{metrics["code"]}</div><div class="kpi-label">Code review</div>
            </div>
            <div class="kpi-card"><div class="kpi-icon">🧪</div>
              <div class="kpi-value">{metrics["homolog"]}</div><div class="kpi-label">Homologação</div>
            </div>
            <div class="kpi-card"><div class="kpi-icon">✅</div>
              <div class="kpi-value">{metrics["testado"]}</div><div class="kpi-label">Testado</div>
            </div>
          </div>
        </div>
        '''

    # Totalizadores gerais (após filtro por produto)
    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    m_total = _sumarizar_grupo(df_all_bugs)
    st.markdown(_cards_html_row(m_total, title="Totalizadores gerais (após filtro por produto)"), unsafe_allow_html=True)

    # Separação por tipo
    m_imp = _sumarizar_grupo(df_bug)
    m_ni  = _sumarizar_grupo(df_noimp)
    st.markdown(_cards_html_row(m_imp, title="Bugs com impacto"), unsafe_allow_html=True)
    st.markdown(_cards_html_row(m_ni, title="Bugs sem impacto"), unsafe_allow_html=True)


    # ===================== NOVO: KPIs detalhados por produto =====================
    def _stage_bucket_from_cols(sraw: pd.Series, cat: pd.Series) -> pd.Series:
        s = sraw.astype(str).str.lower().fillna("")
        c = (cat.astype(str).str.lower().fillna(""))
        out = pd.Series(pd.NA, index=s.index, dtype="string")

        out = out.mask(c.eq("aberto"), "Abertos")
        out = out.mask(s.eq("fazendo"), "Fazendo")
        out = out.mask(s.eq("code review"), "Code review")
        out = out.mask(s.isin(["homologacao", "homologação"]), "Homologação")
        out = out.mask(s.eq("testado"), "Testado")
        # fallback: se nada bateu, usa categoria como "outros" (não entra nos cartões principais)
        out = out.fillna("Outros")
        return out

    def _kpi_table_by_product(df_src: pd.DataFrame) -> pd.DataFrame:
        if df_src.empty:
            return pd.DataFrame(columns=[
                "Produto", "Com impacto", "Sem impacto", "Abertos", "Fazendo", "Code review", "Homologação", "Testado"
            ])
        tmp = df_src.copy()
        tmp["Estágio"] = _stage_bucket_from_cols(tmp["status_raw"], tmp["categoria"])
        # totais por impacto
        imp = (tmp[tmp["is_bug"]]
               .groupby("produto", as_index=False).size().rename(columns={"size":"Com impacto"}))
        ni  = (tmp[tmp["is_noimp"]]
               .groupby("produto", as_index=False).size().rename(columns={"size":"Sem impacto"}))
        # estágio (todos)
        stage = (tmp[tmp["Estágio"].isin(["Abertos","Fazendo","Code review","Homologação","Testado"])]
                 .groupby(["produto","Estágio"], as_index=False).size())
        stage_pivot = stage.pivot_table(index="produto", columns="Estágio", values="size", fill_value=0).reset_index()
        # join
        base = pd.DataFrame({"produto": tmp["produto"].unique()})
        out = (base
               .merge(imp, how="left", on="produto")
               .merge(ni,  how="left", on="produto")
               .merge(stage_pivot, how="left", on="produto"))
        out = out.fillna(0).rename(columns={"produto":"Produto"})
        for col in ["Com impacto","Sem impacto","Abertos","Fazendo","Code review","Homologação","Testado"]:
            if col in out.columns:
                out[col] = out[col].astype(int)
            else:
                out[col] = 0
        # ordena por impacto desc
        out = out.sort_values(["Com impacto","Sem impacto"], ascending=[False, False])
        return out

    kpi_prod = _kpi_table_by_product(df_all_bugs)
    st.markdown('<div class="section"><h3>KPIs por produto (impacto e estágio)</h3>', unsafe_allow_html=True)
    if kpi_prod.empty:
        st.info("Sem dados para os produtos selecionados.")
    else:
        st.dataframe(
            kpi_prod,
            width="stretch",
            hide_index=True,
            column_config={
                "Produto": st.column_config.TextColumn("Produto", width="small"),
                "Com impacto": st.column_config.NumberColumn(format="%d"),
                "Sem impacto": st.column_config.NumberColumn(format="%d"),
                "Abertos": st.column_config.NumberColumn(format="%d"),
                "Fazendo": st.column_config.NumberColumn(format="%d"),
                "Code review": st.column_config.NumberColumn(format="%d"),
                "Homologação": st.column_config.NumberColumn(format="%d"),
                "Testado": st.column_config.NumberColumn(format="%d"),
            }
        )
    st.markdown('</div>', unsafe_allow_html=True)


# -------- Tendências --------
if active_tab == "📅 Tendências":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()
        
    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    st.markdown('<div class="section"><h3>Tendências de Criação por Mês</h3>', unsafe_allow_html=True)
    scope = st.radio("Escopo", ["Com impacto", "Sem impacto", "Comparativo"], index=0, horizontal=True, key="trend_scope")

    def _make_month_df(df_base: pd.DataFrame, tipo_label: Optional[str] = None) -> pd.DataFrame:
        if df_base is None or df_base.empty:
            return pd.DataFrame(columns=["Mes","Quantidade","MesTS","MesPT","Produto"] + (["Tipo"] if tipo_label else []))
        dfm = (df_base.assign(Mes=to_month_str(df_base["created_dt"]))
                     .groupby(["Mes","produto"], as_index=False).size().rename(columns={"size":"Quantidade","produto":"Produto"}))
        if dfm.empty:
            return pd.DataFrame(columns=["Mes","Quantidade","MesTS","MesPT","Produto"] + (["Tipo"] if tipo_label else []))
        dfm["MesTS"] = pd.to_datetime(dfm["Mes"] + "-01", errors="coerce")
        PT = ["jan","fev","mar","abr","mai","jun","jul","ago","set","out","nov","dez"]
        dfm["MesPT"] = dfm["MesTS"].dt.month.apply(lambda m: PT[m-1]) + "/" + dfm["MesTS"].dt.year.astype(str)
        if tipo_label: dfm["Tipo"] = tipo_label
        return dfm

    if scope == "Com impacto":
        df_month = _make_month_df(df_bug)
        if df_month.empty:
            st.info("Sem dados de criação por mês (com impacto).")
        else:
            st.subheader("Linha temporal — Bugs com impacto (por produto)")
            chart = (alt.Chart(df_month)
                     .mark_line(point=True)
                     .encode(
                         x=alt.X("MesPT:N", title="Mês", sort=alt.SortField(field="MesTS", order="ascending"), axis=alt.Axis(labelAngle=-30, labelLimit=120)),
                         y=alt.Y("Quantidade:Q", title="Quantidade"),
                         color=alt.Color("Produto:N", title="Produto"),
                         tooltip=["MesPT:N", "Produto:N", alt.Tooltip("Quantidade:Q", format=",.0f")]
                     )).properties(height=380)
            st.altair_chart(chart, width="stretch")

    elif scope == "Sem impacto":
        df_month = _make_month_df(df_noimp)
        if df_month.empty:
            st.info("Sem dados de criação por mês (sem impacto).")
        else:
            st.subheader("Linha temporal — Bugs sem impacto (por produto)")
            chart = (alt.Chart(df_month)
                     .mark_line(point=True)
                     .encode(
                         x=alt.X("MesPT:N", title="Mês", sort=alt.SortField(field="MesTS", order="ascending"), axis=alt.Axis(labelAngle=-30, labelLimit=120)),
                         y=alt.Y("Quantidade:Q", title="Quantidade"),
                         color=alt.Color("Produto:N", title="Produto"),
                         tooltip=["MesPT:N", "Produto:N", alt.Tooltip("Quantidade:Q", format=",.0f")]
                     )).properties(height=380)
            st.altair_chart(chart, width="stretch")

    else:
        df_imp = _make_month_df(df_bug, "Com impacto")
        df_ni  = _make_month_df(df_noimp, "Sem impacto")
        df_allm = pd.concat([df_imp, df_ni], ignore_index=True)
        if df_allm.empty:
            st.info("Sem dados de criação por mês para comparar.")
        else:
            st.subheader("Comparativo — Com impacto × Sem impacto (por produto)")
            df_allm = df_allm.sort_values("MesTS")
            order_mes = df_allm["MesPT"].dropna().unique().tolist()
            chart = (alt.Chart(df_allm)
                     .mark_line(point=True)
                     .encode(
                         x=alt.X("MesPT:N", title="Mês", sort=order_mes, axis=alt.Axis(labelAngle=-30, labelLimit=120)),
                         y=alt.Y("Quantidade:Q", title="Quantidade"),
                         color=alt.Color("Tipo:N", title="Tipo"),
                         detail="Produto:N",
                         tooltip=["MesPT:N", "Produto:N", "Tipo:N", alt.Tooltip("Quantidade:Q", format=",.0f")]
                     )).properties(height=380)
            st.altair_chart(chart, width="stretch")

# -------- Lead time --------
if active_tab == "⏱️ Lead time":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()
    
    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    st.markdown('<div class="section"><h3>Lead time — comparação por impacto</h3>', unsafe_allow_html=True)

    today_lt = datetime.now(TZ).date()
    colp1, colp2, colp3 = st.columns([1, 1, 1])
    with colp1:
        lt_prod_ini = st.date_input("Produção: início", value=(today_lt - timedelta(days=30)), key="lt_prod_ini")
    with colp2:
        lt_prod_fim = st.date_input("Produção: fim", value=today_lt, min_value=lt_prod_ini, key="lt_prod_fim")
    with colp3:
        lt_prod_filter_on = st.toggle(
            "Filtrar por Período de Produção",
            value=False,
            key="lt_prod_enable",
            help="Quando ativo, considera apenas cards que ENTRARAM em Produção no intervalo (LOG ∪ prod_ms)."
        )

    ids_prod_window = None
    if lt_prod_filter_on:
        start_ms_prod = ms_from_date(lt_prod_ini, end_of_day=False)
        end_ms_prod   = ms_from_date(lt_prod_fim, end_of_day=True)

        ids_scope_all = st.session_state.get("df_all", df_all)["id"].astype("string").dropna().unique().tolist()
        df_prod_entries = collect_category_entries_df(ids_scope_all, start_ms_prod, end_ms_prod, target_cat="produção")
        ids_from_log = set(df_prod_entries["id"].astype("string")) if not df_prod_entries.empty else set()
        ids_from_prodms = set(df_all.loc[df_all["prod_ms"].fillna(-1).between(start_ms_prod, end_ms_prod), "id"].astype("string"))
        ids_prod_window = ids_from_log | ids_from_prodms

        st.caption(
            f"Período Produção: **{lt_prod_ini.strftime('%d/%m/%Y')} → {lt_prod_fim.strftime('%d/%m/%Y')}** — "
            f"LOG: **{len(ids_from_log)}**, fallback(prod_ms): **{len(ids_from_prodms - ids_from_log)}**, total: **{len(ids_prod_window)}**."
        )

    FIXED_BINS = 20

    def _apply_lead_range(df_lead: pd.DataFrame, key_range: str):
        if df_lead.empty:
            return df_lead.copy(), (0.0, 0.0)
        lt = pd.to_numeric(df_lead["Lead time (dias)"], errors="coerce").dropna()
        lt_max = float(max(1.0, lt.max()))
        faixa = st.slider(
            "Filtrar faixa de lead time (dias)",
            min_value=0.0, max_value=lt_max, value=(0.0, lt_max), step=0.5, key=key_range
        )
        df_f = df_lead[df_lead["Lead time (dias)"].between(faixa[0], faixa[1])].copy()
        return df_f, faixa

    def _metrics_from(df_lead: pd.DataFrame):
        if df_lead.empty:
            return 0, 0.0, 0.0
        s = pd.to_numeric(df_lead["Lead time (dias)"], errors="coerce").dropna()
        return len(s), float(s.mean()), float(s.max())

    colL, colR = st.columns(2)
    with colL:
        st.subheader("Com impacto")
        base_imp = df_bug
        if lt_prod_filter_on and ids_prod_window is not None:
            base_imp = base_imp[base_imp["id"].astype("string").isin(ids_prod_window)]
        df_lead_imp = build_lead_time_df_from_df(base_imp)

        if df_lead_imp.empty:
            st.info("Nenhum item (com impacto) com produção encontrada.")
        else:
            df_imp_f, _ = _apply_lead_range(df_lead_imp, key_range="lt_range_imp")
            n_itens, media, maximo = _metrics_from(df_imp_f)
            c1, c2, c3 = st.columns(3)
            c1.metric("Itens em produção (filtrados)", n_itens)
            c2.metric("Média (dias)", f"{media:.2f}")
            c3.metric("Máximo (dias)", f"{maximo:.2f}")
            st.altair_chart(lead_histogram_chart(df_imp_f, value_col="Lead time (dias)", maxbins=FIXED_BINS, height=320), width="stretch")

            st.markdown("##### Média por mês (produção) — por produto")
            by_month_imp = (df_imp_f.groupby(["ProducaoMes","Produto"], as_index=False)["Lead time (dias)"].mean()
                            .rename(columns={"Lead time (dias)": "Média (dias)"}))
            if not by_month_imp.empty:
                by_month_imp["MesTS"] = pd.to_datetime(by_month_imp["ProducaoMes"] + "-01", errors="coerce")
                PT = ["jan","fev","mar","abr","mai","jun","jul","ago","set","out","nov","dez"]
                by_month_imp["MesPT"] = by_month_imp["MesTS"].dt.month.apply(lambda m: PT[m - 1]) + "/" + by_month_imp["MesTS"].dt.year.astype(str)
                st.altair_chart(
                    (alt.Chart(by_month_imp)
                     .mark_bar()
                     .encode(x=alt.X("MesPT:N", title="Mês (produção)", sort=alt.SortField(field="MesTS", order="ascending")),
                             y=alt.Y("Média (dias):Q"),
                             color=alt.Color("Produto:N", title="Produto"),
                             tooltip=["MesPT:N", "Produto:N", alt.Tooltip("Média (dias):Q", format=",.2f")])
                    ), width="stretch"
                )

            df_tbl_imp = df_imp_f.sort_values("Lead time (dias)", ascending=False)
            cA, cB = st.columns([1, 2])
            with cA: st.metric("Total listados (com impacto)", len(df_tbl_imp))
            with cB:
                csv_imp = df_tbl_imp.to_csv(index=False).encode("utf-8-sig")
                st.download_button("⬇️ Exportar CSV (com impacto)", data=csv_imp, file_name="leadtime_com_impacto.csv",
                                   mime="text/csv", width="stretch", key="dl_lead_imp")
            st.dataframe(
                df_tbl_imp[["Nome", "Produto", "Criado em", "Produção em", "Lead time (dias)", "URL"]],
                width="stretch", hide_index=True, height=420,
                column_config={"Nome": st.column_config.TextColumn("Nome", width="medium"),
                               "URL": st.column_config.LinkColumn("Link para Tarefa")}
            )

    with colR:
        st.subheader("Sem impacto")
        base_ni = df_noimp
        if lt_prod_filter_on and ids_prod_window is not None:
            base_ni = base_ni[base_ni["id"].astype("string").isin(ids_prod_window)]
        df_lead_ni = build_lead_time_df_from_df(base_ni)

        if df_lead_ni.empty:
            st.info("Nenhum item (sem impacto) com produção encontrada.")
        else:
            df_ni_f, _ = _apply_lead_range(df_lead_ni, key_range="lt_range_ni")
            n_itens2, media2, maximo2 = _metrics_from(df_ni_f)
            c1, c2, c3 = st.columns(3)
            c1.metric("Itens em produção (filtrados)", n_itens2)
            c2.metric("Média (dias)", f"{media2:.2f}")
            c3.metric("Máximo (dias)", f"{maximo2:.2f}")
            st.altair_chart(lead_histogram_chart(df_ni_f, value_col="Lead time (dias)", maxbins=FIXED_BINS, height=320), width="stretch")

            st.markdown("##### Média por mês (produção) — por produto")
            by_month_ni = (df_ni_f.groupby(["ProducaoMes","Produto"], as_index=False)["Lead time (dias)"].mean()
                           .rename(columns={"Lead time (dias)": "Média (dias)"}))
            if not by_month_ni.empty:
                by_month_ni["MesTS"] = pd.to_datetime(by_month_ni["ProducaoMes"] + "-01", errors="coerce")
                PT = ["jan","fev","mar","abr","mai","jun","jul","ago","set","out","nov","dez"]
                by_month_ni["MesPT"] = by_month_ni["MesTS"].dt.month.apply(lambda m: PT[m - 1]) + "/" + by_month_ni["MesTS"].dt.year.astype(str)
                st.altair_chart(
                    (alt.Chart(by_month_ni)
                     .mark_bar()
                     .encode(x=alt.X("MesPT:N", title="Mês (produção)", sort=alt.SortField(field="MesTS", order="ascending")),
                             y=alt.Y("Média (dias):Q"),
                             color=alt.Color("Produto:N", title="Produto"),
                             tooltip=["MesPT:N", "Produto:N", alt.Tooltip("Média (dias):Q", format=",.2f")])
                    ), width="stretch"
                )

            df_tbl_ni = df_ni_f.sort_values("Lead time (dias)", ascending=False)
            cA2, cB2 = st.columns([1, 2])
            with cA2: st.metric("Total listados (sem impacto)", len(df_tbl_ni))
            with cB2:
                csv_ni = df_tbl_ni.to_csv(index=False).encode("utf-8-sig")
                st.download_button("⬇️ Exportar CSV (sem impacto)", data=csv_ni, file_name="leadtime_sem_impacto.csv",
                                   mime="text/csv", width="stretch", key="dl_lead_ni")
            st.dataframe(
                df_tbl_ni[["Nome", "Produto", "Criado em", "Produção em", "Lead time (dias)", "URL"]],
                width="stretch", hide_index=True, height=420,
                column_config={"Nome": st.column_config.TextColumn("Nome", width="medium"),
                               "URL": st.column_config.LinkColumn("Link para Tarefa")}
            )

# -------- 📸 Snapshot --------
if active_tab == "📸 Snapshot":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()
    
    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    st.markdown('<div class="section"><h3>Snapshot</h3>', unsafe_allow_html=True)

    def _sumarizar_grupo(df_group: pd.DataFrame):
        if df_group is None or df_group.empty:
            return dict(aberto=0, fazendo=0, code=0, homolog=0, testado=0)
        sraw = df_group["status_raw"].astype(str).str.lower()
        cat  = (df_group["categoria"] if "categoria" in df_group else pd.Series([], dtype="string"))
        aberto  = int((cat == "aberto").sum())
        fazendo = int((sraw == "fazendo").sum())
        code    = int((sraw == "code review").sum())
        homolog = int(sraw.isin(["homologacao", "homologação"]).sum())
        testado = int((sraw == "testado").sum())
        return dict(aberto=aberto, fazendo=fazendo, code=code, homolog=homolog, testado=testado)

    def _cards_html_row(metrics, title=None):
        title_html = f"<h3 style='margin-bottom: 10px;'>{title}</h3>" if title else ""
        return f'''
        <div class="section" style="margin-bottom: 22px;">
          {title_html}
          <div class="kpi-grid" style="grid-template-columns: repeat(5, minmax(160px, 1fr)); gap: 16px;">
            <div class="kpi-card"><div class="kpi-icon">🟡</div>
              <div class="kpi-value">{metrics["aberto"]}</div><div class="kpi-label">Abertos</div>
            </div>
            <div class="kpi-card"><div class="kpi-icon">🔧</div>
              <div class="kpi-value">{metrics["fazendo"]}</div><div class="kpi-label">Fazendo</div>
            </div>
            <div class="kpi-card"><div class="kpi-icon">🔍</div>
              <div class="kpi-value">{metrics["code"]}</div><div class="kpi-label">Code review</div>
            </div>
            <div class="kpi-card"><div class="kpi-icon">🧪</div>
              <div class="kpi-value">{metrics["homolog"]}</div><div class="kpi-label">Homologação</div>
            </div>
            <div class="kpi-card"><div class="kpi-icon">✅</div>
              <div class="kpi-value">{metrics["testado"]}</div><div class="kpi-label">Testado</div>
            </div>
          </div>
        </div>
        '''

    # Base unificada (após filtros globais de produto)
    df_union = pd.concat([
        df_bug.assign(Etiqueta="bug", Tipo="Com impacto"),
        df_noimp.assign(Etiqueta="bug sem impacto", Tipo="Sem impacto"),
    ], ignore_index=True)

    tag_opts = ["bug", "bug sem impacto"]
    if "snap_tags" not in st.session_state or not st.session_state["snap_tags"]:
        st.session_state["snap_tags"] = tag_opts[:]
    selected_tags = st.multiselect("Etiquetas consideradas", options=tag_opts,
                                   default=st.session_state["snap_tags"], key="snap_tags")
    if not selected_tags:
        st.info("Selecione ao menos uma etiqueta.")
        st.markdown('</div>', unsafe_allow_html=True)
        st.stop()

    df_src = df_union[df_union["Etiqueta"].isin(selected_tags)].copy()
    if df_src.empty:
        st.info("Sem dados para as etiquetas selecionadas.")
        st.markdown('</div>', unsafe_allow_html=True)
        st.stop()

    def _movs_kpis_por_tipo(df_base: pd.DataFrame, start_ms: int, end_ms: int) -> tuple[pd.DataFrame, dict]:
        # Usamos o snapshot_subset para pegar o estado real das tasks no momento
        df_snap = snapshot_subset(df_base, end_ms)
        if df_snap.empty:
            empty_df = pd.DataFrame(columns=["produto", "Tipo", "Estágio", "Quantidade"])
            empty_metrics = {"Com impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0},
                           "Sem impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0}}
            return empty_df, empty_metrics

        # Preparamos os dados usando a mesma lógica do _sumarizar_grupo
        sraw = df_snap["status_raw"].astype(str).str.lower()
        cat = df_snap["categoria"]

        # Classificamos os estágios da mesma forma que _sumarizar_grupo
        df_snap["Estágio"] = None
        df_snap.loc[df_snap["categoria"] == "aberto", "Estágio"] = "Abertos"
        df_snap.loc[sraw == "fazendo", "Estágio"] = "Fazendo"
        df_snap.loc[sraw == "code review", "Estágio"] = "Code Review"
        df_snap.loc[sraw.isin(["homologacao", "homologação"]), "Estágio"] = "Homologação"
        df_snap.loc[sraw == "testado", "Estágio"] = "Testado"
        
        # Removemos linhas sem estágio classificado
        df_snap = df_snap[df_snap["Estágio"].notna()].copy()

        # DataFrame para o gráfico agrupado por produto, tipo e estágio
        df_chart = (df_snap.groupby(["produto", "Tipo", "Estágio"])
                         .size()
                         .reset_index(name="Quantidade"))

        # Preparamos as métricas no mesmo formato que antes
        metrics = {
            "Com impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0},
            "Sem impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0}
        }

        stage_mapping = {
            "Abertos": "aberto",
            "Fazendo": "fazendo",
            "Code Review": "code",
            "Homologação": "homolog",
            "Testado": "testado"
        }

        for _, row in df_chart.iterrows():
            tipo = row["Tipo"]
            estagio = row["Estágio"]
            quantidade = row["Quantidade"]
            if tipo in metrics and estagio in stage_mapping:
                metrics[tipo][stage_mapping[estagio]] = quantidade + metrics[tipo][stage_mapping[estagio]]
        
        return df_chart, metrics

    # KPIs por produto (usados abaixo na tabela/expansões) — cabeçalho removido do topo para evitar duplicação
    
    mode = st.radio("Modo", ["Dia único", "Intervalos pré-definidos"], key="snap_mode", index=0, horizontal=True)
    
    if mode == "Dia único":
        end_dt = st.date_input("Data", value=date.today(), key="snap_date")
        end_ms = int(datetime.combine(end_dt, dtime.max, tzinfo=TZ).timestamp() * 1000)
        df_kpis, metrics = _movs_kpis_por_tipo(df_src, 0, end_ms)
    else:
        ts_ranges = {
            "Últimos 7 dias": (7, "7d"),
            "Últimos 15 dias": (15, "15d"),
            "Últimos 30 dias": (30, "30d"),
        }
        range_sel = st.selectbox("Período", list(ts_ranges.keys()), key="snap_range")
        days, _ = ts_ranges[range_sel]
        end_dt = date.today()
        start_dt = end_dt - timedelta(days=days)
        end_ms = int(datetime.combine(end_dt, dtime.max, tzinfo=TZ).timestamp() * 1000)
        start_ms = int(datetime.combine(start_dt, dtime.min, tzinfo=TZ).timestamp() * 1000)
        df_kpis, metrics = _movs_kpis_por_tipo(df_src, start_ms, end_ms)
    
    # (cards por tipo removidos — a tabela abaixo já apresenta os KPIs por produto)
    
    # Mostrar como tabela (KPIs por produto, impacto e estágio)
    if isinstance(df_kpis, pd.DataFrame) and not df_kpis.empty:
        # pivot para ter colunas por Estágio
        pivot = (df_kpis
                 .pivot_table(index=["produto", "Tipo"],
                              columns="Estágio",
                              values="Quantidade",
                              aggfunc="sum",
                              fill_value=0)
                 .reset_index())

        # normalizar nomes de colunas e garantir ordem
        stage_cols = [c for c in ["Abertos", "Fazendo", "Code Review", "Homologação", "Testado"] if c in pivot.columns]
        display_cols = ["produto", "Tipo"] + stage_cols
        pivot = pivot.reindex(columns=display_cols).fillna(0)

        # calcular total por linha
        pivot["Total"] = pivot[stage_cols].sum(axis=1)

        # ordenar por produto e tipo
        pivot = pivot.sort_values(["produto", "Tipo"])

    st.markdown("#### Tabela — KPIs por produto (impacto e estágio)")
    # use_container_width está deprecado; usar width="stretch"
    st.dataframe(pivot, width="stretch")

    def _status_snapshot_por_tipo(df_base: pd.DataFrame, end_ms: int) -> pd.DataFrame:
        df_snap = snapshot_subset(df_base, end_ms)
        if df_snap.empty:
            return pd.DataFrame(columns=["Tipo", "Status", "Quantidade", "produto"])
        return (df_snap.assign(Status=lambda d: d["status_raw"].astype(str).str.lower())
                      .groupby(["Tipo","Status","produto"], as_index=False)
                      .size().rename(columns={"size":"Quantidade"}))

    def _movs_listas_por_tipo(df_base: pd.DataFrame, start_ms: int, end_ms: int) -> dict:
        log = load_transitions_log()
        tipos = ["Com impacto", "Sem impacto"]
        buckets = ["aberto", "fazendo", "code", "homolog", "testado"]
        vazio = {b: pd.DataFrame(columns=["id", "name", "prioridade", "produto", "from_status", "to_status", "ts_ms", "url"])
                 for b in buckets}
        out = {t: {b: df.copy() for b, df in vazio.items()} for t in tipos}

        if log.empty or df_base.empty:
            return out

        ids_scope = df_base["id"].astype("string").dropna().unique()
        log = log[log["id"].astype("string").isin(ids_scope)].copy()
        ts = pd.to_numeric(log["ts_ms"], errors="coerce")
        log = log[ts.between(int(start_ms), int(end_ms))].copy()
        if log.empty:
            return out

        def _norm(s: str) -> str:
            s = (s or "").strip().lower()
            s = unicodedata.normalize("NFKD", s)
            return "".join(ch for ch in s if not unicodedata.combining(ch))

        log["to_norm"] = log["to_status"].astype(str).map(_norm)
        log["to_cat"] = log["to_status"].astype(str).map(lambda s: categorize_status(s))

        log["bucket"] = None
        log.loc[log["to_cat"] == "aberto", "bucket"] = "aberto"
        log.loc[log["to_norm"] == "fazendo", "bucket"] = "fazendo"
        log.loc[log["to_norm"] == "code review", "bucket"] = "code"
        log.loc[log["to_norm"].isin(["homologacao", "homologação"]), "bucket"] = "homolog"
        log.loc[log["to_norm"] == "testado", "bucket"] = "testado"
        log = log[log["bucket"].notna()].copy()
        if log.empty:
            return out

        meta = df_base[["id", "name", "prioridade", "url", "Tipo", "produto"]].copy()
        meta["id"] = meta["id"].astype("string")
        log = log.merge(meta, on="id", how="left")

        for tipo in tipos:
            sub = log[log["Tipo"] == tipo].copy()
            if sub.empty:
                continue
            for b in buckets:
                dfb = sub[sub["bucket"] == b].copy()
                if dfb.empty:
                    continue
                dfb["Quando"] = pd.to_numeric(dfb["ts_ms"], errors="coerce").map(_fmt)
                dfb = dfb.rename(columns={
                    "id": "ID", "name": "Nome", "prioridade": "Prioridade", "produto": "Produto",
                    "from_status": "De", "to_status": "Para", "url": "URL"
                })
                dfb = dfb[["ID", "Nome", "Produto", "Prioridade", "De", "Para", "Quando", "URL"]].sort_values("Quando", ascending=False)
                out[tipo][b] = dfb
        return out

    if mode == "Dia único":
        # Reutiliza a data já selecionada no topo (key="snap_date") para evitar inputs duplicados
        d = end_dt
        start_ms = ms_from_date(d, end_of_day=False)
        end_ms = _eod_ms(d)

        df_snap = snapshot_subset(df_src, end_ms)
        m_dia = _sumarizar_grupo(df_snap)
        st.markdown(_cards_html_row(m_dia, title=f"Snapshot do dia — {d.strftime('%d/%m/%Y')}"), unsafe_allow_html=True)

        df_snap_imp = df_snap[df_snap["Tipo"]=="Com impacto"];  m_imp = _sumarizar_grupo(df_snap_imp)
        df_snap_ni  = df_snap[df_snap["Tipo"]=="Sem impacto"];  m_ni  = _sumarizar_grupo(df_snap_ni)
        st.markdown(_cards_html_row(m_imp, title="Com impacto — Snapshot do dia"), unsafe_allow_html=True)
        st.markdown(_cards_html_row(m_ni,  title="Sem impacto — Snapshot do dia"), unsafe_allow_html=True)

        st.markdown("#### Movimentações do dia — para estágios")
        df_movs, movs_metrics = _movs_kpis_por_tipo(df_src, start_ms, end_ms)
        for tipo in ["Com impacto", "Sem impacto"]:
            if tipo in movs_metrics and isinstance(movs_metrics[tipo], dict):
                st.markdown(_cards_html_row(movs_metrics[tipo], title=f"{tipo} — Movidos no dia"), unsafe_allow_html=True)

        st.markdown("#### Detalhamento dos cards movimentados no dia")
        movs_listas = _movs_listas_por_tipo(df_src, start_ms, end_ms)
        bucket_titulos = {
            "aberto": "🟡 Abertos",
            "fazendo": "🔧 Fazendo",
            "code": "🔍 Code review",
            "homolog": "🧪 Homologação",
            "testado": "✅ Testado",
        }

        with st.expander("Eventos — Com impacto", expanded=False):
            if isinstance(movs_listas, dict) and "Com impacto" in movs_listas:
                for b in ["aberto", "fazendo", "code", "homolog", "testado"]:
                    if b in movs_listas["Com impacto"]:
                        dfb = movs_listas["Com impacto"][b]
                        if isinstance(dfb, pd.DataFrame) and not dfb.empty:
                            st.markdown(f"**{bucket_titulos[b]}** ({len(dfb)})")
                            st.dataframe(dfb, width="stretch", hide_index=True, height=280,
                                         column_config={"URL": st.column_config.LinkColumn("Link para Tarefa"),
                                                        "Nome": st.column_config.TextColumn("Nome", width="medium")})
                            st.download_button(
                                f"⬇️ Exportar (CSV) — {bucket_titulos[b]} — Com impacto",
                                data=dfb.to_csv(index=False).encode("utf-8-sig"),
                                file_name=f"movidos_{b}_com_impacto_{d.strftime('%Y%m%d')}.csv",
                                mime="text/csv", width="stretch", key=f"dl_{b}_imp_{d.strftime('%Y%m%d')}"
                            )
                        else:
                            st.caption(f"{bucket_titulos[b]} — sem movimentações no dia.")

        with st.expander("Eventos — Sem impacto", expanded=False):
            if isinstance(movs_listas, dict) and "Sem impacto" in movs_listas:
                for b in ["aberto", "fazendo", "code", "homolog", "testado"]:
                    if b in movs_listas["Sem impacto"]:
                        dfb = movs_listas["Sem impacto"][b]
                        if isinstance(dfb, pd.DataFrame) and not dfb.empty:
                            st.markdown(f"**{bucket_titulos[b]}** ({len(dfb)})")
                            st.dataframe(dfb, width="stretch", hide_index=True, height=280,
                                         column_config={"URL": st.column_config.LinkColumn("Link para Tarefa"),
                                                        "Nome": st.column_config.TextColumn("Nome", width="medium")})
                            st.download_button(
                                f"⬇️ Exportar (CSV) — {bucket_titulos[b]} — Sem impacto",
                                data=dfb.to_csv(index=False).encode("utf-8-sig"),
                                file_name=f"movidos_{b}_sem_impacto_{d.strftime('%Y%m%d')}.csv",
                                mime="text/csv", width="stretch", key=f"dl_{b}_ni_{d.strftime('%Y%m%d')}"
                            )
                        else:
                            st.caption(f"{bucket_titulos[b]} — sem movimentações no dia.")

        st.caption(f"⏱️ calculado em: {datetime.now(TZ).strftime('%d/%m/%Y %H:%M:%S')}")

    else:
        preset = st.radio("Intervalo",
                          ["Últimos 7 dias", "Últimos 15 dias", "Últimos 30 dias", "Mês atual × Mês anterior"],
                          key="snap_preset", horizontal=True)

        today = datetime.now(TZ).date()

        def _range_ultimos(n_dias: int):
            atual_fim = today
            atual_ini = today - timedelta(days=n_dias-1)
            ant_fim   = atual_ini - timedelta(days=1)
            ant_ini   = ant_fim - timedelta(days=n_dias-1)
            return atual_ini, atual_fim, ant_ini, ant_fim, f"Últimos {n_dias} dias", f"Período anterior ({n_dias}d)"

        def _range_mes_atual_vs_anterior():
            first_cur = today.replace(day=1)
            cur_ini, cur_fim = first_cur, today
            first_prev = (first_cur - timedelta(days=1)).replace(day=1)
            last_prev = first_cur - timedelta(days=1)
            return cur_ini, cur_fim, first_prev, last_prev, "Mês atual", "Mês anterior"

        if preset == "Últimos 7 dias":
            cur_ini, cur_fim, prev_ini, prev_fim, cur_lbl, prev_lbl = _range_ultimos(7)
        elif preset == "Últimos 15 dias":
            cur_ini, cur_fim, prev_ini, prev_fim, cur_lbl, prev_lbl = _range_ultimos(15)
        elif preset == "Últimos 30 dias":
            cur_ini, cur_fim, prev_ini, prev_fim, cur_lbl, prev_lbl = _range_ultimos(30)
        else:
            cur_ini, cur_fim, prev_ini, prev_fim, cur_lbl, prev_lbl = _range_mes_atual_vs_anterior()

        cur_start_ms, cur_end_ms   = ms_from_date(cur_ini, end_of_day=False), _eod_ms(cur_fim)
        prev_start_ms, prev_end_ms = ms_from_date(prev_ini, end_of_day=False), _eod_ms(prev_fim)

        df_snap_cur  = snapshot_subset(df_src, cur_end_ms)
        df_snap_prev = snapshot_subset(df_src, prev_end_ms)

        def _kpi_dict_to_rows(title: str, d: dict) -> pd.DataFrame:
            mapa = {"aberto":"Abertos","fazendo":"Fazendo","code":"Code review","homolog":"Homologação","testado":"Testado"}
            rows = [{"KPI": mapa[k], "Quantidade": int(v), "Período": title} for k, v in d.items()]
            return pd.DataFrame(rows)

        m_cur  = _sumarizar_grupo(df_snap_cur)
        m_prev = _sumarizar_grupo(df_snap_prev)
        st.markdown(_cards_html_row(m_cur,  title=f"{cur_lbl} — snapshot ao fim ({cur_ini.strftime('%d/%m')} → {cur_fim.strftime('%d/%m')})"),
                    unsafe_allow_html=True)
        st.markdown(_cards_html_row(m_prev, title=f"{prev_lbl} — snapshot ao fim ({prev_ini.strftime('%d/%m')} → {prev_fim.strftime('%d/%m')})"),
                    unsafe_allow_html=True)

        df_kpi_cmp  = pd.concat([_kpi_dict_to_rows(cur_lbl, m_cur), _kpi_dict_to_rows(prev_lbl, m_prev)], ignore_index=True)
        st.markdown("#### Comparativo de KPIs — Snapshot ao fim")
        st.altair_chart(
            (alt.Chart(df_kpi_cmp.rename(columns={"KPI": "Categoria"}))
             .mark_bar()
             .encode(
                 x=alt.X("Categoria:N", title="KPI"),
                 y=alt.Y("Quantidade:Q", title="Quantidade"),
                 color=alt.Color("Período:N", title="Período"),
                 xOffset=alt.XOffset("Período:N"),
                 tooltip=["Categoria", "Período", alt.Tooltip("Quantidade:Q", format=",.0f")]
             )), width="stretch"
        )

        # Split por impacto e também por produto já é contemplado no topo e no resumo por produto
        st.caption(
            f"🗓 {cur_lbl}: {cur_ini.strftime('%d/%m/%Y')} → {cur_fim.strftime('%d/%m/%Y')}  •  "
            f"{prev_lbl}: {prev_ini.strftime('%d/%m/%Y')} → {prev_fim.strftime('%d/%m/%Y')}  •  "
            f"⏱️ calculado em: {datetime.now(TZ).strftime('%d/%m/%Y %H:%M:%S')}"
        )

# -------- 📋 Tabela --------
if active_tab == "📋 Tabela":
    df_union = pd.concat([df_bug.assign(Etiqueta="bug"), df_noimp.assign(Etiqueta="bug sem impacto")], ignore_index=True)
    st.markdown('<div class="section"><h3>Filtro de etiqueta</h3>', unsafe_allow_html=True)
    tag_opts = ["bug", "bug sem impacto"]
    selected_tags = st.multiselect("Etiquetas", tag_opts, key="tbl_tag", default=tag_opts)
    if not selected_tags:
        st.info("Selecione ao menos uma etiqueta para exibir a tabela.")
    else:
        df_tagged = df_union[df_union["Etiqueta"].isin(selected_tags)].copy()
        c1, c2, c3 = st.columns(3)
        with c1: st.metric("Total (bug)", int((df_tagged["Etiqueta"]=="bug").sum()))
        with c2: st.metric("Total (bug sem impacto)", int((df_tagged["Etiqueta"]=="bug sem impacto").sum()))
        with c3:
            prod_dist = (df_tagged.groupby("produto", as_index=False).size().rename(columns={"size":"Qtde"})
                         .sort_values("Qtde", ascending=False))
            if not prod_dist.empty:
                st.metric("Produtos (únicos)", int(prod_dist["produto"].nunique()))
        render_task_table(df_tagged, "tbl", "Lista de Bugs (filtrada por etiqueta + produto)")