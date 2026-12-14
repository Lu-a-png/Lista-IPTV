#!/usr/bin/env python3
"""Teste/vetagem de sites e listas externas, no padrão das vetagens do
Lu-a-png: extrai os canais, testa cada stream (manifesto HLS até um
segmento, 2 tentativas + reteste), compara com as nossas listas e gera
relatório + rascunho dos recomendados. NUNCA aplica nada sozinho.

REGRA PLUTO (inegociável): canais da Pluto (proxy próprio, jmp2.uk ou
direto) nunca são testados aqui — entram como "já coberto pelo proxy,
sem teste". Pluto só na checagem semanal de quarta.

Saída na pasta --saida:
    relatorio.md    público: contagens e nomes por classe, SEM links
    rascunho.m3u    recomendados (2ª opção + novos vivos) p/ aprovação;
                    tvg-logo omitido (não verificado), sem tvg-id
    detalhe.json    interno: tudo, com URLs (não publicar)

Uso:
    python3 vetagem.py https://exemplo.com/lista.m3u --saida /tmp/vetagem
    python3 vetagem.py https://exemplo.com/canais --saida /tmp/vetagem
    python3 vetagem.py --arquivo lista_externa.m3u --saida /tmp/vetagem
    python3 vetagem.py <url> --sem-teste   # só extrair e comparar

Não contorna login/paywall e não testa painéis pagos com token.
Sites que só montam a grade via JavaScript podem não expor os streams
no HTML — nesse caso o relatório diz que nada foi extraído.
"""

import argparse
import html as html_mod
import json
import re
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from entradas import ler_m3u_texto          # noqa: E402
from nucleo import normalize                # noqa: E402

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0 Safari/537.36')

LISTAS_NOSSAS = {
    'Canais': 'https://raw.githubusercontent.com/Lu-a-png/Lista-IPTV/main/Canais.m3u',
    'v17': 'https://raw.githubusercontent.com/Lu-a-png/Lista-IPTV/main/Listas%20Alternativas/TV_Online_Brasil_v17.m3u',
    'Internacional': 'https://raw.githubusercontent.com/Lu-a-png/Lista-IPTV/main/Listas%20Alternativas/Internacional_por_Idioma_v2.m3u',
    'Filmes_Brasil': 'https://raw.githubusercontent.com/Lu-a-png/Lista-IPTV/main/Listas%20Alternativas/Filmes_Brasil.m3u',
}

MARCAS_PLUTO = ('pluto.tv', 'jmp2.uk', 'pluto-proxy', 'stitcher',
                'plutotv', '/plu-')
MARCAS_IDIOMA = ('(en)', '(es)', '[en]', '[es]', 'english', 'español',
                'espanol', 'ingles', 'inglês')


def eh_pluto(url):
    u = url.lower()
    return any(m in u for m in MARCAS_PLUTO)


def base_url(u):
    return u.split('?')[0].rstrip('/')


def baixar(url, timeout=60):
    try:
        p = subprocess.run(['curl', '-s', '-m', str(timeout), '-L',
                            '-A', UA, url], capture_output=True,
                           timeout=timeout + 30)
        if p.returncode != 0 or not p.stdout:
            return None
        return p.stdout.decode('utf-8', 'replace')
    except Exception:
        return None


# ------------------------------------------------------------- extração

STREAM_PAT = re.compile(
    r'https?://[^\s"\'<>\\]+?\.(?:m3u8|mpd)(?:\?[^\s"\'<>\\]*)?', re.I)


def extrair_de_html(texto, url_pagina):
    """Streams .m3u8/.mpd citados no HTML; nome = título da página ou
    texto próximo. Limitação conhecida: grade montada por JS não aparece."""
    titulo = ''
    m = re.search(r'<title[^>]*>(.*?)</title>', texto, re.I | re.S)
    if m:
        titulo = html_mod.unescape(re.sub(r'\s+', ' ', m.group(1))).strip()
    achados = []
    vistos = set()
    for m in STREAM_PAT.finditer(texto):
        url = html_mod.unescape(m.group(0))
        if url in vistos:
            continue
        vistos.add(url)
        nome = titulo or urlsplit(url).path.rsplit('/', 1)[-1]
        achados.append({'nome': nome, 'grupo': None, 'url': url,
                        'logo': None})
    return achados


