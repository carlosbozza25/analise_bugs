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
import streamlit.components.v1 as components
import altair as alt
import numpy as np

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ==== Compat: aceita width="stretch" em versões antigas do Streamlit ====
try:
    import inspect
    
    # Salvar a função original ANTES de qualquer modificação
    _streamlit_altair_chart_original = st.altair_chart
    
    def _altair_chart_compat(chart, *args, **kwargs):
        # Converter width="stretch" para use_container_width=True
        if "width" in kwargs:
            width_val = kwargs.pop("width")
            if width_val == "stretch":
                kwargs["use_container_width"] = True
        # Chamar a função ORIGINAL salva, não st.altair_chart (evita recursão)
        return _streamlit_altair_chart_original(chart, *args, **kwargs)
    
    # Só substituir se width não for um parâmetro nativo
    if "width" not in inspect.signature(_streamlit_altair_chart_original).parameters:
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

# Arquivo para persistir o timestamp da última atualização entre sessões
LAST_REFRESH_FILE = os.path.join(APP_DATA_DIR, "last_refresh.txt")

def _read_last_refresh_from_disk() -> Optional[datetime]:
    try:
        if os.path.exists(LAST_REFRESH_FILE):
            s = open(LAST_REFRESH_FILE, "r", encoding="utf-8").read().strip()
            if not s:
                return None
            # Primeiro tenta ISO format
            try:
                return datetime.fromisoformat(s).astimezone(TZ)
            except Exception:
                pass
            # Depois tenta epoch ms
            try:
                ms = int(s)
                return datetime.fromtimestamp(ms/1000.0, tz=TZ)
            except Exception:
                return None
    except Exception:
        return None

def _write_last_refresh_to_disk(dt: datetime):
    try:
        with open(LAST_REFRESH_FILE, "w", encoding="utf-8") as f:
            f.write(dt.isoformat())
    except Exception:
        pass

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

@st.cache_data(show_spinner=False, ttl=3600)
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

@st.cache_data(show_spinner=False, ttl=3600)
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

        btn = st.form_submit_button("🔁 Refresh", width="stretch")

# ===================== CABEÇALHO & GUARDAS =====================
st.title("ClickUp — Dashboard de Bugs")
if not token_ui or not list_id_ui:
    st.info("Preencha o token e o BACKLOG_LIST_ID e clique em **🔁 Refresh**.")
    st.stop()

# Inicializa estado de refresh (tenta carregar do disco se existir)
if "last_refresh" not in st.session_state:
    st.session_state["last_refresh"] = _read_last_refresh_from_disk()
# note: não pré-definimos auto_refresh aqui para evitar conflitos com o widget

# Barra de status de atualização
col_a, col_b = st.columns([3, 1])
with col_a:
    # prepara string a mostrar da última atualização
    lr_obj = st.session_state.get("last_refresh")
    
    # Se não houver no session_state, tenta carregar do disco
    if not lr_obj:
        lr_obj = _read_last_refresh_from_disk()
        if lr_obj:
            st.session_state["last_refresh"] = lr_obj
    
    if lr_obj:
        try:
            if isinstance(lr_obj, (int, float)):
                lr_dt = datetime.fromtimestamp(float(lr_obj), tz=TZ)
            else:
                lr_dt = lr_obj
            last_refresh_str = lr_dt.strftime('%d/%m/%Y %H:%M:%S')
            last_refresh_ms = int(lr_dt.timestamp() * 1000)
        except Exception:
            last_refresh_str = str(lr_obj)
            try:
                last_refresh_ms = int(datetime.now(TZ).timestamp() * 1000)
            except Exception:
                last_refresh_ms = int(time.time() * 1000)
    else:
        last_refresh_str = None
        last_refresh_ms = int(datetime.now(TZ).timestamp() * 1000)

with col_b:
    ar = st.checkbox("Auto-refresh (60m)", value=st.session_state.get("auto_refresh", True), key="auto_refresh")

# Exibe a última atualização e contador até o próximo refresh (cliente-side)
interval_ms = 3600000
js_auto = 'true' if ar else 'false'
components.html(f"""
<div style='font-size:13px;color:#6b7280'>
  <div>Última atualização: <strong>{last_refresh_str or '—'}</strong></div>
  <div>Próximo refresh em <strong id='countdown'>--:--</strong></div>
</div>
<script>
const lastRefresh = {last_refresh_ms};
const interval = {interval_ms};
function pad(n){{return n<10? '0'+n : n;}}
function update(){{
  const now = Date.now();
  const elapsed = now - lastRefresh;
  const remaining = interval - elapsed;
  if (remaining <= 0) {{
        // se auto-refresh ativado, recarrega
        if ({js_auto}) {{ window.location.reload(); }}
    return;
  }}
  const mins = Math.floor(remaining / 60000);
  const secs = Math.floor((remaining % 60000) / 1000);
  const el = document.getElementById('countdown');
  if (el) el.innerText = pad(mins) + ':' + pad(secs);
}}
update();
setInterval(update, 1000);
</script>
""", height=60)

# ===================== BUSCA (sem gravar transições aqui) =====================

# Função helper para buscar e popular session_state (usa cache)
def _do_fetch(clear_cache: bool = False):
    start_ms = None
    end_ms = None
    periodo_txt = "Histórico completo"

    if clear_cache:
        try:
            fetch_tasks_with_paging.clear()
        except Exception:
            pass
        try:
            load_transitions_log.clear()
        except Exception:
            pass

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

    df_all_local = build_tasks_df(all_tasks)
    df_bug_local = df_all_local[(df_all_local["is_bug"]) & (df_all_local["categoria"].ne("ignorado"))].copy()
    df_noimp_local = df_all_local[(df_all_local["is_noimp"]) & (df_all_local["categoria"].ne("ignorado"))].copy()

    # limpar alguns estados de view
    st.session_state.pop("df_delivered", None)
    st.session_state.pop("delivered_period_txt", None)
    st.session_state.pop("delivered_count", None)

    st.session_state["df_all"] = df_all_local
    st.session_state["df_bug"] = df_bug_local
    st.session_state["df_noimp"] = df_noimp_local
    st.session_state["periodo_txt"] = periodo_txt
    st.session_state["base_choice"] = st.session_state.get("base_choice", "Bugs (com filtros acima)")
    st.session_state["token_ui"] = token_ui.strip()
    if "snap_tags" not in st.session_state:
        st.session_state["snap_tags"] = ["bug", "bug sem impacto"]

    # reset de filtros (mantém aba ativa)
    for k in list(st.session_state.keys()):
        if k.endswith(("_cat", "_status", "_prio", "_search", "_ab", "_and", "_prod", "_tag")) or k in ("tbl_tag", "prod_filter"):
            st.session_state.pop(k, None)

    # registro de tempo de atualização
    now_dt = datetime.now(TZ)
    st.session_state["last_refresh"] = now_dt
    # persistir no disco para sobreviver a fechamento de aba
    try:
        _write_last_refresh_to_disk(now_dt)
    except Exception:
        pass
    st.toast(f"Refresh concluído: {len(df_bug_local)} com impacto • {len(df_noimp_local)} sem impacto.", icon="✅")
    # Forçar novo rerun para atualizar o contador/última atualização exibida imediatamente
    try:
        st.rerun()
    except Exception:
        try:
            st.experimental_rerun()
        except Exception:
            pass


# Se o usuário clicou em Refresh, força clear cache e busca
if btn:
    _do_fetch(clear_cache=True)
# Busca automática ao carregar pela primeira vez
elif st.session_state.get("df_all") is None:
    with st.spinner("🔄 Carregando dados iniciais..."):
        _do_fetch(clear_cache=False)

# usa os dados guardados (se existirem)
df_all = st.session_state.get("df_all")
df_bug = st.session_state.get("df_bug")
df_noimp = st.session_state.get("df_noimp", pd.DataFrame())
periodo_txt = st.session_state.get("periodo_txt", "—")
base_choice = st.session_state.get("base_choice", "Bugs (com filtros acima)")

# Verificação de segurança - não deve acontecer com a busca automática
if df_all is None or df_bug is None:
    st.warning("⚠️ Não foi possível carregar os dados. Tente clicar em **🔄 Refresh**.")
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
nav_options = ["📊 Visão geral", "📅 Tendências", "⏱️ Lead time", "📸 Snapshot", "⏳ Tempo em status", "📊 Comparativo entre períodos", "📋 Tabela"]
_active_default = st.session_state.get("active_tab", nav_options[0])
if _active_default not in nav_options:
    _active_default = nav_options[0]

active_tab = st.radio("Seção", nav_options, index=nav_options.index(_active_default),
                      horizontal=True, key="active_tab", label_visibility="collapsed")

# ===================== FUNÇÕES AUXILIARES (USADAS POR MÚLTIPLAS ABAS) =====================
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

