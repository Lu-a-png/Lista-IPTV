#!/usr/bin/env python3
"""Entradas do conversor: catálogo JSON (JSON), lista M3U qualquer e
painel Xtream Codes (player_api.php).

Credenciais Xtream vêm de variáveis de ambiente (XTREAM_HOST,
XTREAM_USER, XTREAM_PASS) ou parâmetros — nunca são gravadas em arquivo
nem impressas. Para validar sem credencial real: --fonte
xtream-fixture:<pasta> lê JSONs locais com as respostas da API.
URLs de stream são preservadas 100% intactas.
"""

import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path

from nucleo import EP_PAT, Item, YEAR_PAT, normalize

# ---------------------------------------------------------------- Catálogo

def _nome_base(titulo, ano):
    nome = titulo
    if ano and not nome.rstrip().endswith(f'({ano})'):
        nome = f'{nome} ({ano})'
    return nome


def _tag_versao(versao):
    v = (versao or '').strip().lower()
    return f' [{v.upper()}]' if v in ('dub', 'leg') else ''


def ler_catalogo(pasta):
    """JSON do buscador buscador_catalogo.py (vod/canais/radios)."""
    pasta = Path(pasta).expanduser()
    itens = []
    vod_path = pasta / 'vod.json'
    if vod_path.exists():
        vod = json.loads(vod_path.read_text(encoding='utf-8'))
        capas = {}
        for fila in vod.get('destaques', []):
            for e in fila.get('itens', []):
                if e.get('capa'):
                    capas.setdefault((e['titulo'], e.get('ano')), e['capa'])
        for titulo in vod['titulos']:
            tipo = titulo['tipo']
            if tipo not in ('filme', 'serie', 'anime', 'dorama'):
                continue
            base = _nome_base(titulo['titulo'], titulo.get('ano'))
            logo = capas.get((titulo['titulo'], titulo.get('ano')))
            if tipo == 'filme':
                for fonte in titulo.get('fontes', []):
                    itens.append(Item(
                        nome=base + _tag_versao(fonte.get('versao')),
                        titulo=titulo['titulo'], ano=titulo.get('ano'),
                        tipo=tipo, url=fonte['url'], origem='catalogo',
                        versao=fonte.get('versao'), logo=logo))
            else:
                for ep in titulo.get('episodios', []):
                    temp = ep.get('temporada') or 0
                    num = ep.get('episodio') or 0
                    nome = (f'{base} S{temp:02d} E{num:02d}'
                            f'{_tag_versao(ep.get("versao"))}')
                    for url in ep.get('fontes', []):
                        itens.append(Item(
                            nome=nome, titulo=titulo['titulo'],
                            ano=titulo.get('ano'), tipo=tipo, url=url,
                            origem='catalogo', temporada=temp, episodio=num,
                            versao=ep.get('versao'), logo=logo))
    canais_path = pasta / 'canais.json'
    if canais_path.exists():
        dados = json.loads(canais_path.read_text(encoding='utf-8'))
        for canal in dados.get('canais', []):
            for fonte in canal.get('fontes', []):
                extras = []
                if fonte.get('referer'):
                    extras.append(
                        f"#EXTVLCOPT:http-referrer={fonte['referer']}")
                if fonte.get('agente'):
                    extras.append(
                        f"#EXTVLCOPT:http-user-agent={fonte['agente']}")
                if fonte.get('chave'):
                    extras.append(
                        '#KODIPROP:inputstream.adaptive.license_type=clearkey')
                    extras.append(
                        '#KODIPROP:inputstream.adaptive.license_key='
                        f"{fonte['chave']}")
                nome = canal['nome']
                if fonte.get('nome'):
                    nome = f"{nome} [{fonte['nome']}]"
                itens.append(Item(
                    nome=nome, titulo=canal['nome'], ano=None, tipo='canal',
                    url=fonte['url'], origem='catalogo', logo=canal.get('logo'),
                    grupo=canal.get('categoria') or 'Sem Categoria',
                    extras=tuple(extras)))
    radios_path = pasta / 'radios.json'
    if radios_path.exists():
        dados = json.loads(radios_path.read_text(encoding='utf-8'))
        for radio in dados.get('radios', []):
            itens.append(Item(
                nome=radio['nome'], titulo=radio['nome'], ano=None,
                tipo='radio', url=radio['url'], origem='catalogo',
                logo=radio.get('logo'), grupo='Rádios'))
    return itens

