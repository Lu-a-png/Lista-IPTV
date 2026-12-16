#!/usr/bin/env python3
"""Atualizador automático das listas IPTV do Lu-a-png.

Inspirado em free-tv/iptv check_channels.py: testa cada stream várias vezes,
segue o manifesto HLS até um segmento de mídia (um manifesto válido não prova
que o vídeo toca), classifica cada canal e compara as fontes externas.

O QUE FAZ:
  1. Baixa as 3 listas atuais do GitHub (sempre frescas).
  2. Testa cada stream (2 tentativas + checagem de segmento HLS) e classifica:
     vivo / instavel / morto / bloqueado (401/403/451) / sem_resposta.
  3. Compara as fontes externas com as listas:
     - TV Online HD (DATA) x lista principal v17
     - tt.txt e PlutoTV BR x Canais.m3u
     - Olhos na TV (feed) x as 3 listas
     - GlosTV (catálogo /tv-ao-vivo/) x as 4 listas: canais novos com .m3u8
       vivo + trocas seguras (mesmo nome, URL atual morta + URL nova viva)
     - Soul TV (API pública /api/tv/v1/brand/all) x as 4 listas: mesmo
       critério do GlosTV — canal é "coberto" se o stream principal OU o
       backup (origem direta) já estiver em alguma lista; só testa os novos
     - Fontes extras (ampliação 2026-12-15): ISTVPLAY (catálogo salvo;
       site exige sessão de visitante), Rede ITV, XTTV, Televisão.TV,
       Worlds TV Mobile, Online Television, Kuriakos/HALLO (catálogo
       conhecido), Olhos na TV (feed) e Catálogo (grade ao vivo;
       endereço via ATUALIZADOR_CATALOGO_URL, sem padrão nesta versão
       pública) — novos, segundas opções e sumiços vs. snapshot.
       Desligar uma: --sem-fonte=<nome> ou ATUALIZADOR_DESLIGAR=a,b.
     - Pasta on-demand: cobertura leve (contagem por arquivo vs. rodada
       anterior + amostra por host p/ host morto inteiro; +18 só
       contagem). Desligar: --sem-ondemand.
  4. Gera relatório JSON PÚBLICO em relatorios/ (só contagens e nomes;
     sem URLs de stream nem detalhes das fontes — o relatório completo
     fica só na checagem local)
  5. Prepara RASCUNHOS de trocas seguras (URL atual morta + URL nova viva,
     mesmo canal) — NÃO aplica nada sozinho e NÃO envia ao GitHub.

O QUE NÃO FAZ SOZINHO:
  - Não remove canais mortos (uma falha pode ser instabilidade ou token).
  - Não adiciona canais novos sem aprovação.
  - Não envia nada ao GitHub (isso é feito depois, com aprovação do Lu-a-png,
    no mesmo arquivo, com a versão e o que mudou na mensagem do commit).

Uso:
    python3 atualizador.py            # checagem completa + relatório
    python3 atualizador.py --rapido   # só manifesto, sem seguir segmento
    python3 atualizador.py --validar-fontes  # só coletores, sem testar streams
"""
import json, re, subprocess, pathlib, unicodedata, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

# Versão para o GitHub Actions: todos os caminhos são relativos à raiz do
# repositório (o script vive em scripts/). NENHUM caminho local fixo aqui —
# no runner não existe a pasta local da checagem. Catálogos salvos de
# vetagens locais (Online/ISTVPLAY/Kuriakos-HALLO) não existem no runner:
# essas fontes entram como indisponíveis ou parciais nesta versão, e o
# relatório marca isso. GlosTV/Soul TV usam a API direto.
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BASE = REPO_ROOT / 'relatorios'
BASE.mkdir(parents=True, exist_ok=True)
GLOSTV_CATALOG = BASE / 'glostv_canais.json'
GLOSTV_HOME = 'https://glostv.com/'
SOULTV_API = 'https://www.soultv.com.br/api/tv/v1/brand/all'
SOULTV_CATALOG = BASE / 'soultv_canais.json'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'
RAPIDO = '--rapido' in sys.argv

LISTAS = {
    'principal_v17': 'https://raw.githubusercontent.com/Lu-a-png/Lista-IPTV/main/Listas%20Alternativas/TV_Online_Brasil_v17.m3u',
    'recuperada_v2': 'https://raw.githubusercontent.com/Lu-a-png/Lista-IPTV/main/Listas%20Alternativas/Internacional_por_Idioma_v2.m3u',
    'canais': 'https://raw.githubusercontent.com/Lu-a-png/Lista-IPTV/main/Canais.m3u',
    'filmes': 'https://raw.githubusercontent.com/Lu-a-png/Lista-IPTV/main/Listas%20Alternativas/Filmes_Brasil.m3u',
}
FONTES = {
    'tvonline_data': 'https://www.tvonlinehd.app.br/?m=1',
    'ttxt': 'https://listaiptvbrasil.com/tt.txt',
    'pluto': 'https://raw.githubusercontent.com/BuddyChewChew/app-m3u-generator/main/playlists/plutotv_br.m3u',
    'olhos_feed': 'https://www.olhosnatv.com.br/feeds/posts/default?alt=json&max-results=150&start-index=1',
}

def norm(s):
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode().lower()
    s = re.sub(r'\([^)]*\)|\[[^\]]*\]', ' ', s)
    s = re.sub(r'\b(4k|fhd|uhd|hd|sd|1080p|720p|480p|360p|60fps|ao vivo|live)\b', ' ', s)
    s = re.sub(r'[^a-z0-9]+', ' ', s)
    return ' '.join(s.split())

def base_url(u):
    return u.split('?')[0].rstrip('/')

def baixar(url, destino=None):
    p = subprocess.run(['curl', '-s', '-m', '60', '-L', '-A', UA, url],
                       capture_output=True, timeout=90)
    if p.returncode != 0:
        return None
    data = p.stdout
    if destino:
        pathlib.Path(destino).write_bytes(data)
    return data

def parse_m3u(text):
    lines = text.splitlines()
    ents = []
    for i, l in enumerate(lines):
        if l.startswith('#EXTINF') and i + 1 < len(lines):
            name = l.split(',', 1)[1].strip() if ',' in l else ''
            g = re.search(r'group-title="([^"]*)"', l)
            ents.append({'name': name, 'group': g.group(1) if g else '', 'url': lines[i+1].strip(), 'extinf': l})
    return ents

def fetch_url(url, timeout=15, max_bytes=65536):
    """Uma tentativa: retorna (codigo, content_type, comeco_do_corpo, url_final)."""
    try:
        p = subprocess.run(['curl', '-s', '-m', str(timeout), '-L', '-A', UA,
                            '--max-filesize', str(max_bytes),
                            '-w', '\n%{http_code}|%{content_type}|%{url_effective}', url],
                           capture_output=True, timeout=timeout + 10)
        out = p.stdout.decode('utf-8', 'replace')
        body, _, meta = out.rpartition('\n')
        parts = (meta.split('|') + ['', '', ''])[:3]
        return parts[0], parts[1], body, parts[2]
    except Exception:
        return '000', '', '', url

def segue_segmento(body, url_final):
    """Segue manifesto HLS até um segmento/variante e testa se ele responde."""
    if not body.lstrip().startswith('#EXTM3U'):
        return None
    linhas = [l.strip() for l in body.splitlines() if l.strip() and not l.startswith('#')]
    if not linhas:
        return None
    alvo = linhas[0] if '#EXT-X-STREAM-INF' in body else linhas[-1]
    if not alvo.startswith('http'):
        from urllib.parse import urljoin
        alvo = urljoin(url_final, alvo)
    code, _, _, _ = fetch_url(alvo, timeout=12, max_bytes=3000)
    return code

