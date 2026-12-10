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
  4. Gera relatório JSON em relatorios/ (na raiz do repositório)
  5. Prepara RASCUNHOS de trocas seguras (URL atual morta + URL nova viva,
     mesmo canal) — NÃO aplica nada sozinho e NÃO envia nada ao GitHub.

O QUE NÃO FAZ SOZINHO:
  - Não remove canais mortos (uma falha pode ser instabilidade ou token).
  - Não adiciona canais novos sem aprovação.
  - Não envia nada ao GitHub (isso é feito depois, com aprovação do Lu-a-png,
    no mesmo arquivo, com a versão e o que mudou na mensagem do commit).

Uso:
    python3 atualizador.py            # checagem completa + relatório
    python3 atualizador.py --rapido   # só manifesto, sem seguir segmento
"""
import json, re, subprocess, pathlib, unicodedata, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

# Versão para o GitHub Actions: todos os caminhos são relativos à raiz do
# repositório (o script vive em scripts/). NENHUM caminho local fixo aqui —
# no runner não existe /home/hatch. Os catálogos salvos de GlosTV/Soul TV
# não existem no runner: o código já lida com a falta deles (usa a API
# direto no caso da Soul TV; descobre os slugs nas páginas no caso do
# GlosTV) e salva os catálogos atualizados em BASE.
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
    for _ in range(2):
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

def relatorio_publico(rel):
    """Versão pública do relatório, sem expor as fontes por completo.

    O relatório commitado no repo (público) NÃO leva URLs de stream nem
    detalhes das fontes: só contagens e nomes de canais. O relatório
    completo, com URLs e detalhes, fica só na checagem local (daqui).
    """
    import copy
    pub = copy.deepcopy(rel)
    for info in pub.get('listas', {}).values():
        for itens in info.get('detalhes', {}).values():
            for d in itens:
                d.pop('url', None)
    for f in pub.get('fontes', {}).values():
        if not isinstance(f, dict):
            continue
        for chave in [k for k in f if k.endswith('_detalhe')]:
            del f[chave]
        if isinstance(f.get('trocas_seguras'), list):
            f['trocas_seguras'] = len(f['trocas_seguras'])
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
    main()