# ------------------------------------------------------------------ M3U

ATTR_PAT = re.compile(r'([\w-]+)="([^"]*)"')
VERSAO_PAT = re.compile(r'\[(DUB|LEG)\]', re.I)


def _parse_extinf(linha):
    resto = linha[len('#EXTINF:'):]
    # duração
    m = re.match(r'\s*-?\d+(?:\.\d+)?\s*', resto)
    if m:
        resto = resto[m.end():]
    attrs = {}
    # nome = depois da primeira vírgula fora de aspas
    em_aspas = False
    corte = None
    for i, c in enumerate(resto):
        if c == '"':
            em_aspas = not em_aspas
        elif c == ',' and not em_aspas:
            corte = i
            break
    if corte is None:
        nome = resto.strip()
        trecho_attrs = ''
    else:
        trecho_attrs = resto[:corte]
        nome = resto[corte + 1:].strip()
    for chave, valor in ATTR_PAT.findall(trecho_attrs):
        attrs[chave.lower()] = valor
    return attrs, nome


def _classificar(nome, url, attrs):
    """filme|serie|anime|dorama|canal|radio a partir de URL/nome/attrs."""
    grupo = normalize(attrs.get('group-title', ''))
    tvg_type = (attrs.get('tvg-type') or '').lower()
    url_low = url.lower()
    if '/movie/' in url_low:
        return 'filme'
    if '/series/' in url_low:
        return 'serie'
    if '/live/' in url_low:
        return 'canal'
    if tvg_type == 'movie':
        return 'filme'
    if tvg_type in ('series', 'serie'):
        if grupo.startswith('animes'):
            return 'anime'
        if grupo.startswith('doramas'):
            return 'dorama'
        return 'serie'
    if grupo.startswith('filmes'):
        return 'filme'
    if grupo.startswith('animes'):
        return 'anime'
    if grupo.startswith('doramas'):
        return 'dorama'
    if grupo.startswith('series'):
        return 'serie'
    if grupo.startswith('radios') or grupo == 'radio':
        return 'radio'
    if EP_PAT.search(nome):
        return 'serie'
    return 'canal'


def _titulo_base(nome, tipo):
    """Título base + ano + temporada/episódio + versão, sem alterar o
    nome de exibição."""
    ano = None
    m = YEAR_PAT.search(nome)
    if m:
        ano = int(m.group(1))
    temporada = episodio = None
    base = nome
    mep = EP_PAT.search(nome)
    if mep:
        temporada, episodio = int(mep.group(1)), int(mep.group(2))
        base = nome[:mep.start()].strip(' -–—')
    versao = None
    mv = VERSAO_PAT.search(nome)
    if mv:
        versao = mv.group(1).lower()
    base = YEAR_PAT.sub('', base)
    base = re.sub(r'\[[^\]]*\]', ' ', base)
    base = ' '.join(base.split()).strip(' -–—')
    return base or nome, ano, temporada, episodio, versao


def ler_m3u(caminho):
    caminho = Path(caminho).expanduser()
    with open(caminho, encoding='utf-8', errors='replace') as f:
        return ler_m3u_texto(f, origem=f'm3u:{caminho.name}')