def sonda(url):
    """2 tentativas de manifesto (+ segmento). Retorna classificação."""
    if not url or not url.startswith('http'):
        return 'sem_url', []
    tentativas = []
    for rodada in range(3):  # 3ª rodada = reteste antes de condenar
        code, ctype, body, final = fetch_url(url)
        tentativas.append(code)
        if code in ('200', '206'):
            eh_playlist = body.lstrip().startswith('#EXTM3U') or '<MPD' in body[:2000]
            eh_midia = ctype.lower().startswith(('audio/', 'video/mp2t', 'video/mpeg'))
            if eh_midia or eh_playlist:
                if not RAPIDO and eh_playlist and body.lstrip().startswith('#EXTM3U'):
                    seg = segue_segmento(body, final)
                    if seg in ('403', '404', '410'):
                        return 'bloqueado_segmento', tentativas
                    if seg == '000':
                        pass  # um segmento sem resposta não condena o manifesto
                return 'vivo', tentativas
            return 'morto', tentativas  # 200 mas não é stream
        if code in ('401', '402', '403', '451'):
            if rodada < 2:
                continue  # retesta antes de marcar bloqueado
            return 'bloqueado', tentativas
        if code in ('404', '410'):
            return 'morto', tentativas
    if any(t in ('200', '206') for t in tentativas):
        return 'instavel', tentativas
    if all(t == '000' for t in tentativas):
        return 'sem_resposta', tentativas
    return 'morto', tentativas

BOOT_PLUTO = ('https://boot.pluto.tv/v4/start'
    '?appName=web&appVersion=6.0.0&deviceVersion=120.0'
    '&deviceModel=web&deviceMake=chrome&deviceType=web'
    '&appId=1&clientID=1&clientModelNumber=1')
PLAYOUT_PLUTO = 'https://ipv4.pluto.tv/api/tn/video/playout/v2/stitch/hls/channel'

def resolver_pluto_direto(urls_proxy):
    """Resolve URLs do proxy próprio para o endpoint direto da Pluto,
    com a mesma lógica do Worker (boot público -> JWT -> playout),
    SEM bater no proxy — o proxy só redireciona. Retorna {url_proxy: url_direta}.
    Se o boot falhar, retorna {} e os canais ficam como 'pulado' nessa rodada."""
    from urllib.parse import quote
    uuids = {}
    for u in urls_proxy:
        m = re.search(r'/plu-([0-9a-f]{24})\.m3u8', u, re.I)
        if m:
            uuids[u] = m.group(1).lower()
    if not uuids:
        return {}
    try:
        p = subprocess.run(['curl', '-s', '-m', '20', '-A', UA, BOOT_PLUTO],
                           capture_output=True, timeout=30)
        token = json.loads(p.stdout.decode('utf-8', 'replace')).get('sessionToken')
    except Exception:
        token = None
    if not token:
        return {}
    return {u: f'{PLAYOUT_PLUTO}/{uuid}/master.m3u8?jwt={quote(token)}&includeExtendedEvents=true'
            for u, uuid in uuids.items()}

def extrair_m3u8_glostv(html):
    """Extrai (nome, url_m3u8) da página de um canal do GlosTV, ou (nome, None)."""
    nome = None
    m = re.search(r'"@type"\s*:\s*"VideoObject".*?"name"\s*:\s*"([^"]+)"', html, re.S)
    if m:
        nome = m.group(1).strip()
    if not nome:
        m = re.search(r'<title>([^<]+)</title>', html)
        if m:
            nome = re.sub(r'\s*(Ao Vivo Online Grátis| \| GlosTV).*$', '', m.group(1)).strip()
    urls = []
    for padrao in (r'data-stream-url="([^"]+\.m3u8[^"]*)"', r'data-src="([^"]+\.m3u8[^"]*)"',
                   r'"contentUrl"\s*:\s*"([^"]+\.m3u8[^"]*)"'):
        urls += re.findall(padrao, html)
    urls = [u.replace('\\/', '/') for u in urls]
    urls = [u for u in dict.fromkeys(urls) if u.startswith('http')]
    return nome, (urls[0] if urls else None)

def descobrir_slugs_glostv():
    """Slugs /tv-ao-vivo/ do catálogo salvo + links da home e das categorias."""
    slugs = set()
    try:
        cat = json.loads(GLOSTV_CATALOG.read_text(encoding='utf-8'))
        for c in cat.get('canais', []):
            s = c.get('slug')
            if s:
                slugs.add(s)
    except Exception as e:
        print('glostv: catálogo salvo não lido:', e)
    paginas = [GLOSTV_HOME,
               'https://glostv.com/categorias/filmes/', 'https://glostv.com/categorias/esportes/',
               'https://glostv.com/categorias/noticias/', 'https://glostv.com/categorias/desenhos/',
               'https://glostv.com/categorias/musica/', 'https://glostv.com/categorias/cultura/']
    for url in paginas:
        try:
            data = baixar(url)
            if data:
                html = data.decode('utf-8', 'replace')
                slugs |= set(re.findall(r'/tv-ao-vivo/([a-z0-9\-]+)', html))
        except Exception:
            pass
        time.sleep(0.6)
    return sorted(slugs)

def comparar_glostv(listas, resultados, limite=None):
    """Compara o catálogo GlosTV com as 4 listas. Só testa streams NOVOS.

    Retorna dict p/ rel['fontes']['glostv'] e salva o catálogo atualizado.
    Fetch sequencial com delay (Cloudflare bloqueia rajadas)."""
    slugs = descobrir_slugs_glostv()
    if limite:
        slugs = slugs[:limite]
    todas_urls = {}
    for nome_lista, ents in listas.items():
        for e in ents:
            todas_urls.setdefault(base_url(e['url']), []).append((nome_lista, e['name']))
    nomes_listas = {}
    for nome_lista, ents in listas.items():
        for e in ents:
            nomes_listas.setdefault(norm(e['name']), (nome_lista, e['url']))
    catalogo, novos, com_m3u8 = [], [], 0
    for slug in slugs:
        data = baixar(f'https://glostv.com/tv-ao-vivo/{slug}')
        time.sleep(0.6)  # Cloudflare: rajada toma 403
        if not data:
            continue
        nome, url = extrair_m3u8_glostv(data.decode('utf-8', 'replace'))
        catalogo.append({'slug': slug, 'nome': nome, 'stream_url': url})
        if not url:
            continue
        com_m3u8 += 1
        if base_url(url) not in todas_urls:
            novos.append({'nome': nome or slug, 'url': url, 'slug': slug})
    # testa só os novos (os já nas listas já foram testados acima)
    vivos = []
    for n in novos:
        cls, _ = sonda(n['url'])
        if cls == 'vivo':
            n['status'] = 'vivo'
            vivos.append(n)
    # trocas seguras: mesmo nome, URL atual morta/sem resposta + URL nova viva
    trocas = []
    vivos_por_norm = {}
    for n in vivos:
        vivos_por_norm.setdefault(norm(n['nome']), []).append(n)
    for nn, (lista_nome, url_atual) in nomes_listas.items():
        if nn in vivos_por_norm:
            cls_atual, _ = resultados.get(url_atual, ('?', []))
            if cls_atual in ('morto', 'sem_resposta'):
                for n in vivos_por_norm[nn]:
                    trocas.append({'nome': n['nome'], 'lista': lista_nome,
                                   'url_atual': url_atual, 'url_nova': n['url']})
    GLOSTV_CATALOG.parent.joinpath('glostv_canais_atualizado.json').write_text(
        json.dumps({'data': datetime.now(timezone.utc).strftime('%Y-%m-%d'),
                    'total': len(catalogo), 'canais': catalogo}, ensure_ascii=False, indent=1),
        encoding='utf-8')
    return {'paginas': len(slugs), 'com_m3u8': com_m3u8, 'novos': len(novos),
            'novos_vivos': len(vivos),
            'novos_vivos_detalhe': [{'nome': n['nome'], 'url': n['url']} for n in vivos],
            'trocas_seguras': trocas}

