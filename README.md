# ClickUp Bugs Tracker — Poller + Streamlit Dashboard

A solução acompanha **bugs do ClickUp** (com e sem impacto) sem depender de plano pago. 
O **poller** coleta tarefas periodicamente, detecta **transições de status** e grava tudo localmente em **SQLite**.
O **dashboard (Streamlit)** lê esse banco e exibe **KPIs, tendências, lead time, snapshot diário** e tabela filtrável.

> **Stack:** Python 3.10+, Streamlit, Pandas, Altair, Requests, SQLite (via `storage.py`).  
> **Fuso:** America/Sao_Paulo.

---

## ✨ Principais recursos

- ✅ **Coleta incremental** de tasks do ClickUp (com margem de segurança de 2 min).
- ✅ **Histórico de transições**: registra mudanças de status mesmo sem “Task History” do ClickUp.
- ✅ **Banco SQLite** local (sem dependências externas).
- ✅ **Dashboard moderno** com dark/light, KPIs, gráficos e exportação CSV.
- ✅ **Distinção por etiqueta**: `bug` (com impacto) × `bug sem impacto` (sem impacto).
- ✅ **Lead time** (criação → produção) por tipo, com filtros.
- ✅ **Snapshot** do dia e comparativos de períodos (7/15/30 dias, mês atual × mês anterior).
- ✅ Retentativas e robustez HTTP (timeouts, retries, backoff).
- ✅ Agendamento por **horário comercial** (configurável) e logs estruturados.

---

## 🧭 Arquitetura

```mermaid
flowchart LR
  CU[ClickUp API] -->|GET tasks (paged)| P[Poller (poller.py)]
  subgraph Local
    P -->|append_transitions, save_last_status, save_poll_metrics| DB[(SQLite .data/app.db)]
    P --> LOG[poller.log / poller_metrics.json]
    UI[Streamlit (main.py)] -->|load_last_status_df, load_transitions_df| DB
  end
```

- **poller.py**: executa em loop, chama ClickUp, monta snapshot atual, detecta mudanças vs snapshot anterior e grava em:
  - `last_status` (snapshot atual por `id`),  
  - `transitions` (histórico de **from_status → to_status** com `ts_ms`),  
  - `poll_metrics` (telemetria de execução).
- **main.py**: **apenas lê** o banco (não grava). Você pode buscar tasks “on‑demand” para análise, mas o histórico vem do DB.

---

## 📦 Requisitos

- Python **3.10+**
- pip / venv
- ClickUp: **token** com acesso de leitura às listas desejadas

### Dependências (pip)
Arquivo `requirements.txt`:
```
streamlit>=1.36
pandas>=2.2
requests>=2.31
altair>=5.2
xlsxwriter>=3.2
tzdata>=2024.1
filelock>=3.13
```

> **Nota:** `filelock` é necessário para evitar concorrência de múltiplas execuções do poller.

---

## 🔧 Instalação

```bash
# 1) Clone o projeto
git clone <seu-repo>
cd <seu-repo>

# 2) (opcional, mas recomendado) criar venv
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux/Mac
source .venv/bin/activate

# 3) Instale dependências
pip install -r requirements.txt
```

---

## 🔐 Variáveis de ambiente

Defina como **variáveis de ambiente** (ou crie `.env`/secrets do Streamlit).

| Nome | Obrigatório | Exemplo | Observação |
|------|-------------|---------|------------|
| `CLICKUP_TOKEN` | ✅ | `pk_123...` | Token pessoal do ClickUp com permissão de leitura |
| `BACKLOG_LIST_ID` | ✅ | `123456,654321` | Um ou mais **List IDs** separados por vírgula |
| `APP_DATA_DIR` | opcional | `.data` | Diretório onde fica `app.db`, logs e estados |
| `POLL_BIZ_SCHEDULE` | opcional | `1` | Ativa agenda comercial (`1/true/yes`) |
| `POLL_BIZ_START_HOUR` | opcional | `7` | Início do horário comercial (0–23) |
| `POLL_BIZ_END_HOUR` | opcional | `23` | Fim do horário comercial (0–23) |
| `POLL_BIZ_INTERVAL_MINUTES` | opcional | `1` | Intervalo **dentro** do horário comercial |
| `POLL_OFF_INTERVAL_MINUTES` | opcional | `120` | Intervalo **fora** do horário comercial |
| `POLL_INTERVAL_MINUTES` | opcional | `60` | Intervalo padrão (quando não usando biz schedule) |
| `POLL_JITTER_SECONDS` | opcional | `0` | Jitter aleatório para o próximo ciclo |

---

## ▶️ Executando

### 1) Poller (coleta contínua)

```bash
# Execução com agenda comercial padrão (7h–23h)
python poller.py --biz-schedule

# Alinhado ao relógio (ex.: a cada HH:00 quando --interval 60)
python poller.py --biz-schedule --interval 60 --align

# Desativar agenda comercial e forçar intervalo fixo de 10 min
python poller.py --no-biz-schedule --interval 10
```

- O poller cria/atualiza:
  - DB: `APP_DATA_DIR/app.db`  
  - Logs: `APP_DATA_DIR/poller.log` (JSON lines)  
  - Métricas: `APP_DATA_DIR/poller_metrics.json`  
  - Lock de execução: `APP_DATA_DIR/poller.lock`

