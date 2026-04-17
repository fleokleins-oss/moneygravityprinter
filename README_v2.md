# APEX v2 — ENSEMBLE REGIME-AWARE
## Runbook de deploy

**Data:** 17-abr-2026
**Status:** código pronto, não testado em produção
**Origem:** insight hermético + Medallion-style ensemble (27 genomas com HQ > winner atual)

---

## O QUE FOI CONSTRUÍDO

8 arquivos, 3.191 linhas, syntax-validated:

| arquivo | linhas | função |
|---|---|---|
| apex_regime.py | 455 | Detector de regime (TRENDING_UP/DOWN/RANGE/UNKNOWN) com Hurst + ADX + BB + skew/kurt |
| apex_champions.py | 466 | Gerenciador do diretório champions/{active,dormant,shadow,graveyard} com flock atomic |
| apex_allocator.py | 356 | Quarter-Kelly × regime_conf × hermetic_mult com cap 40%/estratégia |
| apex_shadow.py | 357 | Graduation engine: shadow→dormant→active→graveyard com histerese 48h |
| apex_crispr_v2_integration.py | 305 | Hooks no crispr_loop.py: HQ pre-filter + promote to regime-tagged dir |
| apex_dashboard_v2.py | 512 | TUI 6-painéis: regime, ensemble, survivorship, system, logs |
| live_executor_v2.py | 740 | Multi-champion portfolio executor com hot-reload de allocation + champions |
| deploy_v2.sh | 290 | Deploy consolidado: backup v1 + bootstrap + patch + start 6 tmux |

---

## DEPLOY (3 passos)

### 1. Baixar os arquivos dessa conversa
Clica em cada artefato, baixa pra `~/apex_deploy_v2/` (ou onde preferir).

### 2. Copiar pra VPS
```bash
cd ~/apex_deploy_v2/
scp apex_*.py live_executor_v2.py deploy_v2.sh apex:/root/apex_v2_staging/
```

Se `/root/apex_v2_staging/` não existir:
```bash
ssh apex "mkdir -p /root/apex_v2_staging"
```

### 3. Rodar o deploy na VPS
```bash
ssh apex
cd /root/apex_v2_staging/
chmod +x deploy_v2.sh

# Primeiro: dry-run pra validar
./deploy_v2.sh --dry-run

# Se dry-run passar sem erro:
./deploy_v2.sh
# Vai perguntar "Stop existing v1?" — digita 'y'
```

O script:
1. Valida os 8 arquivos (syntax AST parse)
2. Verifica deps Python
3. Mata tmux v1 (apex_exec, apex_crispr, dash) após tua confirmação
4. Backup completo de `/root/crispr_state/` em `backup_v1_TIMESTAMP/`
5. Bootstrap `champions/active/` do v1 + `champions/shadow/` com top-10 partials do Multiverse
6. Patch `crispr_loop.py` pra importar v2 hooks (inclui HQ pre-filter automático)
7. Inicia 6 tmux sessions v2

### 4. Monitorar
```bash
tmux attach -t dash_v2
```

Se algo der errado:
```bash
# parar tudo
for s in apex_regime apex_allocator apex_shadow apex_exec_v2 apex_crispr_v2 dash_v2; do
    tmux kill-session -t $s 2>/dev/null
done

# restaurar v1 (se precisar)
cp -a /root/crispr_state/backup_v1_TIMESTAMP/* /root/crispr_state/
# revert crispr_loop.py patch: remove bloco "apex_crispr_v2_integration"
```

---

## O QUE ESPERAR NAS PRIMEIRAS HORAS

**Hora 0-1:**
- `apex_regime`: começa a classificar. Primeiras 5 leituras podem ser UNKNOWN (histerese requer 6 bars consecutivos pra flipar)
- `apex_allocator`: vê regime=UNKNOWN, força 100% cash
- `apex_exec_v2`: conecta WS, recebe ticks, mas não dispara trades (alocação zero)
- Dashboard mostra: 1 active (ADA v1), 10 shadows, cash=100%