def buscar_catalogo_soultv():
    """Baixa o catálogo da API pública da Soul TV; fallback p/ o JSON salvo.

    A API devolve {"success": true, "data": [...]} com url_live_streaming e
    url_live_streaming_respaldo por canal. Normaliza para o mesmo formato do
    JSON salvo em fontes/soultv_canais.json (stream/stream_backup/categorias
    com nomes, logo com URL completa). Retorna (canais, origem) onde origem
    é 'api' ou 'cache'."""
    try:
        data = baixar(SOULTV_API)
        if data:
            d = json.loads(data.decode('utf-8', 'replace'))
            bruto = d.get('data') if isinstance(d, dict) else d
            if isinstance(bruto, list) and bruto:
                nomes_cat = {}
                try:
                    nomes_cat = json.loads(SOULTV_CATALOG.read_text(encoding='utf-8')).get('categories', {})
                except Exception:
                    pass
                canais = []
                for c in bruto:
                    img = c.get('image') or ''
                    if img.startswith('/'):
                        img = 'https://www.soultv.com.br' + img
                    canais.append({'id': c.get('id'), 'name': c.get('name'),
                                   'stream': c.get('url_live_streaming') or '',
                                   'stream_backup': c.get('url_live_streaming_respaldo') or '',
                                   'logo': img,
                                   'categories': [nomes_cat.get(code, code)
                                                  for code in (c.get('category') or [])
                                                  if code != 'ALL']})
                return canais, 'api'
    except Exception as e:
        print('soultv: API falhou, usando catálogo salvo:', e)
    try:
        salvo = json.loads(SOULTV_CATALOG.read_text(encoding='utf-8'))
        return salvo.get('channels', []), 'cache'
    except Exception as e:
        print('soultv: catálogo salvo não lido:', e)
        return [], 'cache'

def comparar_soultv(listas, resultados):
    """Compara o catálogo Soul TV com as 4 listas. Só testa streams NOVOS.

    Um canal é "coberto" se o stream principal OU o backup (origem direta,
    que é o que entrou nas listas na vetagem) já estiver em alguma lista.
    Retorna dict p/ rel['fontes']['soultv'] e salva o catálogo atualizado."""
    canais, origem = buscar_catalogo_soultv()
    todas_urls = {}
    for nome_lista, ents in listas.items():
        for e in ents:
            todas_urls.setdefault(base_url(e['url']), []).append((nome_lista, e['name']))
    nomes_listas = {}
    for nome_lista, ents in listas.items():
        for e in ents:
            nomes_listas.setdefault(norm(e['name']), (nome_lista, e['url']))
    catalogo, novos, com_stream, cobertos = [], [], 0, 0
    for c in canais:
        nome = c.get('name') or ''
        url = (c.get('stream') or '').strip()
        backup = (c.get('stream_backup') or '').strip()
        catalogo.append({'id': c.get('id'), 'name': nome, 'stream': url,
                         'stream_backup': backup, 'logo': c.get('logo') or '',
                         'categories': c.get('categories') or []})
        if not url:
            continue
        com_stream += 1
        if base_url(url) in todas_urls or (backup and base_url(backup) in todas_urls):
            cobertos += 1
            continue
        novos.append({'nome': nome, 'url': url, 'url_backup': backup,
                      'categorias': c.get('categories') or []})
    # testa só os novos (os já nas listas já foram testados acima)
    vivos, nao_vivos = [], []
    for n in novos:
        cls, tent = sonda(n['url'])
        n['status'] = cls
        if cls == 'vivo':
            vivos.append(n)
        else:
            nao_vivos.append({'nome': n['nome'], 'url': n['url'], 'status': cls})
    # trocas seguras: mesmo nome, URL atual morta/sem resposta + URL nova viva
    trocas = []
    vivos_por_norm = {}
    for n in vivos:
        vivos_por_norm.setdefault(norm(n['nome']), []).append(n)
    for nn, (lista_nome, url_atual) in nomes_listas.items():
        if nn in vivos_por_norm:
            cls_atual, _ = resultados.get(url_atual, ('?', []))
            if cls_atual in ('morto', 'sem_resposta'):
                for n in vivos_por_norm[nn]:
                    trocas.append({'nome': n['nome'], 'lista': lista_nome,
                                   'url_atual': url_atual, 'url_nova': n['url']})
    SOULTV_CATALOG.parent.joinpath('soultv_canais_atualizado.json').write_text(
        json.dumps({'source': SOULTV_API, 'origem': origem,
                    'fetched': datetime.now(timezone.utc).strftime('%Y-%m-%d'),
                    'total': len(catalogo), 'channels': catalogo},
                   ensure_ascii=False, indent=1),
        encoding='utf-8')
    return {'origem': origem, 'total': len(catalogo), 'com_stream': com_stream,
            'cobertos': cobertos, 'novos': len(novos),
            'novos_vivos': len(vivos),
            'novos_vivos_detalhe': [{'nome': n['nome'], 'url': n['url'],
                                     'url_backup': n['url_backup'],
                                     'categorias': n['categorias']} for n in vivos],
            'novos_nao_vivos_detalhe': nao_vivos,
            'trocas_seguras': trocas}

# =====================================================================
# Fontes extras comparadas (ampliação de 2026-12-15, pedido do Lu-a-png)
# Além das 5 automáticas originais (TV Online HD, tt.txt, PlutoTV BR,
# GlosTV, Soul TV), a checagem semanal compara também as fontes vetadas
# que renderam canais e são buscáveis automaticamente. Para cada uma:
# candidatos novos, segundas opções (URL diferente e viva de canal já
# listado) e canais nossos que sumiram da fonte (snapshot da rodada
# anterior). Fonte que falhar entra como "indisponível nesta rodada"
# sem derrubar a checagem. Nada é aplicado sem aprovação.
#
# Fora, de propósito: ManoTV crua (só o arquivo filtrado que o Lu-a-png
# manda), Plex e Rei dos Canais (streams com token; só conferência
# manual de grade/identidade), CXTV/Scribd (documento, não fonte
# automática), Live TV Central (sem rendimento, só embeds).
#
# Como desligar uma fonte: --sem-fonte=<nome> (repetível) ou variável
# ATUALIZADOR_DESLIGAR=istvplay,xttv. On-demand: --sem-ondemand.
# Validação sem testar streams: --validar-fontes.
# =====================================================================
import os
from urllib.parse import urlsplit

FONTES_EXTRAS = ['istvplay', 'redeitv', 'xttv', 'televisao', 'worlds',
                 'online', 'kuriakos_hallo', 'olhos', 'catalogo']