### 2) Dashboard (Streamlit)

```bash
# No mesmo terminal (com venv ativada e variáveis setadas)
streamlit run main.py

# Acesse:
# http://localhost:8501
```

> No painel, informe `BACKLOG_LIST_ID` e o token (ou use `st.secrets["CLICKUP_TOKEN"]`).  
> A aba **Snapshot** e as análises de **movimentação** usam o **histórico do DB**.

---

## 🗄️ Armazenamento local (SQLite)

Arquivo: `APP_DATA_DIR/app.db`

Tabelas:
- `last_status(id TEXT PK, status_raw TEXT, date_updated INTEGER)`  
- `transitions(id TEXT, ts_ms INTEGER, from_status TEXT, to_status TEXT, PRIMARY KEY (id, ts_ms, to_status))`  
- `poll_metrics(ts_ms INTEGER PK, tasks_count INTEGER, snapshot_count INTEGER, elapsed_ms INTEGER, mode TEXT, step_minutes INTEGER, lists TEXT)`

> A primeira execução também faz **migração automática** de CSVs legados (`last_status.csv`, `transitions_log.csv`) para SQLite (e renomeia para `.bak`).

---

## 🧪 Dicas de uso

- Use **múltiplos List IDs** em `BACKLOG_LIST_ID` separados por vírgula.  
- O dashboard diferencia automaticamente:
  - **Com impacto**: tarefas com tag `bug`
  - **Sem impacto**: tarefas com tag `bug sem impacto`
- **Lead time** considera criação → entrada em **produção**. Se não houver `date_closed`, usa `date_updated` quando a categoria já é “produção”.  
- **Snapshot** de um dia: filtra tasks **criadas até o fim do dia** e contabiliza status correntes; os **eventos** do dia vêm de `transitions`.

---

## 🔄 Upgrade a partir de CSV

Se você já usava a versão anterior com CSVs em `.data/`:
1. Mantenha os arquivos `last_status.csv` e `transitions_log.csv` no diretório `APP_DATA_DIR`.
2. Na primeira execução do `poller.py`, os CSVs serão importados automaticamente para o SQLite e renomeados para `.bak`.

---

## 🧰 Troubleshooting

- **“Outra execução ainda está rodando. Abortado.”**  
  Existe um lock em `poller.lock`. Verifique se outro processo está rodando. Se travou, remova o lock **com o poller parado**.

- **Token inválido (401) ou 403**  
  Confirme `CLICKUP_TOKEN` e acesso do usuário às listas (`BACKLOG_LIST_ID`).

- **Sem dados em Snapshot/Movimentações**  
  Garanta que o **poller** está rodando há algum tempo para popular `transitions`.

- **Horário comercial não respeitado**  
  Cheque `POLL_BIZ_SCHEDULE`, `POLL_BIZ_START_HOUR`, `POLL_BIZ_END_HOUR`, `POLL_BIZ_INTERVAL_MINUTES` e `POLL_OFF_INTERVAL_MINUTES`.

- **Streamlit “width='stretch'”**  
  O `main.py` tem um *compat shim* para aceitar `width="stretch"` em versões antigas (converte para `use_container_width=True`).

---

## 🪟 Rodando como serviço (Windows, via NSSM)

1. Instale o [NSSM](https://nssm.cc/).
2. Crie o serviço do **poller**:
   ```powershell
   nssm install ClickUpPoller "C:\Path\to\python.exe" "C:\repo\poller.py" --biz-schedule --interval 60 --align
   nssm set ClickUpPoller AppDirectory "C:\repo"
   nssm set ClickUpPoller AppEnvironmentExtra "CLICKUP_TOKEN=pk_..."
   nssm set ClickUpPoller AppEnvironmentExtra "BACKLOG_LIST_ID=123456,654321"
   nssm set ClickUpPoller AppEnvironmentExtra "APP_DATA_DIR=C:\repo\.data"
   nssm start ClickUpPoller
   ```

> Em Linux, use `systemd` com um unit service que exporte as variáveis de ambiente e execute `python poller.py ...`.

---

## 🔒 Segurança

- Armazene `CLICKUP_TOKEN` em `secrets.toml` do Streamlit ou em variáveis de ambiente seguras.  
- O banco SQLite contém IDs e status; **não** armazena credenciais.  
- Logs não incluem o token. Evite publicar logs com payloads de erro detalhados.

---

## ❓ FAQ

**Q. Preciso deixar o Streamlit aberto para coletar dados?**  
A. Não. Quem coleta é o **poller**. O Streamlit só lê e visualiza.

**Q. Posso adicionar mais listas depois?**  
A. Sim. Atualize `BACKLOG_LIST_ID` (vírgulas) e reinicie o poller.

**Q. Posso mudar o horário comercial?**  
A. Sim, ajuste `POLL_BIZ_START_HOUR`, `POLL_BIZ_END_HOUR` e os intervalos.

**Q. O que é gravado em `transitions`?**  
A. Cada mudança de status: `id`, `ts_ms`, `from_status`, `to_status`. O dashboard deriva categorias (“aberto”, “em andamento”, “produção”) a partir dos nomes.

---

## 📝 Licença

Uso interno. Ajuste conforme sua necessidade.
