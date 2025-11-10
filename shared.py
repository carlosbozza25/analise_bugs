import os
import unicodedata
from functools import lru_cache
from typing import Optional, Dict

from zoneinfo import ZoneInfo
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Timezone used across the project
TZ = ZoneInfo("America/Sao_Paulo")

@lru_cache(maxsize=4096)
def _norm_cached(s: Optional[str]) -> str:
    if not s:
        return ""
    s = s.strip().lower()
    s = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in s if not unicodedata.combining(ch))

# Normalized status map (keys ASCII-only; values in pt-BR)
STATUS_MAP: Dict[str, str] = {}
for x in [
    "fila novas demandas", "erros com impacto", "erros sem impacto", "pre sprint", "sprint"
]:
    STATUS_MAP[_norm_cached(x)] = "aberto"
for x in [
    "backlog", "backlog com requisitos", "design", "backlog com estimativa", "impedimentos"
]:
    STATUS_MAP[_norm_cached(x)] = "ignorado"
for x in [
    "fazendo", "code review", "homologacao", "testado"
]:
    STATUS_MAP[_norm_cached(x)] = "em andamento"
for x in [
    "prod - em acompanhamento", "closed", "producao", "closed - em producao",
    "em producao", "closed - production", "production", "prod"
]:
    STATUS_MAP[_norm_cached(x)] = "produção"

def categorize_status(raw_status: Optional[str]) -> Optional[str]:
    return STATUS_MAP.get(_norm_cached(raw_status or ""))

def _session(token: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Authorization": token,
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
    })
    retry = Retry(
        total=5,
        backoff_factor=0.5,
        status_forcelist=[408, 425, 429, 500, 502, 503, 504],
        allowed_methods={"GET"},
        raise_on_status=False,
    )
    s.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=32))
    return s