def extrair(fonte, arquivo=None):
    """Devolve (canais, descricao). canais: [{nome,grupo,url,logo}]."""
    if arquivo:
        texto = Path(arquivo).expanduser().read_text(
            encoding='utf-8', errors='replace')
        descricao = f'arquivo {Path(arquivo).name}'
        url_base = ''
    else:
        texto = baixar(fonte)
        if texto is None:
            raise SystemExit(f'ERRO: não consegui baixar {fonte} '
                             '(sem resposta ou bloqueio).')
        descricao = fonte
        url_base = fonte
    if '#EXTINF' in texto:
        itens = ler_m3u_texto(texto, origem='vetagem')
        canais = [{'nome': i.nome, 'grupo': i.grupo, 'url': i.url,
                   'logo': i.logo} for i in itens]
        return canais, descricao + ' (lista M3U)'
    canais = extrair_de_html(texto, url_base)
    return canais, descricao + ' (página HTML)'


# ---------------------------------------------------------------- teste
# Mesma lógica do atualizador.py (sonda), registrando a profundidade.

def fetch_url(url, timeout=15, max_bytes=65536):
    try:
        p = subprocess.run(
            ['curl', '-s', '-m', str(timeout), '-L', '-A', UA,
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
    if not body.lstrip().startswith('#EXTM3U'):
        return None
    linhas = [l.strip() for l in body.splitlines()
              if l.strip() and not l.startswith('#')]
    if not linhas:
        return None
    alvo = linhas[0] if '#EXT-X-STREAM-INF' in body else linhas[-1]
    if not alvo.startswith('http'):
        alvo = urljoin(url_final, alvo)
    code, _, _, _ = fetch_url(alvo, timeout=12, max_bytes=3000)
    return code


def sonda(url):
    """2 tentativas + reteste se bloqueado/sem resposta.
    Devolve (classe, tentativas, profundidade).
    Manifesto 200 sozinho não prova que toca: profundidade registra
    se chegou a segmento/mídia."""
    if not url or not url.startswith('http'):
        return 'sem_url', [], 'nenhuma'
    tentativas = []
    for rodada in range(3):  # 3ª rodada = reteste antes de condenar
        code, ctype, body, final = fetch_url(url)
        tentativas.append(code)
        if code in ('200', '206'):
            eh_playlist = (body.lstrip().startswith('#EXTM3U')
                           or '<MPD' in body[:2000])
            eh_midia = ctype.lower().startswith(
                ('audio/', 'video/mp2t', 'video/mpeg'))
            if eh_midia:
                return 'vivo', tentativas, 'midia'
            if eh_playlist:
                if body.lstrip().startswith('#EXTM3U'):
                    seg = segue_segmento(body, final)
                    if seg in ('403', '404', '410'):
                        return 'bloqueado_segmento', tentativas, 'segmento'
                    if seg in ('200', '206'):
                        return 'vivo', tentativas, 'segmento'
                    return 'vivo', tentativas, 'manifesto'
                return 'vivo', tentativas, 'manifesto'
            return 'morto', tentativas, 'manifesto'  # 200 mas não é stream
        if code in ('401', '402', '403', '451'):
            if rodada < 2:
                continue  # retesta antes de marcar bloqueado
            return 'bloqueado', tentativas, 'nenhuma'
        if code in ('404', '410'):
            return 'morto', tentativas, 'nenhuma'
        # 000/outros: tenta de novo
    if any(t in ('200', '206') for t in tentativas):
        return 'instavel', tentativas, 'manifesto'
    if all(t == '000' for t in tentativas):
        return 'sem_resposta', tentativas, 'nenhuma'
    return 'morto', tentativas, 'nenhuma'


# ------------------------------------------------------------ comparação

def carregar_nossas():
    urls, bases, nomes = set(), set(), {}
    for lista, url in LISTAS_NOSSAS.items():
        texto = baixar(url)
        if texto is None:
            print(f'Aviso: não baixei nossa lista {lista}; '
                  'comparação parcial.')
            continue
        for item in ler_m3u_texto(texto, origem=lista):
            urls.add(item.url)
            bases.add(base_url(item.url))
            nomes.setdefault(normalize(item.nome), []).append(lista)
    return urls, bases, nomes


def classificar(canais, nossas, testar=True, trabalhadores=8):
    urls_nossas, bases_nossas, nomes_nossos = nossas
    for c in canais:
        nome_norm = normalize(c['nome'])
        c['listas_com_mesmo_nome'] = nomes_nossos.get(nome_norm, [])
        if c['url'] in urls_nossas or base_url(c['url']) in bases_nossas:
            c['classe'] = 'ja_temos'
            c['motivo'] = 'mesma URL já está nas nossas listas'
        elif eh_pluto(c['url']):
            c['classe'] = 'pluto_sem_teste'
            c['motivo'] = 'já coberto pelo proxy, sem teste (regra Pluto)'
        elif any(m in c['nome'].lower() for m in MARCAS_IDIOMA):
            c['classe'] = 'fora'
            c['motivo'] = ('idioma inglês/espanhol: não entra no '
                           'Canais.m3u (só Internacional, conferir lá)')
        else:
            c['classe'] = 'testar'
    a_testar = [c for c in canais if c['classe'] == 'testar']
    if testar and a_testar:
        with ThreadPoolExecutor(max_workers=trabalhadores) as ex:
            resultados = list(ex.map(lambda c: sonda(c['url']), a_testar))
        for c, (classe_teste, tentativas, profundidade) in zip(
                a_testar, resultados):
            c['teste'] = classe_teste
            c['tentativas'] = tentativas
            c['profundidade'] = profundidade
    for c in a_testar:
        teste = c.get('teste', 'nao_testado')
        if teste == 'vivo':
            if c['listas_com_mesmo_nome']:
                c['classe'] = 'segunda_opcao'
                c['motivo'] = ('mesmo canal já listado, URL diferente '
                               'e viva')
            elif c.get('grupo'):
                c['classe'] = 'novo'
                c['motivo'] = 'canal novo, stream vivo'
            else:
                c['classe'] = 'pendente'
                c['motivo'] = ('vivo, mas sem categoria conhecida — '
                               'pesquisar antes de categorizar')
        elif teste in ('instavel', 'sem_resposta', 'bloqueado',
                       'bloqueado_segmento', 'nao_testado'):
            c['classe'] = 'pendente'
            c['motivo'] = f'teste inconclusivo: {teste}'
        else:
            c['classe'] = 'fora'
            c['motivo'] = f'stream {teste}'
    return canais


# ---------------------------------------------------------------- saída

ROTULOS = {
    'segunda_opcao': 'Recomendados — segunda opção (mesmo canal, URL nova viva)',
    'novo': 'Recomendados — canais novos vivos',
    'pendente': 'Pendentes (decisão/conferência manual)',
    'pluto_sem_teste': 'Pluto — já coberto pelo proxy, sem teste',
    'ja_temos': 'Já temos (mesma URL)',
    'fora': 'Fora',
}


def escrever_saidas(canais, descricao, pasta):
    pasta = Path(pasta)
    pasta.mkdir(parents=True, exist_ok=True)
    contagens = Counter(c['classe'] for c in canais)
    linhas = [
        '# Vetagem de fonte externa',
        '',
        f'Fonte: {descricao}',
        f'Data: {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}',
        f'Canais encontrados: {len(canais)}',
        '',
        '## Contagens',
        '',
    ]
    for classe in ROTULOS:
        if contagens.get(classe):
            linhas.append(f'- {ROTULOS[classe]}: {contagens[classe]}')
    testes = Counter(c.get('teste') for c in canais if c.get('teste'))
    if testes:
        linhas += ['', 'Testes de stream (manifesto até segmento, '
                   '2 tentativas + reteste): '
                   + ', '.join(f'{k} {v}' for k, v in sorted(testes.items()))]
    for classe, rotulo in ROTULOS.items():
        grupo = [c for c in canais if c['classe'] == classe]
        if not grupo:
            continue
        linhas += ['', f'## {rotulo} ({len(grupo)})', '']
        for c in sorted(grupo, key=lambda x: normalize(x['nome'])):
            extra = ''
            if c.get('teste'):
                extra = (f" [teste: {c['teste']}, "
                         f"profundidade: {c.get('profundidade', '-')}]")
            linhas.append(f"- {c['nome']} — {c['motivo']}{extra}")
    linhas += ['', 'Nada foi aplicado: rascunho em rascunho.m3u para '
               'aprovação. Logos não verificados foram omitidos; '
               'nenhum tvg-id inventado.']
    (pasta / 'relatorio.md').write_text('\n'.join(linhas) + '\n',
                                        encoding='utf-8')

    recomendados = [c for c in canais
                    if c['classe'] in ('segunda_opcao', 'novo')]
    with open(pasta / 'rascunho.m3u', 'w', encoding='utf-8') as f:
        f.write('#EXTM3U\n')
        for c in sorted(recomendados,
                        key=lambda x: (x.get('grupo') or '',
                                       normalize(x['nome']))):
            grupo = c.get('grupo') or 'Sem Categoria'
            f.write(f'#EXTINF:-1 group-title="{grupo}",{c["nome"]}\n')
            f.write(c['url'] + '\n')

    detalhe = {'fonte': descricao,
               'gerado_em': datetime.now(timezone.utc).isoformat(),
               'contagens': dict(contagens), 'canais': canais,
               'observacao': 'detalhe interno com URLs — não publicar'}
    (pasta / 'detalhe.json').write_text(
        json.dumps(detalhe, ensure_ascii=False, indent=1),
        encoding='utf-8')
    return contagens


def main():
    parser = argparse.ArgumentParser(
        description='Teste/vetagem de site ou lista externa.')
    parser.add_argument('fonte', nargs='?', help='URL do site ou da lista')
    parser.add_argument('--arquivo', help='lista M3U local em vez de URL')
    parser.add_argument('--saida', type=Path, required=True)
    parser.add_argument('--limite', type=int, default=None,
                        help='testar no máximo N canais (amostra)')
    parser.add_argument('--sem-teste', action='store_true',
                        help='só extrair e comparar, sem testar streams')
    parser.add_argument('--trabalhadores', type=int, default=8)
    args = parser.parse_args()
    if not args.fonte and not args.arquivo:
        parser.error('informe a URL da fonte ou --arquivo')

    canais, descricao = extrair(args.fonte, args.arquivo)
    print(f'Extraídos {len(canais)} canais de {descricao}')
    if not canais:
        print('Nada extraído: a página pode montar a grade via '
              'JavaScript ou exigir login (não contornamos).')
    if args.limite and len(canais) > args.limite:
        print(f'Limitando a {args.limite} canais (amostra).')
        canais = canais[:args.limite]

    nossas = carregar_nossas()
    canais = classificar(canais, nossas, testar=not args.sem_teste,
                         trabalhadores=args.trabalhadores)
    contagens = escrever_saidas(canais, descricao, args.saida)
    print('Contagens:', dict(sorted(contagens.items())))
    print(f'Relatório: {args.saida}/relatorio.md | '
          f'Rascunho: {args.saida}/rascunho.m3u')
    return 0


if __name__ == '__main__':
    sys.exit(main())