def ler_m3u_texto(linhas, origem):
    itens = []
    attrs, nome, extras = {}, None, []
    if isinstance(linhas, str):
        linhas = linhas.splitlines()
    for linha in linhas:
        linha = linha.rstrip('\n').rstrip('\r')
        if not linha.strip():
            continue
        if linha.startswith('#EXTINF'):
            attrs, nome = _parse_extinf(linha)
            extras = []
        elif linha.startswith(('#EXTVLCOPT', '#KODIPROP')):
            extras.append(linha)
        elif linha.startswith('#'):
            continue
        else:
            url = linha.strip()
            if nome is None:
                nome = url.rsplit('/', 1)[-1]
                attrs = {}
            tipo = _classificar(nome, url, attrs)
            titulo, ano, temp, ep, versao = _titulo_base(nome, tipo)
            itens.append(Item(
                nome=nome, titulo=titulo, ano=ano, tipo=tipo, url=url,
                origem=origem, temporada=temp, episodio=ep,
                versao=versao,
                logo=attrs.get('tvg-logo') or None,
                grupo=attrs.get('group-title') or None,
                extras=tuple(extras)))
            attrs, nome, extras = {}, None, []
    return itens

# --------------------------------------------------------------- Xtream

class Xtream:
    """Cliente player_api.php. Credenciais só em memória."""

    def __init__(self, host=None, usuario=None, senha=None, fixture=None):
        self.fixture = Path(fixture).expanduser() if fixture else None
        self.host = (host or os.environ.get('XTREAM_HOST', '')).rstrip('/')
        self.usuario = usuario or os.environ.get('XTREAM_USER', '')
        self.senha = senha or os.environ.get('XTREAM_PASS', '')
        if not self.fixture and not (self.host and self.usuario
                                     and self.senha):
            raise SystemExit(
                'ERRO: Xtream precisa de XTREAM_HOST/XTREAM_USER/'
                'XTREAM_PASS no ambiente (ou parâmetros). Nada é gravado.')

    def _api(self, action, **params):
        if self.fixture:
            arquivo = self.fixture / f'{action}.json'
            if action == 'get_series_info':
                arquivo = self.fixture / f"get_series_info_{params['series_id']}.json"
            if not arquivo.exists():
                return [] if action != 'get_series_info' else {}
            return json.loads(arquivo.read_text(encoding='utf-8'))
        qs = {'username': self.usuario, 'password': self.senha,
              'action': action, **params}
        url = f"{self.host}/player_api.php?{urllib.parse.urlencode(qs)}"
        req = urllib.request.Request(
            url, headers={'User-Agent': 'conversor-listas/1.0'})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode('utf-8', 'replace'))

    def _url(self, tipo_path, stream_id, ext):
        return (f'{self.host}/{tipo_path}/{self.usuario}/{self.senha}/'
                f'{stream_id}.{ext}')

    def ler(self, episodios=True, live_ext='ts'):
        itens = []
        cat_vod = {c['category_id']: c['category_name']
                   for c in self._api('get_vod_categories') or []}
        for filme in self._api('get_vod_streams') or []:
            titulo, ano, _t, _e, versao = _titulo_base(
                filme.get('name', ''), 'filme')
            ext = filme.get('container_extension') or 'mp4'
            itens.append(Item(
                nome=filme.get('name', ''), titulo=titulo,
                ano=ano or _ano_de(filme.get('releaseDate')
                                    or filme.get('releasedate')),
                tipo='filme',
                url=self._url('movie', filme['stream_id'], ext),
                origem='xtream', versao=versao,
                logo=filme.get('stream_icon') or None,
                grupo=cat_vod.get(filme.get('category_id'))))
        cat_series = {c['category_id']: c['category_name']
                      for c in self._api('get_series_categories') or []}
        for serie in self._api('get_series') or []:
            if not episodios:
                continue
            titulo, ano, _t, _e, versao = _titulo_base(
                serie.get('name', ''), 'serie')
            ano = ano or _ano_de(serie.get('releaseDate')
                                 or serie.get('release_date'))
            info = self._api('get_series_info',
                             series_id=serie['series_id']) or {}
            for temp_s, eps in (info.get('episodes') or {}).items():
                for ep in eps:
                    temp = int(ep.get('season') or temp_s or 0)
                    num = int(ep.get('episode_num') or 0)
                    nome_ep = ep.get('title') or (
                        f"{serie.get('name', '')} S{temp:02d} E{num:02d}")
                    ext = ep.get('container_extension') or 'mp4'
                    itens.append(Item(
                        nome=nome_ep, titulo=titulo, ano=ano, tipo='serie',
                        url=self._url('series', ep['id'], ext),
                        origem='xtream', temporada=temp, episodio=num,
                        versao=versao,
                        logo=serie.get('cover') or None,
                        grupo=cat_series.get(serie.get('category_id'))))
        cat_live = {c['category_id']: c['category_name']
                    for c in self._api('get_live_categories') or []}
        for canal in self._api('get_live_streams') or []:
            itens.append(Item(
                nome=canal.get('name', ''), titulo=canal.get('name', ''),
                ano=None, tipo='canal',
                url=self._url('live', canal['stream_id'], live_ext),
                origem='xtream', logo=canal.get('stream_icon') or None,
                grupo=cat_live.get(canal.get('category_id'))
                or 'Sem Categoria'))
        return itens


