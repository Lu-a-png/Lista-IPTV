# Conversor de listas IPTV/VOD

Ferramenta única (só biblioteca padrão do Python) que converte várias
fontes para o nosso formato padronizado, e testa/veta sites e listas
externas. O conversor antigo do catálogo
(`~/workspace/iptv/fontes/catalogo/conversor_catalogo.py`) continua funcionando
como antes; este é o ampliado.

## Entradas suportadas (`--fonte`, repetível)

| Fonte | Sintaxe | Observação |
|---|---|---|
| Catálogo JSON | `catalogo:<pasta>` | JSON do buscador `buscador_catalogo.py` (vod/canais/radios) |
| Lista M3U qualquer | `m3u:<arquivo.m3u>` | classifica filme/episódio/canal/rádio por URL (`/movie/`, `/series/`, `/live/`), `SxxExx`, `tvg-type` e `group-title` |
| Painel Xtream (API) | `xtream` | `player_api.php`; credenciais em `XTREAM_HOST`/`XTREAM_USER`/`XTREAM_PASS` no ambiente |
| Painel Xtream (link get.php) | `xtream-get` | link `get.php?...&type=m3u_plus` em `XTREAM_GET_URL` no ambiente; baixa a playlist completa. Com `--xtream-via-api`, deriva a base do painel e usa `player_api.php` |
| Fixtures de teste | `xtream-fixture:<pasta>`, `xtream-get-fixture:<arquivo>` | respostas locais, sem credencial real |

Credenciais **nunca** são gravadas em arquivo, log ou relatório. Prefira
variáveis de ambiente a parâmetros (não ficam no histórico do shell).
Saídas geradas de painel contêm as credenciais dentro das URLs de
stream — uso local, nunca publicar.

## Saídas suportadas (`--formato`, separadas por vírgula)

| Formato | O que gera |
|---|---|
| `unico` | M3U mesclado (`group-title "Tipo \| Gênero"`, `tvg-type`) + `mais18.m3u` + `canais.m3u`/`radios.m3u` se houver |
| `generos` | M3U por tipo+gênero, estrutura on-demand (`Filmes_<Gênero>.m3u`, `Series_...`, `Animes_...`, `Doramas_...`) + `mais18/<Tipo>_Adulto.m3u` |
| `json` | JSON estruturado por título (tipo, gênero, imagem, IMDb, itens com origem) + canais/rádios |
| `canais` | só `canais.m3u` e `radios.m3u` |

## Regras do enriquecimento

- Gênero = **mais específico** (Adulto > Terror > Ficção Científica >
  Fantasia > Faroeste > Guerra > Animação > Documentário > Biografia >
  História > Musical > Música > Esporte > Reality > Game Show >
  Talk Show > Notícias > Mistério > Suspense > Crime > Romance >
  Família > Comédia > Aventura > Ação > Drama), via mapa manual →
  cache → tconst conhecido → casamento IMDb. Sem casamento =
  **Sem Gênero**, nunca inventado.
- `tvg-logo` só de imagem conhecida/verificada (mapa
  `../fontes/imagens_titulos_com_imagem.json`, capas dos destaques do
  catálogo, ou logo que já veio na fonte). Sem imagem, atributo omitido.
- Adultos sempre fora das listas principais (arquivos +18).
- Dedupe por URL: `--dedupe global` (padrão, mescla de fontes) ou
  `--dedupe tipo` (URL única por tipo, como o conversor do catálogo).
  Nome repetido pode; URL repetida não.
- URLs de stream 100% intactas. Nada é aplicado/publicado sozinho.

## Exemplos

```bash
cd ~/workspace/iptv/conversor

# Catálogo -> estrutura on-demand + canais/rádios (reproduz a saída atual)
python3 conversor.py --fonte catalogo:~/workspace/iptv/fontes/catalogo \
  --dedupe tipo --formato generos,canais --saida saida_catalogo

# Lista M3U qualquer (ex.: Brazuka) -> M3U único com gênero e imagem
python3 conversor.py \
  --fonte m3u:~/workspace/iptv/fontes/brazuka_filmes_series_raw.m3u \
  --formato unico --saida saida_brazuka

# Mescla de fontes (a ordem manda no dedupe: primeira fonte vence)
python3 conversor.py \
  --fonte m3u:~/workspace/iptv/fontes/brazuka_filmes_series_raw.m3u \
  --fonte catalogo:~/workspace/iptv/fontes/catalogo \
  --formato unico,generos,json --saida saida_mescla

# Painel Xtream pela API (credenciais só no ambiente)
XTREAM_HOST=http://painel:8080 XTREAM_USER=usuario XTREAM_PASS=senha \
  python3 conversor.py --fonte xtream --formato generos,canais \
  --saida saida_painel

# Painel Xtream pelo link get.php (playlist completa m3u_plus)
XTREAM_GET_URL='http://painel:8080/get.php?username=...&password=...&type=m3u_plus' \
  python3 conversor.py --fonte xtream-get --formato generos,canais \
  --saida saida_painel
# idem, mas usando player_api.php derivado do link:
#   ... --fonte xtream-get --xtream-via-api ...
```

Opções úteis: `--nome` (nome do M3U único/JSON), `--sem-imdb`,
`--mapa-generos arquivo.json`, `--imagens arquivo.json`,
`--xtream-sem-episodios`, `--xtream-live-ext m3u8`.

## Teste/vetagem de sites (`vetagem.py`)

Extrai os canais de um site ou lista externa, testa cada stream
(manifesto HLS até um segmento, 2 tentativas + reteste; manifesto 200
sozinho não prova que toca — a profundidade do teste é registrada),
compara com as nossas listas (Canais, v17, Internacional,
Filmes_Brasil) e classifica: já temos / segunda opção (mesmo canal,
URL diferente e viva) / novo / pendente / fora.

**Regra Pluto:** canais da Pluto (proxy próprio, jmp2.uk ou direto)
nunca são testados aqui — entram como "já coberto pelo proxy, sem
teste". Pluto só na checagem semanal de quarta.

```bash
# lista externa
python3 vetagem.py https://exemplo.com/lista.m3u --saida /tmp/vetagem
# página de canais (extrai streams .m3u8/.mpd do HTML)
python3 vetagem.py https://exemplo.com/canais --saida /tmp/vetagem
# arquivo local, só extrair/comparar, ou amostra
python3 vetagem.py --arquivo lista_externa.m3u --saida /tmp/vetagem
python3 vetagem.py <url> --sem-teste --saida /tmp/vetagem
python3 vetagem.py <url> --limite 80 --saida /tmp/vetagem
```

Saída: `relatorio.md` (público: contagens e nomes, **sem links de
stream**), `rascunho.m3u` (recomendados para aprovação; logo não
verificado omitido, sem tvg-id inventado) e `detalhe.json` (interno,
com URLs — não publicar). Nada é aplicado sozinho. Não contorna
login/paywall; sites que montam a grade via JavaScript podem não
expor os streams no HTML.