DESLIGADAS = set(x.strip() for x in os.environ.get('ATUALIZADOR_DESLIGAR', '').split(',') if x.strip())
DESLIGADAS |= set(a.split('=', 1)[1] for a in sys.argv if a.startswith('--sem-fonte='))
VALIDAR_FONTES = '--validar-fontes' in sys.argv
SEM_ONDEMAND = '--sem-ondemand' in sys.argv or 'ondemand' in DESLIGADAS
MAX_TESTES_POR_FONTE = 150  # teto de candidatos testados por fonte/rodada

MARCAS_PLUTO = ('pluto.tv', 'jmp2.uk', 'pluto-proxy', 'stitcher',
                'plutotv', '/plu-')

def eh_pluto(url):
    u = (url or '').lower()
    return any(m in u for m in MARCAS_PLUTO)

def _get_json(url, headers=None, timeout=30):
    cmd = ['curl', '-s', '-m', str(timeout), '-L', '-A', UA]
    for k, v in (headers or {}).items():
        cmd += ['-H', f'{k}: {v}']
    cmd.append(url)
    p = subprocess.run(cmd, capture_output=True, timeout=timeout + 15)
    if p.returncode != 0 or not p.stdout:
        return None
    return json.loads(p.stdout.decode('utf-8', 'replace'))

def _get_texto(url, timeout=25, referer=None):
    cmd = ['curl', '-s', '-m', str(timeout), '-L', '-A', UA]
    if referer:
        cmd += ['-e', referer]
    cmd.append(url)
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout + 15)
    except Exception:
        return None
    if p.returncode != 0 or not p.stdout:
        return None
    return p.stdout.decode('utf-8', 'replace')

# ------------------------------------------------------------- coletores
# Cada coletor devolve (canais, meta); canais = [{nome, url, grupo}].
# Levantar exceção ou devolver None = fonte indisponível nesta rodada.

def coletar_redeitv():
    dados = _get_json('https://v2.redeitv.com.br/channels')
    if not isinstance(dados, list) or not dados:
        return None, {}
    cats = {}
    try:
        for c in _get_json('https://v2.redeitv.com.br/categories?limit=200') or []:
            cats[c.get('id')] = c.get('name')
    except Exception:
        pass
    canais = [{'nome': c.get('name') or '', 'url': (c.get('hlsUrl') or '').strip(),
               'grupo': cats.get(c.get('categoryId')) or ''}
              for c in dados if c.get('isActive') and (c.get('hlsUrl') or '').startswith('http')]
    return canais, {'total_fonte': len(dados)}