def _ano_de(valor):
    if not valor:
        return None
    m = re.search(r'(19|20)\d{2}', str(valor))
    return int(m.group(0)) if m else None

# ------------------------------------------- Xtream via link get.php

def _parse_get_url(url):
    """Extrai (base, usuario, senha) de um link get.php de painel Xtream.
    Só em memória — nunca registrar/logar os valores."""
    partes = urllib.parse.urlsplit(url)
    qs = urllib.parse.parse_qs(partes.query)
    usuario = (qs.get('username') or [''])[0]
    senha = (qs.get('password') or [''])[0]
    base = f'{partes.scheme}://{partes.netloc}'
    # painel pode estar num subcaminho: .../painel/get.php
    caminho = partes.path
    if caminho.endswith('/get.php'):
        base += caminho[:-len('/get.php')]
    return base, usuario, senha


def ler_xtream_get(url=None, via_api=False, episodios=True,
                   live_ext='ts', fixture_arquivo=None):
    """Link get.php?username=...&password=...&type=m3u_plus.

    Padrão: baixa a playlist completa e converte como M3U (ao vivo /
    filmes / episódios pelos padrões /live/ /movie/ /series/ e pelas
    categorias do group-title). Com via_api=True, deriva a base do
    painel e usa player_api.php (categorias/metadados melhores), só com
    as credenciais do próprio link, em tempo de execução.
    A URL pode vir de XTREAM_GET_URL no ambiente (recomendado, não fica
    no histórico do shell). Credenciais nunca são gravadas nem ecoadas.
    fixture_arquivo: arquivo M3U local que simula o download (teste)."""
    if fixture_arquivo:
        texto = Path(fixture_arquivo).expanduser().read_text(
            encoding='utf-8', errors='replace')
        return ler_m3u_texto(texto, origem='xtream-get')
    url = url or os.environ.get('XTREAM_GET_URL', '')
    if not url:
        raise SystemExit('ERRO: link get.php ausente — defina '
                         'XTREAM_GET_URL no ambiente.')
    base, usuario, senha = _parse_get_url(url)
    if via_api:
        if not (base and usuario and senha):
            raise SystemExit('ERRO: link get.php sem credenciais '
                             'reconhecíveis para derivar a API.')
        return Xtream(host=base, usuario=usuario, senha=senha).ler(
            episodios=episodios, live_ext=live_ext)
    req = urllib.request.Request(
        url, headers={'User-Agent': 'conversor-listas/1.0'})
    with urllib.request.urlopen(req, timeout=120) as resp:
        texto = resp.read().decode('utf-8', 'replace')
    return ler_m3u_texto(texto, origem='xtream-get')