def _kpis_snapshot_por_tipo(df_base: pd.DataFrame, end_ms: int) -> tuple[pd.DataFrame, dict]:
    """KPIs por produto calculados a partir do snapshot (estado das tasks até end_ms)."""
    df_snap = snapshot_subset(df_base, end_ms)
    if df_snap.empty:
        empty_df = pd.DataFrame(columns=["produto", "Tipo", "Estágio", "Quantidade"])
        empty_metrics = {"Com impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0},
                       "Sem impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0}}
        return empty_df, empty_metrics

    sraw = df_snap["status_raw"].astype(str).str.lower()
    df_snap = df_snap.copy()
    df_snap["Estágio"] = None
    df_snap.loc[df_snap["categoria"] == "aberto", "Estágio"] = "Abertos"
    df_snap.loc[sraw == "fazendo", "Estágio"] = "Fazendo"
    df_snap.loc[sraw == "code review", "Estágio"] = "Code Review"
    df_snap.loc[sraw.isin(["homologacao", "homologação"]), "Estágio"] = "Homologação"
    df_snap.loc[sraw == "testado", "Estágio"] = "Testado"
    df_snap = df_snap[df_snap["Estágio"].notna()].copy()

    df_chart = (df_snap.groupby(["produto", "Tipo", "Estágio"]) 
                      .size() 
                      .reset_index(name="Quantidade"))

    metrics = {
        "Com impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0},
        "Sem impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0}
    }

    stage_mapping = {"Abertos": "aberto", "Fazendo": "fazendo", "Code Review": "code",
                     "Homologação": "homolog", "Testado": "testado"}

    for _, row in df_chart.iterrows():
        tipo = row["Tipo"]
        estagio = row["Estágio"]
        quantidade = row["Quantidade"]
        if tipo in metrics and estagio in stage_mapping:
            metrics[tipo][stage_mapping[estagio]] = quantidade + metrics[tipo][stage_mapping[estagio]]

    return df_chart, metrics

def _movs_kpis_por_tipo(df_base: pd.DataFrame, start_ms: int, end_ms: int) -> tuple[pd.DataFrame, dict]:
    """KPIs de movimentações (transições) no intervalo [start_ms, end_ms], usando o log persistido."""
    log = load_transitions_log()
    if log.empty or df_base.empty:
        empty_df = pd.DataFrame(columns=["produto", "Tipo", "Estágio", "Quantidade"])
        empty_metrics = {"Com impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0},
                       "Sem impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0}}
        return empty_df, empty_metrics

    ids_scope = df_base["id"].astype("string").dropna().unique()
    log = log[log["id"].astype("string").isin(ids_scope)].copy()
    ts = pd.to_numeric(log["ts_ms"], errors="coerce")
    log = log[ts.between(int(start_ms), int(end_ms))].copy()
    if log.empty:
        empty_df = pd.DataFrame(columns=["produto", "Tipo", "Estágio", "Quantidade"])
        empty_metrics = {"Com impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0},
                       "Sem impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0}}
        return empty_df, empty_metrics

    def _norm(s: str) -> str:
        s = (s or "").strip().lower()
        s = unicodedata.normalize("NFKD", s)
        return "".join(ch for ch in s if not unicodedata.combining(ch))

    log["to_norm"] = log["to_status"].astype(str).map(_norm)
    log["to_cat"] = log["to_status"].astype(str).map(lambda s: categorize_status(s))

    log["Estágio"] = None
    log.loc[log["to_cat"] == "aberto", "Estágio"] = "Abertos"
    log.loc[log["to_norm"] == "fazendo", "Estágio"] = "Fazendo"
    log.loc[log["to_norm"] == "code review", "Estágio"] = "Code Review"
    log.loc[log["to_norm"].isin(["homologacao", "homologação"]), "Estágio"] = "Homologação"
    log.loc[log["to_norm"] == "testado", "Estágio"] = "Testado"
    log = log[log["Estágio"].notna()].copy()

    meta = df_base[["id", "Tipo", "produto"]].copy()
    meta["id"] = meta["id"].astype("string")
    log = log.merge(meta, on="id", how="left")

    df_chart = (log.groupby(["produto", "Tipo", "Estágio"]) 
                      .size() 
                      .reset_index(name="Quantidade"))

    metrics = {
        "Com impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0},
        "Sem impacto": {"aberto": 0, "fazendo": 0, "code": 0, "homolog": 0, "testado": 0}
    }

    stage_mapping = {"Abertos": "aberto", "Fazendo": "fazendo", "Code Review": "code",
                     "Homologação": "homolog", "Testado": "testado"}

    for _, row in df_chart.iterrows():
        tipo = row["Tipo"]
        estagio = row["Estágio"]
        quantidade = row["Quantidade"]
        if tipo in metrics and estagio in stage_mapping:
            metrics[tipo][stage_mapping[estagio]] = quantidade + metrics[tipo][stage_mapping[estagio]]

    return df_chart, metrics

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

# ===================== ABAS =====================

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

    # ========== TOTALIZADOR GERAL ==========
    # Calcular totais apenas das filas específicas
    m_imp_temp = _sumarizar_grupo(df_bug)
    m_ni_temp = _sumarizar_grupo(df_noimp)
    
    total_com_impacto = m_imp_temp["aberto"] + m_imp_temp["fazendo"] + m_imp_temp["code"] + m_imp_temp["homolog"] + m_imp_temp["testado"]
    total_sem_impacto = m_ni_temp["aberto"] + m_ni_temp["fazendo"] + m_ni_temp["code"] + m_ni_temp["homolog"] + m_ni_temp["testado"]
    total_geral = total_com_impacto + total_sem_impacto
    
    st.markdown(f'''
    <div style="margin-bottom: 30px;">
        <div class="kpi-grid" style="grid-template-columns: repeat(3, 1fr); gap: 20px; max-width: 900px; margin: 0 auto;">
            <div class="kpi-card" style="background: rgba(99, 102, 241, 0.15); border: 1px solid rgba(99, 102, 241, 0.3); backdrop-filter: blur(10px);">
                <div class="kpi-icon" style="font-size: 2.5rem;">📊</div>
                <div class="kpi-value" style="font-size: 2.8rem; font-weight: bold; color: #a5b4fc;">{total_geral}</div>
                <div class="kpi-label" style="font-size: 1.05rem; font-weight: 500; color: #c7d2fe;">Total Geral de Bugs</div>
            </div>
            <div class="kpi-card" style="background: rgba(239, 68, 68, 0.15); border: 1px solid rgba(239, 68, 68, 0.3); backdrop-filter: blur(10px);">
                <div class="kpi-icon" style="font-size: 2.5rem;">🔴</div>
                <div class="kpi-value" style="font-size: 2.8rem; font-weight: bold; color: #fca5a5;">{total_com_impacto}</div>
                <div class="kpi-label" style="font-size: 1.05rem; font-weight: 500; color: #fecaca;">Bugs com Impacto</div>
            </div>
            <div class="kpi-card" style="background: rgba(251, 191, 36, 0.15); border: 1px solid rgba(251, 191, 36, 0.3); backdrop-filter: blur(10px);">
                <div class="kpi-icon" style="font-size: 2.5rem;">🟡</div>
                <div class="kpi-value" style="font-size: 2.8rem; font-weight: bold; color: #fde68a;">{total_sem_impacto}</div>
                <div class="kpi-label" style="font-size: 1.05rem; font-weight: 500; color: #fef3c7;">Bugs sem Impacto</div>
            </div>
        </div>
    </div>
    ''', unsafe_allow_html=True)
    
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
        out = out.mask(s.isin(["produção", "producao", "prod"]), "Produção")
        out = out.mask(s.isin(["prod - em acompanhamento", "em acompanhamento"]), "Prod - em acompanhamento")
        # fallback: se nada bateu, usa categoria como "outros" (não entra nos cartões principais)
        out = out.fillna("Outros")
        return out

    def _kpi_table_by_product(df_src: pd.DataFrame) -> pd.DataFrame:
        if df_src.empty:
            return pd.DataFrame(columns=[
                "Produto", "Com impacto", "Sem impacto", "Abertos", "Fazendo", "Code review", "Homologação", "Testado", "Produção", "Prod - em acompanhamento"
            ])
        tmp = df_src.copy()
        tmp["Estágio"] = _stage_bucket_from_cols(tmp["status_raw"], tmp["categoria"])
        # totais por impacto
        imp = (tmp[tmp["is_bug"]]
               .groupby("produto", as_index=False).size().rename(columns={"size":"Com impacto"}))
        ni  = (tmp[tmp["is_noimp"]]
               .groupby("produto", as_index=False).size().rename(columns={"size":"Sem impacto"}))
        # estágio (todos)
        stage = (tmp[tmp["Estágio"].isin(["Abertos","Fazendo","Code review","Homologação","Testado","Produção","Prod - em acompanhamento"])]
                 .groupby(["produto","Estágio"], as_index=False).size())
        stage_pivot = stage.pivot_table(index="produto", columns="Estágio", values="size", fill_value=0).reset_index()
        # join
        base = pd.DataFrame({"produto": tmp["produto"].unique()})
        out = (base
               .merge(imp, how="left", on="produto")
               .merge(ni,  how="left", on="produto")
               .merge(stage_pivot, how="left", on="produto"))
        out = out.fillna(0).rename(columns={"produto":"Produto"})
        
        # Garantir ordem das colunas
        cols_ordered = ["Produto", "Com impacto", "Sem impacto", "Abertos", "Fazendo", "Code review", "Homologação", "Testado", "Produção", "Prod - em acompanhamento"]
        for col in cols_ordered[1:]:  # pula "Produto"
            if col not in out.columns:
                out[col] = 0
            out[col] = out[col].astype(int)
        
        # Reordenar colunas
        out = out[cols_ordered]
        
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
                "Produção": st.column_config.NumberColumn(format="%d"),
                "Prod - em acompanhamento": st.column_config.NumberColumn(format="%d"),
            }
        )
    st.markdown('</div>', unsafe_allow_html=True)


# -------- Tendências --------
if active_tab == "📅 Tendências":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()
        
    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    
    # ============= HEADER COM RESUMO EXECUTIVO =============
    st.markdown("### 📅 Tendências de Criação de Bugs")
    st.markdown("Analise padrões temporais de abertura de bugs e identifique sazonalidades por produto e tipo.")
    
    # KPIs do período atual vs anterior - Design melhorado
    now_ts = pd.Timestamp.now(tz=TZ)
    # Suprimir warning sobre timezone ao converter para Period (é esperado)
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        cur_month = str(now_ts.to_period('M'))
        prev_month = str((now_ts - pd.DateOffset(months=1)).to_period('M'))

    def _count_created_in_month(df_src: pd.DataFrame, month_str: str) -> int:
        """Conta todos os bugs CRIADOS no mês, independente do status atual"""
        if df_src is None or df_src.empty:
            return 0
        ms = to_month_str(df_src["created_dt"])
        return int((ms == month_str).sum())

    imp_cur = _count_created_in_month(df_bug, cur_month)
    imp_prev = _count_created_in_month(df_bug, prev_month)
    ni_cur = _count_created_in_month(df_noimp, cur_month)
    ni_prev = _count_created_in_month(df_noimp, prev_month)
    
    total_cur = imp_cur + ni_cur
    total_prev = imp_prev + ni_prev

    def _pct_delta(cur: int, prev: int) -> str:
        if prev == 0:
            return "(+100%)" if cur > 0 else "(0%)"
        try:
            p = (cur - prev) / prev * 100.0
            sign = "+" if p >= 0 else ""
            return f"{sign}{p:.0f}%"
        except Exception:
            return ""

    delta_imp = _pct_delta(imp_cur, imp_prev)
    delta_ni = _pct_delta(ni_cur, ni_prev)
    delta_total = _pct_delta(total_cur, total_prev)
    
    # Formatar mês atual de forma mais amigável
    mes_atual_fmt = now_ts.strftime("%B/%Y").capitalize()
    mes_anterior_fmt = (now_ts - pd.DateOffset(months=1)).strftime("%B/%Y").capitalize()

    # Cards de resumo em destaque
    st.markdown(f"#### 📊 Bugs Criados — {mes_atual_fmt}")
    k1, k2, k3, k4 = st.columns(4)
    with k1:
        st.metric(
            label="🔴 Com impacto",
            value=imp_cur,
            delta=delta_imp,
            help=f"Mês anterior ({mes_anterior_fmt}): {imp_prev}"
        )
    with k2:
        st.metric(
            label="🟡 Sem impacto",
            value=ni_cur,
            delta=delta_ni,
            help=f"Mês anterior ({mes_anterior_fmt}): {ni_prev}"
        )
    with k3:
        st.metric(
            label="📈 Total",
            value=total_cur,
            delta=delta_total,
            help=f"Mês anterior ({mes_anterior_fmt}): {total_prev}"
        )
    with k4:
        taxa_impacto = (imp_cur / total_cur * 100) if total_cur > 0 else 0
        st.metric(
            label="⚡ Taxa de impacto",
            value=f"{taxa_impacto:.1f}%",
            help="Percentual de bugs com impacto em relação ao total"
        )
    
    st.markdown("---")
    
    # ============= FILTROS E CONTROLES - Reorganizados =============
    col_filtros1, col_filtros2 = st.columns([2, 3])
    
    with col_filtros1:
        st.markdown("**🎯 Visualização**")
        scope = st.radio(
            "Tipo de análise",
            ["Com impacto", "Sem impacto"],
            index=0,  # Default: Com impacto
            horizontal=False,
            key="trend_scope",
            help="Escolha o escopo da análise temporal"
        )
    
    with col_filtros2:
        st.markdown("**🔧 Configurações**")
        
        # Produtos
        all_products = sorted(df_all_bugs["produto"].unique().tolist())
        sel_products = st.multiselect(
            "Produtos",
            options=["Todos"] + all_products,
            default=["Todos"],
            key="trend_products",
            help="Filtre por produtos específicos ou veja todos"
        )
        
        if not sel_products:
            st.warning("⚠️ Selecione ao menos um produto.")
            st.stop()
        
        # Período e opções visuais em linha
        col_op1, col_op2 = st.columns(2)
        with col_op1:
            range_opts = ["3 meses", "6 meses", "1 ano", "Todo período"]
            period = st.selectbox(
                "📅 Período",
                options=range_opts,
                index=3,  # Default: Todo período
                key="trend_period"
            )
        with col_op2:
            chart_type = st.selectbox(
                "📈 Gráfico",
                ["Linhas", "Área", "Barras"],
                index=0,
                key="trend_chart_type"
            )

    def _filter_by_period(df: pd.DataFrame, period: str) -> pd.DataFrame:
        """Filtra o DataFrame pelo período selecionado"""
        if period == "Todo período" or df.empty:
            return df
        today = pd.Timestamp.now(tz=TZ)
        months = 12 if period == "1 ano" else (6 if period == "6 meses" else 3)
        cutoff = (today - pd.DateOffset(months=months)).tz_localize(None)
        return df[df["MesTS"] >= cutoff].copy()

    def _make_month_df(df_base: pd.DataFrame, tipo_label: Optional[str] = None) -> pd.DataFrame:
        if df_base is None or df_base.empty:
            return pd.DataFrame(columns=["Mes","Quantidade","MesTS","MesPT","Produto"] + (["Tipo"] if tipo_label else []))
            
        # Filtrar por produtos selecionados
        if sel_products != ["Todos"]:
            df_base = df_base[df_base["produto"].isin(sel_products)].copy()
            
        dfm = (df_base.assign(Mes=to_month_str(df_base["created_dt"]))
                     .groupby(["Mes","produto"], as_index=False).size().rename(columns={"size":"Quantidade","produto":"Produto"}))
        if dfm.empty:
            return pd.DataFrame(columns=["Mes","Quantidade","MesTS","MesPT","Produto"] + (["Tipo"] if tipo_label else []))
        dfm["MesTS"] = pd.to_datetime(dfm["Mes"] + "-01", errors="coerce")
        PT = ["jan","fev","mar","abr","mai","jun","jul","ago","set","out","nov","dez"]
        dfm["MesPT"] = dfm["MesTS"].dt.month.apply(lambda m: PT[m-1]) + "/" + dfm["MesTS"].dt.year.astype(str)
        if tipo_label: dfm["Tipo"] = tipo_label
        return dfm

    def _show_kpi_cards(df: pd.DataFrame, title: str):
        """Exibe cards com métricas resumidas do período."""
        if df.empty:
            return
        
        # Agrupar por mês para métricas gerais
        df_mensal = df.groupby("MesTS")["Quantidade"].sum().reset_index()
            
        total = int(df["Quantidade"].sum())
        media = df_mensal["Quantidade"].mean()
        max_mes = df_mensal.loc[df_mensal["Quantidade"].idxmax()]
        max_mes_nome = pd.to_datetime(max_mes["MesTS"]).strftime("%b/%Y")
        
        # Calcular variação % em relação ao mês anterior
        if len(df_mensal) > 1:
            ultimo_mes = df_mensal.iloc[-1]
            mes_anterior = df_mensal.iloc[-2]
            var_perc = ((ultimo_mes["Quantidade"] - mes_anterior["Quantidade"]) / mes_anterior["Quantidade"]) * 100 if mes_anterior["Quantidade"] > 0 else 0
        else:
            var_perc = 0.0
        
        # Tendência geral (comparando primeira metade vs segunda metade)
        meio = len(df_mensal) // 2
        if meio > 0:
            media_inicial = df_mensal.iloc[:meio]["Quantidade"].mean()
            media_final = df_mensal.iloc[meio:]["Quantidade"].mean()
            tendencia = "📈 Crescente" if media_final > media_inicial else ("📉 Decrescente" if media_final < media_inicial else "➡️ Estável")
        else:
            tendencia = "—"
            
        # Exibir cards em grid
        st.markdown(f"##### {title}")
        cols = st.columns(5)
        with cols[0]:
            st.metric("Total", total)
        with cols[1]:
            st.metric("Média/mês", f"{media:.1f}")
        with cols[2]:
            st.metric("Pico", f"{int(max_mes['Quantidade'])} ({max_mes_nome})")
        with cols[3]:
            st.metric("Variação", f"{var_perc:+.1f}%", help="Em relação ao mês anterior")
        with cols[4]:
            st.markdown(f"**Tendência**<br>{tendencia}", unsafe_allow_html=True)
    
    st.markdown("---")
    
    # ============= VISUALIZAÇÕES POR ESCOPO =============
    if scope == "Com impacto":
        df_month = _make_month_df(df_bug)
        if df_month.empty:
            st.info("💡 Sem dados de criação por mês (com impacto).")
        else:
            st.markdown("### 🔴 Bugs com Impacto — Análise Temporal")
            _show_kpi_cards(df_month, "📊 Resumo do Período")
            
            # Filtrar período selecionado
            df_month = _filter_by_period(df_month, period)
            
            if df_month.empty:
                st.warning(f"⚠️ Nenhum dado disponível para o período selecionado ({period}).")
            else:
                # Preparar dados
                df_month = df_month.sort_values("MesTS")
                
                # Criar gráfico baseado no tipo escolhido
                base = alt.Chart(df_month)
                
                if chart_type == "Barras":
                    main_chart = base.mark_bar(
                        cornerRadiusTopLeft=3,
                        cornerRadiusTopRight=3
                    ).encode(
                        x=alt.X("MesPT:N", 
                               sort=alt.SortField(field="MesTS", order="ascending"),
                               title="Mês",
                               axis=alt.Axis(labelAngle=-45, labelFontSize=11)),
                        y=alt.Y("Quantidade:Q", 
                               title="Quantidade de Bugs",
                               axis=alt.Axis(labelFontSize=11)),
                        xOffset=alt.XOffset("Produto:N"),
                        color=alt.Color("Produto:N", 
                                       title="Produto",
                                       scale=alt.Scale(scheme="category20")),
                        tooltip=[
                            alt.Tooltip("MesPT:N", title="Mês"),
                            alt.Tooltip("Produto:N", title="Produto"),
                            alt.Tooltip("Quantidade:Q", title="Bugs", format=",.0f")
                        ]
                    )
                elif chart_type == "Área":
                    main_chart = base.mark_area(
                        opacity=0.7,
                        line=True
                    ).encode(
                        x=alt.X("MesPT:N", 
                               sort=alt.SortField(field="MesTS", order="ascending"),
                               title="Mês",
                               axis=alt.Axis(labelAngle=-45, labelFontSize=11)),
                        y=alt.Y("Quantidade:Q", 
                               title="Quantidade de Bugs",
                               stack=None,
                               axis=alt.Axis(labelFontSize=11)),
                        color=alt.Color("Produto:N", 
                                       title="Produto",
                                       scale=alt.Scale(scheme="category20")),
                        tooltip=[
                            alt.Tooltip("MesPT:N", title="Mês"),
                            alt.Tooltip("Produto:N", title="Produto"),
                            alt.Tooltip("Quantidade:Q", title="Bugs", format=",.0f")
                        ]
                    )
                else:  # Linhas
                    main_chart = base.mark_line(
                        point=alt.OverlayMarkDef(filled=True, size=60),
                        strokeWidth=2.5
                    ).encode(
                        x=alt.X("MesPT:N", 
                               sort=alt.SortField(field="MesTS", order="ascending"),
                               title="Mês",
                               axis=alt.Axis(labelAngle=-45, labelFontSize=11)),
                        y=alt.Y("Quantidade:Q", 
                               title="Quantidade de Bugs",
                               axis=alt.Axis(labelFontSize=11)),
                        color=alt.Color("Produto:N", 
                                       title="Produto",
                                       scale=alt.Scale(scheme="category20")),
                        tooltip=[
                            alt.Tooltip("MesPT:N", title="Mês"),
                            alt.Tooltip("Produto:N", title="Produto"),
                            alt.Tooltip("Quantidade:Q", title="Bugs", format=",.0f")
                        ]
                    )
                
                # Configurar propriedades do gráfico
                chart = main_chart.properties(
                    height=450,
                    width="container"
                ).configure_axis(
                    labelFontSize=11,
                    titleFontSize=13,
                    grid=True,
                    gridOpacity=0.2
                ).configure_legend(
                    titleFontSize=12,
                    labelFontSize=11,
                    orient="top",
                    direction="horizontal",
                    titleAnchor="start"
                )
                
                st.altair_chart(chart, width="stretch")
            
            # Drill-down por mês - Melhorado
            with st.expander("🔍 Explorar Detalhes por Mês", expanded=False):
                if df_month.empty:
                    st.info("Sem dados para explorar.")
                else:
                    # Mostrar meses únicos em ordem reversa (mais recente primeiro)
                    meses = df_month.sort_values("MesTS", ascending=False)["MesPT"].unique()
                    
                    col_sel, col_exp = st.columns([1, 3])
                    with col_sel:
                        mes_sel = st.selectbox(
                            "📅 Selecione o mês:",
                            meses,
                            key="trend_drill_imp"
                        )
                    
                    if mes_sel:
                        df_mes = df_month[df_month["MesPT"] == mes_sel].copy().sort_values("Quantidade", ascending=False)
                        total_mes = int(df_mes["Quantidade"].sum())
                        
                        with col_exp:
                            st.markdown(f"**Total de bugs em {mes_sel}:** `{total_mes}`")
                        
                        # Visualizações lado a lado
                        col_viz1, col_viz2 = st.columns([1, 2])
                        
                        with col_viz1:
                            # Gráfico de pizza com percentual calculado
                            df_mes_pie = df_mes.copy()
                            df_mes_pie["Percentual"] = (df_mes_pie["Quantidade"] / total_mes * 100).round(1)
                            
                            pie = alt.Chart(df_mes_pie).mark_arc(
                                innerRadius=50,
                                outerRadius=100
                            ).encode(
                                theta=alt.Theta("Quantidade:Q", stack=True),
                                color=alt.Color("Produto:N",
                                               scale=alt.Scale(scheme="category20"),
                                               legend=None),
                                tooltip=[
                                    alt.Tooltip("Produto:N", title="Produto"),
                                    alt.Tooltip("Quantidade:Q", title="Bugs", format=",.0f"),
                                    alt.Tooltip("Percentual:Q", title="% do total", format=".1f")
                                ]
                            ).properties(
                                width=220,
                                height=220,
                                title=f"Distribuição em {mes_sel}"
                            )
                            st.altair_chart(pie, width="stretch")
                        
                        with col_viz2:
                            # Tabela detalhada com percentuais
                            df_mes_show = df_mes[["Produto", "Quantidade"]].copy()
                            df_mes_show["% do Total"] = (df_mes_show["Quantidade"] / total_mes * 100).round(1)
                            df_mes_show["% do Total"] = df_mes_show["% do Total"].astype(str) + "%"
                            
                            st.dataframe(
                                df_mes_show,
                                width="stretch",
                                hide_index=True
                            )
                            
                            # Botão para exportar
                            csv_mes = df_mes.to_csv(index=False).encode("utf-8-sig")
                            st.download_button(
                                "⬇️ Exportar CSV",
                                data=csv_mes,
                                file_name=f"bugs_impacto_{mes_sel.replace('/','-')}.csv",
                                mime="text/csv",
                                width="stretch"
                            )

    elif scope == "Sem impacto":
        df_month = _make_month_df(df_noimp)
        if df_month.empty:
            st.info("💡 Sem dados de criação por mês (sem impacto).")
        else:
            st.markdown("### 🟡 Bugs sem Impacto — Análise Temporal")
            _show_kpi_cards(df_month, "📊 Resumo do Período")
            
            # Filtrar período selecionado
            df_month = _filter_by_period(df_month, period)
                
            if df_month.empty:
                st.warning(f"⚠️ Nenhum dado disponível para o período selecionado ({period}).")
            else:
                # Preparar dados
                df_month = df_month.sort_values("MesTS")
                
                # Criar gráfico baseado no tipo escolhido (código reutilizado)
                base = alt.Chart(df_month)
                
                if chart_type == "Barras":
                    main_chart = base.mark_bar(cornerRadiusTopLeft=3, cornerRadiusTopRight=3).encode(
                        x=alt.X("MesPT:N", sort=alt.SortField(field="MesTS", order="ascending"),
                               title="Mês", axis=alt.Axis(labelAngle=-45, labelFontSize=11)),
                        y=alt.Y("Quantidade:Q", title="Quantidade de Bugs", axis=alt.Axis(labelFontSize=11)),
                        xOffset=alt.XOffset("Produto:N"),
                        color=alt.Color("Produto:N", title="Produto", scale=alt.Scale(scheme="tableau20")),
                        tooltip=[alt.Tooltip("MesPT:N", title="Mês"), alt.Tooltip("Produto:N", title="Produto"),
                                alt.Tooltip("Quantidade:Q", title="Bugs", format=",.0f")]
                    )
                elif chart_type == "Área":
                    main_chart = base.mark_area(opacity=0.7, line=True).encode(
                        x=alt.X("MesPT:N", sort=alt.SortField(field="MesTS", order="ascending"),
                               title="Mês", axis=alt.Axis(labelAngle=-45, labelFontSize=11)),
                        y=alt.Y("Quantidade:Q", title="Quantidade de Bugs", stack=None, axis=alt.Axis(labelFontSize=11)),
                        color=alt.Color("Produto:N", title="Produto", scale=alt.Scale(scheme="tableau20")),
                        tooltip=[alt.Tooltip("MesPT:N", title="Mês"), alt.Tooltip("Produto:N", title="Produto"),
                                alt.Tooltip("Quantidade:Q", title="Bugs", format=",.0f")]
                    )
                else:  # Linhas
                    main_chart = base.mark_line(point=alt.OverlayMarkDef(filled=True, size=60), strokeWidth=2.5).encode(
                        x=alt.X("MesPT:N", sort=alt.SortField(field="MesTS", order="ascending"),
                               title="Mês", axis=alt.Axis(labelAngle=-45, labelFontSize=11)),
                        y=alt.Y("Quantidade:Q", title="Quantidade de Bugs", axis=alt.Axis(labelFontSize=11)),
                        color=alt.Color("Produto:N", title="Produto", scale=alt.Scale(scheme="tableau20")),
                        tooltip=[alt.Tooltip("MesPT:N", title="Mês"), alt.Tooltip("Produto:N", title="Produto"),
                                alt.Tooltip("Quantidade:Q", title="Bugs", format=",.0f")]
                    )
                
                chart = main_chart.properties(height=450, width="container").configure_axis(
                    labelFontSize=11, titleFontSize=13, grid=True, gridOpacity=0.2
                ).configure_legend(
                    titleFontSize=12, labelFontSize=11, orient="top", direction="horizontal", titleAnchor="start"
                )
                
                st.altair_chart(chart, width="stretch")
            
            # Drill-down
            with st.expander("🔍 Explorar Detalhes por Mês", expanded=False):
                if df_month.empty:
                    st.info("Sem dados para explorar.")
                else:
                    meses = df_month.sort_values("MesTS", ascending=False)["MesPT"].unique()
                    col_sel, col_exp = st.columns([1, 3])
                    with col_sel:
                        mes_sel = st.selectbox("📅 Selecione o mês:", meses, key="trend_drill_ni")
                    
                    if mes_sel:
                        df_mes = df_month[df_month["MesPT"] == mes_sel].copy().sort_values("Quantidade", ascending=False)
                        total_mes = int(df_mes["Quantidade"].sum())
                        with col_exp:
                            st.markdown(f"**Total de bugs em {mes_sel}:** `{total_mes}`")
                        
                        col_viz1, col_viz2 = st.columns([1, 2])
                        with col_viz1:
                            pie = alt.Chart(df_mes).mark_arc(innerRadius=50, outerRadius=100).encode(
                                theta=alt.Theta("Quantidade:Q", stack=True),
                                color=alt.Color("Produto:N", scale=alt.Scale(scheme="tableau20"), legend=None),
                                tooltip=[alt.Tooltip("Produto:N", title="Produto"), alt.Tooltip("Quantidade:Q", title="Bugs", format=",.0f")]
                            ).properties(width=220, height=220, title=f"Distribuição em {mes_sel}")
                            st.altair_chart(pie, width="stretch")
                        
                        with col_viz2:
                            df_mes_show = df_mes[["Produto", "Quantidade"]].copy()
                            df_mes_show["% do Total"] = (df_mes_show["Quantidade"] / total_mes * 100).round(1).astype(str) + "%"
                            st.dataframe(df_mes_show, width="stretch", hide_index=True)
                            csv_mes = df_mes.to_csv(index=False).encode("utf-8-sig")
                            st.download_button("⬇️ Exportar CSV", data=csv_mes,
                                             file_name=f"bugs_sem_impacto_{mes_sel.replace('/','-')}.csv",
                                             mime="text/csv", width="stretch")

# -------- Lead time --------
if active_tab == "⏱️ Lead time":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()
    
    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    st.markdown('<div class="section"><h3>Lead time — comparação por impacto</h3>', unsafe_allow_html=True)

    today_lt = datetime.now(TZ).date()
    colp1, colp2, colp3, colp4 = st.columns([1, 1, 1, 1])
    with colp1:
        lt_mode = st.selectbox("Base de data para filtro", options=["Produção", "Criação"], index=0, key="lt_date_mode",
                               help="Escolha se o filtro deve considerar a data de entrada em Produção ou a data de Criação da tarefa.")
    with colp2:
        lt_prod_ini = st.date_input("Início", value=(today_lt - timedelta(days=30)), key="lt_prod_ini", format="DD/MM/YYYY")
    with colp3:
        lt_prod_fim = st.date_input("Fim", value=today_lt, min_value=lt_prod_ini, key="lt_prod_fim", format="DD/MM/YYYY")
    with colp4:
        lt_prod_filter_on = st.toggle(
            f"Filtrar por Período ({lt_mode})",
            value=False,
            key="lt_prod_enable",
            help="Quando ativo, considera apenas cards cujo campo selecionado (Produção ou Criação) está dentro do intervalo."
        )

    ids_prod_window = None
    ids_prod_window = None
    if lt_prod_filter_on:
        start_ms_prod = ms_from_date(lt_prod_ini, end_of_day=False)
        end_ms_prod   = ms_from_date(lt_prod_fim, end_of_day=True)

        ids_scope_all = st.session_state.get("df_all", df_all)["id"].astype("string").dropna().unique().tolist()

        if lt_mode == "Produção":
            # Mantém o comportamento anterior: entries em produção via log OU prod_ms
            df_prod_entries = collect_category_entries_df(ids_scope_all, start_ms_prod, end_ms_prod, target_cat="produção")
            ids_from_log = set(df_prod_entries["id"].astype("string")) if not df_prod_entries.empty else set()
            ids_from_prodms = set(df_all.loc[df_all["prod_ms"].fillna(-1).between(start_ms_prod, end_ms_prod), "id"].astype("string"))
            ids_prod_window = ids_from_log | ids_from_prodms
            st.caption(
                f"Período (Produção): **{lt_prod_ini.strftime('%d/%m/%Y')} → {lt_prod_fim.strftime('%d/%m/%Y')}** — "
                f"LOG: **{len(ids_from_log)}**, fallback(prod_ms): **{len(ids_from_prodms - ids_from_log)}**, total: **{len(ids_prod_window)}**."
            )
        else:
            # Modo Criação: filtra por date_created dentro do intervalo
            mask = df_all["date_created"].notna() & df_all["date_created"].between(start_ms_prod, end_ms_prod)
            ids_from_created = set(df_all.loc[mask, "id"].astype("string"))
            ids_prod_window = ids_from_created
            st.caption(
                f"Período (Criação): **{lt_prod_ini.strftime('%d/%m/%Y')} → {lt_prod_fim.strftime('%d/%m/%Y')}** — total: **{len(ids_prod_window)}**."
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

# -------- Tempo em status --------
if active_tab == "⏳ Tempo em status":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()

    # Função para formatar tempo em dias, horas e minutos
    def _format_time(ms: float) -> str:
        if ms <= 0:
            return "0m"
        total_seconds = int(ms / 1000)
        days = total_seconds // 86400
        hours = (total_seconds % 86400) // 3600
        minutes = (total_seconds % 3600) // 60
        
        parts = []
        if days > 0:
            parts.append(f"{days}d")
        if hours > 0:
            parts.append(f"{hours}h")
        if minutes > 0 or not parts:  # sempre mostra minutos se não houver dias/horas
            parts.append(f"{minutes}m")
        return "".join(parts)

    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    st.markdown('<div class="section"><h3>Tempo em cada status (Time-in-state)</h3>', unsafe_allow_html=True)
    
    st.markdown("##### ⚙️ Configuração da Análise")

    # Filtros básicos - reorganizados
    col_a, col_b = st.columns([1, 1])
    with col_a:
        st.markdown("**📅 Período de Análise**")
        modo_periodo = st.radio(
            "Modo de filtro",
            ["Entregues em produção (período)", "Histórico completo (desde sempre)"],
            index=0,
            key="tis_modo_periodo",
            help="Escolha como filtrar o período de análise"
        )
        
        if modo_periodo == "Entregues em produção (período)":
            start_date_prod = st.date_input("Entregues a partir de", value=(datetime.now(TZ).date() - timedelta(days=30)), key="tis_start_prod", format="DD/MM/YYYY")
            end_date_prod = st.date_input("Entregues até", value=datetime.now(TZ).date(), min_value=start_date_prod, key="tis_end_prod", format="DD/MM/YYYY")
        else:  # Histórico completo
            st.info("📊 Analisando todo o histórico disponível")
            
    with col_b:
        st.markdown("**🎯 Filtros de Escopo**")
        # Remover opção "Todos os cards" quando modo for "Entregues em produção"
        if modo_periodo == "Entregues em produção (período)":
            filtro_producao = "Apenas cards em produção"
            st.info("✅ Modo automático: apenas cards em produção")
        else:
            filtro_producao = st.radio(
                "Analisar", 
                ["Todos os cards", "Apenas cards em produção"], 
                index=0, 
                key="tis_prod_filter",
                help="Filtre apenas cards que chegaram em produção para analisar o fluxo completo"
            )
        scope = st.radio("Tipo de Bug", ["Com impacto", "Sem impacto", "Ambos"], index=0, horizontal=True, key="tis_scope")
    
    all_products = sorted(df_all_bugs["produto"].fillna("não definido").unique().tolist())
    sel_products = st.multiselect(
        "🏷️ Filtrar por Produtos", 
        options=["Todos"] + all_products, 
        default=["Todos"], 
        key="tis_products",
        help="Selecione um ou mais produtos para análise específica"
    )

    # Calcular start_ms e end_ms baseado no modo selecionado
    if modo_periodo == "Entregues em produção (período)":
        # Para esse modo, vamos usar todo o histórico mas filtrar cards pela data de chegada em produção
        start_ms = 0  # Desde sempre
        end_ms = int(datetime.now(TZ).timestamp() * 1000)  # Até agora
        periodo_descricao = f"Cards entregues entre {start_date_prod.strftime('%d/%m/%Y')} e {end_date_prod.strftime('%d/%m/%Y')}"
    else:  # Histórico completo
        start_ms = 0  # Desde sempre
        end_ms = int(datetime.now(TZ).timestamp() * 1000)  # Até agora
        periodo_descricao = "Histórico completo (desde sempre)"

    # Seleciona ids no escopo
    scope_df = df_all_bugs.copy()
    if scope == "Com impacto":
        scope_df = scope_df[scope_df["is_bug"] & ~scope_df["is_noimp"]]
    elif scope == "Sem impacto":
        scope_df = scope_df[scope_df["is_bug"] & scope_df["is_noimp"]]

    if sel_products != ["Todos"]:
        scope_df = scope_df[scope_df["produto"].isin(sel_products)]

    ids_scope = scope_df["id"].astype("string").dropna().unique().tolist()
    if not ids_scope:
        st.info("Nenhum card no escopo selecionado.")
        st.stop()

    # Carrega log de transições
    log = load_transitions_log()
    if log.empty:
        st.info("Nenhum registro de transições disponível.")
        st.stop()

    # Filtrar apenas cards que chegaram em produção (se selecionado)
    if filtro_producao == "Apenas cards em produção":
        # Se modo "Entregues em produção (período)", filtrar pela data de chegada
        if modo_periodo == "Entregues em produção (período)":
            start_prod_ms = ms_from_date(start_date_prod, end_of_day=False)
            end_prod_ms = ms_from_date(end_date_prod, end_of_day=True)
            
            # 1. Buscar via log de transições (com transição registrada)
            df_prod_entries = collect_category_entries_df(ids_scope, start_prod_ms, end_prod_ms, target_cat="produção")
            ids_from_log = set(df_prod_entries["id"].astype("string")) if not df_prod_entries.empty else set()
            
            # 2. Fallback: buscar via prod_ms (sem transição registrada)
            ids_from_prodms = set(
                scope_df.loc[scope_df["prod_ms"].fillna(-1).between(start_prod_ms, end_prod_ms), "id"].astype("string")
            )
            
            # Cards sem transição = estão no fallback mas não no log
            ids_sem_transicao = ids_from_prodms - ids_from_log
            
            # Combinar ambos
            ids_em_producao = list(ids_from_log | ids_from_prodms)
            periodo_info = f"entregues entre {start_date_prod.strftime('%d/%m/%Y')} e {end_date_prod.strftime('%d/%m/%Y')}"
            
            # Guardar para exibir depois
            st.session_state["tis_ids_sem_transicao"] = list(ids_sem_transicao)
            st.session_state["tis_total_log"] = len(ids_from_log)
            st.session_state["tis_total_fallback"] = len(ids_sem_transicao)
        else:
            # Histórico completo: todos os cards que chegaram em produção
            df_prod_entries = collect_category_entries_df(ids_scope, 0, int(datetime.now(TZ).timestamp() * 1000), target_cat="produção")
            ids_from_log = set(df_prod_entries["id"].astype("string")) if not df_prod_entries.empty else set()
            
            # Fallback: cards com prod_ms
            ids_from_prodms = set(scope_df.loc[scope_df["prod_ms"].notna(), "id"].astype("string"))
            
            ids_sem_transicao = ids_from_prodms - ids_from_log
            ids_em_producao = list(ids_from_log | ids_from_prodms)
            periodo_info = "que chegaram em produção (histórico completo)"
            
            # Guardar para exibir depois
            st.session_state["tis_ids_sem_transicao"] = list(ids_sem_transicao)
            st.session_state["tis_total_log"] = len(ids_from_log)
            st.session_state["tis_total_fallback"] = len(ids_sem_transicao)
        
        # Filtrar scope_df e ids_scope para incluir apenas esses cards
        scope_df = scope_df[scope_df["id"].astype("string").isin(ids_em_producao)].copy()
        ids_scope = [id for id in ids_scope if id in ids_em_producao]
        
        if not ids_scope:
            st.info(f"Nenhum card {periodo_info}.")
            st.stop()
        
        st.success(f"✅ Analisando **{len(ids_scope)} card(s)** {periodo_info}")
        st.caption(f"📊 Com transição registrada: **{st.session_state['tis_total_log']}** | Sem transição (via prod_ms): **{st.session_state['tis_total_fallback']}**")
    else:
        # Limpar session state se não estiver filtrando por produção
        st.session_state["tis_ids_sem_transicao"] = []
        st.session_state["tis_total_log"] = 0
        st.session_state["tis_total_fallback"] = 0
    
    # Mostrar descrição do período
    st.caption(f"📅 {periodo_descricao}")

    # Mantém apenas ids do escopo (mas também precisamos de transições anteriores ao intervalo para determinar estado de entrada)
    log_ids = log[log["id"].astype("string").isin(ids_scope)].copy()

    # Para eficiência, também pegamos a última transição anterior ao start_ms para cada id (se houver)
    prev_mask = log["id"].astype("string").isin(ids_scope) & (pd.to_numeric(log["ts_ms"], errors="coerce") < int(start_ms))
    prev_trans = log.loc[prev_mask].copy() if not log.loc[prev_mask].empty else pd.DataFrame(columns=log.columns)

    # Função que calcula intervals (status, entry_ms, exit_ms) por id
    def _compute_intervals_for_id(task_id: str, created_ms: Optional[int], rows: pd.DataFrame):
        # rows must be sorted by ts_ms asc
        out = []
        if rows is None or rows.empty:
            # Sem transições: atribui todo o período ao status corrente do snapshot
            return out

        rows = rows.sort_values("ts_ms")
        ts_list = rows["ts_ms"].astype("Int64").tolist()
        from_list = rows["from_status"].astype("string").tolist()
        to_list = rows["to_status"].astype("string").tolist()

        # Se houver um evento anterior ao primeiro (prev_trans), usamos seu to_status como estado de entrada
        # Caso contrário, podemos inferir um intervalo entre created_ms e first transition.from_status
        first_ts = int(ts_list[0])
        first_from = from_list[0] if len(from_list) > 0 else None
        if created_ms is not None and created_ms < first_ts:
            # tempo entre criação e primeira transição atribuído ao from_status da primeira transição (se existir)
            entry_status = first_from if pd.notna(first_from) else None
            if entry_status:
                out.append((entry_status, int(created_ms), first_ts))

        # agora cada transition.to_status permanece até a próxima transition.ts
        for i, t in enumerate(ts_list):
            entry = int(t)
            status = to_list[i] if i < len(to_list) else None
            exit_ts = int(ts_list[i+1]) if i+1 < len(ts_list) else None
            out.append((status, entry, exit_ts))
        return out

    # Vectorized aggregation: build intervals from transitions and compute overlap with window
    # Ensure numeric
    log_ids["ts_ms"] = pd.to_numeric(log_ids["ts_ms"], errors="coerce").astype("Int64")
    # next timestamp per id
    log_ids = log_ids.sort_values(["id", "ts_ms"])  # ensure order
    log_ids["next_ts"] = log_ids.groupby(log_ids["id"].astype("string"))["ts_ms"].shift(-1)
    # intervals: start = ts_ms, end = next_ts (or end_ms for last)
    df_intervals = log_ids[["id", "to_status", "ts_ms", "next_ts"]].rename(columns={"to_status": "status", "ts_ms": "start", "next_ts": "end"}).copy()
    df_intervals["end"] = df_intervals["end"].fillna(int(end_ms)).astype("Int64")

    # rows for tasks that have a transition before the window start (state at window start)
    prev = log[(log["id"].astype("string").isin(ids_scope)) & (pd.to_numeric(log["ts_ms"], errors="coerce") < int(start_ms))].copy()
    prev = prev.sort_values(["id", "ts_ms"]).groupby(prev["id"].astype("string"), as_index=False).last()
    if not prev.empty:
        first_ts = log_ids.groupby(log_ids["id"].astype("string"))["start"].first().reset_index().rename(columns={"start": "first_ts"})
        prev = prev.rename(columns={"to_status": "status"})
        prev = prev[["id", "status"]].astype({"id": "string"})
        prev = prev.merge(first_ts, on="id", how="left")
        prev["start"] = int(start_ms)
        prev["end"] = prev["first_ts"].fillna(int(end_ms)).astype("Int64")
        prev_rows = prev[["id", "status", "start", "end"]].copy()
        prev_rows.columns = ["id", "status", "start", "end"]
        df_intervals = pd.concat([df_intervals, prev_rows], ignore_index=True, axis=0)

    # include tasks with no transitions: assign entire window to current snapshot category if possible
    ids_with_trans = set(df_intervals["id"].astype("string").unique().tolist())
    ids_no_trans = set(ids_scope) - ids_with_trans
    created_map = scope_df.set_index("id")["date_created"].to_dict()
    status_raw_map = scope_df.set_index("id")["status_raw"].to_dict()
    no_trans_rows = []
    for tid in ids_no_trans:
        created_ms = created_map.get(tid)
        if created_ms is None:
            # assign whole window to current status_raw
            status0 = status_raw_map.get(tid)
            if status0:
                no_trans_rows.append({"id": tid, "status": status0, "start": int(start_ms), "end": int(end_ms)})
            continue
        # if created inside window, assign from created to end
        try:
            if int(created_ms) <= int(end_ms):
                st_ms = max(int(created_ms), int(start_ms))
                status0 = status_raw_map.get(tid)
                if status0 and st_ms < int(end_ms):
                    no_trans_rows.append({"id": tid, "status": status0, "start": st_ms, "end": int(end_ms)})
        except Exception:
            pass
    if no_trans_rows:
        df_intervals = pd.concat([df_intervals, pd.DataFrame(no_trans_rows)], ignore_index=True, axis=0)

    # normalize types
    df_intervals["id"] = df_intervals["id"].astype("string")
    df_intervals["start"] = pd.to_numeric(df_intervals["start"], errors="coerce").astype("Int64")
    df_intervals["end"] = pd.to_numeric(df_intervals["end"], errors="coerce").astype("Int64")

    # compute overlap with window
    start_ms_i = int(start_ms)
    end_ms_i = int(end_ms)
    df_intervals["ov_start"] = np.maximum(df_intervals["start"].astype("Int64").fillna(start_ms_i).astype("int64"), start_ms_i)
    df_intervals["ov_end"] = np.minimum(df_intervals["end"].astype("Int64").fillna(end_ms_i).astype("int64"), end_ms_i)
    df_intervals["duration"] = (df_intervals["ov_end"] - df_intervals["ov_start"]).clip(lower=0)
    df_intervals = df_intervals[df_intervals["duration"] > 0].copy()

    if df_intervals.empty:
        st.info("Nenhum tempo registrado nos status dentro do período selecionado.")
        st.stop()

    # Excluir status finais (que não fazem parte do fluxo de desenvolvimento)
    # Sempre excluir, mesmo quando filtramos por cards em produção
    STATUS_FINAIS = ["produção", "closed", "cancelado", "cancelled", "descartado", "prod - em acompanhamento", 
                     "closed - em produção", "em produção", "closed - production", "production", "prod"]
    df_intervals = df_intervals[~df_intervals["status"].str.lower().isin([s.lower() for s in STATUS_FINAIS])].copy()
    
    if df_intervals.empty:
        st.info("Nenhum tempo registrado nos status de fluxo (excluindo status finais) dentro do período selecionado.")
        st.stop()

    # aggregate by status
    agg_series = df_intervals.groupby("status")["duration"].sum()
    agg = {k: int(v) for k, v in agg_series.to_dict().items()}

    # per_card aggregation (id -> list of (status,duration))
    per_card = {}
    grp = df_intervals.groupby(["id", "status"]) ["duration"].sum().reset_index()
    for _, r in grp.iterrows():
        tid = str(r["id"])
        per_card.setdefault(tid, []).append((r["status"], int(r["duration"])))

    if not agg:
        st.info("Nenhum tempo registrado nos status dentro do período selecionado.")
        st.stop()

    # Build dataframe
    rows_out = []
    for status, total_ms in agg.items():
        # quantos cards passaram por esse status
        cards = sum(1 for v in per_card.values() if any(s == status for s, _ in v))
        avg_ms = total_ms / cards if cards else 0
        rows_out.append({
            "Status": status, 
            "Total": _format_time(total_ms),
            "Total (horas)": round(total_ms/3600000, 2),  # manter para o gráfico
            "Cards": cards, 
            "Média": _format_time(avg_ms)
        })

    df_tis = pd.DataFrame(rows_out).sort_values("Total (horas)", ascending=False)
    
    # Resumo executivo no topo
    st.markdown("---")
    total_cards_analisados = len(per_card)
    total_tempo_ms = sum(agg.values())
    status_mais_demorado = df_tis.iloc[0]["Status"] if not df_tis.empty else "-"
    tempo_mais_demorado = df_tis.iloc[0]["Total"] if not df_tis.empty else "-"
    
    col_r1, col_r2, col_r3, col_r4 = st.columns(4)
    with col_r1:
        st.metric("📦 Cards Analisados", total_cards_analisados)
    with col_r2:
        st.metric("⏱️ Tempo Total Acumulado", _format_time(total_tempo_ms))
    with col_r3:
        st.metric("🔴 Status com Mais Tempo", status_mais_demorado)
    with col_r4:
        st.metric("⚠️ Tempo no Gargalo", tempo_mais_demorado)
    
    st.markdown("---")

    # Exibir sem a coluna de horas (só para ordenação/gráfico)
    # Adicionar destaque visual para status com mais tempo
    st.markdown("##### 📊 Tempo por Status")
    st.caption("Status ordenados por tempo total decrescente. Identifique gargalos facilmente.")
    st.dataframe(
        df_tis[["Status", "Total", "Cards", "Média"]], 
        width="stretch", 
        hide_index=True,
        column_config={
            "Status": st.column_config.TextColumn("Status", width="medium"),
            "Total": st.column_config.TextColumn("⏱️ Tempo Total", width="small"),
            "Cards": st.column_config.NumberColumn("📦 Qtd Cards", width="small"),
            "Média": st.column_config.TextColumn("📊 Média por Card", width="small")
        }
    )

    # Chart com melhorias visuais
    st.markdown("##### 📈 Visualização Comparativa")
    try:
        chart = alt.Chart(df_tis).mark_bar(
            cornerRadiusTopLeft=5,
            cornerRadiusTopRight=5
        ).encode(
            x=alt.X("Total (horas):Q", title="Total (horas)", axis=alt.Axis(labelFontSize=11)),
            y=alt.Y("Status:N", sort="-x", title="Status", axis=alt.Axis(labelFontSize=11)),
            color=alt.Color("Total (horas):Q", 
                           scale=alt.Scale(scheme="redyellowgreen", reverse=True),
                           legend=None),
            tooltip=[
                alt.Tooltip("Status:N", title="Status"),
                alt.Tooltip("Total:N", title="Tempo Total"),
                alt.Tooltip("Cards:Q", title="Quantidade de Cards"),
                alt.Tooltip("Média:N", title="Média por Card")
            ]
        ).properties(height=max(400, len(df_tis) * 30))
        
        st.altair_chart(chart, width="stretch")
    except Exception:
        pass

    # Expander com top cards por status
    with st.expander("Ver cards que mais ficaram em um status (top 20)"):
        status_sel = st.selectbox("Status", options=df_tis["Status"].tolist(), key="tis_status_sel")
        items = []
        for tid, lst in per_card.items():
            total = sum(d for s, d in lst if s == status_sel)
            if total > 0:
                items.append((tid, total))
        items = sorted(items, key=lambda x: x[1], reverse=True)[:20]
        out_rows = []
        for tid, tms in items:
            # Buscar informações do card
            card_info = scope_df.loc[scope_df["id"].astype("string") == tid]
            if not card_info.empty:
                nome = card_info["name"].iloc[0]
                prod = card_info["produto"].iloc[0]
                status_atual = card_info["status_raw"].iloc[0]
            else:
                nome = "-"
                prod = "-"
                status_atual = "-"
            
            # Buscar data inicial e final do status selecionado diretamente no log de transições
            # Para garantir que pegamos a data REAL da transição, não a ajustada pelo período
            log_card = log[log["id"].astype("string") == tid].copy()
            
            if not log_card.empty:
                log_card["ts_ms"] = pd.to_numeric(log_card["ts_ms"], errors="coerce")
                # Encontrar quando entrou no status (to_status == status_sel)
                entradas = log_card[log_card["to_status"] == status_sel].copy()
                
                if not entradas.empty:
                    # Primeira vez que entrou nesse status
                    data_inicial = pd.to_datetime(entradas["ts_ms"].min(), unit="ms", utc=True).tz_convert(TZ).strftime("%d/%m/%Y %H:%M")
                    
                    # Verificar se saiu do status (from_status == status_sel)
                    saidas = log_card[log_card["from_status"] == status_sel].copy()
                    if not saidas.empty:
                        # Última vez que saiu desse status
                        data_final = pd.to_datetime(saidas["ts_ms"].max(), unit="ms", utc=True).tz_convert(TZ).strftime("%d/%m/%Y %H:%M")
                    else:
                        # Ainda está no status
                        data_final = "Ainda no status"
                else:
                    # Card pode ter sido criado nesse status (sem transição TO)
                    # Buscar date_created se o status atual for o status_sel
                    if status_atual == status_sel and not card_info.empty:
                        created = card_info["date_created"].iloc[0]
                        if pd.notna(created):
                            data_inicial = pd.to_datetime(created, unit="ms", utc=True).tz_convert(TZ).strftime("%d/%m/%Y %H:%M")
                            data_final = "Ainda no status"
                        else:
                            data_inicial = "-"
                            data_final = "-"
                    else:
                        data_inicial = "-"
                        data_final = "-"
            else:
                data_inicial = "-"
                data_final = "-"
            
            out_rows.append({
                "Card": nome,
                "Produto": prod,
                "Entrada": data_inicial,
                "Saída": data_final,
                "Tempo": _format_time(tms),
                "Status atual": status_atual
            })
        st.dataframe(pd.DataFrame(out_rows), width="stretch", hide_index=True)

    # Timeline por card
    with st.expander("Visualizar timeline de um card"):
        # Criar mapeamento de descrição para ID
        sample_ids = list(ids_scope)[:200]
        card_options = {}
        for tid in sample_ids:
            card_info = scope_df.loc[scope_df["id"].astype("string") == tid]
            if not card_info.empty:
                nome = card_info["name"].iloc[0]
                card_options[f"{nome} (ID: {tid})"] = tid
            else:
                card_options[f"ID: {tid}"] = tid
        
        sel_display = st.selectbox("Escolha um card", options=list(card_options.keys()), index=0, key="tis_timeline_id")
        sel_id = card_options[sel_display]
        
        if sel_id:
            # build intervals for this id
            df_id = df_intervals[df_intervals["id"].astype("string") == sel_id].copy()
            if df_id.empty:
                st.info("Nenhuma transição registrada para este card no período.")
            else:
                # convert to datetimes for chart
                df_id["start_dt"] = pd.to_datetime(df_id["ov_start"], unit="ms", utc=True).dt.tz_convert(TZ).dt.tz_localize(None)
                df_id["end_dt"] = pd.to_datetime(df_id["ov_end"], unit="ms", utc=True).dt.tz_convert(TZ).dt.tz_localize(None)
                df_id["status_norm"] = df_id["status"].astype(str)

                gantt = alt.Chart(df_id).mark_bar().encode(
                    x=alt.X("start_dt:T", title="Início"),
                    x2=alt.X2("end_dt:T"),
                    y=alt.Y("status_norm:N", title="Status"),
                    color=alt.Color("status_norm:N", legend=None),
                    tooltip=[alt.Tooltip("status_norm:N", title="Status"), alt.Tooltip("start_dt:T", title="Início"), alt.Tooltip("end_dt:T", title="Fim")]
                ).properties(height=200)

                st.altair_chart(gantt, width="stretch")

                # show raw transitions for the card
                events = log[log["id"].astype("string") == sel_id].copy()
                if not events.empty:
                    events["ts_dt"] = pd.to_datetime(events["ts_ms"].astype("Int64"), unit="ms", utc=True).dt.tz_convert(TZ).dt.tz_localize(None)
                    st.dataframe(events[["ts_dt", "from_status", "to_status"]].sort_values("ts_dt"), width="stretch", hide_index=True)
                    csv_ev = events.to_csv(index=False).encode("utf-8-sig")
                    st.download_button("⬇️ Exportar transições do card", data=csv_ev, file_name=f"transicoes_{sel_id}.csv", mime="text/csv")
    
    # Exibir cards sem transição registrada (se houver)
    if st.session_state.get("tis_ids_sem_transicao") and len(st.session_state["tis_ids_sem_transicao"]) > 0:
        st.markdown("---")
        st.warning(f"⚠️ **{st.session_state['tis_total_fallback']} card(s) sem transição registrada no log**")
        st.caption("Estes cards foram identificados apenas via campo `prod_ms`. Sem histórico de transições, não é possível calcular o tempo em cada status com precisão.")
        
        with st.expander(f"Ver {st.session_state['tis_total_fallback']} cards sem transição"):
            ids_sem_trans = st.session_state["tis_ids_sem_transicao"]
            cards_sem_trans = scope_df[scope_df["id"].astype("string").isin(ids_sem_trans)].copy()
            
            if not cards_sem_trans.empty:
                df_display = pd.DataFrame({
                    "ID": cards_sem_trans["id"],
                    "Nome": cards_sem_trans["name"],
                    "Produto": cards_sem_trans["produto"],
                    "Status Atual": cards_sem_trans["status_raw"],
                    "Criado em": cards_sem_trans["date_created"].map(_fmt),
                    "Produção (prod_ms)": cards_sem_trans["prod_ms"].map(_fmt),
                    "URL": cards_sem_trans["url"]
                })
                
                st.dataframe(
                    df_display,
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "Nome": st.column_config.TextColumn("Nome", width="medium"),
                        "URL": st.column_config.LinkColumn("Link")
                    }
                )
                
                csv_sem_trans = df_display.to_csv(index=False).encode("utf-8-sig")
                st.download_button(
                    "⬇️ Exportar cards sem transição",
                    data=csv_sem_trans,
                    file_name="cards_sem_transicao.csv",
                    mime="text/csv"
                )

# -------- 📸 Snapshot --------
if active_tab == "📸 Snapshot":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()
    
    st.markdown('<div class="section">', unsafe_allow_html=True)
    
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

    mode = st.radio("Modo", ["Dia único", "Intervalos pré-definidos"], key="snap_mode", index=0, horizontal=True)
    
    if mode == "Dia único":
        end_dt = st.date_input("Data do snapshot", value=date.today(), key="snap_date", format="DD/MM/YYYY")
        end_ms = int(datetime.combine(end_dt, dtime.max, tzinfo=TZ).timestamp() * 1000)
        df_kpis, metrics = _kpis_snapshot_por_tipo(df_src, end_ms)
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
        df_kpis, metrics = _kpis_snapshot_por_tipo(df_src, end_ms)
    
    # opção para exibir movimentos (detalhes) — por padrão ocultos para reduzir ruído
    show_movs = st.checkbox("Mostrar movimentações", value=False, key="snap_show_movs")
    
    # Mostrar Snapshot consolidado (totais gerais sem separação por produto)
    st.markdown("#### Snapshot consolidado — Estado atual")
    df_snap_total = snapshot_subset(df_src, end_ms)
    
    # Calcular cards CRIADOS no período filtrado
    if mode == "Dia único":
        start_ms_criacao = ms_from_date(end_dt, end_of_day=False)
        end_ms_criacao = _eod_ms(end_dt)
    else:
        start_ms_criacao = start_ms
        end_ms_criacao = end_ms
    
    df_criados = df_src[
        df_src["date_created"].fillna(-1).between(start_ms_criacao, end_ms_criacao)
    ].copy()
    
    total_criados = len(df_criados)
    criados_com_impacto = len(df_criados[df_criados["Tipo"]=="Com impacto"])
    criados_sem_impacto = len(df_criados[df_criados["Tipo"]=="Sem impacto"])
    
    # Mostrar métricas de cards criados no período
    st.markdown("##### 📅 Cards criados no período")
    col_c1, col_c2, col_c3 = st.columns(3)
    with col_c1:
        st.metric("Total criados", total_criados)
    with col_c2:
        st.metric("🔴 Bugs de impacto", criados_com_impacto)
    with col_c3:
        st.metric("🟡 Bugs sem impacto", criados_sem_impacto)
    
    # Drilldown dos cards criados
    if total_criados > 0:
        with st.expander(f"📋 Detalhes dos {total_criados} cards criados no período", expanded=False):
            df_criados_display = pd.DataFrame({
                "ID": df_criados["id"],
                "Nome": df_criados["name"],
                "Tipo": df_criados["Tipo"],
                "Produto": df_criados["produto"],
                "Status atual": df_criados["status_raw"],
                "Prioridade": df_criados["prioridade"],
                "Criado em": df_criados["date_created"].map(_fmt),
                "URL": df_criados["url"],
            })
            
            st.dataframe(
                df_criados_display.sort_values("Criado em", ascending=False),
                width="stretch",
                hide_index=True,
                height=400,
                column_config={
                    "Nome": st.column_config.TextColumn("Nome", width="medium"),
                    "URL": st.column_config.LinkColumn("Link para Tarefa")
                }
            )
            
            csv_criados = df_criados_display.to_csv(index=False).encode("utf-8-sig")
            st.download_button(
                "⬇️ Exportar CSV — Cards criados",
                data=csv_criados,
                file_name=f"cards_criados_{end_dt.strftime('%Y%m%d')}.csv",
                mime="text/csv"
            )
    
    st.markdown("---")
    
    # Calcular KPIs por estágio
    m_total = _sumarizar_grupo(df_snap_total)
    m_imp_total = _sumarizar_grupo(df_snap_total[df_snap_total["Tipo"]=="Com impacto"])
    m_ni_total = _sumarizar_grupo(df_snap_total[df_snap_total["Tipo"]=="Sem impacto"])
    
    st.markdown(_cards_html_row(m_imp_total, title="Com impacto — Total geral"), unsafe_allow_html=True)
    
    # Gráfico de barras para "Com impacto"
    df_imp_chart = pd.DataFrame({
        "Estágio": ["Aberto", "Fazendo", "Code Review", "Homologação", "Testado"],
        "Quantidade": [m_imp_total["aberto"], m_imp_total["fazendo"], m_imp_total["code"], m_imp_total["homolog"], m_imp_total["testado"]]
    })
    
    chart_imp = alt.Chart(df_imp_chart).mark_bar(
        cornerRadiusTopLeft=8,
        cornerRadiusTopRight=8,
        size=50
    ).encode(
        x=alt.X("Estágio:N", 
                sort=["Aberto", "Fazendo", "Code Review", "Homologação", "Testado"], 
                title=None,
                axis=alt.Axis(labelAngle=0, labelFontSize=12)),
        y=alt.Y("Quantidade:Q", 
                title="Quantidade de cards",
                axis=alt.Axis(labelFontSize=11)),
        color=alt.value("#e74c3c"),
        tooltip=[
            alt.Tooltip("Estágio:N", title="Estágio"),
            alt.Tooltip("Quantidade:Q", title="Quantidade")
        ]
    ).properties(height=350)
    
    text_imp = chart_imp.mark_text(
        align='center',
        baseline='bottom',
        dy=-8,
        fontSize=16,
        fontWeight='bold',
        color='#2c3e50'
    ).encode(
        text=alt.Text('Quantidade:Q')
    )
    
    st.altair_chart(chart_imp + text_imp, width="stretch")
    
    # Totalizador para Com impacto
    total_impacto = m_imp_total["aberto"] + m_imp_total["fazendo"] + m_imp_total["code"] + m_imp_total["homolog"] + m_imp_total["testado"]
    st.markdown(f'''
    <div style="margin: 20px 0; text-align: center;">
        <div style="display: inline-block; padding: 15px 40px; background: rgba(231, 76, 60, 0.15); border: 2px solid rgba(231, 76, 60, 0.4); border-radius: 12px; backdrop-filter: blur(10px);">
            <div style="font-size: 0.95rem; color: #fca5a5; font-weight: 500; margin-bottom: 5px;">Total de Bugs com Impacto</div>
            <div style="font-size: 2.5rem; font-weight: bold; color: #ef4444;">{total_impacto}</div>
        </div>
    </div>
    ''', unsafe_allow_html=True)
    
    st.markdown(_cards_html_row(m_ni_total, title="Sem impacto — Total geral"), unsafe_allow_html=True)
    
    # Gráfico de barras para "Sem impacto"
    df_ni_chart = pd.DataFrame({
        "Estágio": ["Aberto", "Fazendo", "Code Review", "Homologação", "Testado"],
        "Quantidade": [m_ni_total["aberto"], m_ni_total["fazendo"], m_ni_total["code"], m_ni_total["homolog"], m_ni_total["testado"]]
    })
    
    chart_ni = alt.Chart(df_ni_chart).mark_bar(
        cornerRadiusTopLeft=8,
        cornerRadiusTopRight=8,
        size=50
    ).encode(
        x=alt.X("Estágio:N", 
                sort=["Aberto", "Fazendo", "Code Review", "Homologação", "Testado"], 
                title=None,
                axis=alt.Axis(labelAngle=0, labelFontSize=12)),
        y=alt.Y("Quantidade:Q", 
                title="Quantidade de cards",
                axis=alt.Axis(labelFontSize=11)),
        color=alt.value("#f39c12"),
        tooltip=[
            alt.Tooltip("Estágio:N", title="Estágio"),
            alt.Tooltip("Quantidade:Q", title="Quantidade")
        ]
    ).properties(height=350)
    
    text_ni = chart_ni.mark_text(
        align='center',
        baseline='bottom',
        dy=-8,
        fontSize=16,
        fontWeight='bold',
        color='#2c3e50'
    ).encode(
        text=alt.Text('Quantidade:Q')
    )
    
    st.altair_chart(chart_ni + text_ni, width="stretch")
    
    # Totalizador para Sem impacto
    total_sem_impacto = m_ni_total["aberto"] + m_ni_total["fazendo"] + m_ni_total["code"] + m_ni_total["homolog"] + m_ni_total["testado"]
    st.markdown(f'''
    <div style="margin: 20px 0; text-align: center;">
        <div style="display: inline-block; padding: 15px 40px; background: rgba(251, 191, 36, 0.15); border: 2px solid rgba(251, 191, 36, 0.4); border-radius: 12px; backdrop-filter: blur(10px);">
            <div style="font-size: 0.95rem; color: #fde68a; font-weight: 500; margin-bottom: 5px;">Total de Bugs sem Impacto</div>
            <div style="font-size: 2.5rem; font-weight: bold; color: #fbbf24;">{total_sem_impacto}</div>
        </div>
    </div>
    ''', unsafe_allow_html=True)
    
    # Mostrar como tabela (KPIs por produto, impacto e estágio)
    st.markdown("#### Snapshot por produto — Detalhamento")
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

        st.caption("📊 Visualização detalhada do snapshot separado por produto e tipo de impacto")
        # botão de exportar CSV da tabela pivot
        csv_pivot = pivot.to_csv(index=False).encode("utf-8-sig")
        st.download_button("⬇️ Exportar CSV — Snapshot por produto", data=csv_pivot,
                   file_name=f"snapshot_produto_{end_dt.strftime('%Y%m%d')}.csv", mime="text/csv")
        st.dataframe(pivot, width="stretch")
    else:
        st.info("Sem dados de KPIs para exibir no período selecionado.")

    if mode == "Dia único":
        # Reutiliza a data já selecionada no topo (key="snap_date") para evitar inputs duplicados
        d = end_dt
        start_ms = ms_from_date(d, end_of_day=False)
        end_ms = _eod_ms(d)

        # Se o usuário optar por ver as movimentações, exibimos os cartões e listas detalhadas
        if show_movs:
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
    
    # Comparativo entre produtos específicos
    st.markdown("---")
    st.markdown("### 🔍 Comparativo de Produtos — App Health Web vs Financeiro Completo")
    
    # Filtrar dados dos dois produtos
    produtos_comparar = ["app health web", "financeiro completo"]
    df_comparativo = df_snap_total[df_snap_total["produto"].str.lower().isin([p.lower() for p in produtos_comparar])].copy()
    
    if df_comparativo.empty:
        st.info("Não há dados disponíveis para os produtos 'App Health Web' e 'Financeiro Completo' no snapshot atual.")
    else:
        # Normalizar nomes dos produtos para comparação
        df_comparativo["produto_norm"] = df_comparativo["produto"].str.lower()
        
        # Verificar quais produtos realmente existem
        produtos_existentes = df_comparativo["produto_norm"].unique()
        
        if len(produtos_existentes) < 2:
            st.warning(f"Apenas 1 produto encontrado: {', '.join(produtos_existentes)}. Comparativo requer ambos os produtos.")
        else:
            # Filtrar apenas os status de interesse para o comparativo
            # Aberto (categoria), Fazendo, Code Review, Homologação, Testado
            def filtrar_status_comparativo(df):
                """Filtra apenas os cards nos 5 status do comparativo"""
                if df.empty:
                    return df
                sraw = df["status_raw"].astype(str).str.lower()
                cat = (df["categoria"] if "categoria" in df.columns else pd.Series([None]*len(df)))
                
                mask = (
                    (cat == "aberto") |
                    (sraw == "fazendo") |
                    (sraw == "code review") |
                    sraw.isin(["homologacao", "homologação"]) |
                    (sraw == "testado")
                )
                return df[mask].copy()
            
            # KPIs Consolidados
            col_c1, col_c2 = st.columns(2)
            
            with col_c1:
                st.markdown("#### 🏥 App Health Web")
                df_ahw_todos = df_comparativo[df_comparativo["produto_norm"] == "app health web"]
                df_ahw = filtrar_status_comparativo(df_ahw_todos)
                
                # Métricas gerais (apenas dos 5 status)
                total_ahw = len(df_ahw)
                com_imp_ahw = len(df_ahw[df_ahw["Tipo"] == "Com impacto"])
                sem_imp_ahw = len(df_ahw[df_ahw["Tipo"] == "Sem impacto"])
                
                col_m1, col_m2, col_m3 = st.columns(3)
                with col_m1:
                    st.metric("Total", total_ahw)
                with col_m2:
                    st.metric("🔴 Impacto", com_imp_ahw)
                with col_m3:
                    st.metric("🟡 Sem impacto", sem_imp_ahw)
                
                # Distribuição por estágio
                if not df_ahw.empty:
                    ahw_stats = _sumarizar_grupo(df_ahw)
                    st.markdown("**Distribuição por Estágio:**")
                    st.markdown(f"""
                    - 🟡 Aberto: **{ahw_stats['aberto']}**
                    - 🔧 Fazendo: **{ahw_stats['fazendo']}**
                    - 🔍 Code Review: **{ahw_stats['code']}**
                    - 🧪 Homologação: **{ahw_stats['homolog']}**
                    - ✅ Testado: **{ahw_stats['testado']}**
                    """)
            
            with col_c2:
                st.markdown("#### 💰 Financeiro Completo")
                df_fc_todos = df_comparativo[df_comparativo["produto_norm"] == "financeiro completo"]
                df_fc = filtrar_status_comparativo(df_fc_todos)
                
                # Métricas gerais (apenas dos 5 status)
                total_fc = len(df_fc)
                com_imp_fc = len(df_fc[df_fc["Tipo"] == "Com impacto"])
                sem_imp_fc = len(df_fc[df_fc["Tipo"] == "Sem impacto"])
                
                col_m1, col_m2, col_m3 = st.columns(3)
                with col_m1:
                    st.metric("Total", total_fc)
                with col_m2:
                    st.metric("🔴 Impacto", com_imp_fc)
                with col_m3:
                    st.metric("🟡 Sem impacto", sem_imp_fc)
                
                # Distribuição por estágio
                if not df_fc.empty:
                    fc_stats = _sumarizar_grupo(df_fc)
                    st.markdown("**Distribuição por Estágio:**")
                    st.markdown(f"""
                    - 🟡 Aberto: **{fc_stats['aberto']}**
                    - 🔧 Fazendo: **{fc_stats['fazendo']}**
                    - 🔍 Code Review: **{fc_stats['code']}**
                    - 🧪 Homologação: **{fc_stats['homolog']}**
                    - ✅ Testado: **{fc_stats['testado']}**
                    """)
            
            # Gráfico comparativo
            st.markdown("#### 📊 Comparativo Visual")
            
            # Duas visualizações: geral e detalhada por tipo
            tab_g1, tab_g2 = st.tabs(["📊 Visão Geral", "🔍 Detalhamento por Tipo"])
            
            with tab_g1:
                # Gráfico simples - total por estágio
                df_chart_geral = pd.DataFrame([
                    {"Produto": "App Health Web", "Estágio": "Aberto", "Quantidade": ahw_stats['aberto']},
                    {"Produto": "App Health Web", "Estágio": "Fazendo", "Quantidade": ahw_stats['fazendo']},
                    {"Produto": "App Health Web", "Estágio": "Code Review", "Quantidade": ahw_stats['code']},
                    {"Produto": "App Health Web", "Estágio": "Homologação", "Quantidade": ahw_stats['homolog']},
                    {"Produto": "App Health Web", "Estágio": "Testado", "Quantidade": ahw_stats['testado']},
                    {"Produto": "Financeiro Completo", "Estágio": "Aberto", "Quantidade": fc_stats['aberto']},
                    {"Produto": "Financeiro Completo", "Estágio": "Fazendo", "Quantidade": fc_stats['fazendo']},
                    {"Produto": "Financeiro Completo", "Estágio": "Code Review", "Quantidade": fc_stats['code']},
                    {"Produto": "Financeiro Completo", "Estágio": "Homologação", "Quantidade": fc_stats['homolog']},
                    {"Produto": "Financeiro Completo", "Estágio": "Testado", "Quantidade": fc_stats['testado']},
                ])
                
                chart_geral = alt.Chart(df_chart_geral).mark_bar(
                    cornerRadiusTopLeft=5,
                    cornerRadiusTopRight=5
                ).encode(
                    x=alt.X("Estágio:N", 
                            sort=["Aberto", "Fazendo", "Code Review", "Homologação", "Testado"],
                            title="Estágio do Fluxo",
                            axis=alt.Axis(labelAngle=-45, labelFontSize=11)),
                    y=alt.Y("Quantidade:Q", 
                            title="Quantidade de Cards",
                            axis=alt.Axis(labelFontSize=11)),
                    color=alt.Color("Produto:N", 
                                   scale=alt.Scale(
                                       domain=["App Health Web", "Financeiro Completo"],
                                       range=["#4ECDC4", "#2C5F8D"]
                                   ),
                                   legend=alt.Legend(title="Produto", orient="top")),
                    xOffset=alt.XOffset("Produto:N"),
                    tooltip=[
                        alt.Tooltip("Produto:N", title="Produto"),
                        alt.Tooltip("Estágio:N", title="Estágio"),
                        alt.Tooltip("Quantidade:Q", title="Quantidade")
                    ]
                ).properties(height=400)
                
                st.altair_chart(chart_geral, width="stretch")
            
            with tab_g2:
                # Gráfico detalhado - com/sem impacto separado por produto
                col_det1, col_det2 = st.columns(2)
                
                with col_det1:
                    st.markdown("**🏥 App Health Web - Composição**")
                    chart_data_ahw = []
                    for est in ["Aberto", "Fazendo", "Code Review", "Homologação", "Testado"]:
                        df_ahw_est = df_ahw[
                            ((df_ahw["categoria"] == "aberto") if est == "Aberto" else False) |
                            ((df_ahw["status_raw"].str.lower() == "fazendo") if est == "Fazendo" else False) |
                            ((df_ahw["status_raw"].str.lower() == "code review") if est == "Code Review" else False) |
                            ((df_ahw["status_raw"].str.lower().isin(["homologacao", "homologação"])) if est == "Homologação" else False) |
                            ((df_ahw["status_raw"].str.lower() == "testado") if est == "Testado" else False)
                        ]
                        ahw_imp = len(df_ahw_est[df_ahw_est["Tipo"] == "Com impacto"])
                        ahw_sem = len(df_ahw_est[df_ahw_est["Tipo"] == "Sem impacto"])
                        
                        chart_data_ahw.extend([
                            {"Estágio": est, "Tipo": "🔴 Com impacto", "Quantidade": ahw_imp},
                            {"Estágio": est, "Tipo": "🟡 Sem impacto", "Quantidade": ahw_sem},
                        ])
                    
                    df_ahw_detail = pd.DataFrame(chart_data_ahw)
                    chart_ahw = alt.Chart(df_ahw_detail).mark_bar().encode(
                        x=alt.X("Estágio:N",
                               sort=["Aberto", "Fazendo", "Code Review", "Homologação", "Testado"],
                               axis=alt.Axis(labelAngle=-45, labelFontSize=10)),
                        y=alt.Y("Quantidade:Q", title="Quantidade"),
                        color=alt.Color("Tipo:N",
                                       scale=alt.Scale(
                                           domain=["🔴 Com impacto", "🟡 Sem impacto"],
                                           range=["#E74C3C", "#F39C12"]
                                       ),
                                       legend=alt.Legend(title="Tipo", orient="bottom")),
                        tooltip=[
                            alt.Tooltip("Estágio:N", title="Estágio"),
                            alt.Tooltip("Tipo:N", title="Tipo"),
                            alt.Tooltip("Quantidade:Q", title="Quantidade")
                        ]
                    ).properties(height=350)
                    st.altair_chart(chart_ahw, width="stretch")
                
                with col_det2:
                    st.markdown("**💰 Financeiro Completo - Composição**")
                    chart_data_fc = []
                    for est in ["Aberto", "Fazendo", "Code Review", "Homologação", "Testado"]:
                        df_fc_est = df_fc[
                            ((df_fc["categoria"] == "aberto") if est == "Aberto" else False) |
                            ((df_fc["status_raw"].str.lower() == "fazendo") if est == "Fazendo" else False) |
                            ((df_fc["status_raw"].str.lower() == "code review") if est == "Code Review" else False) |
                            ((df_fc["status_raw"].str.lower().isin(["homologacao", "homologação"])) if est == "Homologação" else False) |
                            ((df_fc["status_raw"].str.lower() == "testado") if est == "Testado" else False)
                        ]
                        fc_imp = len(df_fc_est[df_fc_est["Tipo"] == "Com impacto"])
                        fc_sem = len(df_fc_est[df_fc_est["Tipo"] == "Sem impacto"])
                        
                        chart_data_fc.extend([
                            {"Estágio": est, "Tipo": "🔴 Com impacto", "Quantidade": fc_imp},
                            {"Estágio": est, "Tipo": "🟡 Sem impacto", "Quantidade": fc_sem},
                        ])
                    
                    df_fc_detail = pd.DataFrame(chart_data_fc)
                    chart_fc = alt.Chart(df_fc_detail).mark_bar().encode(
                        x=alt.X("Estágio:N",
                               sort=["Aberto", "Fazendo", "Code Review", "Homologação", "Testado"],
                               axis=alt.Axis(labelAngle=-45, labelFontSize=10)),
                        y=alt.Y("Quantidade:Q", title="Quantidade"),
                        color=alt.Color("Tipo:N",
                                       scale=alt.Scale(
                                           domain=["🔴 Com impacto", "🟡 Sem impacto"],
                                           range=["#E74C3C", "#F39C12"]
                                       ),
                                       legend=alt.Legend(title="Tipo", orient="bottom")),
                        tooltip=[
                            alt.Tooltip("Estágio:N", title="Estágio"),
                            alt.Tooltip("Tipo:N", title="Tipo"),
                            alt.Tooltip("Quantidade:Q", title="Quantidade")
                        ]
                    ).properties(height=350)
                    st.altair_chart(chart_fc, width="stretch")
            
            # Análise resumida
            st.markdown("#### 💡 Insights")
            col_i1, col_i2 = st.columns(2)
            
            with col_i1:
                maior_volume = "App Health Web" if total_ahw > total_fc else "Financeiro Completo"
                diff_volume = abs(total_ahw - total_fc)
                st.info(f"📌 **{maior_volume}** tem **{diff_volume}** cards a mais no total")
            
            with col_i2:
                maior_impacto = "App Health Web" if com_imp_ahw > com_imp_fc else "Financeiro Completo"
                diff_impacto = abs(com_imp_ahw - com_imp_fc)
                st.warning(f"⚠️ **{maior_impacto}** tem **{diff_impacto}** bugs de impacto a mais")

# -------- 📊 Comparativo entre períodos --------
if active_tab == "📊 Comparativo entre períodos":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()
    
    st.markdown("### 📊 Comparativo entre Períodos")
    st.markdown("Compare o estado dos bugs em dois momentos diferentes (snapshot temporal).")
    st.info("💡 **Como funciona**: Mostra todos os bugs que existiam até cada data selecionada e qual o status atual deles. Similar à aba Snapshot, mas permitindo comparar dois pontos no tempo.")
    
    df_all_bugs = pd.concat([df_bug, df_noimp], ignore_index=True)
    
    # Função auxiliar para contar bugs por status (usando snapshot temporal)
    def _contar_por_status_snapshot(df: pd.DataFrame, end_ms: int):
        """Conta bugs que existiam até end_ms por status atual"""
        df_snap = snapshot_subset(df, end_ms)
        
        if df_snap.empty:
            return {
                "Abertos": 0,
                "Fazendo": 0,
                "Code Review": 0,
                "Homologação": 0,
                "Testado": 0
            }
        
        sraw = df_snap["status_raw"].astype(str).str.lower()
        cat = (df_snap["categoria"] if "categoria" in df_snap.columns else pd.Series([""], index=df_snap.index, dtype="string"))
        
        aberto = int((cat == "aberto").sum())
        fazendo = int((sraw == "fazendo").sum())
        code = int((sraw == "code review").sum())
        homolog = int(sraw.isin(["homologacao", "homologação"]).sum())
        testado = int((sraw == "testado").sum())
        
        return {
            "Abertos": aberto,
            "Fazendo": fazendo,
            "Code Review": code,
            "Homologação": homolog,
            "Testado": testado
        }
    
    # Seleção de tipo de comparação
    st.markdown("#### 🎯 Configuração da Comparação")
    
    col_tipo, col_impacto = st.columns([1, 1])
    
    with col_tipo:
        tipo_comp = st.radio(
            "Tipo de comparação",
            ["Por data específica", "Por mês"],
            key="comp_tipo",
            horizontal=True
        )
    
    with col_impacto:
        filtro_impacto = st.radio(
            "Filtrar por impacto",
            ["Todos", "Com impacto", "Sem impacto"],
            key="comp_impacto",
            horizontal=True
        )
    
    # Filtrar dados conforme seleção
    if filtro_impacto == "Com impacto":
        df_comparacao = df_bug.copy()
        cor_grafico = "#ef4444"
    elif filtro_impacto == "Sem impacto":
        df_comparacao = df_noimp.copy()
        cor_grafico = "#fbbf24"
    else:
        df_comparacao = df_all_bugs.copy()
        cor_grafico = "#6366f1"
    
    st.markdown("---")
    
    if tipo_comp == "Por data específica":
        st.markdown("#### 📅 Selecione as Datas para Comparação")
        st.caption("💡 Compara o estado dos bugs até cada data selecionada (snapshot temporal)")
        
        col_d1, col_d2 = st.columns(2)
        
        with col_d1:
            data_1_fim = st.date_input(
                "📅 Data do Período 1",
                value=pd.Timestamp.now() - pd.Timedelta(days=30),
                key="comp_data1_fim",
                format="DD/MM/YYYY",
                help="Mostra todos os bugs criados até esta data"
            )
        
        with col_d2:
            data_2_fim = st.date_input(
                "📅 Data do Período 2",
                value=pd.Timestamp.now(),
                key="comp_data2_fim",
                format="DD/MM/YYYY",
                help="Mostra todos os bugs criados até esta data"
            )
        
        # Converter datas para milliseconds (snapshot temporal)
        end_ms_1 = int(datetime.combine(data_1_fim, dtime.max, tzinfo=TZ).timestamp() * 1000)
        end_ms_2 = int(datetime.combine(data_2_fim, dtime.max, tzinfo=TZ).timestamp() * 1000)
        
        # Contar bugs que existiam até cada data
        periodo1 = _contar_por_status_snapshot(df_comparacao, end_ms_1)
        periodo2 = _contar_por_status_snapshot(df_comparacao, end_ms_2)
        
        periodo1_label = f"Até {pd.Timestamp(data_1_fim).strftime('%d/%m/%Y')}"
        periodo2_label = f"Até {pd.Timestamp(data_2_fim).strftime('%d/%m/%Y')}"
        
    else:  # Por mês
        st.markdown("#### 📅 Selecione os Meses para Comparação")
        
        # Obter meses disponíveis (remover timezone antes de converter para Period)
        df_comparacao["mes_ref"] = df_comparacao["created_dt"].dt.tz_localize(None).dt.to_period("M")
        meses_disponiveis = sorted(df_comparacao["mes_ref"].dropna().unique(), reverse=True)
        meses_str = [str(m) for m in meses_disponiveis]
        
        if len(meses_str) == 0:
            st.warning("⚠️ Nenhum dado disponível para comparação.")
            st.stop()
        
        col_m1, col_m2 = st.columns(2)
        
        with col_m1:
            if len(meses_str) >= 2:
                mes_1 = st.selectbox("Período 1", meses_str, index=min(1, len(meses_str)-1), key="comp_mes1")
            else:
                mes_1 = st.selectbox("Período 1", meses_str, key="comp_mes1")
        
        with col_m2:
            mes_2 = st.selectbox("Período 2", meses_str, index=0, key="comp_mes2")
        
        # Converter períodos para datas (último dia do mês)
        periodo_1 = pd.Period(mes_1)
        periodo_2 = pd.Period(mes_2)
        
        # Último dia de cada mês em milliseconds
        end_date_1 = periodo_1.to_timestamp(freq='M').date()  # Último dia do mês 1
        end_date_2 = periodo_2.to_timestamp(freq='M').date()  # Último dia do mês 2
        
        end_ms_1 = int(datetime.combine(end_date_1, dtime.max, tzinfo=TZ).timestamp() * 1000)
        end_ms_2 = int(datetime.combine(end_date_2, dtime.max, tzinfo=TZ).timestamp() * 1000)
        
        # Contar bugs que existiam até o final de cada mês
        periodo1 = _contar_por_status_snapshot(df_comparacao, end_ms_1)
        periodo2 = _contar_por_status_snapshot(df_comparacao, end_ms_2)
        
        periodo1_label = periodo_1.strftime("%m/%Y")
        periodo2_label = periodo_2.strftime("%m/%Y")
    
    # Exibir totalizadores dos dois períodos
    st.markdown("#### 📈 Visão Geral dos Períodos")
    
    total_p1 = sum(periodo1.values())
    total_p2 = sum(periodo2.values())
    diferenca = total_p2 - total_p1
    percentual = ((total_p2 - total_p1) / total_p1 * 100) if total_p1 > 0 else 0
    
    col_t1, col_t2, col_t3 = st.columns(3)
    
    with col_t1:
        st.markdown(f'''
        <div style="padding: 20px; background: rgba(59, 130, 246, 0.1); border: 1px solid rgba(59, 130, 246, 0.3); border-radius: 12px; text-align: center;">
            <div style="font-size: 0.9rem; color: #93c5fd; margin-bottom: 8px;">📅 Período 1: {periodo1_label}</div>
            <div style="font-size: 2.5rem; font-weight: bold; color: #3b82f6;">{total_p1}</div>
        </div>
        ''', unsafe_allow_html=True)
    
    with col_t2:
        st.markdown(f'''
        <div style="padding: 20px; background: rgba(139, 92, 246, 0.1); border: 1px solid rgba(139, 92, 246, 0.3); border-radius: 12px; text-align: center;">
            <div style="font-size: 0.9rem; color: #c4b5fd; margin-bottom: 8px;">📅 Período 2: {periodo2_label}</div>
            <div style="font-size: 2.5rem; font-weight: bold; color: #8b5cf6;">{total_p2}</div>
        </div>
        ''', unsafe_allow_html=True)
    
    with col_t3:
        cor_diff = "#10b981" if diferenca < 0 else "#ef4444" if diferenca > 0 else "#6b7280"
        icone_diff = "📉" if diferenca < 0 else "📈" if diferenca > 0 else "➖"
        st.markdown(f'''
        <div style="padding: 20px; background: rgba(99, 102, 241, 0.1); border: 1px solid rgba(99, 102, 241, 0.3); border-radius: 12px; text-align: center;">
            <div style="font-size: 0.9rem; color: #a5b4fc; margin-bottom: 8px;">Variação {icone_diff}</div>
            <div style="font-size: 2rem; font-weight: bold; color: {cor_diff};">{diferenca:+d}</div>
            <div style="font-size: 0.85rem; color: {cor_diff};">({percentual:+.1f}%)</div>
        </div>
        ''', unsafe_allow_html=True)
    
    st.markdown("---")
    
    # Preparar dados para visualização
    df_comp = pd.DataFrame({
        "Estágio": list(periodo1.keys()),
        periodo1_label: list(periodo1.values()),
        periodo2_label: list(periodo2.values())
    })
    
    # Transformar para formato long
    df_comp_long = df_comp.melt(
        id_vars=["Estágio"],
        var_name="Período",
        value_name="Quantidade"
    )
    
    # Gráfico de barras agrupadas
    st.markdown("#### 📊 Comparação por Estágio")
    
    # Cores modernas e acessíveis para comparação
    # Período 1: Azul suave (histórico/referência)
    # Período 2: Roxo vibrante (atual/foco)
    cor_periodo1 = "#3b82f6"  # Blue-500 - referência/passado
    cor_periodo2 = "#8b5cf6"  # Violet-500 - atual/presente
    
    chart = alt.Chart(df_comp_long).mark_bar(
        cornerRadiusTopLeft=8,
        cornerRadiusTopRight=8,
        opacity=0.9
    ).encode(
        x=alt.X("Estágio:N",
                sort=["Abertos", "Fazendo", "Code Review", "Homologação", "Testado"],
                title=None,
                axis=alt.Axis(labelAngle=0, labelFontSize=12)),
        y=alt.Y("Quantidade:Q",
                title="Quantidade de Bugs",
                axis=alt.Axis(labelFontSize=11, grid=True)),
        xOffset=alt.XOffset("Período:N"),
        color=alt.Color("Período:N",
                       scale=alt.Scale(domain=[periodo1_label, periodo2_label],
                                     range=[cor_periodo1, cor_periodo2]),
                       legend=alt.Legend(title="Período", orient="top", 
                                       titleFontSize=13, labelFontSize=12)),
        tooltip=[
            alt.Tooltip("Período:N", title="Período"),
            alt.Tooltip("Estágio:N", title="Estágio"),
            alt.Tooltip("Quantidade:Q", title="Quantidade", format=",d")
        ]
    ).properties(height=400)
    
    st.altair_chart(chart, width="stretch")
    
    # Tabela comparativa com variação
    st.markdown("#### 📋 Detalhamento Comparativo")
    
    df_comp["Variação"] = df_comp[periodo2_label] - df_comp[periodo1_label]
    df_comp["Variação %"] = df_comp.apply(
        lambda row: f"{(row['Variação'] / row[periodo1_label] * 100):+.1f}%" if row[periodo1_label] > 0 else "N/A",
        axis=1
    )
    
    st.dataframe(
        df_comp,
        width="stretch",
        hide_index=True,
        column_config={
            "Estágio": st.column_config.TextColumn("Estágio", width="medium"),
            periodo1_label: st.column_config.NumberColumn(periodo1_label, format="%d"),
            periodo2_label: st.column_config.NumberColumn(periodo2_label, format="%d"),
            "Variação": st.column_config.NumberColumn("Variação", format="%+d"),
            "Variação %": st.column_config.TextColumn("Variação %", width="small")
        }
    )
    
    # Insights automáticos
    st.markdown("#### 💡 Insights da Evolução")
    st.caption("ℹ️ Compara a quantidade de bugs que existiam em cada momento (snapshot temporal)")
    
    # Identificar maiores mudanças
    maior_aumento = df_comp.loc[df_comp["Variação"].idxmax()]
    maior_reducao = df_comp.loc[df_comp["Variação"].idxmin()]
    
    col_ins1, col_ins2 = st.columns(2)
    
    with col_ins1:
        if maior_aumento["Variação"] > 0:
            st.success(f"✅ **Maior aumento**: {maior_aumento['Estágio']} (+{int(maior_aumento['Variação'])} bugs)")
        else:
            st.info("ℹ️ Nenhum estágio apresentou aumento")
    
    with col_ins2:
        if maior_reducao["Variação"] < 0:
            st.success(f"✅ **Maior redução**: {maior_reducao['Estágio']} ({int(maior_reducao['Variação'])} bugs)")
        else:
            st.info("ℹ️ Nenhum estágio apresentou redução")

# -------- 📋 Tabela --------
if active_tab == "📋 Tabela":
    if df_bug is None or df_noimp is None:
        st.warning("⚠️ Nenhum dado carregado. Use o botão 'Consultar' acima para carregar os dados.")
        st.stop()
    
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
            prod_dist = (df_tagged.groupby("produto", as_index=False)
                              .size()
                              .rename(columns={"size": "Qtde"})
                              .sort_values("Qtde", ascending=False))
            if not prod_dist.empty:
                st.metric("Produtos (únicos)", int(prod_dist["produto"].nunique()))
        render_task_table(df_tagged, "tbl", "Lista de Bugs (filtrada por etiqueta + produto)")
