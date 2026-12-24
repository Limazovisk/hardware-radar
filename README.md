# Radar Automático de Hardware 24/7 (GitHub Actions + Gemini Decision 2 + Gemma 4 + Telegram)

Monitora ofertas reais de hardware no Brasil **24 horas por dia, 7 dias por semana, sem depender do seu PC ligado**, enviando automaticamente no **Telegram** as melhores promoções das **8 categorias selecionadas** (novos e usados em bom estado, filtrando sucata/defeito/pegadinhas) — além de continuar aceitando metas específicas de preço (`/add`).

## Categorias monitoradas automaticamente
Todas já vêm **ativadas por padrão** (condição `ambos`: novos e usados em bom estado):
- `gpu` — 🎮 Placas de vídeo (RTX, GTX, Radeon RX, Intel Arc)
- `cpu` — 🧠 Processadores (Ryzen, Intel Core, Xeon)
- `ram` — ⚡ Memória RAM (DDR4/DDR5)
- `ssd` — 💾 SSD / NVMe / HD interno
- `mobo` — 🔌 Placas-mãe
- `fonte` — 🔋 Fontes de alimentação
- `gabinete` — 🖥️ Gabinetes e coolers/fans
- `periferico` — 🎧 Monitor, mouse, teclado, headset, microfone, webcam, controle

## Como funciona (custo zero)
1. **Coletores paralelos (22 fontes ativas):**
   - **10 canais públicos brasileiros no Telegram:** `@guigapromos`, `@benchpromos`, `@peperaiohardware`, `@promocoesdehardware`, `@iskandarsouza`, `@ofertaspcgamer`, `@meupcnet`, `@mw_informatica`, `@promobit`, `@escolhasegura` (cobrindo Shopee, KaBuM, Pichau, Terabyte, Amazon e Mercado Livre).
   - **OLX Brasil (todos os estados, somente com Garantia da OLX / Entrega Fácil `?opst=2&sf=1`):** Peças de Hardware, Periféricos, Monitores + buscas automáticas por cada meta do `/add`. *(Por bloqueio de IP de datacenter da OLX no GitHub Actions, para receber OLX use o monitor local leve `Radar-OLX-Local.ps1` ou uma VPS no Brasil.)*
   - **KaBuM! (API JSON oficial):** 9 categorias filtrando itens em estoque com desconto real de campanha (`offer.price_with_discount < price_with_discount`) ou OpenBox.
   - Qualquer outro canal público do Telegram ou feed RSS que você adicionar via `/addchannel` ou `/addrss`.
2. **Links Shopee com dupla proteção:** separa o link de **produto** do link de **resgate de cupom** tanto pelo contexto do texto quanto pela verificação real do redirecionamento HTTP `301/302` (`Location`), garantindo que páginas `/m/...` de cupom nunca fiquem no botão **Abrir produto**.
3. **Pré-filtro local (0 API):** descarta spam, avisos de cupom esgotado, chaves OEM de Windows e produtos fora de hardware antes de chamar a IA.
4. **Filtro cirúrgico (`gemini-decision-2` — 10.000/dia grátis):** em **1 única chamada** verifica se é oferta ativa, classifica a categoria exata, a condição (`novo`, `usado_bom` ou `defeito_ou_sucata`) e a qualidade da promoção.
5. **Extração limpa (`gemini-3.5-flash-lite` — fallback `gemma-4-31b-it`):** formata título limpo, preço final, loja, cupom e observação.
6. **Persistência na nuvem (`state/radar_state.json`):** o próprio GitHub Actions salva o histórico de ofertas vistas, suas categorias/metas e o `telegram_offset`, sem precisar de banco de dados externo nem repetir alertas.
   - Na 1ª execução (`bootstrap`), envia no máximo **5** ofertas recentes aprovadas para evitar flood.