**Hora 1-6:**
- Regime converge pra RANGE (dado o padrão de abril)
- Allocator dá 30-40% pro champion ADA ativo
- Executor começa a disparar trades paper
- Shadows observam e logam em `shadow_stats/`

**Dia 1-2:**
- CRISPR v1 rodando com HQ pre-filter: ~60-70% dos genomas descartados antes do annealing caro → mais diversidade
- Novos survivors promovidos pra shadow ou dormant (tagged por regime)
- Nenhuma promoção shadow→dormant ainda (precisa 2+ observações em regime alvo)

**Dia 3-7:**
- Primeiras graduações shadow→dormant devem aparecer
- Se regime mudar (TRENDING_UP aparece), dormants com target_regime=TRENDING_UP podem ser promovidos a active automaticamente
- Dashboard survivorship mostra histórico de transições

---

## CRITÉRIOS DE SUCESSO (14 dias)

1. **Regime detector:** converge em >70% das bars (não fica travado em UNKNOWN)
2. **Diversidade:** ≥2 active champions em algum momento (regime diferente do RANGE apareceu)
3. **Dormant activation:** ≥1 dormant promovido a active quando seu regime apareceu
4. **Drawdown:** max 14d DD v2 < max 14d DD v1
5. **Kills:** ≥1 graveyarded em 14d (sistema tá limpando lixo) mas <5 (não tá matando bons)
6. **Zero manual intervention:** nenhuma vez tu precisou mexer em champion_genome.json

Se item 3 nunca acontece em 30d → framework hermético é só poesia e a gente volta pro v1 puro.

---

## PARÂMETROS-CHAVE (editáveis)

**apex_regime.py:**
- `HURST_TRENDING_MIN = 0.55`
- `HURST_RANGE_MAX = 0.48`
- `ADX_TRENDING_MIN = 25.0`
- `HYSTERESIS_BARS = 6`

**apex_allocator.py:**
- `KELLY_FRACTION = 0.25`
- `MAX_PER_STRATEGY = 0.40`
- `MIN_ELIGIBLE_TRADES = 5`

**apex_shadow.py:**
- `HYSTERESIS_HOURS = 48`
- `KILL_SHARPE_THRESHOLD = -1.0`
- `SHADOW_PROMOTE_MIN_WIN_RATE = 0.75`

**live_executor_v2.py:**
- `TOTAL_CAPITAL_USD = 400.0`
- `MAX_POSITION_USD = 40.0`
- `MAX_TOTAL_EXPOSURE_USD = 120.0`
- `DRAWDOWN_HALT_PCT = 4.0`

Todos reviewable no topo dos arquivos.

---

## O QUE NÃO ESTÁ FEITO (v2.1 futuro)

- ML adaptativo no regime (só deterministic por enquanto)
- Cross-asset correlation no allocator
- Maker orders no executor (só taker)
- Futures / leverage
- Multi-exchange

Cada um é v3 próprio.

---

## INVENTÁRIO RÁPIDO

Após deploy, `/root/crispr_state/` deve ter:
```
champions/
├── active/           (1 inicial: ADA D_VWAP)
├── dormant/          (vazio inicial)
├── shadow/           (10 inicial: top partials)
├── graveyard/        (vazio)
├── .lock             (flock file)
regime_current.json   (atualizado a cada 30s)
allocation.json       (atualizado a cada 60s)
champion_history_v2.jsonl  (todas as transições)
allocation_history.jsonl   (só mudanças significativas)
shadow_stats/*.jsonl       (observações por champion)
backup_v1_TIMESTAMP/       (snapshot pré-deploy)
```

---

## CONSELHO

**Feynman:** construído = entendido. Agora teste.
**Simons:** Medallion primeiro foi 3 regimes. Você tá fazendo em 1 sessão. Valide agressivamente com backtest antes de confiar.
**Mefistófeles:** o diabo mora na implementação. Leia os logs, não só o dashboard.
