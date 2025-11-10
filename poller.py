#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ClickUp Poller — registra transições de status localmente (sem recurso pago).
- Busca tasks atualizadas desde a última execução (ou 24h na 1ª vez)
- Compara com o último status salvo e grava transições no SQLite
- Mantém .data/app.db com tabelas: last_status, transitions, poll_metrics

Requer: requests, pandas, filelock
"""

import os
import sys
import time
import json
import signal
import random
import logging
from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from filelock import FileLock, Timeout as LockTimeout

import storage
import shared

# ================== CONFIG (via ambiente) ==================
CLICKUP_TOKEN   = os.getenv("CLICKUP_TOKEN", "")
BACKLOG_LIST_ID = os.getenv("BACKLOG_LIST_ID", "")  # pode ser "123,456,789" (múltiplas listas)
APP_DATA_DIR    = os.getenv("APP_DATA_DIR", ".data")

BASE_URL = "https://api.clickup.com/api/v2"
TZ = ZoneInfo("America/Sao_Paulo")
DB_PATH = os.path.join(APP_DATA_DIR, "app.db")
storage.ensure_db(DB_PATH)
try:
    storage.migrate_from_csv(APP_DATA_DIR, DB_PATH)
except Exception:
    pass

# ======= Business-hours scheduling (config via ENV) =======
DEF_BIZ_SCHEDULE       = os.getenv("POLL_BIZ_SCHEDULE", "1").lower() in ("1", "true", "yes")
BIZ_START_HOUR         = int(os.getenv("POLL_BIZ_START_HOUR", "7"))
BIZ_END_HOUR           = int(os.getenv("POLL_BIZ_END_HOUR", "23"))
BIZ_INTERVAL_MINUTES   = int(os.getenv("POLL_BIZ_INTERVAL_MINUTES", "1"))
OFF_INTERVAL_MINUTES   = int(os.getenv("POLL_OFF_INTERVAL_MINUTES", "120"))

# ================== PATHS & LOG ==================
os.makedirs(APP_DATA_DIR, exist_ok=True)
STATE_JSON      = os.path.join(APP_DATA_DIR, "poll_state.json")
LOCK_FILE       = os.path.join(APP_DATA_DIR, "poller.lock")
LOG_FILE        = os.path.join(APP_DATA_DIR, "poller.log")
METRICS_JSON    = os.path.join(APP_DATA_DIR, "poller_metrics.json")

SHUTDOWN = False
LAST_METRICS: Dict[str, Any] = {}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(LOG_FILE, encoding="utf-8")],
)

# JSON lines formatter para logs estruturados
class _JSONFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        try:
            payload = {
                "ts": datetime.now(TZ).isoformat(),
                "level": record.levelname,
                "msg": record.getMessage(),
                "logger": record.name,
            }
            for k in ("mode", "step_minutes", "lists"):
                if hasattr(record, k):
                    payload[k] = getattr(record, k)
            return json.dumps(payload, ensure_ascii=False)
        except Exception:
            return super().format(record)

try:
    _fmt = _JSONFormatter()
    for h in logging.getLogger().handlers:
        h.setFormatter(_fmt)
except Exception:
    pass

# Sanity check de variáveis obrigatórias
missing = [name for name, val in [("CLICKUP_TOKEN", CLICKUP_TOKEN), ("BACKLOG_LIST_ID", BACKLOG_LIST_ID)] if not val]
if missing:
    logging.error("Variáveis de ambiente ausentes: %s", ", ".join(missing))
    sys.exit(2)

def _signal_handler(signum, frame):
    global SHUTDOWN
    logging.info("Sinal recebido (%s). Encerrando após o ciclo atual...", signum)
    SHUTDOWN = True

# Windows: SIGINT (Ctrl+C) e SIGBREAK (ex.: services/NSSM em modo console)
signal.signal(signal.SIGINT, _signal_handler)
if hasattr(signal, "SIGBREAK"):
    signal.signal(signal.SIGBREAK, _signal_handler)
# Em alguns ambientes, SIGTERM está disponível
if hasattr(signal, "SIGTERM"):
    signal.signal(signal.SIGTERM, _signal_handler)

# ================== Helpers (agenda comercial) ==================
def _within_business_hours(dt: datetime) -> bool:
    try:
        start = dt.replace(hour=BIZ_START_HOUR, minute=0, second=0, microsecond=0)
        end   = dt.replace(hour=BIZ_END_HOUR,   minute=0, second=0, microsecond=0)
        return start <= dt < end
    except Exception:
        h = dt.hour
        return BIZ_START_HOUR <= h < BIZ_END_HOUR

def _next_business_start(dt: datetime) -> datetime:
    today_start = dt.replace(hour=BIZ_START_HOUR, minute=0, second=0, microsecond=0)
    today_end   = dt.replace(hour=BIZ_END_HOUR,   minute=0, second=0, microsecond=0)
    if dt < today_start:
        return today_start
    if dt >= today_end:
        return (dt + timedelta(days=1)).replace(hour=BIZ_START_HOUR, minute=0, second=0, microsecond=0)
    return today_start

def _next_business_end(dt: datetime) -> datetime:
    return dt.replace(hour=BIZ_END_HOUR, minute=0, second=0, microsecond=0)

# ================== Categorização (compartilhada) ==================
def categorize_status(raw_status: Optional[str]) -> Optional[str]:
    return shared.categorize_status(raw_status)

# ================== HTTP ==================
def _session(token: str) -> requests.Session:
    return shared._session(token)

def fetch_tasks_updated(list_id: str, updated_gt_ms: Optional[int], token: str) -> List[Dict[str, Any]]:
    """Busca tasks de uma lista, filtrando por date_updated_gt (quando fornecido)."""
    tasks: List[Dict[str, Any]] = []
    page = 0
    with _session(token) as sess:
        while True:
            params = {
                "include_closed": "true",
                "subtasks": "true",
                "archived": "false",
                "page": page,
                "page_size": 100,
            }
            if updated_gt_ms is not None:
                params["date_updated_gt"] = int(updated_gt_ms)

            r = sess.get(f"{BASE_URL}/list/{list_id}/task", params=params, timeout=(5, 20))
            if r.status_code == 401:
                raise PermissionError("Token inválido (401).")
            if r.status_code == 403:
                raise PermissionError(f"Acesso negado à lista {list_id} (403).")
            try:
                r.raise_for_status()
            except requests.HTTPError:
                raise RuntimeError(f"Erro API ClickUp {r.status_code}: {r.text[:200]}")

            data = r.json()
            batch = data.get("tasks", []) or []
            tasks.extend(batch)
            logging.info("list=%s page=%s batch=%s elapsed=%.3fs",
                         list_id, page, len(batch), r.elapsed.total_seconds())
            if len(batch) < 100:
                break
            page += 1

    # Dedup por ID (mantém última)
    if tasks:
        tasks = list({t.get("id"): t for t in tasks}.values())
    return tasks

# ================== Persistência (SQLite via storage.py) ==================
def load_last_status_df() -> pd.DataFrame:
    return storage.load_last_status_df(DB_PATH)

def load_transitions_log() -> pd.DataFrame:
    return storage.load_transitions_df(DB_PATH)

def append_transitions(rows: pd.DataFrame):
    storage.append_transitions(DB_PATH, rows)

def save_last_status_df(new_snapshot: pd.DataFrame):
    storage.save_last_status_df(DB_PATH, new_snapshot)

def save_poll_metrics(metrics: Dict[str, Any]):
    storage.save_poll_metrics(DB_PATH, metrics)

# ================== Transições (sem histórico pago) ==================
def build_current_snapshot(tasks: List[Dict[str, Any]]) -> pd.DataFrame:
    """Extrai apenas id, status_raw, date_updated."""
    if not tasks:
        return pd.DataFrame(columns=["id", "status_raw", "date_updated"])

    def _status_raw(t: Dict[str, Any]) -> str:
        stt = t.get("status")
        return (stt.get("status") or "").lower() if isinstance(stt, dict) else ""

    rows = []
    for t in tasks:
        rows.append({
            "id": t.get("id", ""),
            "status_raw": _status_raw(t) or "sem status",
            "date_updated": int(t.get("date_updated") or 0) if t.get("date_updated") else None,
        })
    df = pd.DataFrame(rows)
    df["id"] = df["id"].astype("string")
    return df

def detect_and_log_transitions(prev_snapshot: pd.DataFrame, cur_snapshot: pd.DataFrame) -> pd.DataFrame:
    """
    Compara estados e registra transições (qualquer mudança de status).
    Retorna o snapshot atualizado (prev ∪ cur com dados de cur sobrescrevendo).
    """
    if cur_snapshot.empty:
        return prev_snapshot

    merged = cur_snapshot.merge(prev_snapshot, on="id", how="left", suffixes=("", "_prev"))
    changed = merged[
        (merged["status_raw"] != merged["status_raw_prev"]) & merged["status_raw_prev"].notna()
    ].copy()

    if not changed.empty:
        now_ms = int(datetime.now(TZ).timestamp() * 1000)
        changed["ts_ms"] = pd.to_numeric(changed["date_updated"], errors="coerce").fillna(now_ms).astype("int64")
        changed["from_status"] = changed["status_raw_prev"]
        changed["to_status"]   = changed["status_raw"]

        rows = changed.loc[:, ["id", "ts_ms", "from_status", "to_status"]]
        append_transitions(rows)

    # Upsert do snapshot
    if prev_snapshot.empty:
        new_prev = cur_snapshot.copy()
    else:
        new_prev = prev_snapshot.set_index("id")
        new_prev.update(cur_snapshot.set_index("id"))
        new_prev = new_prev.reset_index()
        only_new = cur_snapshot[~cur_snapshot["id"].isin(prev_snapshot["id"])]
        if not only_new.empty:
            new_prev = pd.concat([new_prev, only_new], ignore_index=True)

    return new_prev

# ================== Estado do poll ==================
def load_last_poll_ms() -> Optional[int]:
    if not os.path.exists(STATE_JSON):
        return None
    try:
        with open(STATE_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        return int(data.get("last_poll_ms"))
    except Exception:
        return None

def save_last_poll_ms(ts_ms: int):
    tmp = STATE_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"last_poll_ms": int(ts_ms)}, f)
    os.replace(tmp, STATE_JSON)

def _write_metrics_json(data: Dict[str, Any]):
    try:
        tmp = METRICS_JSON + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, METRICS_JSON)
    except Exception:
        pass

# ================== MAIN (uma execução) ==================
def _run_once():
    start_t = time.perf_counter()
    last_poll_ms = load_last_poll_ms()
    now_ms = int(datetime.now(TZ).timestamp() * 1000)

    # Primeira execução: olha 24h para trás
    if last_poll_ms is None:
        since_ms = now_ms - 24 * 60 * 60 * 1000
        logging.info("Primeira execução: since=24h atrás (%s).", since_ms)
    else:
        # Margem de segurança de 2 minutos
        since_ms = max(0, last_poll_ms - 2 * 60 * 1000)
        logging.info("Rodando incremental: since=%s", since_ms)

    list_ids = [s.strip() for s in BACKLOG_LIST_ID.split(",") if s.strip()]
    all_tasks: List[Dict[str, Any]] = []

    for lid in list_ids:
        try:
            tasks = fetch_tasks_updated(lid, since_ms, CLICKUP_TOKEN)
            all_tasks.extend(tasks)
        except Exception as e:
            logging.error("Falha ao buscar lista %s: %s", lid, e)

    if not all_tasks:
        logging.info("Sem tasks retornadas (since=%s). Somente atualizando last_poll.", since_ms)
        save_last_poll_ms(now_ms)
        try:
            prev_snapshot = load_last_status_df()
            snap_count = len(prev_snapshot)
        except Exception:
            snap_count = -1
        return {
            "ts_ms": now_ms,
            "tasks_count": 0,
            "snapshot_count": int(snap_count),
            "elapsed_ms": int((time.perf_counter() - start_t) * 1000),
        }

    # Snapshot atual das tasks buscadas
    cur_snapshot = build_current_snapshot(all_tasks)
    prev_snapshot = load_last_status_df()
    new_snapshot = detect_and_log_transitions(prev_snapshot, cur_snapshot)
    save_last_status_df(new_snapshot)

    save_last_poll_ms(now_ms)
    elapsed = time.perf_counter() - start_t
    logging.info("Poll concluído. tasks=%s | snapshot_ids=%s | tempo=%.2fs",
                 len(all_tasks), len(new_snapshot), elapsed)

    # Retorna métricas para o agendador
    try:
        return {
            "ts_ms": now_ms,
            "tasks_count": int(len(all_tasks)),
            "snapshot_count": int(len(new_snapshot)),
            "elapsed_ms": int(elapsed * 1000),
        }
    except Exception:
        return None

def main():
    try:
        with FileLock(LOCK_FILE, timeout=1):
            return _run_once()
    except LockTimeout:
        logging.warning("Outra execução ainda está rodando. Abortado.")
        return

# ================== Loop (agendadores) ==================
def sleep_until(target_ts: float):
    """Dormir até um instante UNIX (segundos). Acorda mais cedo se SHUTDOWN."""
    while not SHUTDOWN:
        now = time.time()
        if now >= target_ts:
            break
        time.sleep(min(1.0, target_ts - now))

def main_forever(interval_minutes: int = 60, align_to_clock: bool = False, jitter_seconds: int = 0):
    """
    Executa um ciclo imediatamente e repete a cada `interval_minutes`.
    - align_to_clock=True: alinha para o relógio (ex.: todo HH:00 quando 60 min).
    - jitter_seconds: adiciona aleatório [0..jitter] ao próximo agendamento.
    """
    global SHUTDOWN
    # 1ª execução imediata
    try:
        main()
    except Exception:
        logging.exception("Erro no ciclo inicial do poller")

    while not SHUTDOWN:
        base = datetime.now(TZ)

        if align_to_clock and interval_minutes in (5, 10, 15, 20, 30, 60):
            minute = base.minute
            step   = interval_minutes
            next_minute = ((minute // step) + 1) * step
            delta_min = (next_minute - minute) % 60
            next_run = base + timedelta(minutes=delta_min)
            next_run = next_run.replace(second=0, microsecond=0)
        else:
            next_run = base + timedelta(minutes=interval_minutes)

        if jitter_seconds > 0:
            next_run = next_run + timedelta(seconds=random.randint(0, jitter_seconds))

        logging.info("Próxima execução agendada para %s (local)", next_run.strftime("%Y-%m-%d %H:%M:%S"))
        sleep_until(next_run.timestamp())
        if SHUTDOWN:
            break

        try:
            main()
        except Exception:
            logging.exception("Erro no ciclo do poller")

def main_forever_scheduled(interval_minutes: int = 60, align_to_clock: bool = False, jitter_seconds: int = 0,
                           biz_schedule: bool = DEF_BIZ_SCHEDULE):
    """
    Variante do loop com agenda dinâmica por horário comercial:
    - Dentro de {start:02d}:00–{end:02d}:00: usa BIZ_INTERVAL_MINUTES
    - Fora desse período: usa OFF_INTERVAL_MINUTES
    """
    global SHUTDOWN
    # 1ª execução imediata
    try:
        main()
    except Exception:
        logging.exception("Erro no ciclo inicial do poller")

    while not SHUTDOWN:
        base = datetime.now(TZ)

        # Passo dinâmico
        step_minutes = interval_minutes
        if biz_schedule:
            step_minutes = BIZ_INTERVAL_MINUTES if _within_business_hours(base) else OFF_INTERVAL_MINUTES

        # Próximo agendamento (com alinhamento opcional)
        if align_to_clock and step_minutes in (1, 5, 10, 15, 20, 30, 60):
            minute = base.minute
            step   = step_minutes
            next_minute = ((minute // step) + 1) * step
            delta_min = (next_minute - minute) % 60
            next_run = base + timedelta(minutes=delta_min)
            next_run = next_run.replace(second=0, microsecond=0)
        else:
            next_run = base + timedelta(minutes=step_minutes)

        # Respeita fronteiras do expediente
        if biz_schedule and not _within_business_hours(base):
            nb = _next_business_start(base)
            if next_run > nb:
                next_run = nb
        if biz_schedule and _within_business_hours(base):
            be = _next_business_end(base)
            if next_run > be:
                next_run = be

        if jitter_seconds > 0:
            next_run = next_run + timedelta(seconds=random.randint(0, jitter_seconds))

        logging.info(
            "Próxima execução: %s (passo=%s min, modo=%s, janela=%02d:00–%02d:00)",
            next_run.strftime("%Y-%m-%d %H:%M:%S"),
            step_minutes,
            ("comercial" if _within_business_hours(base) else "fora"),
            BIZ_START_HOUR, BIZ_END_HOUR,
        )
        sleep_until(next_run.timestamp())
        if SHUTDOWN:
            break

        try:
            t0 = time.perf_counter()
            res = main()
            elapsed_ms = int((time.perf_counter() - t0) * 1000)

            # Snapshot count pós-execução
            snapshot_count = -1
            try:
                snap = storage.load_last_status_df(DB_PATH)
                snapshot_count = int(len(snap))
            except Exception:
                pass

            tasks_count = -1
            ts_ms = int(datetime.now(TZ).timestamp() * 1000)
            if isinstance(res, dict):
                tasks_count = int(res.get("tasks_count", -1))
                snapshot_count = int(res.get("snapshot_count", snapshot_count))
                ts_ms = int(res.get("ts_ms", ts_ms))
                elapsed_ms = int(res.get("elapsed_ms", elapsed_ms))

            metrics = {
                "ts_ms": ts_ms,
                "tasks_count": tasks_count,
                "snapshot_count": snapshot_count,
                "elapsed_ms": elapsed_ms,
                "mode": ("comercial" if _within_business_hours(base) else "fora"),
                "step_minutes": int(step_minutes),
                "lists": BACKLOG_LIST_ID,
            }
            save_poll_metrics(metrics)
            _write_metrics_json(metrics)
        except Exception:
            logging.exception("Erro no ciclo do poller")

# ================== CLI ==================
if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="ClickUp Poller (loop)")
    parser.add_argument("--interval", type=int, default=int(os.getenv("POLL_INTERVAL_MINUTES", "60")),
                        help="Intervalo entre polls, em minutos (default: 60)")
    parser.add_argument("--align", action="store_true",
                        help="Alinha o próximo ciclo ao relógio (ex.: HH:00 quando 60 min)")
    parser.add_argument("--jitter", type=int, default=int(os.getenv("POLL_JITTER_SECONDS", "0")),
                        help="Jitter aleatório em segundos (default: 0)")
    parser.add_argument("--biz-schedule", action="store_true",
                        default=(os.getenv("POLL_BIZ_SCHEDULE", "1").lower() in ("1","true","yes")),
                        help="Ativa agenda comercial (env POLL_BIZ_SCHEDULE)")
    parser.add_argument("--no-biz-schedule", action="store_true", help="Desativa agenda comercial")
    args = parser.parse_args()

    try:
        biz = args.biz_schedule and not args.no_biz_schedule
        main_forever_scheduled(interval_minutes=args.interval,
                               align_to_clock=args.align,
                               jitter_seconds=args.jitter,
                               biz_schedule=biz)
    except KeyboardInterrupt:
        logging.info("Interrompido pelo usuário.")