## Opção 1 (Recomendada): Rodar 24/7 no GitHub Actions (sem PC ligado)
1. Crie seu bot no Telegram em **`@BotFather`** → `/newbot` e copie o **token**.
2. Descubra seu **`TELEGRAM_CHAT_ID`** (mande qualquer mensagem para **`@userinfobot`** no Telegram).
3. Rode o script assistido de deploy no PowerShell:
   ```powershell
   powershell -ExecutionPolicy Bypass -File "C:\Users\Pedro\.gemini\antigravity\scratch\hardware-radar\Deploy-GitHub-24x7.ps1"
   ```
   - Ele cria um repositório privado `hardware-radar` no seu GitHub, pede `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN` e `TELEGRAM_CHAT_ID` com entrada oculta, salva como **GitHub Secrets** (nunca no código!) e já dispara a 1ª varredura.
   - Frequência padrão: **a cada 15 min** (cabe folgado na cota gratuita de 2.000 min/mês em repo privado). Se usar repositório público, pode mudar o cron em `.github/workflows/hardware-radar.yml` para `*/5 * * * *`.

## Opção 2: OLX na Nuvem (Vercel `gru1` São Paulo + `cron-job.org` — grátis, sem cartão)
O projeto inclui a função serverless `api/scan_olx.py` configurada para a região **`gru1` (São Paulo)** via `vercel.json`:
1. Acesse [vercel.com](https://vercel.com), entre com sua conta do GitHub e importe o repositório privado **`Limazovisk/hardware-radar`**.
2. Em **Settings → Environment Variables**, adicione:
   - `GEMINI_API_KEY` — sua chave do Google AI Studio
   - `TELEGRAM_BOT_TOKEN` — token do `@OfertasAnti_bot`
   - `TELEGRAM_CHAT_ID` — seu Chat ID (`8619087712`)
   - `CRON_SECRET` — uma senha aleatória qualquer (ex.: `meu-segredo-radar-2026`)
   - *(Opcional, para não repetir anúncios entre reinícios da Vercel)*: `GH_STATE_TOKEN` (PAT com permissão `contents:write` no repo) e `GH_STATE_REPO` (`Limazovisk/hardware-radar`).
3. Faça o **Deploy** e teste primeiro se o IP de São Paulo passa na OLX abrindo no navegador:
   ```text
   https://SEU-PROJETO.vercel.app/api/scan_olx?secret=SUA_SENHA&probe=1
   ```
4. Se retornar `"ok": true` com `olx_items_with_garantia > 0`, crie uma conta grátis em [cron-job.org](https://cron-job.org) e agende um `GET` a cada **15 min** para:
   ```text
   https://SEU-PROJETO.vercel.app/api/scan_olx?secret=SUA_SENHA
   ```

## Opção 3: Monitor Local super leve só para OLX (Garantia)
Como a OLX bloqueia IPs de datacenter dos EUA (GitHub Actions) com `403`, você pode rodar **somente a OLX** no seu PC (~40 MB RAM, 0% GPU, a cada 10 min) sem conflitar com o GitHub Actions (`state/olx_local_state.json` isolado e sem disputar `getUpdates`):
```powershell
powershell -ExecutionPolicy Bypass -File "C:\Users\Pedro\.gemini\antigravity\scratch\hardware-radar\Radar-OLX-Local.ps1"
```

## Opção 4: Rodar tudo localmente no PC
```powershell
powershell -ExecutionPolicy Bypass -File "C:\Users\Pedro\.gemini\antigravity\scratch\hardware-radar\Iniciar-Radar.ps1"
```
Também é possível rodar uma única varredura local com `python -m radar.main --once` ou simular exatamente o modo nuvem com `python -m radar.main --cloud-once`.

## Comandos no Telegram
*(No modo 24/7 no GitHub Actions, os comandos são lidos e aplicados automaticamente no início do próximo ciclo.)*

- `/cats` — mostra as 8 categorias automáticas (ligada/desligada) e a condição global
- `/toggle <categoria>` — liga/desliga uma categoria (ex.: `/toggle gabinete`)
- `/condicao <novo|usado|ambos>` — altera a condição aceita no envio automático
- `/add RTX 5070 4200 novo` — cria meta específica de preço-alvo
- `/add Ryzen 7 9800X3D | 2900 | novo | cpu` — formato completo com categoria
- `/list` — lista suas metas e o menor preço já encontrado
- `/del 1` — remove uma meta
- `/check` — força uma varredura imediata (modo local)
- `/channels` — lista as fontes monitoradas
- `/addchannel @canal` / `/delchannel @canal` — adiciona ou remove canal público do Telegram
- `/addrss https://...` — adiciona feed RSS
- `/stats` — mostra estatísticas do radar