def coletar_xttv():
    # Catálogo público do Supabase do próprio site; a chave anon é lida do
    # bundle público em tempo de execução (não fica gravada aqui).
    home = _get_texto('https://xttv.com.br/')
    if not home:
        return None, {}
    m = re.search(r'src="(/assets/index-[^"]+\.js)"', home)
    if not m:
        return None, {}
    bundle = _get_texto('https://xttv.com.br' + m.group(1), timeout=40)
    if not bundle:
        return None, {}
    mk = re.search(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', bundle)
    if not mk:
        return None, {}
    chave = mk.group(0)
    dados = _get_json('https://bcknd.xttv.com.br/rest/v1/stations'
                      '?select=name,genre,stream_url,type,removed&limit=1000',
                      headers={'apikey': chave, 'Authorization': f'Bearer {chave}'})
    if not isinstance(dados, list) or not dados:
        return None, {}
    canais = [{'nome': c.get('name') or '', 'url': (c.get('stream_url') or '').strip(),
               'grupo': c.get('genre') or ''}
              for c in dados if c.get('type') in ('tv', 'exclusive')
              and not c.get('removed')
              and (c.get('stream_url') or '').startswith('http')]
    return canais, {'total_fonte': len(dados)}

def coletar_worlds():
    dados = _get_json('https://api.worldstvmobile.com/channelsbycountry?country=BR')
    if not isinstance(dados, list) or not dados:
        return None, {}
    def stream_de(c):
        try:
            s = _get_json('https://api.worldstvmobile.com/streambyid?id=' + c['id'], timeout=15)
            if isinstance(s, dict) and (s.get('url') or '').startswith('http'):
                return {'nome': c.get('name') or s.get('title') or '',
                        'url': s['url'],
                        'grupo': ', '.join(c.get('categories') or [])}
        except Exception:
            pass
        return None
    with ThreadPoolExecutor(max_workers=10) as ex:
        canais = [c for c in ex.map(stream_de, dados) if c]
    return canais, {'total_fonte': len(dados)}

def coletar_online():
    # As páginas 2+ da listagem não trazem os cards no HTML via curl
    # (grade montada no navegador): base = catálogo salvo da vetagem de
    # 11/12 (120 canais) + página 1 fresca p/ detectar canais novos.
    canais, vistos = [], set()
    caminho = BASE / 'online_canais.json'  # catálogo salvo local; ausente no runner
    try:
        dados = json.loads(caminho.read_text(encoding='utf-8'))
        for c in dados.get('canais') or []:
            url = (c.get('stream') or '').strip()
            if url.startswith('http') and url not in vistos:
                vistos.add(url)
                canais.append({'nome': c.get('nome') or '', 'url': url, 'grupo': ''})
    except Exception:
        pass
    html = _get_texto('https://online-television.net/pt/canais-de-tv/brazil/')
    links = []
    if html:
        for caminho_link in re.findall(r'href="(?:https://online-television\.net)?(/\d+-[^"]+\.html)"', html):
            link = 'https://online-television.net' + caminho_link
            if link not in links:
                links.append(link)
    def canal_de(link):
        pagina = _get_texto(link, timeout=15)
        if not pagina:
            return None
        m = re.search(r'data-url="([^"]+)"', pagina)
        if not m or not m.group(1).startswith('http'):
            return None
        t = re.search(r'<title>([^<]+)</title>', pagina)
        nome = re.sub(r'\s*[-|].*$', '', t.group(1)).strip() if t else link
        return {'nome': nome, 'url': m.group(1), 'grupo': ''}
    novos_pagina1 = 0
    if links:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for c in ex.map(canal_de, links):
                if c and c['url'] not in vistos:
                    vistos.add(c['url'])
                    canais.append(c)
                    novos_pagina1 += 1
    if not canais:
        return None, {}
    return canais, {'base': 'catalogo_salvo_20261211+pagina1',
                    'pagina1_links': len(links), 'pagina1_novos': novos_pagina1,
                    'aviso': 'paginas 2+ sem cards no HTML via curl; deteccao de novos parcial'}

def coletar_televisao():
    sitemap = _get_texto('https://televisao.tv/sitemap.xml')
    if not sitemap:
        return None, {}
    slugs = [s for s in re.findall(r'<loc>https://televisao\.tv/([a-z0-9-]+)</loc>', sitemap)
             if not s.startswith('canais-')]
    if not slugs:
        return None, {}
    def canal_de(slug):
        time.sleep(0.25)  # rajada toma bloqueio do Cloudflare
        html = _get_texto(f'https://televisao.tv/{slug}', timeout=15)
        if not html:
            time.sleep(1)
            html = _get_texto(f'https://televisao.tv/{slug}', timeout=15)
        if not html:
            return None
        t = re.search(r'<title>([^<]+)</title>', html)
        nome = re.sub(r'\s+ao vivo.*$', '', t.group(1), flags=re.I).strip() if t else slug
        nome = re.sub(r'\s*\|.*$', '', nome).strip()
        m = re.search(r'<iframe[^>]+src="(/iframes/hls-player\.php\?ch=[^"]+)"', html)
        if not m:
            return {'nome': nome, 'url': '', 'grupo': ''}  # sem stream direto
        player = _get_texto('https://televisao.tv' + m.group(1), timeout=15,
                            referer=f'https://televisao.tv/{slug}')
        if not player:
            return {'nome': nome, 'url': '', 'grupo': ''}
        urls = re.findall(r'https?://[^\s"\']+\.m3u8[^\s"\']*', player)
        return {'nome': nome, 'url': urls[0] if urls else '', 'grupo': ''}
    with ThreadPoolExecutor(max_workers=6) as ex:
        todos = [c for c in ex.map(canal_de, slugs) if c]
    canais = [c for c in todos if c['url'].startswith('http')]
    return canais, {'total_fonte': len(todos), 'sem_stream_direto': len(todos) - len(canais)}

def coletar_olhos():
    dados = _get_json(FONTES['olhos_feed'])
    entries = ((dados or {}).get('feed') or {}).get('entry') or []
    if not entries:
        return None, {}
    canais = []
    for e in entries:
        titulo = ((e.get('title') or {}).get('$t') or '').strip()
        conteudo = ((e.get('content') or {}).get('$t') or '')
        urls = re.findall(r'https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*', conteudo)
        if titulo and urls:
            canais.append({'nome': titulo, 'url': urls[0], 'grupo': ''})
    return canais, {'posts_no_feed': len(entries)}

def coletar_kuriakos_hallo():
    # Player da HALLO entrega URLs criptografadas e o site da Kuriakos não
    # lista a grade: a base é o catálogo conhecido da vetagem de 10/12
    # (existentes + novos). Canal novo do provedor só aparece em vetagem
    # manual; aqui conferimos presença/URLs conhecidas e segundas opções.
    caminho = BASE / 'kuriakos_hallo_canais.json'  # catálogo salvo local; ausente no runner
    dados = json.loads(caminho.read_text(encoding='utf-8'))
    canais = []
    for item in (dados.get('existentes') or []) + (dados.get('novos') or []):
        if (item.get('url') or '').startswith('http'):
            canais.append({'nome': item.get('nome') or '', 'url': item['url'],
                           'grupo': item.get('grupo') or ''})
    meta = {'base': 'catalogo_conhecido_20261210'}
    home = _get_texto('https://hallo.tv.br/', timeout=15)
    meta['site_hallo_responde'] = bool(home)
    return canais, meta

def coletar_istvplay():
    # O site exige sessão de visitante (redireciona p/ /login) e a API do
    # gateway não é pública sem essa sessão: canais novos não são
    # detectáveis automaticamente hoje. Comparamos o catálogo salvo da
    # vetagem de 10/12 (68 com stream) p/ segundas opções e sumiços, e o
    # relatório marca a limitação. URLs salvas sem parâmetros de sessão.
    caminho = BASE / 'istvplay_canais.json'  # catálogo salvo local; ausente no runner
    dados = json.loads(caminho.read_text(encoding='utf-8'))
    canais = []
    for c in dados:
        url = (c.get('url_hls') or '').split('?')[0].strip()
        if url.startswith('http'):
            canais.append({'nome': c.get('title') or '', 'url': url,
                           'grupo': c.get('category_name') or ''})
    meta = {'base': 'catalogo_salvo_20261210',
            'aviso': 'site exige sessao de visitante; canais novos nao detectaveis automaticamente'}
    return canais, meta

def coletar_catalogo():
    # Grade ao vivo de um catálogo público. O endereço NÃO fica embutido
    # nesta versão pública: vem de ATUALIZADOR_CATALOGO_URL; sem a
    # variável, a fonte entra como indisponível nesta rodada.
    url_catalogo = os.environ.get('ATUALIZADOR_CATALOGO_URL', '').strip()
    if not url_catalogo:
        raise RuntimeError('endereço do catálogo não configurado '
                           '(ATUALIZADOR_CATALOGO_URL)')
    texto = _get_texto(url_catalogo, timeout=40)
    if not texto or 'canal:' not in texto:
        return None, {}
    canais, atual, fonte = [], None, None
    def fechar_fonte():
        if atual is not None and fonte and fonte.get('url'):
            atual['fontes'].append(dict(fonte))
    def fechar_canal():
        fechar_fonte()
        if atual and atual.get('nome'):
            canais.append(atual)
    for linha in texto.splitlines():
        linha = linha.strip()
        if not linha or linha.startswith('#'):
            continue
        chave, _, valor = linha.partition(':')
        chave, valor = chave.strip().lower(), valor.strip()
        if chave == 'canal':
            fechar_canal()
            atual = {'nome': valor, 'categoria': '', 'fontes': []}
            fonte = None
        elif atual is None:
            continue
        elif chave == 'categoria':
            atual['categoria'] = valor
        elif chave == 'fonte':
            fechar_fonte()
            fonte = {'url': valor}
        elif fonte is not None and chave in ('referer', 'agente', 'chave'):
            fonte[chave] = valor
    fechar_canal()
    saida = []
    for c in canais:
        fontes = [f for f in c['fontes'] if f['url'].startswith('http')]
        if not fontes:
            continue
        # prefere fonte "limpa" (sem ClearKey/referer/agente) p/ teste;
        # a primeira fonte continua valendo p/ casamento de URL.
        limpa = next((f for f in fontes if not any(k in f for k in ('chave', 'referer', 'agente'))), None)
        escolhida = limpa or fontes[0]
        saida.append({'nome': c['nome'], 'url': escolhida['url'],
                      'grupo': c['categoria'],
                      'urls_alternativas': [f['url'] for f in fontes if f is not escolhida],
                      'testavel': limpa is not None})
    return saida, {'total_fonte': len(canais)}

COLETORES = {
    'istvplay': coletar_istvplay,
    'redeitv': coletar_redeitv,
    'xttv': coletar_xttv,
    'televisao': coletar_televisao,
    'worlds': coletar_worlds,
    'online': coletar_online,
    'kuriakos_hallo': coletar_kuriakos_hallo,
    'olhos': coletar_olhos,
    'catalogo': coletar_catalogo,
}

# ------------------------------------------------------------ comparação

def comparar_fonte_extra(nome_fonte, canais, meta, listas, resultados, snapshot_ant):
    """Classifica os canais da fonte contra as 4 listas e testa candidatos.

    ja_temos: mesma URL já listada. segunda_opcao: mesmo nome, URL
    diferente e viva. novo: nome fora das listas e stream vivo.
    sumiram: canais nossos que estavam no snapshot anterior da fonte e
    não estão mais nela. Pluto nunca é testada aqui (regra da checagem:
    Pluto só direto, todos de uma vez, na parte principal)."""
    todas_bases, nomes_listas = set(), {}
    for nome_lista, ents in listas.items():
        for e in ents:
            todas_bases.add(base_url(e['url']))
            nomes_listas.setdefault(norm(e['name']), []).append((nome_lista, e['url']))
    ja_temos, candidatos, pluto_sem_teste = 0, [], 0
    nomes_fonte = set()
    for c in canais:
        nomes_fonte.add(norm(c['nome']))
        urls = [c['url']] + c.get('urls_alternativas', [])
        if any(base_url(u) in todas_bases for u in urls):
            ja_temos += 1
        elif eh_pluto(c['url']):
            pluto_sem_teste += 1
        elif c.get('testavel', True):
            candidatos.append(c)
        else:
            candidatos.append({**c, 'sem_teste_motivo': 'fonte exige referer/agente/ClearKey'})
    testaveis = [c for c in candidatos if not c.get('sem_teste_motivo')][:MAX_TESTES_POR_FONTE]
    nao_testados = len(candidatos) - len(testaveis)
    vivos = []
    if testaveis:
        with ThreadPoolExecutor(max_workers=10) as ex:
            classes = list(ex.map(lambda c: sonda(c['url'])[0], testaveis))
        for c, cls in zip(testaveis, classes):
            c['status'] = cls
            if cls == 'vivo':
                vivos.append(c)
    segundas, novos = [], []
    for c in vivos:
        item = {'nome': c['nome'], 'url': c['url'], 'grupo': c.get('grupo', '')}
        if norm(c['nome']) in nomes_listas:
            item['listas_com_mesmo_nome'] = sorted(set(l for l, _ in nomes_listas[norm(c['nome'])]))
            segundas.append(item)
        else:
            novos.append(item)
    # trocas seguras: mesmo nome, URL nossa morta/sem resposta + nova viva
    trocas = []
    for c in vivos:
        for lista_nome, url_atual in nomes_listas.get(norm(c['nome']), []):
            cls_atual, _ = resultados.get(url_atual, ('?', []))
            if cls_atual in ('morto', 'sem_resposta'):
                trocas.append({'nome': c['nome'], 'lista': lista_nome,
                               'url_atual': url_atual, 'url_nova': c['url']})
    sumiram = []
    ant = (snapshot_ant or {}).get(nome_fonte) or {}
    for nome_norm, nome_exib in ant.items():
        if nome_norm not in nomes_fonte and nome_norm in nomes_listas:
            sumiram.append(nome_exib)
    return {'total': len(canais), **meta, 'ja_temos': ja_temos,
            'pluto_sem_teste': pluto_sem_teste,
            'candidatos': len(candidatos), 'nao_testados': nao_testados,
            'novos_vivos': len(novos), 'novos_vivos_detalhe': novos,
            'segundas_opcoes': len(segundas), 'segundas_opcoes_detalhe': segundas,
            'trocas_seguras': trocas,
            'sumiram_da_fonte': sorted(sumiram)}

def rodar_fontes_extras(listas, resultados, rel):
    snap_path = BASE / 'fontes_snapshot.json'
    try:
        snapshot_ant = json.loads(snap_path.read_text(encoding='utf-8'))
    except Exception:
        snapshot_ant = {}
    snapshot_novo = dict(snapshot_ant)
    for nome_fonte in FONTES_EXTRAS:
        if nome_fonte in DESLIGADAS:
            rel['fontes'][nome_fonte] = {'desligada': True}
            print(f'{nome_fonte}: desligada (--sem-fonte/ATUALIZADOR_DESLIGAR)')
            continue
        try:
            canais, meta = COLETORES[nome_fonte]()
            if not canais:
                raise RuntimeError('coletor não devolveu canais')
            r = comparar_fonte_extra(nome_fonte, canais, meta, listas, resultados, snapshot_ant)
            rel['fontes'][nome_fonte] = r
            rel['trocas_seguras'].extend([{**t, 'fonte': nome_fonte} for t in r['trocas_seguras']])
            snapshot_novo[nome_fonte] = {norm(c['nome']): c['nome'] for c in canais}
            print(f"{nome_fonte}: {r['total']} canais | já temos: {r['ja_temos']} | "
                  f"novos vivos: {r['novos_vivos']} | segundas opções: {r['segundas_opcoes']} | "
                  f"sumiram: {len(r['sumiram_da_fonte'])} | trocas seguras: {len(r['trocas_seguras'])}")
        except Exception as e:
            rel['fontes'][nome_fonte] = {'indisponivel': True, 'erro': str(e)[:200]}
            print(f'{nome_fonte}: INDISPONÍVEL nesta rodada ({e}) — checagem segue com as demais')
    snap_path.write_text(json.dumps(snapshot_novo, ensure_ascii=False, indent=1), encoding='utf-8')

# ------------------------------------------------- on-demand (cobertura leve)
# Não testa os ~769 mil itens: contagem por arquivo vs. rodada anterior
# (listagem via API do GitHub; itens contados no espelho local, que é a
# mesma geração enviada) + amostra por host p/ detectar host morto
# inteiro. +18 só contagem. Nada aplicado; só relatório.

ONDEMAND_LOCAL = REPO_ROOT / 'Filmes e Séries On-Demand'
ONDEMAND_API = ('https://api.github.com/repos/Lu-a-png/Lista-IPTV/contents/'
                'Filmes%20e%20S%C3%A9ries%20On-Demand')

def _listar_github(pasta_api):
    dados = _get_json(pasta_api, headers={'Accept': 'application/vnd.github+json'})
    if not isinstance(dados, list):
        return None
    return {d['name']: d.get('size') for d in dados if d.get('type') == 'file'}

def cobertura_ondemand():
    snap_path = BASE / 'ondemand_snapshot.json'
    try:
        ant = json.loads(snap_path.read_text(encoding='utf-8'))
    except Exception:
        ant = {}
    arquivos_github = _listar_github(ONDEMAND_API)
    # API sem autenticação tem rate limit baixo (IP compartilhado): se a
    # primeira chamada falhar, não gasta a segunda; contagens e hosts
    # seguem pelo espelho local.
    adultos_github = _listar_github(ONDEMAND_API + '/%2B18') if arquivos_github is not None else None
    # contagem e hosts pelo espelho local (mesma geração do envio)
    contagens, hosts = {}, {}
    if ONDEMAND_LOCAL.is_dir():
        for arq in sorted(ONDEMAND_LOCAL.glob('*.m3u')):
            n = 0
            for linha in arq.read_text(encoding='utf-8', errors='replace').splitlines():
                if linha.startswith('#EXTINF'):
                    n += 1
                elif linha.startswith('http'):
                    host = urlsplit(linha.strip()).netloc
                    hosts.setdefault(host, [])
                    if len(hosts[host]) < 3:
                        hosts[host].append(linha.strip())
                    hosts[host + '\0total'] = hosts.get(host + '\0total', 0) + 1
            contagens[arq.name] = n
    adultos_local = {}
    pasta18 = ONDEMAND_LOCAL / '+18'
    if not pasta18.is_dir():
        pasta18 = ONDEMAND_LOCAL / 'mais18'
    if pasta18.is_dir():
        for arq in sorted(pasta18.glob('*.m3u')):
            adultos_local[arq.name] = sum(1 for l in arq.read_text(
                encoding='utf-8', errors='replace').splitlines() if l.startswith('#EXTINF'))
    # amostra por host: até 3 URLs, só cabeçalho/início do corpo
    def checar_host(item):
        host, urls = item
        codigos = []
        for u in urls:
            code, ctype, body, _ = fetch_url(u, timeout=12, max_bytes=2048)
            codigos.append(code)
            if code in ('200', '206'):
                return host, 'vivo', codigos
        if all(c in ('404', '410') for c in codigos):
            return host, 'morto', codigos
        return host, 'inconclusivo', codigos
    amostra = [(h, u) for h, u in hosts.items() if not h.endswith('\0total')]
    with ThreadPoolExecutor(max_workers=10) as ex:
        resultados_host = list(ex.map(checar_host, amostra))
    hosts_rel = [{'host': h, 'status': s, 'itens': hosts.get(h + '\0total', 0),
                  'codigos_amostra': codigos}
                 for h, s, codigos in sorted(resultados_host)]
    mudancas = []
    for nome, n in sorted(contagens.items()):
        antes = (ant.get('contagens') or {}).get(nome)
        if antes is not None and antes != n:
            mudancas.append({'arquivo': nome, 'antes': antes, 'agora': n})
    rel = {'arquivos_github': len(arquivos_github) if arquivos_github is not None else None,
           'arquivos_locais': len(contagens),
           'itens_total_local': sum(contagens.values()),
           'contagens': contagens,
           'mudancas_contagem': mudancas,
           'adultos_mais18_itens': sum(adultos_local.values()),
           'adultos_arquivos_github': len(adultos_github) if adultos_github is not None else None,
           'hosts': hosts_rel,
           'hosts_mortos': [h['host'] for h in hosts_rel if h['status'] == 'morto']}
    snap_path.write_text(json.dumps({'contagens': contagens,
                                     'arquivos_github': arquivos_github},
                                    ensure_ascii=False, indent=1), encoding='utf-8')
    return rel

def validar_fontes():
    """Modo seco: busca cada fonte nova uma vez e imprime contagens.
    NÃO testa streams (nem Pluto) e não grava snapshots."""
    print('Validação dos coletores (sem testar streams):')
    for nome_fonte in FONTES_EXTRAS:
        if nome_fonte in DESLIGADAS:
            print(f'  {nome_fonte}: desligada')
            continue
        try:
            canais, meta = COLETORES[nome_fonte]()
            if not canais:
                print(f'  {nome_fonte}: INDISPONÍVEL (coletor sem canais) {meta}')
            else:
                print(f'  {nome_fonte}: {len(canais)} canais {meta}')
        except Exception as e:
            print(f'  {nome_fonte}: INDISPONÍVEL ({e})')
    if not SEM_ONDEMAND:
        arquivos = _listar_github(ONDEMAND_API)
        locais = len(list(ONDEMAND_LOCAL.glob('*.m3u'))) if ONDEMAND_LOCAL.is_dir() else 0
        print(f'  ondemand: arquivos no GitHub: '
              f'{len(arquivos) if arquivos is not None else "API indisponível"} | '
              f'espelho local: {locais} arquivos (sem amostra de hosts na validação)')



def relatorio_publico(rel):
    """Versão pública do relatório, sem expor as fontes por completo.

    O relatório commitado no repo (público) NÃO leva URLs de stream nem
    detalhes das fontes: só contagens e nomes de canais. O relatório
    completo, com URLs e detalhes, fica só na checagem local.
    """
    import copy
    pub = copy.deepcopy(rel)
    def limpar(obj):
        if isinstance(obj, dict):
            for chave in list(obj):
                if chave in ('url', 'url_atual', 'url_nova', 'url_backup',
                             'stream', 'stream_url', 'urls_alternativas',
                             'hosts'):
                    del obj[chave]
                elif chave == 'erro' and isinstance(obj[chave], str):
                    obj[chave] = re.sub(r'https?://\S+', '[endereço removido]',
                                        obj[chave])
                else:
                    limpar(obj[chave])
        elif isinstance(obj, list):
            for item in obj:
                limpar(item)
    limpar(pub)
    for f in pub.get('fontes', {}).values():
        if not isinstance(f, dict):
            continue
        for chave in [k for k in f if k.endswith('_detalhe')]:
            itens = f[chave]
            # detalhe público = só os nomes, sem URL nem grupo
            f[chave] = [i.get('nome', '') if isinstance(i, dict) else i
                        for i in itens] if isinstance(itens, list) else itens
        if isinstance(f.get('trocas_seguras'), list):
            f['trocas_seguras'] = len(f['trocas_seguras'])
    if isinstance(pub.get('ondemand'), dict):
        # hosts são detalhe de fonte: público só com contagens
        if isinstance(pub['ondemand'].get('hosts_mortos'), list):
            pub['ondemand']['hosts_mortos'] = len(pub['ondemand']['hosts_mortos'])
    pub['trocas_seguras'] = [{'nome': t.get('nome', ''), 'fonte': t.get('fonte', '')}
                             for t in pub.get('trocas_seguras', [])]
    pub['nota'] = ('Relatório público: sem URLs de stream e sem detalhes das '
                   'fontes; o relatório completo fica na checagem local.')
    return pub

def main():
    agora = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    rel = {'data': agora, 'listas': {}, 'fontes': {}, 'trocas_seguras': []}
    # 1. baixa as listas
    listas = {}
    for nome, url in LISTAS.items():
        data = baixar(url)
        if data is None:
            print(f'ERRO ao baixar {nome}')
            continue
        listas[nome] = parse_m3u(data.decode('utf-8', 'replace'))
        print(f'{nome}: {len(listas[nome])} entradas')
    # 2. testa todos os streams (URLs únicas)
    todos = {}
    for nome, ents in listas.items():
        for e in ents:
            todos.setdefault(e['url'], []).append((nome, e['name']))
    urls = list(todos.keys())
    # Regra do Lu-a-png (2026-12-10 19:32/19:33): na checagem semanal de segunda, testar
    # TAMBÉM os canais da Pluto, todos de uma vez, sem aprovação 1 por 1 — mas DIRETO
    # na Pluto, NÃO pelo proxy próprio (o proxy só redireciona). Fora da checagem
    # semanal, NÃO testar os canais da Pluto em verificações avulsas.
    urls_proxy = [u for u in urls if 'pluto-proxy.lu-a-png.workers.dev' in u]
    urls = [u for u in urls if 'pluto-proxy.lu-a-png.workers.dev' not in u]
    mapa_direto = resolver_pluto_direto(urls_proxy)
    urls_pulados = [u for u in urls_proxy if u not in mapa_direto]
    print(f'URLs únicas a testar: {len(urls) + len(mapa_direto)} (Pluto direto: {len(mapa_direto)}, puladas sem token: {len(urls_pulados)})')
    with ThreadPoolExecutor(max_workers=15) as ex:
        resultados = dict(zip(urls, ex.map(sonda, urls)))
        res_direto = dict(zip(mapa_direto.keys(), ex.map(sonda, mapa_direto.values())))
    resultados.update(res_direto)
    resultados.update({u: ('pulado', []) for u in urls_pulados})
    for nome, ents in listas.items():
        cont = {'vivo': 0, 'instavel': 0, 'morto': 0, 'bloqueado': 0, 'sem_resposta': 0, 'bloqueado_segmento': 0, 'pulado': 0}
        detalhes = {'morto': [], 'sem_resposta': [], 'bloqueado': [], 'instavel': [], 'bloqueado_segmento': [], 'pulado': []}
        for e in ents:
            cls, _ = resultados[e['url']]
            cont[cls] = cont.get(cls, 0) + 1
            if cls in detalhes:
                detalhes[cls].append({'nome': e['name'], 'grupo': e['group'], 'url': e['url']})
        rel['listas'][nome] = {'total': len(ents), 'contagem': cont, 'detalhes': detalhes}
        print(f"{nome}: vivo {cont['vivo']} | instavel {cont.get('instavel',0)} | morto {cont['morto']} | bloqueado {cont.get('bloqueado',0)} | sem_resposta {cont.get('sem_resposta',0)} | pulado {cont.get('pulado',0)}")
    # 3. compara fontes externas
    # 3a. TV Online DATA
    try:
        html = baixar(FONTES['tvonline_data']).decode('utf-8', 'replace')
        m = re.search(r'var DATA\s*=\s*(\{.*?\});', html, re.S)
        if m:
            d = json.loads(m.group(1).replace(',"id":"tv-mana-mocambique",,"image"', ',"id":"tv-mana-mocambique","image"'))
            data_urls = set((c.get('url') or '') for c in d['channels']) | set((c.get('url2') or '') for c in d['channels'])
            data_base = set(base_url(u) for u in data_urls if u)
            v17_urls = set(base_url(e['url']) for e in listas.get('principal_v17', []))
            rel['fontes']['tvonline_data'] = {
                'canais_no_site': len(d['channels']),
                'novos_nao_na_v17': len([u for u in data_urls if u and base_url(u) not in v17_urls]),
                'sumiram_do_site': len([u for u in v17_urls if u not in data_base]),
            }
            print('tvonline DATA:', rel['fontes']['tvonline_data'])
    except Exception as e:
        print('erro tvonline DATA:', e)
    # 3b. tt.txt e Pluto x Canais
    for fonte_nome, chave in [('ttxt', 'ttxt'), ('pluto', 'pluto')]:
        try:
            data = baixar(FONTES[chave]).decode('utf-8', 'replace')
            fents = parse_m3u(data)
            canais_urls = set(base_url(e['url']) for e in listas.get('canais', []))
            canais_nomes = {}
            for e in listas.get('canais', []):
                canais_nomes.setdefault(norm(e['name']), e['url'])
            novos = [e for e in fents if base_url(e['url']) not in canais_urls and e['url'].strip()]
            trocas = []
            for e in fents:
                n = norm(e['name'])
                if n in canais_nomes and base_url(e['url']) not in [base_url(canais_nomes[n])]:
                    atual = canais_nomes[n]
                    cls_atual, _ = resultados.get(atual, ('?', []))
                    if chave == 'pluto':
                        # Regra do Lu-a-png (2026-12-10 19:33): trocar a UUID da Pluto
                        # SÓ quando necessário — a atual precisa estar morta de verdade
                        # (sem resposta não prova morte: a Pluto é lenta e timeout
                        # acontece). A nova UUID precisa estar viva no endpoint
                        # direto, e a proposta sai no formato do proxy próprio.
                        if cls_atual != 'morto':
                            continue
                        m_uuid = re.search(r'/plu-([0-9a-f]{24})\.m3u8', e['url'], re.I)
                        if not m_uuid:
                            continue
                        uuid_novo = m_uuid.group(1).lower()
                        url_nova_proxy = f'https://pluto-proxy.lu-a-png.workers.dev/plu-{uuid_novo}.m3u8'
                        if base_url(url_nova_proxy) == base_url(atual):
                            continue
                        mapa = resolver_pluto_direto([url_nova_proxy])
                        if not mapa:
                            continue
                        cls_nova, _ = sonda(mapa[url_nova_proxy])
                        if cls_nova == 'vivo':
                            trocas.append({'nome': e['name'], 'url_atual': atual, 'url_nova': url_nova_proxy})
                    else:
                        if e['url'] in resultados:
                            cls_nova, _ = resultados[e['url']]
                        else:
                            cls_nova, _ = sonda(e['url'])
                        if cls_atual in ('morto', 'sem_resposta') and cls_nova == 'vivo':
                            trocas.append({'nome': e['name'], 'url_atual': atual, 'url_nova': e['url']})
            rel['fontes'][fonte_nome] = {'total': len(fents), 'novos_vivos': 0, 'trocas_seguras': trocas}
            rel['trocas_seguras'].extend([{**t, 'fonte': fonte_nome} for t in trocas])
            print(f"{fonte_nome}: {len(fents)} entradas | novos fora do Canais: {len(novos)} | trocas seguras: {len(trocas)}")
        except Exception as e:
            print(f'erro {fonte_nome}:', e)
    # 3c. GlosTV x as 4 listas
    try:
        g = comparar_glostv(listas, resultados)
        rel['fontes']['glostv'] = g
        rel['trocas_seguras'].extend([{**t, 'fonte': 'glostv'} for t in g['trocas_seguras']])
        print(f"glostv: {g['paginas']} páginas | com m3u8: {g['com_m3u8']} | novos: {g['novos']} | novos vivos: {g['novos_vivos']} | trocas seguras: {len(g['trocas_seguras'])}")
    except Exception as e:
        print('erro glostv:', e)
    # 3d. Soul TV (API) x as 4 listas
    try:
        s = comparar_soultv(listas, resultados)
        rel['fontes']['soultv'] = s
        rel['trocas_seguras'].extend([{**t, 'fonte': 'soultv'} for t in s['trocas_seguras']])
        print(f"soultv: {s['total']} canais ({s['origem']}) | com stream: {s['com_stream']} | cobertos: {s['cobertos']} | novos: {s['novos']} | novos vivos: {s['novos_vivos']} | trocas seguras: {len(s['trocas_seguras'])}")
    except Exception as e:
        print('erro soultv:', e)
    # 3e. fontes extras comparadas (ISTVPLAY, Rede ITV, XTTV, Televisão.TV,
    # Worlds, Online, Kuriakos/HALLO, Olhos na TV, Catálogo) — cada uma isolada:
    # se uma falhar, entra como indisponível e a checagem segue.
    try:
        rodar_fontes_extras(listas, resultados, rel)
    except Exception as e:
        print('erro fontes extras:', e)
    # 3f. cobertura leve da pasta on-demand (contagens + amostra por host)
    if not SEM_ONDEMAND:
        try:
            od = cobertura_ondemand()
            rel['ondemand'] = od
            print(f"ondemand: {od['arquivos_github']} arquivos no GitHub | "
                  f"{od['itens_total_local']} itens (espelho local) | "
                  f"hosts: {len(od['hosts'])} | mortos: {od['hosts_mortos']} | "
                  f"mudanças de contagem: {len(od['mudancas_contagem'])}")
        except Exception as e:
            rel['ondemand'] = {'indisponivel': True, 'erro': str(e)[:200]}
            print('ondemand: INDISPONÍVEL nesta rodada (', e, ')')
    # bloqueados após reteste, nominalmente (regra do Lu-a-png, 14/12)
    rel['bloqueados_apos_reteste'] = sorted(set(
        d['nome'] for lista in rel['listas'].values()
        for d in lista['detalhes'].get('bloqueado', [])))
    if rel['bloqueados_apos_reteste']:
        print('bloqueados após reteste:', ', '.join(rel['bloqueados_apos_reteste']))
    # 4. salva relatório (versão PÚBLICA: sem URLs nem detalhes das fontes;
    #    o relatório completo fica só na checagem local)
    rel_pub = relatorio_publico(rel)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')
    out = BASE / f'relatorio_{stamp}.json'
    out.write_text(json.dumps(rel_pub, ensure_ascii=False, indent=1), encoding='utf-8')
    (BASE / 'relatorio_ultimo.json').write_text(json.dumps(rel_pub, ensure_ascii=False, indent=1), encoding='utf-8')
    print('relatório salvo em', out)
    print('trocas seguras encontradas:', len(rel['trocas_seguras']))
    for t in rel['trocas_seguras']:
        print('  -', t['nome'], '| fonte:', t.get('fonte', ''))

if __name__ == '__main__':
    if VALIDAR_FONTES:
        validar_fontes()
    else:
        main()
